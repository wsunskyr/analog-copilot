"""Standalone Spectre baselines for the three built-in v2 circuit seeds.

Deck construction and waveform evaluation are offline. Native execution takes a
site profile and an owned ToolContext explicitly, with no discovery on import.
Only a complete native suite can produce a publication receipt.
"""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path, PurePosixPath
import re
from statistics import fmean
from subprocess import TimeoutExpired
from textwrap import indent

from .native_contracts import measure_limit, validate_limit
from .state import atomic_json, digest

_SEED_DIR = Path(__file__).resolve().parents[1] / "configs" / "topologies"
_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SHA = re.compile(r"[a-f0-9]{64}")
_SITE_PATH = re.compile(r"/[A-Za-z0-9_./+-]+")
_INSTANCE = re.compile(r"[A-Za-z0-9_.-]+")
_MAX_CASES = 64
_MAX_SAMPLES = 100_000
_MUTABLE = {"id", "provenance", "verification_tier", "verification_scope", "achieved_metrics"}
_TEST_ANALYSES = {
    "LDO_REG": {"ldo_line": "DC", "ldo_load": "DC", "ldo_dropout": "DC",
                "ldo_psrr": "AC", "ldo_stability": "STB", "ldo_load_step": "Tran"},
    "RING_VCO": {"vco_transfer": "Tran"},
    "BGR_REF": {"bgr_temperature": "DC", "bgr_line": "DC", "bgr_startup": "Tran"},
}
_PORTS = {"nmos": {"D", "G", "S", "B"}, "pmos": {"D", "G", "S", "B"}, "pnp": {"E", "B", "C"},
          "resistor": {"PLUS", "MINUS"}, "capacitor": {"PLUS", "MINUS"}}
_LOCAL_WELL_ALLOWANCE = {
    "SW_BOOTSTRAP_SH": {"M_TRANSFER"},
    "CP_DICKSON_2S": {"M_OUT1A", "M_OUT1B", "M_OUT2A", "M_OUT2B"},
    "LVL_SHIFTER_LH": set(),
}
_NMOS_BULK_ALLOWANCE = {"fixture": {"M1"}}
# A pass device may use a non-``VDD`` bulk only when the authored topology
# explicitly binds that body to the highest output rail.  Keeping this map
# narrow prevents an input rail from silently becoming a body-bias source.
_PMOS_BULK_RAILS = {
    "PWR_IDEAL_DIODE_OR": {"M_GATE1": "VOUT", "M_GATE2": "VOUT"},
}
_DC_PARAMETER = {"VIN": "VIN_DC", "ILOAD": "ILOAD_DC", "VDD": "VDD_DC", "temp": "temp"}
_SPECTRE_ENTRY = ("/usr/bin/python3", "spectre-point.py")
_INPUT_DRIFT_EXIT = 79
_INPUT_DRIFT_FILE = "seed-input-drift.json"
_PARAMETER_ORDER = {
    "nmos": ("w", "l", "nf", "m"),
    "pmos": ("w", "l", "nf", "m"),
    "resistor": ("l", "w", "m", "mf", "mismatchflag"),
    "capacitor": ("lt", "wt", "mf", "mimflag", "mismatchflag"),
}
_MOS_GEOMETRY = {"w": "w_total_m", "l": "l_m", "nf": "fingers", "m": "m"}
_GEOMETRY_PARAMETERS = {
    "nmos": _MOS_GEOMETRY, "pmos": _MOS_GEOMETRY,
    "resistor": {"w": "w_m", "l": "l_m", "m": "m"},
    "capacitor": {"wt": "w_m", "lt": "l_m", "mf": "m"},
    "pnp": {"m": "area"},
}
_UNIT_COUNTS = {"nf", "m", "mf"}


def validate_bulk_connectivity(bundle):
    """Validate substrate semantics and complete graph connectivity."""
    skeleton = bundle["skeleton"]
    name = skeleton["name"]
    nets = set(skeleton["nets"])
    device_nets = {net for device in skeleton["devices"] for net in device["terminals"].values()}
    if device_nets - nets:
        raise ValueError("Device terminal references an undeclared net")
    orphaned = nets - device_nets
    if orphaned:
        raise ValueError(f"Declared net is orphaned from the device graph: {sorted(orphaned)}")
    if any(pin["net"] not in device_nets for pin in skeleton["pins"]):
        raise ValueError("Public pin is disconnected from the device graph")

    # Every device-connected net must be in the same electrical component as a
    # connected public pin.  This catches an island made entirely from valid
    # devices, which a simple ``nets - device_nets`` check cannot detect.
    adjacency = {net: set() for net in nets}
    for device in skeleton["devices"]:
        terminals = list(device["terminals"].values())
        for left in terminals:
            adjacency[left].update(terminals)
    reachable = {pin["net"] for pin in skeleton["pins"] if pin.get("binding") != "contract_only"}
    pending = list(reachable)
    while pending:
        net = pending.pop()
        for neighbour in adjacency[net]:
            if neighbour not in reachable:
                reachable.add(neighbour)
                pending.append(neighbour)
    if reachable != nets:
        raise ValueError(f"Device graph contains unreachable island nets: {sorted(nets - reachable)}")

    for device in skeleton["devices"]:
        terminals, kind = device["terminals"], device["device_kind"]
        bulk = terminals.get("B")
        if kind == "nmos" and bulk != "VSS" and not (
                (name in _NMOS_BULK_ALLOWANCE or skeleton.get("family") in _NMOS_BULK_ALLOWANCE)
                and device["id"] in _NMOS_BULK_ALLOWANCE.get(name, _NMOS_BULK_ALLOWANCE.get(skeleton.get("family"), set()))):
            raise ValueError(f"{device['id']}: NMOS bulk must be VSS")
        if kind == "pmos":
            supply = bulk and bulk.upper().startswith(("VDD", "VCC", "VPWR"))
            local = name in _LOCAL_WELL_ALLOWANCE and device["id"] in _LOCAL_WELL_ALLOWANCE[name]
            rail = _PMOS_BULK_RAILS.get(name, {}).get(device["id"])
            if not (supply or bulk == "VIN" or local or bulk == rail):
                raise ValueError(f"{device['id']}: PMOS bulk is not a declared supply or local-well allowance")
        if kind == "pnp" and (terminals.get("B") != "VSS" or terminals.get("C") != "VSS"):
            raise ValueError(f"{device['id']}: substrate PNP bulk and collector must be VSS")
    return bundle

_SPECTRE_INPUT_GUARD = r'''
import hashlib
import json
import os
from pathlib import Path
from stat import S_ISREG
import sys

spec = json.loads(Path("spectre-point.json").read_text())

def seed_input_drift(message):
    detail = f"Spectre input_drift: {message}"
    with Path(spec["input_drift_file"]).open("x") as stream:
        json.dump({"reason": "input_drift", "error": detail}, stream)
    print(detail, file=sys.stderr)
    sys.exit(spec["input_drift_exit_code"])

try:
    if "machine_sha256" in spec:
        with Path("/etc/machine-id").open("rb") as stream:
            identity = hashlib.sha256(b"edastack-host\0" + stream.read(64).strip()).hexdigest()
        if identity != spec["machine_sha256"]:
            raise ValueError("execution host identity changed")
    for alias, target in spec["input_targets"].items():
        if Path(alias).resolve(strict=True) != Path(target):
            raise ValueError(f"alias target changed: {alias}")
    for entry in spec["input_pins"]:
        path = Path(entry["resolved_path"])
        if path.resolve(strict=True) != path:
            raise ValueError("path changed")
        checksum = hashlib.sha256()
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        with os.fdopen(os.open(path, flags), "rb") as stream:
            before = os.fstat(stream.fileno())
            if not S_ISREG(before.st_mode) or before.st_size != entry["bytes"]:
                raise ValueError(f"file type or size changed: {entry['role']}")
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                checksum.update(block)
            after = path.stat()
        fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
        if (any(getattr(after, field) != getattr(before, field) for field in fields)
                or checksum.hexdigest() != entry["sha256"]):
            raise ValueError(f"fingerprint changed: {entry['role']}")
except (OSError, RuntimeError, ValueError) as exc:
    seed_input_drift(exc)
'''
_T1_PREFLIGHT_EXIT = '''
except SystemExit as exc:
    # T1 reserves 78 for preflight only in site admission mode.
    if exc.code == 78 and globals().get("targets") is not None:
        seed_input_drift("T1 site admission rejected the inputs before invocation")
    raise
'''


def snapshot_declaration(snapshot):
    return {key: value for key, value in snapshot.items() if key not in _MUTABLE}


