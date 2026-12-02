"""Maestro (ADE Assembler) setup, incremental update, run and result reading for one testbench.

Measured on a Cadence IC reference deployment:
- a global variable shadows a test variable of the same name in the netlister;
  setup materializes defaults for overridden names in each test so test values take precedence;
- a corner's variables override global ones, and its model section (set through the axl model API) replaces
  the test's modelFiles section for that corner's points;
- maeExportOutputView without ?testName writes every test x corner; with ?testName only that test.
So process and stimulus corners are corners of one test, not one test per corner.
"""
from __future__ import annotations

import csv
import json
import math
import os
from pathlib import PurePosixPath
import re
import shlex
from uuid import uuid4

from .native_contracts import canonical_hash, measure_limit
from .pdk_profile import PdkProfileV2, load_pdk_profiles
from .pdk_registry import PdkConfigView, get_pdk_config, load_pdk_registry, maestro_preset
from .settings import configured_readonly_prefixes
from .spectre_guard import (logical_netlist_lines, netlist_violations, option_violations, require_accuracy,
                            selected_netlist_lines, skill_violations)


PDK_PRESETS = PdkConfigView(maestro_preset)
_DEFAULT_PDK = os.environ.get("ANALOG_COPILOT_DEFAULT_PDK") or os.environ.get("EDASTACK_MANAGED_PDK") or ""


def resolve_model_section(spectre, model_file, section):
    if (not isinstance(section, str) or model_file != spectre.get("model_file")
            or spectre.get("legacy_section", spectre.get("default_section")) != spectre.get("default_section")
            or section in spectre.get("sections", ())):
        return section
    return spectre.get("corners", {}).get(section, section)


def __getattr__(name: str):
    # Resolve the legacy constants on demand so importing Maestro needs no site config.
    key = {"MODEL_FILE": "model_file", "NOMINAL_SECTION": "section"}.get(name)
    if key is None:
        raise AttributeError(name)
    default_pdk = os.environ.get("ANALOG_COPILOT_DEFAULT_PDK") or os.environ.get("EDASTACK_MANAGED_PDK") or _DEFAULT_PDK
    if not default_pdk:
        pdks = list(PDK_PRESETS)
        if not pdks:
            raise ValueError(
                "No PDK profiles are configured. Copy configs/pdk/foundry_example.json.example "
                "to ~/.analog-copilot/pdk/<your_pdk>.json or run 'analog-copilot bootstrap'."
            )
        default_pdk = pdks[0]
    return PDK_PRESETS[default_pdk][key]

DEFAULT_OPPOINT_PARAMS = ["region", "ids", "gm", "gds", "vth", "vdsat"]
OUTPUT_TYPES = {"point", "wave"}
RUN_MODES = {
    "Single Run, Sweeps and Corners",
    "Monte Carlo Sampling",
    "Worst Case Corners",
    "Design Optimization",
    "Sensitivity Analysis",
}
MC_SAMPLING_METHODS = {"random", "lds", "lhs", "halton", "sobol"}
SPEC_OPS = {">=", "<=", ">", "<", "==", "!="}

ANALYSES = {"tran", "ac", "dc", "noise", "stb", "xf", "pz", "sp", "dcmatch", "pss", "pac", "pnoise", "envlp"}
_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,39}")
_DEV_PATH = re.compile(r"/?[A-Za-z][A-Za-z0-9_/.<>-]{0,119}")
_STB_INSTANCE = re.compile(r"[A-Za-z_][A-Za-z0-9_<>-]*(?:[./][A-Za-z_][A-Za-z0-9_<>-]*)*")
_CELL = re.compile(r"[A-Za-z0-9_.-]{1,200}")
_HISTORY = re.compile(r"[A-Za-z0-9_.-]{1,80}")
_VALUE = re.compile(r"[^\"\\\n\r]{1,200}")
_OP_OUT_NAME = re.compile(r"^op__(?P<dev>[A-Za-z0-9_]+)__(?P<param>[A-Za-z0-9_]+)$")
_CIRCUIT_INCLUDE = r"(?:include|dspf_include|ahdl_include|\.include|\.inc|\.lib)"
_INCLUDE_LINE = re.compile(rf'^{_CIRCUIT_INCLUDE}\s+"([^"]+)"(?:\s|$)', re.I)
_INCLUDE_PREFIX = re.compile(rf"^{_CIRCUIT_INCLUDE}(?:\s|$)", re.I)
_INCLUDE_SECTION = re.compile(r'section\s*=\s*"?([\w.-]+)"?', re.I)
_RELATIVE_INPUT = r"[A-Za-z0-9_.+ -]+(?:/[A-Za-z0-9_.+ -]+)*"


