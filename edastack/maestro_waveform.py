"""Bind completed Spectre results and publish headless waveform evidence."""

from __future__ import annotations

from bisect import bisect_left
import csv
from dataclasses import asdict
import hashlib
from itertools import takewhile
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from typing import Any, Mapping, Sequence

from jsonschema import Draft202012Validator

from .contracts import Observation, ToolContext
from .maestro_stage import PSF_ANALYSIS_ENTRY, STB_MARGIN_FILES
from .native_contracts import artifact_root, read_artifact, read_json_artifact

_NAME = {"type": "string", "pattern": r"^(?!\.{1,2}$)[A-Za-z0-9_.+-]{1,200}$"}
_MAESTRO_KEYS = ("lib", "cell", "view", "history")
WAVEFORM_PLOT_SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "additionalProperties": False,
    "required": ["signals"],
    "properties": {
        **{key: _NAME for key in ("lib", "cell", "history", "test", "prior_job_id")},
        "view": {**_NAME, "default": "maestro"},
        "psf_dir": {"type": "string", "minLength": 1, "maxLength": 1024},
        "point": {"type": "integer", "minimum": 1, "maximum": 2_147_483_647, "default": 1},
        "analysis": {"type": "string", "pattern": "^[A-Za-z][A-Za-z0-9_-]{0,39}$", "default": "tran"},
        "signals": {"type": "array", "minItems": 1, "maxItems": 16, "uniqueItems": True,
                    "items": {"type": "string", "minLength": 1, "maxLength": 200}},
        "max_points": {"type": "integer", "minimum": 2, "maximum": 8192, "default": 2000},
        "x_scale": {"enum": ["linear", "log"], "description": "Defaults to log for an AC Bode plot."},
        "title": {"type": "string", "maxLength": 200},
        "profile": {"type": "string", "pattern": "^[A-Za-z0-9_.-]{1,64}$"},
        "timeout_seconds": {"type": "number", "minimum": 1, "maximum": 300},
    },
    "oneOf": [
        {"required": ["prior_job_id"], "not": {"required": ["psf_dir"]}},
        {"required": ["psf_dir"], "not": {"anyOf": [{"required": [key]} for key in (*_MAESTRO_KEYS, "prior_job_id")]}},
        {"required": ["lib", "cell", "history", "test"],
         "not": {"anyOf": [{"required": ["prior_job_id"]}, {"required": ["psf_dir"]}]}},
    ],
}
_VALIDATOR = Draft202012Validator(WAVEFORM_PLOT_SCHEMA)
_VOLTAGE = r'V(?P<domain>[FT])\(\s*"(?P<node>[^"\\()]+)"\s*\)'
_RATIO = re.compile(_VOLTAGE + r'(?:\s*/\s*VF\(\s*"(?P<reference>[^"\\()]+)"\s*\))?', re.I)
_COMPONENT = re.compile(r'(db20|phase|phaseDeg|phaseDegUnwrapped)\s*\((.+)\)', re.I)
_LOOP_GAIN = re.compile(r'getData\(\s*"loopGain"\s+\?result\s+(?:"stb"|\'stb)\s*\)')
_QUALIFIED = re.compile(r'([A-Za-z0-9_.+-]{1,200}):\s*(.+)')
_PSF_ANALYSIS = re.compile(r'\.(tran|ac|dc|noise|stb|xf|pz|dcmatch|pss|pac|pnoise|sp|envlp)(?:\.(?:psfxl|sig))?$')
_ASCII_SCRIPT = '''
import json, sys
from pathlib import Path
from edastack.maestro_waveform import _read_ascii_plot
path, analysis, signals, limit, responses = json.loads(sys.argv[1])
try:
    print(json.dumps(_read_ascii_plot(Path(path), analysis, signals, limit, responses), allow_nan=False))
except (ValueError, OSError) as error:
    sys.exit(str(error))
'''


