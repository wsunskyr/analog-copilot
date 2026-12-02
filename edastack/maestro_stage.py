"""Freeze the completed, bound Maestro history used by a downstream Post-Sim."""
import base64
import cmath
from decimal import Decimal, InvalidOperation
import json
import math
import os
import posixpath
import re
import shlex
import subprocess
import sys
from pathlib import Path, PurePosixPath

from .native_contracts import (artifact_ref, canonical_hash, collected_artifact_root, publish_json,
                               read_json_artifact, relative_parts, validate, verified_artifact)
from .settings import configured_readonly_prefixes


_NATIVE_NAME = re.compile(r"[A-Za-z0-9_.-]{1,80}")
_POINT_NUMBER = re.compile(r"[1-9][0-9]{0,9}")
PSF_ANALYSIS_ENTRY = re.compile(r'(?m)^\s*"[^"]+"\s+"analysisInst"\s+\(\s*"([^"]+)"\s*"([^"]+)"')
_STB_MARGIN_NAMES = ("stb.margin", "stb.margin.stb")
STB_MARGIN_FILES = frozenset(_STB_MARGIN_NAMES)


def _site_model_read_pattern(prefixes=None) -> re.Pattern[str]:
    roots = tuple(prefixes) if prefixes is not None else configured_readonly_prefixes()
    escaped = "|".join(re.escape(p.rstrip("/")) for p in roots if str(p).startswith("/"))
    if not escaped:
        escaped = re.escape("/opt/pdk")
    return re.compile(rf"(?m)^Reading file:[ \t]+((?:{escaped})/[^\r\n]+)")


def _pdk_model_root(pdk: str, pins=None) -> str:
    candidates: list[str] = []
    try:
        from .pdk_profile import load_pdk_profile
        profile = load_pdk_profile(pdk)
        model_file = (profile.spectre or {}).get("model_file")
        if isinstance(model_file, str) and model_file.startswith("/"):
            p = PurePosixPath(model_file)
            candidates.append(str(p.parent))
            if len(p.parents) >= 2:
                candidates.append(str(p.parent.parent))
        if profile.oa_library_path and str(profile.oa_library_path).startswith("/"):
            candidates.append(str(PurePosixPath(profile.oa_library_path).parent))
    except Exception:
        pass
    prefixes = configured_readonly_prefixes()
    for prefix in prefixes:
        candidates.append(f"{prefix.rstrip('/')}/{pdk}")
    if pins:
        pin_paths = [PurePosixPath(p) for p in pins]
        for candidate in candidates:
            if all(pp.is_relative_to(candidate) for pp in pin_paths):
                return candidate
        for prefix in prefixes:
            if all(pp.is_relative_to(prefix) for pp in pin_paths):
                return prefix.rstrip("/")
    return candidates[0] if candidates else f"/opt/pdk/{pdk}"


_SITE_MODEL_READ = _site_model_read_pattern()
_COORDINATE = re.compile(r"([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)([fpnumkKMG]?)")
_COORDINATE_SCALE = {"": 0, "f": -15, "p": -12, "n": -9, "u": -6, "m": -3, "k": 3, "K": 3, "M": 6, "G": 9}
_READ_FILE = """
import base64, os, stat, sys
from pathlib import Path
path = Path(sys.argv[1])
resolved = path.resolve(strict=True)
if resolved != path:
    if not sys.argv[3]:
        raise ValueError("Maestro evidence must be a canonical file")
    history = Path(sys.argv[3])
    source = path.relative_to(history).parts
    target = resolved.relative_to(history).parts
    if (history.resolve(strict=True) != history or len(source) != 4 or len(target) != 4
            or source[2:] != ("netlist", "netlist") or target[0] != "psf"
            or target[2:] != ("netlist", "netlist") or not source[0].isdigit()):
        raise ValueError("Unexpected Maestro shared circuit link")
with os.fdopen(os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
    info = os.fstat(file.fileno())
    if not stat.S_ISREG(info.st_mode) or (resolved != path and info.st_nlink != 1):
        raise ValueError("Maestro evidence is not a regular file")
    data = file.read(int(sys.argv[2]) + 1)
sys.stdout.write(base64.b64encode(data).decode("ascii"))
"""
_FINGERPRINT_MODELS = r"""
import hashlib, json, os, stat, sys
from pathlib import Path

def identity(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]

site = json.load(sys.stdin) if sys.argv[1] == "--site-admission" else None
budget = 4 * 1024**3
hashed = {}
if site:
    with Path("/etc/machine-id").open("rb") as stream:
        machine = hashlib.sha256(b"edastack-host\0" + stream.read(64).strip()).hexdigest()
    if machine != site["machine_sha256"]:
        raise ValueError("Maestro worker is on a different host")
    roots = tuple(Path(root) for root in site["model_roots"])
    names = sorted(site["model_targets"])
else:
    roots = (Path(sys.argv[1]),)
    names = sys.argv[2:]
files = {}
for name in names:
    source = Path(name)
    path = source.resolve(strict=True)
    if not any(source.is_relative_to(root) for root in roots) or not any(path.is_relative_to(root) for root in roots):
        raise ValueError("Site model is outside the admitted PDK root")
    if site and str(path) != site["model_targets"][name]:
        raise ValueError("Site model resolves to a different file")
    if site and path in hashed:
        files[name] = hashed[path]
        continue
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        minimum, limit = (0, budget) if site else (1, 128 * 1024**2)
        if not stat.S_ISREG(info.st_mode) or not minimum <= info.st_size <= limit or (site and info.st_nlink != 1):
            raise ValueError("Site model is not a bounded regular file")
        original = identity(info)
        digest = hashlib.sha256()
        size = 0
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            size += len(block)
            if size > info.st_size:
                raise ValueError("Site model grew during verification")
            digest.update(block)
        if (size != info.st_size or identity(os.fstat(stream.fileno())) != original
                or source.resolve(strict=True) != path or identity(path.stat()) != original):
            raise ValueError("Site model changed during verification")
    files[name] = {"resolved_path": str(path), "file_identity": original, "sha256": digest.hexdigest()}
    if site:
        budget -= size
        hashed[path] = files[name]
if site:
    for name, record in files.items():
        path = Path(name).resolve(strict=True)
        if str(path) != record["resolved_path"] or identity(path.stat()) != record["file_identity"]:
            raise ValueError("Site model changed during verification")
    try:
        logged_site_model_paths(site["observed_paths"], roots, site["model_targets"])
    except (OSError, RuntimeError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}))
        sys.exit(0)
sys.stdout.write(json.dumps(files))
"""


