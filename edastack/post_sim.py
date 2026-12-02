"""Freeze named Maestro evidence and execute a bound DSPF Spectre rerun."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
import html
import hashlib
import json
import math
from pathlib import Path, PurePosixPath
import posixpath
import re
import subprocess
import sys
import uuid
import shutil

from .contracts import Observation, ToolContext
from .native_contracts import (artifact_ref, artifact_root, canonical_hash, emit_stage_receipt, make_gate,
                               measure_limit, open_owned, publish_json, read_artifact, read_json_artifact,
                               relative_parts, validate, validate_limit)
from .pdk_config import SPECTRE_MODEL_PATH_LIMIT, resolve_pex_profile, spectre_models
from .pdk_profile import load_pdk_profile
from .pex_dspf import (CDL_LIMIT, PEX_DEFS, _phase, dspf_pin_order, matches_source_primary, parse_dspf, rank_parasitics,
                       resolve_ports, validate_pex_manifest, verified_dspf_path)
from .spectre_guard import (SpectreRedlineError, logical_netlist_lines as _netlist_lines, netlist_number, netlist_violations,
                            require_accuracy, selected_netlist_lines)


_NETLIST_LIMIT = 32 * 1024 * 1024
PSF_POINT_LIMIT = 64 * 1024 * 1024
_STB_MARGIN_FILES = ("stb.margin", "stb.margin.stb")
_STB_MARGIN_SIGNALS = {"phase_margin_deg": "phaseMargin", "gain_margin_db": "gainMargin",
                       "ugbw_hz": "phaseMarginFreq"}
_PSF_ANALYSIS_ENTRY = re.compile(r'(?m)^[ \t]*"([^"\r\n]+)"\s+"analysisInst"\s+\(\s*"([^"\r\n]+)"\s*"([^"\r\n]+)"')
ANALYSIS_FILES = {
    "tran": ("tran.tran", "tran.tran.tran"),
    "ac": ("ac.ac", "ac.ac.ac"),
    "stb": ("stb.stb", "stb.stb.stb", "stb.margin"),
    "stb_margin": _STB_MARGIN_FILES,
    "dc": ("dc.dc", "dcOp.dc", "spectre.dc"),
    "op": ("dcOp.dc", "dc.dc"),
    "oppoint": ("dcOpInfo.info", "dcOpInfo"),
}
_OPAMP_METRICS = {
    "dc_gain_db": ("dB", {"ac", "stb"}),
    "ugbw_hz": ("Hz", {"ac", "stb", "stb_margin"}),
    "phase_margin_deg": ("deg", {"ac", "stb", "stb_margin"}),
    "gain_margin_db": ("dB", {"ac", "stb", "stb_margin"}),
    "idd": ("A", {"dc", "op", "oppoint"}),
    "dc_offset_v": ("V", {"dc", "op", "oppoint"}),
    "slew_rate_vus": ("V/us", {"tran"}),
    "settling_time_s": ("s", {"tran"}),
    "power_w": ("W", {"dc", "op", "oppoint"}),
}
_METRIC_ALIASES = {
    # Keep the public metric IDs stable while accepting the names commonly
    # emitted by ADE/DSH prompts.  All three gain spellings use the same
    # low-frequency Bode evaluator on AC and signed STB loopGain data.
    "gain_db": "dc_gain_db",
    "low_frequency_gain_db": "dc_gain_db",
    "offset_v": "dc_offset_v",
    "slew_rate": "slew_rate_vus",
    "settling_time": "settling_time_s",
    "icc": "idd",
}
_CURRENT_SIGNS = {"entering_dut": 1, "entering_source": -1}
_INCLUDE = re.compile(r'^\s*(include|ahdl_include|\.include|\.lib)\s+"([^"\r\n]+)"(?:\s+section\s*=\s*([\w.-]+))?\s*$',
                      re.I)
_NATIVE_FATAL = re.compile(r"(?im)^\s*(?:ERROR|FATAL|WARNING).*?(?:SFE-2957|dspf|fall.?back)|"
                           r"^\s*(?:ERROR|FATAL)\s*[:(]|\b(?:failed to converge|analysis aborted)\b")
_MODEL_READ = r"(?m)^Reading file:[ \t]+(/[^\r\n]+)"


@dataclass(frozen=True)
class NetlistSnapshot:
    manifest: dict
    files: dict[str, bytes]
    entry: str
    measurements: dict
    site_models: dict[str, str] = field(default_factory=dict)
    non_circuit_files: frozenset[str] = frozenset()
    analysis_file: str | None = None
    logged_site_models: frozenset[str] = frozenset()
    stb_label: str | None = None

    def readback(self):
        return canonical_hash({name: hashlib.sha256(data).hexdigest() for name, data in self.files.items()})


@dataclass(frozen=True)
class StitchedDeck:
    base: NetlistSnapshot
    files: dict[str, bytes]
    ports: tuple[dict, ...]
    pex_id: str
    dspf_path: str
    diff_sha256: str


class PointRunIncomplete(RuntimeError):
    def __init__(self, observation: Observation):
        self.observation = observation
        super().__init__(observation.summary)


def prepare_isolated_post_sim(testbench, dspf, run_dir: Path, *, dspf_name: str = "dut.dspf") -> dict:
    """Stage a DSPF post-simulation in a private copy of a testbench.

    ``testbench`` and ``dspf`` may be paths, text, or bytes.  The source files
    are read only.  The returned manifest records their hashes and the copied
    files, which makes it straightforward for a caller to prove that a golden
    schematic or Maestro view was never rewritten.
    """
    run_dir = Path(run_dir).expanduser().resolve()
    if run_dir.exists() and not run_dir.is_dir():
        raise ValueError("isolated post-sim run_dir must be a directory")
    run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if Path(dspf_name).is_absolute() or ".." in Path(dspf_name).parts or not re.fullmatch(r"[A-Za-z0-9_.-]+", dspf_name):
        raise ValueError("dspf_name must be a simple filename")

    def read_source(source, label):
        if isinstance(source, (bytes, bytearray)):
            return bytes(source), None
        if isinstance(source, Path) or isinstance(source, str):
            try:
                is_file = Path(source).is_file()
            except OSError:
                is_file = False
            if is_file:
                path = Path(source).expanduser().resolve(strict=True)
                data = path.read_bytes()
                return data, path
        if isinstance(source, str):
            return source.encode("utf-8"), None
        raise TypeError(f"{label} must be a path, text, or bytes")

    tb_data, tb_path = read_source(testbench, "testbench")
    dspf_data, dspf_path = read_source(dspf, "dspf")
    try:
        tb_text = tb_data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("testbench must be UTF-8 Spectre text") from exc
    # Replace one existing include or append one when the deck is a frozen
    # pre-sim snapshot. Never modify the source text in place.
    include = f'dspf_include "pex/{dspf_name}" port_order=sch'
    pattern = re.compile(r"(?mi)^\s*dspf_include\s+\"[^\"\r\n]+\"\s+port_order=sch\s*$")
    if len(pattern.findall(tb_text)) > 1:
        raise ValueError("testbench must contain at most one DSPF include")
    isolated_text = pattern.sub(include, tb_text) if pattern.search(tb_text) else tb_text.rstrip() + "\n" + include + "\n"
    input_path = run_dir / "input.scs"
    dspf_target = run_dir / "pex" / dspf_name
    dspf_target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    input_path.write_text(isolated_text, encoding="utf-8")
    dspf_target.write_bytes(dspf_data)
    return {
        "run_dir": str(run_dir), "input_path": str(input_path), "dspf_path": str(dspf_target),
        "dspf_include": "pex/" + dspf_name, "source_hashes": {
            "testbench": hashlib.sha256(tb_data).hexdigest(),
            "dspf": hashlib.sha256(dspf_data).hexdigest(),
        },
        "source_paths": {"testbench": str(tb_path) if tb_path else None,
                         "dspf": str(dspf_path) if dspf_path else None},
        "golden_untouched": True,
    }


def run_isolated_post_sim(testbench, dspf, run_dir: Path, *, command=None, runner=None,
                          timeout: float | None = None, dspf_name: str = "dut.dspf") -> dict:
    """Prepare and optionally execute an isolated DSPF post-simulation."""
    manifest = prepare_isolated_post_sim(testbench, dspf, run_dir, dspf_name=dspf_name)
    if command is None and runner is None:
        return {**manifest, "status": "prepared"}
    if runner is not None:
        result = runner(manifest)
    else:
        result = subprocess.run(command, cwd=manifest["run_dir"], capture_output=True, text=True,
                                timeout=timeout, check=False)
    if hasattr(result, "returncode"):
        manifest.update({"returncode": result.returncode, "stdout": getattr(result, "stdout", ""),
                         "stderr": getattr(result, "stderr", ""),
                         "status": "completed" if result.returncode == 0 else "failed"})
    else:
        manifest.update({"result": result, "status": "completed"})
    return manifest


isolated_dspf_post_sim = run_isolated_post_sim


def _check_deck_files(files: dict, entry: str, excluded, source: str, *, dspf_paths=()) -> None:
    pending = [(entry, None), *((name, None) for name in sorted(dspf_paths))]
    visited = set()
    violations = []
    while pending:
        path, section = pending.pop()
        if (path, section) in visited or path in excluded:
            continue
        visited.add((path, section))
        text = files[path].decode("utf-8")
        violations.extend(netlist_violations(text, f"{source}/{path}", section=section))
        for line in selected_netlist_lines(text, section):
            if match := _INCLUDE.fullmatch(line):
                _, literal, selected = match.groups()
                included = posixpath.normpath(posixpath.join(posixpath.dirname(path), literal))
                if included in files:
                    pending.append((included, selected))
    require_accuracy(violations)


def _closure(ctx, entry, edges, models, *, admitted_models=None):
    if len(edges) > 128:
        raise ValueError("Spectre include graph exceeds the entry limit")
    by_source = {}
    refs = {entry["artifact_id"]: entry}
    for edge in edges:
        identifier = edge["to"]["artifact_id"]
        if refs.setdefault(identifier, edge["to"]) != edge["to"]:
            raise ValueError("The same Spectre artifact id points at different bytes")
        by_source.setdefault(edge["from"], []).append(edge)
    if by_source.keys() - refs.keys():
        raise ValueError("Spectre include has an unknown producer")
    if sum(ref["bytes"] for ref in refs.values()) > _NETLIST_LIMIT:
        raise ValueError("Spectre input closure exceeds the staging byte limit")
    paths = {key: "input.scs" if key == entry["artifact_id"] else f"inputs/{key}/{PurePosixPath(ref['path']).name}"
             for key, ref in refs.items()}
    visited, active, files, site_models, non_circuit = set(), set(), {}, {}, set()

    def check(key):
        if key in active or len(active) >= 24:
            raise ValueError("Spectre include has a cycle or exceeds traversal depth")
        if key in visited:
            return
        active.add(key)
        data = read_artifact(ctx, refs[key], limit=_NETLIST_LIMIT)
        if refs[key]["kind"] in ("stimulus", "pwl", "verilog_a"):
            if by_source.get(key) or re.search(rb"(?m)^\s*`include\b", data):
                raise ValueError("Unsupported nested stimulus or Verilog-A include")
            files[paths[key]] = data
            non_circuit.add(paths[key])
        else:
            text = data.decode("utf-8")
            actual = []
            published = iter(by_source.get(key, ()))
            for line in _netlist_lines(text):
                if re.match(r"^dspf_include\b", line, re.I):
                    raise ValueError("Frozen schematic netlist already has a DSPF include")
                if re.search(r'(?i)\b(?:file|path)\s*=\s*["\']', line):
                    raise ValueError("Opaque simulator file reference is unsupported in this snapshot")
                match = _INCLUDE.fullmatch(line)
                if not match:
                    if re.match(r"^(?:include|ahdl_include|\.include|\.lib)\b", line, re.I):
                        raise ValueError("Unsupported Spectre include syntax")
                    actual.append(line)
                    continue
                directive, literal, section = match.groups()
                edge = next(published, None)
                if edge is None or (literal, section) != (edge["literal"], edge["section"]):
                    raise ValueError("Spectre include differs from the frozen manifest")
                component = edge["to"]["artifact_id"]
                setting = f" section={section}" if section else ""
                if refs[component]["kind"] == "spectre_site_model":
                    if ((literal, section) not in models or key != entry["artifact_id"]
                            or by_source.get(component)):
                        raise ValueError("Site-only Spectre include is outside the PDK model contract")
                    manifest = read_json_artifact(ctx, refs[component])
                    if not isinstance(manifest, dict) or literal not in manifest or len(manifest) > 128:
                        raise ValueError("Site model manifest omits the selected model or exceeds the file budget")
                    from .settings import configured_readonly_prefixes
                    lit_path = PurePosixPath(literal)
                    pdk_root = None
                    for prefix in configured_readonly_prefixes(ctx.settings):
                        prefix_path = PurePosixPath(prefix)
                        if lit_path.is_relative_to(prefix_path):
                            rel = lit_path.relative_to(prefix_path).parts
                            pdk_root = prefix_path / rel[0] if len(rel) >= 2 else prefix_path
                            break
                    for name, identity in manifest.items():
                        safe_path = (name in admitted_models and admitted_models[name] == identity
                                     if admitted_models is not None else
                                     pdk_root is not None and PurePosixPath(name).is_relative_to(pdk_root))
                        if (not safe_path or ".." in PurePosixPath(name).parts
                                or not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{64}", identity)
                                or site_models.setdefault(name, identity) != identity):
                            raise ValueError("Unsafe or inconsistent site model fingerprint")
                    visited.add(component)
                    actual.append(f'{directive} "{literal}"{setting}')
                else:
                    check(component)
                    relative = posixpath.relpath(paths[component], posixpath.dirname(paths[key]) or ".")
                    actual.append(f'{directive} "{relative}"{setting}')
            if next(published, None) is not None:
                raise ValueError("Unused include in frozen Spectre closure")
            # Includes without path rewrites must keep their original bytes.
            # Spectre treats pragma comments in native ADE support files as
            # syntax, including the directives that delimit protected blocks.
            files[paths[key]] = (("\n".join(actual) + "\n").encode("utf-8")
                                 if by_source.get(key) else data)
        active.remove(key)
        visited.add(key)

    check(entry["artifact_id"])
    if visited != set(refs):
        raise ValueError("Spectre snapshot has disconnected refs")
    _check_deck_files(files, paths[entry["artifact_id"]], non_circuit, "Maestro freeze")
    content = {"entry": entry["sha256"], "edges": [
        {"from_sha256": refs[row["from"]]["sha256"], "to_sha256": row["to"]["sha256"],
         "section": row["section"], "literal": row["literal"]} for row in edges]}
    return files, paths[entry["artifact_id"]], canonical_hash(content), site_models, frozenset(non_circuit)


def _completion_log(log: str) -> bool:
    return (not _NATIVE_FATAL.search(log)
            and bool(re.search(r"(?i)\bspectre\b.*\bcompletes?\b.*\b0 errors?\b", log))
            and not re.search(r"(?i)\b[1-9][0-9]* errors\b", log))


def freeze_maestro_input(history: dict, point: dict, ctx: ToolContext) -> NetlistSnapshot:
    """Freeze one completed history/point and its explicitly captured include graph."""
    from .maestro_stage import _SITE_MODEL_READ, analysis_output
    from .onboarding import native_admission

    ref = history["history_receipt"] if "history_receipt" in history else history
    receipt = read_json_artifact(ctx, ref)
    standalone = receipt.get("source") == "standalone_spectre"
    provenance = ("native_run_id", "history", "marker") if standalone else ("native_run_id", "history", "marker", "session_lcv")
    if (receipt.get("state") != "completed" or receipt.get("point") != point
            or not all(receipt.get(name) for name in provenance)):
        raise ValueError("Maestro receipt does not identify the completed point")
    log = read_artifact(ctx, receipt["log"], limit=8 * 1024 * 1024).decode(errors="replace")
    if not _completion_log(log):
        raise ValueError("Maestro history has no clean native completion footer")
    # A raw index must belong to and be captured by the same history producer.
    if any(receipt[name]["job_id"] != ref["job_id"] for name in ("log", "raw_index", "entry")):
        raise ValueError("Maestro history artifacts have different producers")
    raw_index = read_artifact(ctx, receipt["raw_index"], limit=8 * 1024 * 1024)
    analysis_file = receipt.get("analysis_file")
    stb_label = None
    if "analysis_file" in receipt or point["analysis"] == "dc":
        analysis = point["analysis"]
        if analysis == "stb" and analysis_file in _STB_MARGIN_FILES:
            analysis = "stb_margin"
        try:
            index_text = raw_index.decode("utf-8")
            indexed_file = analysis_output(index_text, analysis, ANALYSIS_FILES.get(analysis, ()))
        except ValueError:
            if "analysis_file" in receipt:
                raise
        else:
            if "analysis_file" in receipt and analysis_file != indexed_file:
                raise ValueError("Frozen Maestro analysis differs from its native PSF index")
            analysis_file = indexed_file
            if analysis == "stb":
                labels = _stb_curve_labels(_PSF_ANALYSIS_ENTRY.findall(index_text), analysis_file)
                if len(labels) == 1:
                    stb_label = labels[0]
    design = receipt["design"]
    conditions = receipt["conditions"]
    if canonical_hash(conditions) != point["conditions_sha256"]:
        raise ValueError("Maestro PVT or stimulus differs from the point fingerprint")
    models = {(model["model_file"], model["section"]) for model in spectre_models(design["pdk"], point["corner"].lower())}
    for path, section in models:
        if not any(edge["literal"] == path and edge["section"] == section
                   for edge in receipt["include_graph"]):
            raise ValueError("Maestro snapshot does not carry the selected PDK model and section")
    site = native_admission(ctx.settings, "spectre", f"{design['pdk']}/{design['stack']}", recheck=False)
    files, entry, checksum, site_models, non_circuit = _closure(
        ctx, receipt["entry"], receipt["include_graph"], models, admitted_models=site["models"] if site else None)
    if site:
        if models and any(path not in site_models for path, _ in models):
            raise ValueError("Maestro snapshot lacks the admitted site model fingerprints")
        roots = tuple(PurePosixPath(path) for path in site["model_roots"])
        logged = frozenset(path for path in re.findall(_MODEL_READ, log)
                           if any(PurePosixPath(path).is_relative_to(root) for root in roots))
        if logged - site["models"].keys():
            raise ValueError("Maestro log records an unadmitted site model")
    else:
        logged = frozenset(_SITE_MODEL_READ.findall(log))
    measurements = receipt["measurements"]
    fingerprint = canonical_hash({"design": design, "point": point, "closure": checksum,
                                  "measurements": measurements})
    manifest = validate("pex", "NetlistSnapshot", {"schema_version": 1, "design": design,
                        "freeze_sha256": fingerprint, "history_receipt": ref, "point": point,
                        "entry": receipt["entry"], "include_graph": receipt["include_graph"],
                        "closure_sha256": checksum}, pex=PEX_DEFS)
    if "history_receipt" in history and history != manifest:
        raise ValueError("Frozen Maestro snapshot does not match the producer evidence")
    return NetlistSnapshot(manifest, files, entry, measurements, site_models, non_circuit,
                           analysis_file=analysis_file,
                           logged_site_models=logged,
                           stb_label=stb_label)


def _target_instance(snapshot: NetlistSnapshot, target: dict) -> dict:
    master = target["schematic_subckt"]
    definitions, instances = [], []
    for path, data in snapshot.files.items():
        if path in snapshot.non_circuit_files:
            continue
        stack = []
        for line in _netlist_lines(data.decode("utf-8")):
            parts = line.split()
            tag = parts[0].lower()
            if tag in ("subckt", ".subckt"):
                if len(parts) < 2 or stack:
                    raise ValueError("Ambiguous schematic subcircuit boundaries")
                stack.append(parts[1])
                if parts[1].casefold() == master.casefold():
                    match = re.fullmatch(r"subckt\s+(\S+)\s+(?:\(([^)]*)\)|([^=()]+))", line, re.I)
                    if parts[1] != master or not match:
                        raise ValueError("Invalid or case-ambiguous schematic DUT definition")
                    definitions.append((match[2] or match[3]).split())
            elif tag in ("ends", ".ends"):
                if not stack or len(parts) > 1 and parts[1] != stack[-1]:
                    raise ValueError("Schematic subcircuit end mismatch")
                stack.pop()
            elif tag not in ("include", "ahdl_include"):
                match = re.match(r"^(\S+)\s+\(([^)]*)\)\s+(\S+)(?:\s+.*)?$", line)
                if match and match[3].casefold() == master.casefold():
                    if stack or match[3] != master:
                        raise ValueError("DSPF target is nested or has inconsistent case")
                    instances.append((match[1], match[2].split()))
                elif not match and master.casefold() in (word.casefold() for word in parts[1:]) and tag != "parameters":
                    raise ValueError("Potential DUT instance uses an unsupported syntax")
        if stack:
            raise ValueError("Unterminated schematic subcircuit")
    if len(definitions) != 1 or len(instances) != 1:
        raise ValueError("Exactly one schematic DUT master and use are required")
    name, nets = instances[0]
    return {"formal_pins": definitions[0], "actual_nets": nets, "instance_path": name, "subckt": master}


def stitch_dspf(snapshot: NetlistSnapshot, pex: dict, target: dict, output_dir: Path, *, ctx: ToolContext) -> StitchedDeck:
    validate_pex_manifest(pex)
    if snapshot.manifest["design"] != pex["request"]["design"]:
        raise ValueError("Maestro snapshot and DSPF describe different DUT revisions")
    if not matches_source_primary(target["dspf_subckt"], pex["request"]["source_primary"]):
        raise ValueError("Post-sim target must be the source-named PEX DUT")
    primary = pex["netlist"]
    root = artifact_root(ctx, primary)
    includes = tuple(pex["netlist_includes"])
    cdl = read_artifact(ctx, pex["request"]["cdl"], limit=CDL_LIMIT)
    graph = parse_dspf(pex["pex_id"], root, primary, includes, source_cdl=cdl,
                       pdk_profile=load_pdk_profile(pex["request"]["design"]["pdk"]))
    pins = read_json_artifact(ctx, pex["request"]["pin_contract"])
    if (pins["design"] != pex["request"]["design"]
            or any(ground.casefold() != pex["ground"].casefold() for ground in (pins["ground"], graph["header"]["ground"]))):
        raise ValueError("Stitched DSPF no longer agrees with the LVS pin and ground contract")
    target_instance = _target_instance(snapshot, target)
    dspf_pin_order(pins["ordered_pins"], target_instance["formal_pins"])
    ports = resolve_ports(target_instance, graph, target)
    files = dict(snapshot.files)
    initial = files[snapshot.entry]
    dspf_path = PurePosixPath(verified_dspf_path(pex))
    parent = dspf_path.parent
    for ref in (primary, *includes):
        relative = PurePosixPath(ref["path"]).relative_to(parent).as_posix()
        relative_parts(relative)
        files["pex/" + relative] = read_artifact(ctx, ref, limit=_NETLIST_LIMIT)
    dspf = "pex/" + dspf_path.name
    added = f'\nsimulator lang=spectre\ndspf_include "{dspf}" port_order=sch\n'.encode("ascii")
    files[snapshot.entry] = initial + added
    _check_deck_files(files, snapshot.entry, snapshot.non_circuit_files, "Stitched DSPF",
                      dspf_paths=files.keys() - snapshot.files.keys())
    output_dir.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name, payload in files.items():
        relative_parts(name)
        path = output_dir / name
        path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
        with path.open("xb") as stream:
            stream.write(payload)
    return StitchedDeck(snapshot, files, ports, pex["pex_id"], dspf, canonical_hash(added.decode("ascii")))


def _missing(unit: str, reason: str, status: str = "missing") -> dict:
    return {"status": status, "value": None, "unit": unit, "pass": None, "margin": None,
            "analysis_file": None, "signals": [], "reason": reason}


class PsfPointData(dict):
    """Signal mapping with source metadata retained for subsequent measurements."""

    def __init__(self, data, sweep, result_name):
        super().__init__(data)
        self.sweep = sweep
        self.result_name = result_name


_READ_PSF_ASCII = r'''
import json
import math
import os
import re
import sys
from pathlib import Path

try:
    from virtuoso_bridge.spectre import parsers
except ModuleNotFoundError:
    parsers = None


def encode_legacy(data):
    def finite(value):
        return None if isinstance(value, float) and not math.isfinite(value) else value

    encoded = {}
    for name, value in data.items():
        if isinstance(value, complex):
            encoded[name] = {"real": finite(value.real), "imag": finite(value.imag)}
        elif isinstance(value, list) and any(isinstance(sample, complex) for sample in value):
            encoded[name] = {
                "real": [finite(sample.real) if sample is not None else None for sample in value],
                "imag": [finite(sample.imag) if isinstance(sample, complex) or finite(sample) is not None else None
                         for sample in value],
            }
        elif isinstance(value, list):
            encoded[name] = [finite(sample) for sample in value]
        else:
            encoded[name] = finite(value)
    return encoded


def _fallback_parse_psf_ascii(path, max_bytes):
    if not path.is_file():
        return None, {}
    with path.open("rb") as stream:
        prefix = stream.read(4096)
        if b"\0" in prefix or path.name.endswith(".psfxl"):
            return None, {}
        size = os.fstat(stream.fileno()).st_size
        if size > max_bytes:
            return None, {}
        stream.seek(0)
        raw = stream.read(size + 1)
    if len(raw) != size:
        return None, {}
    content = raw.decode("utf-8", errors="replace")
    if not content.strip():
        return None, {}

    header = {}
    value_match = re.search(r"(?m)^[ \t]*VALUE[ \t]*\r?$", content)
    definitions = content[:value_match.start()] if value_match else content
    parts = re.split(r"(?m)^[ \t]*(HEADER|TYPE|SWEEP|TRACE)[ \t]*\r?$", definitions)
    sec_map = dict(zip(parts[1::2], parts[2::2]))
    for line in sec_map.get("HEADER", "").splitlines():
        hm = re.match(r'^\s*"([^"]+)"\s+"([^"]*)"', line)
        if hm:
            header[hm.group(1)] = hm.group(2)

    names_re = r'^\s*"([^"]+)"(?:[ \t]+"([^"]+)")?'
    sweep_section = sec_map.get("SWEEP", "")
    axis = re.search(names_re, sweep_section, re.MULTILINE)
    types = {}
    for record in re.finditer(
        r'(?ms)^\s*"([^"]+)"\s+(?:FLOAT|INT|COMPLEX)\b[^\n]*?PROP\s*\(([^)]*)\)',
        sec_map.get("TYPE", ""),
    ):
        unit = re.search(r'"units"\s+"([^"]*)"', record.group(2))
        if unit:
            types[record.group(1)] = unit.group(1)

    def unit_for(type_name):
        return types.get(type_name, type_name if type_name in {"s", "Hz", "V", "I", "A", "S", "W"} else None)

    sweep = {}
    trace_names = []
    if axis is not None:
        units = {}
        for tm in re.finditer(names_re, sec_map.get("TRACE", ""), re.MULTILINE):
            trace_names.append(tm.group(1))
            units[tm.group(1)] = unit_for(tm.group(2))
        axis_props = re.match(r"[ \t]+PROP\s*\(([^)]*)\)", sweep_section[axis.end():])
        axis_unit = re.search(r'"units"\s+"([^"]*)"', axis_props.group(1)) if axis_props else None
        sweep = {
            "name": axis.group(1),
            "unit": axis_unit.group(1) if axis_unit else unit_for(axis.group(2)),
            "signal_units": units,
        }

    lines = content.splitlines()
    sec_idx = {}
    for idx, line in enumerate(lines):
        key = line.strip()
        if key in {"HEADER", "TYPE", "SWEEP", "TRACE", "VALUE", "END"} and key not in sec_idx:
            sec_idx[key] = idx
    if "VALUE" not in sec_idx:
        return None, {}
    v_start = sec_idx["VALUE"] + 1
    v_end = sec_idx.get("END", len(lines))
    complex_re = re.compile(r'^"([^"]+)"\s+(?:"([^"]+)"\s+)?\(\s*([^\s()]+)\s+([^\s()]+)\s*\)')

    if axis is not None:
        sweep_var = axis.group(1)
        raw_entries = []
        for idx in range(v_start, v_end):
            stripped = lines[idx].strip()
            if not stripped or stripped == "END":
                break
            mc = complex_re.match(stripped)
            if mc:
                rk, _, r_s, i_s = mc.groups()
                try:
                    val = complex(float(r_s), float(i_s))
                except ValueError:
                    val = complex(math.nan, math.nan)
                raw_entries.append((None if rk == sweep_var else rk, val))
                continue
            ms = re.match(r'^"([^"]+)"\s+(?:"[^"]+"\s+)?(\S+)', stripped)
            if ms:
                rk = ms.group(1)
                key = None if rk == sweep_var else rk
                try:
                    val = float(ms.group(2))
                except ValueError:
                    if key is not None:
                        continue
                    val = math.nan
                raw_entries.append((key, val))
        if not trace_names:
            trace_names = list(dict.fromkeys(k for k, _ in raw_entries if k is not None))
        axis_vals = []
        state = {}
        series = {name: [] for name in trace_names}
        for key, val in raw_entries:
            if key is None:
                if axis_vals:
                    for name in trace_names:
                        series[name].append(state.get(name, math.nan))
                axis_vals.append(val)
            else:
                state[key] = val
        if axis_vals:
            for name in trace_names:
                series[name].append(state.get(name, math.nan))
        if not axis_vals or not all(isinstance(p, (int, float)) and math.isfinite(p) for p in axis_vals):
            return None, {}
        data = {sweep_var: axis_vals, **series}
        return data, {"psf_header": header, "psf_sweep": sweep}

    data = {}
    for idx in range(v_start, v_end):
        stripped = lines[idx].strip()
        if not stripped or stripped == "END":
            break
        mc = complex_re.match(stripped)
        if mc:
            rk, _, r_s, i_s = mc.groups()
            try:
                data[rk] = complex(float(r_s), float(i_s))
            except ValueError:
                data[rk] = complex(math.nan, math.nan)
            continue
        ms = re.match(r'^"([^"]+)"\s+(?:"[^"]+"\s+)?(\S+)', stripped)
        if ms:
            try:
                data[ms.group(1)] = float(ms.group(2))
            except ValueError:
                continue
    return (data if data else None), {"psf_header": header}


path = Path(sys.argv[1])
if parsers is not None:
    result = parsers.parse_spectre_psf_ascii(path, max_bytes=int(sys.argv[3]))
    if not result.ok:
        sys.exit("PSF parsing failed")
    parsed_data = result.data
    metadata = result.metadata
    encode = getattr(parsers, "psf_json_data", encode_legacy)
else:
    parsed_data, metadata = _fallback_parse_psf_ascii(path, int(sys.argv[3]))
    if not parsed_data:
        sys.exit("PSF parsing failed")
    encode = encode_legacy

Path(sys.argv[2]).write_text(json.dumps(encode(parsed_data), allow_nan=False))
sweep = metadata.get("psf_sweep", {})
if not sweep and metadata.get("psf_header", {}).get("analysis type") == "dc":
    # Scalar DC records carry their type on each VALUE row.
    units = {}
    with path.open(encoding="utf-8", errors="replace") as source:
        for line in source:
            if line.strip() == "VALUE":
                break
        for line in source:
            if line.strip() == "END":
                break
            match = re.match(r'^\s*"([^"]+)"\s+"([AVI])"\s+', line)
            if match:
                units[match[1]] = match[2]
    sweep = {"signal_units": units}
print(json.dumps(sweep, allow_nan=False))
'''


def read_psf_point(settings, analysis_file: Path, destination: Path) -> PsfPointData:
    if analysis_file.stat().st_size > PSF_POINT_LIMIT:
        raise ValueError("Point PSF exceeds ASCII parser bound")
    import os
    python = (
        settings.resolved_bridge_python()
        if hasattr(settings, "resolved_bridge_python")
        else Path(getattr(settings, "bridge_python", None) or sys.executable)
    )
    if not python.is_file():
        python = Path(sys.executable)
    env = dict(os.environ)
    source = (
        settings.resolved_bridge_src()
        if hasattr(settings, "resolved_bridge_src")
        else (Path(settings.bridge_src) if getattr(settings, "bridge_src", None) else None)
    )
    if source is None and getattr(settings, "bridge_root", None):
        cand = Path(settings.bridge_root) / "src"
        if cand.is_dir():
            source = cand
    if source is not None and Path(source).is_dir():
        env["PYTHONPATH"] = str(source)
    result = subprocess.run(
        [str(python), "-B", "-c", _READ_PSF_ASCII, str(analysis_file), str(destination), str(PSF_POINT_LIMIT)],
        env=env, capture_output=True, timeout=60,
    )
    if result.returncode:
        raise ValueError("Native ASCII PSF evidence could not be parsed")
    return PsfPointData(json.loads(destination.read_text()), json.loads(result.stdout), analysis_file.name)


def _read_psf_index(index: Path) -> list[tuple[str, str, str]]:
    with index.open("rb") as stream:
        content = stream.read(1024 * 1024 + 1)
    if len(content) > 1024 * 1024:
        raise ValueError("Spectre PSF index exceeds the readback bound")
    return _PSF_ANALYSIS_ENTRY.findall(content.decode("utf-8", errors="replace"))


def _stb_curve_labels(rows, filename) -> list[str]:
    return [label for label, kind, file in rows if kind == "stb" and file == filename]


def _indexed_stb_margin(raw: Path, rows, owner: str, *, standard_name=False) -> Path | None:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner):
        return None
    if standard_name:
        names = {raw.name} if raw.is_file() else set(_STB_MARGIN_FILES) - {raw.name}
    else:
        names = {f"{owner}.margin.stb", f"{owner}.margin"}
    matches = [(label, kind, file) for label, kind, file in rows if file in names]
    if len(matches) != 1:
        return None
    label, kind, file = matches[0]
    margin = raw.with_name(file)
    if kind == "margin.stb" and label in {f"{owner}-margin.stb", f"{owner}-margin"} and margin.is_file():
        return margin
    return None


def _stb_margin_companion(raw: Path) -> Path | None:
    try:
        rows = _read_psf_index(raw.with_name("logFile"))
    except (OSError, ValueError):
        return None
    labels = _stb_curve_labels(rows, raw.name)
    if not labels and not raw.is_file() and raw.name in {"stb.stb", "stb.stb.stb"}:
        labels = ["stb-stb"]
    if len(labels) == 1 and labels[0].endswith("-stb"):
        return _indexed_stb_margin(raw, rows, labels[0].removesuffix("-stb"))
    return None


def _stb_scalar_specs(base, specs, *, named):
    for spec in specs:
        definition = base.measurements.get(spec["id"], {})
        scalar = _STB_MARGIN_SIGNALS.get(definition.get("kind"))
        if scalar is None or (named and (definition.get("signal") != scalar
                                        or {"input_signal", "negative_input_signal"} & definition.keys())):
            return False
    return bool(specs)


def _real(value, field: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{field} needs a finite real value")
    return float(value)


def _measurement_number(value, field: str) -> float:
    if isinstance(value, str):
        try:
            value = float(netlist_number(value.strip()))
        except (ArithmeticError, KeyError, ValueError) as exc:
            raise ValueError(f"{field} needs a finite numeric literal") from exc
    return _real(value, field)


def _real_vector(values, field: str) -> list[float]:
    if not isinstance(values, list) or not 1 <= len(values) <= 1_000_000:
        raise ValueError(f"{field} needs a bounded, nonempty vector")
    return [_real(value, field) for value in values]


def _phasors(values, field: str) -> list[complex]:
    if isinstance(values, dict) and values.keys() == {"real", "imag"}:
        real, imag = values["real"], values["imag"]
        if not isinstance(real, list) and not isinstance(imag, list):
            return [complex(_real(real, field), _real(imag, field))]
        real, imag = _real_vector(real, field), _real_vector(imag, field)
        if len(real) != len(imag):
            raise ValueError(f"{field} has mismatched real and imaginary vectors")
        return [complex(r, i) for r, i in zip(real, imag)]
    values = values if isinstance(values, list) else [values]
    if not 1 <= len(values) <= 1_000_000 or any(
            type(value) not in (int, float, complex) or not math.isfinite(value.real) or not math.isfinite(value.imag)
            for value in values):
        raise ValueError(f"{field} needs finite phasors")
    return [complex(value) for value in values]


def _real_samples(raw, field):
    if isinstance(raw, list) and not any(isinstance(value, complex) for value in raw):
        return _real_vector(raw, field)
    if type(raw) in (int, float):
        return [_real(raw, field)]
    phasors = _phasors(raw, field)
    if any(value.imag != 0 for value in phasors):
        raise ValueError(f"{field} needs real samples")
    return [value.real for value in phasors]


def _axis_values(data, key, unit, sweep, *, min_samples=2):
    if sweep and (sweep.get("name") != key or sweep.get("unit") not in (None, unit)):
        raise ValueError(f"{key} sweep axis must use {unit}")
    values = _real_samples(data[key], key)
    if len(values) < min_samples or any(a >= b for a, b in zip(values, values[1:])):
        raise ValueError(f"{key} sweep axis must be strictly increasing")
    return values


def bode_components(values: list[complex]) -> tuple[list[float], list[float]]:
    """Compute dB and unwrap phase in degrees on the original sample grid."""
    magnitude, phase = [], []
    for value in values:
        amplitude = abs(value)
        if not amplitude or not math.isfinite(amplitude):
            raise ValueError("Bode response requires finite, nonzero phasors")
        magnitude.append(20 * math.log10(amplitude))
        degrees = math.degrees(math.atan2(value.imag, value.real))
        if phase:
            degrees += 360 * round((phase[-1] - degrees) / 360)
        phase.append(degrees)
    return magnitude, phase


def _interpolate(axis, values, at):
    from bisect import bisect_left
    if not axis[0] <= at <= axis[-1]:
        raise ValueError("Measurement coordinate lies outside the captured sweep")
    index = bisect_left(axis, at)
    if axis[index] == at:
        return values[index]
    a, b = axis[index - 1], axis[index]
    return _lerp(values[index - 1], values[index], (at - a) / (b - a))


def _lerp(a, b, fraction):
    return (1 - fraction) * a + fraction * b


def level_crossings(values, level):
    previous = None
    for index, value in enumerate(values):
        if value == level:
            continue
        if previous is not None and (values[previous] > level) != (value > level):
            # An exact-level plateau counts once, if the other side is reached.
            fraction = (level - values[previous]) / (value - values[previous]) if index == previous + 1 else 1
            yield (previous, fraction), "rising" if value > level else "falling"
        previous = index
    if previous is not None and previous < len(values) - 1:
        yield (previous, 1), "falling" if values[previous] > level else "rising"


def _falling_crossing(values, threshold, label):
    for edge, direction in level_crossings(values, threshold):
        if direction == "falling":
            return edge
    raise ValueError(f"No falling {label} crossing in the captured sweep")


def _gain_margin(magnitude, phase, reference):
    largest_gain = None
    for index, (before, after) in enumerate(zip(phase, phase[1:])):
        low, high = sorted((before, after))
        crossing = reference + 360.0 * math.ceil((low - reference) / 360.0)
        if crossing <= high:
            gain = (max(magnitude[index:index + 2]) if before == after else
                    _lerp(magnitude[index], magnitude[index + 1], (crossing - before) / (after - before)))
            largest_gain = gain if largest_gain is None else max(largest_gain, gain)
    if largest_gain is None:
        raise ValueError(f"No {reference:g} degree phase crossing in the captured sweep")
    return -largest_gain


def _signed_stb(analysis, signal):
    return analysis == "stb" and signal.lstrip("/").casefold() == "loopgain"


def measurement_point_analyses(definition, available_analyses):
    """Infer native analyses for a measurement whose point is ambiguous."""
    kind = definition.get("kind")
    if not isinstance(kind, str):
        return set()
    kind = _METRIC_ALIASES.get(kind, kind)
    if kind in {"crossing_time", "delay"}:
        return {"tran"}
    _, analyses = _OPAMP_METRICS.get(kind, (None, set()))
    signal = definition.get("signal")
    if "stb_margin" in analyses and signal and signal == _STB_MARGIN_SIGNALS.get(kind):
        return {"stb_margin" if "stb_margin" in available_analyses else "stb"}
    if "stb" in analyses and isinstance(signal, str) and _signed_stb("stb", signal):
        return {"stb"}
    if "ac" in analyses and definition.get("input_signal"):
        return {"ac"}
    return analyses


def _frequency_metric(data, definition, kind, analysis, sweep, result_name):
    signal = definition["signal"]
    signed_stb = _signed_stb(analysis, signal)
    if analysis == "stb_margin" or analysis == "stb" and result_name in _STB_MARGIN_FILES:
        if {"input_signal", "negative_input_signal"} & definition.keys():
            raise ValueError("Native STB scalars describe the unmodified loop response")
        scalar = _STB_MARGIN_SIGNALS.get(kind)
        if scalar is None:
            raise ValueError(f"Invalid STB result for {kind}")
        if not signed_stb and signal != scalar:
            raise ValueError(f"{kind} requires native STB scalar {scalar}")
        values = _real_samples(data[scalar], scalar)
        if len(values) != 1 or kind == "ugbw_hz" and values[0] <= 0:
            raise ValueError(f"Invalid STB result for {kind}")
        return values[0]
    axis = definition.get("axis_signal", sweep.get("name") or "freq")
    if axis == "freq" and axis not in data and "frequency" in data:
        axis = "frequency"
    if axis.lower() not in {"freq", "frequency"} and sweep.get("unit") != "Hz":
        raise ValueError("Bode sweep must declare a frequency axis in Hz")
    frequency = _axis_values(data, axis, "Hz", sweep, min_samples=1 if kind == "dc_gain_db" else 2)
    if frequency[0] <= 0:
        raise ValueError("Bode frequency must be positive")
    response = _phasors(data[signal], signal)
    if len(response) != len(frequency):
        raise ValueError(f"{signal} does not cover the frequency sweep")
    if input_signal := definition.get("input_signal"):
        reference = _phasors(data[input_signal], input_signal)
        if negative := definition.get("negative_input_signal"):
            inverted = _phasors(data[negative], negative)
            if len(inverted) != len(reference):
                raise ValueError("Differential AC inputs have different lengths")
            reference = [pos - neg for pos, neg in zip(reference, inverted)]
        if len(reference) != len(response) or any(value == 0 for value in reference):
            raise ValueError("AC input is zero or does not cover the frequency sweep")
        response = [output / stimulus for output, stimulus in zip(response, reference)]
    elif "negative_input_signal" in definition:
        raise ValueError("Differential AC response requires both input signals")
    magnitude, phase = bode_components(response)
    if kind == "dc_gain_db":
        at = _measurement_number(definition.get("frequency_hz", frequency[0]), "frequency_hz")
        if at <= 0:
            raise ValueError("Low-frequency gain needs a positive frequency")
        return _interpolate([math.log10(value) for value in frequency], magnitude, math.log10(at))
    if kind == "gain_margin_db":
        return _gain_margin(magnitude, phase, 0.0 if signed_stb else -180.0)
    if kind == "phase_margin_deg" and signed_stb:
        # Spectre loopGain includes the feedback sign. Its instability boundary is +1.
        margins = (math.remainder(_lerp(phase[index], phase[index + 1], fraction), 360.0)
                   for (index, fraction), _ in level_crossings(magnitude, 0.0))
        limiting = min(margins, key=abs, default=None)
        if limiting is None:
            raise ValueError("No 0 dB crossing in the captured STB sweep")
        return limiting
    index, fraction = _falling_crossing(magnitude, 0.0, "0 dB")
    if kind == "phase_margin_deg":
        return 180.0 + _lerp(phase[index], phase[index + 1], fraction)
    return 10 ** _lerp(math.log10(frequency[index]), math.log10(frequency[index + 1]), fraction)


def _check_signal_unit(sweep, signal, expected):
    unit = sweep.get("signal_units", {}).get(signal)
    if unit == "I":
        unit = "A"
    if unit is not None and unit != expected:
        raise ValueError(f"{signal} has unit {unit}, expected {expected}")


def _supply_current_signal(data, signal, sweep):
    units = sweep.get("signal_units", {})
    if ":" in signal or (signal in data and units.get(signal) in {"A", "I"}):
        return signal
    instance = signal.removeprefix("/")
    for terminal in ("p", "1"):
        name = f"{instance}:{terminal}"
        for candidate in (name, "/" + name):
            if candidate in data and units.get(candidate) in {None, "A", "I"}:
                return candidate
    return signal


def _dc_value(data, definition, signal, unit, sweep):
    _check_signal_unit(sweep, signal, unit)
    values = _real_samples(data[signal], signal)
    if len(values) == 1 and "axis_signal" not in definition and "at" not in definition:
        return values[0]
    key = definition.get("axis_signal")
    if not key or "at" not in definition or sweep.get("name", key) != key:
        raise ValueError("An explicit axis_signal and at are required for a DC sweep metric")
    if key not in data:
        raise ValueError("Captured result does not contain the selected DC sweep axis")
    axis = _real_vector(data[key], key)
    if len(axis) != len(values) or any(a >= b for a, b in zip(axis, axis[1:])):
        raise ValueError("DC sweep axis and signal differ or the axis is not increasing")
    return _interpolate(axis, values, _measurement_number(definition["at"], "at"))


def _slew_span(initial, target, edge):
    span = target - initial
    if edge not in {"rising", "falling"} or span * (1 if edge == "rising" else -1) <= 0:
        raise ValueError("Slew direction must agree with the initial and target voltages")
    return span


def _transient_metric(data, definition, kind, sweep):
    signal = definition["signal"]
    _check_signal_unit(sweep, signal, "V")
    axis = _axis_values(data, sweep.get("name") or "time", "s", sweep)
    values = _real_samples(data[signal], signal)
    if len(values) != len(axis):
        raise ValueError("Transient signal length differs from its time axis")
    start, stop = (_measurement_number(definition[key], key) for key in ("start_s", "stop_s"))
    # A requested decimal endpoint and the simulator's time grid can differ by one float step.
    if math.nextafter(axis[0], -math.inf) <= start < axis[0]:
        start = axis[0]
    if axis[-1] < stop <= math.nextafter(axis[-1], math.inf):
        stop = axis[-1]
    if not axis[0] <= start < stop <= axis[-1]:
        raise ValueError("Transient window must lie inside the captured time sweep")
    samples = [(start, _interpolate(axis, values, start))]
    samples.extend((x, y) for x, y in zip(axis, values) if start < x < stop)
    samples.append((stop, _interpolate(axis, values, stop)))
    target = _measurement_number(definition["target_v"], "target_v")
    if kind == "settling_time_s":
        tolerance = _measurement_number(definition["tolerance_v"], "tolerance_v")
        if tolerance <= 0:
            raise ValueError("Settling tolerance must be positive")
        low, high = target - tolerance, target + tolerance
        entered = start
        for (t0, y0), (t1, y1) in zip(samples, samples[1:]):
            if y0 < low <= y1:
                entered = _lerp(t0, t1, (low - y0) / (y1 - y0))
            elif y0 > high >= y1:
                entered = _lerp(t0, t1, (high - y0) / (y1 - y0))
        hold = _measurement_number(definition.get("hold_s", 0), "hold_s")
        if hold < 0 or stop <= entered or stop - entered < hold or not low <= samples[-1][1] <= high:
            raise ValueError("Signal did not settle for the required hold time")
        return entered - start
    initial = _measurement_number(definition["initial_v"], "initial_v")
    span = _slew_span(initial, target, definition.get("edge"))
    lower, upper = (_measurement_number(definition.get(key, default), key)
                    for key, default in (("lower_fraction", 0.1), ("upper_fraction", 0.9)))
    if not 0 < lower < upper < 1:
        raise ValueError("Slew thresholds must satisfy 0 < lower < upper < 1")
    first = None
    for (t0, y0), (t1, y1) in zip(samples, samples[1:]):
        a, b = (y0 - initial) / span, (y1 - initial) / span
        if b < lower:
            first = None
        elif first is None and a <= lower <= b and a < b:
            first = _lerp(t0, t1, (lower - a) / (b - a))
        if first is not None and a <= upper <= b and a < b:
            last = _lerp(t0, t1, (upper - a) / (b - a))
            if last > first:
                return abs(span) * (upper - lower) * 1e-6 / (last - first)
    raise ValueError("No complete slew edge in the captured window")


def _measurement_kind(definition, analysis, *, partial=False):
    kind = definition["kind"]
    kind = _METRIC_ALIASES.get(kind, kind)
    if kind in _OPAMP_METRICS:
        unit, analyses = _OPAMP_METRICS[kind]
        wrong_unit = definition.get("unit") != unit and (not partial or "unit" in definition)
        if wrong_unit or analysis not in analyses:
            raise ValueError(f"{kind} requires unit {unit} and one of {', '.join(sorted(analyses))}")
    elif kind not in {"final", "max", "min", "mean", "peak_to_peak"} and not (
            analysis == "tran" and kind in {"crossing_time", "delay"}):
        raise ValueError(f"Unsupported metric evaluator {kind!r} for {analysis}")
    return kind


def validate_measurement_definition(definition, analysis, *, partial=False):
    """Check supplied evaluator inputs in a draft or require them before replay."""
    kind = _measurement_kind(definition, analysis, partial=partial)
    if kind == "slew_rate_vus":
        if (not partial or "edge" in definition) and definition.get("edge") not in ("rising", "falling"):
            raise ValueError('slew_rate_vus requires edge "rising" or "falling"')
        fields = ("initial_v", "target_v", "start_s", "stop_s")
    elif kind == "settling_time_s":
        fields = ("target_v", "start_s", "stop_s", "tolerance_v")
    else:
        return
    values = {}
    for field in fields:
        if field not in definition:
            if partial:
                continue
            raise ValueError(f"{kind} requires {field}")
        values[field] = _measurement_number(definition[field], field)
    if kind == "slew_rate_vus" and "edge" in definition and {"initial_v", "target_v"} <= values.keys():
        _slew_span(values["initial_v"], values["target_v"], definition["edge"])


def measure_definition(data: dict, definition: dict, analysis: str, *, sweep=None, result_name=None) -> float:
    signal = definition["signal"]
    kind = _measurement_kind(definition, analysis)
    if sweep is None:
        sweep = getattr(data, "sweep", {})
    if result_name is None:
        result_name = getattr(data, "result_name", None)
    if kind in _OPAMP_METRICS:
        if analysis in {"ac", "stb", "stb_margin"}:
            value = _frequency_metric(data, definition, kind, analysis, sweep, result_name)
        elif analysis == "tran":
            value = _transient_metric(data, definition, kind, sweep)
        elif kind == "dc_offset_v":
            reference = definition.get("reference_signal")
            baseline = (_dc_value(data, definition, reference, "V", sweep) if reference
                        else _measurement_number(definition.get("reference_v", 0), "reference_v"))
            value = _dc_value(data, definition, signal, "V", sweep) - baseline
        elif kind == "idd":
            sign = _CURRENT_SIGNS.get(definition.get("current_sign", "entering_dut"))
            if sign is None:
                raise ValueError("Supply current needs a valid current_sign")
            terminal = _supply_current_signal(data, signal, sweep)
            current = _dc_value(data, definition, terminal, "A", sweep)
            # A source instance denotes draw by default. A named trace keeps its native direction.
            value = abs(current) if terminal != signal and "current_sign" not in definition else sign * current
        elif "current_signal" in definition:
            sign = _CURRENT_SIGNS.get(definition.get("current_sign"))
            if sign is None:
                raise ValueError("Power measurement requires explicit current_sign")
            voltage = (_measurement_number(definition["voltage_v"], "voltage_v") if "voltage_v" in definition
                       else _dc_value(data, definition, signal, "V", sweep))
            value = sign * voltage * _dc_value(data, definition, definition["current_signal"], "A", sweep)
        else:
            value = _dc_value(data, definition, signal, "W", sweep)
    elif kind in {"crossing_time", "delay"}:
        from .eda import measure_transient
        value = measure_transient(data, [{**definition, "name": "measurement"}])["measurement"]
    else:
        numbers = _real_samples(data[signal], signal)
        if kind == "final":
            value = numbers[-1]
        elif kind == "mean":
            value = math.fsum(numbers) / len(numbers)
        elif kind == "peak_to_peak":
            value = max(numbers) - min(numbers)
        else:
            value = (max if kind == "max" else min)(numbers)
    if not math.isfinite(value):
        raise ValueError("Computed metric is not finite")
    return value


def builtin_spectre_admissions(settings) -> dict[str, dict]:
    return {}


def _spectre_site(ctx: ToolContext, design: dict) -> dict:
    from .onboarding import native_admission

    key = f"{design['pdk']}/{design['stack']}"
    site = native_admission(ctx.settings, "spectre", key)
    if site is None:
        configured = getattr(ctx.settings, "native_spectre_admissions", {})
        site = configured[key] if key in configured else builtin_spectre_admissions(ctx.settings).get(key)
        if site and "model_targets" in site:
            site = {name: value for name, value in site.items() if name != "model_targets"}
    if not site:
        raise ValueError("Spectre build and PDK combination has no site admission")
    for key in ("launcher", "build"):
        value = site.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Spectre build and launcher must be pinned")
    if not re.fullmatch(r"/[A-Za-z0-9_./+-]+", site["launcher"]) or ".." in PurePosixPath(site["launcher"]).parts:
        raise ValueError("Spectre launcher must be an approved absolute path")
    if site.get("analysis_files", {}).keys() - ANALYSIS_FILES.keys():
        raise ValueError("Unsupported Spectre point analysis map")
    for value in site.get("analysis_files", {}).values():
        relative_parts(value)
    return site


# Used by both standalone native model readers on the execution host.
_LOGGED_SITE_MODEL_PATHS = '''
def logged_site_model_paths(names, roots, targets):
    loaded = set()
    for name in names:
        path = Path(name)
        if name in targets:
            resolved = path.resolve(strict=True)
            if str(resolved) != targets[name]:
                raise ValueError(f"Native Spectre log model resolved to a different file: {name}")
            loaded.add(resolved)
        else:
            resolved = path.resolve()
            if any(path.is_relative_to(root) or resolved.is_relative_to(root) for root in roots):
                raise ValueError(f"Native Spectre log records an unadmitted site model: {name}")
    return loaded
'''


_SPECTRE_POINT_RUNNER = _LOGGED_SITE_MODEL_PATHS + r'''
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

spec = json.loads(Path("spectre-point.json").read_text())
targets = spec.get("model_targets")
attempted = False

def drift():
    sys.exit(78 if targets is not None and not attempted else 5)

def resolved(name, expected_target=None):
    try:
        path = Path(name).resolve(strict=True)
    except (OSError, RuntimeError):
        drift()
    if expected_target is not None and str(path) != expected_target:
        drift()
    return path

def verify_file(path, expected, limit):
    sha = hashlib.sha256()
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                drift()
            remaining = info.st_size
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                remaining -= len(block)
                if remaining < 0:
                    drift()
                sha.update(block)
            if remaining:
                drift()
    except OSError:
        drift()
    if sha.hexdigest() != expected:
        drift()

pdk_roots = tuple(Path(r) for r in (spec.get("readonly_roots") or spec.get("pdk_roots") or ("/opt/pdk", "/opt/eda")))

def model_path(name):
    if targets is not None and name not in targets:
        drift()
    path = resolved(name, targets[name] if targets is not None else None)
    if targets is None and not any(path.is_relative_to(r) for r in pdk_roots):
        drift()
    return path

def verify_tools():
    with Path("/etc/machine-id").open("rb") as stream:
        identity = hashlib.sha256(b"edastack-host\0" + stream.read(64).strip()).hexdigest()
    if identity != spec["machine_sha256"]:
        drift()
    for pin in spec["tool_pins"]:
        verify_file(resolved(pin["path"], pin["target"]), pin["sha256"], 4 * 1024**3)

if targets is not None:
    try:
        verify_tools()
    except OSError:
        drift()
model_limit = 4 * 1024**3 if targets is not None else 128 * 1024**2
checked = dict(spec["models"])
models = {}
for name, expected in checked.items():
    path = model_path(name)
    verify_file(path, expected, model_limit)
    models[path] = expected

supplemental = {}
archived = spec.get("archived_model_paths", [])
missing = {model_path(name) for name in archived} - models.keys()
if missing:
    for name, expected in spec["model_candidates"].items():
        path = model_path(name) if targets is not None else Path(name).resolve()
        if path not in missing:
            continue
        if path in models:
            if models[path] != expected:
                drift()
            continue
        if targets is None and not any(path.is_relative_to(r) for r in pdk_roots):
            drift()
        verify_file(path, expected, model_limit)
        models[path] = expected
        supplemental[name] = expected
    if missing - models.keys():
        drift()
if targets is not None:
    checked.update(supplemental)
    required = {model_path(name) for name in spec["required_model_paths"]}
    if not required or required - models.keys():
        drift()
attempted = True
if "checker" in spec:
    with Path("spfchecker.log").open("xb") as log:
        check = subprocess.run(spec["checker"], stdout=log, stderr=subprocess.STDOUT, check=False)
    log = Path("spfchecker.log")
    if log.stat().st_size > 8 * 1024 * 1024:
        sys.exit(4)
    text = log.read_text(errors="replace")
    if (check.returncode or spec["marker"] not in text
            or re.search(r"(?im)\b(?:ERROR|FATAL)\s*:|\bfound errors\b|\b[1-9][0-9]*\s+errors\b", text)):
        sys.exit(4)
code = subprocess.run(spec["spectre"], check=False).returncode
if not code and models:
    log = Path("spectre.log")
    if log.stat().st_size > 8 * 1024 * 1024:
        sys.exit(5)
    text = log.read_text(errors="replace")
    if targets is None:
        ro_alt = "|".join(re.escape(str(r).rstrip("/")) for r in pdk_roots)
        loaded = {Path(item).resolve() for item in re.findall(rf"(?m)^Reading file:\s*((?:{ro_alt})/[^\r\n]+)", text)}
        if not loaded or loaded - models.keys():
            drift()
    else:
        roots = [Path(root) for root in spec["model_roots"]]
        try:
            loaded = logged_site_model_paths(re.findall(r"(?m)^Reading file:[ \t]+(/[^\r\n]+)", text), roots, targets)
        except (OSError, RuntimeError, ValueError):
            drift()
        if required - loaded or loaded - models.keys():
            drift()
        for name, expected in checked.items():
            verify_file(model_path(name), expected, model_limit)
        verify_tools()
if not code and archived:
    Path("spectre-models.json").write_text(json.dumps(supplemental, sort_keys=True))
sys.exit(5 if targets is not None and code == 78 else code)
'''


def _named_replay_analysis(base, analysis):
    return (analysis in {"dc", "ac", "stb", "tran"} and base.analysis_file
            and base.analysis_file not in ANALYSIS_FILES[analysis]
            and not (analysis == "stb" and base.analysis_file in _STB_MARGIN_FILES))


def _replay_index_kinds(base, analysis, ctx, site) -> tuple[str, ...]:
    if not site.get("analysis_files", {}).get(analysis):
        return ()
    # Standard aliases can differ between Maestro capture and standalone Spectre.
    named = _named_replay_analysis(base, analysis)
    if analysis == "dc":
        design = base.manifest["design"]
        key = f"{design['pdk']}/{design['stack']}"
        configured = getattr(ctx.settings, "native_spectre_admissions", {}).get(key)
        if isinstance(configured, dict) and "model_targets" in configured:
            configured = {name: value for name, value in configured.items() if name != "model_targets"}
        if named or site == configured or site == builtin_spectre_admissions(ctx.settings).get(key):
            return ("dc", "dcOp")
    return (analysis,) if named else ()


def _spectre_analysis_file(base, analysis, ctx, site) -> str:
    analysis_files = site.get("analysis_files", {})
    analysis_file = analysis_files.get(analysis)
    admitted_scalar = analysis == "stb" and analysis_file and PurePosixPath(analysis_file).name in _STB_MARGIN_FILES
    if not admitted_scalar and _replay_index_kinds(base, analysis, ctx, site):
        if not base.analysis_file:
            raise ValueError("Frozen DC PSF index does not identify one analysis result")
        if not re.fullmatch(rf"[A-Za-z0-9_.-]+\.{analysis}", base.analysis_file):
            raise ValueError("Frozen Spectre analysis filename does not identify the selected analysis")
        analysis_file = str(PurePosixPath(analysis_file).with_name(base.analysis_file))
    elif analysis == "dc" and {analysis_file, base.analysis_file} == {"dc.dc", "dcOp.dc"}:
        analysis_file = base.analysis_file
    if not analysis_file and analysis == "stb_margin" and "stb" in analysis_files:
        # A site with a qualified STB sweep can expose its companion scalar result.
        curve = PurePosixPath(analysis_files["stb"])
        if curve.name in ANALYSIS_FILES["stb"]:
            analysis_file = str(curve.with_name(_STB_MARGIN_FILES[0]))
    if not analysis_file:
        raise ValueError("The admitted site does not expose this analysis")
    return analysis_file


def _indexed_spectre_output(raw, rows, analysis, kinds, *, named, frozen_label, scalar_fallback):
    if frozen_label is not None and raw.name in _STB_MARGIN_FILES:
        margin = _indexed_stb_margin(raw, rows, frozen_label.removesuffix("-stb"), standard_name=True)
        if margin is None:
            raise ValueError("The admitted STB scalar does not match the frozen analysis instance")
        return margin, False

    names = {raw.name}
    if frozen_label is not None and not named:
        names.update(name for name in ANALYSIS_FILES["stb"] if name not in _STB_MARGIN_FILES)
    elif named and analysis in {"ac", "stb", "tran"}:
        # PSFXL and PSF ASCII can use different type suffixes for the same analysis.
        suffix = f".{analysis}"
        names.add(raw.name.removesuffix(suffix) if raw.name.endswith(2 * suffix) else raw.name + suffix)
    matches = [(label, kind, file) for label, kind, file in rows if file in names]
    if len(matches) == 1 and matches[0][1] in kinds:
        label, _, file = matches[0]
        if frozen_label is not None and label != frozen_label:
            raise ValueError("The rerun STB index does not match the frozen analysis instance")
        return raw.with_name(file), False
    if (not matches and frozen_label and frozen_label.endswith("-stb") and scalar_fallback
            and not raw.is_file() and not any(label == frozen_label for label, _, _ in rows)):
        margin = _indexed_stb_margin(raw, rows, frozen_label.removesuffix("-stb"))
        if margin is not None:
            return margin, True
    raise ValueError("The frozen analysis has no unique matching entry in the rerun index")


def _run_spectre_point(deck, point, ctx, *, parameters=None, timeout=180) -> tuple:
    from .eda import RemoteJob, run_with_native_limits
    base = deck.base if isinstance(deck, StitchedDeck) else deck
    design = base.manifest["design"]
    site = _spectre_site(ctx, design)
    analysis_file = _spectre_analysis_file(base, point["analysis"], ctx, site)
    models = base.site_models
    pinned = site.get("models")
    targets = site.get("model_targets")
    if targets is not None and (not models or any(pinned.get(name) != sha for name, sha in models.items())
                                or base.logged_site_models - pinned.keys()):
        raise ValueError("Frozen Spectre model fingerprint differs from the site admission")
    if (models or base.logged_site_models) and pinned is not None:
        if not isinstance(pinned, dict):
            raise ValueError("Spectre site model fingerprints must be a path-to-hash map")
        if any(models[path] != pinned[path] for path in models.keys() & pinned.keys()):
            raise ValueError("Frozen Spectre model fingerprint differs from the site admission")
    # Spectre can log a resolved path where the manifest stores an alias.
    # Resolve and check both at the execution site before running Spectre.
    archived_paths = sorted(base.logged_site_models) if base.logged_site_models - models.keys() else []
    if len(archived_paths) > SPECTRE_MODEL_PATH_LIMIT:
        raise ValueError("Archived Spectre model closure exceeds the file budget")
    sources = dict(deck.files)
    if parameters is not None:
        sources = _apply_parameters(sources, base.entry, parameters)
    _check_deck_files(sources, base.entry, base.non_circuit_files, "Spectre preflight",
                      dspf_paths=sources.keys() - base.files.keys())
    native_argv = [site["launcher"], "-64", base.entry, "+mt=1", "+lqtimeout", "60", "+escchars",
                   "-format", "psfascii", "-raw", "result.raw", "+log", "spectre.log"]
    argv = native_argv
    logs = ["run/spectre.log"]
    from .settings import configured_readonly_prefixes
    readonly_roots = list(configured_readonly_prefixes(ctx.settings))
    try:
        from .pdk_profile import load_pdk_profile
        prof = load_pdk_profile(design["pdk"])
        mf = (prof.spectre or {}).get("model_file")
        if isinstance(mf, str) and mf.startswith("/"):
            parent = str(PurePosixPath(mf).parent)
            if parent not in readonly_roots:
                readonly_roots.append(parent)
    except Exception:
        pass
    evidence_spec = {"models": models, "spectre": native_argv, "readonly_roots": readonly_roots}
    if targets is not None:
        selected = {edge["literal"] for edge in base.manifest["include_graph"]
                    if edge["to"]["kind"] == "spectre_site_model"}
        if not selected or selected - models.keys():
            raise ValueError("Frozen Spectre netlist lacks its admitted model entry")
        evidence_spec.update(model_targets=targets, model_roots=site["model_roots"],
                             machine_sha256=site["machine_sha256"], required_model_paths=sorted(
                                 selected | base.logged_site_models),
                             tool_pins=list(site["tool_pins"]["spectre"]))
    if archived_paths:
        candidates = {name: sha for name, sha in (pinned or {}).items() if name not in models}
        evidence_spec.update(archived_model_paths=archived_paths, model_candidates=candidates)
        logs.append("run/spectre-models.json")
    if isinstance(deck, StitchedDeck):
        marker = site.get("checker_marker")
        if not marker or not site.get("dspf_binding_marker"):
            raise ValueError("Site has no native DSPF checking and binding evidence configuration")
        if targets is not None:
            checker_path = site["checker_path"]
            evidence_spec["tool_pins"].extend(site["tool_pins"]["spfchecker"])
        else:
            checker_path = resolve_pex_profile(design["pdk"], design["stack"], "typical", "rcc").spfchecker
        evidence_spec.update(marker=marker, checker=[checker_path, deck.dspf_path])
        logs.append("run/spfchecker.log")
    if models or archived_paths or isinstance(deck, StitchedDeck):
        sources.update({"spectre-point.json": json.dumps(evidence_spec), "spectre-point.py": _SPECTRE_POINT_RUNNER})
        argv = ["/usr/bin/python3", "spectre-point.py"]
    job = RemoteJob(ctx, "spectre-point")
    state = run_with_native_limits(job, sources, argv, timeout=timeout,
                                   collect=(*logs, "run/result.raw"))
    if (targets is not None and state.get("state") == "failed" and state.get("termination_verified")
            and not state.get("collection_error") and state.get("returncode") == 78):
        observation = job.observation("Spectre site inputs changed before execution",
                                      evidence_level="administrative", data={"reason": "input_drift"})
        raise PointRunIncomplete(observation.model_copy(update={"execution_status": "not_run"}))
    if state.get("state") != "completed" or not state.get("termination_verified") or state.get("returncode") != 0:
        observation = job.observation("Native Spectre point did not reach a verified completion")
        if not state.get("termination_verified"):
            observation = observation.model_copy(update={"execution_status": "unknown", "evidence_level": "administrative"})
        elif targets is not None and observation.execution_status == "not_run":
            observation = observation.model_copy(update={"evidence_level": "administrative"})
        raise PointRunIncomplete(observation)
    if state.get("collection_error"):
        raise PointRunIncomplete(job.observation("Native Spectre point has incomplete collectable evidence"))
    if archived_paths:
        proof = job.local / "evidence/run/spectre-models.json"
        try:
            with open_owned(ctx.work_dir, proof.relative_to(ctx.work_dir).as_posix()) as (stream, size):
                if size > 256 * 1024:
                    raise ValueError("Model readback exceeds its evidence limit")
                supplemental = json.load(stream)
            if not isinstance(supplemental, dict) or any(
                    name not in candidates or candidates[name] != sha for name, sha in supplemental.items()):
                raise ValueError("Model readback contains an unadmitted fingerprint")
        except (OSError, ValueError) as exc:
            raise PointRunIncomplete(job.observation("Spectre model replay could not be verified", "partial",
                                                     errors=[str(exc)])) from exc
        state = {**state, "supplemental_models": supplemental}
    return job, state, site, analysis_file, native_argv


def _apply_parameters(sources: dict, entry: str, values: dict) -> dict:
    if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", token)
           for name, token in values.items()):
        raise ValueError("Unsafe or non-decimal sizing parameter")
    text = sources[entry].decode("utf-8")
    for name, value in values.items():
        declaration = re.compile(rf"(?m)^(parameters\s+{re.escape(name)}=)[0-9.eE+-]+(?:[a-zA-Z]+)?(\s*)$")
        text, count = declaration.subn(lambda match: match[1] + value + match[2], text)
        if count != 1 or any(re.search(rf"\b{re.escape(name)}\s*=", data.decode("utf-8", errors="ignore"))
                             for path, data in sources.items() if path != entry):
            raise ValueError(f"Sizing parameter {name} needs one unshadowed numeric declaration")
    return {**sources, entry: text.encode("utf-8")}


def run_spectre_point(deck: NetlistSnapshot | StitchedDeck, point: dict, ctx: ToolContext, *,
                      specs=(), parameters=None, timeout=180) -> tuple[dict, dict]:
    base = deck.base if isinstance(deck, StitchedDeck) else deck
    if point != base.manifest["point"]:
        raise ValueError("Requested Spectre point differs from the frozen Maestro point")
    job, state, site, analysis_file, argv = _run_spectre_point(deck, point, ctx, parameters=parameters, timeout=timeout)
    staged = job.local / "run"
    try:
        # Native admission verifies these exact source hashes in the remote run directory.
        checked = {}
        for name in sorted(deck.files.keys() - base.non_circuit_files):
            with (staged / name).open("rb") as source:
                payload = source.read(_NETLIST_LIMIT + 1)
            if len(payload) > _NETLIST_LIMIT:
                raise ValueError("Spectre staged input exceeds the readback bound")
            checked[name] = payload
        _check_deck_files(checked, base.entry, base.non_circuit_files, "Spectre readback",
                          dspf_paths=deck.files.keys() - base.files.keys())
    except SpectreRedlineError as exc:
        raise PointRunIncomplete(job.observation(str(exc), "failed", data=exc.data)) from exc
    except (OSError, ValueError) as exc:
        raise PointRunIncomplete(job.observation("Spectre staged input could not be verified", "partial",
                                                 errors=[str(exc)])) from exc
    root = job.local / "evidence/run"
    log = root / "spectre.log"
    if not log.is_file() or log.stat().st_size > 8 * 1024 * 1024:
        raise PointRunIncomplete(job.observation("Spectre log cannot establish completion", "partial"))
    contents = log.read_text(errors="replace")
    if not _completion_log(contents) or site["build"] not in contents:
        raise PointRunIncomplete(job.observation("Spectre native completion, convergence or build check failed", "failed"))
    extracted = isinstance(deck, StitchedDeck)
    if extracted:
        # The site marker is admitted on a positive and a deliberately broken DSPF fixture.
        absolute = posixpath.join(job.remote, "run", deck.dspf_path)
        marker = (site["dspf_binding_marker"].replace("{path}", deck.dspf_path)
                  .replace("{absolute_path}", absolute))
        if marker not in contents or re.search(r"(?i)SFE-2957|schematic\s+fall.?back", contents):
            raise PointRunIncomplete(job.observation("Native binding of the extracted DUT could not be verified", "partial"))
    raw = root / "result.raw" / analysis_file
    analysis = point["analysis"]
    index_ref = None
    named = _named_replay_analysis(base, analysis)
    frozen_label = base.stb_label if analysis == "stb" else None
    scalar_fallback = analysis == "stb" and _stb_scalar_specs(base, specs, named=named)
    inferred_scalar = False
    kinds = ("stb",) if frozen_label is not None else _replay_index_kinds(base, analysis, ctx, site)
    if kinds:
        # An admitted output path still needs its index entry when the frozen analysis identifies it.
        index = raw.with_name("logFile")
        try:
            raw, inferred_scalar = _indexed_spectre_output(
                raw, _read_psf_index(index), analysis, kinds,
                named=named, frozen_label=frozen_label, scalar_fallback=scalar_fallback,
            )
            index_ref = artifact_ref(ctx, index, "psf_index")
        except (OSError, ValueError) as exc:
            raise PointRunIncomplete(job.observation(f"Exact Spectre {analysis.upper()} output could not be verified",
                                                     "partial", errors=[str(exc)])) from exc
    margin_file = raw if inferred_scalar else None
    if margin_file is None and analysis == "stb" and raw.name not in _STB_MARGIN_FILES:
        margin_file = _stb_margin_companion(raw)
    if not raw.is_file() and analysis in {"stb", "stb_margin"}:
        if raw.name in _STB_MARGIN_FILES:
            raw = next((path for name in _STB_MARGIN_FILES if (path := raw.with_name(name)).is_file()), raw)
        elif margin_file is not None and scalar_fallback:
            raw, inferred_scalar = margin_file, True
    if not raw.is_file():
        raise PointRunIncomplete(job.observation("Exact Spectre point output is missing", "partial"))
    try:
        psf = read_psf_point(ctx.settings, raw, job.local / "point.json")
        raw_ref = artifact_ref(ctx, raw, "psfascii")
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise PointRunIncomplete(job.observation("Spectre completed with invalid raw result evidence",
                                                 "failed", errors=[str(exc)])) from exc
    raw_results = [raw_ref]
    margins, margin_ref = {}, None
    if margin_file is not None:
        # The PSF index attests that the sweep and scalar come from the same named analysis.
        try:
            index_ref = artifact_ref(ctx, raw.with_name("logFile"), "psf_index")
            if margin_file != raw:
                margins = read_psf_point(ctx.settings, margin_file, job.local / "stb-margin.json")
                margin_ref = artifact_ref(ctx, margin_file, "psfascii")
                raw_results.append(margin_ref)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            if inferred_scalar:
                raise PointRunIncomplete(job.observation("Spectre STB scalar lacks a verified PSF index", "partial",
                                                         errors=[str(exc)])) from exc
            ctx.emit("stb_margin_unavailable", {"reason": str(exc)[:200]})
    measures = {}
    for spec in specs:
        frozen = base.measurements.get(spec["id"])
        if not frozen or canonical_hash(frozen) != spec["definition_sha256"] or frozen.get("unit") != spec["unit"]:
            measures[spec["id"]] = _missing(spec["unit"], "Frozen measurement definition mismatch", "unsupported")
            continue
        try:
            measure_ref, value = raw_ref, None
            scalar = _STB_MARGIN_SIGNALS.get(frozen["kind"])
            if (analysis != "stb" or {"input_signal", "negative_input_signal"} & frozen.keys()
                    or not (_signed_stb(analysis, frozen["signal"]) or frozen["signal"] == scalar)):
                scalar = None
            if margin_ref is not None and scalar in margins:
                try:
                    value = measure_definition(margins, {**frozen, "signal": scalar}, "stb_margin")
                except (ValueError, KeyError, TypeError, ArithmeticError):
                    if not _signed_stb(analysis, frozen["signal"]):
                        raise
                else:
                    measure_ref = margin_ref
            if value is None:
                if inferred_scalar and scalar:
                    value = measure_definition(psf, {**frozen, "signal": scalar}, "stb_margin")
                else:
                    value = measure_definition(psf, frozen, analysis, result_name=raw.name)
            passed, margin = measure_limit(value, spec["limit"])
        except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
            measures[spec["id"]] = _missing(spec["unit"], str(exc)[:200], "invalid")
            continue
        native_scalar = scalar and (measure_ref == margin_ref or inferred_scalar or raw.name in _STB_MARGIN_FILES)
        if native_scalar:
            signals = [scalar]
        elif frozen["kind"] in {"idd", "icc"}:
            signals = [_supply_current_signal(psf, frozen["signal"], getattr(psf, "sweep", {}))]
        else:
            signals = list(dict.fromkeys(frozen[key] for key in (
                "signal", "input_signal", "negative_input_signal", "reference_signal", "current_signal") if frozen.get(key)))
        measures[spec["id"]] = {"status": "measured", "value": value, "unit": spec["unit"],
                                "pass": passed, "margin": margin, "analysis_file": measure_ref,
                                "signals": signals, "reason": None}
    log_ref = artifact_ref(ctx, log, "spectre_log")
    entry = artifact_ref(ctx, job.local / "run" / base.entry, "spectre_deck")
    outputs = [*raw_results, index_ref] if index_ref else list(raw_results)
    closure = base.manifest["closure_sha256"]
    if supplemental := state.get("supplemental_models"):
        replay = {"frozen_closure_sha256": closure, "current_site_model_sha256": supplemental}
        closure = canonical_hash(replay)
        replay.update(replay_closure_sha256=closure, historical_model_identity="not_evaluated")
        outputs.append(publish_json(ctx, (job.local / "spectre-model-replay.json").relative_to(ctx.work_dir).as_posix(),
                                    "spectre_model_replay", replay))
    result = {"sim_id": job.id, "representation": "extracted" if extracted else "schematic",
              "design": base.manifest["design"], "point": point, "pex_id": deck.pex_id if extracted else None,
              "phase": _phase(job, ctx, "spectre", argv, site["build"], log_ref, outputs),
              "deck": entry, "closure_sha256": closure,
              "ports": list(deck.ports) if extracted else [], "raw_results": raw_results,
              "measurements": measures}
    return validate("pex", "SimulationPoint", result, pex=PEX_DEFS), psf


def compare_metric(spec: dict, pre: dict | None, post: dict | None, *, pex_id: str, rc_corner: str = "typical") -> dict:
    validate("common", "MetricSpec", spec)
    validate_limit(spec["limit"])
    unit = spec["unit"]
    left = (pre or {}).get("measurements", {}).get(spec["id"], _missing(unit, "Missing pre-sim metric"))
    right = (post or {}).get("measurements", {}).get(spec["id"], _missing(unit, "Missing post-sim metric"))
    design = (post or pre or {}).get("design", {}).get("revision_sha256")
    result = {"point": spec["point"], "metric": spec, "pex_id": pex_id, "rc_corner": rc_corner,
              "design_sha256": design, "pre_sim_id": (pre or {}).get("sim_id"),
              "post_sim_id": (post or {}).get("sim_id"), "pre": left, "post": right, "reasons": [],
              "delta_abs": None, "delta_unit": None, "delta_rel": None, "delta_margin": None, "transition": None}
    if (pre and post and (
            pre["design"] != post["design"] or pre["closure_sha256"] != post["closure_sha256"]
            or pre["point"] != post["point"] or pre["point"] != spec["point"]
            or pre["representation"] != "schematic" or post["representation"] != "extracted"
            or pre["pex_id"] is not None or post["pex_id"] != pex_id)):
        result.update(comparison_status="incomparable", reasons=["identity_mismatch"])
    elif left["status"] == "unsupported" or right["status"] == "unsupported":
        result.update(comparison_status="unsupported", reasons=["measurement_unavailable"])
    elif left["status"] != "measured":
        result.update(comparison_status="missing_pre", reasons=["measurement_unavailable"])
    elif right["status"] != "measured":
        result.update(comparison_status="missing_post", reasons=["measurement_unavailable"])
    elif any(measure["unit"] != unit or measure["analysis_file"] is None for measure in (left, right)):
        result.update(comparison_status="incomparable", reasons=["measurement_domain_mismatch"])
    else:
        pre_pass, pre_margin = measure_limit(left["value"], spec["limit"])
        post_pass, post_margin = measure_limit(right["value"], spec["limit"])
        delta = right["value"] - left["value"]
        transition = f"{'pass' if pre_pass else 'fail'}_to_{'pass' if post_pass else 'fail'}"
        linear = unit not in ("dB", "dBm", "dBc", "dBV")
        result.update(comparison_status="evaluated", delta_abs=delta, delta_unit="dB" if not linear else unit,
                      delta_rel=delta / abs(left["value"]) if linear and abs(left["value"]) > spec["epsilon"] else None,
                      delta_margin=post_margin - pre_margin, transition=transition)
    return validate("pex", "DeltaRow", result, pex=PEX_DEFS)


def model_replay_evidence(simulations):
    return [ref for sim in simulations for ref in sim.get("phase", {}).get("outputs", ())
            if ref["kind"] == "spectre_model_replay"]


def attribute_metric(row: dict, graph: dict, request: dict, ctx: ToolContext) -> tuple[dict, ...]:
    if row["comparison_status"] != "evaluated":
        return ()
    attribution = request["attribution"]
    scope = next((scope for scope in attribution["scopes"] if scope["metric_id"] == row["metric"]["id"]), None)
    return rank_parasitics(graph, scope, row["point"], top_n=attribution["top_n"]) if scope else ()


def markdown_table(headers, rows) -> str:
    def cell(value):
        text = "—" if value is None else str(value)
        text = html.escape(" ".join(text.splitlines()), quote=False)
        return text.replace("\\", "\\\\").replace("|", "\\|")

    def row(values):
        return "| " + " | ".join(cell(value) for value in values) + " |"

    return "\n".join([row(headers), row(["---"] * len(headers)), *(row(values) for values in rows)])


def point_label(point: dict) -> str:
    label = "/".join(point[key] for key in ("test", "corner", "analysis"))
    coords = ", ".join(f"{name}={value}" for name, value in sorted(point["coordinates"].items()))
    return f"{label} ({coords})" if coords else label


def metric_value(value, unit: str | None = None) -> str | None:
    if value is None:
        return None
    text = f"{value:.12g}" if isinstance(value, (int, float)) else str(value)
    return f"{text} {unit}" if unit and unit != "1" else text


def metric_limit(limit: dict | None, unit: str | None = None) -> str | None:
    if limit is None:
        return None
    formatted = []
    for bound, closed, opened in (("lower", "≥", ">"), ("upper", "≤", "<")):
        if limit[bound] is not None:
            formatted.append(f"{closed if limit[bound + '_closed'] else opened} {metric_value(limit[bound], unit)}")
    return ", ".join(formatted)


def render_pre_vs_post(deltas, suspects, *, specs=(), simulations=(), compare=True) -> str:
    by_metric = {(canonical_hash(row["point"]), row["metric"]["id"]): row for row in deltas}
    by_sim = {(canonical_hash(sim["point"]), sim["representation"]): sim["measurements"] for sim in simulations}
    rows = []
    for spec in specs or (row["metric"] for row in deltas):
        point, name = spec["point"], spec["id"]
        identity = canonical_hash(point)
        comparison = by_metric.get((identity, name))
        pre = comparison["pre"] if comparison else by_sim.get((identity, "schematic"), {}).get(name, {})
        post = comparison["post"] if comparison else by_sim.get((identity, "extracted"), {}).get(name, {})
        pre_text = metric_value(pre.get("value"), pre.get("unit")) or pre.get("status") or (
            "missing" if compare else "not requested")
        post_text = metric_value(post.get("value"), post.get("unit")) or post.get("status") or "missing"
        delta = metric_value(comparison["delta_abs"], comparison["delta_unit"]) if comparison else None
        if comparison:
            verdict = (comparison["transition"] or comparison["comparison_status"]).replace("_", " ")
        else:
            passed = post.get("pass")
            verdict = "pass" if passed is True else "fail" if passed is False else "not evaluated"
        rows.append((point_label(point), name, pre_text, post_text, delta, metric_limit(spec["limit"], spec["unit"]), verdict))
    suspect_rows = [(point_label(row["point"]), row["metric_id"], row["rank"], row["subject_id"], metric_value(row["score"]),
                     metric_value(row["score_inputs"]["ground_cap_f"], "F"),
                     metric_value(row["score_inputs"]["coupling_incident_f"], "F"),
                     metric_value(row["score_inputs"]["max_pair_res_ohm"], "Ω"), row["coverage"]) for row in suspects]
    return (
        markdown_table(("Point", "Metric", "Pre-sim", "Post-sim", "Delta", "Limit", "Pass/Fail"), sorted(rows, key=lambda row: row[:2]))
        + "\n\n**Top parasitic suspects**\n\n"
        + (markdown_table(("Point", "Metric", "Rank", "Net", "Score", "Ground C", "Coupling C", "Pair R", "Coverage"),
                          sorted(suspect_rows, key=lambda row: row[:3])) if suspect_rows else "No ranked evidence.")
    )


def run_post_sim(args: dict, ctx: ToolContext) -> Observation:
    simulations, deltas, suspects = [], [], []
    try:
        validate("pex", "PostSimRequest", args, pex=PEX_DEFS)
        if args["attribution"].get("max_variants", 0):
            raise ValueError("Controlled perturbation has no qualified native profile")
        if len(args["snapshots"]) > 20:
            raise ValueError("Post-sim request exceeds the native point budget")
        pex_ref = args["pex_manifest"]
        if pex_ref["kind"] != "pex_manifest":
            raise ValueError("Post-sim requires the verified PEX manifest artifact")
        pex = validate_pex_manifest(read_json_artifact(ctx, pex_ref))
        if any(pex_ref[field] != pex["netlist"][field] for field in ("job_id", "run_id", "host_id")):
            raise ValueError("PEX manifest and DSPF belong to different producers")
        graph = validate("pex", "ParasiticGraph", read_json_artifact(ctx, pex["graph"]), pex=PEX_DEFS)
        if graph["pex_id"] != pex["pex_id"]:
            raise ValueError("Parasitic graph is from a different extraction")
        snapshots = []
        specs_by_point = {}
        for spec in args["specs"]:
            validate_limit(spec["limit"])
            key = canonical_hash(spec["point"])
            specs = specs_by_point.setdefault(key, {})
            if spec["id"] in specs:
                raise ValueError("Duplicate metric for point")
            specs[spec["id"]] = spec
        seen = set()
        for ref in args["snapshots"]:
            snapshot = read_json_artifact(ctx, ref)
            point = snapshot["point"]
            key = canonical_hash(point)
            if key in seen:
                raise ValueError("Post-sim needs a distinct snapshot per point")
            seen.add(key)
            frozen = freeze_maestro_input(snapshot, point, ctx)
            stitched = stitch_dspf(frozen, pex, args["dut"], ctx.work_dir / ("stitched-" + uuid.uuid4().hex[:8]), ctx=ctx)
            specs = tuple(specs_by_point.get(key, {}).values())
            snapshots.append((frozen, stitched, point, specs))
        if specs_by_point.keys() - seen:
            raise ValueError("A required post-sim point has no frozen history")
    except SpectreRedlineError as exc:
        return Observation(execution_status="not_run", summary="Post-sim blocked by the Spectre accuracy redline",
                           evidence_level="administrative", errors=[str(exc)],
                           data={**exc.data, "pre_vs_post_markdown": render_pre_vs_post((), (), specs=args["specs"],
                                                                                      compare=args["compare"])})
    except (ValueError, KeyError, TypeError, OSError) as exc:
        return Observation(execution_status="not_run", summary="Post-sim admission rejected", evidence_level="administrative",
                           errors=[str(exc)], data={"reason": str(exc), "pre_vs_post_markdown": render_pre_vs_post((), ())})

    def observed_data():
        return {"simulations": simulations, "pre_vs_post": deltas,
                "pre_vs_post_markdown": render_pre_vs_post(deltas, suspects, specs=args["specs"],
                                                           simulations=simulations, compare=args["compare"])}

    try:
        for frozen, stitched, point, specs in snapshots:
            pre = None
            if args["compare"]:
                pre, _psf = run_spectre_point(frozen, point, ctx, specs=specs)
                simulations.append(pre)
            post, _psf = run_spectre_point(stitched, point, ctx, specs=specs)
            simulations.append(post)
            if args["compare"]:
                for spec in specs:
                    row = compare_metric(spec, pre, post, pex_id=pex["pex_id"], rc_corner=pex["request"]["rc_corner"])
                    deltas.append(row)
                    suspects.extend(attribute_metric(row, graph, args, ctx))
    except PointRunIncomplete as exc:
        return exc.observation.model_copy(update={"data": {**exc.observation.data, **observed_data()}})
    except SpectreRedlineError as exc:
        return Observation(execution_status="not_run", summary="Post-sim blocked by the Spectre accuracy redline",
                           evidence_level="administrative", errors=[str(exc)], data={**exc.data, **observed_data()})
    except (ValueError, TypeError, KeyError, OSError, subprocess.TimeoutExpired) as exc:
        return Observation(execution_status="succeeded" if simulations else "not_run",
                           verification_status="partial" if simulations else "not_evaluated",
                           evidence_level="native" if simulations else "administrative",
                           summary="Post-sim evidence could not be completed", errors=[str(exc)],
                           data={**observed_data(), "reason": str(exc)})

    measured = [value for sim in simulations if sim["representation"] == "extracted"
                for value in sim["measurements"].values() if value["status"] == "measured"]
    report = validate("pex", "PostReport", {
        "schema_version": 1, "pex_id": pex["pex_id"], "simulations": simulations,
        "pre_vs_post": deltas, "top_rc": suspects,
        "gate1": make_gate(len(simulations), len(simulations), 0, evidence=[s["phase"]["log"] for s in simulations]),
        "gate2": make_gate(len(args["specs"]), len(measured), sum(m["pass"] is False for m in measured),
                           reasons=["missing_measurement"] if len(measured) != len(args["specs"]) else (),
                           evidence=[m["analysis_file"] for m in measured]),
    }, pex=PEX_DEFS)
    compared = sum(row["comparison_status"] == "evaluated" for row in deltas)
    replays = model_replay_evidence(simulations)
    reasons = ["comparison_incomplete"] if compared < len(deltas) else []
    if replays:
        reasons.append("historical_model_unverified")
    if reasons:
        report["gate1"] = make_gate(len(simulations) + len(deltas) + len(replays), len(simulations) + compared, 0,
                                   reasons=reasons, evidence=[*(s["phase"]["log"] for s in simulations), *replays])
    ref = publish_json(ctx, "pre_vs_post.json", "post_report", report)
    receipt = emit_stage_receipt("post_sim", args, "completed", [ctx.job_id], [ref], {"post_report": ref})
    verdict = report["gate2"]["status"] if report["gate1"]["status"] == "passed" else "partial"
    results = {}
    for simulation in simulations:
        if simulation.get("representation") != "extracted":
            continue
        point_name = point_label(simulation["point"])
        for name, measurement in simulation.get("measurements", {}).items():
            if measurement.get("status") == "measured" and isinstance(measurement.get("value"), (int, float)):
                results.setdefault(point_name, {})[name] = measurement["value"]
    checked_count = report["gate2"]["evaluated"]
    engineering_result = ("passed" if report["gate2"]["status"] == "passed" and checked_count > 0 and results
                          else "failed" if report["gate2"]["status"] == "failed" else "not_evaluated")
    return Observation(summary="Spectre extracted DUT rerun completed", verification_status=verdict,
                       data={"post_report": ref, "native_receipt": receipt, "gate1": report["gate1"], "gate2": report["gate2"],
                             "results": results, "spec_summary": {"checked_count": checked_count},
                             "engineering_result": engineering_result,
                             "simulations": simulations,
                             "pre_vs_post_markdown": observed_data()["pre_vs_post_markdown"],
                             "stage_outputs": {"post_report": ref}},
                       artifacts=[{"path": str(ctx.work_dir / ref["path"]), "sha256": ref["sha256"], "kind": "post_report"}])