def validate_waveform_plot(args: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the public tool contract before any bridge or path access."""
    values = dict(args)
    error = next(_VALIDATOR.iter_errors(values), None)
    if error:
        if error.validator == "oneOf":
            raise ValueError("Choose prior_job_id, psf_dir, or an exact Maestro lib/cell/history/test")
        field = ".".join(map(str, error.path))
        raise ValueError(f"{field + ': ' if field else ''}{error.message}")
    request = {"point": 1, "max_points": 2000, "timeout_seconds": 60, **values}
    if "psf_dir" not in request:
        request.setdefault("analysis", "tran")
    if not {"psf_dir", "prior_job_id"} & request.keys():
        request.setdefault("view", "maestro")
    if (type(request["point"]) is not int or type(request["max_points"]) is not int
            or not math.isfinite(request["timeout_seconds"])):
        raise ValueError("point and max_points must be integers and timeout_seconds must be finite")
    if len(request["signals"]) * request["max_points"] > 100_000:
        raise ValueError("signals times max_points exceeds 100000 samples")
    for key in ("psf_dir", "title", "lib", "cell", "view", "history", "test", "analysis", "profile", "prior_job_id", "signals"):
        items = request.get(key, []) if key == "signals" else [request[key]] if key in request else []
        if any(any(ord(char) < 32 or ord(char) == 127 for char in item) for item in items):
            raise ValueError(f"{key} must use single-line values")
    if any(not name.strip() for name in request["signals"]):
        raise ValueError("signals must contain non-empty names")
    if "psf_dir" in request:
        path = PurePosixPath(request["psf_dir"])
        if not path.is_absolute() or path.anchor != "/" or ".." in path.parts or len(path.parts) < 2:
            raise ValueError("psf_dir must be an absolute path without traversal")
    return request


def _maestro_source(request, job, observation) -> dict:
    args = job["arguments"]
    data = observation["data"]
    if args.get("action") not in {"run", "results", "status"} or data.get("state") not in {None, "completed"}:
        raise ValueError("Prior Maestro job has no completed run results")
    source = {"lib": args["lib"], "cell": args["cell"], "view": "maestro", "history": data["history"],
              "session": data["session"], "point": request["point"]}
    if not isinstance(source["session"], str) or not source["session"] or any(
            not _VALIDATOR.evolve(schema=_NAME).is_valid(source[key]) or source[key].endswith("\n")
            for key in _MAESTRO_KEYS):
        raise ValueError("Prior Maestro receipt has an invalid native identity")
    if any(key in request and request[key] != source[key] for key in _MAESTRO_KEYS):
        raise ValueError("Requested identity conflicts with the prior Maestro receipt")
    analysis = _analysis_kind(request["analysis"])
    rows = [row for row in data["points"] if row["point"] == request["point"] and row.get("ok") is True
            and row.get("analysis", analysis) == analysis
            and ("test" not in request or row["test"] == request["test"])]
    if len(rows) != 1:
        raise ValueError("Prior Maestro receipt needs one completed point. Specify its exact test and point or qualify the signal.")
    if analysis == "stb" and rows[0].get("analysis_file") in STB_MARGIN_FILES:
        raise ValueError("The selected Maestro point contains scalar STB margins. Plotting requires the STB loop-gain result.")
    source["test"] = rows[0]["test"]
    if not _VALIDATOR.evolve(schema=_NAME).is_valid(source["test"]) or source["test"].endswith("\n"):
        raise ValueError("Prior Maestro receipt has an invalid test name")
    root = PurePosixPath(data["results_dir"])
    expected = (source["cell"], source["view"], "results", "maestro", source["history"])
    if root.anchor != "/" or ".." in root.parts or root.parts[-len(expected):] != expected:
        raise ValueError("Prior Maestro results directory does not match the completed history")
    profile = args.get("profile")
    if "profile" in request and request["profile"] != profile:
        raise ValueError("Requested profile conflicts with the prior Maestro receipt")
    request["profile"] = profile
    path = root / str(source["point"]) / source["test"] / "psf"
    return {"kind": "maestro_receipt", **source, "prior_job_id": job["id"], "path": str(path)}


def _post_sim_source(request, job, observation, ctx, points_by_test) -> dict:
    if "history" in request:
        raise ValueError("An extracted post-simulation receipt uses test, analysis and point index")
    ref = observation["data"]["post_report"]
    if ref["kind"] != "post_report" or (ref["job_id"], ref["run_id"]) != (job["id"], job["run_id"]):
        raise ValueError("Post-simulation report belongs to another producer")
    report = read_json_artifact(ctx, ref)
    analysis = _analysis_kind(request["analysis"])
    matches = [sim for sim in report["simulations"] if sim["representation"] == "extracted"
               and sim["point"]["analysis"] == analysis
               and ("test" not in request or sim["point"]["test"] == request["test"])]
    tests = {sim["point"]["test"] for sim in matches}
    if len(tests) > 1:
        raise ValueError("Specify a test for this post-simulation receipt")
    anchor = points_by_test.get(next(iter(tests), None))
    if anchor:
        same_conditions = [sim for sim in matches if all(sim["point"][key] == anchor[key]
                           for key in ("corner", "coordinates", "conditions_sha256"))]
        if len(same_conditions) != 1:
            raise ValueError(f"Post-simulation test {anchor['test']!r} needs one {analysis} result at "
                             f"corner {anchor['corner']!r} and coordinates {anchor['coordinates']!r} "
                             "with matching stimulus and model conditions")
        sim = same_conditions[0]
    else:
        index = request["point"] - 1
        if index >= len(matches):
            raise ValueError("Post-simulation receipt has no such extracted test, analysis or point")
        sim = matches[index]
        points_by_test[sim["point"]["test"]] = sim["point"]
    phase = sim["phase"]
    if phase["state"] != "completed" or phase["termination_verified"] is not True or phase["exit_code"] != 0:
        raise ValueError("Post-simulation point did not complete successfully")
    design = {key: sim["design"][key] for key in ("lib", "cell", "view")}
    if any(key in request and request[key] != value for key, value in design.items()):
        raise ValueError("Requested identity conflicts with the post-simulation report")
    phase_outputs = [item for item in phase["outputs"]
                     if (item["job_id"], item["run_id"]) == (job["id"], job["run_id"])]
    raw_files = [item for item in sim["raw_results"] if item["kind"] == "psfascii" and item in phase_outputs]
    if analysis == "stb":
        raw_files = [item for item in raw_files if PurePosixPath(item["path"]).name not in STB_MARGIN_FILES]
        if raw_files:
            # The producer's STB index identifies which collected file carries a curve.
            paths = [PurePosixPath(item["path"]) for item in raw_files]
            index_paths = {path.with_name("logFile").as_posix() for path in paths}
            indexes = [item for item in phase_outputs if item["kind"] == "psf_index" and {item["path"]} == index_paths]
            if len(indexes) == 1:
                index = read_artifact(ctx, indexes[0], limit=1024 * 1024)
                entries = PSF_ANALYSIS_ENTRY.findall(index.decode("utf-8", errors="replace"))
                curves = {filename for kind, filename in entries if kind == "stb"}
                raw_files = [item for item, path in zip(raw_files, paths, strict=True) if path.name in curves]
    if len(raw_files) != 1:
        raise ValueError("Post-simulation point must reference one exact collected PSF ASCII analysis file")
    raw = raw_files[0]
    return {"kind": "post_sim_receipt", **design, "test": sim["point"]["test"],
            "prior_job_id": job["id"], "point": request["point"], "point_key": sim["point"],
            "path": str(artifact_root(ctx, raw) / raw["path"]), "source_sha256": raw["sha256"]}


def _plot_expression(name):
    if _LOOP_GAIN.fullmatch(name):
        return "stb", "loopGain", None, None, False
    wrapper = _COMPONENT.fullmatch(name)
    expression = wrapper[2].strip() if wrapper else name
    match = _RATIO.fullmatch(expression)
    if match is None:
        if wrapper or re.match(r'V[FT]\s*\(', expression, re.I):
            raise ValueError(f"Unsupported waveform expression {name!r}; use a voltage trace or AC voltage ratio")
        return None
    kind = "ac" if match["domain"].upper() == "F" else "tran"
    if kind == "tran" and (wrapper or match["reference"]):
        raise ValueError("Use VT alone for time-domain voltage traces")
    component = None if wrapper is None else {
        "db20": "magnitude", "phasedeg": "wrapped_phase", "phase": "phase", "phasedegunwrapped": "phase",
    }[wrapper[1].lower()]
    return kind, match["node"], match["reference"], component, True


def _analysis_kind(analysis):
    return analysis.rsplit("-", 1)[-1] if analysis else analysis


def _plot_groups(request, psf_path=None):
    file_analysis = _PSF_ANALYSIS.search(PurePosixPath(psf_path).name) if psf_path else None
    default_analysis = request.get("analysis", file_analysis[1] if file_analysis else "tran")
    groups = {}
    for label in request["signals"]:
        qualifier = _QUALIFIED.fullmatch(label.strip())
        expression = _plot_expression(qualifier[2]) if qualifier else None
        test = request.get("test")
        if expression:
            if "psf_dir" in request or qualifier[1] in {".", ".."}:
                raise ValueError("Test-qualified signals require a Maestro selector or a producer receipt")
            test = qualifier[1]
        else:
            expression = _plot_expression(label.strip())
        analysis, node, reference, component, voltage = expression or (default_analysis, label, None, None, False)
        if expression and _analysis_kind(default_analysis) == analysis:
            analysis = default_analysis
        groups.setdefault((test, analysis), []).append({
            "label": label, "signal": node, "reference": reference, "component": component, "voltage": voltage,
        })
    reads = []
    for (test, analysis), signals in groups.items():
        native_names = list(dict.fromkeys(name for row in signals for name in (row["signal"], row["reference"]) if name))
        reads.append({"test": test, "analysis": analysis, "signals": native_names, "selections": signals})
    vectors = exported = 0
    for row in reads:
        frequency = _is_frequency(row["analysis"])
        responses = {(selection["signal"], selection["reference"]) for selection in row["selections"]}
        vectors += max(len(row["signals"]), len(responses)) * (2 if frequency else 1)
        exported += sum(2 if frequency and selection["component"] is None else 1 for selection in row["selections"])
    if max(vectors, exported) * request["max_points"] > 100_000:
        raise ValueError("Waveform vectors exceed the 100000 sample budget")
    return reads


def _path_source(request, ctx):
    path = Path(request["psf_dir"])
    if not path.exists():
        return {"kind": "remote_psf", "path": str(path)}
    local = path.resolve(strict=True)
    roots = [Path.cwd(), ctx.work_dir, getattr(ctx.settings, "data_dir", ctx.work_dir)]
    if getattr(ctx.settings, "bridge_root", None):
        roots.append(Path(ctx.settings.bridge_root))
    roots.extend(Path(p).expanduser() for p in os.getenv("VB_SAFE_ROOTS", "").split(os.pathsep) if p)
    allowed = {Path(root).resolve() for root in roots}
    if not any(root.parent != root and local.is_relative_to(root) for root in allowed):
        raise ValueError("Local PSF path is outside the project and configured artifact roots")
    if not local.is_file() and not local.is_dir():
        raise ValueError("Local PSF source must be a regular file or directory")
    return {"kind": "local_psf", "path": str(local)}


def bind_waveform_plot(request: Mapping[str, Any], ctx: ToolContext) -> dict[str, Any]:
    """Resolve every analysis against one authenticated producer or explicit source."""
    bound = dict(request)
    path_source = _path_source(bound, ctx) if "psf_dir" in bound else None
    groups = _plot_groups(bound, path_source["path"] if path_source else None)
    if "prior_job_id" in bound:
        if ctx.artifact_job is None:
            raise ValueError("Trusted prior job lookup is unavailable")
        try:
            job = ctx.artifact_job(bound["prior_job_id"])
            obs = job.get("observation") or {}
            if (job["id"] != bound["prior_job_id"] or job["status"] != "succeeded"
                    or obs.get("execution_status") != "succeeded" or obs.get("evidence_level") != "native"
                    or job["tool"] not in {"virtuoso_maestro", "eda_post_simulate"}):
                raise ValueError("prior_job_id must identify a finished native Maestro or post-simulation job")
            resolved = {}
            points_by_test = {}
            for group in groups:
                selection = {**bound, "analysis": group["analysis"]}
                if group["test"] is not None:
                    selection["test"] = group["test"]
                source = (_maestro_source(selection, job, obs) if job["tool"] == "virtuoso_maestro"
                          else _post_sim_source(selection, job, obs, ctx, points_by_test))
                group["source"] = source
                key = (group["analysis"], source["test"], source["path"])
                existing = resolved.setdefault(key, group)
                if existing is not group:
                    existing["selections"].extend(group["selections"])
                    existing["signals"] = list(dict.fromkeys(existing["signals"] + group["signals"]))
                if "profile" in selection:
                    bound["profile"] = selection["profile"]
            groups = list(resolved.values())
            if job["tool"] == "virtuoso_maestro" and obs["data"].get("managed_generation_released") is True:
                bound["_waveform_released_instance"] = obs["data"]["instance"]
        except (KeyError, TypeError) as exc:
            raise ValueError("Missing or malformed prior waveform job receipt") from exc
    elif path_source:
        for group in groups:
            group["source"] = path_source
    else:
        identity = {key: bound[key] for key in (*_MAESTRO_KEYS, "point")}
        for group in groups:
            group["source"] = {"kind": "maestro_selector", **identity, "test": group["test"]}
    source = groups[0]["source"]
    bound.update(_waveform_source=source, _waveform_groups=groups)
    if source["kind"] in {"local_psf", "post_sim_receipt"}:
        bound["_local_psf"] = source["path"]
    return bound


def _is_frequency(analysis):
    return _analysis_kind(analysis) in {"ac", "stb"}


def _bode_traces(matched, x, magnitude, phase, count, source_unit=None):
    if (len(x) < 2 or len(x) != len(magnitude) or len(x) != len(phase)
            or x[0] <= 0 or any(a >= b for a, b in zip(x, x[1:]))
            or any(not math.isfinite(value) for vector in (x, magnitude, phase) for value in vector)):
        raise ValueError("Bode trace requires finite values on a positive, strictly increasing Hz axis")
    return {quantity: {"matched_name": matched, "x": x, "y": values, "x_name": "frequency",
                       "x_unit": "Hz", "y_unit": unit, "source_points": count, "source_unit": source_unit}
            for quantity, values, unit in (("magnitude", magnitude, "dB"), ("phase", phase, "deg"))}


def _bode_budget(responses, limit):
    if len(responses) * limit * 2 > 100_000:
        raise ValueError("Magnitude and phase exceed the 100000 sample budget")


def _read_ascii_plot(path, analysis, signals, limit, responses):
    from virtuoso_bridge.spectre.parsers import parse_spectre_psf_ascii
    from virtuoso_bridge.spectre.waveforms import analysis_for_psf_path, local_waveform_file, validate_waveform_limits
    from .post_sim import PSF_POINT_LIMIT, _axis_values, _phasors, bode_components

    analysis = analysis_for_psf_path(str(path), analysis)
    target = local_waveform_file(path, analysis)
    if target.resolve() != target:
        raise ValueError("Local PSF analysis file must be canonical")
    frequency = _is_frequency(analysis)
    if frequency:
        _bode_budget(responses, limit)
    else:
        validate_waveform_limits(analysis, signals, limit)
    result = parse_spectre_psf_ascii(target, max_bytes=PSF_POINT_LIMIT, include_hash=True)
    if not result.ok:
        raise ValueError(f"Cannot read PSF ASCII {target.name}: " + "; ".join(result.errors or ["no results"]))
    declared = result.metadata.get("psf_header", {}).get("analysis type")
    if declared not in (None, _analysis_kind(analysis) if frequency else analysis, analysis):
        raise ValueError(f"PSF ASCII declares {declared!r}, expected {analysis}")
    sweep = result.metadata.get("psf_sweep", {})
    if not frequency:
        return _read_ascii_real_plot(target, analysis, signals, limit, result, sweep)
    axis = sweep.get("name")
    if not axis or axis not in result.data:
        raise ValueError("PSF ASCII file has no frequency axis")
    if axis.lower() not in {"freq", "frequency"} and sweep.get("unit") != "Hz":
        raise ValueError("PSF ASCII sweep is not in Hz")
    frequency = _axis_values(result.data, axis, "Hz", sweep)
    count = len(frequency)
    samples = min(count, limit)
    if samples < 2:
        raise ValueError("Frequency-domain result has fewer than two points")
    indices = [k * (count - 1) // (samples - 1) for k in range(samples)]
    available = set(result.data) - {axis}
    channels = {}
    for signal in signals:
        alternate = signal[1:] if signal.startswith("/") else "/" + signal
        matched = signal if signal in available else alternate
        if matched not in available:
            raise ValueError(f"Missing signal {signal!r} in {target.name}")
        phasors = _phasors(result.data[matched], signal)
        if len(phasors) != count:
            raise ValueError(f"Signal {signal!r} does not cover the frequency sweep")
        channels[signal] = matched, phasors, sweep.get("signal_units", {}).get(matched)
    traces = []
    sampled_frequency = [frequency[i] for i in indices]
    for signal, reference in responses:
        matched, phasors, unit = channels[signal]
        if reference is not None:
            input_name, operand, input_unit = channels[reference]
            if unit != "V" or input_unit != "V" or any(value == 0 for value in operand):
                raise ValueError("AC voltage ratio requires two voltage waveforms with a nonzero reference")
            phasors = [output / stimulus for output, stimulus in zip(phasors, operand, strict=True)]
            matched = f"{matched}/{input_name}"
        magnitude, phase = bode_components(phasors)
        traces.append(_bode_traces(matched, sampled_frequency, [magnitude[i] for i in indices],
                                  [phase[i] for i in indices], count, unit))
    return {"source": str(target), "analysis": analysis, "responses": traces,
            "source_sha256": result.metadata["sha256"], "resolution": "path"}


def _read_ascii_real_plot(path, analysis, signals, limit, result, sweep):
    from virtuoso_bridge.spectre.waveforms import WaveformRead, _axis, _validated_trace

    axis, unit = _axis(analysis, sweep.get("name"), sweep.get("unit"))
    times = result.data.get(axis, result.data.get(axis.upper()))
    if not isinstance(times, list) or len(times) < 2:
        raise ValueError("PSF ASCII waveform needs at least two sweep samples")
    available = sorted(set(result.data) - {axis, axis.upper()})
    count = len(times)
    samples = min(count, limit)
    indices = [index * (count - 1) // (samples - 1) for index in range(samples)]
    traces = {}
    for signal in signals:
        alternate = signal[1:] if signal.startswith("/") else "/" + signal
        matched = signal if signal in available else alternate
        if matched not in available:
            raise ValueError(f"Missing signal {signal!r} in {path.name}")
        values = result.data[matched]
        if not isinstance(values, list) or len(values) != count:
            raise ValueError(f"Signal {signal!r} does not cover the sweep axis")
        try:
            traces[signal] = _validated_trace(matched, [float(times[i]) for i in indices],
                                              [float(values[i]) for i in indices], axis, unit,
                                              sweep.get("signal_units", {}).get(matched), count)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Signal {signal!r} has no complete real waveform") from exc
    return asdict(WaveformRead(str(path), analysis, traces, available, result.metadata["sha256"]))


def _local_waveforms(source, request, ctx, timeout):
    path = Path(source["path"])
    analysis, signals, limit = request.get("analysis"), request["signals"], request["max_points"]
    responses = request["responses"]
    try:
        return _read_ascii_plot(path, analysis, signals, limit, responses)
    except ModuleNotFoundError as exc:
        bridge_src = (
            ctx.settings.resolved_bridge_src()
            if hasattr(ctx.settings, "resolved_bridge_src")
            else (Path(ctx.settings.bridge_src) if getattr(ctx.settings, "bridge_src", None) else None)
        )
        if bridge_src is None and getattr(ctx.settings, "bridge_root", None):
            cand = Path(ctx.settings.bridge_root) / "src"
            if cand.is_dir():
                bridge_src = cand
        if exc.name == "virtuoso_bridge" or (exc.name or "").startswith("virtuoso_bridge."):
            if bridge_src is None or not Path(bridge_src).is_dir():
                from .virtuoso.transport import VIRTUOSO_BRIDGE_INSTALL_HINT

                raise ValueError(VIRTUOSO_BRIDGE_INSTALL_HINT) from exc
        else:
            raise
        bridge_python = (
            ctx.settings.resolved_bridge_python()
            if hasattr(ctx.settings, "resolved_bridge_python")
            else Path(getattr(ctx.settings, "bridge_python", None) or sys.executable)
        )
        completed = subprocess.run([str(bridge_python), "-B", "-c", _ASCII_SCRIPT,
                                    json.dumps([str(path), analysis, signals, limit, responses])],
                                    env={**os.environ, "PYTHONPATH": os.pathsep.join((
                                        str(Path(__file__).resolve().parents[1]), str(bridge_src)
                                    ))},
                                   capture_output=True, timeout=timeout, text=True)
        if completed.returncode:
            raise ValueError("Local PSF read failed: " + completed.stderr.strip()[-300:]) from exc
        return json.loads(completed.stdout)


def _native_ac_waveform_skill(candidates, analysis, signals, limit, exact_result, responses):
    from .maestro_setup import q

    names = " ".join(map(q, signals))
    requests = " ".join(f'list({q(signal)} {q(reference) if reference is not None else "nil"})'
                        for signal, reference in responses)
    path_check = q(r"^/[A-Za-z0-9_.+/ -]{1,1023}\z")
    canonical = q("""/usr/bin/test "$(/usr/bin/realpath -e -- '%s')" = '%s'""")
    result_name = exact_result or analysis
    match = f'get_pname(r)=={q(result_name)}'
    alias = (f'unless(selected aliases=setof(r available symbolp(r) && rexMatchp("-{result_name}$" get_pname(r))) '
             'when(length(aliases)==1 selected=car(aliases)))' if result_name in {"ac", "stb"} and not exact_result else "")
    program = f'''
let((pathRx directory dir resolution available selected aliases out wave signal matched alternate
     xv mv pv xunit xname yunit defaultUnit count n k idx xs mags phases x m p good
     channels reference parts denominator)
  pathRx=pcreCompile({path_check})
  foreach(entry {candidates}
    dir=if(listp(entry) then car(entry) else entry)
    when(!directory && dir && pcreExecute(pathRx dir) && isDir(dir) &&
         system(sprintf(nil {canonical} dir dir))==0
      directory=dir resolution=if(listp(entry) then cadr(entry) else "path")))
  if(!directory then list("psf_directory_missing_or_outside_roots") else
    available=results(?resultsDir directory)
    selected=car(setof(r available symbolp(r) && {match}))
    {alias}
    if(!selected || !getResult(?result selected ?resultsDir directory)
      then list("analysis_missing_or_ambiguous" directory)
      else
        channels=makeTable('channels nil)
        foreach(signal list({names})
          alternate=if(substring(signal 1 1)=="/" then substring(signal 2) else strcat("/" signal))
          wave=nil defaultUnit=nil
          foreach(candidate list(signal alternate)
            unless(drIsWaveform(wave)
              matched=candidate
              defaultUnit=nil
              wave=car(errset(getData(candidate ?result selected ?resultsDir directory) nil))
              unless(drIsWaveform(wave)
                defaultUnit="V"
                wave=car(errset(v(candidate ?result selected ?resultsDir directory) nil)))
              unless(drIsWaveform(wave)
                defaultUnit="A"
                wave=car(errset(i(candidate ?result selected ?resultsDir directory) nil)))))
          when(drIsWaveform(wave)
            yunit=or(car(errset(drGetWaveformYVec(wave)~>units nil)) defaultUnit)
            channels[signal]=list(wave matched yunit)))
        foreach(response list({requests})
          signal=car(response) reference=cadr(response)
          parts=channels[signal]
          wave=car(parts) matched=cadr(parts) yunit=caddr(parts)
          when(reference
            denominator=channels[reference]
            if(yunit=="V" && caddr(denominator)=="V" && ymin(mag(car(denominator)))>0
              then
                matched=strcat(matched "/" cadr(denominator))
                wave=car(errset(wave / car(denominator) nil))
              else wave=nil))
          good=nil
          when(drIsWaveform(wave)
            xv=drGetWaveformXVec(wave) count=drVectorLength(xv)
            xunit=car(errset(xv~>units nil)) xname=car(errset(xv~>name nil))
            when(count>=2 && (!xunit || xunit=="Hz") &&
                 (xunit=="Hz" || !xname || member(xname list("freq" "frequency"))) && ymin(mag(wave))>0
              mv=drGetWaveformYVec(db20(mag(wave)))
              pv=drGetWaveformYVec(phaseDegUnwrapped(wave))
              good=count==drVectorLength(mv) && count==drVectorLength(pv)
              n=min(count {limit}) xs=nil mags=nil phases=nil
              when(good
                for(k 0 n-1
                  idx=fix(1.0*k*(count-1)/(n-1))
                  x=drGetElem(xv idx) m=drGetElem(mv idx) p=drGetElem(pv idx)
                  if(realp(x) && realp(m) && realp(p) then
                    xs=cons(sprintf(nil "%.17g" float(x)) xs)
                    mags=cons(sprintf(nil "%.17g" float(m)) mags)
                    phases=cons(sprintf(nil "%.17g" float(p)) phases)
                  else good=nil)))))
          out=cons(if(good then list(signal matched count reverse(xs) reverse(mags) reverse(phases) yunit)
                        else list(signal "missing_or_invalid_frequency_waveform")) out))
        list("ok" directory get_pname(selected) reverse(out) resolution))))
'''
    return " ".join(line.strip() for line in program.splitlines() if line.strip())


def _read_native_ac(client, candidates, analysis, signals, responses, *, limit, timeout, exact_result):
    from virtuoso_bridge.spectre.waveforms import WaveformBridgeError, remote_psf_directory
    from virtuoso_bridge.virtuoso.skill_output import is_single_complete_skill_list, parse_sexpr

    _bode_budget(responses, limit)
    program = _native_ac_waveform_skill(candidates, analysis, signals, limit, exact_result, responses)
    reply = client.execute_skill(program, timeout=timeout, retry_connect=False)
    if not reply.ok or reply.errors:
        raise WaveformBridgeError(reply)
    raw = (reply.output or "").strip()
    if len(raw) > 6_000_000 or not is_single_complete_skill_list(raw):
        raise ValueError("Native frequency-domain read returned an incomplete or oversized record")
    record = parse_sexpr(raw)
    if not isinstance(record, list) or len(record) != 5 or record[0] != "ok":
        raise ValueError(f"Native frequency-domain waveform read: {str(record)[:300]}")
    _, source, selected, rows, resolution = record
    if (not isinstance(selected, str) or _analysis_kind(selected) != _analysis_kind(analysis)
            or exact_result and selected != exact_result
            or (not exact_result and selected != analysis and not selected.endswith("-" + analysis))
            or remote_psf_directory(source) != source or resolution not in {"path", "maestro_point"}
            or not isinstance(rows, list) or len(rows) != len(responses)):
            raise ValueError("Malformed native frequency-domain source identity or signal coverage")
    traces = []
    for (signal, reference), row in zip(responses, rows, strict=True):
        if not isinstance(row, list) or len(row) not in {6, 7} or row[0] != signal:
            raise ValueError(f"Missing or invalid native frequency-domain waveform for {signal!r}")
        _, matched, count, x, magnitude, phase, *units = row
        alternate = signal[1:] if signal.startswith("/") else "/" + signal
        expected = {signal, alternate}
        if reference is not None:
            alternate_ref = reference[1:] if reference.startswith("/") else "/" + reference
            expected = {f"{node}/{ref}" for node in expected for ref in (reference, alternate_ref)}
        try:
            count = int(count)
            if matched not in expected or count < 2 or len(x) != min(limit, count):
                raise ValueError
            parts = _bode_traces(matched, list(map(float, x)), list(map(float, magnitude)), list(map(float, phase)),
                                 count, units[0] if units else None)
        except (ValueError, TypeError) as exc:
            raise ValueError(f"Invalid frequency-domain waveform for {signal!r}") from exc
        traces.append(parts)
    return {"source": source, "analysis": selected, "responses": traces, "resolution": resolution, "source_sha256": None}


def _native_waveforms(client, source, request, timeout):
    from virtuoso_bridge.spectre.waveforms import (analysis_for_psf_path, psf_result_for_path, read_native_waveforms,
                                                   remote_psf_candidates, remote_psf_directory)
    from virtuoso_bridge.virtuoso.maestro.reader.runs import maestro_psf_candidates

    path = source.get("path")
    analysis = request.get("analysis")
    if path:
        analysis = analysis_for_psf_path(path, analysis)
        candidates = remote_psf_candidates(path, trusted_receipt=source["kind"] == "maestro_receipt")
    else:
        candidates = maestro_psf_candidates(**{key: source[key] for key in (*_MAESTRO_KEYS, "point", "test")})
    exact = psf_result_for_path(path) if path else None
    if _is_frequency(analysis):
        result = _read_native_ac(client, candidates, analysis, request["signals"], request["responses"],
                                 limit=request["max_points"], timeout=timeout, exact_result=exact)
    else:
        result = asdict(read_native_waveforms(client, candidates, analysis, request["signals"],
                                              max_points=request["max_points"], timeout=timeout, exact_result=exact))
    if path and result["source"] != remote_psf_directory(path):
        raise ValueError("Native waveform source did not match the requested PSF directory")
    if source["kind"] == "maestro_selector" and result["resolution"] != "maestro_point" and PurePosixPath(result["source"]).parts[-8:] != (
            source["cell"], source["view"], "results", "maestro", source["history"], str(source["point"]),
            source["test"], "psf"):
        raise ValueError("Native waveform source did not match the requested Maestro point")
    return result


def _signal_metrics(trace: dict) -> dict:
    x, y = trace["x"], trace["y"]
    low, high = min(y), max(y)
    span = high - low
    if not math.isfinite(span) or not math.isfinite(x[-1] - x[0]):
        raise ValueError("Waveform axis exceeds the numeric range")
    mid = low + span / 2
    crossings = []
    if span and trace["x_unit"] in {"s", "sec"}:
        for (x0, x1), (y0, y1) in zip(zip(x, x[1:]), zip(y, y[1:])):
            if y0 < mid <= y1:
                crossing = x0 + (x1 - x0) * ((mid - y0) / (y1 - y0))
                if not crossings or crossing > crossings[-1]:
                    crossings.append(crossing)
    frequency = (len(crossings) - 1) / (crossings[-1] - crossings[0]) if len(crossings) > 1 else None
    return {"min": low, "max": high, "pk_pk": span, "midpoint": mid,
            "mid_crossing_frequency_hz": frequency if frequency is None or math.isfinite(frequency) else None,
            "rising_mid_crossings": len(crossings), "unit": trace["y_unit"], "x_unit": trace["x_unit"],
            "source_points": trace["source_points"], "exported_points": len(x),
            "downsampled": trace["source_points"] > len(x), "matched_name": trace["matched_name"]}


def _context_traces(waveform: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
    traces = waveform.get("traces", waveform.get("waveforms", waveform)) if isinstance(waveform, Mapping) else {}
    if isinstance(traces, Mapping) and "x" in traces and "y" in traces:
        return {str(waveform.get("signal", "waveform")): traces}
    return {str(name): trace for name, trace in traces.items()
            if isinstance(trace, Mapping) and isinstance(trace.get("x"), Sequence)
            and isinstance(trace.get("y"), Sequence)} if isinstance(traces, Mapping) else {}


def _context_metric(source: Mapping[str, Any], name: str, groups: tuple[str, ...]) -> float | None:
    direct = source.get(name)
    if isinstance(direct, (int, float)) and not isinstance(direct, bool) and math.isfinite(float(direct)):
        return float(direct)
    for group_name in groups:
        group = source.get(group_name, {})
        if not isinstance(group, Mapping):
            continue
        candidate = group
        if name not in group:
            candidate = next((value for value in group.values() if isinstance(value, Mapping) and name in value), None)
        if isinstance(candidate, Mapping):
            value = candidate.get(name)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)):
                return float(value)
    return None


def _context_crossing(x: Sequence[float], y: Sequence[float], level: float, *, falling: bool = True) -> float | None:
    for index, (left, right) in enumerate(zip(y, y[1:])):
        crossed = left >= level > right if falling else left <= level < right
        if crossed:
            fraction = (level - left) / (right - left) if right != left else 0.0
            x0, x1 = x[index], x[index + 1]
            if x0 > 0 and x1 > 0:
                lx = math.log10(x0) + fraction * (math.log10(x1) - math.log10(x0))
                return 10 ** lx
            return x0 + fraction * (x1 - x0)
    return None


def _summarize_waveform_for_context_impl(waveform: Mapping[str, Any], *, signal: str | None = None,
                                         analysis: str | None = None) -> dict[str, Any]:
    """Return scalar waveform facts while keeping raw samples on disk."""
    source = waveform if isinstance(waveform, Mapping) else {}
    aliases = {"bw_3db_hz": ("bandwidth_3db_hz",), "overshoot_pct": ("overshoot_percent",),
               "slew_rate_pos_vus": ("slew_rate_vus",), "slew_rate_neg_vus": ("slew_rate_negative_vus",)}
    summary = {}
    for name in ("dc_gain_db", "bw_3db_hz", "ugbw_hz", "phase_margin_deg", "gain_margin_db",
                 "overshoot_pct", "settling_time_s", "slew_rate_pos_vus", "slew_rate_neg_vus"):
        summary[name] = _context_metric(source, name, ("bode_metrics", "step_metrics"))
        if summary[name] is None:
            summary[name] = next((_context_metric(source, alias, ("bode_metrics", "step_metrics")) for alias in aliases.get(name, ())
                                  if _context_metric(source, alias, ("bode_metrics", "step_metrics")) is not None), None)
    flags = source.get("anomaly_flags", {})
    flags = flags if isinstance(flags, Mapping) else {}
    summary["anomaly_flags"] = {name: bool(flags.get(name, False))
                                for name in ("clipping", "ringing", "non_monotonic", "rail_pinned")}
    traces = _context_traces(source)
    selected = [(str(signal), traces[str(signal)])] if signal is not None and str(signal) in traces else list(traces.items())
    for _, trace in selected:
        try:
            x, y = [float(value) for value in trace["x"]], [float(value) for value in trace["y"]]
            if len(x) < 2 or len(x) != len(y) or any(not math.isfinite(value) for value in (*x, *y)):
                continue
        except (TypeError, ValueError):
            continue
        x_unit, y_unit = str(trace.get("x_unit", "")).casefold(), str(trace.get("y_unit", "")).casefold()
        if x_unit in {"hz", "khz"} and y_unit in {"db", "decibel", "decibels"}:
            if summary["dc_gain_db"] is None:
                summary["dc_gain_db"] = y[0]
            summary["bw_3db_hz"] = summary["bw_3db_hz"] or _context_crossing(x, y, y[0] - 3)
            summary["ugbw_hz"] = summary["ugbw_hz"] or _context_crossing(x, y, 0)
        if x_unit in {"s", "sec", "second", "seconds"} and y_unit in {"v", "volt", "volts"}:
            tail = max(1, len(y) // 20)
            initial, target = median(y[:tail]), median(y[-tail:])
            span = target - initial
            if span:
                normalized = [(value - initial) / span for value in y]
                out = [index for index, value in enumerate(normalized) if not 0.98 <= value <= 1.02]
                summary["settling_time_s"] = summary["settling_time_s"] or (x[out[-1] + 1] - x[0] if out and out[-1] + 1 < len(x) else 0.0)
                extreme = max(normalized) if span > 0 else min(normalized)
                summary["overshoot_pct"] = summary["overshoot_pct"] or max(0.0, (extreme - 1) * 100)
            slopes = [(right - left) / (x1 - x0) * 1e-6 for x0, x1, left, right in zip(x, x[1:], y, y[1:]) if x1 != x0]
            if slopes:
                summary["slew_rate_pos_vus"] = summary["slew_rate_pos_vus"] or max(0.0, max(slopes))
                summary["slew_rate_neg_vus"] = summary["slew_rate_neg_vus"] or min(0.0, min(slopes))
            changes = [right - left for left, right in zip(normalized, normalized[1:])] if span else []
            turns = sum(left * right < 0 for left, right in zip(changes, changes[1:]))
            summary["anomaly_flags"]["ringing"] |= turns >= 4 and bool(span)
            summary["anomaly_flags"]["non_monotonic"] |= turns > 0
            low, high = min(y), max(y)
            summary["anomaly_flags"]["rail_pinned"] |= not span or sum(value in {low, high} for value in y) >= 0.9 * len(y)
            summary["anomaly_flags"]["clipping"] |= sum(value in {low, high} for value in y) >= 0.2 * len(y)
    return summary


def summarize_waveform_for_context(waveform: Mapping[str, Any], *, signal: str | None = None,
                                   analysis: str | None = None) -> dict[str, Any]:
    """Return the bounded scalar context contract without raw waveform points."""
    return _summarize_waveform_for_context_impl(waveform, signal=signal, analysis=analysis)


def _slice_waveform_window_impl(waveform: Mapping[str, Any], start: float | None = None,
                                stop: float | None = None, *, t_start: float | None = None,
                                t_stop: float | None = None, f_start: float | None = None,
                                f_stop: float | None = None, max_points: int = 256) -> dict[str, Any]:
    """Return a bounded point window only when an explicit axis interval is requested."""
    choices = [("time", t_start, t_stop), ("frequency", f_start, f_stop)]
    chosen = next(((axis, low, high) for axis, low, high in choices if low is not None or high is not None), None)
    if chosen is None:
        if start is None or stop is None:
            raise ValueError("slice requires an explicit bounded start and stop")
        chosen = ("axis", start, stop)
    axis, low, high = chosen
    if low is None or high is None or not math.isfinite(float(low)) or not math.isfinite(float(high)) or low > high:
        raise ValueError("slice bounds must be finite and ordered")
    if type(max_points) is not int or not 1 <= max_points <= 4096:
        raise ValueError("max_points must be an integer from 1 to 4096")
    output: dict[str, Any] = {"axis": axis, "start": float(low), "stop": float(high), "max_points": max_points, "traces": {}}
    for name, trace in _context_traces(waveform).items():
        try:
            points = [(float(x), float(y)) for x, y in zip(trace["x"], trace["y"], strict=True)
                      if float(low) <= float(x) <= float(high)]
        except (TypeError, ValueError):
            continue
        if len(points) > max_points:
            indices = [index * (len(points) - 1) // (max_points - 1) for index in range(max_points)] if max_points > 1 else [0]
            points = [points[index] for index in indices]
        output["traces"][name] = {"x": [point[0] for point in points], "y": [point[1] for point in points],
                                  "x_unit": trace.get("x_unit"), "y_unit": trace.get("y_unit"),
                                  "source_points": len(points)}
    return output


def slice_waveform_window(waveform: Mapping[str, Any], start: float | None = None,
                          stop: float | None = None, *, t_start: float | None = None,
                          t_stop: float | None = None, f_start: float | None = None,
                          f_stop: float | None = None, max_points: int = 256) -> dict[str, Any]:
    """Return points only for an explicitly bounded time or frequency window."""
    return _slice_waveform_window_impl(waveform, start, stop, t_start=t_start, t_stop=t_stop,
                                       f_start=f_start, f_stop=f_stop, max_points=max_points)


def _interpolate_edge(y, edge):
    if edge is None:
        return None
    i, fraction = edge
    return (1 - fraction) * y[i] + fraction * y[i + 1]


def _stb_gain_margin(magnitude, phase):
    """Find the smallest gain margin at the positive-real-axis crossings."""
    crossing_gains = []
    for i, (a, b) in enumerate(zip(phase, phase[1:])):
        low, high = sorted((a, b))
        first = 360 * math.ceil(low / 360)
        last = 360 * math.floor(high / 360)
        if first > last:
            continue
        if a == b:
            crossing_gains.extend(magnitude[i:i + 2])
        else:
            crossing_gains.extend(_interpolate_edge(magnitude, (i, (level - a) / (b - a)))
                                  for level in (first, last))
    return -max(crossing_gains) if crossing_gains else None


def _bode_metrics(parts, *, transfer, loop_gain):
    from .post_sim import level_crossings

    x, magnitude = parts["magnitude"]["x"], parts["magnitude"]["y"]
    phase = parts["phase"]["y"]
    if not (transfer or loop_gain):
        return {"low_frequency_magnitude_db": magnitude[0], "lowest_frequency_hz": x[0],
                "source_unit": parts["magnitude"]["source_unit"]}
    frequency = [math.log10(value) for value in x]
    crossings = list(level_crossings(magnitude, 0))
    unity = next((edge for edge, direction in crossings if direction == "falling"), None)
    at_unity = _interpolate_edge(phase, unity)
    metrics = {"dc_gain_db": magnitude[0], "dc_gain_sample_hz": x[0],
               "ugbw_hz": None if unity is None else 10 ** _interpolate_edge(frequency, unity),
               "phase_at_ugbw_deg": at_unity}
    if loop_gain:
        # Spectre's loopGain includes the feedback sign. The instability
        # boundary is +1, so its phase margin is referenced to zero degrees.
        margins = [{"frequency_hz": 10 ** _interpolate_edge(frequency, edge),
                    "phase_margin_deg": math.remainder(_interpolate_edge(phase, edge), 360),
                    "direction": direction} for edge, direction in crossings]
        limiting = min(margins, key=lambda row: abs(row["phase_margin_deg"]), default={})
        metrics.update(phase_margin_deg=limiting.get("phase_margin_deg"),
                       phase_margin_frequency_hz=limiting.get("frequency_hz"),
                       phase_margin_crossings=margins,
                       gain_margin_db=_stb_gain_margin(magnitude, phase))
    return metrics


def _step_edges(y):
    start = None
    for i, (a, b) in enumerate(zip(y, y[1:])):
        if b < 0.1:
            start = None
        elif a < 0.1:
            start = i, (0.1 - a) / (b - a)
        if start is not None and a < 0.9 <= b:
            return start, (i, (0.9 - a) / (b - a))
    return None, None


def _step_profile(trace, *, reference_start=None):
    if trace["x_unit"] not in {"s", "sec"} or trace["y_unit"] != "V":
        return None
    x, y = trace["x"], trace["y"]
    plateau = (x[-1] - x[0]) * 0.05
    after = [value for time, value in zip(x, y) if time >= x[-1] - plateau]
    if len(after) < 2:
        return None
    target = median(after)
    origin = 0
    if reference_start is None:
        samples = iter(y)
    else:
        origin = bisect_left(x, reference_start) - 1
        if origin < 1:
            return None
        samples = reversed(y[:origin + 1])
    anchor = y[origin]
    leading_tolerance = 0.02 * abs(target - anchor)
    before = list(takewhile(lambda value: abs(value - anchor) <= leading_tolerance, samples))
    if len(before) < 2:
        return None
    initial = median(before)
    span = target - initial
    tolerance = 0.02 * abs(span)
    if (not math.isfinite(span) or not tolerance
            or any(abs(value - initial) > tolerance for value in before)
            or any(abs(value - target) > tolerance for value in after)):
        return None
    normalized = [(value - initial) / span for value in y[origin:]]
    if not all(math.isfinite(value) for value in normalized):
        return None
    first, last = _step_edges(normalized)
    if first is None or last is None or any(value < 0.1 for value in normalized[last[0] + 1:]):
        return None
    window = x[origin:]
    start, end = _interpolate_edge(window, first), _interpolate_edge(window, last)
    if end <= start:
        return None
    if reference_start is None:
        # A dominant intermediate plateau can join two unrelated transitions.
        plateau_start = first[0] + 1
        for i in range(plateau_start + 1, last[0] + 1):
            if abs(normalized[i] - normalized[plateau_start]) > 0.02:
                plateau_start = i
            elif window[i] - window[plateau_start] > (end - start) / 2:
                return None
    return {"initial": initial, "target": target, "start": start, "end": end,
            "normalized": normalized, "origin": origin}


def _step_metrics(trace, profile, start, reference):
    x = trace["x"][profile["origin"]:]
    normalized = profile["normalized"]
    if not x[0] <= start <= profile["end"]:
        return None
    outside = max((i for i, value in enumerate(normalized) if not 0.98 <= value <= 1.02), default=-1)
    settled = None
    if 0 <= outside < len(x) - 1:
        boundary = 0.98 if normalized[outside] < 0.98 else 1.02
        fraction = (normalized[outside] - boundary) / (normalized[outside] - normalized[outside + 1])
        entered = _interpolate_edge(x, (outside, fraction))
        settled = max(0, entered - start)
    span = abs(profile["target"] - profile["initial"])
    slew = 0.8 * span * 1e-6 / (profile["end"] - profile["start"])
    return {"initial_v": profile["initial"], "final_v": profile["target"],
            "slew_rate_vus": slew if math.isfinite(slew) else None,
            "overshoot_percent": max(0, (max(value for t, value in zip(x, normalized) if t >= start) - 1) * 100),
            "settling_time_s": settled, "settling_band_fraction": 0.02,
            "reference_signal": reference, "reference_10_percent_s": start}


def _project_traces(result, group, response_keys):
    traces, bode, steps = {}, {}, {}
    if _is_frequency(result["analysis"]):
        responses = dict(zip(response_keys, result["responses"], strict=True))
        measured = set()
        for row in group["selections"]:
            label, node, reference, component = (row[key] for key in ("label", "signal", "reference", "component"))
            parts = responses[node, reference]
            if row["voltage"] and parts["magnitude"]["source_unit"] != "V":
                raise ValueError(f"VF requires a voltage waveform for {node!r}")
            if (node, reference) not in measured:
                loop_gain = _analysis_kind(result["analysis"]) == "stb" and node.lstrip("/").casefold() == "loopgain"
                bode[label] = _bode_metrics(parts, transfer=reference is not None, loop_gain=loop_gain)
                measured.add((node, reference))
            if component == "wrapped_phase":
                phase = parts["phase"]
                selected = {label: {**phase, "y": [math.remainder(angle, 360) for angle in phase["y"]]}}
            else:
                selected = ({label: parts[component]} if component else
                            {f"{label} {key}": trace for key, trace in parts.items()})
            if selected.keys() & traces.keys():
                raise ValueError("Requested waveforms produce duplicate plot labels")
            traces.update(selected)
    else:
        traces = {row["label"]: result["traces"][row["signal"]] for row in group["selections"]}
        for row in group["selections"]:
            if row["voltage"]:
                trace = traces[row["label"]]
                if (trace["y_unit"] != "V" or trace["x_unit"] not in {"s", "sec"}
                        or trace["x_name"].lower() not in {"time", "t"}):
                    raise ValueError(f"VT requires a voltage waveform with a time axis in seconds for {row['signal']!r}")
        if _analysis_kind(result["analysis"]) == "tran":
            stimulus = next((name for name, trace in traces.items()
                             if trace["matched_name"].lstrip("/") == "VINP"), None)
            input_profile = _step_profile(traces[stimulus]) if stimulus is not None else None
            if stimulus is not None and input_profile is None:
                return traces, bode, steps
            reference_start = input_profile["start"] if input_profile is not None else None
            for name, trace in traces.items():
                profile = input_profile if name == stimulus else _step_profile(trace, reference_start=reference_start)
                if profile:
                    start = profile["start"] if reference_start is None else reference_start
                    measurement = _step_metrics(trace, profile, start, stimulus or name)
                    if measurement:
                        steps[name] = measurement
    return traces, bode, steps


def _draw_png(path: Path, title: str, traces: dict, metrics: dict, x_scales: dict) -> None:
    from PIL import Image, ImageDraw, ImageFont

    width, panel_height = 1160, 273
    ink, muted, grid, curve = "#142234", "#43546b", "#cdd9e6", "#0058aa"
    canvas = Image.new("RGB", (width, 73 + panel_height * len(traces)), "#eaf0f6")
    draw = ImageDraw.Draw(canvas)
    try:
        headline = ImageFont.truetype("DejaVuSans-Bold.ttf", 25)
        heading = ImageFont.truetype("DejaVuSans-Bold.ttf", 17)
        font = ImageFont.truetype("DejaVuSans.ttf", 14)
    except OSError:
        headline = heading = font = ImageFont.load_default()

    def label(at, text, color=ink, face=font):
        while len(text) > 1 and draw.textlength(text, font=face) > width - at[0] - 28:
            text = text[:-2] + "…"
        draw.text(at, text, fill=color, font=face)

    label((25, 15), title, face=headline)
    label((25, 48), "Metrics use exported samples.", muted)
    for index, (name, trace) in enumerate(traces.items()):
        top = 72 + panel_height * index
        left, right, upper, lower = 142, width - 47, top + 73, top + 215
        draw.rectangle((17, top, width - 18, top + 259), fill="white", outline=grid)
        metric = metrics[name]
        unit = trace["y_unit"] or "unit unavailable"
        quantity = {"V": "Voltage", "A": "Current", "dB": "Magnitude", "deg": "Phase"}.get(unit, "Value")
        label((36, top + 12), f"{name}  ·  {quantity} ({unit})", face=heading)
        frequency = metric["mid_crossing_frequency_hz"]
        stats = f"Min {metric['min']:.5g}    Max {metric['max']:.5g}    Pk-pk {metric['pk_pk']:.5g}    "
        if frequency is not None:
            stats += f"Frequency {frequency:.5g} Hz    "
        stats += f"Samples {metric['exported_points']}/{metric['source_points']}"
        label((36, top + 38), stats, muted)
        x, y = trace["x"], trace["y"]
        x_scale = x_scales[name]
        plot_x = [math.log10(value) for value in x] if x_scale == "log" else x
        if plot_x[0] >= plot_x[-1]:
            raise ValueError("Waveform axis has no extent at the requested scale")
        low, high = metric["min"], metric["max"]
        if low == high:
            padding = abs(low) * 0.1 or 1.0
            low, high = low - padding, high + padding
        for tick in range(6):
            fraction = tick / 5
            xtick = left + round(fraction * (right - left))
            ytick = lower - round(fraction * (lower - upper))
            draw.line((xtick, upper, xtick, lower), fill=grid)
            draw.line((left, ytick, right, ytick), fill=grid)
            tick_value = plot_x[0] + fraction * (plot_x[-1] - plot_x[0])
            draw.text((xtick, lower + 5), f"{10 ** tick_value if x_scale == 'log' else tick_value:.4g}",
                      anchor="mt", fill=muted, font=font)
            draw.text((left - 9, ytick), f"{low + fraction * (high - low):.4g}", anchor="rm", fill=muted, font=font)
        draw.rectangle((left, upper, right, lower), outline=muted)
        points = [(left + round((a - plot_x[0]) / (plot_x[-1] - plot_x[0]) * (right - left)),
                   lower - round((b - low) / (high - low) * (lower - upper))) for a, b in zip(plot_x, y)]
        draw.line(points, fill=curve, width=2)
        x_label = trace["x_name"].capitalize() + (f" ({trace['x_unit']})" if trace["x_unit"] else "")
        draw.text(((left + right) // 2, lower + 25), x_label, anchor="mt", fill=ink, font=font)
    canvas.save(path, format="PNG")
    with Image.open(path) as readback:
        readback.verify()


def _csv_rows(traces):
    yield ("signal", "x", "y", "x_name", "x_unit", "y_unit")
    for name, trace in traces.items():
        for x, y in zip(trace["x"], trace["y"], strict=True):
            yield (name, str(x), str(y), trace["x_name"], trace["x_unit"] or "", trace["y_unit"] or "")


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _publish(directory: Path, title: str, traces: dict, summary: dict) -> list[dict]:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".waveforms-", dir=directory) as scratch:
        work = Path(scratch)
        csv_path = work / "waveforms.csv"
        png_path = work / "waveforms.png"
        summary_path = work / "waveform_summary.json"
        with csv_path.open("w", encoding="utf-8", newline="") as stream:
            csv.writer(stream).writerows(_csv_rows(traces))
        with csv_path.open(encoding="utf-8", newline="") as stream:
            if any(tuple(row) != expected for row, expected in zip(csv.reader(stream), _csv_rows(traces), strict=True)):
                raise ValueError("Waveform CSV readback mismatch")
        _draw_png(png_path, title, traces, summary["signal_metrics"], summary["x_scales"])
        summary["sha256"] = {path.name: _sha256(path) for path in (csv_path, png_path)}
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        files = [(png_path, "image", summary["sha256"][png_path.name]),
                 (csv_path, "waveform_csv", summary["sha256"][csv_path.name]),
                 (summary_path, "waveform_summary", _sha256(summary_path))]
        artifacts = []
        try:
            for path, kind, digest in files:
                target = directory / path.name
                os.link(path, target)
                artifacts.append({"path": str(target), "kind": kind, "sha256": digest})
        except OSError:
            for artifact in artifacts:
                Path(artifact["path"]).unlink()
            raise
    return artifacts


def perform_waveform_plot(client: Any, request: Mapping[str, Any], ctx: ToolContext,
                          directory: Path, timeout: float) -> Observation:
    """Extract exact numeric samples and publish files after CSV and PNG readback."""
    deadline = time.monotonic() + timeout
    try:
        if "_waveform_groups" not in request:
            request = bind_waveform_plot(validate_waveform_plot(request), ctx)
        source = request["_waveform_source"]
        if not request.get("_local_psf") and client is None:
            raise ValueError("The selected source needs a bound Virtuoso client")
    except (KeyError, TypeError, ValueError, OSError) as exc:
        return Observation(execution_status="not_run", evidence_level="administrative", summary=str(exc), errors=[str(exc)])
    try:
        traces, bode, steps, sources, x_scales = {}, {}, {}, [], {}
        for group in request["_waveform_groups"]:
            if ctx.cancelled():
                return Observation(execution_status="cancelled", evidence_level="administrative",
                                   summary="Waveform export cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Waveform read exhausted its time budget")
            source = group["source"]
            responses = tuple(dict.fromkeys((row["signal"], row["reference"]) for row in group["selections"]))
            selection = {**request, "analysis": group["analysis"], "signals": group["signals"], "responses": responses}
            result = (_local_waveforms(source, selection, ctx, remaining) if request.get("_local_psf")
                      else _native_waveforms(client, source, selection, remaining))
            if source.get("source_sha256") and result["source_sha256"] != source["source_sha256"]:
                raise ValueError("Collected PSF ASCII SHA-256 differs from its producer manifest")
            selected, frequency_metrics, step_metrics = _project_traces(result, group, responses)
            if traces.keys() & selected.keys():
                raise ValueError("Requested waveforms produce duplicate plot labels")
            traces.update(selected)
            bode.update(frequency_metrics)
            steps.update(step_metrics)
            x_scales.update(dict.fromkeys(selected, "log" if _is_frequency(result["analysis"]) else "linear"))
            sources.append({**source, "path": result["source"], "source_sha256": result["source_sha256"],
                            "analysis": result["analysis"], "profile": request.get("profile"),
                            "resolution": result["resolution"], "signals": list(selected)})
        if ctx.cancelled():
            return Observation(execution_status="cancelled", evidence_level="administrative", summary="Waveform export cancelled")
        if time.monotonic() >= deadline:
            raise TimeoutError("Waveform export exhausted its time budget")
        domains = {trace["x_unit"] for trace in traces.values()}
        if "x_scale" in request:
            for name, trace in traces.items():
                if len(domains) == 1 or trace["x_unit"] == "Hz":
                    x_scales[name] = request["x_scale"]
        if any(trace["x"][0] <= 0 for name, trace in traces.items() if x_scales[name] == "log"):
            raise ValueError("Logarithmic waveform axes require positive coordinates")
        metrics = {name: _signal_metrics(trace) for name, trace in traces.items()}
        scales = set(x_scales.values())
        summary = {"source": sources[0], "sources": sources, "signal_metrics": metrics,
                   "bode_metrics": bode, "step_metrics": steps, "metrics_scope": "exported samples",
                   "x_scale": scales.pop() if len(scales) == 1 else "mixed", "x_scales": x_scales,
                   "sampling": "evenly spaced source indices including both endpoints"}
        # Keep the raw traces in the CSV artifact.  The observation carries
        # only the bounded scalar/anomaly contract used by agent context.
        context_summary = summarize_waveform_for_context({"traces": traces,
                                                           "bode_metrics": bode,
                                                           "step_metrics": steps})
        analysis = _analysis_kind(sources[0]["analysis"])
        title = request.get("title") or (
            "Spectre waveforms" if len(sources) > 1 else
            {"ac": "Spectre AC Bode plot", "stb": "Spectre STB loop gain"}.get(analysis, f"Spectre {analysis} waveforms"))
        artifacts = _publish(directory, title, traces, summary)
    except (OSError, ValueError, ImportError, RuntimeError, subprocess.TimeoutExpired) as exc:
        result = getattr(exc, "result", None)
        data = {"source": source}
        status = "failed"
        if result is not None:
            from .virtuoso_adapter import classify_bridge

            data["bridge_result"] = result.model_dump(mode="json", exclude={"output"})
            status = classify_bridge(data["bridge_result"])
        return Observation(execution_status=status, verification_status="not_evaluated", evidence_level="administrative",
                           summary=f"Waveform export failed: {exc}", errors=[str(exc)], data=data)
    markdown = ["Metrics from exported samples", "", "| Signal | Unit | Min | Max | Pk-pk | Frequency (Hz) | Samples |",
                "|---|---|---:|---:|---:|---:|---:|"]
    for name, metric in metrics.items():
        hz = metric["mid_crossing_frequency_hz"]
        label = name.replace("|", r"\|")
        frequency = f"{hz:.6g}" if hz is not None else "—"
        markdown.append(f"| {label} | {metric['unit'] or '—'} | {metric['min']:.6g} | {metric['max']:.6g} | "
                        f"{metric['pk_pk']:.6g} | {frequency} | {metric['exported_points']}/{metric['source_points']} |")
    return Observation(execution_status="succeeded", verification_status="passed", evidence_level="native",
                       summary=f"Exported {len(metrics)} verified Spectre waveforms", artifacts=artifacts,
                       data={**summary, "image_path": str(directory / "waveforms.png"),
                             "csv_path": str(directory / "waveforms.csv"),
                             "summary_path": str(directory / "waveform_summary.json"),
                             "context_summary": context_summary,
                             "summary_markdown": "\n".join(markdown)})