def source_sha256(bundle):
    return digest({"skeleton": bundle["skeleton"], "snapshot": snapshot_declaration(bundle["snapshots"][0])})


def snapshot_id(snapshot):
    provenance = snapshot["provenance"]
    return digest({
        **snapshot_declaration(snapshot),
        "achieved_metrics": sorted(snapshot["achieved_metrics"], key=_encode),
        **{key: provenance.get(key) for key in ("config_sha256", "admission_sha256", "contract_sha256")},
    })


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("Expected a finite real number")
    return value


def _literal(value):
    return format(_number(value), ".12g")


def _identifier(value):
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise ValueError(f"Invalid Spectre identifier {value!r}")
    return value


def _sha(value):
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise ValueError("Expected lowercase SHA-256")
    return value


def _unique_ids(items):
    keys = [_identifier(item["id"]) for item in items]
    if len({key.casefold() for key in keys}) != len(keys):
        raise ValueError("Case-ambiguous or duplicate topology IDs")
    return set(keys)


def validate_bundle(bundle):
    """Check the standalone runner's supported v2 graph and frozen suite."""
    if bundle.get("schema_version") != 2 or len(bundle.get("snapshots", ())) != 1:
        raise ValueError("Expected a v2 seed with one process snapshot")
    skeleton, snapshot = bundle["skeleton"], bundle["snapshots"][0]
    name = skeleton["name"]
    expected = _TEST_ANALYSES.get(name)
    if not expected:
        raise ValueError(f"Unsupported built-in seed {name!r}")
    actual = {test["id"]: test["analysis"] for test in skeleton["contract"]["tests"]}
    tests = skeleton["contract"]["tests"]
    if actual != expected or len(actual) != len(tests):
        raise ValueError("The authored baseline test suite is incomplete")
    for test in tests:
        if test["tb_id"] != test["id"] or test["required"] is not True or not test["checks"]:
            raise ValueError("Every baseline test needs the authored testbench and required checks")
        _unique_ids(test["checks"])
        for check in test["checks"]:
            validate_limit(check["limits"])

    nets = [_identifier(net) for net in skeleton["nets"]]
    if len(set(map(str.casefold, nets))) != len(nets):
        raise ValueError("Duplicate or case-ambiguous net")
    nets = set(nets)
    pins = skeleton["pins"]
    _unique_ids(pins)
    if any(pin["net"] not in nets for pin in pins):
        raise ValueError("A pin references an undeclared net")
    devices = skeleton["devices"]
    device_ids = _unique_ids(devices)
    groups = _unique_ids(skeleton["groups"])
    master_map = snapshot["device_masters"]
    normalized = skeleton["normalized_sizes"]
    concrete = snapshot["concrete_w_l_fingers"]
    if (device_ids != set(master_map) or device_ids != set(normalized) - {"voltages"}
            or (set(concrete) | set(snapshot["device_parameters"])) - device_ids):
        raise ValueError("Snapshot and skeleton device identities disagree")
    for device in devices:
        key, kind, terminals = device["id"], device["device_kind"], device["terminals"]
        binding = master_map[key]
        size = normalized[key]
        if (kind not in _PORTS or set(terminals) != _PORTS[kind] or set(terminals.values()) - nets
                or set(binding["terminals"]) != set(terminals)):
            raise ValueError(f"Invalid terminals for {key}")
        for label in ("lib", "cell"):
            _identifier(binding[label])
        if type(size["fingers"]) is not int or size["fingers"] < 1:
            raise ValueError(f"Invalid normalized fingers for {key}")
        for field in ("l_over_min_l", "w_over_l"):
            value = size[field]
            if value is not None and _number(value) <= 0:
                raise ValueError(f"Invalid normalized geometry for {key}")
        if "ratio_group" in size and size["ratio_group"] not in groups:
            raise ValueError(f"Invalid ratio group for {key}")
        if kind != "pnp" and key not in concrete:
            raise ValueError(f"Missing concrete geometry for {key}")
    for group in skeleton["groups"]:
        members = group["members"]
        if len(set(members)) < 2 or len(set(members)) != len(members) or set(members) - device_ids:
            raise ValueError("A ratio or matching group must identify at least two distinct devices")
        if any(normalized[key].get("ratio_group") != group["id"] for key in members):
            raise ValueError("A matching group disagrees with normalized sizes")

    if skeleton["id"] != digest({key: value for key, value in skeleton.items() if key != "id"}):
        raise ValueError("Skeleton ID does not bind the graph and frozen test contract")
    if snapshot["skeleton_id"] != skeleton["id"] or snapshot["id"] != snapshot_id(snapshot):
        raise ValueError("Snapshot ID does not bind its process declaration")
    provenance = snapshot["provenance"]
    if (provenance["source_sha256"] != source_sha256(bundle)
            or provenance["contract_sha256"] != digest(skeleton["contract"])):
        raise ValueError("Seed provenance drifted from the authored source or test contract")
    _sha(provenance["config_sha256"])
    return bundle


def load_seed(seed_name):
    if seed_name not in _TEST_ANALYSES:
        raise ValueError(f"Unknown seed {seed_name!r}")
    return validate_bundle(json.loads((_SEED_DIR / f"{seed_name}.json").read_text()))


@dataclass(frozen=True)
class SeedCase:
    id: str
    test_id: str
    analysis: str
    point: dict
    conditions: dict
    axis: str | None
    values: tuple
    checks: tuple


def _resolve_stimulus(value, vdd):
    if isinstance(value, Mapping):
        if set(value) == {"absolute_v"}:
            return _number(value["absolute_v"])
        if set(value) == {"vdd_fraction"}:
            return vdd * _number(value["vdd_fraction"])
    return value


def build_cases(bundle):
    """Expand typed values into one native analysis per case, deterministically."""
    validate_bundle(bundle)
    nominal = _number(bundle["snapshots"][0]["vdd_v"])
    cases = []
    for test in bundle["skeleton"]["contract"]["tests"]:
        sweep = test["sweep"]
        axis, values = sweep.get("axis"), tuple(sweep.get("values", ()))
        if values:
            _strict_axis(values)
        points = sweep.get("cases", [{}])
        if test["id"] == "vco_transfer":
            if axis != "VCTRL" or len(values) < 11 or sweep.get("voltage_mode") not in {"absolute_v", "vdd_fraction"}:
                raise ValueError("VCO transfer requires at least eleven typed VCTRL points")
            points = [{"vctrl_v": _resolve_stimulus({sweep["voltage_mode"]: value}, nominal)} for value in values]
        if not points or len(cases) + len(points) > _MAX_CASES:
            raise ValueError("Invalid number of baseline cases")
        for index, point in enumerate(points, 1):
            stimuli = {name: _resolve_stimulus(value, nominal) for name, value in test["stimuli"].items()}
            case_id = f"{test['id']}_{index:02}"
            cases.append(SeedCase(case_id, test["id"], test["analysis"],
                                  {"case": case_id, **deepcopy(point)}, stimuli | deepcopy(point),
                                  axis, values, tuple(deepcopy(test["checks"]))))
    return tuple(cases)


def _profile_matches(bundle, profile):
    snapshot = bundle["snapshots"][0]
    if any(snapshot[key] != profile.get(key) for key in ("pdk_id", "stack", "vdd_v")):
        raise ValueError("Spectre profile does not match the selected snapshot")
    _site_path(profile["model_file"])
    _identifier(profile["section"])


def _site_path(path):
    if (not isinstance(path, str) or not _SITE_PATH.fullmatch(path) or ".." in PurePosixPath(path).parts
            or PurePosixPath(path).as_posix() != path or path.startswith("//")):
        raise ValueError("Expected a normalized absolute, plain site path")
    return path


def _device_line(device, snapshot, bindings, rewired):
    key = device["id"]
    binding = snapshot["device_masters"][key]
    model = bindings[f'{binding["lib"]}/{binding["cell"]}']
    target_ports = binding["terminals"]
    order = model["term_order"]
    if len(order) != len(target_ports) or set(order) != set(target_ports.values()):
        raise ValueError(f"Site terminal order does not match {key}")
    nets_by_port = {name: rewired.get((key, port), device["terminals"][port])
                    for port, name in target_ports.items()}
    ports = " ".join(_identifier(nets_by_port[port]) for port in order)
    geometry = snapshot["concrete_w_l_fingers"].get(key)
    parameters = dict(snapshot["device_parameters"].get(key, {}))
    if geometry is not None:
        w, length = (_number(geometry[field]) for field in ("w_m", "l_m"))
        fingers, multiplier = (geometry[field] for field in ("fingers", "m"))
        if (min(w, length) <= 0 or type(fingers) is not int or type(multiplier) is not int
                or min(fingers, multiplier) < 1):
            raise ValueError(f"Invalid process geometry for {key}")
        parameters.update(geometry, w_total_m=w * fingers)
    mapping = model["parameters"]
    order = _PARAMETER_ORDER.get(device["device_kind"], ())
    names = [name for name in order if name in mapping] + sorted(mapping.keys() - set(order))
    values = {name: parameters[source] if isinstance(source, str) else source for name, source in mapping.items()}
    for name, field in _GEOMETRY_PARAMETERS[device["device_kind"]].items():
        exact = parameters[field]
        actual = values.get(name, 1 if name in _UNIT_COUNTS else None)
        if type(actual) not in (int, float) or (actual != exact if name in _UNIT_COUNTS
                                               else not math.isclose(actual, exact, rel_tol=1e-12)):
            raise ValueError(f"Spectre parameter {name} changes the declared geometry for {key}")
    fields = [f"{_identifier(name)}={_literal(values[name])}" for name in names]
    return " ".join([_identifier(key), f"({ports})", _identifier(model["model"]), *fields])