def resolve_testbench_cell(*, tb_cell=None, existing_tb=None, dut_cell=None) -> dict:
    """Resolve a user-authored testbench without selecting an overwrite target."""
    candidate = tb_cell
    if candidate is None and isinstance(existing_tb, dict):
        candidate = existing_tb.get("cell", existing_tb.get("tb_cell"))
    if not isinstance(candidate, str) or not candidate.strip():
        raise ValueError("tb_cell is required when reusing an existing testbench")
    candidate = candidate.strip()
    if candidate in {".", ".."} or "/" in candidate or "\\" in candidate:
        raise ValueError("tb_cell must be a cell name")
    if isinstance(dut_cell, str) and candidate.casefold() == dut_cell.casefold():
        raise ValueError("Testbench must use a separate cell from the DUT")
    return {"cell": candidate, "reuse_existing_tb": True, "replace": False}


def prepare_testbench_reuse(options: dict | None = None, *, tb_cell=None, dut_cell=None) -> dict:
    """Build a non-destructive Maestro run binding for an existing TB view."""
    options = dict(options or {})
    requested = tb_cell if tb_cell is not None else options.get("tb_cell")
    binding = resolve_testbench_cell(tb_cell=requested,
                                     existing_tb=options.get("existing_tb"),
                                     dut_cell=dut_cell or options.get("dut_cell"))
    result = {**options, **binding, "reuse_existing_tb": True, "replace": False}
    result.pop("existing_tb", None)
    return result


reuse_existing_testbench = prepare_testbench_reuse


def capture_for_test_plan(plan, ctx, pdk):
    """Prepare capture automatically for a stage-bound Maestro run or recovery."""
    if not isinstance(plan, dict):
        raise ValueError("Maestro capture requires a frozen test plan")
    required = plan.get("expected_points", [])
    specs = plan.get("specs", [])
    if (not isinstance(required, list) or not all(isinstance(point, dict) and point for point in required)
            or not isinstance(specs, list)):
        raise ValueError("Frozen test plan has invalid Maestro point or spec coverage")
    for spec in specs:
        validate("common", "MetricSpec", spec)
    capture = plan.get("maestro_capture")
    if capture is None:
        full_keys = {"test", "corner", "analysis", "conditions_sha256", "coordinates"}
        points = [point for point in required if full_keys <= point.keys()]
        points = list({canonical_hash(point): point for point in (*points, *(spec["point"] for spec in specs))}.values())
        if not points and not plan.get("site_models") and not plan.get("measurements"):
            # Legacy Pre-Sim stages only consume the normal Maestro receipt.
            return None
        if not points or not plan.get("site_models"):
            raise ValueError("Pre-Sim requires frozen PointKeys and a site model manifest for Maestro capture")
        capture = {"points": points, "measurements": plan.get("measurements", {}), "site_models": plan["site_models"]}
    checked = validate_capture(capture, ctx, pdk)
    point_ids = {canonical_hash(point) for point in checked["points"]}
    if any(not any(row.keys() >= point.keys() and all(row[key] == value for key, value in point.items())
                   for row in checked["points"]) for point in required):
        raise ValueError("Maestro capture omits a required test plan point")
    for spec in specs:
        definition = checked["measurements"].get(spec["id"])
        if (canonical_hash(spec["point"]) not in point_ids or not definition
                or definition.get("unit") != spec["unit"] or canonical_hash(definition) != spec["definition_sha256"]):
            raise ValueError(f"Maestro capture lacks the frozen point or measurement definition for {spec['id']}")
    return checked


def validate_capture(capture, ctx, pdk):
    from .pdk_config import SPECTRE_MODEL_PATH_LIMIT, spectre_models
    from .post_sim import ANALYSIS_FILES

    if not isinstance(capture, dict) or set(capture) != {"points", "measurements", "site_models"}:
        raise ValueError("Maestro capture requires points, measurements and a site model manifest")
    points, measurements = capture["points"], capture["measurements"]
    if (not isinstance(points, list) or not 1 <= len(points) <= 20
            or not isinstance(measurements, dict) or len(measurements) > 32):
        raise ValueError("Maestro capture has invalid point or measurement coverage")
    if not isinstance(capture["site_models"], dict) or capture["site_models"].get("kind") != "spectre_site_model":
        raise ValueError("Maestro capture requires a Spectre site model fingerprint artifact")
    models = read_json_artifact(ctx, capture["site_models"])
    if not isinstance(models, dict) or not 1 <= len(models) <= SPECTRE_MODEL_PATH_LIMIT or any(
            not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{64}", identity)
            for identity in models.values()):
        raise ValueError("Maestro capture has an invalid site model fingerprint manifest")
    if any(not isinstance(definition, dict) or not all(isinstance(definition.get(key), str) and definition[key]
            for key in ("kind", "signal", "unit")) for definition in measurements.values()):
        raise ValueError("Maestro capture has an invalid measurement definition")
    identities = set()
    for point in points:
        validate("common", "PointKey", point)
        test, corner = point["test"], point["corner"]
        identity = canonical_hash(point)
        if (not _NATIVE_NAME.fullmatch(test) or test in {".", ".."}
                or point["analysis"] not in ANALYSIS_FILES or identity in identities):
            raise ValueError("Maestro capture requires unique PointKeys with a supported analysis")
        identities.add(identity)
        if any(model["model_file"] not in models for model in spectre_models(pdk, corner.lower())):
            raise ValueError("Maestro capture omits a frozen PDK model")
    return {**capture, "analysis_files": {point["analysis"]: ANALYSIS_FILES[point["analysis"]] for point in points}}


def bind_builtin_site_models(capture, ctx, design, *, submission=None):
    """Bind the capture to pinned models and the original managed submission."""
    from .onboarding import native_admission
    from .post_sim import builtin_spectre_admissions

    profile = f"{design['pdk']}/{design['stack']}"
    admitted = native_admission(ctx.settings, "spectre", profile, recheck=False)
    binding = ({key: admitted[key] for key in ("admission_sha256", "machine_sha256", "model_roots", "model_targets")}
               if admitted else None)
    if submission is not None:
        binding_sha = canonical_hash(binding) if binding else None
        if submission.get("site_model_binding_sha256") != binding_sha:
            raise ValueError("Original Maestro submission has a different site model admission")
        if "site_models_before" not in submission:
            if binding:
                raise ValueError("Original Maestro submission has no verified site model fingerprints")
            return capture
        before = submission["site_models_before"]
        if not isinstance(before, dict) or not before:
            raise ValueError("Original Maestro submission has no verified site model fingerprints")
        pins = {name: record["sha256"] for name, record in before.items()}
        if admitted and pins != admitted["models"]:
            raise ValueError("Original Maestro submission has a different site model admission")
    elif admitted:
        pins = admitted["models"]
    else:
        builtin = builtin_spectre_admissions(ctx.settings).get(profile)
        configured = getattr(ctx.settings, "native_spectre_admissions", {})
        if not builtin or configured.get(profile, builtin) != builtin:
            return capture
        pins = builtin["models"]
    models = read_json_artifact(ctx, capture["site_models"])
    if models != pins:
        raise ValueError("Spectre admission requires the complete pinned site model manifest")
    return {**capture, "site_model_pins": models, **({"site_model_binding": binding} if binding else {})}