def q(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _name(value, what: str) -> str:
    if not isinstance(value, str) or not _NAME.fullmatch(value):
        raise ValueError(f"{what} {value!r} must start with a letter and use letters, digits and _ (at most 40)")
    return value


def _values(mapping, what: str) -> dict:
    if mapping is None:
        return {}
    if not isinstance(mapping, dict):
        raise ValueError(f"{what} must be an object of name -> value")
    out = {}
    for key, value in mapping.items():
        _name(key, f"{what} name")
        if isinstance(value, bool) or not isinstance(value, (str, int, float)):
            raise ValueError(f"{what} {key}: value must be a string or number")
        value = str(value)
        if not _VALUE.fullmatch(value):
            raise ValueError(f"{what} {key}: value must be 1-200 characters without quotes or backslashes")
        out[key] = value
    return out


def design_variables(scope, what):
    primary = _values(scope.get("vars", scope.get("variables")), what)
    if {"vars", "variables"} <= scope.keys() and primary != _values(scope["variables"], what):
        raise ValueError(f"{what}: vars and variables conflict")
    return primary


def _expr(value, what: str) -> str:
    if (not isinstance(value, str) or not value.strip() or len(value) > 2000
            or any(not 32 <= ord(char) <= 126 for char in value)):
        raise ValueError(f"{what}: expr must be one ASCII line of at most 2000 characters")
    depth = 0
    quoted = escaped = False
    for char in value:
        if escaped:
            escaped = False
        elif char == "\\" and quoted:
            escaped = True
        elif char == '"':
            quoted = not quoted
        elif not quoted:
            depth += (char == "(") - (char == ")")
            if depth < 0:
                break
    if depth or quoted:
        raise ValueError(f"{what}: unbalanced parentheses or quotes in {value!r}")
    return value.strip()


def _analysis_options(kind, value, what, *, default_stb_range):
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise ValueError(f"{what} must be an object of name -> value")
    options = {}
    for key, item in value.items():
        _name(key, f"{what} name")
        if key == "saveOppoint" and type(item) is bool:
            item = "t" if item else "nil"
        if not isinstance(item, (str, int, float)) or isinstance(item, bool):
            raise ValueError(f"{what} {key} must be a string or number")
        options[key] = _expr(str(item), f"{what} {key}")
    # A new STB setup needs a sweep range. Updates can use the existing range.
    if (kind == "stb" and default_stb_range
            and not {"start", "stop", "center", "span", "values", "param"} & options.keys()
            and options.get("sweep", "Frequency") == "Frequency"
            and options.get("rangeType", "Start-Stop") == "Start-Stop"):
        options.update(start="1", stop="10G")
    if kind in {"ac", "stb", "noise"}:
        _normalize_frequency_sweep(options, what)
    if kind == "stb":
        _normalize_stb_options(options, what)
    return options


_STB_PROBE_MODES = {
    "diff": "differential",
    "differential": "differential",
    "se": "single-ended",
    "single": "single-ended",
    "single-ended": "single-ended",
    "single_ended": "single-ended",
}
_STB_LOCALGND_NET = re.compile(r"/?[A-Za-z_][A-Za-z0-9_<>!-]{0,119}")


def _normalize_stb_options(options: dict, what: str) -> None:
    raw_probe_type = options.get("probeType")
    if isinstance(raw_probe_type, str) and raw_probe_type.strip().lower() in _STB_PROBE_MODES:
        mode = _STB_PROBE_MODES[raw_probe_type.strip().lower()]
        options.setdefault("stbProbeMode", mode)
        options["probeType"] = "Probe Instance"
    if "stbProbeMode" in options:
        raw_mode = options["stbProbeMode"].strip().lower()
        if raw_mode not in _STB_PROBE_MODES:
            raise ValueError(f"{what} stbProbeMode must be 'single-ended' or 'differential'")
        options["stbProbeMode"] = _STB_PROBE_MODES[raw_mode]
    if "probe" in options:
        options["probe"] = _stb_probe_path(options["probe"])
        if options.get("stbProbeMode") == "differential":
            options.setdefault("probeType", "Probe Instance")
    if "localgnd" in options:
        options["localgnd"] = _stb_localgnd_path(options["localgnd"])


def _normalize_frequency_sweep(options, what):
    # maeSetAnalysis accepts arbitrary keys, but the form ignores `points`.
    # A point count defaults to points per decade unless a linear sweep is requested.
    if (points := options.pop("points", None)) is not None:
        key = "lin" if "lin" in options or options.get("incrType") == "Linear" else "dec"
        options.setdefault(key, points)
    if {"dec", "lin"} <= options.keys():
        raise ValueError(f"{what} cannot specify both dec and lin")
    if "dec" in options:
        options.setdefault("incrType", "Logarithmic")
        options.setdefault("stepTypeLog", "Points Per Decade")
    if "lin" in options:
        options.setdefault("incrType", "Linear")
        options.setdefault("stepTypeLin", "Number of Steps")
    if {"center", "span"} & options.keys():
        options.setdefault("rangeType", "Center-Span")
    elif {"start", "stop"} & options.keys():
        options.setdefault("rangeType", "Start-Stop")


def _stb_probe_path(value):
    if isinstance(value, str):
        text = value.strip()
        if text.lower().endswith(":probe"):
            text = text[:-6]
        if text.startswith("/") and _STB_INSTANCE.fullmatch(text[1:]):
            return "/" + text[1:].replace(".", "/")
        if _STB_INSTANCE.fullmatch(text):
            return "/" + text.replace(".", "/")
    return value


def _stb_localgnd_path(value):
    if isinstance(value, str):
        text = value.strip()
        if text == "0":
            return "0"
        if _STB_LOCALGND_NET.fullmatch(text):
            return text if text.startswith("/") else "/" + text
    return value


def _num(value, what: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{what} must be a finite number")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{what} must be a finite number") from exc
    if not math.isfinite(num):
        raise ValueError(f"{what} must be a finite number")
    return num


def _validate_spec(spec, what: str) -> dict:
    if not isinstance(spec, dict) or not spec:
        raise ValueError(f"{what}: spec must be an object")
    if "op" in spec or "value" in spec:
        if set(spec) != {"op", "value"}:
            raise ValueError(f"{what}: operator spec needs exactly op and value")
        if spec["op"] not in SPEC_OPS:
            raise ValueError(f"{what}: spec op must be one of {', '.join(sorted(SPEC_OPS))}")
        return {"op": spec["op"], "value": _num(spec["value"], f"{what} spec value")}
    if set(spec) <= {"min", "max"} and ("min" in spec or "max" in spec):
        out = {}
        if "min" in spec:
            out["min"] = _num(spec["min"], f"{what} spec min")
        if "max" in spec:
            out["max"] = _num(spec["max"], f"{what} spec max")
        if "min" in out and "max" in out and out["min"] > out["max"]:
            raise ValueError(f"{what}: spec min must be <= max")
        return out
    raise ValueError(f"{what}: spec must use either {{op, value}} or {{min, max}}")


def _validate_sweeps(sweeps) -> dict[str, str]:
    if sweeps is None:
        return {}
    if not isinstance(sweeps, dict):
        raise ValueError("sweeps must be an object mapping variable names to sweep specs")
    out: dict[str, str] = {}
    for var, spec in sweeps.items():
        _name(var, "sweep variable")
        if isinstance(spec, list):
            if not spec or len(spec) > 200 or any(isinstance(x, bool) or not isinstance(x, (str, int, float)) for x in spec):
                raise ValueError(f"sweep {var}: list must contain 1-200 strings or numbers")
            items = [str(x).strip() for x in spec]
            if any(not item or not _VALUE.fullmatch(item) for item in items):
                raise ValueError(f"sweep {var}: invalid list element")
            out[var] = "{Inclusion List}" + " ".join(items) + "{Inclusion List}"
        elif isinstance(spec, dict):
            keys = set(spec)
            if keys == {"start", "stop", "step"}:
                start = str(spec["start"])
                step = str(spec["step"])
                stop = str(spec["stop"])
                if any(isinstance(spec[k], bool) or not isinstance(spec[k], (str, int, float)) for k in keys):
                    raise ValueError(f"sweep {var}: start/step/stop must be strings or numbers")
                if any(not _VALUE.fullmatch(v) for v in (start, step, stop)):
                    raise ValueError(f"sweep {var}: invalid range values")
                out[var] = f"{{From/To}}Linear:{start}:{step}:{stop}{{From/To}}"
            elif keys == {"values"} and isinstance(spec["values"], list) and spec["values"]:
                items = [str(x).strip() for x in spec["values"]]
                if any(isinstance(x, bool) or not isinstance(x, (str, int, float)) or not _VALUE.fullmatch(str(x))
                       for x in spec["values"]):
                    raise ValueError(f"sweep {var}: invalid values list")
                out[var] = "{Inclusion List}" + " ".join(items) + "{Inclusion List}"
            else:
                raise ValueError(f"sweep {var}: object form needs {{start, stop, step}} or {{values}}")
        elif isinstance(spec, str) and spec.strip() and _VALUE.fullmatch(spec.strip()):
            text = spec.strip()
            parts = text.split(":")
            if "{" not in text and len(parts) == 3 and all(parts):
                out[var] = f"{{From/To}}Linear:{parts[0]}:{parts[1]}:{parts[2]}{{From/To}}"
            else:
                out[var] = text
        else:
            raise ValueError(f"sweep {var}: spec must be a string, list of values, or {{start, stop, step}}")
    return out


def _validate_mc_options(mc_options) -> dict | None:
    if mc_options is None:
        return None
    if not isinstance(mc_options, dict) or not mc_options:
        raise ValueError("mc_options must be a non-empty object")
    allowed = {"numPoints", "samplingMethod", "seed", "saveAllPoints", "variation"}
    extra = set(mc_options) - allowed
    if extra:
        raise ValueError("mc_options does not take: " + ", ".join(sorted(extra)))
    out = {}
    if "numPoints" in mc_options:
        n = mc_options["numPoints"]
        if type(n) is not int or not 1 <= n <= 100000:
            raise ValueError("mc_options.numPoints must be an integer from 1 to 100000")
        out["numPoints"] = n
    if "samplingMethod" in mc_options:
        m = mc_options["samplingMethod"]
        if m not in MC_SAMPLING_METHODS:
            raise ValueError("mc_options.samplingMethod must be one of " + ", ".join(sorted(MC_SAMPLING_METHODS)))
        out["samplingMethod"] = m
    if "seed" in mc_options:
        seed = mc_options["seed"]
        if type(seed) is not int or seed < 0:
            raise ValueError("mc_options.seed must be a non-negative integer")
        out["seed"] = seed
    if "saveAllPoints" in mc_options:
        if type(mc_options["saveAllPoints"]) is not bool:
            raise ValueError("mc_options.saveAllPoints must be true or false")
        out["saveAllPoints"] = mc_options["saveAllPoints"]
    if "variation" in mc_options:
        var = mc_options["variation"]
        if var not in ("all", "mismatch", "process"):
            raise ValueError("mc_options.variation must be all, mismatch or process")
        out["variation"] = var
    return out


def _op_output_name(dev_key: str, param: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_]", "_", dev_key)
    name = f"op__{clean}__{param}"
    if len(name) > 40:
        raise ValueError(f"oppoint output name {name!r} exceeds 40 characters")
    return name


def _materialize_test_defaults(tests, global_vars):
    local_names = {name for test in tests for name in test["vars"]}
    defaults = {name: value for name, value in global_vars.items() if name in local_names}
    inherited = {name: {"value": value, "tests": [test["name"] for test in tests if name not in test["vars"]]}
                 for name, value in defaults.items()}
    for test in tests:
        test["vars"] = {**defaults, **test["vars"]}
    return {name: value for name, value in global_vars.items() if name not in defaults}, inherited


def _validate_tests(tests, *, require_tests: bool, require_analyses: bool):
    if tests is None:
        if require_tests:
            raise ValueError("tests must list 1 to 8 tests; put process and stimulus variants in corners of one test")
        return [], {}
    if not isinstance(tests, list) or not 1 <= len(tests) <= 8:
        raise ValueError("tests must list 1 to 8 tests; put process and stimulus variants in corners of one test")
    checked_tests = []
    oppoint_map: dict[str, dict[str, dict[str, str]]] = {}
    test_allowed = {"name", "analyses", "outputs", "vars", "variables", "oppoint_devices", "oppoint_params"}
    for test in tests:
        if not isinstance(test, dict) or set(test) - test_allowed:
            raise ValueError("each test takes name, analyses, outputs, vars, oppoint_devices and oppoint_params")
        name = _name(test.get("name"), "test name")
        analyses = test.get("analyses")
        if analyses is None and not require_analyses:
            options = {}
        else:
            if not isinstance(analyses, dict) or not analyses or set(analyses) - ANALYSES:
                raise ValueError(
                    f"test {name}: analyses must map analysis names ({', '.join(sorted(ANALYSES))}) to options, "
                    'e.g. {"tran": {"stop": "20n"}}'
                )
            options = {kind: _analysis_options(kind, opts, f"test {name} {kind} option",
                                               default_stb_range=require_analyses)
                       for kind, opts in analyses.items()}
        require_accuracy([violation for kind, opts in options.items()
                          for violation in option_violations(opts, f"Maestro test {name}/{kind} options")])
        outputs = []
        for output in test.get("outputs") or []:
            if not isinstance(output, dict) or not {"name", "expr"} <= set(output) or set(output) - {"name", "expr", "output_type", "spec"}:
                raise ValueError(f"test {name}: each output needs name and expr (plus optional output_type and spec)")
            out_name = _name(output["name"], "output name")
            out_type = output.get("output_type", "point")
            if out_type not in OUTPUT_TYPES:
                raise ValueError(f"test {name} output {out_name}: output_type must be point or wave")
            entry = {
                "name": out_name,
                "expr": _expr(output["expr"], f"test {name} output {out_name}"),
                "output_type": out_type,
            }
            if "spec" in output and output["spec"] is not None:
                if out_type != "point":
                    raise ValueError(f"test {name} output {out_name}: a waveform cannot have a scalar spec")
                entry["spec"] = _validate_spec(output["spec"], f"test {name} output {out_name}")
            outputs.append(entry)

        op_devs = test.get("oppoint_devices")
        op_params = test.get("oppoint_params")
        if op_devs == []:
            op_devs = None
        if op_params == []:
            op_params = None
        if op_params is not None and op_devs is None:
            raise ValueError(f"test {name}: oppoint_params requires non-empty oppoint_devices")
        if op_devs is not None:
            if not isinstance(op_devs, list):
                raise ValueError(
                    f"test {name}: oppoint_devices must list 1 to 20 device paths "
                    '(e.g. ["/X_DUT/M0", "/X_DUT/M1"])'
                )
            if not 1 <= len(op_devs) <= 20:
                raise ValueError(
                    f"test {name}: oppoint_devices must list 1 to 20 device paths (got {len(op_devs)}); "
                    "select <=20 critical bias/signal-path devices or split across tests"
                )
            if op_params is None:
                checked_params = list(DEFAULT_OPPOINT_PARAMS)
            else:
                if not isinstance(op_params, list) or not 1 <= len(op_params) <= 20:
                    suffix = f" (got {len(op_params)})" if isinstance(op_params, list) else ""
                    raise ValueError(f"test {name}: oppoint_params must list 1 to 20 parameter names{suffix}")
                checked_params = [_name(p, f"test {name} oppoint param") for p in op_params]
            seen_devs = set()
            for raw_dev in op_devs:
                if not isinstance(raw_dev, str):
                    raise ValueError(f"test {name}: invalid oppoint device {raw_dev!r}")
                cleaned_dev = re.sub(r"/+", "/", raw_dev.strip())
                if not cleaned_dev or not _DEV_PATH.fullmatch(cleaned_dev):
                    raise ValueError(f"test {name}: invalid oppoint device {raw_dev!r}")
                dev_key = cleaned_dev.lstrip("/")
                if not dev_key or dev_key in seen_devs:
                    raise ValueError(f"test {name}: duplicate or empty oppoint device {raw_dev!r}")
                seen_devs.add(dev_key)
                dev_path = "/" + dev_key
                for param in checked_params:
                    out_name = _op_output_name(dev_key, param)
                    outputs.append({
                        "name": out_name,
                        "expr": f"OP({q(dev_path)} {q(param)})",
                        "output_type": "point",
                    })
                    oppoint_map.setdefault(name, {})[out_name] = {"device": dev_key, "param": param}

        if len({o["name"] for o in outputs}) != len(outputs):
            raise ValueError(f"test {name}: output names must be unique")
        local = design_variables(test, f"test {name} vars")
        checked_tests.append({"name": name, "analyses": options, "outputs": outputs, "vars": local})
    if len({t["name"] for t in checked_tests}) != len(checked_tests):
        raise ValueError("test names must be unique")
    return checked_tests, oppoint_map


def _retry_payload(request: dict) -> dict:
    keys = ("action", "lib", "cell", "tests", "waitSeconds", "history", "marker", "profile", "allow_floating_ground")
    return {key: request[key] for key in keys if key in request}


_SETUP_ARGUMENTS = {
    "view", "pdk", "tests", "vars", "variables", "corners", "model_file", "section", "nominal", "replace",
    "sweeps", "run_mode", "mc_options",
}
_ACTION_ARGUMENTS = {
    "setup": _SETUP_ARGUMENTS,
    "update": _SETUP_ARGUMENTS - {"replace"},
    "run": {"waitSeconds", "tests", "view", "pdk", "allow_floating_ground"},
    "results": {"history", "marker", "waitSeconds", "tests", "view", "pdk"},
}


def unsupported_arguments(args, action):
    fields = _ACTION_ARGUMENTS.get("results" if action == "status" else action)
    if fields is None:
        return set()
    return set(args) - fields - {"action", "lib", "cell", "profile", "timeout_seconds", "prior_job_id"}


def validate(args: dict) -> dict:
    """Validate setup, update, run, or the results/status read of an exact history."""
    action = args.get("action", "setup")
    if action == "status":
        action = "results"
    if action not in ("setup", "update", "run", "results"):
        raise ValueError("action must be setup, update, run, results or status")
    request: dict = {"action": action}
    for key in ("lib", "cell"):
        if not isinstance(args.get(key), str) or not _CELL.fullmatch(args[key]):
            raise ValueError(f"{key} must be the testbench library or cell name")
        request[key] = args[key]
    extra = unsupported_arguments(args, action)
    if extra:
        raise ValueError(f"action {action} does not take: " + ", ".join(sorted(extra)))
    if action in ("run", "results"):
        wait = args.get("waitSeconds", 240 if action == "run" else 0)
        if type(wait) is not int or not 0 <= wait <= 240:
            raise ValueError("waitSeconds must be an integer from 0 to 240")
        request["waitSeconds"] = wait
        if "tests" in args:
            tests = args["tests"]
            if not isinstance(tests, list) or not 1 <= len(tests) <= 8:
                raise ValueError("tests must list 1 to 8 test names")
            names = []
            for test in tests:
                name = test.get("name") if isinstance(test, dict) else test
                if not isinstance(name, str) or not name.strip():
                    raise ValueError("tests entries must be non-empty names or objects with a non-empty name")
                names.append(name)
            request["tests"] = names
        if action == "results":
            raw_history = args.get("history")
            if raw_history is None:
                request["history"] = None
            else:
                if not isinstance(raw_history, str) or not _HISTORY.fullmatch(raw_history):
                    raise ValueError("results needs a valid history name, e.g. Interactive.3 or MonteCarlo.0.RO")
                request["history"] = raw_history
            marker = args.get("marker")
            if marker is not None and (not isinstance(marker, str) or not re.fullmatch(r"/tmp/eda_mae_[0-9a-f]{8}", marker)):
                raise ValueError("marker must be the value run reported")
            request["marker"] = marker
        if "allow_floating_ground" in args:
            if not isinstance(args["allow_floating_ground"], bool):
                raise ValueError("allow_floating_ground must be true or false")
            request["allow_floating_ground"] = args["allow_floating_ground"]
        ignored = {}
        if "view" in args:
            view = args["view"]
            if view not in ("maestro", "schematic"):
                retry = {**_retry_payload(request), **{key: args[key] for key in ("profile",) if key in args}}
                raise ValueError(f"Saved setup is {request['lib']}/{request['cell']}/maestro. Retry with {json.dumps(retry)}")
            if view == "schematic":
                ignored["view"] = view
            request["view"] = "maestro"
        if "pdk" in args:
            pdk = args["pdk"]
            if not isinstance(pdk, str) or not _CELL.fullmatch(pdk):
                raise ValueError("pdk must be a preset name")
            ignored["pdk"] = pdk
        if ignored:
            request["ignored_redundant_args"] = ignored
        return request

    if action == "update":
        mutators = {"tests", "vars", "variables", "corners", "model_file", "section", "nominal", "sweeps",
                    "run_mode", "mc_options", "pdk"}
        if not (set(args) & mutators):
            raise ValueError("update requires at least one of tests, vars, corners, model_file, section, nominal, sweeps, run_mode, mc_options, pdk")

    view = args.get("view", "schematic")
    if not isinstance(view, str) or not _CELL.fullmatch(view):
        raise ValueError("view must be the testbench schematic view name")

    pdk = args.get("pdk")
    config = get_pdk_config(pdk) if pdk is not None else None

    global_vars = design_variables(args, "vars")
    checked_tests, oppoint_map = _validate_tests(
        args.get("tests"),
        require_tests=(action == "setup"),
        require_analyses=(action == "setup"),
    )
    if action == "setup":
        global_vars, inherited = _materialize_test_defaults(checked_tests, global_vars)
        if inherited:
            request["test_variable_defaults"] = inherited

    corners = []
    shorthand_corners: set[str] = set()
    for corner in args.get("corners") or []:
        if isinstance(corner, str):
            name = _name(corner, "corner name")
            shorthand_corners.add(name)
            corner = {"name": name}
        if not isinstance(corner, dict) or set(corner) - {"name", "section", "temperature", "vars"}:
            raise ValueError("each corner takes name, section, temperature and vars")
        name = _name(corner.get("name"), "corner name")
        if name.lower() == "nominal":
            raise ValueError("Nominal is Maestro's own corner; name corners differently")
        section = corner.get("section")
        if section is not None and (not isinstance(section, str) or not _NAME.fullmatch(section)):
            raise ValueError(f"corner {name}: section must be a model section such as ss_lib")
        local = _values(corner.get("vars"), f"corner {name} vars")
        if "temperature" in corner:
            local["temperature"] = _values({"temperature": corner["temperature"]}, f"corner {name}")["temperature"]
        corners.append({"name": name, "section": section, "vars": local})
    if len(corners) > 32 or len({c["name"] for c in corners}) != len(corners):
        raise ValueError("corners: at most 32, with unique names")

    configure_model = action == "setup" or pdk is not None or "model_file" in args or "section" in args
    corner_sections = any(c["section"] for c in corners)
    needs_preset = (
        (configure_model and not {"model_file", "section"} <= args.keys())
        or (not configure_model and corner_sections)
        or (configure_model and pdk is not None)
    )
    if config is None and needs_preset:
        fallback_pdk = os.environ.get("ANALOG_COPILOT_DEFAULT_PDK") or os.environ.get("EDASTACK_MANAGED_PDK") or _DEFAULT_PDK
        if not fallback_pdk:
            registry = load_pdk_registry(allow_empty=True)
            if len(registry) == 1:
                fallback_pdk = next(iter(registry))
            else:
                raise ValueError(
                    "pdk is required when default_pdk is unset"
                    + (
                        f" (available: {', '.join(sorted(registry))})"
                        if registry
                        else ". Copy configs/pdk/foundry_example.json.example to ~/.analog-copilot/pdk/<your_pdk>.json or run 'analog-copilot bootstrap'."
                    )
                )
        config = get_pdk_config(fallback_pdk)
    preset = maestro_preset(config) if config is not None else {}
    profile = PdkProfileV2.from_dict(config) if config is not None else None
    declared_models = list(profile.model_files) if profile is not None else []
    spectre_cfg = config.get("spectre", {}) if config is not None else {}
    is_composite_parallel = (
        len(declared_models) > 1
        and (
            spectre_cfg.get("include_style") == "composite_parallel"
            or spectre_cfg.get("default_section") is not None
        )
    )
    if profile is not None:
        # Keep all parallel sections for composite RF/multi-section model libraries.
        if len(declared_models) > 1 and (
            "model_file" not in args
            or (is_composite_parallel and args.get("model_file") == spectre_cfg.get("model_file"))
        ):
            preset["model_files"] = list(declared_models)
            preset["model_file"] = declared_models[0]["model_file"]
            # Composite and nominal multi-file closures do not have one
            # section selector.  Each model file carries its own section.
            preset["section"] = None

    def _resolve_composite_includes(base_models: list[dict], key: str | None) -> list[dict] | None:
        if not key or not base_models:
            return None
        corner_includes = spectre_cfg.get("corner_includes") or {}
        site_corners = spectre_cfg.get("corners") or {}
        # 1. Exact or case-insensitive corner_includes lookup.
        for candidate in (key, key.lower(), key.upper()):
            entry = corner_includes.get(candidate)
            if isinstance(entry, dict) and entry.get("includes"):
                return [
                    {"model_file": str(item["model_file"]), "section": str(item["section"])}
                    for item in entry["includes"]
                    if isinstance(item, dict) and item.get("model_file") and item.get("section")
                ]
        # 2. Match via corners alias map or primary section name in corner_includes.
        mapped = site_corners.get(key, site_corners.get(key.lower(), site_corners.get(key.upper(), key)))
        for entry in corner_includes.values():
            if not isinstance(entry, dict) or not entry.get("includes"):
                continue
            inc = entry["includes"]
            if inc and isinstance(inc[0], dict) and str(inc[0].get("section", "")).casefold() == str(mapped).casefold():
                return [
                    {"model_file": str(item["model_file"]), "section": str(item["section"])}
                    for item in inc
                    if isinstance(item, dict) and item.get("model_file") and item.get("section")
                ]
        # 3. Fallback: switch primary MOS model entry's section while preserving all companion passive sections.
        valid_sections = set(spectre_cfg.get("sections") or ())
        if not valid_sections or mapped in valid_sections:
            primary_mf = base_models[0]["model_file"]
            return [{"model_file": primary_mf, "section": str(mapped)}, *base_models[1:]]
        return None

    model_files = None
    if configure_model:
        model_file = args.get("model_file", preset.get("model_file"))
        if not isinstance(model_file, str) or not model_file.startswith("/") or not _VALUE.fullmatch(model_file):
            raise ValueError("model_file must be an absolute path on the Virtuoso host")
        if model_file.lower().endswith(".dspf"):
            raise ValueError("Use eda_post_simulate with the frozen Maestro history to include extracted DSPF")
        _validate_trusted_model_path(model_file, pdk=pdk, what="model_file")
        section = args.get("section", preset.get("section"))
        if preset.get("model_files") and (
            "model_file" not in args
            or (is_composite_parallel and args.get("model_file") == spectre_cfg.get("model_file"))
        ):
            if not is_composite_parallel and (corner_sections or "section" in args):
                raise ValueError("this PDK uses multiple nominal model files; selecting a section requires model_file")
            model_files = list(preset["model_files"])
            if is_composite_parallel and "section" in args and isinstance(args["section"], str):
                resolved_nom = _resolve_composite_includes(model_files, args["section"])
                if resolved_nom is None:
                    raise ValueError(f"section {args['section']!r} is not declared for PDK {pdk or _DEFAULT_PDK}")
                model_files = resolved_nom
                section = None
            for mf_entry in model_files:
                if isinstance(mf_entry, dict) and isinstance(mf_entry.get("model_file"), str):
                    _validate_trusted_model_path(mf_entry["model_file"], pdk=pdk, what="model_files")
            if config is not None and corners:
                site_corners = spectre_cfg.get("corners") or {}
                for corner in corners:
                    raw_sec = corner["section"]
                    if raw_sec is None and corner["name"] in shorthand_corners:
                        raw_sec = site_corners.get(
                            corner["name"],
                            site_corners.get(corner["name"].lower(), corner["name"]),
                        )
                    if raw_sec is not None:
                        resolved_corner = _resolve_composite_includes(model_files, raw_sec)
                        if resolved_corner:
                            for mf_entry in resolved_corner:
                                _validate_trusted_model_path(mf_entry["model_file"], pdk=pdk, what="model_files")
                            corner["section"] = resolved_corner[0]["section"]
                            corner["model_files"] = resolved_corner
                        else:
                            corner["section"] = resolve_model_section(spectre_cfg, model_file, raw_sec)
        if model_files is None and (not isinstance(section, str) or not _NAME.fullmatch(section)):
            raise ValueError("section must be the nominal model section, e.g. tt_lib")
        if config is not None and model_files is None:
            spectre = config["spectre"]
            section = resolve_model_section(spectre, model_file, section)
            site_corners = spectre.get("corners", {})
            for corner in corners:
                raw_sec = corner["section"]
                if raw_sec is None and corner["name"] in shorthand_corners:
                    raw_sec = site_corners.get(corner["name"], site_corners.get(corner["name"].lower()))
                corner["section"] = resolve_model_section(spectre, model_file, raw_sec)
    else:
        model_file = None
        section = None

    if action == "setup":
        nominal = args.get("nominal", not corners)
        if not isinstance(nominal, bool):
            raise ValueError("nominal and replace must be true or false")
        if not nominal and not corners:
            raise ValueError("nominal false needs at least one corner")
    else:
        nominal = args.get("nominal") if "nominal" in args else None
        if nominal is not None and not isinstance(nominal, bool):
            raise ValueError("nominal must be true or false")

    replace = args.get("replace", False)
    if not isinstance(replace, bool):
        raise ValueError("nominal and replace must be true or false")

    sweeps = _validate_sweeps(args.get("sweeps"))
    for test in checked_tests:
        if swept := sorted(sweeps.keys() & test["vars"].keys()):
            raise ValueError(f"test {test['name']}: global sweep {', '.join(swept)} needs a single variable scope")
    run_mode = args.get("run_mode")
    if run_mode is not None:
        if not isinstance(run_mode, str) or run_mode not in RUN_MODES:
            raise ValueError("run_mode must be one of: " + ", ".join(sorted(RUN_MODES)))
    mc_options = _validate_mc_options(args.get("mc_options"))
    if mc_options is not None and run_mode is None:
        run_mode = "Monte Carlo Sampling"

    if corner_sections and model_file is None:
        model_file = preset["model_file"]
        _validate_trusted_model_path(model_file, pdk=pdk, what="model_file")

    request.update(
        view=view,
        pdk=pdk,
        tests=checked_tests,
        vars=global_vars,
        corners=corners,
        model_file=model_file,
        section=section,
        nominal=nominal,
        replace=replace,
        sweeps=sweeps,
        run_mode=run_mode,
        mc_options=mc_options,
        oppoint_map=oppoint_map,
    )
    if model_files is not None:
        request["model_files"] = model_files
    if config is not None:
        request["config_sha256"] = config["config_sha256"]
    return request


def extract_meta(request: dict) -> dict:
    """Extract persisted metadata from a validated setup/update request."""
    specs = []
    output_expressions: dict[str, dict[str, str]] = {}
    for test in request.get("tests") or []:
        tname = test.get("name")
        for out in test.get("outputs") or []:
            if tname and out.get("name") and out.get("expr"):
                output_expressions.setdefault(tname, {})[out["name"]] = out["expr"]
            if "spec" in out:
                specs.append({"test": test["name"], "output": out["name"], "spec": out["spec"]})
    meta = {"specs": specs, "oppoint_map": request.get("oppoint_map") or {}}
    corner_sections = {
        corner["name"]: corner["section"]
        for corner in (request.get("corners") or [])
        if isinstance(corner, dict) and corner.get("name") and corner.get("section")
    }
    if corner_sections:
        meta["corner_sections"] = corner_sections
    if output_expressions:
        meta["output_expressions"] = output_expressions
    if "test_variable_defaults" in request:
        meta.update(test_variable_defaults=request["test_variable_defaults"], test_variable_profile=request.get("profile"))
    return meta


def find_session_skill(lib: str, cell: str, open_new: bool, *, private_mode: str | None = None) -> str:
    """Find the exact Maestro session. A managed private view can reopen in the required mode."""
    found = (
        f'foreach(x maeGetSessions() when(!s && car(errset(axlGetSessionLibName(x)))=={q(lib)} '
        f'&& car(errset(axlGetSessionCellName(x)))=={q(cell)} && car(errset(axlGetSessionViewName(x)))=="maestro" s=x)) '
    )
    opened = ""
    if open_new:
        if private_mode:
            wrong_mode = "axlIsSessionReadOnly(s)" if private_mode == "a" else "!axlIsSessionReadOnly(s)"
            opened += (f'when(s && {wrong_mode} && !maeIsSetupModified(?session s) '
                       '&& maeCloseSession(?session s ?forceClose t) s=nil) ')
        opened += f'unless(s s=maeOpenSetup({q(lib)} {q(cell)} "maestro" ?mode {q(private_mode or "a")})) '
    return "let((s) " + found + opened + "s)"


def reset_skill(lib: str, cell: str) -> str:
    """Fail closed for callers that have not adopted staged replacement."""
    return (
        f'if(ddGetObj({q(lib)} {q(cell)} "maestro") then error("Replacing Maestro requires a verified staged setup") '
        'else list(nil "absent"))'
    )


def _steps(pairs: list[tuple[str, str]]) -> str:
    """One SKILL list of (label result) per step; a step that errors or returns nil gives nil."""
    return "list(" + " ".join(f"list({q(label)} car(errset({skill})))" for label, skill in pairs) + ")"


def _spec_skill(out_name: str, test_name_q: str, spec: dict, session_arg: str) -> str:
    parts = [q(out_name), test_name_q]
    if "op" in spec:
        op, val = spec["op"], spec["value"]
        if op in (">", ">="):
            parts.append(f"?gt {val}")
        elif op in ("<", "<="):
            parts.append(f"?lt {val}")
        elif op == "==":
            parts.append(f"?range list({val} {val})")
    else:
        if "min" in spec and "max" in spec:
            parts.append(f"?range list({spec['min']} {spec['max']})")
        elif "min" in spec:
            parts.append(f"?gt {spec['min']}")
        elif "max" in spec:
            parts.append(f"?lt {spec['max']}")
    parts.append(session_arg)
    return "maeSetSpec(" + " ".join(parts) + ")"


_MC_NATIVE_SAMPLING_METHODS = {
    "random": "random",
    "lhs": "lhs",
    "lds": "lds",
    "halton": "lds",
    "sobol": "lds",
}


def _mc_skill(mc_options: dict, session_arg: str) -> str:
    # IC26.1 maeSetStandardMonteCarloOptions accepts ?session, ?numPoints, ?samplingMethod
    # ("lds"|"random"|"lhs"), ?seed, ?variation ("all"|"mismatch"|"process"), etc., and returns
    # nil if given an unsupported keyword such as ?saveAllPoints.  Saving all MC point data is
    # configured via the native "Monte Carlo Sampling" run option "saveallplots" ("1" / "0").
    std_parts = []
    if "numPoints" in mc_options:
        std_parts.append(f"?numPoints {mc_options['numPoints']}")
    if "samplingMethod" in mc_options:
        method = _MC_NATIVE_SAMPLING_METHODS.get(mc_options["samplingMethod"], mc_options["samplingMethod"])
        std_parts.append(f"?samplingMethod {q(method)}")
    if "seed" in mc_options:
        std_parts.append(f"?seed {mc_options['seed']}")
    if "variation" in mc_options:
        std_parts.append(f"?variation {q(mc_options['variation'])}")
    calls = []
    if std_parts:
        calls.append("maeSetStandardMonteCarloOptions(" + " ".join([session_arg, *std_parts]) + ")")
    if "saveAllPoints" in mc_options:
        sess_expr = session_arg[len("?session "):].strip() if session_arg.startswith("?session ") else session_arg
        flag = q("1" if mc_options["saveAllPoints"] else "0")
        calls.append(
            f'let((db opt) db=axlGetMainSetupDB({sess_expr}) '
            f'opt=axlGetRunOption(db "Monte Carlo Sampling" "saveallplots") '
            f'when(or(null(opt) equal(opt 0)) '
            f'opt=axlPutRunOption(db "Monte Carlo Sampling" "saveallplots")) '
            f'and(opt not(equal(opt 0)) axlSetRunOptionValue(opt {flag})))'
        )
    if not calls:
        return f"maeSetStandardMonteCarloOptions({session_arg})"
    return calls[0] if len(calls) == 1 else "(" + " && ".join(calls) + ")"


def _corner_model_entries(request: dict, corner: dict) -> list[tuple[str, str, str]]:
    """Return ``(model_key, model_file, section)`` tuples for one corner's axl model overrides."""
    explicit_list = corner.get("model_files")
    if isinstance(explicit_list, list) and explicit_list:
        entries: list[tuple[str, str, str]] = []
        used: set[str] = set()
        for idx, item in enumerate(explicit_list):
            mf = str(item["model_file"])
            sec = str(item["section"])
            base = mf.rsplit("/", 1)[-1]
            key = base if (idx == 0 and base not in used) else f"{base}__{sec}"
            if key in used:
                key = f"{base}__{idx}_{sec}"
            used.add(key)
            entries.append((key, mf, sec))
        return entries
    if corner.get("section"):
        mf = request["model_file"]
        return [(mf.rsplit("/", 1)[-1], mf, corner["section"])]
    return []


def _global_steps(request: dict, session: str, *, include_nominal_always: bool, save: bool) -> list[tuple[str, str]]:
    s = f"?session {q(session)}"
    steps = [(f"var {var}", f"maeSetVar({q(var)} {q(value)} {s})") for var, value in (request.get("vars") or {}).items()]
    for corner in request.get("corners") or []:
        name = q(corner["name"])
        steps.append((f"corner {corner['name']}", f"maeSetCorner({name} {s})"))
        for var, value in corner["vars"].items():
            steps.append((
                f"corner {corner['name']} {var}",
                f'maeSetVar({q(var)} {q(value)} ?typeName "corner" ?typeValue list({name}) {s})',
            ))
        model_entries = _corner_model_entries(request, corner)
        if len(model_entries) == 1:
            model_key, mf, sec = model_entries[0]
            steps.append((
                f"corner {corner['name']} section",
                f'let((m) m=axlPutModel(axlGetCorner(axlGetMainSetupDB({q(session)}) {name}) '
                f'{q(model_key)}) axlSetModelFile(m {q(mf)}) '
                f'axlSetModelSection(m {q(sec)}))',
            ))
        elif len(model_entries) > 1:
            for idx, (model_key, mf, sec) in enumerate(model_entries):
                label = f"corner {corner['name']} section" if idx == 0 else f"corner {corner['name']} model {sec}"
                steps.append((
                    label,
                    f'let((m) m=axlPutModel(axlGetCorner(axlGetMainSetupDB({q(session)}) {name}) '
                    f'{q(model_key)}) axlSetModelFile(m {q(mf)}) '
                    f'axlSetModelSection(m {q(sec)}))',
                ))
    sweeps = request.get("sweeps") or {}
    if sweeps:
        for var, spec in sweeps.items():
            steps.append((f"sweep {var}", f"maeSetVar({q(var)} {q(spec)} {s})"))
        steps.append(("enable_sweeps", f"axlSetAllSweepsEnabled(axlGetMainSetupDB({q(session)}) 1)"))
    if request.get("run_mode"):
        steps.append(("run_mode", f"maeSetCurrentRunMode({s} ?runMode {q(request['run_mode'])})"))
    if request.get("mc_options"):
        steps.append(("mc_options", _mc_skill(request["mc_options"], s)))
    if include_nominal_always or request.get("nominal") is not None:
        steps.append(("nominal", f'axlSetNominalCornerEnabled(axlGetMainSetupDB({q(session)}) {1 if request["nominal"] else 0})'))
    if save:
        steps.append(("save", f"maeSaveSetup({s})"))
    return steps


def _model_files_skill(request: dict) -> str:
    models = request.get("model_files") or [request]
    pairs = " ".join(f'list({q(model["model_file"])} {q(model["section"])})' for model in models)
    return f"list({pairs})"


def _analysis_steps(test: dict, session_arg: str) -> list[tuple[str, str]]:
    steps = []
    for kind, options in test["analyses"].items():
        source = f"Maestro test {test['name']}/{kind}"
        require_accuracy(option_violations(options, f"{source} options"))
        if kind in {"ac", "stb", "noise"}:
            # Set form selectors before assigning values controlled by those selectors.
            selectors = (
                "sweep", "rangeType", "incrType", "stepTypeLin", "stepTypeLog",
                "stbProbeMode", "probeType", "usingProbeMode",
                "outType", "inType",
            )
            options = {**{key: options[key] for key in selectors if key in options}, **options}
        opts = " ".join(f"list({q(k)} {_analysis_option_skill(kind, k, v)})" for k, v in options.items())
        skill = f'maeSetAnalysis({q(test["name"])} {q(kind)} ?enable t ?options list({opts}) {session_arg})'
        require_accuracy(skill_violations(skill, f"{source} SKILL"))
        steps.append((f"analysis {test['name']} {kind}", skill))
    return steps


def _analysis_option_skill(analysis: str, option: str, value: str) -> str:
    return value if analysis == "dc" and option == "saveOppoint" and value in {"t", "nil"} else q(value)


def _output_steps(test, session, *, update):
    test_name = q(test["name"])
    s = f"?session {q(session)}"
    for output in test["outputs"]:
        name, expr = q(output["name"]), q(output["expr"])
        # IC26.1 uses point evaluation and requires ?plot t so Maestro evaluates and exports expression outputs.
        wave = output.get("output_type", "point") == "wave"
        plot = "t"
        create = f'maeAddOutput({name} {test_name} ?outputType "point" ?expr {expr} ?plot {plot} ?save t {s})'
        skill = create
        if update:
            guard = (f'let((db) db=axlGetMainSetupDB({q(session)}) '
                     f'when(axlGetSpecData(db {name} {test_name}) || '
                     f'exists(corner maeGetSetup(?typeName "corners" {s}) '
                     f'axlGetSpecData(db {name} {test_name} corner)) '
                     'error("Remove the scalar specification before changing this output to wave"))) ' if wave else "")
            skill = (f'let((out) out=car(setof(o maeGetTestOutputs({test_name} {s}) o~>name=={name})) '
                     f'if(out then {guard}out~>expression={expr} out~>evalType="point" out~>plot={plot} t '
                     f'else {create}))')
        yield f"output {test['name']} {output['name']}", skill
        if "spec" in output:
            yield (f"spec {test['name']} {output['name']}",
                   _spec_skill(output["name"], test_name, output["spec"], s))


def setup_skills(request: dict, session: str, *, save: bool = True) -> list[str]:
    """SKILL requests that build the setup in the open session; each returns (label result) pairs."""
    lib, cell, s = request["lib"], request["cell"], f"?session {q(session)}"
    model = _model_files_skill(request)
    requests = []
    for test in request["tests"]:
        name = q(test["name"])
        steps = [
            (f"create {test['name']}", f'maeCreateTest({name} ?lib {q(lib)} ?cell {q(cell)} ?view {q(request["view"])} ?simulator "spectre" {s})'),
            (f"model {test['name']}", f'maeSetEnvOption({name} ?options list(list("modelFiles" {model})) {s})'),
        ]
        steps.extend(_analysis_steps(test, s))
        for var, value in test["vars"].items():
            steps.append((f"var {test['name']} {var}", f'maeSetVar({q(var)} {q(value)} ?typeName "test" ?typeValue list({name}) {s})'))
        steps.extend(_output_steps(test, session, update=False))
        requests.append(_steps(steps))
    requests.append(_steps(_global_steps(request, session, include_nominal_always=True, save=save)))
    return requests


def _update_variable_scopes(request, session, native, saved_defaults=None):
    inherited = dict(saved_defaults or {})
    names = set(request["vars"]) | set(request["sweeps"]) | {var for test in request["tests"] for var in test["vars"]}
    if request["tests"]:
        names.update(inherited)
    if not names:
        return {**request, "test_variable_defaults": inherited}
    names = sorted(names)
    s = f"?session {q(session)}"
    fields = " ".join(f'list({q(name)} maeGetVar({q(name)} {s}) '
                      f'mapcar(lambda((test) maeGetVar({q(name)} ?typeName "test" ?typeValue test {s})) tests))'
                      for name in names)
    tests, readback = native(f'let((tests) tests=maeGetSetup(?typeName "tests" {s}) '
                             f'list(tests list({fields})))', "original-variable-scopes")
    tests = tests or []
    if [row[0] for row in readback] != names or any(len(values or []) != len(tests) for _, _, values in readback):
        raise ValueError("Incomplete native Maestro variable scope readback")
    globals_ = dict(request["vars"])
    configured = {test["name"]: {**test, "vars": dict(test["vars"])} for test in request["tests"]}
    remove = []
    for var, previous, values in readback:
        overrides = {test for test, row in configured.items() if var in row["vars"]}
        if not overrides and not any(value is not None for value in values or []):
            inherited.pop(var, None)
            continue
        if var in request["sweeps"]:
            raise ValueError(f"Global sweep {var} needs a single variable scope")
        old_default = inherited.get(var, {})
        default = globals_.get(var, previous if previous is not None else old_default.get("value"))
        if default is None:
            continue
        if isinstance(default, (list, dict)) or str(default).startswith(("{Inclusion List}", "{From/To}")):
            raise ValueError(f"Global sweep {var} needs a single variable scope")
        globals_.pop(var, None)
        if previous is not None:
            remove.append(var)
        saved = dict(zip(tests, values or [], strict=True))
        inherited_tests = []
        for name in dict.fromkeys([*tests, *configured]):
            test = configured.setdefault(name, {"name": name, "analyses": {}, "outputs": [], "vars": {}})
            if name in overrides:
                continue
            value = saved.get(name)
            if value is None or (name in old_default.get("tests", ()) and str(value) == old_default["value"]):
                value = default
                inherited_tests.append(name)
            test["vars"][var] = str(value)
        inherited[var] = {"value": str(default), "tests": inherited_tests}
    return {**request, "vars": globals_, "tests": list(configured.values()), "removed_global_vars": remove,
            "test_variable_defaults": inherited}


def update_skills(request: dict, session: str, *, save: bool = True) -> list[str]:
    """SKILL requests for incremental update without deleting the Maestro view."""
    lib, cell, s = request["lib"], request["cell"], f"?session {q(session)}"
    requests = []
    if removed := request.get("removed_global_vars"):
        requests.append(_steps([(f"remove global {var}", f"maeDeleteVar({q(var)} {s})") for var in removed]))
    for test in request.get("tests") or []:
        name = q(test["name"])
        steps = [
            (
                f"ensure {test['name']}",
                f'if(member({name} maeGetSetup(?typeName "tests" {s})) t '
                f'maeCreateTest({name} ?lib {q(lib)} ?cell {q(cell)} ?view {q(request["view"])} ?simulator "spectre" {s}))',
            )
        ]
        if request.get("model_files") or (request.get("model_file") and request.get("section")):
            model = _model_files_skill(request)
            steps.append((f"model {test['name']}", f'maeSetEnvOption({name} ?options list(list("modelFiles" {model})) {s})'))
        steps.extend(_analysis_steps(test, s))
        for var, value in test["vars"].items():
            steps.append((f"var {test['name']} {var}", f'maeSetVar({q(var)} {q(value)} ?typeName "test" ?typeValue list({name}) {s})'))
        steps.extend(_output_steps(test, session, update=True))
        requests.append(_steps(steps))
    global_steps = _global_steps(request, session, include_nominal_always=False, save=save)
    if global_steps:
        requests.append(_steps(global_steps))
    return requests


def readback_skill(session: str, tests: list[str], expected_outputs=None) -> str:
    """Read enabled tests/corners and each test's source, model, analyses and outputs."""
    s = f"?session {q(session)}"
    expected_outputs = expected_outputs or {}
    expected = {test: " ".join(f"list({q(name)} {q(expression)})" for name, expression in outputs.items())
                for test, outputs in expected_outputs.items()}
    return (
        f'list(maeGetSetup(?typeName "tests" ?enabled t {s}) maeGetSetup(?typeName "corners" ?enabled t {s}) list(' + " ".join(
            f'let((test outputs expected) test=maeGetTestSession({q(t)} {s}) expected=list({expected.get(t, "")}) '
            f'outputs=maeGetTestOutputs({q(t)} {s}) '
            f'list({q(t)} mapcar(lambda((o) o~>name) outputs) '
            f'maeGetEnvOption({q(t)} ?option "modelFiles" {s}) '
            'when(test list(asiGetDesignLibName(test) asiGetDesignCellName(test) asiGetDesignViewName(test))) '
            f'mapcar(lambda((a) let((name) name=asiGetAnalysisName(a) '
            f'when(symbolp(name) name=get_pname(name)) list(name maeGetAnalysis({q(t)} name {s})))) '
            'when(test asiGetEnabledAnalysisList(test))) '
            'mapcar(lambda((o) let((expr proposed parsed) '
            'expr=if(stringp(o~>expression) then o~>expression else sprintf(nil "%L" o~>expression)) '
            'proposed=cadr(assoc(o~>name expected)) '
            'when(proposed parsed=linereadstring(strcat("(progn " proposed ")")) '
            'when(parsed && equal(parsed linereadstring(strcat("(progn " expr ")"))) expr=proposed)) '
            'list(o~>name expr o~>evalType o~>plot '
            f'when(o~>name axlGetSpecData(axlGetMainSetupDB({q(session)}) o~>name {q(t)}))))) outputs)))' for t in tests
        ) + "))"
    )


def _corner_readback_skill(request, session):
    s = f"?session {q(session)}"
    rows = []
    for corner in request["corners"]:
        name = q(corner["name"])
        model_entries = _corner_model_entries(request, corner)
        if not model_entries:
            continue
        if len(model_entries) == 1:
            model_name = q(model_entries[0][0])
            rows.append(f'let((c m) c=axlGetCorner(db {name}) '
                        f'm=when(c && c!=0 axlGetModel(c {model_name})) '
                        f'list({name} when(m && m!=0 list(axlGetModelFile(m) axlGetModelSection(m)))))')
        else:
            checks = " ".join(
                f'let((m) m=when(c && c!=0 axlGetModel(c {q(model_key)})) '
                f'when(m && m!=0 list(axlGetModelFile(m) axlGetModelSection(m))))'
                for model_key, _, _ in model_entries
            )
            rows.append(f'let((c) c=axlGetCorner(db {name}) list({name} list({checks})))')
    variables = [(None, None, name) for name in {**request["vars"], **request["sweeps"],
                                                **dict.fromkeys(request.get("removed_global_vars", ()))}]
    for scope, settings in (("test", request["tests"]), ("corner", request["corners"])):
        variables.extend((scope, row["name"], name) for row in settings for name in row["vars"])
    values = []
    for scope, group, name in variables:
        selector = f" ?typeName {q(scope)} ?typeValue {q(group)}" if scope else ""
        values.append(f'list(maeGetVar({q(name)}{selector} {s}))')
    return (f'let((db) db=axlGetMainSetupDB({q(session)}) '
            f'list(axlGetNominalCornerEnabled(db) list({" ".join(rows)}) list({" ".join(values)})))')


def _is_disabled_option(value) -> bool:
    return value in (None, False, "", "nil")


def _setting_matches(actual, expected):
    if actual == expected:
        return True
    if expected in ("t", True):
        return actual in (True, "t")
    if _is_disabled_option(expected):
        return _is_disabled_option(actual)
    from .schematic_draw import si

    a, b = si(actual), si(expected)
    return a is not None and b is not None and math.isfinite(a) and math.isfinite(b) and math.isclose(a, b, rel_tol=1e-12)


def _spec_readback_matches(actual, expected):
    if "op" in expected:
        operator, value = expected["op"], expected["value"]
        kind = {">": "gt", ">=": "gt", "<": "lt", "<=": "lt", "==": "range"}.get(operator)
        numbers = [value, value] if kind == "range" else [value]
    elif {"min", "max"} <= expected.keys():
        kind, numbers = "range", [expected["min"], expected["max"]]
    else:
        key = next(iter(expected))
        kind, numbers = ("gt" if key == "min" else "lt"), [expected[key]]
    return (isinstance(actual, list) and len(actual) == len(numbers) + 1 and actual[0] == kind
            and all(_setting_matches(found, wanted) for found, wanted in zip(actual[1:], numbers)))


def setup_readback_issues(request, record, corner_record):
    """Compare the effective IC26.1 configuration before either save or promotion."""
    tests, corners, per_test = record
    nominal, corner_models, variables = corner_record
    exact = request["action"] == "setup"
    expected_tests = {test["name"] for test in request["tests"]}
    expected_corners = {corner["name"] for corner in request["corners"]}
    enabled_tests, enabled_corners = set(tests or ()), set(corners or ()) - {"Nominal"}
    issues = []
    if "expected_enabled_tests" in request:
        if enabled_tests != set(request["expected_enabled_tests"]):
            issues.append("enabled tests differ")
    elif not expected_tests <= enabled_tests or exact and expected_tests != enabled_tests:
        issues.append("enabled tests differ")
    if not expected_corners <= enabled_corners or exact and expected_corners != enabled_corners:
        issues.append("enabled corners differ")
    if request["nominal"] is not None and bool(nominal) != request["nominal"]:
        issues.append("Nominal enablement differs")
    models = request.get("model_files") or (
        [request] if request.get("model_file") and request.get("section") else [])
    expected_models = [[model["model_file"], model["section"]] for model in models]
    found_tests = {row[0]: row[1:] for row in per_test or []}
    for test in request["tests"]:
        name = test["name"]
        if name not in found_tests:
            issues.append(f"test {name}: no readback")
            continue
        _, test_models, source, analyses, outputs = found_tests[name]
        if exact and source != [request[key] for key in ("lib", "cell", "view")]:
            issues.append(f"test {name}: testbench source differs")
        if expected_models and test_models != expected_models:
            issues.append(f"test {name}: model files or sections differ")
        actual_analyses = dict(analyses or [])
        if exact and actual_analyses.keys() != test["analyses"].keys():
            issues.append(f"test {name}: enabled analyses differ")
        for kind, options in test["analyses"].items():
            if kind not in actual_analyses:
                issues.append(f"test {name}/{kind}: analysis is disabled or missing")
                continue
            actual_options = dict(actual_analyses[kind] or [])
            for option, value in options.items():
                if option not in actual_options:
                    # IC26.1 maeGetAnalysis omits disabled boolean options (e.g. dc saveOppoint=nil).
                    if _is_disabled_option(value):
                        continue
                    issues.append(f"test {name}/{kind}: option {option} differs")
                    continue
                found = actual_options.get(option)
                if kind == "stb" and option == "probe":
                    found = _stb_probe_path(found)
                elif kind == "stb" and option == "localgnd":
                    found = _stb_localgnd_path(found)
                if not _setting_matches(found, value):
                    issues.append(f"test {name}/{kind}: option {option} differs")
        found_outputs = {row[0]: row[1:] for row in outputs or []}
        for output in test["outputs"]:
            output_name = output["name"]
            found = found_outputs.get(output_name)
            if not found:
                issues.append(f"test {name} output {output_name}: missing")
                continue
            expr, eval_type, plot, spec = found
            wave = output["output_type"] == "wave"
            if expr != output["expr"] or eval_type != "point" or not bool(plot):
                issues.append(f"test {name} output {output_name}: expression, evaluation type or plot setting differs")
            if "spec" in output and not _spec_readback_matches(spec, output["spec"]):
                issues.append(f"test {name} output {output_name}: spec differs")
            if wave and spec:
                issues.append(f"test {name} output {output_name}: waveform has a scalar spec")
    corner_models = dict(corner_models or [])
    for corner in request["corners"]:
        model_entries = _corner_model_entries(request, corner)
        if len(model_entries) == 1:
            if corner_models.get(corner["name"]) != [model_entries[0][1], model_entries[0][2]]:
                issues.append(f"corner {corner['name']}: model file or section differs")
        elif len(model_entries) > 1:
            expected_list = [[mf, sec] for _, mf, sec in model_entries]
            if corner_models.get(corner["name"]) != expected_list:
                issues.append(f"corner {corner['name']}: model file or section differs")
    expected_vars = list({**request["vars"], **request["sweeps"],
                          **dict.fromkeys(request.get("removed_global_vars", ()))}.items())
    expected_vars.extend((f"{row['name']}/{name}", value) for rows in (request["tests"], request["corners"])
                         for row in rows for name, value in row["vars"].items())
    if len(variables or []) != len(expected_vars):
        issues.append("variable readback is incomplete")
    else:
        issues.extend(f"variable {name} differs" for (name, expected), (found,) in zip(expected_vars, variables or [])
                      if not _setting_matches(found, expected))
    return issues


def _matching_session(lib, cell, view):
    return (f'let((found) foreach(s maeGetSessions() when(axlGetSessionLibName(s)=={q(lib)} && '
            f'axlGetSessionCellName(s)=={q(cell)} && axlGetSessionViewName(s)=={q(view)} found=s)) found)')


class _SavedSetupChanged(ValueError):
    pass


def perform_staged_setup(client, request, directory, remaining, *, keep_session=False):
    """Verify and publish the draft, optionally retaining the bound read-only session for Pre-Sim."""
    from .virtuoso_adapter import _load_maestro_meta
    from .virtuoso_vxl_pv import _SkillRecordError, _layout_revision, _skill_record

    lib, cell = request["lib"], request["cell"]
    target = "maestro"
    draft, backup = (f"edastack_maestro_{role}_{uuid4().hex}" for role in ("draft", "backup"))
    update = request["action"] == "update"
    data = {"draft_view": draft, "steps": [], "incremental_update": update}
    owned_session = None
    saved_backup = publishing = published = False
    original = original_revision = published_revision = None

    def native(program, step):
        return _skill_record(client, program, remaining, directory, step)

    def lcv(view):
        return f"{q(lib)} {q(cell)} {q(view)}"

    def open_view(view, mode, *, create=False):
        nonlocal owned_session
        guard = f'{"ddGetObj" if create else "!ddGetObj"}({lcv(view)})'
        owned_session, read_only = native(
            f'let((session) session=unless({guard} || {_matching_session(lib, cell, view)} '
            f'maeOpenSetup({lcv(view)} ?mode {q(mode)})) '
            'list(session when(session axlIsSessionReadOnly(session))))', f"open-{view}")
        if not isinstance(owned_session, str) or not owned_session or bool(read_only) != (mode == "r"):
            raise ValueError(f"Could not exclusively open {lib}/{cell}/{view} in mode {mode}")
        return owned_session

    def close_view():
        nonlocal owned_session
        if owned_session:
            if native(f'list(maeCloseSession(?session {q(owned_session)} ?forceClose t))', "close-setup") != [True]:
                raise ValueError("Could not close the owned Maestro session")
            owned_session = None

    def saved_revision(view, step):
        names = ("maestro.sdb", "active.state")
        selectors = [f'ddGetObj({lcv(view)} {q(name)})' for name in names]
        paths = native("list(" + " ".join(f"let((f) f={selector} when(f f~>readPath))"
                                          for selector in selectors) + ")", step)
        if len(paths) != len(names):
            raise ValueError("Incomplete saved Maestro file identity")
        files = []
        for selector, path in zip(selectors, paths, strict=True):
            checksum = _layout_revision(client, path, remaining)
            if checksum is None:
                raise ValueError("Could not fingerprint the saved Maestro setup")
            files.append((selector, path, checksum))
        return files

    def save_view(view, *, new=False, expected=None):
        different = _matching_session(lib, cell, view)
        guard = f'ddGetObj({lcv(view)})' if new else (
            f'let((open) open={different} open && open!={q(owned_session)})')
        save = (f'list(unless({guard} maeSaveSetup(?lib {q(lib)} ?cell {q(cell)} '
                f'?view {q(view)} ?session {q(owned_session)})))')
        if expected is not None:
            selectors = " && ".join(f"let((f) f={selector} f && equal(f~>readPath {q(path)}))"
                                    for selector, path, _ in expected)
            rows = [f"{checksum}  {path}" for _, path, checksum in expected]
            check = shlex.join(["printf", "%s\\n", *rows]) + " | /usr/bin/sha256sum --check --status"
            command = shlex.join(["/usr/bin/timeout", "15", "/bin/sh", "-c", check])
            save = f'if({selectors} && system({q(command)})==0 then {save} else list("revision_changed"))'
        result = native(save, f"save-{view}")
        if result == ["revision_changed"]:
            raise _SavedSetupChanged("The saved Maestro setup changed before publication")
        if result != [True]:
            raise ValueError(f"Could not save {lib}/{cell}/{view}")

    def inspect(step):
        tests = [test["name"] for test in request["tests"]]
        expressions = {test["name"]: {output["name"]: output["expr"] for output in test["outputs"]}
                       for test in request["tests"]}
        record = native(readback_skill(owned_session, tests, expressions), step)
        corners = native(_corner_readback_skill(request, owned_session), f"{step}-corners")
        problems = setup_readback_issues(request, record, corners)
        data[step] = {"tests": record[0], "corners": record[1], "per_test": record[2], "settings": corners}
        if problems:
            raise ValueError(f"{step}: " + "; ".join(problems[:12]))
        return record, corners

    def inspect_original(step):
        (tests,) = native(f'list(maeGetSetup(?typeName "tests" ?enabled t ?session {q(owned_session)}))', step)
        return native(readback_skill(owned_session, sorted(tests or [])), f"{step}-tests")

    def configure(builder, session, step, *, record_steps):
        for i, skill in enumerate(builder(request, session, save=False)):
            batch = native(skill, f"{step}-{i}")
            if record_steps:
                data["steps"].extend(batch)
            if not batch or any(result is None for _, result in batch):
                failed = [label for label, result in batch if result is None]
                raise ValueError("Failed Maestro steps: " + ", ".join(failed or ["no native receipts"]))

    def discard(view):
        if native(f'let((v) v=ddGetObj({lcv(view)}) list(if(v then ddDeleteObj(v) else t)))',
                  f"discard-{view}") != [True]:
            raise ValueError(f"Could not remove owned Maestro view {view}")

    def publish_result(status, summary):
        return {"execution_status": status, "data": data, "summary": summary}

    try:
        exists, source, active = native(
            f'list(if(ddGetObj({lcv(target)}) then t else nil) '
            f'if(ddGetObj({lcv(request["view"])}) then t else nil) {_matching_session(lib, cell, target)})',
            "setup-target")
        if update and not exists:
            return publish_result("not_run", f"{lib}/{cell}/maestro does not exist")
        if exists and not (update or request["replace"]):
            return publish_result("not_run", f"{lib}/{cell}/maestro already exists. Pass replace=true or use update.")
        if active and request.get("_instance"):
            closed = native(
                f'list(when(axlIsSessionReadOnly({q(active)}) '
                f'maeCloseSession(?session {q(active)} ?forceClose t)))',
                "close-stale-ro-session",
            )
            if closed == [True]:
                active = None
        if active:
            return publish_result("not_run", f"{lib}/{cell}/maestro is in use. Close its session before publishing.")
        if not update and not source:
            return publish_result("not_run", f"Draw and save {lib}/{cell}/{request['view']} before setup")

        if exists:
            original_revision = saved_revision(target, "original-saved-revision")
        if update:
            session = open_view(target, "r")
            all_tests, enabled = native(f'list(maeGetSetup(?typeName "tests" ?session {q(session)}) '
                                        f'maeGetSetup(?typeName "tests" ?enabled t ?session {q(session)}))',
                                        "original-test-enablements")
            expected_enabled = set(enabled or ())
            expected_enabled.update(test["name"] for test in request["tests"] if test["name"] not in (all_tests or ()))
            meta = _load_maestro_meta(request)
            defaults = meta.get("test_variable_defaults") if meta.get("test_variable_profile") == request.get("profile") else None
            request = {**_update_variable_scopes(request, session, native, defaults),
                       "expected_enabled_tests": sorted(expected_enabled)}
            save_view(draft, new=True, expected=original_revision)
            close_view()
        session = open_view(draft, "a", create=not update)
        builder = update_skills if update else setup_skills
        configure(builder, session, "configure-setup", record_steps=True)
        inspect("draft_readback")
        save_view(draft)
        close_view()
        open_view(draft, "r")
        draft_readback = inspect("saved_draft_readback")
        close_view()

        if exists:
            open_view(target, "r")
            if original_revision != saved_revision(target, "before-publish-revision"):
                raise _SavedSetupChanged("The saved Maestro setup changed during draft preparation")
            original = inspect_original("before-publish")
            save_view(backup, new=True, expected=original_revision)
            saved_backup = True
            data["recovery_view"] = backup
            close_view()

        if update:
            # Acquire the target's native edit lock before applying the already checked update.
            session = open_view(target, "a")
            if original_revision != saved_revision(target, "locked-update-revision"):
                raise _SavedSetupChanged("The saved Maestro setup changed before acquiring the update lock")
            configure(builder, session, "apply-locked-update", record_steps=False)
            if inspect("locked_update_readback") != draft_readback:
                raise ValueError("Locked Maestro update differs from the verified draft")
        else:
            open_view(draft, "r")
        publishing = True
        save_view(target, new=not exists, expected=original_revision)
        published = True
        if saved_backup:
            published_revision = saved_revision(target, "published-saved-revision")
        close_view()
        open_view(target, "r")
        if saved_backup and published_revision != saved_revision(target, "published-readback-revision"):
            raise ValueError("Saved Maestro setup changed before published readback")
        final_readback = inspect("published_readback")
        if final_readback != draft_readback:
            raise ValueError("Published Maestro readback differs from the saved draft")
        tests, corners, per_test = final_readback[0]
        data.update(tests=tests, corners=corners, per_test=per_test, configuration_sha256=canonical_hash(final_readback))
        if "test_variable_defaults" in request:
            data["test_variable_defaults"] = request["test_variable_defaults"]
        if keep_session:
            data["session"] = owned_session
        else:
            close_view()
    except (_SkillRecordError, ValueError, TypeError, KeyError, OSError, TimeoutError) as exc:
        status = (exc.execution_status if isinstance(exc, _SkillRecordError) else
                  "unknown" if isinstance(exc, TimeoutError) and publishing else "failed")
        if isinstance(exc, _SavedSetupChanged):
            publishing, status = False, "not_run"
        if status != "unknown":
            try:
                close_view()
                if publishing and saved_backup:
                    if published_revision is None:
                        raise ValueError("Cannot verify the published revision before rollback")
                    open_view(backup, "r")
                    save_view(target, expected=published_revision)
                    close_view()
                    open_view(target, "r")
                    if inspect_original("after-rollback") != original:
                        raise ValueError("Restored Maestro setup differs from the original")
                    data["restored_original"] = True
                    close_view()
                elif published:
                    discard(target)
            except (_SkillRecordError, ValueError, TypeError, OSError, TimeoutError) as recovery:
                data["recovery_error"] = str(recovery)
                status = "unknown" if publishing else status
            if publishing and not saved_backup and not published:
                status = "unknown"
        data["failed"] = [str(exc)]
        return publish_result(status, f"Maestro {lib}/{cell}/maestro could not be published: {exc}")

    scratch_views = {"draft_view": draft}
    if saved_backup:
        scratch_views["recovery_view"] = backup
    for key, view in scratch_views.items():
        try:
            discard(view)
            data.pop(key, None)
        except (_SkillRecordError, ValueError, OSError, TimeoutError) as exc:
            data.setdefault("warnings", []).append(str(exc))
            if isinstance(exc, _SkillRecordError) and exc.execution_status == "unknown":
                break
    report = directory / ("maestro_update.json" if update else "maestro_setup.json")
    report.write_text(json.dumps(data, indent=2, allow_nan=False))
    return publish_result("succeeded", f"Saved and verified {lib}/{cell}/maestro")


_READONLY_REFERENCE_LIBS = (
    "analogLib",
    "basic",
    "US_8ths",
    "cdsDefTechLib",
    "sample",
    "ahdlLib",
    "rfLib",
    "rfTlineLib",
    "sheets",
)


def refresh_skill(session: str, *, read_only: bool = False) -> str:
    """Hierarchically refresh/purge clean read-only OA cellviews (schematic & symbol) across N levels without leaking handles."""
    refresh = (
        'out=cons(list(cv~>libName cv~>cellName cv~>viewName "needs a saved schematic check" nil) out)'
        if read_only else
        'let((w ck errs sv r) '
        'if(cv~>modifiedButNotSaved then '
        'r=list(cv~>libName cv~>cellName cv~>viewName "has unsaved edits" nil) '
        'else '
        'w=dbOpenCellViewByType(cv~>libName cv~>cellName cv~>viewName nil "a") '
        'r=if(w then unwindProtect(progn('
        'ck=schCheck(w) errs=car(ck) '
        'sv=when(errs==0 dbSave(w)) '
        'when(sv updated[key]=t) '
        'list(cv~>libName cv~>cellName cv~>viewName errs sv)) '
        'dbClose(w)) '
        'else list(cv~>libName cv~>cellName cv~>viewName "not editable" nil)) '
        'when(isCallable(\'dbRefreshCellView) errset(dbRefreshCellView(cv) nil))) '
        'out=cons(r out))'
    )
    ref_libs = " ".join(map(q, _READONLY_REFERENCE_LIBS))
    purge_or_refresh = (
        'when(openCv && !openCv~>modifiedButNotSaved && openCv~>mode=="r" '
        'if(!isCallable(\'geGetCellViewWindow) || !geGetCellViewWindow(openCv) '
        'then errset(dbPurge(openCv) nil) '
        'else when(isCallable(\'dbRefreshCellView) errset(dbRefreshCellView(openCv) nil))))'
    )
    purge_or_refresh_sym = (
        'symCv=dbFindOpenCellViewByName(lib cell "symbol") '
        'when(symCv && !symCv~>modifiedButNotSaved && symCv~>mode=="r" '
        'if(!isCallable(\'geGetCellViewWindow) || !geGetCellViewWindow(symCv) '
        'then errset(dbPurge(symCv) nil) '
        'else when(isCallable(\'dbRefreshCellView) errset(dbRefreshCellView(symCv) nil))))'
    )
    return (
        'let((todo seen visited children maxMtime depth updated cvs opened ordered out pass) '
        'visited=makeTable(\'edaRefreshVisited nil) '
        'children=makeTable(\'edaRefreshChildren nil) '
        'maxMtime=makeTable(\'edaRefreshMtime nil) '
        'depth=makeTable(\'edaRefreshDepth nil) '
        'updated=makeTable(\'edaRefreshUpdated nil) '
        'foreach(tn maeGetSetup(?session ' + q(session) + ') let((ts lib cell view) '
        'ts=maeGetTestSession(tn ?session ' + q(session) + ') '
        'lib=when(ts asiGetDesignLibName(ts)) cell=when(ts asiGetDesignCellName(ts)) '
        'view=when(ts asiGetDesignViewName(ts)) '
        'when(lib && cell && view todo=cons(list(lib cell view) todo)))) '
        'unwindProtect(progn('
        'while(todo && length(seen)<256 let((entry lib cell view key openCv symCv cv f mt sf smt) '
        'entry=car(todo) todo=cdr(todo) '
        'lib=car(entry) cell=cadr(entry) view=caddr(entry) '
        'key=strcat(lib "/" cell "/" view) '
        'unless(visited[key] || member(key seen) visited[key]=t depth[key]=0 seen=cons(key seen) '
        'openCv=dbFindOpenCellViewByName(lib cell view) '
        + purge_or_refresh + ' '
        + purge_or_refresh_sym + ' '
        'cv=dbOpenCellViewByType(lib cell view nil "r") '
        'when(cv opened=cons(cv opened) unless(memq(cv cvs) cvs=cons(cv cvs)) '
        'f=ddGetObj(lib cell view "sch.oa") '
        'mt=when(f && f~>readPath car(errset(fileTimeModified(f~>readPath) nil))) '
        'when(numberp(mt) maxMtime[key]=mt) '
        'sf=or(ddGetObj(lib cell "symbol" "symbol.oa") ddGetObj(lib cell "symbol" "master.tag")) '
        'smt=when(sf && sf~>readPath car(errset(fileTimeModified(sf~>readPath) nil))) '
        'when(numberp(smt) && (!numberp(maxMtime[key]) || smt>maxMtime[key]) maxMtime[key]=smt) '
        'foreach(m cv~>instances~>master let((sc p childKey) '
        f'sc=m && !member(m~>libName list({ref_libs})) && ddGetObj(m~>libName m~>cellName "schematic") '
        'p=sc && sc~>readPath '
        + (
            'when(sc && ddIsObjWritable(sc) && p && '
            + ' && '.join(
                f'strncmp(p {q(prefix.rstrip("/") + "/")} {len(prefix.rstrip("/")) + 1})!=0'
                for prefix in configured_readonly_prefixes()
            )
            + ' '
        )
        + 'childKey=strcat(m~>libName "/" m~>cellName "/schematic") '
        'children[key]=cons(childKey children[key]) '
        'unless(member(childKey seen) todo=cons(list(m~>libName m~>cellName "schematic") todo))))))))) '
        'pass=0 while(pass<16 pass=pass+1 '
        'foreach(pkey seen let((pm cm pd cd) pm=maxMtime[pkey] pd=or(depth[pkey] 0) '
        'foreach(ckey children[pkey] cm=maxMtime[ckey] cd=or(depth[ckey] 0) '
        'when(numberp(cm) && (!numberp(pm) || cm>pm) pm=cm maxMtime[pkey]=cm) '
        'when(cd<32 && pd<=cd pd=cd+1 depth[pkey]=pd))))) '
        'ordered=sort(copy(cvs) lambda((a b) let((da db) '
        'da=or(depth[strcat(a~>libName "/" a~>cellName "/" a~>viewName)] 0) '
        'db=or(depth[strcat(b~>libName "/" b~>cellName "/" b~>viewName)] 0) '
        'da < db))) '
        'foreach(cv ordered let((f x key mt effMt lastMt connStale childUpdated) '
        'key=strcat(cv~>libName "/" cv~>cellName "/" cv~>viewName) '
        'f=ddGetObj(cv~>libName cv~>cellName cv~>viewName "sch.oa") '
        'mt=when(f && f~>readPath car(errset(fileTimeModified(f~>readPath) nil))) '
        'effMt=maxMtime[key] '
        'x=dbGet(cv "lastSchematicExtraction") '
        'lastMt=when(x car(errset(stringToTime(x) nil))) '
        'connStale=isCallable(\'dbIsConnCurrent) && null(dbIsConnCurrent(cv)) '
        'childUpdated=exists(ckey children[key] updated[ckey]) '
        'when(cv~>modifiedButNotSaved '
        '|| connStale '
        '|| childUpdated '
        '|| (f && (!numberp(lastMt) || (numberp(mt) && mt > lastMt + 1))) '
        '|| (numberp(effMt) && (!numberp(lastMt) || effMt > lastMt + 1)) '
        + refresh + '))) out) '
        'foreach(cv opened when(dbobjectp(cv) errset(dbClose(cv) nil)))))'
    )


_REFERENCE_NETS = {"0", "gnd!"}
_LOCAL_RETURNS = {"vss", "vss!", "gnd"}
_DC_LINK_CELLS = ("vsource", "vdc", "vpulse", "vsin", "vpwl", "vac", "vbit",
                  "res", "resistor", "ind", "inductor", "iprobe", "short", "cds_thru")
_INSTANCE_NETS = re.compile(r"^\S+\s+\(([^()]*)\)\s+(\S+)")


def _ground_reference(used_references, returns, links) -> dict:
    """Resolve actual device connections and documented DC paths to the reference."""
    reachable = set(used_references)
    adjacency = {}
    for left, right in links:
        adjacency.setdefault(left, set()).add(right)
        adjacency.setdefault(right, set()).add(left)
    pending = list(reachable)
    while pending:
        for net in adjacency.get(pending.pop(), ()):
            if net not in reachable:
                reachable.add(net)
                pending.append(net)
    missing = sorted(set(returns) - reachable)
    return {"status": "ground_reference_missing" if missing else
            "ground_reference_ok" if used_references else "ground_reference_unverified",
            "reference_nets": sorted(set(used_references)), "unbound_returns": missing}


def netlist_ground_reference(lines: list[str]) -> dict:
    """Check top-level Spectre connections. A global declaration provides no device connection."""
    references, returns, links = set(), set(), []
    depth = 0
    try:
        statements = list(logical_netlist_lines("\n".join(lines)))
    except (TypeError, ValueError):
        return {**_ground_reference((), (), ()), "reason": "Incomplete Spectre netlist statements"}
    for line in statements:
        keyword = line.split(None, 1)[0].lower()
        if keyword in {"subckt", ".subckt"}:
            depth += 1
        elif keyword in {"ends", ".ends"}:
            depth = max(depth - 1, 0)
        elif not depth:
            instance = _INSTANCE_NETS.match(line)
            if instance:
                nodes = instance[1].split()
                references.update(node for node in nodes if node.lower() in _REFERENCE_NETS)
                returns.update(node for node in nodes if node.lower() in _LOCAL_RETURNS)
                if len(nodes) == 2 and instance[2].lower() in _DC_LINK_CELLS:
                    links.append(nodes)
            elif keyword in {"connect", ".connect"}:
                nodes = line.split()[1:]
                if len(nodes) == 2:
                    references.update(node for node in nodes if node.lower() in _REFERENCE_NETS)
                    links.append(nodes)
    return _ground_reference(references, returns, links)


def maestro_preflight_skill(session: str, *, read_ground: bool, read_models: bool) -> str:
    """Read enabled tests after refresh using exact saved top-level cellviews."""
    sess = q(session)
    model = f'car(errset(maeGetEnvOption(tn ?option "modelFiles" ?session {sess}) nil))' if read_models else "nil"
    ground = "nil"
    if read_ground:
        dc_links = " ".join(map(q, _DC_LINK_CELLS))
        ground = f'''
when(lib && cell && view
  cv=dbOpenCellViewByType(lib cell view nil "r")
  when(cv unwindProtect(
    progn(
      when(!cv~>modifiedButNotSaved && length(cv~>nets)<=10000 && length(cv~>instances)<=10000
        refs=nil returns=nil links=nil
        foreach(net cv~>nets
          name=net~>name
          when(net~>instTerms
            when(member(lowerCase(name) list("0" "gnd!")) refs=cons(name refs))
            when(member(lowerCase(name) list("vss" "vss!" "gnd")) &&
                 exists(it net~>instTerms
                   member(lowerCase(it~>name) list("vss" "vss!" "gnd" "gnd!")) ||
                   (it~>inst~>master~>libName=="analogLib" &&
                    member(lowerCase(it~>name) list("minus" "neg" "n"))))
              returns=cons(name returns))))
        foreach(inst cv~>instances
          when(member(inst~>master~>libName list("analogLib" "basic")) &&
               member(inst~>master~>cellName list({dc_links}))
            pins=inst~>instTerms
            when(length(pins)==2 && car(pins)~>net && cadr(pins)~>net
              links=cons(list(car(pins)~>net~>name cadr(pins)~>net~>name) links))))
        list(refs returns links)))
    dbClose(cv))))'''.strip()
    program = f'''
let((rows active ts lib cell view cv refs returns links name pins ground)
  active=maeGetSetup(?typeName "tests" ?enabled t ?session {sess})
  when(length(active)<=64
    foreach(tn active
      ts=maeGetTestSession(tn ?session {sess})
      lib=when(ts asiGetDesignLibName(ts)) cell=when(ts asiGetDesignCellName(ts))
      view=when(ts asiGetDesignViewName(ts))
      ground={ground}
      rows=cons(list(tn lib cell view {model} ground) rows)))
  list("saved_maestro_preflight"
    list(axlGetSessionLibName({sess}) axlGetSessionCellName({sess}) axlGetSessionViewName({sess}))
    reverse(rows)))'''
    return " ".join(line.strip() for line in program.splitlines() if line.strip())


def _model_paths(models) -> set[str]:
    if isinstance(models, str):
        return {models} if models.startswith("/") else set()
    if isinstance(models, (tuple, list)):
        return set().union(*map(_model_paths, models))
    return set()


def review_maestro_preflight(request: dict, record: list) -> dict:
    """Interpret readback, keeping missing topology and unavailable evidence distinct."""
    ignored = request.get("ignored_redundant_args", {})
    data = {"ignored_redundant_args": ignored} if ignored else {}
    retry = json.dumps(_retry_payload(request))
    identity = [request["lib"], request["cell"], "maestro"]
    if len(record) != 3 or record[0] != "saved_maestro_preflight":
        raise ValueError("Could not verify the saved Maestro setup identity")
    if record[1] != identity:
        message = f"Saved Maestro session {record[1]} differs from {identity}. Retry with {retry}"
        return {"execution_status": "not_run", "summary": message, "errors": [message], "data": data}
    rows = record[2] or []
    if "pdk" in ignored:
        requested = ignored["pdk"]
        try:
            presets = {name: maestro_preset(config) for name, config in load_pdk_registry().items()}
        except (OSError, ValueError):
            presets = {}
        known = {name: _model_paths(preset.get("model_files")) | {preset["model_file"]}
                 for name, preset in presets.items()}
        matches = {row[0]: sorted(name for name, paths in known.items() if paths & _model_paths(row[4])) for row in rows}
        different = [test for test, pdks in matches.items() if len(pdks) == 1 and requested in known and requested not in pdks]
        data["pdk_readback"] = {"status": "conflict" if different else "matched"
                                if matches and all(pdks == [requested] for pdks in matches.values()) else "unverified",
                                "test_pdks": matches}
        if different:
            message = f"Saved Maestro models disagree with pdk {requested!r} for tests {different}. Retry with {retry}"
            return {"execution_status": "not_run", "summary": message, "errors": [message], "data": data}
    if request["action"] == "run":
        checks = [{"test": test, "design": [lib, cell, view], "basis": "saved schematic connectivity",
                   **_ground_reference(*(field or [] for field in (refs or [None, None, None])))}
                  for test, lib, cell, view, _, refs in rows]
        if not checks:
            checks = [{"status": "ground_reference_unverified", "reason": "No enabled test evidence"}]
        data["ground_reference"] = checks
        missing = [check for check in checks if check["status"] == "ground_reference_missing"]
        if missing:
            if request.get("allow_floating_ground") is True:
                data["allow_floating_ground"] = True
            else:
                detail = ", ".join(f"{row['test']} ({', '.join(row['unbound_returns'])})" for row in missing)
                message = f"ground_reference_missing in {detail}. Tie returns to 0 or gnd!, or set allow_floating_ground=true for an intentional floating design."
                return {"execution_status": "not_run", "summary": message, "errors": [message], "data": data}
    return {"data": data}


def maestro_preflight(client, request: dict, session: str, directory, remaining) -> dict:
    """Call for run after refresh and for results before opening the history."""
    from .virtuoso_vxl_pv import _skill_record

    read_ground = request["action"] == "run"
    ignored = request.get("ignored_redundant_args", {})
    if not read_ground and not ignored:
        return {"data": {}}
    skill = maestro_preflight_skill(session, read_ground=read_ground, read_models="pdk" in ignored)
    record = _skill_record(client, skill, remaining, directory, "saved-maestro-preflight")
    return review_maestro_preflight(request, record)


def callback_skill(nonce: str, marker: str | None = None) -> str:
    import shlex

    command = "echo done > " + shlex.quote(marker or f"/tmp/eda_mae_{nonce}")
    return (
        f'procedure(_edaMaeDone_{nonce}(session runID) system({q(command)}))'
    )


def clean_netlist_cache_skill(session: str) -> str:
    """Remove stale ADE/Maestro .tmpADEDir_*, ihnl/map, ExplorerRun staging, and dfII/iha caches without touching saved histories."""
    safe_path = q(r"^/[A-Za-z0-9_.+ /-]+\z")
    rm_safe = (
        'lambda((full) '
        'when(stringp(full) && isDir(full) && pcreExecute(safe full) && !member(".." parseString(full "/")) '
        'when(system(sprintf(nil "/bin/rm -rf -- \'%s\'" full))==0 '
        'removed=cons(full removed))))'
    )
    return (
        f'let((s lib cell libObj home roots netRoots safe rmDir removed) s={q(session)} '
        'lib=car(errset(axlGetSessionLibName(s) nil)) '
        'cell=car(errset(axlGetSessionCellName(s) nil)) '
        'home=getShellEnvVar("HOME") '
        f'safe=pcreCompile({safe_path}) '
        f'rmDir={rm_safe} '
        'when(stringp(lib) && stringp(cell) '
        'libObj=ddGetObj(lib) '
        'roots=list('
        'when(home strcat(home "/simulation/" lib "/" cell "/maestro/results/maestro")) '
        'when(libObj && libObj~>readPath strcat(libObj~>readPath "/" cell "/maestro/results/maestro"))) '
        'foreach(resRoot roots '
        'when(stringp(resRoot) && isDir(resRoot) '
        'foreach(entry getDirFiles(resRoot) '
        'cond('
        '(rexMatchp("^\\\\.tmpADEDir_" entry) '
        'funcall(rmDir strcat(resRoot "/" entry))) '
        '(rexMatchp("^ExplorerRun\\\\." entry) '
        'let((runDir) runDir=strcat(resRoot "/" entry) '
        'when(isDir(runDir) '
        'foreach(pt getDirFiles(runDir) '
        'when(rexMatchp("^[0-9]+$" pt) '
        'let((ptDir) ptDir=strcat(runDir "/" pt) '
        'when(isDir(ptDir) '
        'foreach(tn getDirFiles(ptDir) '
        'unless(member(tn list("." "..")) '
        'foreach(sub list("ihnl" "map") '
        'funcall(rmDir strcat(ptDir "/" tn "/netlist/" sub)))))))))))))))) '
        'netRoots=list('
        'when(home strcat(home "/simulation/" lib "/" cell "/spectre/schematic/netlist")) '
        'when(libObj && libObj~>readPath strcat(libObj~>readPath "/" cell "/spectre/schematic/netlist"))) '
        'foreach(netRoot netRoots '
        'when(stringp(netRoot) && isDir(netRoot) '
        'foreach(sub list("ihnl" "map") '
        'funcall(rmDir strcat(netRoot "/" sub))))) '
        'when(home funcall(rmDir strcat(home "/.cadence/dfII/iha")))) '
        'reverse(removed))'
    )


def start_skill(session: str, nonce: str, *, save_setup: bool = True, force_clean_netlist: bool = True) -> str:
    """Clear stale netlist cache, disable incremental netlist reuse, force netlist recreation, and start the Maestro run."""
    tool, var = '"adexl.historyNamePrefix"', '"showNameHistoryForm"'
    clean_block = ""
    if force_clean_netlist:
        clean_block = (
            f'errset({clean_netlist_cache_skill(session)} nil) '
            'retSingle=isCallable(\'envIsVal) && envIsVal("maestro.explorer" "retainNetlistDirForSinglePoint") '
            '&& envGetVal("maestro.explorer" "retainNetlistDirForSinglePoint") '
            'when(retSingle envSetVal("maestro.explorer" "retainNetlistDirForSinglePoint" \'boolean nil)) '
            'reuseRerun=isCallable(\'envIsVal) && envIsVal("maestro.simulation" "reuseNetlistForRerun") '
            '&& envGetVal("maestro.simulation" "reuseNetlistForRerun") '
            'when(reuseRerun envSetVal("maestro.simulation" "reuseNetlistForRerun" \'boolean nil)) '
            'retLink=isCallable(\'envIsVal) && envIsVal("maestro.simulation" "retainNetlistLinkForRerun") '
            '&& envGetVal("maestro.simulation" "retainNetlistLinkForRerun") '
            'when(retLink envSetVal("maestro.simulation" "retainNetlistLinkForRerun" \'boolean nil)) '
            'recreateAsim=isCallable(\'envIsVal) && envIsVal("asimenv" "recreateNetlist") '
            '&& !envGetVal("asimenv" "recreateNetlist") '
            'when(recreateAsim envSetVal("asimenv" "recreateNetlist" \'boolean t)) '
            'recreateMae=isCallable(\'envIsVal) && envIsVal("maestro.simulation" "recreateNetlist") '
            '&& !envGetVal("maestro.simulation" "recreateNetlist") '
            'when(recreateMae envSetVal("maestro.simulation" "recreateNetlist" \'boolean t)) '
            f'when(!car(errset(axlIsSessionReadOnly({q(session)}) nil)) '
            f'let((sdb) sdb=car(errset(axlGetMainSetupDB({q(session)}) nil)) '
            'when(sdb '
            'when(isCallable(\'axlSetReuseNetlistOption) errset(axlSetReuseNetlistOption(sdb nil) nil)) '
            'when(isCallable(\'axlSetUseIncremental) errset(axlSetUseIncremental(sdb nil) nil)) '
            'when(isCallable(\'axlSetRecreateNetlist) errset(axlSetRecreateNetlist(sdb t) nil))))) '
        )
    restore_block = (
        'when(retSingle envSetVal("maestro.explorer" "retainNetlistDirForSinglePoint" \'boolean t)) '
        'when(reuseRerun envSetVal("maestro.simulation" "reuseNetlistForRerun" \'boolean t)) '
        'when(retLink envSetVal("maestro.simulation" "retainNetlistLinkForRerun" \'boolean t)) '
        'when(recreateAsim envSetVal("asimenv" "recreateNetlist" \'boolean nil)) '
        'when(recreateMae envSetVal("maestro.simulation" "recreateNetlist" \'boolean nil)) '
        if force_clean_netlist else ''
    )
    return (
        'let((on retSingle reuseRerun retLink recreateAsim recreateMae r) '
        'on=isCallable(\'envIsVal) && envIsVal(' + tool + ' ' + var + ') && envGetVal(' + tool + ' ' + var + ') '
        'when(on envSetVal(' + tool + ' ' + var + ' \'boolean nil)) '
        + clean_block
        + (f'maeSaveSetup(?session {q(session)}) ' if save_setup else '')
        + 'r=errset(maeRunSimulation(?session ' + q(session) + f' ?callback "_edaMaeDone_{nonce}")) '
        + restore_block
        + 'when(on envSetVal(' + tool + ' ' + var + ' \'boolean t)) car(r))'
    )


def latest_history_skill(lib: str, cell: str, session: str) -> str:
    """Return the latest completed Interactive/MonteCarlo history name (including .RO)."""
    pattern = q(r"^(Interactive|MonteCarlo)\.[0-9]+(\.RO)?$")
    return (
        'let((home libObj roots best bestMt sdb histNames) '
        'home=getShellEnvVar("HOME") '
        f'libObj=ddGetObj({q(lib)}) '
        'roots=list('
        f'when(home strcat(home "/simulation/" {q(lib)} "/" {q(cell)} "/maestro/results/maestro")) '
        f'when(libObj && libObj~>readPath strcat(libObj~>readPath "/" {q(cell)} "/maestro/results/maestro"))) '
        'foreach(resRoot roots '
        'when(stringp(resRoot) && isDir(resRoot) '
        'foreach(entry getDirFiles(resRoot) '
        f'when(rexMatchp({pattern} entry) '
        'let((full mt) full=strcat(resRoot "/" entry) '
        'when(isDir(full) '
        'mt=or(car(errset(fileTimeModified(full) nil)) 0) '
        'when(null(best) || mt>bestMt best=entry bestMt=mt))))))) '
        'unless(best '
        f'sdb=car(errset(axlGetMainSetupDB({q(session)}) nil)) '
        'histNames=when(sdb car(errset(axlGetHistoryNames(sdb) nil))) '
        'foreach(h histNames '
        f'when(stringp(h) && rexMatchp({pattern} h) best=h))) '
        'best)'
    )


def results_dir_skill(lib: str, cell: str, history: str) -> str:
    candidates = [history]
    if history.endswith(".RO"):
        candidates.append(history[:-3])
    else:
        candidates.append(f"{history}.RO")
    cand_list = " ".join(q(item) for item in dict.fromkeys(candidates))
    return (
        'let((home libPath found) '
        'home=getShellEnvVar("HOME") '
        f'libPath=car(errset(ddGetObj({q(lib)})~>readPath nil)) '
        f'foreach(h list({cand_list}) '
        'unless(found '
        'let((a b) '
        f'a=when(home strcat(home "/simulation/" {q(lib)} "/" {q(cell)} "/maestro/results/maestro/" h)) '
        f'b=when(libPath strcat(libPath "/" {q(cell)} "/maestro/results/maestro/" h)) '
        'cond((a && isDir(a) found=a) (b && isDir(b) found=b))))) '
        'found)'
    )


def evidence_skill(root: str, csv_path: str, session: str, history: str) -> str:
    """Read each point's completion and bounded run-local circuit include closure."""
    safe_path = q(r"^/[A-Za-z0-9_.+ /-]+\z")
    ro_alt = "|".join(re.escape(p.rstrip("/")) for p in configured_readonly_prefixes())
    protected = q(rf"^(?:{ro_alt})(?:/|$)|/(?:\.cadence|license|licenses|lic_bak)/")
    include_rx = q(rf'(?i)^[ \t]*{_CIRCUIT_INCLUDE}[ \t]+"{_RELATIVE_INPUT}"')
    wrapped = q(r"\\[ \t]*(?://[^\r\n]*)?[\r\n]*\z")
    ignored = q(r"^[ \t]*(?:(?://|\*)[^\r\n]*)?[\r\n]*\z")
    # PCRE above admits only quoted, fixed-character paths for this fixed read-only command.
    # Allow regular files and intra-history symlinks (e.g. groupRunDataDir/netlist/netlist ->
    # ../../../../psf/<tn>/netlist/netlist) whose realpath stays strictly inside realpath(root)
    # and never resolves into /tmp, /var/tmp, or /dev/shm.  Parentheses stay balanced for SKILL checks.
    verify = q("""rp=$(/usr/bin/realpath -e -- '%s') && rr=$(/usr/bin/realpath -e -- '%s') """
               """&& /usr/bin/test "${rp#"$rr/"}" != "$rp" """
               """&& /usr/bin/test "${rp#/tmp/}" = "$rp" """
               """&& /usr/bin/test "${rp#/var/tmp/}" = "$rp" """
               """&& /usr/bin/test "${rp#/dev/shm/}" = "$rp" """
               """&& /usr/bin/test -f "$rp" && /usr/bin/test "$(/usr/bin/stat -Lc %%h -- "$rp")" = 1""")
    quote = q('"')
    slash = q("\\")
    return (
        'progn(procedure(_edaLines(f n) let((p l out k) k=0 when(isFile(f) p=infile(f) '
        'when(p while(k<n && gets(l p) out=cons(l out) k++) close(p))) reverse(out))) '
        'procedure(_edaDone(f) let((p l out errl mcz base) when(isFile(f) p=infile(f) '
        'when(p while(gets(l p) '
        'when(rexMatchp("completes with" l) out=l) '
        'when(rexMatchp("(?i)convergence|timestep too small|time step too small|gmin|blowup|matrix is singular|singular matrix|timed out|timeout|FATAL|Error found by spectre|topology|rigid loop" l) errl=l) '
        'when(rexMatchp("Number of random variables:[ \\t]*0([^0-9]|$)|SPECTRE-16010|Non-referenced mismatch parameters" l) mcz=l)) '
        'close(p))) '
        'base=if(out && errl && !rexMatchp("completes with 0 errors" out) then strcat(out " | " errl) else (out || errl)) '
        'if(base && mcz then strcat(base " | " mcz) else (base || mcz)))) '
        'procedure(_edaMcLogDone(f) let((p l pts errs mcz base) when(isFile(f) p=infile(f) '
        'when(p while(gets(l p) '
        'when(rexMatchp("Number of points completed:[ \\t]*[1-9][0-9]*" l) pts=l) '
        'when(rexMatchp("Number of simulation errors:[ \\t]*[0-9]+" l) errs=l) '
        'when(rexMatchp("Number of random variables:[ \\t]*0([^0-9]|$)|SPECTRE-16010|Non-referenced mismatch parameters" l) mcz=l)) '
        'close(p))) '
        'base=cond((pts && errs && rexMatchp("Number of simulation errors:[ \\t]*0\\b" errs) '
        '"spectre completes with 0 errors (MonteCarlo log)") (errs errs)) '
        'if(base && mcz then strcat(base " | " mcz) else (base || mcz)))) '
        'procedure(_edaMcZeroVar(f) let((p l mcz) when(isFile(f) p=infile(f) '
        'when(p while(gets(l p) '
        'when(rexMatchp("Number of random variables:[ \\t]*0([^0-9]|$)|SPECTRE-16010|Non-referenced mismatch parameters" l) mcz=l)) '
        'close(p))) mcz)) '
        'procedure(_edaAccuracyInput(f budget safe blocked root) let((port line lines bytes) bytes=0 '
        f'when(pcreExecute(safe f) && pcreExecute(safe root) && !pcreExecute(blocked f) && system(sprintf(nil {verify} f root))==0 port=infile(f)) '
        'if(port then while(bytes<=budget && gets(line port) '
        'bytes=bytes+strlen(line)+8 when(bytes<=budget lines=cons(line lines))) close(port) '
        'if(bytes<=budget then list("complete" bytes reverse(lines)) else list("oversize" bytes nil)) '
        'else list("unavailable" 0 nil)))) '
        'procedure(_edaAccuracyRefs(lines inc wrap skip) let((prefix statement refs) prefix="" '
        'foreach(line lines unless(pcreExecute(skip line) '
        'statement=strcat(prefix " " line) '
        f'if(pcreExecute(wrap statement) then prefix=car(parseString(statement {slash})) else '
        f'prefix="" when(pcreExecute(inc statement) refs=cons(cadr(parseString(statement {quote})) refs))))) '
        'reverse(refs))) '
        'procedure(_edaAccuracyClosure(dir entry budget root) '
        'let((todo seen name readback files bytes parts child inc safe blocked wrap skip) '
        f'inc=pcreCompile({include_rx}) safe=pcreCompile({safe_path}) blocked=pcreCompile({protected}) '
        f'wrap=pcreCompile({wrapped}) skip=pcreCompile({ignored}) '
        'todo=list(entry) bytes=0 '
        'while(todo && length(seen)<128 && bytes<budget '
        'name=car(todo) todo=cdr(todo) '
        'unless(member(name seen) seen=cons(name seen) '
        'readback=_edaAccuracyInput(strcat(dir "/" name) budget-bytes safe blocked root) '
        'files=cons(list(name car(readback) caddr(readback)) files) '
        'when(car(readback)=="complete" bytes=bytes+cadr(readback) '
        'foreach(literal _edaAccuracyRefs(caddr(readback) inc wrap skip) '
        'parts=append(reverse(cdr(reverse(parseString(name "/")))) parseString(literal "/")) '
        'unless(member(".." parts) child="" '
        'foreach(part parts unless(part=="." child=if(child=="" then part else strcat(child "/" part)))) '
        'unless(child=="" || member(child seen) || member(child todo) todo=cons(child todo))))))) '
        'list(bytes reverse(files)))) '
        'procedure(_edaInputHead(lines) let((out n) n=0 '
        'while(lines && n<40 out=cons(car(lines) out) lines=cdr(lines) n++) reverse(out))) '
        f'let((root rows csvl tests ptBase dir name accuracy files main done budget scalarOutputs) root={q(root)} budget=1048576 '
        f'tests=car(errset(maeGetSetup(?typeName "tests" ?enabled t ?session {q(session)}))) '
        f'errset(maeExportOutputView(?session {q(session)} ?historyName {q(history)} ?view "Detail" ?fileName {q(csv_path)})) '
        f'csvl=_edaLines({q(csv_path)} 20000) errset(deleteFile({q(csv_path)})) '
        'foreach(p sort(setof(d getDirFiles(root) rexMatchp("^[0-9]+$" d)) lambda((a b) atoi(a)<atoi(b))) '
        'foreach(tn sort(setof(d getDirFiles(strcat(root "/" p)) !member(d list("." ".."))) nil) '
        'ptBase=strcat(root "/" p "/" tn) '
        'unless(isDir(strcat(ptBase "/netlist")) || isDir(strcat(ptBase "/psf")) '
        'when(isDir(strcat(ptBase "/groupRunDataDir")) ptBase=strcat(ptBase "/groupRunDataDir"))) '
        'dir=strcat(ptBase "/netlist") name="input.scs" '
        'unless(isFile(strcat(dir "/" name)) name="input") '
        'accuracy=_edaAccuracyClosure(dir name budget root) budget=budget-car(accuracy) '
        'files=cadr(accuracy) main=car(files) '
        'done=_edaDone(strcat(ptBase "/psf/spectre.out")) '
        'unless(done done=_edaMcLogDone(strcat(root ".log"))) '
        'let((mcz) mcz=_edaMcZeroVar(strcat(root ".log")) '
        'when(mcz && (!done || !rexMatchp("Number of random variables:|SPECTRE-16010|Non-referenced mismatch" done)) '
        'done=if(done then strcat(done " | " mcz) else mcz))) '
        'rows=cons(list(p tn _edaInputHead(caddr(main)) done '
        'list(name if(main then cadr(main) else "oversize") caddr(main) cdr(files))) rows))) '
        'scalarOutputs=errset(mapcar(lambda((tn) list(tn mapcar(lambda((o) o~>name) '
        'setof(o maeGetTestOutputs(tn ?session ' + q(session) + ') '
        'o~>name && o~>expression && o~>expression!="" && o~>evalType=="point" && !o~>plot)))) tests) nil) '
        'list(csvl reverse(rows) tests if(scalarOutputs then list("read" car(scalarOutputs)) else nil))))'
    )


_FIXED = {"Point", "Test", "Output", "Spec", "Weight", "Pass/Fail", "Min", "Max"}
_MODEL_KEY_EXTS = (".scs", ".lib", ".sp", ".inc", ".cir", ".mod", ".mdl")


def _is_mc_stats(value) -> bool:
    return isinstance(value, dict) and isinstance(value.get("samples"), list) and "count" in value


def _compute_mc_stats(raw_samples: list[str]) -> dict:
    parsed = [_parse_num_or_str(item) for item in raw_samples]
    numeric = [v for v in parsed if type(v) in (int, float) and math.isfinite(v)]
    count = len(numeric)
    if count:
        mean = sum(numeric) / count
        std = math.sqrt(sum((x - mean) ** 2 for x in numeric) / (count - 1)) if count > 1 else 0.0
        min_v = min(numeric)
        max_v = max(numeric)
    else:
        mean = std = min_v = max_v = None
    return {
        "mean": mean,
        "std": std,
        "min": min_v,
        "max": max_v,
        "count": count,
        "samples": parsed,
    }


def parse_detail_csv(lines: list[str]) -> dict:
    """maeExportOutputView Detail CSV (IC26.1): standard single-point or multi-point/Monte Carlo rows."""
    rows = list(csv.reader(lines))
    corners: dict[str, dict] = {}
    results: dict[str, dict] = {}
    multi_samples: dict[str, dict[str, dict[str, list[str]]]] = {}
    header, columns = None, {}
    param_col = 1
    has_point_col = False
    is_mc = False
    for row in rows:
        cells = [c.strip() for c in row]
        if not any(cells):
            continue
        if header is None and len(cells) > 1 and cells[0] == "" and cells[1] == "Parameter":
            param_col = 1
            columns = {i: name for i, name in enumerate(cells) if i >= 2 and name}
            for name in columns.values():
                corners.setdefault(name, {})
            continue
        if header is None and len(cells) > 2 and cells[0] == "" and cells[1] == "" and cells[2] == "Parameter":
            param_col = 2
            columns = {i: name for i, name in enumerate(cells) if i >= 3 and name}
            for name in columns.values():
                corners.setdefault(name, {})
            continue
        if header is None and columns and all(c == "" for c in cells[:param_col]) and len(cells) > param_col and cells[param_col]:
            for i, name in columns.items():
                if i < len(cells) and cells[i]:
                    corners[name][cells[param_col]] = cells[i]
            continue
        if cells[:2] == ["Test", "Output"]:
            has_point_col = False
            header = {i: name for i, name in enumerate(cells) if name and name not in _FIXED}
            for name in header.values():
                corners.setdefault(name, {})
            continue
        if cells[:3] == ["Point", "Test", "Output"]:
            has_point_col = True
            header = {i: name for i, name in enumerate(cells) if name and name not in _FIXED}
            for name in header.values():
                corners.setdefault(name, {})
            continue
        if header is None:
            continue
        if has_point_col:
            if cells[0].startswith("Parameters:"):
                if "mc_iteration=" in cells[0]:
                    is_mc = True
                continue
            if len(cells) < 3 or not cells[1] or not cells[2]:
                continue
            test_name, out_name = cells[1], cells[2]
            for i, corner_name in header.items():
                if i < len(cells) and cells[i] != "":
                    multi_samples.setdefault(test_name, {}).setdefault(out_name, {}).setdefault(corner_name, []).append(cells[i])
        elif len(cells) >= 2 and cells[0]:
            values = {name: cells[i] for i, name in header.items() if i < len(cells) and cells[i] != ""}
            if values:
                results.setdefault(cells[0], {})[cells[1]] = values

    if has_point_col and multi_samples:
        for test_name, outputs in multi_samples.items():
            for out_name, corner_lists in outputs.items():
                out_map = {}
                for corner_name, raw_list in corner_lists.items():
                    if is_mc or len(raw_list) > 1:
                        out_map[corner_name] = _compute_mc_stats(raw_list)
                    elif raw_list:
                        out_map[corner_name] = raw_list[0]
                if out_map:
                    results.setdefault(test_name, {})[out_name] = out_map

    return {
        "corners": corners,
        "results": results,
        "parameter_corners": list(columns.values()),
        "is_mc": is_mc,
    }


def _si_float(value) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(float(value)) else None
    from .schematic_draw import si
    from .spectre_guard import netlist_number

    parsed = si(value)
    if parsed is not None and math.isfinite(parsed):
        return float(parsed)
    text = str(value).strip()
    if not text:
        return None
    try:
        num = float(netlist_number(text))
        return num if math.isfinite(num) else None
    except (KeyError, ValueError, ArithmeticError):
        return None


def _parse_point_models(netlist: list[str]) -> list[str]:
    """Read top-level included model file paths from one point's deck."""
    models, depth = [], 0
    lines = logical_netlist_lines("\n".join(netlist or []))
    try:
        for line in lines:
            if re.match(r"^\.?subckt\s", line, re.I):
                depth += 1
            elif re.match(r"^\.?ends(?:\s|$)", line, re.I):
                depth = max(0, depth - 1)
            elif not depth and (include := _INCLUDE_LINE.match(line)):
                literal = include[1]
                if _INCLUDE_SECTION.match(line[include.end():].strip()) or literal.lower().endswith(_MODEL_KEY_EXTS):
                    models.append(literal)
    except ValueError:
        pass
    return models


def _point_matches_corner(point: dict, corner_def: dict) -> bool:
    """Match a simulated point's parsed netlist against a Maestro Detail CSV corner definition."""
    if not isinstance(corner_def, dict) or not corner_def:
        return False
    params = point.get("parameters") or {}
    sections = point.get("sections") or []
    models = point.get("models") or []
    model_basenames = {PurePosixPath(m).name for m in models if isinstance(m, str) and m}

    for key, expected in corner_def.items():
        key_s = str(key).strip()
        exp_s = str(expected).strip()
        key_file, key_sec = (key_s.split(";", 1)[0].strip(), key_s.split(";", 1)[1].strip()) if ";" in key_s else (key_s, "")
        key_file_stem = key_file.split("__", 1)[0].strip() if "__" in key_file else key_file
        is_model_key = (
            key_file_stem.lower().endswith(_MODEL_KEY_EXTS)
            or key_file_stem.lower() in {"modelfile", "modelfiles", "model_file", "model_files"}
        )
        if ";" in exp_s:
            val_left, val_right = (part.strip() for part in exp_s.split(";", 1))
            if val_left.lower().endswith(_MODEL_KEY_EXTS):
                is_model_key = True
                key_file = val_left
                key_file_stem = val_left
                exp_s = val_right

        if is_model_key:
            expected_basename = PurePosixPath(key_file_stem).name if key_file_stem.lower().endswith(_MODEL_KEY_EXTS) else None
            raw_sections = [s for s in re.split(r"[,;\s]+", exp_s) if s]
            if key_sec and key_sec not in raw_sections:
                raw_sections.append(key_sec)
            if expected_basename and model_basenames and expected_basename not in model_basenames:
                return False
            if not raw_sections or all(s.lower() in {"nom", "none"} for s in raw_sections):
                continue
            if not all(sec in sections for sec in raw_sections):
                return False
            continue

        actual = params.get(key_s)
        if actual is None and key_s.lower() == "temperature":
            actual = params.get("temp")
        if actual is None:
            if exp_s in sections or exp_s.lower() == "nom":
                continue
            return False
        actual_s = str(actual).strip()
        if actual_s == exp_s:
            continue
        a, b = _si_float(actual_s), _si_float(exp_s)
        if a is not None and b is not None and math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-15):
            continue
        return False
    return True