def _pwl(points):
    values = " ".join(_literal(value) for point in points for value in point)
    return f"type=pwl wave=[{values}]"


def _tran(stop, max_step):
    return f"baseline tran stop={_literal(stop)} maxstep={_literal(max_step)}"


def _sweep_range(p):
    return (f"start={_literal(p['start_hz'])} stop={_literal(p['stop_hz'])} "
            f"dec={_literal(p['points_per_decade'])}")


def _ldo_bench(case):
    p = case.conditions
    load = "dc=ILOAD_DC"
    parameters = f"parameters VIN_DC={_literal(p['vin_v'])}"
    if case.test_id == "ldo_load_step":
        low, high = p["load_low_a"], p["load_high_a"]
        rise, fall, edge = p["rise_at_s"], p["fall_at_s"], p["edge_s"]
        load = _pwl([(0, low), (rise, low), (rise + edge, high), (fall, high), (fall + edge, low)])
    else:
        parameters += f" ILOAD_DC={_literal(p['load_a'])}"
    bench = [
        parameters,
        "VSUP (VIN 0) vsource dc=VIN_DC mag=1",
        f"VREFSRC (VREF 0) vsource dc={_literal(p['vref'])}",
        f"ILOAD (VOUT 0) isource {load}",
        f"RESR (VOUT CLOAD) resistor r={_literal(p['esr_ohm'])}",
        f"COUT (CLOAD 0) capacitor c={_literal(p['cout_f'])}",
        "DUT (VIN VREF VOUT 0) LDO_REG",
        "save VIN VOUT",
    ]
    if case.analysis == "AC":
        return bench + [f"baseline ac {_sweep_range(p)}"]
    if case.analysis == "STB":
        return bench + [f"baseline stb probe=DUT.LOOP {_sweep_range(p)}"]
    if case.analysis == "Tran":
        return bench + [_tran(p["stop_s"], p["max_step_s"])]
    return bench + [_dc(case)]


def _vco_bench(case):
    p = case.conditions
    release, edge, vdd = p["enable_release_s"], p["edge_s"], p["vdd"]
    supply = _pwl([(0, 0), (p["supply_ramp_s"], vdd)])
    enable = _pwl([(0, 0), (release, 0), (release + edge, vdd)])
    acquisition = f" strobeperiod={_literal(p['max_step_s'])} strobeoutput=strobeonly"
    return [
        f"VSUP (VDD 0) vsource {supply}", f"VEN (EN 0) vsource {enable}",
        f"VTUNE (VCTRL 0) vsource dc={_literal(p['vctrl_v'])}",
        f"CBUF (OUT 0) capacitor c={_literal(p['out_load_f'])}",
        "DUT (VDD 0 VCTRL EN OUT) RING_VCO",
        "save OUT VDD VSUP:p DUT.KICK", _tran(p["stop_s"], p["max_step_s"]) + acquisition,
    ]


def _bgr_bench(case):
    p = case.conditions
    before = [f"parameters VDD_DC={_literal(p['vdd'])}"]
    if case.analysis == "Tran":
        power = _pwl([(0, 0), (p["ramp_s"], p["vdd"])])
        analysis = _tran(p["ramp_s"] + p["stop_after_ramp_s"], p["max_step_s"])
    else:
        power, analysis = "dc=VDD_DC", _dc(case)
    return before + [
        f"VSUP (VDD 0) vsource {power}", "DUT (VDD 0 VREF) BGR_REF",
        "save VREF VDD VSUP:p DUT.START", analysis,
    ]


def _dc(case):
    if case.axis not in _DC_PARAMETER or len(case.values) < 2:
        raise ValueError("Unsupported or incomplete DC sweep")
    values = " ".join(map(_literal, case.values))
    return f"baseline dc param={_DC_PARAMETER[case.axis]} values=[{values}]"


_BENCH = {"LDO_REG": _ldo_bench, "RING_VCO": _vco_bench, "BGR_REF": _bgr_bench}


def render_netlist(bundle, case, profile):
    """Use site-observed terminal/parameter bindings with the original DUT graph."""
    validate_bundle(bundle)
    _profile_matches(bundle, profile)
    if case not in build_cases(bundle):
        raise ValueError("Case does not match the frozen seed contract")
    skeleton, snapshot = bundle["skeleton"], bundle["snapshots"][0]
    name = skeleton["name"]
    pins = " ".join(pin["net"] for pin in skeleton["pins"])
    lines = [
        f"// EDA AgentStack built-in seed: {name} / {case.id}",
        "simulator lang=spectre",
        f'include "{profile["model_file"]}" section={profile["section"]}',
        f"subckt {name} ({pins})",
    ]
    rewired = {}
    if name == "LDO_REG":
        # Split the divider-to-EA wire at an ideal current probe. It is a short
        # at DC and in the closed-loop AC and transient benches.
        rewired = {(device["id"], port): "VFB_DIV"
                   for device in skeleton["devices"]
                   if device["role"] in {"divider_upper", "divider_lower", "divider_lead"}
                   for port, net in device["terminals"].items() if net == "VFB"}
        lines.append("LOOP (VFB_DIV VFB) iprobe")
    for device in skeleton["devices"]:
        lines.append(_device_line(device, snapshot, profile["device_bindings"], rewired))
    lines += [
        f"ends {name}",
        f"simulatorOptions options temp={_literal(case.conditions.get('temperature_c', 27))} "
        "tnom=27 reltol=1e-4 vabstol=1e-7 iabstol=1e-12",
        "saveOptions options save=selected",
        *_BENCH[name](case),
    ]
    return "\n".join(lines) + "\n"


def _signal(data, *names):
    for name in names:
        matches = [key for key in data if key.casefold() == name.casefold()]
        if len(matches) == 1:
            return data[matches[0]]
        if matches:
            raise ValueError(f"Case-ambiguous PSF signal {name}")
    raise ValueError(f"Missing PSF signal {names[0]}")


def _series(data, *names, complex_ok=False):
    raw = _signal(data, *names)
    if isinstance(raw, Mapping) and complex_ok:
        real, imag = raw["real"], raw["imag"]
        if len(real) != len(imag) or len(real) > _MAX_SAMPLES:
            raise ValueError("Invalid complex PSF vector length")
        return [complex(_number(x), _number(y)) for x, y in zip(real, imag)]
    if not isinstance(raw, (tuple, list)) or len(raw) > _MAX_SAMPLES:
        raise ValueError(f"Expected a bounded PSF vector for {names[0]}")
    return [_number(value) for value in raw]


def _strict_axis(axis):
    if len(axis) < 2 or len(axis) > _MAX_SAMPLES:
        raise ValueError("Expected a bounded PSF axis with at least two samples")
    for sample in axis:
        _number(sample)
    if any(a >= b for a, b in zip(axis, axis[1:])):
        raise ValueError("PSF axis must be strictly increasing")
    return axis


def _axis(data, *names):
    metadata = getattr(data, "sweep", {})
    if metadata.get("name") and metadata["name"].casefold() not in {name.casefold() for name in names}:
        raise ValueError(f"Expected sweep {names[0]}, read {metadata['name']}")
    return _strict_axis(_series(data, *names))


def _aligned(axis, *vectors):
    if any(len(axis) != len(trace) for trace in vectors):
        raise ValueError("PSF signal and sweep sample counts disagree")
    return vectors


def _lerp(a, b, fraction):
    return a + (b - a) * fraction