def analysis_output(index: str, analysis: str, candidates) -> str:
    """Select the native analysis result from a Spectre PSF logFile."""
    found = []
    for kind, file in PSF_ANALYSIS_ENTRY.findall(index):
        kind_matches = kind == analysis or (analysis == "dc" and kind == "dcOp")
        if not _NATIVE_NAME.fullmatch(file) or (analysis == "dc" and not kind_matches):
            continue
        if file in candidates or (analysis == "stb_margin" and file in STB_MARGIN_FILES):
            found.append(file)
        elif (analysis in {"ac", "stb", "dc", "tran"} and kind_matches and file.endswith(f".{analysis}")
              and file not in STB_MARGIN_FILES):
            found.append(file)
    if analysis == "stb" and any(file not in STB_MARGIN_FILES for file in found):
        found = [file for file in found if file not in STB_MARGIN_FILES]
    if len(found) != 1:
        raise ValueError(f"Maestro PSF index does not identify one {analysis} analysis result")
    return found[0]


def _point_matches(observed, planned):
    if (not observed["ok"]
            or (observed["test"], observed["corner"]) != (planned["test"], planned["corner"])):
        return False
    conditions = {key: observed[key] for key in ("parameters", "sections")}
    if canonical_hash(conditions) != planned["conditions_sha256"]:
        return False
    for key, value in planned["coordinates"].items():
        match = _COORDINATE.fullmatch(str(observed["parameters"].get(key)))
        if not match:
            return False
        try:
            actual = Decimal(match[1])
            scale = _COORDINATE_SCALE[match[2]]
            if scale:
                parts = actual.as_tuple()
                actual = Decimal((parts.sign, parts.digits, parts.exponent + scale))
            if actual != Decimal(value):
                return False
        except InvalidOperation:
            return False
    return True


def _run_readback(client, command, remaining, *, stdin_json=None):
    from .virtuoso_vxl_pv import _run_remote, _ssh_runner

    payload = json.dumps(stdin_json) if stdin_json is not None else None
    tunnel = getattr(client, "_tunnel", None)
    if tunnel is not None and tunnel.ssh_runner is None:
        result = subprocess.run(command, input=payload, capture_output=True, text=True, timeout=remaining())
        return result.returncode, result.stdout
    remote = shlex.join(command)
    if payload is not None:
        remote += f" <<'EDASTACK_SITE_MODELS'\n{payload}\nEDASTACK_SITE_MODELS\n"
    code, output, _ = _run_remote(_ssh_runner(client), remote, remaining())
    return code, output


def read_site_model_fingerprints(client, request, remaining, *, observed_paths=()):
    """Read bounded native site file digests without collecting PDK contents."""
    from .post_sim import _LOGGED_SITE_MODEL_PATHS

    capture = request["_stage_capture"]
    pins = capture["site_model_pins"]
    binding = capture.get("site_model_binding")
    argv = ["/usr/bin/python3", "-I", "-S", "-B", "-c"]
    try:
        if binding:
            argv.extend((_LOGGED_SITE_MODEL_PATHS + _FINGERPRINT_MODELS, "--site-admission"))
            data = {**binding, "observed_paths": sorted(observed_paths)}
            code, output = _run_readback(client, argv, remaining, stdin_json=data)
        else:
            argv.extend((_FINGERPRINT_MODELS, _pdk_model_root(request["_stage_design"]["pdk"], pins), *sorted(pins)))
            code, output = _run_readback(client, argv, remaining)
        measured = json.loads(output) if code == 0 else None
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        raise ValueError("Could not read native Maestro site model fingerprints") from exc
    if binding and isinstance(measured, dict) and "error" in measured:
        raise ValueError(measured["error"])
    if not isinstance(measured, dict) or measured.keys() != pins.keys():
        raise ValueError("Native Maestro site model fingerprint readback is incomplete")
    for name, expected in pins.items():
        record = measured[name]
        if (not isinstance(record, dict) or not isinstance(record.get("resolved_path"), str)
                or not isinstance(record.get("file_identity"), list) or len(record["file_identity"]) != 5
                or not all(type(value) is int for value in record["file_identity"])):
            raise ValueError("Native Maestro site model file identity is incomplete")
        if record.get("sha256") != expected:
            raise ValueError(f"Native Maestro site model SHA-256 differs for {name}")
        if binding and record["resolved_path"] != binding["model_targets"][name]:
            raise ValueError(f"Native Maestro site model resolves to a different file for {name}")
    return measured


def _copy_native(client, source, target, limit, remaining, *, history_root=None):
    command = ["/usr/bin/python3", "-I", "-S", "-B", "-c", _READ_FILE, str(source), str(limit),
               str(history_root) if history_root else ""]
    code, output = _run_readback(client, command, remaining)
    if code:
        raise ValueError(f"Could not collect native Maestro {source.name}")
    data = base64.b64decode(output.strip(), validate=True)
    if len(data) > limit:
        raise ValueError("Native Maestro history exceeds the collection limit")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    target.write_bytes(data)
    return len(data)


def read_shared_circuit_includes(client, directory, request, history_root, rows, remaining):
    """Read Cadence's shared circuit link within this private completed history."""
    instance = request.get("_instance")
    root = Path(history_root)
    if not instance or ".." in root.parts or not root.is_relative_to(instance["root"]):
        return
    budget = 1024 * 1024
    for row in rows or []:
        if len(row) != 5:
            continue
        point, test = str(row[0]), row[1]
        if not _POINT_NUMBER.fullmatch(point) or not _NATIVE_NAME.fullmatch(test) or test in {".", ".."}:
            continue
        for child in row[4][3] or []:
            if child[:2] != ["netlist", "unavailable"] or budget <= 0:
                continue
            relative = Path(point) / test / "netlist" / "netlist"
            target = directory / "maestro-shared-circuit" / relative
            try:
                budget -= _copy_native(client, root / relative, target, budget, remaining, history_root=root)
                child[1:] = ["complete", target.read_text().splitlines(keepends=True)]
            except (OSError, ValueError):
                continue