def parse_point(netlist: list[str]) -> dict:
    """Read top-level model sections and design parameters from one point's deck."""
    sections, params, depth = [], {}, 0
    lines = logical_netlist_lines("\n".join(netlist or []))
    try:
        for line in lines:
            if re.match(r"^\.?subckt\s", line, re.I):
                depth += 1
            elif re.match(r"^\.?ends(?:\s|$)", line, re.I):
                depth = max(0, depth - 1)
            elif not depth and (include := _INCLUDE_LINE.match(line)):
                if section := _INCLUDE_SECTION.match(line[include.end():].strip()):
                    sections.append(section[1])
            elif not depth and re.match(r"^parameters\s", line, re.I):
                matches = list(re.finditer(r"(?<!\S)([A-Za-z_]\w*)\s*=\s*", line))
                for index, match in enumerate(matches):
                    end = matches[index + 1].start() if index + 1 < len(matches) else len(line)
                    params[match[1]] = line[match.end():end].strip()
    except ValueError:
        # A truncated legacy head can stop mid-continuation.
        pass
    return {"sections": sections, "parameters": params}


def _parse_num_or_str(raw):
    if type(raw) is int:
        return raw
    if type(raw) is float:
        return raw if math.isfinite(raw) else str(raw)
    if not isinstance(raw, str):
        return raw
    if re.fullmatch(r"-?\d+", raw):
        return int(raw)
    try:
        val = float(raw)
        return val if math.isfinite(val) else raw
    except (TypeError, ValueError):
        return raw