def _at(x, y, at):
    pos = bisect_left(x, at)
    if pos < len(x) and math.isclose(x[pos], at, rel_tol=1e-9, abs_tol=1e-18):
        return y[pos]
    if pos and math.isclose(x[pos - 1], at, rel_tol=1e-9, abs_tol=1e-18):
        return y[pos - 1]
    if pos == 0 or pos == len(x):
        raise ValueError("PSF sweep does not cover the requested measurement point")
    return _lerp(y[pos - 1], y[pos], (at - x[pos - 1]) / (x[pos] - x[pos - 1]))


def _clip(t, y, start, stop):
    if not t[0] <= start < stop <= t[-1] + 1e-15:
        raise ValueError("Incomplete PSF transient measurement window")
    i, j = bisect_right(t, start), bisect_left(t, stop)
    return [start, *t[i:j], stop], [_at(t, y, start), *y[i:j], _at(t, y, stop)]


def _mean_time(t, values):
    return math.fsum((b - a) * (p + q) / 2 for a, b, p, q in zip(t, t[1:], values, values[1:])) / (t[-1] - t[0])


def _tail_mean(t, y, stop, window):
    tail_t, tail_y = _clip(t, y, stop - window, stop)
    return _mean_time(tail_t, tail_y)


def _settling(t, y, start, stop, nominal, fraction, minimum_hold):
    axis, vec = _clip(t, y, start, stop)
    lo, hi = nominal * (1 - fraction), nominal * (1 + fraction)
    bad = next((i for i in reversed(range(len(axis))) if not lo <= vec[i] <= hi), None)
    if bad is None:
        return 0.0 if stop - start >= minimum_hold else None
    if bad == len(axis) - 1:
        return None
    bound = lo if vec[bad] < lo else hi
    entered = _lerp(axis[bad], axis[bad + 1], (bound - vec[bad]) / (vec[bad + 1] - vec[bad]))
    return entered - start if stop - entered >= minimum_hold else None


def _crossings(x, y, level, *, rising=None):
    for i, (previous, value) in enumerate(zip(y, y[1:])):
        up = previous < level <= value
        down = value <= level < previous
        if (rising is True and up) or (rising is False and down) or (rising is None and (up or down)):
            fraction = (level - previous) / (value - previous)
            yield i, fraction, _lerp(x[i], x[i + 1], fraction)


def _max_slope(x, y):
    return max(abs((q - p) / (b - a)) for a, b, p, q in zip(x, x[1:], y, y[1:]))


def _dc_data(case, data, output):
    axis = _axis(data, _DC_PARAMETER[case.axis], case.axis)
    if len(axis) != len(case.values) or any(not math.isclose(x, y, rel_tol=1e-8, abs_tol=1e-12)
                                             for x, y in zip(axis, case.values)):
        raise ValueError(f"Native {case.axis} sweep differs from the frozen points")
    trace, = _aligned(axis, _series(data, output))
    return case.values, trace


def _ldo_dc(case, data):
    x, out = _dc_data(case, data, "VOUT")
    if case.test_id == "ldo_dropout":
        p = case.conditions
        threshold = p["nominal_vout_v"] * p["dropout_fraction"]
        edges = list(_crossings(x, out, threshold))
        if len(edges) != 1 or not out[0] < threshold <= out[-1]:
            raise ValueError("The dropout sweep did not bracket one 99% transition")
        _, _, vin = edges[0]
        return {"dropout_vin": vin, "dropout": vin - threshold}
    name, scale = ("line_regulation", 1000) if case.test_id == "ldo_line" else ("load_regulation", 1)
    return {"vout_min": min(out), "vout_max": max(out), name: scale * _max_slope(x, out)}


def _freq(case, data):
    freq = _axis(data, "freq", "frequency")
    p = case.conditions
    start, stop, density = p["start_hz"], p["stop_hz"], p["points_per_decade"]
    intervals = math.ceil(density * math.log10(stop / start) - 1e-9)
    if len(freq) != intervals + 1 or any(
        not math.isclose(hz, min(stop, start * 10 ** (index / density)), rel_tol=1e-7)
        for index, hz in enumerate(freq)
    ):
        raise ValueError("Native frequency sweep differs from the frozen logarithmic grid")
    return freq


def _ldo_ac(case, data):
    freq = _freq(case, data)
    vin, out = _aligned(freq, _series(data, "VIN", complex_ok=True), _series(data, "VOUT", complex_ok=True))
    if any(not math.isclose(abs(value), 1, rel_tol=1e-6) for value in vin):
        raise ValueError("PSRR requires the frozen one-volt AC input stimulus")
    ratios = [abs(o / v) for o, v in zip(out, vin)]
    if not all(ratios):
        raise ValueError("PSRR evidence contains a zero or absent output response")
    log_freq, rejection = list(map(math.log10, freq)), [-20 * math.log10(value) for value in ratios]
    return {metric: _at(log_freq, rejection, math.log10(hz)) for metric, hz in case.conditions["measure_hz"].items()}


def _phase(signal):
    phases = [math.degrees(math.atan2(value.imag, value.real)) for value in signal]
    unwrapped = [phases[0]]
    for a, b in zip(phases, phases[1:]):
        unwrapped.append(unwrapped[-1] + (b - a + 180) % 360 - 180)
    return unwrapped


def _ldo_stb(case, data, margins):
    freq = _freq(case, data)
    loop, = _aligned(freq, _series(data, "loopGain", complex_ok=True))
    if any(not abs(value) for value in loop):
        raise ValueError("Missing or zero STB loop gain")
    db = [20 * math.log10(abs(value)) for value in loop]
    # Spectre saves return ratio with its low-frequency negative-feedback
    # sign. Remove that sign before measuring the phase error from -180°.
    phase = _phase([-value for value in loop])
    if abs(phase[0]) >= 90:
        raise ValueError("STB does not start in the intended negative-feedback region")
    log_freq = list(map(math.log10, freq))
    if db[0] <= 0 or db[-1] >= 0:
        raise ValueError("STB sweep does not bracket the unity-gain region")
    cross = [(180 + _lerp(phase[i], phase[i + 1], fraction), 10 ** hz)
             for i, fraction, hz in _crossings(log_freq, db, 0)]
    if not cross:
        raise ValueError("STB evidence has no unity-gain crossing")
    pm, unity = min(cross)
    phase_cross = [i for level in (-180, -540, -900, 180)
                   for i in _crossings(log_freq, phase, level)]
    gains = [-_lerp(db[i], db[i + 1], fraction) for i, fraction, _ in phase_cross]
    gm = min(gains) if gains else None
    if margins:
        native_pm = _number(_signal(margins, "phaseMargin"))
        native_unity = _number(_signal(margins, "phaseMarginFreq"))
        if not (math.isclose(native_pm, pm, abs_tol=5) and math.isclose(native_unity, unity, rel_tol=.1)):
            raise ValueError("Indexed STB margin and loop-gain curve disagree")
        try:
            native_gm = _number(_signal(margins, "gainMargin"))
        except ValueError:
            native_gm = None
        if gm is not None and native_gm is not None and not math.isclose(native_gm, gm, abs_tol=4):
            raise ValueError("Indexed STB gain margin and loop-gain curve disagree")
    return {"phase_margin": pm, "unity_crossing": unity, "gain_margin": gm}


def _tran_grid(time, stop, max_step):
    # Spectre can merge a strobe with a solver step within 1 fs.
    max_gap = max_step + max(max_step * 1e-7, 1e-15)
    if (time[0] != 0 or not math.isclose(time[-1], stop, rel_tol=1e-9, abs_tol=1e-15)
            or any(b - a > max_gap for a, b in zip(time, time[1:]))):
        raise ValueError("Native transient does not cover the frozen duration and maximum sample interval")


def _matches_supply_ramp(time, supply, ramp, target):
    return (any(.1 * ramp <= t <= .9 * ramp for t in time)
            and all(abs(v - target * min(t / ramp, 1)) <= .005 * target for t, v in zip(time, supply)))


def _ldo_step(case, data):
    p = case.conditions
    time = _axis(data, "time")
    out, vin = _aligned(time, _series(data, "VOUT"), _series(data, "VIN"))
    if any(not math.isclose(value, p["vin_v"], rel_tol=1e-6) for value in vin):
        raise ValueError("LDO load transient did not use the frozen VIN")
    window, tol = p["final_window_s"], p["settle_fraction"]
    rise, fall, stop, edge = (p[key] for key in ("rise_at_s", "fall_at_s", "stop_s", "edge_s"))
    _tran_grid(time, stop, p["max_step_s"])
    if any(bisect_left(time, start - 1e-15) == bisect_right(time, start + edge + 1e-15)
           for start in (rise, fall)):
        raise ValueError("LDO transient has no sample at a frozen load-step edge")
    high = _tail_mean(time, out, fall, window)
    low = _tail_mean(time, out, stop, window)
    initial = _tail_mean(time, out, rise, window)
    if abs(initial - low) > tol * low:
        raise ValueError("LDO output did not return to its initial low-load operating point")
    _, up = _clip(time, out, rise, fall)
    _, down = _clip(time, out, fall, stop)
    return {"undershoot": max(0, high - min(up), low - min(down)),
            "overshoot": max(0, max(up) - high, max(down) - low),
            "rise_settling": _settling(time, out, rise + edge, fall, high, tol, window / 2),
            "fall_settling": _settling(time, out, fall + edge, stop, low, tol, window / 2),
            "rise_final_vout": high, "fall_final_vout": low}