def collect_history(client, directory, request, history_root, raw_points, summary, remaining):
    """Collect only files identified by the completed private history readback."""
    from .maestro_setup import parse_point
    from .post_sim import ANALYSIS_FILES, _MODEL_READ
    from .spectre_guard import logical_netlist_lines

    capture = request["_stage_capture"]
    instance = request.get("_instance")
    root = Path(history_root)
    if (instance is None or not root.is_absolute() or ".." in root.parts
            or not root.is_relative_to(instance["root"])):
        raise ValueError("Maestro history capture requires its private managed root")
    pins = capture.get("site_model_pins")
    before = request.get("_site_models_before") or request.get("_managed_maestro", {}).get("site_models_before")
    if pins and not before:
        raise ValueError("Original Maestro submission has no site model fingerprint readback")
    if before and not pins:
        raise ValueError("Original Maestro submission has a different site model admission")
    points, collected, observed_points = [], {}, []
    remaining_bytes = 16 * 1024 * 1024
    for planned in capture["points"]:
        observed = [point for point in summary["points"] if _point_matches(point, planned)]
        if len(observed) != 1:
            candidates = [point for point in summary["points"]
                          if (point["test"], point["corner"]) == (planned["test"], planned["corner"])]
            detail = ""
            if len(candidates) == 1:
                candidate = candidates[0]
                detail = (f"; native parameters {candidate['parameters']!r}, "
                          f"model sections {candidate['sections']!r}")[:260]
            raise ValueError(f"Maestro history lacks one unique completed {planned['test']}/{planned['corner']}/"
                             f"{planned['analysis']} point with the frozen conditions{detail}")
        observed = observed[0]
        conditions = {key: observed[key] for key in ("parameters", "sections")}
        key = (str(observed["point"]), planned["test"])
        if not _POINT_NUMBER.fullmatch(key[0]) or not _NATIVE_NAME.fullmatch(key[1]) or key[1] in {".", ".."}:
            raise ValueError("Maestro history includes an unsafe native point path")
        if key not in collected:
            rows = [row for row in raw_points if (str(row[0]), row[1]) == key]
            if len(rows) != 1 or len(rows[0]) != 5:
                raise ValueError("Maestro point lacks a native circuit readback")
            entry, state, _, children = rows[0][4]
            if entry not in {"input.scs", "input"} or state != "complete":
                raise ValueError("Maestro point has no complete native netlist")
            names = [entry]
            for name, status, _ in children or []:
                if status != "complete" or name in names:
                    raise ValueError("Maestro circuit include readback is incomplete")
                relative_parts(name)
                names.append(name)
            slot = len(collected)
            native = root.joinpath(*key)
            destination = directory / "maestro-capture" / str(slot)
            for name in ["netlist/" + item for item in names] + ["psf/spectre.out", "psf/logFile"]:
                scope = {"history_root": root} if name == "netlist/netlist" else {}
                remaining_bytes -= _copy_native(client, native / name, destination / name,
                                                remaining_bytes, remaining, **scope)
            # A headless Detail export may omit ADE calculator scalars. Keep
            # every analysis file named by the native PSF index for the local
            # AgentStack evaluator.
            psf_index = (destination / "psf/logFile").read_text(encoding="utf-8", errors="replace")
            for _, filename in PSF_ANALYSIS_ENTRY.findall(psf_index):
                if (not _NATIVE_NAME.fullmatch(filename) or remaining_bytes <= 0
                        or (destination / "psf" / filename).is_file()):
                    continue
                try:
                    remaining_bytes -= _copy_native(client, native / "psf" / filename,
                                                    destination / "psf" / filename,
                                                    remaining_bytes, remaining)
                except (KeyError, OSError, TypeError, ValueError):
                    # Preserve the index evidence. The evaluator reports an
                    # unavailable file as an unevaluated metric.
                    continue
            entry_lines = (destination / "netlist" / entry).read_text(encoding="utf-8").splitlines()
            if "analysis_files" in capture and parse_point(entry_lines) != conditions:
                raise ValueError(f"Copied Maestro input changed its conditions for {planned['test']}")
            for name in names:
                if name != entry and name.lower().endswith((".va", ".vams")):
                    continue
                text = (destination / "netlist" / name).read_text(encoding="utf-8")
                if any(re.match(r"^dspf_include\b", line, re.I) for line in logical_netlist_lines(text)):
                    raise ValueError("Pre-Sim capture already includes extracted DSPF parasitics")
            collected[key] = (slot, entry, names, destination)
        slot, entry, names, destination = collected[key]
        psf_files = sorted(path.name for path in (destination / "psf").iterdir()
                           if path.is_file() and path.name not in {"spectre.out", "logFile"})
        row = {"point": planned, "remote_point": observed["point"], "conditions": conditions,
               "entry": entry, "files": names, "slot": slot,
               "psf_files": psf_files}
        if "analysis_files" in capture:
            index = (destination / "psf/logFile").read_text(encoding="utf-8")
            analysis = planned["analysis"]
            candidates = capture["analysis_files"][analysis]
            if analysis == "stb":
                # Allow downstream-supported scalar results while preserving the sealed capture inputs.
                candidates = (*candidates, *ANALYSIS_FILES["stb_margin"])
            row["analysis_file"] = analysis_output(index, analysis, candidates)
        points.append(row)
        observed_points.append({**observed, **planned, **({"analysis_file": row["analysis_file"]}
                                                         if "analysis_file" in row else {})})
    if pins:
        binding = capture.get("site_model_binding")
        pattern = re.compile(_MODEL_READ) if binding else _site_model_read_pattern()
        logs = {slot: set(pattern.findall((folder / "psf/spectre.out").read_text(errors="replace")))
                for slot, _, _, folder in collected.values()}
        measured = read_site_model_fingerprints(client, request, remaining,
                                                observed_paths=set().union(*logs.values()))
        if measured != before:
            raise ValueError("Native Maestro site model file identity changed during simulation")
        _bind_loaded_site_models(points, logs, request["_stage_design"]["pdk"], measured,
                                 site_admitted=bool(binding))
    (directory / "maestro-capture.json").write_text(json.dumps(points, allow_nan=False))
    summary["points"][:] = observed_points + [
        row for row in summary["points"] if (str(row["point"]), row["test"]) not in collected
    ]