def _normalize_specs(specs) -> list[tuple[str, str, dict]]:
    if not specs:
        return []
    items: list[tuple[str, str, dict]] = []
    if isinstance(specs, list):
        for entry in specs:
            if isinstance(entry, dict) and "test" in entry and "output" in entry and "spec" in entry:
                items.append((entry["test"], entry["output"], entry["spec"]))
    elif isinstance(specs, dict):
        for k, v in specs.items():
            if isinstance(k, tuple) and len(k) == 2 and isinstance(v, dict):
                items.append((k[0], k[1], v))
            elif isinstance(k, str) and isinstance(v, dict):
                for out_name, spec in v.items():
                    if isinstance(spec, dict):
                        items.append((k, out_name, spec))
    return items


def _eval_spec(val: float, spec: dict) -> tuple[bool, str | None]:
    if "op" in spec:
        op, target = spec["op"], float(spec["value"])
        ok = {
            ">=": val >= target,
            "<=": val <= target,
            ">": val > target,
            "<": val < target,
            "==": val == target,
            "!=": val != target,
        }[op]
        return ok, (None if ok else f"{val} does not satisfy {op} {target}")
    lo = spec.get("min")
    hi = spec.get("max")
    if lo is not None and val < float(lo):
        return False, f"{val} < min {lo}"
    if hi is not None and val > float(hi):
        return False, f"{val} > max {hi}"
    return True, None