def _vco_cycle_levels(t, out, begin, end):
    return out[bisect_left(t, begin):bisect_right(t, end)]


def _vco_waveform(case, data):
    p = case.conditions
    t = _axis(data, "time")
    v, supply, current, kick = _aligned(t, _series(data, "OUT"), _series(data, "VDD"),
                                       _series(data, "VSUP:p", "VSUP:1"), _series(data, "DUT.KICK"))
    vdd, stop = p["vdd"], p["stop_s"]
    _tran_grid(t, stop, p["max_step_s"])
    if not _matches_supply_ramp(t, supply, p["supply_ramp_s"], vdd):
        raise ValueError("VCO transient did not follow the frozen supply ramp from zero")
    release = p["enable_release_s"] + p["edge_s"]
    steady_from = release + p["steady_after_s"]
    _, before = _clip(t, kick, p["supply_ramp_s"], p["enable_release_s"])
    _, after = _clip(t, kick, release, stop)
    if min(before) < .5 * vdd or max(after) > .1 * vdd:
        raise ValueError("VCO startup kick did not assert and release in the frozen enable window")
    rises = [edge for _, _, edge in _crossings(t, v, .5 * vdd, rising=True) if release <= edge <= stop]
    n = bisect_left(rises, steady_from)
    steady = rises[n:]
    if len(steady) < p["minimum_crossings"]:
        return {"steady_crossings": len(steady)}
    periods = [b - a for a, b in zip(steady, steady[1:])]
    period = fmean(periods)
    if stop - steady[-1] > period * (1 + p["period_tolerance"]):
        raise ValueError("VCO stopped before the end of the observation window")
    low, high = p["low_fraction"] * vdd, p["high_fraction"] * vdd

    def valid_cycle(a, b):
        if abs((b - a) / period - 1) > p["period_tolerance"]:
            return False
        levels = _vco_cycle_levels(t, v, a, b)
        return len(levels) >= 8 and min(levels) <= low and max(levels) >= high

    pairs = list(zip(rises, rises[1:]))
    last_invalid = max((i for i, (a, b) in enumerate(pairs) if not valid_cycle(a, b)), default=-1)
    if last_invalid >= n:
        raise ValueError("VCO lacks continuous steady, full-swing cycles")
    start = rises[last_invalid + 1]
    tt, power = _clip(t, [-voltage * amperes for voltage, amperes in zip(supply, current)], steady[0], steady[-1])
    min_vpp = min(max(levels) - min(levels) for a, b in zip(steady, steady[1:])
                  if (levels := _vco_cycle_levels(t, v, a, b)))
    return {"f_osc": 1 / period, "startup_time": start - release,
            "average_power": _mean_time(tt, power), "steady_crossings": len(steady), "steady_vpp": min_vpp}


def _bgr_dc(case, data):
    x, ref = _dc_data(case, data, "VREF")
    if case.test_id == "bgr_temperature":
        nominal = ref[x.index(27)]
        if nominal <= 0:
            raise ValueError("Bandgap has no positive VREF at 27 °C")
        lo, hi = min(ref), max(ref)
        return {"vref_27c": nominal, "tc": 1e6 * (hi - lo) / (nominal * (x[-1] - x[0])),
                "vref_min": lo, "vref_max": hi}
    p = case.conditions
    supply, raw_i, start = _aligned(x, _series(data, "VDD"), _series(data, "VSUP:p", "VSUP:1"),
                                    _series(data, "DUT.START"))
    if any(not math.isclose(a, v, rel_tol=1e-6) for a, v in zip(x, supply)):
        raise ValueError("Bandgap line sweep and measured supply disagree")
    iq = [-value for value in raw_i]
    working = [v for v, y, i, start_v in zip(x, ref, iq, start)
               if p["vref_min_v"] <= y <= p["vref_max_v"] and i >= 1e-6 and
               0 <= start_v <= p["startup_gate_max_fraction"] * v]
    return {"line_sensitivity": 1e3 * _max_slope(x, ref), "iq": _at(x, iq, p["vdd"]), "iq_max": max(iq),
            "working_min": min(working, default=None), "working_max": max(working, default=None),
            "working_points": len(working)}


def _bgr_ramp(case, data):
    p = case.conditions
    t = _axis(data, "time")
    ref, vdd, current, gate = _aligned(t, _series(data, "VREF"), _series(data, "VDD"),
                                       _series(data, "VSUP:p", "VSUP:1"), _series(data, "DUT.START"))
    ramp, target, window = p["ramp_s"], p["vdd"], p["final_window_s"]
    stop = ramp + p["stop_after_ramp_s"]
    _tran_grid(t, stop, p["max_step_s"])
    if abs(ref[0]) > .01 * target or not _matches_supply_ramp(t, vdd, ramp, target):
        raise ValueError("Bandgap transient did not follow the frozen supply ramp from zero")
    _, gate_tail = _clip(t, gate, stop - window, stop)
    final = _tail_mean(t, ref, stop, window)
    final_iq = -_tail_mean(t, current, stop, window)
    gate_fraction = max(0, max(gate_tail) / target)
    first_valid = next((i for i, value in enumerate(ref) if value >= p["vref_min_v"]), len(ref))
    engaged = any(supply >= .15 * target and drive >= .45 * supply
                  for supply, drive in zip(vdd[:first_valid], gate[:first_valid]))
    if final <= 0 or not p["iq_min_a"] <= final_iq <= p["iq_max_a"]:
        settled = None
    else:
        settled = _settling(t, ref, ramp, stop, final, p["settle_fraction"], window / 2)
    return {"startup_time": settled, "vref_final": final, "iq_final": final_iq,
            "startup_gate_fraction": gate_fraction, "startup_engaged": int(engaged)}


_MEASURE = {"ldo_line": _ldo_dc, "ldo_load": _ldo_dc, "ldo_dropout": _ldo_dc, "ldo_psrr": _ldo_ac,
            "ldo_load_step": _ldo_step, "vco_transfer": _vco_waveform, "bgr_temperature": _bgr_dc,
            "bgr_line": _bgr_dc, "bgr_startup": _bgr_ramp}


def evaluate_case(case, data, *, margins=None):
    """Compute measurements from one indexed sweep or a synthetic equivalent."""
    if case.test_id == "ldo_stability":
        return _ldo_stb(case, data, margins)
    return _MEASURE[case.test_id](case, data)


def _vco_tuning(cases, results):
    frequencies = [results[case.id]["values"].get("f_osc") for case in cases]
    if len(cases) < 11 or any(f is None for f in frequencies):
        return None
    slopes = [(f2 - f1) / (b.conditions["vctrl_v"] - a.conditions["vctrl_v"])
              for a, b, f1, f2 in zip(cases, cases[1:], frequencies, frequencies[1:])]
    monotonic = int(all(slope > 0 for slope in slopes))
    evidence = digest([results[case.id]["evidence_sha256"] for case in cases])
    for case, slope in zip(cases, [slopes[0], *slopes]):
        results[case.id]["values"].update(kvco=slope, monotonic=monotonic)
    return evidence


def evaluate_suite(cases, results, *, tuning_evidence_sha256=None):
    """Apply all frozen limits and retain the failed, missing and measured rows."""
    results = deepcopy(results)
    tuning = [case for case in cases if case.test_id == "vco_transfer"]
    for case in cases:
        results.setdefault(case.id, {"values": {}, "evidence_sha256": None, "error": "Missing case"})
    tuning_sha = _vco_tuning(tuning, results) if tuning else None
    if tuning_sha is not None and tuning_evidence_sha256 is not None:
        tuning_sha = _sha(tuning_evidence_sha256)
    metrics = []
    for case in cases:
        result = results[case.id]
        for check in case.checks:
            name, limits = check["id"], check["limits"]
            value = result["values"].get(check["selector"])
            evidence = tuning_sha if case.test_id == "vco_transfer" and name in {"kvco", "monotonic"} else result["evidence_sha256"]
            if value is None or not math.isfinite(value):
                value, status = None, "invalid"
            else:
                passed, _ = measure_limit(value, limits)
                status = "passed" if passed else "failed"
            metrics.append({"test_id": case.test_id, "point": case.point, "metric_id": name, "value": value,
                            "unit": check["unit"], "status": status, "evidence_sha256": evidence})
    return metrics