def _dc_result_candidates(path: str, analysis: str, result_name: str) -> list[str]:
    """Return ordered OCEAN result-symbol candidates for a DC/operating-point PSF file.

    OCEAN ``results(?resultsDir ...)`` commonly returns aliased names such as ``dcOp``
    or ``dc`` even though ``psf_result_for_path(".../dcOp.dc")`` maps the PSF filename
    to the unaliased ``dcOp-dc`` logFile entry.
    """
    candidates: list[str] = []
    if result_name:
        candidates.append(result_name)
        suffix = f"-{analysis}"
        if result_name.endswith(suffix) and len(result_name) > len(suffix):
            candidates.append(result_name[:-len(suffix)])
    stem = PurePosixPath(path).stem
    if stem:
        candidates.append(stem)
        if not stem.endswith(f"-{analysis}"):
            candidates.append(f"{stem}-{analysis}")
    if analysis in {"dc", "op", "oppoint"}:
        candidates.extend(("dcOp", "dcOp-dc", "dc", "dc-dc"))
    return list(dict.fromkeys(name for name in candidates if name))


_FALLBACK_REMOTE_PATH = re.compile(r"/[A-Za-z0-9_.+/ -]{1,1023}")
_FALLBACK_ANALYSIS_FILE = re.compile(
    r"\.(tran|ac|dc|noise|stb|xf|pz|dcmatch|pss|pac|pnoise|sp|envlp)(?:\.(?:psfxl|sig))?$"
)