def evaluate_psf_metrics(points, measurements, specs, reader):
    """Evaluate frozen Stage metric specs from native PSF-backed point readers.

    ``reader`` receives ``(point, definition)`` and returns ``(value,
    analysis_file)``.  Keeping the PSF I/O outside this function makes the
    verdict deterministic and lets offline tests exercise the same spec
    aggregation used by a native Maestro run.
    """
    measurements = measurements if isinstance(measurements, dict) else {}
    specs = specs if isinstance(specs, list) else []
    rows = {canonical_hash(row["point"]): row for row in points or ()
            if isinstance(row, dict) and isinstance(row.get("point"), dict)}
    results = {}
    evaluated_specs = []
    failed_specs = []
    unevaluated_specs = []
    checked_count = 0
    for spec in specs:
        if not isinstance(spec, dict) or not isinstance(spec.get("point"), dict):
            unevaluated_specs.append({"test": None, "output": None, "corner": None,
                                      "spec": spec, "reason": "invalid metric spec"})
            continue
        metric_id = spec.get("id")
        definition = measurements.get(metric_id)
        point = spec["point"]
        row = rows.get(canonical_hash(point))
        check = {"id": metric_id, "test": point.get("test"), "output": metric_id,
                 "corner": point.get("corner"), "point": point, "spec": spec}
        if not isinstance(metric_id, str) or not isinstance(definition, dict) or row is None:
            unevaluated_specs.append({**check, "reason": "missing frozen PSF point or definition"})
            continue
        if (spec.get("definition_sha256")
                and canonical_hash(definition) != spec["definition_sha256"]):
            unevaluated_specs.append({**check, "reason": "measurement definition hash mismatch"})
            continue
        try:
            value, analysis_file = reader(row, definition)
            passed, margin = measure_limit(value, spec["limit"])
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            unevaluated_specs.append({**check, "reason": str(exc)[:200]})
            continue
        result = {"status": "measured", "value": value, "unit": spec.get("unit", definition.get("unit")),
                  "pass": passed, "margin": margin, "analysis_file": analysis_file,
                  "signals": list(dict.fromkeys(definition.get(key) for key in (
                      "signal", "input_signal", "negative_input_signal", "reference_signal", "current_signal")
                      if definition.get(key))), "reason": None}
        evaluated_specs.append({**check, **result})
        results.setdefault(point["test"], {}).setdefault(metric_id, {})[point["corner"]] = value
        checked_count += 1
        if not passed:
            failed_specs.append({**check, **result, "reason": "value is outside the configured limit"})

    all_specs_passed = bool(checked_count) and not failed_specs and not unevaluated_specs
    return {
        "results": results,
        "specs": evaluated_specs,
        "spec_summary": {"checked_count": checked_count, "passed_count": checked_count - len(failed_specs),
                          "failed_specs": failed_specs, "unevaluated_specs": unevaluated_specs,
                          "all_specs_passed": all_specs_passed},
        "engineering_result": "passed" if all_specs_passed else "failed",
    }