def _indexed_file(raw, rows, labels, kinds):
    matches = [file for label, kind, file in rows if label in labels and kind in kinds]
    if len(matches) != 1 or not _INSTANCE.fullmatch(matches[0]) or matches[0] in {".", ".."}:
        raise ValueError("Expected one safe PSF file for the named baseline analysis")
    return raw / matches[0]


def _index_sources(raw, analysis):
    from .post_sim import _indexed_stb_margin, _read_psf_index

    name = analysis.lower()
    index = raw / "logFile"
    if index.is_symlink():
        raise ValueError("PSF index must be a private evidence file")
    rows = _read_psf_index(index)
    primary = _indexed_file(raw, rows, {"baseline", f"baseline-{name}"}, {name})
    margin = _indexed_stb_margin(primary, rows, "baseline") if analysis == "STB" else None
    return index, primary, margin


def read_indexed_case(settings, raw, case, parsed_dir):
    """Use the shared bounded ASCII reader and the exact named analysis index."""
    from .post_sim import read_psf_point

    index, primary, margin = _index_sources(raw, case.analysis)
    if primary.is_symlink() or (margin is not None and margin.is_symlink()):
        raise ValueError("PSF result must be a private evidence file")
    data = read_psf_point(settings, primary, parsed_dir / "samples.json")
    extra = read_psf_point(settings, margin, parsed_dir / "margins.json") if margin else None
    return data, extra, [item for item in (index, primary, margin) if item is not None]


def _settings_native_inputs(settings, profile, config):
    """Bind the v1.2 Spectre declaration (launcher, observed build, and model closure)."""
    from .pdk_registry import config_digest, get_pdk_config

    pdk, stack = profile["pdk_id"], profile["stack"]
    registered = get_pdk_config(pdk)
    config_sha = config_digest({key: value for key, value in config.items() if key != "config_sha256"})
    if (config_sha != registered["config_sha256"] or profile["config_sha256"] != config_sha
            or config.get("config_sha256", config_sha) != config_sha or stack not in registered["supported_stacks"]):
        raise ValueError("Spectre profile differs from the installed PDK configuration")
    spectre = registered["spectre"]
    if (profile["model_file"] != spectre["model_file"] or profile["section"] != spectre["default_section"]
            or profile["section"] not in spectre["sections"]):
        raise ValueError("Spectre entry or model section differs from the registered PDK")
    site = getattr(settings, "native_spectre_admissions", {}).get(f"{pdk}/{stack}")
    if not site:
        raise ValueError("No configured native Spectre admission for this PDK and stack")
    if (profile["admission_sha256"] != site.get("admission_sha256", digest(site))
            or ("config_sha256" in site and site["config_sha256"] != config_sha)):
        raise ValueError("Spectre admission fingerprint differs from the configured site")
    if profile["launcher"] != site.get("launcher") or profile["tool_build"] != site.get("build"):
        raise ValueError("Spectre launcher or build differs from the configured site")
    from .settings import configured_readonly_prefixes
    ro_prefixes = configured_readonly_prefixes(settings)
    if profile["models"] != site.get("models") or any(
        not any(PurePosixPath(path).is_relative_to(prefix) for prefix in ro_prefixes)
        for path in profile["models"]
    ):
        raise ValueError("Spectre model closure differs from the configured site")
    # This registry pins model hashes, without file sizes or canonical alias
    # targets. The shared v1.2 runner verifies those hashes before invocation.
    return {"models": dict(profile["models"]), "input_pins": [], "input_targets": {}}


def _native_profile(ctx, bundle, profile, site_config=None):
    from .pdk_registry import config_digest, get_pdk_config
    from .settings import configured_readonly_prefixes

    _profile_matches(bundle, profile)
    if ctx.settings.ssh_alias != profile["host_alias"]:
        raise ValueError("Spectre admission applies to a different execution host")
    for field in ("config_sha256", "admission_sha256", "cdf_sha256"):
        _sha(profile[field])
    if not isinstance(profile["approved_by"], str) or not profile["approved_by"].strip():
        raise ValueError("Native admission needs the approving actor")
    if not re.fullmatch(r"\d+(?:\.\d+){2,}\w*", profile["tool_build"]):
        raise ValueError("Spectre admission needs a pinned build")
    _site_path(profile["launcher"])
    models = profile["models"]
    if profile["model_file"] not in models:
        raise ValueError("The Spectre entry must be in the admitted model closure")
    for path, checksum in models.items():
        _site_path(path)
        _sha(checksum)

    if site_config is None:
        site_config = get_pdk_config(profile["pdk_id"])
    if "site_admission" not in site_config:
        return _settings_native_inputs(ctx.settings, profile, site_config)
    declaration = {key: value for key, value in site_config.items() if key not in {"config_sha256", "site_admission"}}
    admission = site_config.get("site_admission", {})
    admission_fields = {key: value for key, value in admission.items() if key != "admission_sha256"}
    config_sha = config_digest({**declaration, "site_admission": admission})
    host = getattr(ctx.settings, "onboarding_host_profile", None) or ctx.settings.ssh_alias
    if (config_sha != profile["config_sha256"] or site_config.get("config_sha256", config_sha) != config_sha
            or config_digest(admission_fields) != profile["admission_sha256"]
            or admission.get("admission_sha256") != profile["admission_sha256"]
            or admission.get("declaration_sha256") != config_digest(declaration)
            or admission.get("schema_version") != 1
            or admission.get("scope") not in {"spectre_baseline", "analog_pv"}
            or admission.get("host_profile") != host or admission.get("stack") != profile["stack"]
            or declaration.get("pdk_id") != profile["pdk_id"]):
        raise ValueError("Spectre profile does not match the committed T1 site admission")
    spectre = declaration["spectre"]
    if (spectre["model_file"] != profile["model_file"] or spectre["default_section"] != profile["section"]
            or profile["section"] not in spectre["sections"]):
        raise ValueError("Spectre entry or model section differs from the T1 site declaration")

    model_roles = {"spectre_model_entry", "spectre_model_include"}
    active_roles = model_roles | {f"spectre.model:{profile['section']}"}
    launcher_roles = {"tool.spectre", "spectre_launcher"}
    tool_roles = launcher_roles | {"tool.spectre.dependency", "spectre_bin"}
    inputs = admission["inputs"]
    admitted_models = {row["resolved_path"]: row["sha256"] for row in inputs
                       if row["role"] in model_roles or row["role"].startswith("spectre.model:")}
    model_pins = [row for row in inputs if row["role"] in active_roles]
    active_models = {row["resolved_path"]: row["sha256"] for row in model_pins}
    aliases = profile.get("model_targets", {})
    model_targets = {path: _site_path(aliases.get(path, path)) for path in models}
    if any(admitted_models.get(model_targets[path]) != checksum for path, checksum in models.items()):
        raise ValueError("Spectre model closure differs from the T1 site admission")
    selected = {path: checksum for path, checksum in models.items() if model_targets[path] in active_models}
    if (profile["model_file"] not in selected
            or {model_targets[path]: checksum for path, checksum in selected.items()} != active_models):
        raise ValueError("Spectre model closure differs from the T1 site admission")

    tool_inputs = [row for row in inputs if row["role"] in tool_roles]
    tool_digests = {row["resolved_path"]: row["sha256"] for row in tool_inputs}
    tool_targets = {}
    declared_pins = list(profile.get("tool_pins", {}).get("spectre", ()))
    if "launcher_target" in profile:
        declared_pins.append({"path": profile["launcher"], "target": profile["launcher_target"],
                              "sha256": profile["launcher_sha256"]})
    for pin in declared_pins:
        target = _site_path(pin["target"])
        if tool_digests.get(target) != _sha(pin["sha256"]):
            raise ValueError("Spectre tool alias differs from the T1 site admission")
        path = _site_path(pin["path"])
        if path in tool_targets and tool_targets[path] != target:
            raise ValueError("Spectre tool alias has two admitted targets")
        tool_targets[path] = target
    launcher = tool_targets.get(profile["launcher"], profile["launcher"])
    if not any(row["role"] in launcher_roles and row["resolved_path"] == launcher for row in tool_inputs):
        raise ValueError("Spectre launcher differs from the T1 site admission")
    pins = tool_inputs + model_pins
    for row in pins:
        _site_path(row["resolved_path"])
        _sha(row["sha256"])
        if type(row["bytes"]) is not int or row["bytes"] < (1 if row["role"] in launcher_roles else 0):
            raise ValueError("Spectre input fingerprint has an invalid byte count")
    model_targets = {path: model_targets[path] for path in selected}
    targets = {**model_targets, **tool_targets}
    spec = {"models": selected, "input_pins": pins,
            "input_targets": {path: target for path, target in targets.items() if path != target}}
    if "machine_sha256" in profile:
        roots = {_site_path(root) for root in profile.get("model_roots", ())}
        roots.update(str(PurePosixPath(path).parent) for path in models.keys() | admitted_models.keys())
        spec.update(machine_sha256=_sha(profile["machine_sha256"]),
                    model_targets={**{path: path for path in active_models}, **model_targets},
                    model_roots=sorted(roots),
                    required_model_paths=[profile["model_file"]])
        tool_targets = {**{path: path for path in tool_digests}, **tool_targets}
        spec["tool_pins"] = [{"path": path, "target": target, "sha256": tool_digests[target]}
                             for path, target in sorted(tool_targets.items())]
    elif any(
        not any(PurePosixPath(path).is_relative_to(prefix) for prefix in configured_readonly_prefixes(ctx.settings))
        for path in (*selected, *active_models)
    ):
        raise ValueError("Spectre legacy model closure must belong to a configured read-only PDK root")
    return spec