def _fallback_q(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _fallback_remote_path(value: str) -> PurePosixPath:
    if (
        not isinstance(value, str)
        or not _FALLBACK_REMOTE_PATH.fullmatch(value)
        or ".." in PurePosixPath(value).parts
        or value.startswith("//")
    ):
        raise ValueError("Remote PSF path must be an absolute path without traversal or shell metacharacters")
    return PurePosixPath(value)


def _fallback_remote_psf_directory(path: str) -> str:
    directory = _fallback_remote_path(path)
    if (
        _FALLBACK_ANALYSIS_FILE.search(directory.name)
        or directory.suffix in {".psfxl", ".sig", ".info"}
        or directory.name in {"logFile", "spectre.out"}
    ):
        directory = directory.parent
    if directory == PurePosixPath("/"):
        raise ValueError("Expected a remote PSF directory or an analysis file within one")
    return str(directory)


def _fallback_psf_result_for_path(path: str) -> str | None:
    name = PurePosixPath(path).name
    match = _FALLBACK_ANALYSIS_FILE.search(name)
    if match is None:
        return None
    analysis = match[1]
    prefix = name[:match.start()].split(".")
    while prefix and prefix[-1] == analysis:
        prefix.pop()
    return ".".join(prefix) + "-" + analysis if prefix else analysis


def _fallback_remote_psf_candidates(path: str, *, trusted_receipt: bool = False) -> str:
    directory = _fallback_remote_psf_directory(path)
    if trusted_receipt:
        return f"list({_fallback_q(directory)})"
    roots = [
        str(_fallback_remote_path(root))
        for root in os.getenv("VB_REMOTE_PSF_ROOTS", "").split(os.pathsep)
        if root
    ]
    if any(root == directory or PurePosixPath(root) in PurePosixPath(directory).parents for root in roots):
        return f"list({_fallback_q(directory)})"
    if "/simulation/" not in directory:
        raise ValueError("PSF path outside allowed native roots. Set VB_REMOTE_PSF_ROOTS for custom result paths.")
    return (
        f'let((home dir prefix) home=getShellEnvVar("HOME") dir={_fallback_q(directory)} '
        'when(home prefix=strcat(home "/simulation/") '
        'when(strlen(dir)>strlen(prefix) && substring(dir 1 strlen(prefix))==prefix list(dir))))'
    )


def _fallback_is_escaped(text: str, index: int) -> bool:
    slash_count = 0
    i = index - 1
    while i >= 0 and text[i] == "\\":
        slash_count += 1
        i -= 1
    return slash_count % 2 == 1


def _fallback_scan_string(text: str, start: int) -> int:
    i = start + 1
    while i < len(text):
        if text[i] == '"' and not _fallback_is_escaped(text, i):
            return i + 1
        i += 1
    return len(text)


def _fallback_scan_group(text: str, start: int) -> int:
    depth = 1
    i = start + 1
    in_str = False
    while i < len(text) and depth:
        ch = text[i]
        if in_str:
            if ch == '"' and not _fallback_is_escaped(text, i):
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        i += 1
    return i


def _fallback_tokenize_top_level(body: str) -> list[str]:
    tokens: list[str] = []
    i, n = 0, len(body)
    while i < n:
        ch = body[i]
        if ch.isspace():
            i += 1
            continue
        if ch == '"':
            j = _fallback_scan_string(body, i)
            tokens.append(body[i:j])
            i = j
            continue
        if ch == "(":
            j = _fallback_scan_group(body, i)
            tokens.append(body[i:j])
            i = j
            continue
        j = i
        while j < n and not body[j].isspace() and body[j] not in "()":
            j += 1
        tokens.append(body[i:j])
        i = j
    return tokens


def _fallback_unescape_skill_string(value: str) -> str:
    chars: list[str] = []
    i = 0
    escapes = {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\"}
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            chars.append(escapes.get(nxt, "\\" + nxt))
            i += 2
            continue
        chars.append(ch)
        i += 1
    return "".join(chars)


def _fallback_is_single_complete_skill_list(raw: str) -> bool:
    text = (raw or "").strip()
    if not text.startswith("("):
        return False
    depth = 0
    in_string = False
    escaped = False
    for index, character in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue
        if character == '"':
            in_string = True
        elif character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth < 0 or (depth == 0 and index != len(text) - 1):
                return False
    return depth == 0 and not in_string


def _fallback_parse_sexpr(tok: str):
    tok = (tok or "").strip()
    if not tok or tok == "nil":
        return None
    if tok == "t":
        return True
    if tok.startswith('"') and tok.endswith('"') and len(tok) >= 2:
        return _fallback_unescape_skill_string(tok[1:-1])
    if tok.startswith("(") and tok.endswith(")"):
        return [_fallback_parse_sexpr(item) for item in _fallback_tokenize_top_level(tok[1:-1])]
    return tok


def _load_dc_oppoint_bridge_helpers(settings=None):
    """Load PSF/SKILL helpers from virtuoso_bridge when available, else pure-Python fallbacks."""
    try:
        from virtuoso_bridge.spectre.waveforms import (
            psf_result_for_path,
            remote_psf_candidates,
            remote_psf_directory,
        )
        from virtuoso_bridge.virtuoso.skill_output import is_single_complete_skill_list, parse_sexpr
        return (
            psf_result_for_path,
            remote_psf_candidates,
            remote_psf_directory,
            is_single_complete_skill_list,
            parse_sexpr,
        )
    except ModuleNotFoundError as exc:
        if exc.name != "virtuoso_bridge" and not (exc.name or "").startswith("virtuoso_bridge."):
            raise
        candidate = (
            settings.resolved_bridge_src()
            if hasattr(settings, "resolved_bridge_src")
            else (Path(settings.bridge_src) if getattr(settings, "bridge_src", None) else None)
        )
        if candidate is None and getattr(settings, "bridge_root", None):
            cand = Path(settings.bridge_root) / "src"
            if cand.is_dir():
                candidate = cand
        if candidate is not None and Path(candidate).is_dir():
            src = str(candidate)
            if src not in sys.path:
                sys.path.insert(0, src)
            try:
                from virtuoso_bridge.spectre.waveforms import (
                    psf_result_for_path,
                    remote_psf_candidates,
                    remote_psf_directory,
                )
                from virtuoso_bridge.virtuoso.skill_output import (
                    is_single_complete_skill_list,
                    parse_sexpr,
                )
                return (
                    psf_result_for_path,
                    remote_psf_candidates,
                    remote_psf_directory,
                    is_single_complete_skill_list,
                    parse_sexpr,
                )
            except ModuleNotFoundError:
                pass
    return (
        _fallback_psf_result_for_path,
        _fallback_remote_psf_candidates,
        _fallback_remote_psf_directory,
        _fallback_is_single_complete_skill_list,
        _fallback_parse_sexpr,
    )


def evaluate_captured_psf(settings, directory, capture_points, measurements, specs, *, client=None,
                          history_root=None):
    """Evaluate Stage metric specs from PSF files collected by ``collect_history``."""
    from .post_sim import measure_definition, read_psf_point
    from .maestro_setup import evaluate_psf_metrics

    bridge_src = (
        settings.resolved_bridge_src()
        if hasattr(settings, "resolved_bridge_src")
        else (Path(settings.bridge_src) if getattr(settings, "bridge_src", None) else None)
    )
    if bridge_src is None and getattr(settings, "bridge_root", None):
        bridge_src = Path(settings.bridge_root) / "src"
    if bridge_src is None:
        raise ValueError("PSF parser bridge_src is not configured")
    cache = {}
    evaluated_dir = Path(directory) / "maestro-psf-evaluated"
    evaluated_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    def native_metric(row, definition):
        if client is None or history_root is None:
            raise ValueError("native PSF analysis file is unavailable")
        from .maestro_waveform import _native_waveforms
        from .post_sim import PsfPointData

        point = row["point"]
        remote_point = row.get("remote_point", int(row.get("slot", 0)) + 1)
        remote = posixpath.join(str(history_root), str(remote_point), point["test"], "psf",
                                str(row["analysis_file"]))
        source = {"kind": "maestro_receipt", "path": remote}
        analysis = point["analysis"]
        signal = definition["signal"]
        if analysis in {"ac", "stb"}:
            request = {"analysis": analysis, "signals": [signal], "responses": [(signal, None)],
                       "max_points": 8192}
            native = _native_waveforms(client, source, request, 120)
            parts = native["responses"][0]
            values = [10 ** (magnitude / 20) * cmath.exp(1j * math.radians(angle))
                      for magnitude, angle in zip(parts["magnitude"]["y"], parts["phase"]["y"])]
            data = PsfPointData({signal: values, "freq": parts["magnitude"]["x"]},
                                {"name": "freq", "unit": "Hz"}, str(row["analysis_file"]))
            # A native STB result already is the signed loop response.  Remove
            # optional AC input fields so the metric evaluator does not treat
            # it as a differential AC transfer.
            definition = {key: value for key, value in definition.items()
                          if key not in {"input_signal", "negative_input_signal"}}
            return measure_definition(data, definition, analysis, result_name=str(row["analysis_file"]))

        candidates = [signal]
        if definition.get("kind") in {"idd", "icc"}:
            terminal = definition.get("maestro_terminal", "")
            candidates = list(dict.fromkeys([signal, terminal, terminal.replace("/", ":", 1),
                                             terminal.replace("/", "", 1)]))
        native = None
        selected = None
        last_error = None
        for candidate in candidates:
            if not candidate:
                continue
            try:
                native = _native_waveforms(client, source, {"analysis": analysis, "signals": [candidate],
                                                              "max_points": 8192}, 120)
                selected = candidate
                break
            except (OSError, ValueError, RuntimeError) as exc:
                last_error = exc
        if native is None and analysis in {"dc", "op", "oppoint"}:
            # Operating-point values are scalar in the native PSF result and
            # therefore cannot pass through the vector waveform reader.
            (
                psf_result_for_path,
                remote_psf_candidates,
                remote_psf_directory,
                is_single_complete_skill_list,
                parse_sexpr,
            ) = _load_dc_oppoint_bridge_helpers(settings)
            from .maestro_setup import q

            path = remote
            directory = remote_psf_directory(path)
            result_name = psf_result_for_path(path) or analysis
            result_candidates = _dc_result_candidates(path, analysis, result_name)
            result_names_expr = " ".join(q(name) for name in result_candidates)
            candidates_expr = remote_psf_candidates(path, trusted_receipt=True)
            current_first = definition.get("kind") in {"idd", "icc"}
            primary_reader = "i" if current_first else "v"
            secondary_reader = "v" if current_first else "i"
            primary_unit = "A" if current_first else "V"
            initial_reader = "nil" if current_first else "car(errset(getData(matched ?result result ?resultsDir directory) nil))"
            getdata_fallback = (
                'unless(numberp(value) value=car(errset(getData(matched ?result result ?resultsDir directory) nil)) unit="A")\n'
                '      unless(numberp(value) value=car(errset(getData(alternate ?result result ?resultsDir directory) nil)) unit="A" matched=alternate)'
                if current_first else
                'unless(numberp(value) value=car(errset(getData(alternate ?result result ?resultsDir directory) nil)) matched=alternate)'
            )
            for candidate in candidates:
                if not candidate:
                    continue
                program = f'''let((directory candidates entry available result rname value matched unit alternate)
  candidates={candidates_expr}
  foreach(entry candidates
    when(!directory && isDir(if(listp(entry) then car(entry) else entry))
      directory=if(listp(entry) then car(entry) else entry)))
  if(!directory then list("psf_directory_missing_or_outside_roots") else
    available=results(?resultsDir directory)
    foreach(rname list({result_names_expr})
      unless(result
        result=car(setof(item available symbolp(item) && get_pname(item)==rname))))
    unless(result
      available=car(errset(results(?noAlias t ?resultsDir directory) nil))
      foreach(rname list({result_names_expr})
        unless(result
          result=car(setof(item available symbolp(item) && get_pname(item)==rname)))))
    if(!result then list("analysis_missing_or_ambiguous" directory) else
      matched={q(candidate)} alternate=if(substring(matched 1 1)=="/" then substring(matched 2) else strcat("/" matched))
      value={initial_reader} unit={q(primary_unit)}
      unless(numberp(value) value=car(errset({primary_reader}(matched ?result result ?resultsDir directory) nil)))
      unless(numberp(value) value=car(errset({primary_reader}(alternate ?result result ?resultsDir directory) nil)) matched=alternate)
      {getdata_fallback}
      unless(numberp(value) value=car(errset({secondary_reader}(matched ?result result ?resultsDir directory) nil)) unit={q("V" if current_first else "A")})
      unless(numberp(value) value=car(errset({secondary_reader}(alternate ?result result ?resultsDir directory) nil)) unit={q("V" if current_first else "A")} matched=alternate)
      list("ok" directory get_pname(result) matched value unit))))'''
                reply = client.execute_skill(" ".join(line.strip() for line in program.splitlines() if line.strip()),
                                             timeout=120, retry_connect=False)
                raw = (reply.output or "").strip()
                if reply.ok and not reply.errors and len(raw) <= 1_000_000 and is_single_complete_skill_list(raw):
                    record = parse_sexpr(raw)
                    if (isinstance(record, list) and len(record) == 6 and record[0] == "ok"
                            and record[1] == directory and isinstance(record[3], str)):
                        try:
                            scalar = float(record[4])
                        except (TypeError, ValueError):
                            scalar = math.nan
                        if not math.isfinite(scalar):
                            last_error = ValueError(raw[:300])
                            continue
                        selected = record[3]
                        value = scalar
                        unit = record[5] if record[5] in {"A", "I", "V"} else None
                        data = PsfPointData({selected: [value]}, {"signal_units": {selected: unit}},
                                            str(row["analysis_file"]))
                        eval_def = (definition if (current_first and ":" not in signal
                                                   and selected.removeprefix("/") in {f"{signal.removeprefix('/')}:p",
                                                                                      f"{signal.removeprefix('/')}:1"})
                                    else {**definition, "signal": selected})
                        return measure_definition(data, eval_def, analysis,
                                                  result_name=str(row["analysis_file"]))
                if raw:
                    last_error = ValueError(raw[:300])
                elif reply.errors:
                    last_error = ValueError(str(reply.errors)[:300])
        if native is None or selected is None:
            raise ValueError(str(last_error) if last_error else "native PSF signal is unavailable")
        trace = native["traces"][selected]
        data = PsfPointData({selected: trace["y"], trace["x_name"]: trace["x"]},
                            {"name": trace["x_name"], "unit": trace["x_unit"],
                             "signal_units": {selected: trace["y_unit"]}},
                            str(row["analysis_file"]))
        is_current = definition.get("kind") in {"idd", "icc"}
        eval_def = (definition if (is_current and ":" not in signal
                                   and selected.removeprefix("/") in {f"{signal.removeprefix('/')}:p",
                                                                      f"{signal.removeprefix('/')}:1"})
                    else {**definition, "signal": selected})
        return measure_definition(data, eval_def, analysis,
                                  result_name=str(row["analysis_file"]))

    def reader(row, definition):
        slot = str(row.get("slot", 0))
        analysis_file = str(row.get("analysis_file"))
        names = row.get("psf_files") or []
        base = Path(directory) / "maestro-capture" / slot / "psf"
        path = base / analysis_file
        if not analysis_file or analysis_file not in names or not path.is_file():
            raise ValueError("indexed native PSF analysis file is unavailable")
        key = str(path)
        if key not in cache:
            try:
                cache[key] = read_psf_point(settings, path, evaluated_dir / f"{len(cache)}.json")
            except (OSError, ValueError, subprocess.TimeoutExpired):
                cache[key] = None
        if cache[key] is None:
            return native_metric(row, definition), path.name
        value = measure_definition(cache[key], definition, row["point"]["analysis"], result_name=path.name)
        return value, path.name

    return evaluate_psf_metrics(capture_points, measurements, specs, reader)


def _bind_loaded_site_models(points, logs, pdk, measured, *, site_admitted):
    from .pdk_config import spectre_models

    targets = {name: record["resolved_path"] for name, record in measured.items()}
    aliases = {**targets, **{path: path for path in targets.values()}}
    by_slot = {}
    for slot, loaded in logs.items():
        if site_admitted:
            # The host probe has rejected any unadmitted reads under the model roots.
            loaded = loaded & aliases.keys()
        if not loaded or loaded - aliases.keys():
            raise ValueError("Native Maestro log does not establish an admitted site model closure")
        loaded_targets = {aliases[path] for path in loaded}
        by_slot[slot] = {name: measured[name]["sha256"] for name in sorted(targets)
                         if targets[name] in loaded_targets}
    for row in points:
        hashes = by_slot[row["slot"]]
        expected = spectre_models(pdk, row["point"]["corner"].lower())
        if any(model["model_file"] not in hashes for model in expected):
            raise ValueError("Native Maestro did not log the selected PDK model")
        row["site_model_sha256"] = hashes


def _stage_inputs(request, *, include_stb_margin_aliases=False):
    capture = request.get("_stage_capture")
    files = (capture or {}).get("analysis_files", {})
    original_names = _STB_MARGIN_NAMES[:1]
    if tuple(files.get("stb_margin", ())) in (original_names, _STB_MARGIN_NAMES):
        # P4 and P2 sealed the same scalar point with different filename tables.
        names = _STB_MARGIN_NAMES if include_stb_margin_aliases else original_names
        capture = {**capture, "analysis_files": {**files, "stb_margin": names}}
    return canonical_hash([request.get("_stage_probe"), capture, request.get("_stage_design")])


def seal_terminal(ctx, directory, request):
    names = ("worker_result.json", "before/stage-oa.json", "after/stage-oa.json",
             "maestro_results.json", "maestro-capture.json", "schematic-oa.json",
             "vxl-stage/stage-oa.json", "vxl.json", "symbol-source.json", "symbol-draft.json", "symbol-publish.json")
    paths = [directory / name for name in names if (directory / name).is_file()]
    paths.extend(path for path in sorted((directory / "maestro-capture").rglob("*")) if path.is_file())
    evidence = [artifact_ref(ctx, path, "maestro_terminal") for path in paths]
    if sum(ref["bytes"] for ref in evidence) > 32 * 1024 * 1024:
        raise ValueError("Managed stage terminal evidence exceeds the recovery budget")
    return {"folder": directory.name, "job_id": ctx.job_id, "input_sha256": _stage_inputs(request),
            "evidence": evidence}


def restore_terminal(ctx, directory, request, terminal):
    input_sha256 = terminal["input_sha256"]
    if (input_sha256 != _stage_inputs(request)
            and input_sha256 != _stage_inputs(request, include_stb_margin_aliases=True)):
        raise ValueError("Recovered native result has different frozen stage inputs")
    if sum(ref["bytes"] for ref in terminal["evidence"]) > 32 * 1024 * 1024:
        raise ValueError("Managed stage terminal evidence exceeds the recovery budget")
    for ref in terminal["evidence"]:
        folder, *parts = relative_parts(ref["path"])
        if (folder != terminal["folder"] or not parts or ref["run_id"] != ctx.run_id
                or ref["job_id"] != terminal["job_id"]):
            raise ValueError("Recovered native evidence has a different producer")
        target = directory.joinpath(*parts)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # The sealed lane receipt remains valid even if the producer was
        # interrupted before its outer job manifest could be finalized.
        source = collected_artifact_root(ctx.settings, ref)
        with verified_artifact(source, ref) as stream:
            target.write_bytes(stream.read(ref["bytes"]))
    result = json.loads((directory / "worker_result.json").read_bytes())
    data = result["data"]
    if request.get("operation") in {None, "maestro"}:
        if data.get("state") != "completed" or any(data.get(key) != request.get(key) for key in ("history", "marker")):
            raise ValueError("Recovered result does not match the original completed Maestro history")
    elif result["execution_status"] != "succeeded":
        raise ValueError("Recovered stage write or binding check did not succeed")
    elif (expected := request.get("_stage_expected_layout_rev")) is not None:
        layout = data.get("stage_layout")
        observed = layout["sha256"] if layout is not None else data.get("layout_revision")
        if observed != expected:
            raise ValueError("Recovered layout differs from the authorized layout revision")
    result["artifacts"] = [{"path": str(directory / name), "kind": kind}
                           for name, kind in (("maestro_results.json", "maestro_results"), ("vxl.json", "vxl_readback"))
                           if (directory / name).is_file()]
    data["terminal_recovered"] = True
    return result


def publish_history(ctx, directory, request, data):
    from .post_sim import _INCLUDE, _netlist_lines, freeze_maestro_input

    capture = request["_stage_capture"]
    probe = request["_stage_probe"]
    expected_ref = capture["site_models"]
    expected_models = read_json_artifact(ctx, expected_ref)
    pins = capture.get("site_model_pins")
    snapshots = []
    points = json.loads((directory / "maestro-capture.json").read_text())
    if [row["point"] for row in points] != capture["points"]:
        raise ValueError("Collected Maestro history does not cover the frozen PointKeys")
    if pins:
        if expected_models != pins:
            raise ValueError("Collected Maestro history refers to a different site model manifest")
        for row in points:
            recorded = row.get("site_model_sha256")
            if (not isinstance(recorded, dict) or not recorded
                    or any(name not in pins or digest != pins[name] for name, digest in recorded.items())):
                raise ValueError("Collected Maestro history lacks verified site model fingerprints")
    for index, row in enumerate(points):
        models, model_ref = expected_models, expected_ref
        if pins:
            models = row["site_model_sha256"]
            model_ref = publish_json(ctx, f"maestro-site-models-{index}.json", "spectre_site_model", models)
        folder = directory / "maestro-capture" / str(row.get("slot", index))
        netlist = folder / "netlist"
        captured = set(row["files"])
        entry = row["entry"]
        files = {entry: artifact_ref(ctx, netlist / entry, "spectre_deck")}
        pending, edges = [entry], []
        while pending:
            name = pending.pop()
            for line in _netlist_lines((netlist / name).read_text()):
                if match := _INCLUDE.fullmatch(line):
                    directive, literal, section = match.groups()
                    kind = "verilog_a" if directive.lower() == "ahdl_include" else "spectre_deck"
                    if kind == "spectre_deck" and literal in models:
                        included = model_ref
                    else:
                        child = posixpath.normpath(posixpath.join(posixpath.dirname(name), literal))
                        if child not in captured:
                            raise ValueError(f"Native Maestro include is missing its captured source: {literal}")
                        if child not in files:
                            files[child] = artifact_ref(ctx, netlist / child, kind)
                            if kind == "spectre_deck":
                                pending.append(child)
                        included = files[child]
                        if included["kind"] != kind:
                            raise ValueError(f"Native Maestro include has conflicting types: {literal}")
                    edges.append({"from": files[name]["artifact_id"], "to": included,
                                  "literal": literal, "section": section})
        if set(files) != captured:
            raise ValueError("Native Maestro captured sources do not match the include graph")
        lcv = probe["targets"]["maestro_setup"]
        receipt = publish_json(ctx, f"maestro-history-{index}.json", "spectre_history", {
            "state": "completed", "design": request["_stage_design"], "point": row["point"],
            "native_run_id": request["_instance"]["ref"]["launch_id"] + "/" + data["history"],
            "history": data["history"], "marker": data["marker"],
            "session_lcv": [lcv[key] for key in ("lib", "cell", "view")],
            "setup_sha256": probe["revisions"]["maestro_setup"],
            "log": artifact_ref(ctx, folder / "psf/spectre.out", "spectre_log"),
            "raw_index": artifact_ref(ctx, folder / "psf/logFile", "psf_index"),
            "entry": files[row["entry"]], "include_graph": edges, "conditions": row["conditions"],
            "measurements": capture["measurements"],
            **({"analysis_file": row["analysis_file"]} if "analysis_file" in row else {}),
        })
        snapshot = freeze_maestro_input(receipt, row["point"], ctx).manifest
        snapshots.append(publish_json(ctx, f"maestro-snapshot-{index}.json", "tb_snapshot", snapshot))
    return snapshots