def _accuracy_unavailable(source: str, observed: str) -> dict:
    return {"parameter": "netlist_readback", "observed": observed, "limit": "complete include closure",
            "source": source, "reason": "Spectre accuracy cannot be verified from this readback"}


_UNTRUSTED_MODEL_PREFIXES = ("/tmp", "/var/tmp", "/dev/shm", "/proc", "/sys")
_TRUSTED_SITE_MODEL_ROOTS = ("/opt/pdk", "/opt/eda/cadence")
_SITE_MODEL_ROOTS = _TRUSTED_SITE_MODEL_ROOTS


def _is_safe_absolute_model_path(path: str) -> bool:
    if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
        return False
    if any(ord(ch) < 32 or ch in '"\\' for ch in path):
        return False
    pure = PurePosixPath(path)
    if ".." in pure.parts or "." in pure.parts:
        return False
    normalized = str(pure)
    return not any(normalized == prefix or normalized.startswith(prefix + "/")
                   for prefix in _UNTRUSTED_MODEL_PREFIXES)


def _site_model_roots(settings=None) -> set[str]:
    roots = set(_TRUSTED_SITE_MODEL_ROOTS)
    for prefix in configured_readonly_prefixes(settings):
        if _is_safe_absolute_model_path(prefix):
            roots.add(str(PurePosixPath(prefix)).rstrip("/"))
    if settings is not None:
        for item in getattr(settings, "site_trusted_model_roots", ()) or ():
            candidate = str(item).strip()
            if _is_safe_absolute_model_path(candidate):
                roots.add(str(PurePosixPath(candidate)).rstrip("/"))
    for env_var in ("ANALOG_COPILOT_SITE_TRUSTED_MODEL_ROOTS", "EDASTACK_SITE_TRUSTED_MODEL_ROOTS"):
        raw = os.environ.get(env_var, "")
        for item in raw.split(":"):
            candidate = item.strip()
            if _is_safe_absolute_model_path(candidate):
                roots.add(str(PurePosixPath(candidate)).rstrip("/"))
    for env_var in ("CDSHOME", "CDS_INST_DIR", "ANALOG_COPILOT_SITE_IC_INSTALL_DIR"):
        raw_root = os.environ.get(env_var)
        if isinstance(raw_root, str) and raw_root.strip():
            candidate = raw_root.strip()
            if _is_safe_absolute_model_path(candidate) and len(PurePosixPath(candidate).parts) >= 2:
                roots.add(str(PurePosixPath(candidate)).rstrip("/"))
    try:
        for prof in load_pdk_profiles().values():
            model_file = (getattr(prof, "spectre", None) or {}).get("model_file")
            if isinstance(model_file, str) and _is_safe_absolute_model_path(model_file):
                parent = str(PurePosixPath(model_file).parent)
                if len(PurePosixPath(parent).parts) >= 2:
                    roots.add(parent)
    except Exception:
        pass
    return roots


def _collect_pdk_model_trust(config: dict) -> tuple[set[str], set[str]]:
    files: set[str] = set()
    dirs: set[str] = set()
    if not isinstance(config, dict):
        return files, dirs
    spectre = config.get("spectre") or {}
    for key in ("model_file", "extended_model_file"):
        val = spectre.get(key)
        if isinstance(val, str) and _is_safe_absolute_model_path(val):
            files.add(val)
    for row in spectre.get("nominal_model_files") or ():
        if isinstance(row, dict) and isinstance(row.get("model_file"), str) and _is_safe_absolute_model_path(row["model_file"]):
            files.add(row["model_file"])
    for val in spectre.get("ahdl_includes") or ():
        if isinstance(val, str) and _is_safe_absolute_model_path(val):
            files.add(val)
    for corner_val in (spectre.get("corners") or {}).values():
        if isinstance(corner_val, str) and corner_val.startswith("/") and _is_safe_absolute_model_path(corner_val):
            files.add(corner_val)
        elif isinstance(corner_val, dict):
            mf = corner_val.get("model_file")
            if isinstance(mf, str) and _is_safe_absolute_model_path(mf):
                files.add(mf)
    for entry in (spectre.get("corner_includes") or {}).values():
        if not isinstance(entry, dict):
            continue
        for ref in entry.get("includes") or ():
            if isinstance(ref, dict) and isinstance(ref.get("model_file"), str) and _is_safe_absolute_model_path(ref["model_file"]):
                files.add(ref["model_file"])
        for val in entry.get("ahdl_includes") or ():
            if isinstance(val, str) and _is_safe_absolute_model_path(val):
                files.add(val)
    sim_defaults = spectre.get("simulation_defaults") or config.get("simulation_defaults") or {}
    if isinstance(sim_defaults, dict):
        mc_mf = sim_defaults.get("mc_model_file")
        if isinstance(mc_mf, str) and _is_safe_absolute_model_path(mc_mf):
            files.add(mc_mf)
    for d in spectre.get("model_dirs") or ():
        if isinstance(d, str) and _is_safe_absolute_model_path(d):
            dirs.add(d.rstrip("/"))
    pdk_root = config.get("pdk_root") or spectre.get("pdk_root")
    if isinstance(pdk_root, str) and _is_safe_absolute_model_path(pdk_root):
        root_clean = pdk_root.rstrip("/")
        dirs.add(f"{root_clean}/models")
        dirs.add(root_clean)
    for f in list(files):
        parent = PurePosixPath(f).parent
        if len(parent.parts) >= 2 and _is_safe_absolute_model_path(str(parent)):
            dirs.add(str(parent))
    return files, dirs