def _native_sources(deck, profile, native_inputs):
    from .post_sim import _SPECTRE_POINT_RUNNER

    spec = {
        **native_inputs,
        "config_sha256": profile["config_sha256"], "admission_sha256": profile["admission_sha256"],
        "profile_sha256": digest(profile), "input_drift_file": _INPUT_DRIFT_FILE,
        "input_drift_exit_code": _INPUT_DRIFT_EXIT,
        "spectre": [profile["launcher"], "+mt=1", "+lqtimeout", "60",
                    "-format", "psfascii", "-raw", "baseline.raw", "+log", "spectre.log", "baseline.scs"],
    }
    runner = _SPECTRE_INPUT_GUARD + "\ntry:\n" + indent(_SPECTRE_POINT_RUNNER, "    ") + _T1_PREFLIGHT_EXIT
    return {"baseline.scs": deck, "spectre-point.json": _encode(spec), "spectre-point.py": runner}


def _native_terminal(state):
    return (state.get("state") == "completed" and state.get("returncode") == 0
            and state.get("termination_verified") is True and not state.get("collection_error")
            and state.get("surviving_pids") == [])


def _small_file(ctx, path, limit=8 * 1024 * 1024):
    from .native_contracts import open_owned

    with open_owned(ctx.work_dir, path.relative_to(ctx.work_dir).as_posix()) as (stream, size):
        if not 1 <= size <= limit:
            raise ValueError(f"Native evidence outside the read budget: {path.name}")
        data = stream.read(size + 1)
        if len(data) != size:
            raise ValueError(f"Native evidence changed while reading {path.name}")
        return data


def _json_file(ctx, path):
    return json.loads(_small_file(ctx, path))


def _model_logged(log, entry, input_targets):
    names = {entry, input_targets.get(entry, entry)}
    return any(name.rstrip() in names for name in re.findall(r"(?m)^Reading file:[ \t]+(/[^\r\n]+)", log))


def _failed_native_case(ctx, job_dir, state):
    from .native_contracts import artifact_ref

    phase, code = state.get("state"), state.get("returncode")
    verified = state.get("termination_verified") is True and not state.get("surviving_pids")
    status = "unknown"
    if verified:
        if phase in {"not_run", "cancelled", "unknown"}:
            status = phase
        elif phase == "completed" and code == 0:
            status = "succeeded"
        else:
            status = "failed"
    failure = {"values": {}, "evidence_sha256": None, "returncode": code, "termination_verified": verified,
               "artifacts": [], "artifact_errors": {}}
    paths = {"state.json": "native_terminal", "evidence/run/spectre.log": "spectre_log",
             "evidence/stdout.log": "native_stdout"}
    error = state.get("error") or state.get("collection_error")
    marker = f"evidence/run/{_INPUT_DRIFT_FILE}"
    if status == "failed" and code == _INPUT_DRIFT_EXIT and (job_dir / marker).is_file():
        try:
            drift = _json_file(ctx, job_dir / marker)
            if drift.get("reason") == "input_drift" and isinstance(drift.get("error"), str):
                status, error = "not_run", drift["error"]
                failure["reason"] = "input_drift"
                paths[marker] = "spectre_preflight"
        except (AttributeError, OSError, TypeError, ValueError) as exc:
            failure["artifact_errors"][marker] = str(exc)
    if not error:
        error = f"Spectre execution {status}" + (f" (exit code {code})" if type(code) is int else "")
    for path, kind in paths.items():
        if (job_dir / path).is_file():
            try:
                failure["artifacts"].append(artifact_ref(ctx, job_dir / path, kind))
            except (OSError, ValueError) as exc:
                failure["artifact_errors"][path] = str(exc)
    return {**failure, "execution_status": status, "error": error}


def _inspect_native_case(ctx, job_dir, bundle, case, profile, native_inputs):
    from .eda import _NATIVE_ADMISSION, _NATIVE_ERROR
    from .execution_backend import remote_root
    from .native_contracts import artifact_ref

    request_p, state_p, cleanup_p = (job_dir / name for name in ("request.json", "state.json", "native-cleanup.json"))
    remote_state_p = job_dir / "evidence/state.json"
    state = _json_file(ctx, state_p)
    if not _native_terminal(state):
        return _failed_native_case(ctx, job_dir, state)
    request = _json_file(ctx, request_p)
    remote_state = _json_file(ctx, remote_state_p)
    if not _native_terminal(remote_state):
        raise ValueError("Spectre has no verified terminal state")
    base = remote_root(ctx.settings.remote_root)
    owned_remote = f"{base}/{ctx.run_id}/{ctx.job_id}/{job_dir.name}"
    if (request.get("run_id") != ctx.run_id or request.get("job_id") != ctx.job_id
            or any(row.get("remote_dir") != owned_remote for row in (request, state, remote_state))):
        raise ValueError("Native job does not belong to this seed validation")
    timeout = request.get("timeout_seconds")
    if type(timeout) is not int or not 1 <= timeout <= 21600:
        raise ValueError("Native Spectre timeout is missing or invalid")
    expected = ["/usr/bin/python3", "native_admission.py", "outer", base + "/native-heavy.lock",
                "edastack-native-" + job_dir.name, str(timeout + 20), *_SPECTRE_ENTRY]
    if any(row.get("command") != expected for row in (request, state, remote_state)):
        raise ValueError("Native job did not execute the expected Spectre command")
    cleanup = _json_file(ctx, cleanup_p)
    if cleanup.get("released") is not True or not cleanup.get("group", "").endswith(f"/edastack-native-{job_dir.name}.scope"):
        raise ValueError("Native resource scope teardown was not verified")
    deck = render_netlist(bundle, case, profile)
    sources = {**_native_sources(deck, profile, native_inputs), "native_admission.py": _NATIVE_ADMISSION}
    deck_p = job_dir / "run/baseline.scs"
    spec_p = job_dir / "run/spectre-point.json"
    resource_p = job_dir / "evidence/run/native-resource.json"
    resource = _json_file(ctx, resource_p)
    if (resource.get("cgroup"), resource.get("inode")) != (cleanup.get("group"), cleanup.get("inode")):
        raise ValueError("The native resource receipt and cleanup identity disagree")
    for name, text in sources.items():
        source = job_dir / "run" / name
        checksum = hashlib.sha256(text.encode()).hexdigest()
        if (_small_file(ctx, source).decode() != text or request.get("source_hashes", {}).get(name) != checksum):
            raise ValueError(f"Native {name} drifted from the authored source or admission")
    log_p = job_dir / "evidence/run/spectre.log"
    log = _small_file(ctx, log_p).decode(errors="replace")
    zero_errors = re.search(r"(?im)^\s*spectre completes with 0 errors\b", log)
    actual_build = re.search(rf"(?im)^\s*Version\s+{re.escape(profile['tool_build'])}(?![\d.])", log)
    if not zero_errors or not actual_build or _NATIVE_ERROR.search(log):
        raise ValueError("Native Spectre build or zero-error completion does not match the admission")
    if not _model_logged(log, profile["model_file"], native_inputs["input_targets"]):
        raise ValueError("Native log does not identify the admitted model entry")

    raw = job_dir / "evidence/run/baseline.raw"
    psf = [p for p in _index_sources(raw, case.analysis) if p is not None]
    evidence = [artifact_ref(ctx, path, "spectre_psf") for path in psf]
    data, margins, parsed_sources = read_indexed_case(ctx.settings, raw, case, job_dir)
    if psf != parsed_sources or evidence != [artifact_ref(ctx, path, "spectre_psf") for path in psf]:
        raise ValueError("Native PSF evidence drifted during measurement")
    artifacts = [
        artifact_ref(ctx, deck_p, "spectre_deck"), artifact_ref(ctx, spec_p, "spectre_admission"),
        artifact_ref(ctx, job_dir / "run/spectre-point.py", "spectre_runner"),
        artifact_ref(ctx, job_dir / "run/native_admission.py", "native_launcher"),
        artifact_ref(ctx, log_p, "spectre_log"), artifact_ref(ctx, request_p, "native_request"),
        artifact_ref(ctx, state_p, "native_terminal"), artifact_ref(ctx, remote_state_p, "native_supervisor"),
        artifact_ref(ctx, resource_p, "native_resource"), artifact_ref(ctx, cleanup_p, "native_cleanup"),
        *evidence,
    ]
    result = {"values": {}, "evidence_sha256": evidence[1]["sha256"], "artifacts": artifacts,
              "netlist_sha256": artifacts[0]["sha256"], "finished_at": _number(remote_state["finished_at"])}
    try:
        result["values"] = evaluate_case(case, data, margins=margins)
    except (IndexError, KeyError, TypeError, ValueError) as exc:
        result["error"] = str(exc)
    return result