def _registered_model_trust(pdk: str | None = None) -> tuple[set[str], set[str]]:
    files: set[str] = set()
    dirs: set[str] = _site_model_roots()
    configs: list[dict] = []
    if pdk:
        try:
            configs.append(get_pdk_config(pdk))
        except ValueError:
            pass
    try:
        configs.extend(load_pdk_registry().values())
    except ValueError:
        pass
    for cfg in configs:
        cfg_files, cfg_dirs = _collect_pdk_model_trust(cfg)
        files.update(cfg_files)
        dirs.update(cfg_dirs)
    return files, dirs


def _registered_model_paths() -> set[str]:
    files, _ = _registered_model_trust()
    return files


def _is_trusted_model_path(literal: str, trusted_models, trusted_dirs=()) -> bool:
    if not _is_safe_absolute_model_path(literal):
        return False
    normalized = str(PurePosixPath(literal))
    if literal in trusted_models or normalized in trusted_models:
        return True
    for root in trusted_dirs:
        if not _is_safe_absolute_model_path(root):
            continue
        root_norm = str(PurePosixPath(root)).rstrip("/")
        if root_norm and normalized.startswith(root_norm + "/"):
            return True
    return False


def _validate_trusted_model_path(path: str, *, pdk: str | None = None, what: str = "model_file") -> None:
    trusted_files, trusted_dirs = _registered_model_trust(pdk)
    if not _is_trusted_model_path(path, trusted_files, trusted_dirs):
        raise ValueError(
            f"Untrusted or unadmitted {what} path: {path!r}. "
            "Use a registered PDK model_file or a file under a trusted site/PDK model root."
        )


def _point_accuracy(point, test, head, readback, trusted_models, trusted_dirs=()) -> list[dict]:
    # New native readbacks carry the complete input. Older in-memory records contain only its head.
    source = f"Maestro point {point}/{test}/netlist"
    if not readback:
        if len(head or []) >= 40:
            return [_accuracy_unavailable(f"{source}/input.scs", "truncated legacy input")]
        try:
            return netlist_violations("\n".join(head or []), f"{source}/input.scs")
        except (TypeError, ValueError) as exc:
            return [_accuracy_unavailable(f"{source}/input.scs", str(exc))]
    native = readback[0]
    if not isinstance(native, list) or len(native) not in (3, 4) or native[0] not in ("input.scs", "input"):
        return [_accuracy_unavailable(source, "malformed input record")]
    entry, status, lines, *rest = native
    if status != "complete" or not isinstance(lines, list) or not lines:
        return [_accuracy_unavailable(f"{source}/{entry}", str(status) if status != "complete" else "empty input")]
    files = {entry: (status, lines)}
    includes = (rest[0] or []) if rest else []
    if not isinstance(includes, list) or len(includes) > 127:
        return [_accuracy_unavailable(source, "malformed include records")]
    for row in includes:
        if (not isinstance(row, list) or len(row) != 3 or not isinstance(row[0], str)
                or row[0] in files or not re.fullmatch(_RELATIVE_INPUT, row[0]) or ".." in PurePosixPath(row[0]).parts):
            return [_accuracy_unavailable(source, "ambiguous or unsafe include records")]
        files[row[0]] = row[1:]

    todo, seen, violations = [(entry, None)], set(), []
    while todo:
        name, section = todo.pop()
        if (name, section) in seen:
            continue
        seen.add((name, section))
        status, lines = files.get(name, ("missing include readback", None))
        if status != "complete":
            violations.append(_accuracy_unavailable(f"{source}/{name}", str(status)))
            continue
        if lines is not None and not isinstance(lines, list):
            violations.append(_accuracy_unavailable(f"{source}/{name}", "malformed source lines"))
            continue
        try:
            text = "\n".join(lines or [])
            violations.extend(netlist_violations(text, f"{source}/{name}", section=section))
            for line in selected_netlist_lines(text, section):
                if not _INCLUDE_PREFIX.match(line) or re.fullmatch(r"\.lib\s+[\w.-]+", line, re.I):
                    continue
                match = _INCLUDE_LINE.match(line)
                if not match:
                    violations.append(_accuracy_unavailable(f"{source}/{name}", "unresolved include syntax"))
                    continue
                literal = match[1]
                if _is_trusted_model_path(literal, trusted_models, trusted_dirs):
                    continue  # The PDK registry and site model roots admit these absolute model paths.
                relative = PurePosixPath(literal)
                if not re.fullmatch(_RELATIVE_INPUT, literal) or ".." in relative.parts:
                    violations.append(_accuracy_unavailable(f"{source}/{name}", f"unadmitted include {literal}"))
                else:
                    tail = line[match.end():].strip()
                    selection = (_INCLUDE_SECTION.fullmatch(tail) or
                                 (re.fullmatch(r"([\w.-]+)", tail) if line.lower().startswith(".lib ") else None))
                    child = str(PurePosixPath(name).parent / relative)
                    if re.match(r"^ahdl_include\s", line, re.I):
                        child_status, _ = files.get(child, ("missing include readback", None))
                        if child_status != "complete":
                            violations.append(_accuracy_unavailable(f"{source}/{child}", str(child_status)))
                    else:
                        todo.append((child, selection[1] if selection else None))
        except (TypeError, ValueError) as exc:
            violations.append(_accuracy_unavailable(f"{source}/{name}", str(exc)))
    return violations


_GAIN_MARGIN_NAME = re.compile(
    r"^(?:(?:stb|loop|ac)_)?(?:gain_?margin(?:_[A-Za-z0-9_]+)?|gm(?:_(?:db|stb|calc|margin|freq|hz|loop|ac)[A-Za-z0-9_]*)?|stb_gm[A-Za-z0-9_]*|loop_gm[A-Za-z0-9_]*)$",
    re.I,
)
_PHASE_MARGIN_NAME = re.compile(
    r"^(?:(?:stb|loop|ac)_)?(?:phase_?margin(?:_deg)?|pm_deg|pm_stb|stb_pm|loop_pm|pm)$",
    re.I,
)
_GAIN_MARGIN_EXPR = re.compile(r"\bgainMargin(?:Freq)?\b", re.I)
_PHASE_MARGIN_EXPR = re.compile(r"\bphaseMargin\b", re.I)
_FAILED_EVAL_TOKENS = frozenset({"eval err", "eval_err", "eval error", "eval_error", "nil", "failed", "error", "nan", "n/a", ""})
_EVAL_ERR_TOKENS = frozenset({"eval err", "eval_err", "eval error", "eval_error"})
_CONVERGENCE_FAILURE_RE = re.compile(
    r"\b(?:convergence|did not converge|failed to converge|timestep too small|time step too small|"
    r"gmin(?: stepping)?|blowup|blow-up|matrix is singular|singular matrix|timeout|timed out)\b",
    re.I,
)


def _is_gain_margin_output(out_name: str, expr: str = "") -> bool:
    if not isinstance(out_name, str) or out_name.startswith("op__"):
        return False
    return bool(_GAIN_MARGIN_NAME.fullmatch(out_name) or (expr and _GAIN_MARGIN_EXPR.search(expr)))


def _has_finite_scalar(raw) -> bool:
    if _is_mc_stats(raw):
        return (
            raw.get("count", 0) > 0
            and isinstance(raw.get("mean"), (int, float))
            and not isinstance(raw.get("mean"), bool)
            and math.isfinite(raw["mean"])
        )
    parsed = _parse_num_or_str(raw)
    return type(parsed) in (int, float) and math.isfinite(parsed)


def _is_failed_scalar(raw) -> bool:
    if raw is None:
        return True
    if _is_mc_stats(raw):
        return raw.get("count", 0) == 0
    if isinstance(raw, (int, float)):
        return not math.isfinite(raw)
    text = str(raw).strip().casefold()
    return text in _FAILED_EVAL_TOKENS


def _is_eval_err(raw) -> bool:
    if _is_mc_stats(raw):
        return any(isinstance(s, str) and s.strip().casefold() in _EVAL_ERR_TOKENS for s in raw.get("samples") or ())
    return isinstance(raw, str) and raw.strip().casefold() in _EVAL_ERR_TOKENS


def _eval_err_label(raw) -> str:
    if _is_mc_stats(raw):
        samples = raw.get("samples") or ()
        bad_n = sum(1 for s in samples if isinstance(s, str) and s.strip().casefold() in _EVAL_ERR_TOKENS)
        return f"eval err ({bad_n}/{len(samples)} samples)"
    return str(raw)


def diagnose_maestro_results(
    results: dict | None,
    *,
    output_expressions: dict | None = None,
    points: list[dict] | None = None,
    logs: list[str] | str | None = None,
) -> list[dict]:
    """Produce non-fabricating diagnostic hints and skill signposts for Spectre/Maestro pitfalls."""
    expr_map = output_expressions if isinstance(output_expressions, dict) else {}
    hints: list[dict] = []

    # 1. Spectre DC/transient convergence failures or timeouts in point completion records or logs.
    for point in points or ():
        if not isinstance(point, dict) or point.get("ok") is True:
            continue
        spectre_text = str(point.get("spectre") or "")
        match = _CONVERGENCE_FAILURE_RE.search(spectre_text)
        if match:
            hints.append({
                "code": "spectre_convergence_failure",
                "recommended_skill": "spectre-convergence-debug",
                "test": point.get("test"),
                "corner": point.get("corner"),
                "point": point.get("point"),
                "matched": match.group(0),
                "observed": spectre_text[:240],
                "message": (
                    f"Point {point.get('point')} ({point.get('test')}, corner={point.get('corner')}) "
                    f"hit Spectre convergence/timeout failure ({match.group(0)!r}): {spectre_text[:180]}. "
                    "Use skill spectre-convergence-debug (check DC operating point / homotopy / gmin / timestep / nodeset)."
                ),
            })
        if point.get("stb_missing_probe"):
            hints.append({
                "code": "stb_missing_probe",
                "recommended_skill": "analog-testbench-stimulus",
                "test": point.get("test"),
                "corner": point.get("corner"),
                "point": point.get("point"),
                "message": (
                    f"Point {point.get('point')} ({point.get('test')}) netlisted an stb analysis without probe=...: "
                    "verify probe matches the exact schematic instance name (e.g. /IPRB0 for iprobe or /DIFFPRB0 for "
                    "diffstbprobe) and set stbProbeMode='differential' with probeType='Probe Instance' for diffstbprobe."
                ),
            })

    if logs is not None:
        log_entries = [logs] if isinstance(logs, str) else list(logs)
        for idx, entry in enumerate(log_entries):
            text = str(entry or "")
            match = _CONVERGENCE_FAILURE_RE.search(text)
            if match:
                hints.append({
                    "code": "spectre_convergence_failure",
                    "recommended_skill": "spectre-convergence-debug",
                    "log_index": idx,
                    "matched": match.group(0),
                    "observed": text[:240],
                    "message": (
                        f"Spectre log reported convergence/timeout failure ({match.group(0)!r}): {text[:180]}. "
                        "Use skill spectre-convergence-debug."
                    ),
                })

    if not isinstance(results, dict):
        return hints

    for test_name, outputs in results.items():
        if not isinstance(outputs, dict):
            continue
        test_exprs = expr_map.get(test_name, {}) if isinstance(expr_map.get(test_name), dict) else {}
        gm_outputs: list[str] = []
        pm_outputs: list[str] = []
        for out_name in outputs:
            if not isinstance(out_name, str) or out_name.startswith("op__"):
                continue
            expr = str(test_exprs.get(out_name, ""))
            if _GAIN_MARGIN_NAME.fullmatch(out_name) or (expr and _GAIN_MARGIN_EXPR.search(expr)):
                gm_outputs.append(out_name)
            if _PHASE_MARGIN_NAME.fullmatch(out_name) or (expr and _PHASE_MARGIN_EXPR.search(expr)):
                pm_outputs.append(out_name)

        gm_set = set(gm_outputs)
        for gm_name in gm_outputs:
            gm_corners = outputs.get(gm_name)
            if not isinstance(gm_corners, dict) or not pm_outputs:
                continue
            for corner, gm_raw in gm_corners.items():
                if not _is_failed_scalar(gm_raw):
                    continue
                pm_match = None
                for pm_name in pm_outputs:
                    pm_corners = outputs.get(pm_name)
                    if not isinstance(pm_corners, dict) or corner not in pm_corners:
                        continue
                    pm_raw = pm_corners[corner]
                    pm_val = pm_raw["mean"] if _is_mc_stats(pm_raw) else _parse_num_or_str(pm_raw)
                    if isinstance(pm_val, (int, float)) and not isinstance(pm_val, bool) and math.isfinite(pm_val) and pm_val > 0:
                        pm_match = (pm_name, pm_val)
                        break
                if pm_match is None:
                    continue
                pm_name, pm_val = pm_match
                hints.append({
                    "code": "stb_gain_margin_no_phase_crossover",
                    "recommended_skill": "maestro-error-triage",
                    "test": test_name,
                    "corner": corner,
                    "output": gm_name,
                    "observed": gm_raw,
                    "phase_margin_output": pm_name,
                    "phase_margin_value": pm_val,
                    "message": (
                        f"{test_name}.{gm_name} ({corner}) returned {gm_raw!r} while {pm_name}={pm_val:g} deg is positive: "
                        "in Spectre stb/ac, gainMargin() returns nil (eval err) when loop phase never reaches the 180 deg "
                        "instability crossover within the swept frequency range (common in single-pole or well-compensated "
                        "2-stage Miller opamps that remain phase-safe across the band). To obtain a finite gain margin if "
                        "high-frequency parasitic poles exist, increase the AC/STB sweep stop frequency (e.g. 10G-100G), "
                        "or rely on phaseMargin + unity-gain frequency when phase never crosses."
                    ),
                })

        # 2. General Maestro expression evaluation errors ('eval err') on non-gainMargin, non-oppoint outputs.
        for out_name, corner_vals in outputs.items():
            if not isinstance(out_name, str) or out_name.startswith("op__") or out_name in gm_set:
                continue
            if not isinstance(corner_vals, dict):
                continue
            for corner, raw_val in corner_vals.items():
                if _is_eval_err(raw_val):
                    hints.append({
                        "code": "maestro_output_eval_err",
                        "recommended_skill": "maestro-error-triage",
                        "test": test_name,
                        "corner": corner,
                        "output": out_name,
                        "observed": raw_val,
                        "message": (
                            f"{test_name}.{out_name} ({corner}) returned {raw_val!r}: check SKILL/Ocean expression syntax, "
                            "result dataset name, and signal path. Use skill maestro-error-triage."
                        ),
                    })
                elif isinstance(raw_val, str) and (m := _CONVERGENCE_FAILURE_RE.search(raw_val)):
                    hints.append({
                        "code": "spectre_convergence_failure",
                        "recommended_skill": "spectre-convergence-debug",
                        "test": test_name,
                        "corner": corner,
                        "output": out_name,
                        "matched": m.group(0),
                        "observed": raw_val[:240],
                        "message": (
                            f"{test_name}.{out_name} ({corner}) reported Spectre convergence/timeout error ({m.group(0)!r}). "
                            "Use skill spectre-convergence-debug."
                        ),
                    })
    return hints


def _corner_hint_from_point(point_dict: dict) -> str | None:
    hint = point_dict.get("corner_hint")
    if isinstance(hint, str) and hint.strip():
        return hint.strip()
    spectre = str(point_dict.get("spectre") or "")
    m = re.search(r'"#maeCorner"\s+"([^"]+)"', spectre)
    if m:
        return m.group(1).strip()
    return None


_MC_ZERO_RANDOM_VAR_RE = re.compile(
    r"Number of random variables:\s*0(?:\D|$)|SPECTRE-16010|Non-referenced mismatch parameters",
    re.I,
)
_CORNER_PROCESS_LABEL_TOKENS = {
    "tt": "tt", "ttg": "tt", "typ": "tt", "typical": "tt",
    "ss": "ss", "ssg": "ss",
    "ff": "ff", "ffg": "ff",
    "sf": "sf", "snfp": "sf",
    "fs": "fs", "fnsp": "fs",
}


def _infer_corner_process_token(corner_name: str) -> str | None:
    if not isinstance(corner_name, str) or not corner_name.strip():
        return None
    low = corner_name.strip().lower()
    if low in _CORNER_PROCESS_LABEL_TOKENS:
        return _CORNER_PROCESS_LABEL_TOKENS[low]
    for tok in re.split(r"[\s_/.-]+", low):
        if tok in _CORNER_PROCESS_LABEL_TOKENS:
            return _CORNER_PROCESS_LABEL_TOKENS[tok]
    return None


def _requested_corner_sections(expected: list[str], corner_params: dict, corner_sections: dict | None) -> set[str]:
    sections: set[str] = set()
    if isinstance(corner_sections, dict):
        for cname in expected:
            sec = corner_sections.get(cname)
            if isinstance(sec, str) and sec.strip():
                sections.add(sec.strip().lower())
    for cname in expected:
        cdef = corner_params.get(cname)
        if not isinstance(cdef, dict):
            continue
        for key, val in cdef.items():
            key_s = str(key).strip()
            key_stem = key_s.split(";", 1)[0].split("__", 1)[0].strip().lower()
            val_s = str(val).strip()
            if key_stem.endswith(_MODEL_KEY_EXTS) or key_stem in {"modelfile", "modelfiles", "model_file", "model_files"}:
                if val_s and val_s.lower() not in {"nom", "none"}:
                    sections.add(val_s.lower())
    if len(sections) < 2:
        # Also detect distinct logical process corners requested by name (e.g. ["tt","ss","ff","fs","sf"]).
        inferred = {
            tok for cname in expected if cname != "Nominal"
            if (tok := _infer_corner_process_token(cname)) is not None
        }
        if len(inferred) >= 2:
            sections = inferred
    return sections


def summarize(record: list, request_corners: list[str] | None = None, *, expected_corners: list[str] | None = None,
              expected_tests: list[str] | None = None, specs=None, oppoint_map=None,
              output_expressions=None, pdk: str | None = None,
              corner_sections: dict[str, str] | None = None) -> dict:
    """Results table plus per point/test simulation evidence, oppoints and spec_summary."""
    csv_lines, rows, *rest = record if isinstance(record, list) and len(record) in (2, 3, 4) else ([], [])
    session_tests = rest[0] if rest else None
    if not isinstance(session_tests, list) or not all(isinstance(name, str) and name.strip() for name in session_tests):
        session_tests = []
    table = parse_detail_csv(csv_lines or [])
    parameter_corners = table.pop("parameter_corners")
    is_mc = bool(table.pop("is_mc", False))
    corner_params = table["corners"]
    configured = expected_corners or request_corners or []
    expected = list(dict.fromkeys([*configured, *corner_params]))
    measured = {(test, corner) for test, outputs in table["results"].items()
                for values in outputs.values() for corner in values}
    # Maestro can print a blank Nominal column even when the Parameter block lists only enabled custom corners.
    if ("Nominal" in expected and "Nominal" not in configured and parameter_corners
            and "Nominal" not in parameter_corners and all(corner != "Nominal" for _, corner in measured)):
        expected.remove("Nominal")
    points, redlines = [], []
    trusted_dirs: set[str] | tuple[str, ...] = ()
    try:
        if any(len(row) > 4 for row in rows or []):
            trusted_models = _registered_model_paths()
            if pdk:
                pdk_files, pdk_dirs = _registered_model_trust(pdk)
                trusted_models = set(trusted_models) | pdk_files
                trusted_dirs = pdk_dirs
            else:
                _, trusted_dirs = _registered_model_trust()
        else:
            trusted_models = ()
    except ValueError:
        trusted_models = ()
        trusted_dirs = _site_model_roots()
    for point, test, head, done, *readback in rows or []:
        match = re.search(r"completes with (\d+) errors?", str(done) if done is not None else "")
        violations = _point_accuracy(point, test, head, readback, trusted_models, trusted_dirs)
        redlines.extend(violations)
        netlist = (readback[0][2] if readback and isinstance(readback[0], list) and len(readback[0]) >= 3
                   and readback[0][1] == "complete" else head)
        if not is_mc and any(isinstance(line, str) and re.search(r"\bmontecarlo\b", line) for line in (netlist or [])):
            is_mc = True
        models = _parse_point_models(netlist)
        point_ok = not violations and bool(match and match.group(1) == "0")
        stb_missing_probe = (
            not point_ok
            and any(
                isinstance(line, str)
                and re.match(r"^\s*\S+\s+stb\s+", line, re.I)
                and not re.search(r"\bprobe\s*=", line, re.I)
                for line in (netlist or [])
            )
        )
        points.append({
            "point": int(point),
            "test": test,
            **parse_point(netlist),
            **({"models": models} if models else {}),
            "spectre": str(done).strip() if done else "no spectre.out (Spectre did not run)",
            "ok": point_ok,
            "ground_reference": netlist_ground_reference(netlist or []),
            **({"redline_violations": violations} if violations else {}),
            **({"stb_missing_probe": True} if stb_missing_probe else {}),
        })
    for p in points:
        matches = [name for name in expected if corner_params.get(name)
                   and _point_matches_corner(p, corner_params[name])]
        named = [name for name in matches if name != "Nominal"]
        if named:
            matches = named
        elif not matches:
            hint = _corner_hint_from_point(p)
            if hint:
                mapped_hint = "Nominal" if hint.lower() == "nom" and "Nominal" in expected else hint
                if mapped_hint in expected and (not corner_params.get(mapped_hint)
                                                or _point_matches_corner(p, corner_params[mapped_hint])):
                    matches = [mapped_hint]
            if not matches:
                # Infer an identifier only for a single active corner or an otherwise identified nominal sweep.
                unidentified = [name for name in expected if not corner_params.get(name)]
                if len(expected) == 1 or unidentified == ["Nominal"]:
                    matches = unidentified
        p["corner"] = matches[0] if len(matches) == 1 else None

    # Deterministic 1-to-1 point-index fallback when corner_params are empty/unpopulated (non-MC).
    if not is_mc and expected:
        by_test: dict[str, list[dict]] = {}
        for p in points:
            by_test.setdefault(p["test"], []).append(p)
        for test_points in by_test.values():
            unmatched_pts = sorted((p for p in test_points if p["corner"] is None), key=lambda p: p["point"])
            if not unmatched_pts:
                continue
            assigned = {p["corner"] for p in test_points if p["corner"] is not None}
            unassigned_empty = [c for c in expected if c not in assigned and not corner_params.get(c)]
            if len(unmatched_pts) == len(unassigned_empty) and len(unassigned_empty) > 0:
                for pt_obj, cname in zip(unmatched_pts, unassigned_empty, strict=True):
                    pt_obj["corner"] = cname

    oppoints: dict[str, dict[str, dict[str, int | float | str]]] = {}
    op_map = oppoint_map or {}
    for test_name, outputs in table["results"].items():
        test_op = op_map.get(test_name, {}) if isinstance(op_map, dict) else {}
        for out_name, corner_vals in outputs.items():
            mapping = test_op.get(out_name) or op_map.get(out_name)
            if mapping is None:
                m = _OP_OUT_NAME.fullmatch(out_name)
                if m:
                    mapping = {"device": m.group("dev"), "param": m.group("param")}
            if not isinstance(mapping, dict):
                continue
            dev, param = mapping.get("device"), mapping.get("param")
            if not dev or not param:
                continue
            for corner, raw_val in corner_vals.items():
                oppoints.setdefault(corner, {}).setdefault(dev, {})[param] = (
                    raw_val["mean"] if _is_mc_stats(raw_val) else _parse_num_or_str(raw_val)
                )

    normalized_specs = _normalize_specs(specs)
    tests = dict.fromkeys([*(expected_tests or []), *session_tests, *table["results"], *(p["test"] for p in points),
                           *(t for t, _, _ in normalized_specs)])
    completed = {(p["test"], p["corner"]) for p in points if p["ok"]}
    coverage_corners = expected or [None]
    if not expected:
        measured = {(test, None) for test in table["results"]}
    missing_points = [{"test": test, "corner": corner} for test in tests for corner in coverage_corners
                      if (test, corner) not in completed]
    scalar_record = rest[1] if len(rest) > 1 else None
    observed_outputs = dict(scalar_record[1] or []) if scalar_record and scalar_record[0] == "read" else {}
    missing_scalars = []
    for test, outputs in observed_outputs.items():
        for output in outputs or []:
            values = table["results"].get(test, {}).get(output, {})
            for corner in coverage_corners:
                raw = values.get(corner)
                if _is_mc_stats(raw):
                    valid = raw.get("count", 0) > 0 and raw["count"] == len(raw.get("samples") or [])
                else:
                    valid = raw is not None and isinstance(_parse_num_or_str(raw), (int, float))
                if not valid:
                    missing_scalars.append({"test": test, "corner": corner, "output": output,
                                            "reason": "missing or non-numeric scalar result"})
    missing_scalar_groups = {(row["test"], row["corner"]) for row in missing_scalars}
    missing_measurements = [{"test": test, "corner": corner} for test in tests for corner in coverage_corners
                            if ((test, corner) in missing_scalar_groups if test in observed_outputs
                                else (test, corner) not in measured)]
    all_points_ok = bool(points) and all(p["ok"] for p in points) and not missing_points
    checked_count = 0
    failed_specs: list[dict] = []
    unevaluated_specs: list[dict] = []
    for test_name, out_name, spec in normalized_specs:
        outputs = table["results"].get(test_name, {})
        corner_vals = outputs.get(out_name, {})
        for corner in dict.fromkeys([*expected, *corner_vals] or [None]):
            raw = corner_vals.get(corner)
            if _is_mc_stats(raw):
                samples = raw.get("samples") or []
                numeric_samples = [v for v in samples if type(v) in (int, float) and math.isfinite(v)]
                check = {"test": test_name, "output": out_name, "corner": corner,
                         "value": raw.get("mean"), "spec": spec}
                if not samples or len(numeric_samples) != len(samples):
                    reason = "missing output value" if not samples else f"{len(samples) - len(numeric_samples)} non-numeric MC sample(s)"
                    unevaluated_specs.append({**check, "reason": reason})
                    continue
                if (test_name, corner) not in completed:
                    unevaluated_specs.append({**check, "reason": "missing passing Spectre completion record"})
                    continue
                checked_count += 1
                sample_failures = [(val, rsn) for val in numeric_samples for ok, rsn in [_eval_spec(val, spec)] if not ok]
                if sample_failures:
                    passed_n = len(numeric_samples) - len(sample_failures)
                    failed_specs.append({
                        **check,
                        "min": raw["min"],
                        "max": raw["max"],
                        "passed_samples": passed_n,
                        "total_samples": len(numeric_samples),
                        "yield_pct": 100.0 * passed_n / len(numeric_samples),
                        "reason": f"{len(sample_failures)}/{len(numeric_samples)} MC samples failed (e.g. {sample_failures[0][1]})",
                    })
                continue
            value = _parse_num_or_str(raw) if raw is not None else None
            check = {"test": test_name, "output": out_name, "corner": corner, "value": value, "spec": spec}
            if not isinstance(value, (int, float)):
                reason = "missing output value" if value is None else f"non-numeric value {raw!r}"
                unevaluated_specs.append({**check, "reason": reason})
                continue
            if (test_name, corner) not in completed:
                unevaluated_specs.append({**check, "reason": "missing passing Spectre completion record"})
                continue
            checked_count += 1
            ok, reason = _eval_spec(value, spec)
            if not ok:
                failed_specs.append({**check, "reason": reason})
    spec_targets = {(test_name, out_name) for test_name, out_name, _ in normalized_specs}
    expr_map = output_expressions if isinstance(output_expressions, dict) else {}
    eval_errors: list[dict] = []
    unbounded_gain_margin_outputs: list[dict] = []
    for test_name, outputs in table["results"].items():
        if not isinstance(outputs, dict):
            continue
        test_exprs = expr_map.get(test_name, {}) if isinstance(expr_map.get(test_name), dict) else {}
        for out_name, corner_vals in outputs.items():
            if not isinstance(out_name, str) or not isinstance(corner_vals, dict):
                continue
            expr = str(test_exprs.get(out_name, ""))
            is_gm = _is_gain_margin_output(out_name, expr)
            has_spec = (test_name, out_name) in spec_targets
            for corner, raw_val in corner_vals.items():
                if not _is_eval_err(raw_val):
                    continue
                observed_label = _eval_err_label(raw_val)
                other_finite = any(
                    other_name != out_name
                    and isinstance(other_corners, dict)
                    and corner in other_corners
                    and _has_finite_scalar(other_corners[corner])
                    for other_name, other_corners in outputs.items()
                )
                if is_gm and not has_spec and other_finite:
                    unbounded_gain_margin_outputs.append({
                        "test": test_name,
                        "output": out_name,
                        "corner": corner,
                        "observed": observed_label,
                        "reason": "unbounded gain margin (no phase crossover within sweep range)",
                    })
                else:
                    eval_errors.append({
                        "test": test_name,
                        "output": out_name,
                        "corner": corner,
                        "observed": observed_label,
                        "message": f"Output {test_name}.{out_name} evaluated to {observed_label!r} ({corner})",
                    })

    # Detect silent false-corner execution: >=2 distinct requested model sections,
    # yet all simulated points of a test ran the exact same model section(s).
    corner_section_errors: list[str] = []
    if not is_mc:
        non_nom_expected = [c for c in expected if c != "Nominal"]
        distinct_requested = _requested_corner_sections(non_nom_expected, corner_params, corner_sections)
        if len(non_nom_expected) >= 2 and len(distinct_requested) >= 2:
            pts_by_test: dict[str, list[dict]] = {}
            for p in points:
                pts_by_test.setdefault(p["test"], []).append(p)
            for tname, tpoints in pts_by_test.items():
                sec_tuples = [tuple(p.get("sections") or ()) for p in tpoints if p.get("sections")]
                if len(sec_tuples) >= 2 and len(set(sec_tuples)) == 1:
                    only_sec = sec_tuples[0][0] if sec_tuples[0] else "unknown"
                    corner_section_errors.append(
                        f"Corner model section switching did not take effect for test {tname} "
                        f"(all {len(sec_tuples)} points ran section={only_sec})"
                    )

    # Detect Monte Carlo zero-random-variable / all-zero-variance false-pass.
    mc_zero_var_log_hits = [
        p for p in points
        if _MC_ZERO_RANDOM_VAR_RE.search(str(p.get("spectre") or ""))
    ]
    mc_stat_entries = [
        val
        for outputs in table["results"].values()
        for corner_vals in outputs.values()
        for val in corner_vals.values()
        if _is_mc_stats(val) and val.get("count", 0) >= 2
    ]
    mc_all_zero_std = bool(is_mc and mc_stat_entries and all(val.get("std") == 0.0 for val in mc_stat_entries))
    mc_zero_variance = bool(mc_zero_var_log_hits or mc_all_zero_std)
    mc_errors: list[str] = []
    if mc_zero_variance:
        mc_errors.append(
            "Monte Carlo ran with 0 active random variables / zero variance (std=0.0). "
            "Verify PDK mismatch macro devices and statistical model sections are enabled."
        )

    all_ok = (
        all_points_ok
        and not missing_measurements
        and not unevaluated_specs
        and not eval_errors
        and not corner_section_errors
        and not mc_errors
    )
    spec_summary = {
        "all_specs_passed": False if failed_specs or not all_ok else True if checked_count else None,
        "checked_count": checked_count,
        "failed_specs": failed_specs,
    }
    if unevaluated_specs:
        spec_summary["unevaluated_specs"] = unevaluated_specs

    diagnostic_hints = diagnose_maestro_results(
        table["results"], output_expressions=output_expressions, points=points
    )
    if corner_section_errors:
        for msg in corner_section_errors:
            diagnostic_hints.append({
                "code": "corner_section_switching_ineffective",
                "severity": "error",
                "recommended_skill": "pvt-corner-closure",
                "message": msg,
            })
    if mc_errors:
        for msg in mc_errors:
            diagnostic_hints.append({
                "code": "mc_zero_variance",
                "severity": "error",
                "recommended_skill": "montecarlo-mismatch-yield",
                "message": msg,
            })
    summary_dict = {
        **table,
        "points": points,
        "session_tests": session_tests,
        "all_ok": all_ok,
        "all_points_ok": all_points_ok,
        "missing_points": missing_points,
        "missing_measurements": missing_measurements,
        "missing_scalar_outputs": missing_scalars,
        "eval_errors": eval_errors,
        "unbounded_gain_margin_outputs": unbounded_gain_margin_outputs,
        "oppoints": oppoints,
        "spec_summary": spec_summary,
        "redline_violations": redlines,
    }
    if corner_section_errors:
        summary_dict["corner_section_errors"] = corner_section_errors
    if mc_errors:
        summary_dict["mc_zero_variance"] = True
        summary_dict["mc_errors"] = mc_errors
    if is_mc:
        sample_counts = [
            val["count"]
            for outputs in table["results"].values()
            for corner_vals in outputs.values()
            for val in corner_vals.values()
            if _is_mc_stats(val)
        ]
        summary_dict["is_mc"] = True
        summary_dict["mc_sample_count"] = max(sample_counts) if sample_counts else 0
    if diagnostic_hints:
        summary_dict["diagnostic_hints"] = diagnostic_hints
        summary_dict["measurement_notes"] = [hint["message"] for hint in diagnostic_hints]
    return summary_dict


def has_no_quantitative_specs(data: dict) -> bool:
    """Require explicit evidence of a clean run with no configured specs."""
    summary = data.get("spec_summary", {})
    return (data.get("all_ok") is True and data.get("specs") == []
            and type(summary.get("checked_count")) is int and summary["checked_count"] == 0
            and "all_specs_passed" in summary and summary["all_specs_passed"] is None
            and summary.get("failed_specs") == [] and not summary.get("unevaluated_specs")
            and not data.get("missing_measurements") and not data.get("redline_violations")
            and not data.get("eval_errors") and not data.get("corner_section_errors")
            and not data.get("mc_errors"))


def result_metrics(summary: dict) -> dict:
    """Keep the test/output/corner identities and normalize numeric CSV values."""
    specs = summary["spec_summary"]
    return {
        "outputs": {
            test: {
                name: {
                    corner: (value if _is_mc_stats(value) else _parse_num_or_str(value))
                    for corner, value in corners.items()
                }
                for name, corners in outputs.items()
            }
            for test, outputs in summary["results"].items()
        },
        "specs_passed": specs["checked_count"] - len(specs["failed_specs"]),
        "specs_total": specs["checked_count"] + len(specs.get("unevaluated_specs", [])),
    }


def has_numeric_results(summary: dict) -> bool:
    """Return true when Maestro exported at least one finite scalar result."""
    results = summary.get("results", {}) if isinstance(summary, dict) else {}
    if not isinstance(results, dict):
        return False
    for outputs in results.values():
        if not isinstance(outputs, dict):
            continue
        for corners in outputs.values():
            if not isinstance(corners, dict):
                continue
            for value in corners.values():
                if _is_mc_stats(value):
                    if value.get("count", 0) > 0 and isinstance(value.get("mean"), (int, float)) and math.isfinite(value["mean"]):
                        return True
                    continue
                parsed = _parse_num_or_str(value)
                if type(parsed) in (int, float) and math.isfinite(parsed):
                    return True
    return False


def _format_result_value(value) -> str:
    if _is_mc_stats(value):
        if value.get("count", 0) > 0:
            return f"mean={value['mean']:.4g} std={value['std']:.4g} [{value['min']:.4g}, {value['max']:.4g}] (n={value['count']})"
        return f"empty (n=0/{len(value.get('samples') or [])})"
    return str(value)


def results_text(summary: dict, limit: int = 60) -> str:
    """Compact text table: test output: corner=value ..."""
    lines = []
    for test, outputs in summary["results"].items():
        for output, values in outputs.items():
            lines.append(f"{test}.{output}: " + ", ".join(f"{c}={_format_result_value(v)}" for c, v in values.items()))
    bad = [p for p in summary["points"] if not p["ok"]]
    text = "; ".join(lines[:limit]) + (f" (+{len(lines) - limit} more)" if len(lines) > limit else "")
    sim = (
        f"{len(summary['points'])} point simulations, all 'completes with 0 errors'"
        if all(p["ok"] for p in summary["points"]) and summary["points"]
        else f"{len(bad)} of {len(summary['points'])} point simulations not clean: "
        + "; ".join(f"point {p['point']} {p['test']}: {p['spectre']}" for p in bad[:6])
    )
    if summary.get("missing_points"):
        sim += f", {len(summary['missing_points'])} test/corner pairs missing passing completion records"
    if summary.get("missing_measurements"):
        sim += f", {len(summary['missing_measurements'])} test/corner pairs missing measurements"
    if summary.get("redline_violations"):
        sim += f", {len(summary['redline_violations'])} Spectre accuracy redline violations"
    if summary.get("eval_errors"):
        sim += f", {len(summary['eval_errors'])} output eval error(s)"
    if summary.get("corner_section_errors"):
        sim += f", {len(summary['corner_section_errors'])} corner model section switching error(s)"
    if summary.get("mc_zero_variance"):
        sim += ", Monte Carlo zero-variance / 0 active random variables"
    ss = summary.get("spec_summary") or {}
    spec_note = ""
    if ss.get("failed_specs"):
        spec_note = f", specs FAILED ({len(ss['failed_specs'])}/{ss['checked_count']} checked)"
    elif ss.get("unevaluated_specs"):
        spec_note = f", specs FAILED ({len(ss['unevaluated_specs'])} lacked complete evidence)"
    elif ss.get("all_specs_passed"):
        spec_note = f", specs PASSED ({ss['checked_count']} checked)"
    notes = summary.get("measurement_notes") or [
        hint["message"] for hint in (summary.get("diagnostic_hints") or []) if isinstance(hint, dict) and hint.get("message")
    ]
    note_text = (" Notes: " + " | ".join(notes[:4])) if notes else ""
    return sim + spec_note + ". Results: " + (text or "none (no outputs or the export was empty)") + note_text


def find_explicit_session_skill(lib: str, cell: str, view: str, *, application: str, open_new: bool) -> str:
    """Select an exact saved Maestro view without using a current window."""
    for name in (lib, cell, view):
        _name(name, "Maestro cellview")
    if application not in ("Explorer", "Assembler", "Artist"):
        raise ValueError("Unsupported Maestro application")
    lcv = f"{q(lib)} {q(cell)} {q(view)}"
    find = (
        f'foreach(x maeGetSessions() when(!s && car(errset(axlGetSessionLibName(x)))=={q(lib)} '
        f'&& car(errset(axlGetSessionCellName(x)))=={q(cell)} && car(errset(axlGetSessionViewName(x)))=={q(view)} s=x)) '
    )
    opened = (f'unless(s s=maeOpenSetup({lcv} ?application {q(application)} ?mode "a")) ' if open_new else "")
    return f"let((s) when(ddGetObj({lcv}) {find}{opened}) s)"


def build_artist_preflight(freeze, session: str) -> str:
    """Read registered Artist modes and variable/spec controls for the exact session."""
    return (
        "let((s setup) s=" + q(session) + " setup=axlGetMainSetupDB(s) "
        'when(setup list(axlGetRunModes(setup) axlGetRunMode(setup "Design Optimization") '
        'axlGetAllVarsDisabled(setup) axlGetAllParametersDisabled(setup) '
        'axlGetAllSweepsEnabled(setup) axlGetSpecData(setup))))'
    )


def build_sizing_setup(freeze, work: dict, *, artist: bool) -> tuple[str, ...]:
    """Generate explicit variable ranges from frozen axes and a bounded work request."""
    from decimal import Decimal
    session = q(work["session"])
    steps = []
    for axis in sorted(freeze.request["axes"], key=lambda row: row["var"]):
        tick = Decimal(axis["tick_size"])
        if artist:
            span = ":".join(format(tick * axis[key], "f") for key in ("min_tick", "step_ticks", "max_tick"))
        else:
            span = format(tick * work["vector"][axis["var"]], "f")
        steps.append(f'axlPutVar(axlGetMainSetupDB({session}) {q(axis["var"])} {q(span)})')
    return tuple(steps)


def build_history_readback(session: str, history: str, run_id: str) -> str:
    return (
        f'let((s run) s={q(session)} run=axlGetRunData(s {q(run_id)}) '
        f'when(run && axlGetHistoryName(run)=={q(history)} maeReadResDB(?session s ?historyName {q(history)})))'
    )