def seal_receipt(ctx, bundle, profile, case_directories, *, site_config=None):
    """Re-measure native case directories and publish only a complete baseline."""
    native_inputs = _native_profile(ctx, bundle, profile, site_config)
    cases = build_cases(bundle)
    work = Path(ctx.work_dir)
    results = {}
    for case in cases:
        if case.id not in case_directories:
            continue
        job_dir = Path(case_directories[case.id])
        try:
            if job_dir.parent != work or not job_dir.name.startswith(case.id + "-"):
                raise ValueError("Case evidence directory is outside this seed validation")
            results[case.id] = _inspect_native_case(ctx, job_dir, bundle, case, profile, native_inputs)
        except (IndexError, KeyError, OSError, TimeoutExpired, TypeError, ValueError) as exc:
            results[case.id] = {"values": {}, "evidence_sha256": None, "error": str(exc)}
    tuning_ref = _tuning_artifact(ctx, cases, results)
    metrics = evaluate_suite(cases, results, tuning_evidence_sha256=tuning_ref["sha256"] if tuning_ref else None)
    passed = bool(metrics) and all(row["status"] == "passed" and row["evidence_sha256"] for row in metrics)
    report = {"verification_status": "passed" if passed else "failed",
              "case_directories": {key: str(value) for key, value in case_directories.items()},
              "cases": results, "achieved_metrics": metrics, "receipt": None, "verified_bundle": None}
    if passed:
        _publish_receipt(ctx, bundle, profile, report, tuning_ref)
    atomic_json(work / "seed-validation.json", report)
    return report


def _tuning_artifact(ctx, cases, results):
    from .native_contracts import artifact_ref

    transfer = [case for case in cases if case.test_id == "vco_transfer"]
    if not transfer or any("f_osc" not in results.get(case.id, {}).get("values", {}) for case in transfer):
        return None
    pairs = [{"vctrl_v": case.conditions["vctrl_v"], "f_osc": results[case.id]["values"]["f_osc"],
              "evidence_sha256": results[case.id]["evidence_sha256"]} for case in transfer]
    path = Path(ctx.work_dir) / f"tuning-evidence-{digest(pairs)}.json"
    atomic_json(path, pairs)
    return artifact_ref(ctx, path, "vco_tuning_evidence")


def _publish_receipt(ctx, bundle, profile, report, tuning_ref):
    from .native_contracts import artifact_ref

    verified = deepcopy(bundle)
    skeleton, snapshot = verified["skeleton"], verified["snapshots"][0]
    snapshot["achieved_metrics"] = sorted(report["achieved_metrics"], key=_encode)
    provenance = snapshot["provenance"]
    observed_at = datetime.fromtimestamp(max(result["finished_at"] for result in report["cases"].values()), timezone.utc)
    provenance.update(config_sha256=profile["config_sha256"], admission_sha256=profile["admission_sha256"],
                      run_id=ctx.run_id, tool_build=profile["tool_build"], approved_by=profile["approved_by"],
                      observed_at=observed_at.isoformat(timespec="seconds"), model_section=profile["section"])
    snapshot.update(verification_tier="verified", verification_scope="electrical_baseline")
    snapshot["id"] = snapshot_id(snapshot)
    testbench_sha = digest({key: result["netlist_sha256"] for key, result in report["cases"].items()})
    profile_sha = digest(profile)
    profile_path = Path(ctx.work_dir) / f"seed-profile-{profile_sha}.json"
    atomic_json(profile_path, profile)
    receipt = {
        "schema_version": 1, "kind": "topology_electrical_baseline",
        "source_kind": "native_seed_validation",
        "verification_scope": "electrical_baseline", "verification_status": "passed",
        "execution_status": "succeeded", "termination_verified": True, "evidence_level": "native", "exit_code": 0,
        **{key: provenance[key] for key in ("source_sha256", "config_sha256", "admission_sha256", "contract_sha256",
                                             "run_id", "tool_build", "approved_by", "observed_at")},
        "snapshot_id": snapshot["id"], "skeleton_id": skeleton["id"],
        "graph_sha256": digest({key: skeleton[key] for key in ("pins", "nets", "devices", "groups")}),
        "snapshot_sha256": digest(snapshot_declaration(snapshot)),
        "tb_sha256": testbench_sha, "profile_sha256": profile_sha, "model_section": profile["section"],
        "test_results": {row["test_id"]: "passed" for row in snapshot["achieved_metrics"]},
        "sweep_coverage": {test["id"]: digest(test["sweep"]) for test in skeleton["contract"]["tests"]
                           if test["analysis"] == "DC" and test["sweep"].get("values")},
        "achieved_metrics": snapshot["achieved_metrics"],
        "artifact_refs": [artifact_ref(ctx, profile_path, "seed_site_profile"),
                          *(ref for result in report["cases"].values() for ref in result["artifacts"])],
    }
    if tuning_ref is not None:
        receipt["artifact_refs"].append(tuning_ref)
    receipt["receipt_sha256"] = digest(receipt)
    path = Path(ctx.work_dir) / f"seed-receipt-{receipt['receipt_sha256']}.json"
    atomic_json(path, receipt)
    private_ref = artifact_ref(ctx, path, "topology_receipt")

    # The shipped seed carries the T2 release receipt and public digests. The
    # native receipt and its full artifact paths stay under the run directory.
    summary = [{"sha256": checksum} for checksum in
               sorted({row["evidence_sha256"] for row in snapshot["achieved_metrics"]})]
    release = {key: value for key, value in receipt.items() if key not in {"artifact_refs", "receipt_sha256"}}
    release.update(source_kind="release", native_receipt_sha256=receipt["receipt_sha256"],
                   artifact_refs=summary + [{"sha256": private_ref["sha256"]}])
    release["receipt_sha256"] = digest(release)
    provenance.update(source_kind="release", receipt_sha256=release["receipt_sha256"],
                      tb_sha256=testbench_sha, artifact_refs=release["artifact_refs"])
    verified["receipt"] = release
    report.update(receipt={**receipt, "receipt_ref": private_ref}, verified_bundle=validate_bundle(verified))


def run_validation(ctx, bundle, profile, *, site_config=None, timeout=180, case_ids=None):
    """Run admitted Spectre cases serially through the owned native executor.

    By default the installed PDK and Settings.native_spectre_admissions bind the
    profile. A committed site admission can also supply its input pins and
    alias targets. A diagnostic subset retains evidence without sealing the suite.
    """
    from .eda import RemoteJob, run_with_native_limits

    native_inputs = _native_profile(ctx, bundle, profile, site_config)
    cases = build_cases(bundle)
    selected = set(case_ids) if case_ids is not None else {case.id for case in cases}
    if not selected or selected - {case.id for case in cases}:
        raise ValueError("Unknown or empty Spectre case selection")
    directories = {}
    for case in cases:
        if case.id not in selected:
            continue
        deck = render_netlist(bundle, case, profile)
        job = RemoteJob(ctx, case.id)
        directories[case.id] = job.local
        state = run_with_native_limits(
            job, _native_sources(deck, profile, native_inputs), list(_SPECTRE_ENTRY), timeout=timeout,
            collect=("run/spectre.log", "run/baseline.raw", f"run/{_INPUT_DRIFT_FILE}"),
        )
        if not state.get("termination_verified"):
            break
    return seal_receipt(ctx, bundle, profile, directories, site_config=site_config)
