"""Local reference topologies and human-approved promotion of native run evidence.

A topology's SHA-256 addresses its canonical JSON. Source receipts and approvals
are stored independently, so identical topology content can retain several origins.
"""
from __future__ import annotations

from collections import ChainMap
from contextlib import closing, contextmanager
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal, DecimalException
from fractions import Fraction
from functools import partial
import hashlib
from io import StringIO
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from types import SimpleNamespace
from typing import Literal, NamedTuple, NotRequired, TypedDict

from jsonschema import ValidationError

from .contracts import Observation, ToolDefinition
from .native_contracts import collected_artifact_root, measure_limit, open_owned, validate_limit
from .pdk_registry import load_pdk_registry, pdk_config_dir
from .pex_dspf import clean_lvs_report, require_lvs_report_producer
from .signoff_bundle import ARTIFACT_NAMES, comparison_rows
from .stage_contracts import validate_contract
from .state import digest, identifier

DEFAULT_SEED_DIR = Path(__file__).resolve().parents[1] / "configs" / "topologies"
_SCHEMA_VERSION = 2
_TEXT_LIMIT = 16 * 1024 * 1024
_CHECKPOINT_LIMIT = 64 * 1024 * 1024
_FLATTENED_DEVICE_LIMIT = 100_000
_FLATTENED_PARAMETER_LIMIT = 500_000
_SHA = re.compile(r"[0-9a-f]{64}")
_WORD = re.compile(r"[^\W_]+")
_PARAM_NAME = r"[A-Za-z_][\w.$:]*"
_ASSIGNMENT = re.compile(rf"\$?{_PARAM_NAME}\s*=(?!=)\s*")
_PARAM_REFERENCE = re.compile(r"(?<![\w.])[A-Za-z_][\w.$]*")
_QUOTED = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""
_EXPRESSION_WHITESPACE = re.compile(rf"{_QUOTED}|\s+")
_NETLIST_COMMENT = re.compile(
    rf"(?m:^[ \t]*\*(?!(?i:\.pininfo)(?:[ \t]|$))[^\r\n]*)|(?P<quoted>{_QUOTED})"
    rf"|(?P<block>/\*.*?(?:\*/|\Z))|//[^\n]*|;[^\n]*|(?<!\S)\$(?!{_PARAM_NAME}\s*=)[^\n]*",
    re.DOTALL,
)
_NUMBER = re.compile(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)([A-Za-z]*)")
_SCALE = {"": 0, "f": -15, "p": -12, "n": -9, "u": -6, "m": -3, "k": 3,
          "meg": 6, "g": 9, "t": 12}
_SPECTRE_SCALE = _SCALE | {"a": -18, "K": 3, "M": 6, "G": 9, "T": 12, "P": 15}
_MOS = {"nmos", "pmos", "mos"}
_MOS_PORTS = ("D", "G", "S", "B")
_CDL_MOS_PORTS_KNOWN: dict[str, dict[str, str]] = {}
_DEVICE_CLASSES = {
    "nch": "nmos", "nch_dnw": "nmos", "nmos": "nmos", "nfet": "nmos",
    "pch": "pmos", "pmos": "pmos", "pfet": "pmos",
    "res": "resistor", "resistor": "resistor", "cap": "capacitor", "capacitor": "capacitor",
    "ind": "inductor", "inductor": "inductor", "diode": "diode", "iprobe": "probe",
    "vsource": "voltage_source", "isource": "current_source",
    "vdc": "voltage_source", "vac": "voltage_source", "vpulse": "voltage_source",
    "vsin": "voltage_source", "idc": "current_source",
}
_CDL_PDK_LEAVES = {"mimcap_sin": "capacitor", "mimcap": "capacitor",
                   "rppoly": "resistor", "rppolyl": "resistor"}
_ANALYSES = {name.casefold(): name for name in ("DC", "AC", "STB", "Tran", "LVS", "PEX",
                                               "Post-Sim", "Connectivity")}
_PDK_ALIASES: dict[str, str] = {}
_DIRECTIONS = {"i": "input", "input": "input", "o": "output", "output": "output",
               "b": "inout", "inout": "inout", "inputoutput": "inout", "unknown": "unknown"}
_FAMILY_SEEDS = {
    "ota": "OTA_FC",
    "opamp": "OPAMP_2STG_MILLER",
    "comparator": "COMP_DTAIL",
    "bias": "BIAS_CONST_GM",
}
_V2_ANALYSES = _ANALYSES | {"erc": "ERC", "pss": "PSS"}
_VERIFICATION_SCOPES = ("structural", "electrical_baseline", "verified_stage_set", "full_flow_signoff")
_FLOW_STAGES = {"schematic", "pre_sim", "layout", "drc", "lvs", "pex", "post_sim"}
_NATIVE_ANALYSES = {"DC", "AC", "STB", "Tran", "PSS"}
_PHYSICAL_ANALYSES = {"LVS", "PEX", "Post-Sim"}
_REVIEW_FIELDS = {"approved_by", "reviewed_by", "reviewed_at", "notes", "rejection_reason"}


JSONValue = str | int | float | bool | None | list["JSONValue"] | dict[str, "JSONValue"]


class TopologyCheck(TypedDict):
    id: str
    selector: JSONValue
    unit: str | None
    limits: dict | None


class TopologyTest(TypedDict):
    id: str
    analysis: str
    required: bool
    tb_id: str | None
    stimuli: JSONValue
    sweep: JSONValue
    checks: list[TopologyCheck]


class TopologyContract(TypedDict):
    tests: list[TopologyTest]


class TopologyPin(TypedDict):
    id: str
    direction: str
    role: str
    net: str
    binding: str


class TopologyDevice(TypedDict):
    id: str
    role: str
    device_kind: str
    terminals: dict[str, str]
    terminal_order: NotRequired[list[str]]


class TopologyGroup(TypedDict):
    kind: str
    members: list[str]
    id: NotRequired[str]
    ratios: NotRequired[dict[str, str]]


class NormalizedDeviceSize(TypedDict, total=False):
    l_over_min_l: float | None
    w_over_l: float | None
    fingers: int | None
    ratio_group: str
    length_reference: str
    area: float
    area_m2: float
    resistance_ohm: float
    capacitance_f: float
    inductance_h: float


class TopologySkeleton(TypedDict):
    id: str
    name: str
    family: str
    description: str
    tags: list[str]
    pins: list[TopologyPin]
    nets: list[str]
    devices: list[TopologyDevice]
    groups: list[TopologyGroup]
    normalized_sizes: dict[str, NormalizedDeviceSize | dict[str, dict[str, float]]]
    contract: TopologyContract


class DeviceMaster(TypedDict):
    lib: str | None
    cell: str
    terminals: dict[str, str]


class ConcreteSize(TypedDict):
    w_m: float | None
    l_m: float | None
    fingers: int | None
    m: int | None


class AchievedMetric(TypedDict):
    test_id: str
    point: JSONValue
    metric_id: str
    value: float | None
    unit: str
    status: str
    evidence_sha256: str | None


class ProcessSnapshot(TypedDict):
    id: str
    skeleton_id: str
    pdk_id: str
    stack: str | None
    vdd_v: float | None
    device_masters: dict[str, DeviceMaster]
    concrete_w_l_fingers: dict[str, ConcreteSize]
    device_parameters: dict[str, dict]
    achieved_metrics: list[AchievedMetric]
    verification_tier: Literal["draft", "verified"]
    verification_scope: Literal["structural", "electrical_baseline", "verified_stage_set", "full_flow_signoff"]
    provenance: dict[str, JSONValue]


class TopologyBundleV2(TypedDict):
    schema_version: Literal[2]
    skeleton: TopologySkeleton
    snapshots: list[ProcessSnapshot]


class TopologyConflict(ValueError):
    """A stale or ambiguous catalog operation (HTTP 409)."""

    status_code = 409


def _label(value, field):
    if not isinstance(value, str) or not value.strip() or any(ord(char) < 32 for char in value):
        raise ValueError(f"{field} must be a non-empty string")
    return value.strip()


def _names(values, field):
    if not isinstance(values, (list, tuple, set, frozenset)):
        raise ValueError(f"{field} must be a collection of strings")
    return sorted({_label(value, field).casefold() for value in values})


def _pdk(value):
    value = _label(value, "PDK").casefold()
    return _PDK_ALIASES.get(value, value)


def _object(value, field):
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    return value


def _json(raw):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate JSON member")
        return result

    def reject_constant(value):
        raise ValueError(f"Non-finite JSON constant: {value}")

    value = json.loads(raw, object_pairs_hook=unique, parse_constant=reject_constant)
    return _object(value, "JSON document")


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _read_local(path):
    with Path(path).open("rb") as stream:
        data = stream.read(_TEXT_LIMIT + 1)
    if len(data) > _TEXT_LIMIT:
        raise ValueError(f"{path.name} exceeds the topology text byte budget")
    return data


def _checked_bytes(root, relative, *, expected=None, limit=_TEXT_LIMIT):
    """Hash and, for text artifacts, parse the same file bytes."""
    with open_owned(root, relative) as (stream, size):
        if expected is not None and size != expected.get("bytes", size):
            raise ValueError(f"Evidence byte count mismatch for {relative}")
        if limit is None:
            checksum = hashlib.file_digest(stream, "sha256").hexdigest()
            payload = None
        else:
            if size > limit:
                raise ValueError(f"Evidence exceeds the topology text byte budget for {relative}")
            payload = stream.read(size + 1)
            if len(payload) != size:
                raise ValueError(f"Evidence changed while reading {relative}")
            checksum = hashlib.sha256(payload).hexdigest()
        if expected is not None and checksum != expected["sha256"]:
            raise ValueError(f"Evidence SHA-256 mismatch for {relative}")
    return payload


def _direction(value):
    direction = _DIRECTIONS.get(_label(value, "pin direction").casefold())
    if direction is None:
        raise ValueError(f"Unknown pin direction {value!r}")
    return direction


def _pin(value):
    if isinstance(value, str):
        value = {"name": value}
    value = _object(value, "pin")
    name = _label(value.get("name"), "pin name")
    direction = _direction(value.get("direction", "unknown"))
    result = {"name": name, "net": _label(value.get("net", name), "pin net"),
              "direction": direction, "role": _label(value.get("role", direction), "pin role")}
    if value.get("binding") == "contract_only":
        result["binding"] = "contract_only"
    return result


def _device_class(master):
    cell = master.split("/")[-1].casefold()
    if cell.startswith(("nmos_", "nfet_", "nch_")):
        return "nmos"
    if cell.startswith(("pmos_", "pfet_", "pch_")):
        return "pmos"
    return _DEVICE_CLASSES.get(cell, "unknown")


def _size(value, *, spice):
    match = _NUMBER.fullmatch(str(value))
    if match is None:
        return None
    number, suffix = match.groups()
    exponent = (_SCALE if spice else _SPECTRE_SCALE).get(suffix.casefold() if spice else suffix)
    if exponent is None:
        return None
    try:
        number = Decimal(number).scaleb(exponent)
    except DecimalException:
        return None
    return number if number > 0 else None


def _parameters(value):
    result = {}
    for key, item in _object(value, "parameters").items():
        key = _label(key, "parameter name")
        if type(item) not in (str, float, int, bool) or (isinstance(item, str) and not item.strip()):
            raise ValueError(f"Parameter {key} must be a non-empty scalar")
        result[key] = item
    _encode(result)
    return result


def _device(value, *, spice=False):
    name = _label(value.get("name"), "device name")
    master = _label(value.get("master"), "device master")
    device_class = _label(value.get("class", _device_class(master)), "device class").casefold()
    parameters = _parameters(value.get("parameters", {}))
    terminals = {_label(port, "terminal"): _label(net, "terminal net")
                 for port, net in _object(value.get("terminals"), f"{name} terminals").items()}
    if not terminals or len({port.casefold() for port in terminals}) != len(terminals):
        raise ValueError(f"{name} requires unique, connected terminals")
    if device_class in _MOS:
        terminals = {port.upper(): net for port, net in terminals.items()}
        if not set(_MOS_PORTS) <= terminals.keys():
            raise ValueError(f"{name} MOS requires D, G, S and B terminals")
    sized = {key.casefold(): parameter for key, parameter in parameters.items()}
    width = _size(sized.get("w"), spice=spice)
    length = _size(sized.get("l"), spice=spice)
    ratios = {}
    if width is not None and length is not None:
        try:
            ratio = float(width / length)
        except DecimalException:
            ratio = 0
        if math.isfinite(ratio) and ratio > 0:
            ratios["w_over_l"] = ratio
    device = {"name": name, "master": master, "class": device_class,
              "role": _label(value.get("role", "unspecified"), "device role"),
              "terminals": terminals, "parameters": parameters, "sizing_ratios": ratios}
    if value.get("implementation") == "external_pdk":
        device["implementation"] = "external_pdk"
    return device


def _sheet(pins, devices, parameters, *, seed=False):
    if not pins or not devices:
        raise ValueError("A topology requires pins and devices")
    for rows, field in ((pins, "pin"), (devices, "device")):
        if len({item["name"].casefold() for item in rows}) != len(rows):
            raise ValueError(f"Duplicate {field} name")
    devices = sorted(devices, key=lambda item: item["name"])
    nets = {}
    for device in devices:
        for terminal, net in sorted(device["terminals"].items()):
            nets.setdefault(net, {"pins": [], "connections": []})["connections"].append(
                {"device": device["name"], "terminal": terminal}
            )
    for pin in pins:
        if pin["net"] not in nets:
            if seed and pin.get("binding") == "contract_only":
                continue
            raise ValueError(f"Pin {pin['name']} has no device connectivity")
        if pin.get("binding") == "contract_only":
            raise ValueError(f"Contract-only pin {pin['name']} unexpectedly has connectivity")
        nets[pin["net"]]["pins"].append(pin["name"])
    return {"pins": pins, "devices": devices, "nets": nets, "parameters": _parameters(parameters)}


def _contract(value):
    value = _object(value, "verification contract")
    checks = value.get("checks")
    if not isinstance(checks, list) or not checks:
        raise ValueError("A verification contract must declare checks")
    normalized = []
    for check in checks:
        check = dict(_object(check, "verification check"))
        check["id"] = _label(check.get("id"), "check id")
        analysis = _label(check.get("analysis"), "analysis")
        check["analysis"] = _ANALYSES.get(analysis.casefold(), analysis)
        check["description"] = _label(check.get("description"), "check description")
        normalized.append(check)
    if len({item["id"].casefold() for item in normalized}) != len(normalized):
        raise ValueError("Duplicate verification check ID")
    analyses = list(dict.fromkeys(check["analysis"] for check in normalized))
    if "required_analyses" in value and _names(value["required_analyses"], "analysis") != _names(analyses, "analysis"):
        raise ValueError("Required analyses must match the verification checks")
    result = {**value, "required_analyses": analyses, "checks": normalized}
    _encode(result)
    return result


def _classify(sheet):
    """Recognize only complete transistor patterns. Return observed role bindings."""
    devices = sheet["devices"]
    nmos = [d for d in devices if d["class"] == "nmos"]
    pmos = [d for d in devices if d["class"] == "pmos"]
    pins = {pin["net"] for pin in sheet["pins"]}

    def terminals(device):
        return tuple(device["terminals"][port] for port in _MOS_PORTS)

    if len(devices) == 2 and len(nmos) == len(pmos) == 1:
        out, inp, low, nbody = terminals(nmos[0])
        pout, pin, high, pbody = terminals(pmos[0])
        if ((out, inp, low, high) == (pout, pin, nbody, pbody)
                and len({out, inp, low, high}) == 4 and {out, inp, low, high} <= pins):
            return ("inverter", {inp: "input", out: "output", high: "power", low: "ground"},
                    {nmos[0]["name"]: "pull_down", pmos[0]["name"]: "pull_up"})

    if len(devices) == 5 and len(nmos) == 3 and len(pmos) == 2:
        for reference, load in (pmos, pmos[::-1]):
            diode, gate, high, body = terminals(reference)
            out, mirror, lhigh, lbody = terminals(load)
            if not diode == gate == mirror or not high == body == lhigh == lbody:
                continue
            by_drain = {d["terminals"]["D"]: d for d in nmos}
            if diode == out or not {diode, out} <= by_drain.keys() or len(by_drain) != 3:
                continue
            left, right = by_drain[diode], by_drain[out]
            tail = next(d for net, d in by_drain.items() if net not in {diode, out})
            _, pos, common, lbulk = terminals(left)
            _, neg, rcommon, rbulk = terminals(right)
            sink, bias, low, bulk = terminals(tail)
            roles = {pos: "noninverting_input", neg: "inverting_input", bias: "bias",
                     out: "output", high: "power", low: "ground"}
            if (common == rcommon == sink and low == bulk == lbulk == rbulk
                    and len({common, diode, *roles}) == 8 and roles.keys() <= pins):
                return ("ota_5t", roles, {left["name"]: "differential_pair", right["name"]: "differential_pair",
                                         reference["name"]: "mirror_reference", load["name"]: "mirror_output",
                                         tail["name"]: "tail_bias"})

    if len(devices) == 11 and len(nmos) == 5 and len(pmos) == 6:
        for tail in nmos:
            common, clock, low, bulk = terminals(tail)
            pair = [device for device in nmos if device["terminals"]["S"] == common]
            if low != bulk or len(pair) != 2:
                continue
            x, pos, _, xb = terminals(pair[0])
            y, neg, _, yb = terminals(pair[1])
            latch = [device for device in nmos if device["terminals"]["S"] in {x, y}]
            if len(latch) != 2 or set(d["name"] for d in [tail, *pair, *latch]) != set(d["name"] for d in nmos):
                continue
            out_a, gate_a, xsrc, ba = terminals(latch[0])
            out_b, gate_b, ysrc, bb = terminals(latch[1])
            if {xsrc, ysrc} != {x, y} or (gate_a, gate_b) != (out_b, out_a) or {xb, yb, ba, bb} != {low}:
                continue
            high = pmos[0]["terminals"]["S"]
            roles = {clock: "clock", low: "ground", high: "power", pos: "differential_input",
                     neg: "differential_input", out_a: "differential_output", out_b: "differential_output"}
            expected = {(out_a, out_b), (out_b, out_a), *((net, clock) for net in (out_a, out_b, x, y))}
            if (len(roles) == 7 and len({x, y, common, *roles}) == 10 and roles.keys() <= pins
                    and {(d["terminals"]["D"], d["terminals"]["G"]) for d in pmos} == expected
                    and all(d["terminals"]["S"] == d["terminals"]["B"] == high for d in pmos)):
                return ("strongarm", roles, {tail["name"]: "clocked_tail",
                                             **{d["name"]: "differential_pair" for d in pair},
                                             **{d["name"]: "regenerative_latch" for d in latch},
                                             **{d["name"]: ("reset" if d["terminals"]["G"] == clock else "regenerative_latch")
                                                for d in pmos}})
    return "unclassified", {}, {}


def _arguments(text, *, spice=False):
    """Read scalar or balanced expression values, preserving unresolved expressions."""
    result = {}
    remaining = text.strip()
    while remaining:
        match = _ASSIGNMENT.match(remaining)
        if not match:
            raise ValueError(f"Malformed parameter near {remaining[:80]!r}")
        key = match.group().split("=")[0].strip()
        if spice:
            key = key.removeprefix("$").casefold()
        value = remaining[match.end():]
        if not value or _ASSIGNMENT.match(value):
            raise ValueError(f"Parameter {key} has no value")
        stack = []
        quote = None
        escaped = False
        end = len(value)
        for index, char in enumerate(value):
            if quote:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == quote:
                    quote = None
            elif char in "\"'":
                quote = char
            elif char in "({[":
                stack.append({"(": ")", "{": "}", "[": "]"}[char])
            elif char in ")}]":
                if not stack or stack.pop() != char:
                    raise ValueError(f"Unbalanced expression for parameter {key}")
            elif not stack and index and value[index - 1].isspace() and _ASSIGNMENT.match(value, index):
                end = index
                break
            elif (not stack and char == "=" and value[index - 1:index] not in {"=", "!", "<", ">"}
                  and value[index + 1:index + 2] != "="):
                raise ValueError(f"Unexpected assignment in value for parameter {key}")
        if quote or stack:
            raise ValueError(f"Unterminated expression for parameter {key}")
        if key in result:
            raise ValueError(f"Duplicate parameter {key}")
        result[key] = _EXPRESSION_WHITESPACE.sub(
            lambda token: " " if token[0].isspace() else token[0], value[:end].rstrip()
        )
        remaining = value[end:].strip()
    return result


def _logical_lines(text):
    def uncomment(match):
        if match["quoted"]:
            return match[0]
        if match["block"]:
            if not match[0].endswith("*/"):
                raise ValueError("Unterminated Spectre block comment")
            left = text[match.start() - 1:match.start()]
            right = text[match.end():match.end() + 1]
            # Preserve token boundaries when a comment separates a value and the next field.
            if not (re.fullmatch(r"""[\w.$:)\]}'"]""", left) and re.fullmatch(r"[\w.$:]", right)):
                return ""
        return " "

    row = ""
    continued = False
    for line in StringIO(_NETLIST_COMMENT.sub(uncomment, text), newline=None):
        line = line.strip()
        if not line:
            continue
        if line.startswith("+") or continued:
            if not row:
                raise ValueError("Netlist continuation has no leading statement")
            row += " " + (line if continued else line[1:].lstrip())
        else:
            if row:
                yield row
            row = line
        continued = row.endswith("\\")
        if continued:
            row = row[:-1].rstrip()
    if continued:
        raise ValueError("Unterminated netlist continuation")
    if row:
        yield row


def _header(text, *, spice=False):
    assignment = re.search(rf"(?<!\S)\$?{_PARAM_NAME}\s*=(?!=)", text)
    head = text[:assignment.start()].strip() if assignment else text
    parameters = _arguments(text[assignment.start():], spice=spice) if assignment else {}
    return [part for part in head.split() if part.casefold() != "params:"], parameters


def _subckt_key(name, spice):
    return (spice, name.casefold() if spice else name)


def _referenced_parameters(declared, cells, *, spice):
    def names(values):
        refs = {name for value in values if isinstance(value, str) for name in _PARAM_REFERENCE.findall(value)}
        return {name.casefold() for name in refs} if spice else refs

    required = set()
    for cell in cells:
        local = cell["parameters"]
        required.update(names(local.values()) - local.keys())
        for device in cell["devices"]:
            required.update(names(device["parameters"].values()) - local.keys())
    captured = {}
    while keys := (required & declared.keys()) - captured.keys():
        captured.update({key: declared[key] for key in keys})
        required.update(names(declared[key] for key in keys))
    return captured


def _netlist(text, selected, *, pdk=None, source_metadata=None):
    """Parse a DUT and reachable local subcircuits. Testbench statements stay outside the DUT."""
    definitions = {}
    global_nets = set()
    global_parameters = {True: {}, False: {}}
    models = {}
    current = None
    for row in _logical_lines(text):
        directive, *rest = row.split(maxsplit=1)
        tail = rest[0] if rest else ""
        directive = directive.casefold()
        if directive in (".subckt", "subckt"):
            if current is not None:
                raise ValueError("Nested or unterminated subcircuit")
            insensitive = directive == ".subckt"
            parens = re.fullmatch(r"(\S+)\s+\(([^()]*)\)\s*(.*)", tail)
            names, parameters = _header(" ".join(parens.groups()) if parens else tail, spice=insensitive)
            if len(names) < 2:
                raise ValueError("Subcircuit requires a name and ordered pins")
            name, *pins = names
            if any(re.search(r"[()=]", pin) for pin in pins):
                raise ValueError("Malformed subcircuit pin list")
            key = _subckt_key(name, insensitive)
            if key in definitions:
                raise ValueError(f"Duplicate subcircuit {name}")
            current = {"name": name, "pins": pins, "spice": insensitive, "parameters": parameters,
                       "models": {}, "rows": []}
            definitions[key] = current
        elif directive in (".ends", "ends"):
            if current is None or (tail and _subckt_key(tail, current["spice"]) !=
                                   _subckt_key(current["name"], current["spice"])):
                raise ValueError("Mismatched subcircuit terminator")
            current = None
        elif directive in (".global", "global"):
            global_nets.update(tail.split())
        elif current is None and directive in (".param", "parameters"):
            insensitive = directive == ".param"
            global_parameters[insensitive].update(_arguments(tail, spice=insensitive))
        elif directive in (".model", "model"):
            model = tail.split()
            if len(model) < 2:
                raise ValueError("Model declaration lacks a name or type")
            mos_type = re.search(r"\btype\s*=\s*([np])\b", tail, re.IGNORECASE)
            model_type = model[1].split("(")[0].casefold()
            kind = _device_class(mos_type[1].casefold() + "mos" if mos_type else model_type)
            scope = models if current is None else current["models"]
            model_key = _subckt_key(model[0], directive == ".model")
            if model_key in scope:
                raise ValueError(f"Duplicate model declaration {model[0]!r}")
            scope[model_key] = kind
        elif current is not None:
            current["rows"].append(row)
    if current is not None:
        raise ValueError(f"Subcircuit {current['name']} is missing its terminator")
    if not definitions:
        raise ValueError("Netlist requires a complete .SUBCKT or subckt definition")
    if selected is None:
        candidates = [key for key, value in definitions.items()
                      if not (value["spice"] and not value["rows"] and key[1] in _CDL_PDK_LEAVES)]
        if len(candidates) > 1:
            raise ValueError("Specify the DUT subcircuit for a netlist with multiple definitions")
    else:
        candidates = [key for key in definitions if key == _subckt_key(selected, key[0])]
    if not candidates:
        raise ValueError(f"DUT subcircuit {selected!r} is absent")
    if len(candidates) != 1:
        raise ValueError(f"DUT subcircuit {selected!r} is ambiguous across netlist dialects")
    target = candidates[0]
    visited = {}
    pending = set()

    def parse(key):
        if key in pending:
            raise ValueError("Recursive subcircuit instantiation")
        if key in visited:
            return
        pending.add(key)
        definition = definitions[key]
        insensitive = definition["spice"]
        pininfo = {}
        pins = [_pin(name) for name in definition["pins"]]
        net_names = {pin["name"].casefold(): pin["net"] for pin in pins}
        parameters = dict(definition["parameters"])
        scoped_models = models | definition["models"]
        devices = []
        for row in definition["rows"]:
            command, *rest = row.split(maxsplit=1)
            tail = rest[0] if rest else ""
            command = command.casefold()
            if command in ("*.pininfo", ".pininfo"):
                for field in tail.split():
                    pin, sep, direction = field.rpartition(":")
                    if not sep or pin.casefold() not in net_names or pin.casefold() in pininfo:
                        raise ValueError("Invalid or duplicate CDL PININFO declaration")
                    pininfo[pin.casefold()] = _direction(direction)
                continue
            if command in (".param", "parameters"):
                parameters.update(_arguments(tail, spice=insensitive))
                continue
            device = _netlist_device(row, definitions, scoped_models, spice=insensitive, pdk=pdk)
            if device["class"] == "subcircuit":
                parse(_subckt_key(device["master"], insensitive))
            if insensitive:
                device["terminals"] = {port: net_names.setdefault(net.casefold(), net)
                                       for port, net in device["terminals"].items()}
            devices.append(device)
        for pin in pins:
            if pin["name"].casefold() in pininfo:
                pin.update(direction=pininfo[pin["name"].casefold()], role=pininfo[pin["name"].casefold()])
        visited[key] = _sheet(pins, devices, parameters)
        pending.remove(key)

    parse(target)
    sheet = visited.pop(target)
    if visited:
        sheet["subcircuits"] = {definitions[key]["name"]: value for key, value in visited.items()}
    connected = {name for cell in (sheet, *visited.values()) for name in cell["nets"]}
    insensitive = definitions[target]["spice"]
    referenced = _referenced_parameters(global_parameters[insensitive], (sheet, *visited.values()), spice=insensitive)
    if referenced:
        sheet["global_parameters"] = referenced
    if insensitive:
        global_nets = {item.casefold() for item in global_nets}
    sheet["global_nets"] = sorted(net for net in connected
                                 if net == "0" or (net.casefold() if insensitive else net) in global_nets)
    if source_metadata is not None:
        source_metadata["spice"] = insensitive
    return definitions[target]["name"], sheet


def _netlist_device(row, definitions, models, *, spice, pdk):
    if spice:
        head, parameters = _header(row, spice=True)
        if not head:
            raise ValueError("CDL/SPICE device is missing an instance name")
        name, *fields = head
        kind = name[0].casefold()
        if kind == "x" and len(fields) > 1:
            *nodes, master = fields
            if nodes[-1] == "/":
                nodes.pop()
        elif kind == "m" and len(fields) == 5:
            *nodes, master = fields
        elif kind == "d" and len(fields) == 3:
            *nodes, master = fields
        elif kind in "rclvi" and len(fields) >= 2:
            nodes, value = fields[:2], fields[2:]
            master = {"r": "resistor", "c": "capacitor", "l": "inductor",
                      "v": "vsource", "i": "isource"}[kind]
            if kind in "rcl" and value and re.fullmatch(r"[A-Za-z_][\w.$-]*", value[0]):
                master = value.pop(0)
            if value:
                parameters["value"] = " ".join(value)
            elif master in {"resistor", "capacitor", "inductor", "vsource", "isource"} and not (
                    parameters.keys() & {kind if kind in "rcl" else "dc", "value"}):
                raise ValueError(f"Missing value for {name}")
        else:
            raise ValueError(f"Unsupported or incomplete CDL/SPICE device: {row[:100]}")
        subckt = definitions.get(_subckt_key(master, True)) if kind == "x" else None
        device_class = {"m": "mos", "d": "diode", "r": "resistor", "c": "capacitor", "l": "inductor",
                        "v": "voltage_source", "i": "current_source", "x": "subcircuit"}[kind]
        if kind == "m":
            known = models.get(_subckt_key(master, True), _device_class(master))
            device_class = known if known in _MOS else "mos"
        if kind == "x" and subckt is None:
            device_class = _CDL_MOS_PORTS_KNOWN.get(pdk, {}).get(master.casefold())
            if not device_class:
                raise ValueError(f"Missing subcircuit {master!r} for {name}")
    else:
        match = re.fullmatch(r"(\S+)\s+\(\s*([^()]*)\)\s+(\S+)(?:\s+(.*))?", row)
        if match:
            name, nodes, master, tail = match.groups()
            nodes = nodes.split()
            parameters = _arguments(tail or "")
        else:
            head, parameters = _header(row)
            if len(head) < 3 or any(re.search(r"[()=]", token) for token in head):
                raise ValueError(f"Unsupported or incomplete Spectre device: {row[:100]}")
            name, *nodes, master = head
        key = _subckt_key(master, False)
        subckt = definitions.get(key)
        device_class = models.get(key, _device_class(master))
    implementation = None
    if subckt is not None:
        master, ports = subckt["name"], subckt["pins"]
        leaf_class = _CDL_PDK_LEAVES.get(master.casefold()) if spice and not subckt["rows"] else None
        device_class = leaf_class or "subcircuit"
        if leaf_class:
            implementation = "external_pdk"
    elif not spice and device_class == "unknown" and master in _CDL_PDK_LEAVES:
        device_class = _CDL_PDK_LEAVES[master]
        ports = ("PLUS", "MINUS")
        implementation = "external_pdk"
    elif device_class in _MOS:
        ports = _MOS_PORTS
    elif device_class in {"resistor", "capacitor", "inductor", "diode", "voltage_source", "current_source", "probe"}:
        ports = ("P", "N")
    else:
        raise ValueError(f"Missing subcircuit or unsupported master {master!r} for {name}")
    if len(ports) != len(nodes) or any(re.search(r"[()=]", node) for node in nodes):
        raise ValueError(f"Terminal count for {name} differs from its master {master!r}")
    return _device({"name": name, "master": master, "class": device_class,
                    "terminals": dict(zip(ports, nodes, strict=True)), "parameters": parameters,
                    "implementation": implementation}, spice=spice)


def _oa_sheet(document, pdk):
    pins = document.get("pins")
    devices = document.get("devices")
    if not isinstance(pins, list) or not isinstance(devices, list):
        raise ValueError("OA schematic JSON requires pins and devices arrays")
    profiles = load_pdk_registry(allow_empty=True)
    configs = profiles.values() if pdk is None else [profiles[pdk]] if pdk in profiles else []
    classes = {master.casefold(): spec["family"] for config in configs
               for master, spec in config.get("cdf", {}).get("devices", {}).items()}
    for config in configs:
        oa_lib = str(config.get("oa_tech_lib") or config.get("oa_library") or "").casefold()
        if oa_lib:
            for master, family in _CDL_PDK_LEAVES.items():
                classes.setdefault(f"{oa_lib}/{master}", family)
        catalog = config.get("device_catalog")
        if isinstance(catalog, dict):
            for group in catalog.values():
                if isinstance(group, dict):
                    for dev_spec in group.values():
                        if isinstance(dev_spec, dict) and dev_spec.get("master") and dev_spec.get("family"):
                            classes.setdefault(str(dev_spec["master"]).casefold(), str(dev_spec["family"]))
    raw_nets = document.get("nets")
    if isinstance(raw_nets, dict):
        raw_nets = [{**_object(value, "net"), "name": key} for key, value in raw_nets.items()]
    if raw_nets is not None and not isinstance(raw_nets, list):
        raise ValueError("OA nets must be an array or an object keyed by net name")
    nets = {}
    bindings = {}
    for item in raw_nets or []:
        item = {"name": item} if isinstance(item, str) else _object(item, "net")
        net = _label(item.get("name"), "net name")
        if net in nets:
            raise ValueError(f"Duplicate net {net!r}")
        nets[net] = item
        connections = item.get("connections", [])
        if not isinstance(connections, list):
            raise ValueError("OA net connections must be an array")
        for connection in connections:
            connection = _object(connection, "net connection")
            name = _label(connection.get("device"), "connection device")
            port = _label(connection.get("terminal"), "connection terminal")
            terminals = bindings.setdefault(name, {})
            if port in terminals:
                raise ValueError(f"Duplicate connection for {name}.{port}")
            terminals[port] = net
    inventory = []
    for item in devices:
        item = _object(item, "device")
        name = _label(item.get("name"), "device name")
        terminals = _object(item.get("terminals", {}), "device terminals")
        alternate = _object(item.get("nets", {}), "device nets")
        if any(terminals[port] != alternate[port] for port in terminals.keys() & alternate.keys()):
            raise ValueError(f"Conflicting terminal maps for {name}")
        terminals = terminals | alternate
        net_terminals = bindings.pop(name, {})
        if any(port in terminals and terminals[port] != net for port, net in net_terminals.items()):
            raise ValueError(f"Conflicting device and net connectivity for {name}")
        master = _label(item.get("master"), "device master")
        known = _device_class(master)
        if known == "unknown":
            known = classes.get(master.casefold(), known)
        device = _device({**item, "class": item.get("class", known), "terminals": terminals | net_terminals,
                          "parameters": item.get("parameters", item.get("params", {}))})
        if known in _MOS and device["class"] not in {known, "mos"}:
            raise ValueError(f"OA device class conflicts with MOS master for {name}")
        inventory.append(device)
    if bindings:
        raise ValueError("OA nets reference an undeclared device")
    sheet = _sheet([_pin(pin) for pin in pins], inventory, document.get("parameters", {}))
    if raw_nets is not None and not sheet["nets"].keys() <= nets.keys():
        raise ValueError("OA device terminals or pins reference an undeclared net")
    for net, item in nets.items():
        observed = sheet["nets"].get(net, {"connections": [], "pins": []})
        if "connections" in item:
            def endpoints(connections):
                return {(row["device"], row["terminal"].casefold()) for row in connections}

            if endpoints(item["connections"]) != endpoints(observed["connections"]):
                raise ValueError(f"OA connections do not match net {net!r}")
        if "pins" in item:
            labels = item["pins"]
            if (not isinstance(labels, list) or any(not isinstance(pin, str) for pin in labels)
                    or sorted(labels) != sorted(observed["pins"])):
                raise ValueError(f"OA pin bindings do not match net {net!r}")
    return sheet


def _passed_gate(gate, *, allow_not_applicable=False):
    validate_contract("Gate", gate)
    if allow_not_applicable and gate["status"] == "not_applicable":
        return gate["required"] == gate["evaluated"] == gate["failed"] == 0
    return (gate["status"] == "passed" and gate["required"] == gate["evaluated"] > 0
            and gate["failed"] == 0 and not gate["reason_codes"] and bool(gate["evidence"]))


class _RunEvidence:
    """Read native evidence rooted in an engine-owned checkpoint."""

    def __init__(self, data_dir, run_id, ledger):
        self.data_dir = data_dir
        self.run_id = identifier(run_id)
        self.run_dir = data_dir / "runs" / self.run_id
        self.ledger = ledger
        self.jobs = {}
        self.checked = set()
        self.checkpoint = _json(_checked_bytes(data_dir, f"runs/{run_id}/stages/checkpoint.json",
                                               limit=_CHECKPOINT_LIMIT))
        publication = self.checkpoint["control"].get("publication") or {}
        self.settings = SimpleNamespace(data_dir=data_dir,
                                        ssh_alias=publication.get("host_id", "local"))

    def job(self, job_id):
        if job_id not in self.jobs:
            row = self.ledger.execute("SELECT run_id, status, input_hash, observation FROM jobs WHERE id=?",
                                      (job_id,)).fetchone()
            if row is None:
                raise ValueError(f"Missing native ledger job {job_id!r}")
            job = dict(row)
            job["observation"] = _json(row["observation"]) if row["observation"] else {}
            self.jobs[job_id] = job
        return self.jobs[job_id]

    def artifact(self, ref, *, limit=_TEXT_LIMIT):
        location = (ref["host_id"], ref["run_id"], ref["job_id"], ref["path"], ref["sha256"], ref["bytes"])
        if limit is None and location in self.checked:
            return None
        directory = collected_artifact_root(self.settings, ref, lookup=self.job)
        data = _checked_bytes(directory, ref["path"], expected=ref, limit=limit)
        self.checked.add(location)
        return data

    def measurement(self, result):
        ref = result.get("analysis_file")
        if not ref:
            raise ValueError("Verified measurement is missing its source artifact")
        self.artifact(ref, limit=None)

    def report_gates(self, report, label, *, allow_not_applicable=False):
        for name in ("gate1", "gate2"):
            if name in report:
                gate = report[name]
                if not _passed_gate(gate, allow_not_applicable=allow_not_applicable and name == "gate2"):
                    raise ValueError(f"{label} report failed {name}")
                for ref in gate["evidence"]:
                    self.artifact(ref, limit=None)

    def producer(self, job_id, expected_run):
        job = self.job(job_id)
        run_id = identifier(job["run_id"])
        if run_id != expected_run:
            raise ValueError("Published producer belongs to a different run")
        relative = f"runs/{run_id}/{job_id}/observation.json"
        manifest = _json(_checked_bytes(self.data_dir, f"runs/{run_id}/{job_id}/manifest.json"))
        if manifest["input_hash"] != job["input_hash"]:
            raise ValueError("Published producer manifest differs from its ledger input")
        entry = next((entry for entry in manifest["files"] if entry["path"] == relative), None)
        if entry is None:
            raise ValueError("Published producer has no observation in its manifest")
        observation = _json(_checked_bytes(self.data_dir, relative, expected=entry))
        if (job["status"] not in {"succeeded", "interrupted"} or observation["execution_status"] != "succeeded"
                or job["status"] == "succeeded" and any(
                    observation[key] != job["observation"][key]
                    for key in ("execution_status", "verification_status", "evidence_level"))):
            raise ValueError("Published producer did not complete successfully in the native ledger")
        return observation["evidence_level"] == "native"

    def publications(self):
        checkpoint = self.checkpoint
        control = checkpoint["control"]
        validate_contract("StageControl", control)
        if (control["run_id"] != self.run_id or control["status"] != "plan_completed"
                or control["stage_execution_status"] != "succeeded" or control["stage"] is not None
                or control["reasons"] or control["card"] or control["active_job_id"]
                or control.get("best_so_far", {}).get("waiver")):
            raise ValueError("Run is incomplete, failed, or waived")
        plan = checkpoint["plan"]["stages"]
        refs = checkpoint["publications"]
        if (not plan or len(plan) != len(refs) or set(plan) != refs.keys()
                or control["publication"] != refs[plan[-1]] or checkpoint.get("record") is not None):
            raise ValueError("Run lacks a complete published stage plan")
        attempts = {item["record"]["draft"]["sha256"]: item["record"]
                    for item in checkpoint["history"] if item["record"].get("draft")}
        roles, proofs = {}, {}
        for stage in plan:
            ref = refs[stage]
            if ref["kind"] != "stage_publication" or ref["run_id"] != self.run_id:
                raise ValueError(f"{stage} publication belongs to another run or artifact kind")
            publication = _json(self.artifact(ref))
            validate_contract("StagePublication", publication)
            producer = publication["producer"]
            if ((publication["run_id"], publication["stage"], publication["plan_sha256"])
                    != (self.run_id, stage, control["plan_sha256"])
                    or (producer["stage"], producer["input_sha256"]) != (stage, publication["input_sha256"])
                    or producer["execution_phase"] != "completed" or producer["outputs"] != publication["outputs"]):
                raise ValueError(f"{stage} producer identities do not match the published stage")
            gate1, gate2 = publication["gate1"], publication["gate2"]
            if not _passed_gate(gate1) or not _passed_gate(gate2, allow_not_applicable=stage == "pre_sim"):
                raise ValueError(f"{stage} did not pass Gate 1 and Gate 2")
            if not producer["evidence"] or not publication["outputs"]:
                raise ValueError(f"{stage} has no native evidence or outputs")
            record = attempts.get(ref["sha256"], {})
            if not record or record["draft"] != ref or record["input_sha256"] != publication["input_sha256"]:
                raise ValueError(f"{stage} is not a settled stage attempt")
            superseded = {*record.get("superseded_native_jobs", ()), *record.get("superseded_maestro_jobs", ())}
            external = record.get("external")
            native = [self.producer(job_id, external["run_id"] if external and job_id == external["job_id"]
                                    else self.run_id)
                      for job_id in producer["job_ids"] if job_id not in superseded]
            if not any(native):
                raise ValueError(f"{stage} has no completed native producer in the ledger")
            for artifact in [*producer["evidence"], *gate1["evidence"], *gate2["evidence"],
                             *publication["outputs"].values()]:
                self.artifact(artifact, limit=None)
            roles.update({role: source for role, source in record.get("refs", {}).items()
                          if role in ARTIFACT_NAMES})
            roles.update(publication["outputs"])
            proofs[stage] = {"publication": ref, "gate1": gate1, "gate2": gate2,
                             "job_ids": producer["job_ids"], "outputs": publication["outputs"]}
        if not ({"lvs", "post_sim"} & proofs.keys()
                or proofs.get("pre_sim", {}).get("gate2", {}).get("status") == "passed"):
            raise ValueError("Run lacks published quantitative simulation or LVS verification")
        return roles, proofs

    def bundle(self, receipt, roles, plan):
        if receipt.get("verification_status") != "passed" or not _SHA.fullmatch(str(receipt.get("sha256", ""))):
            raise ValueError("SignoffBundle does not carry a passed manifest hash")
        root = (self.run_dir / "signoff_bundle").resolve(strict=True)
        # SignoffBundle atomically swaps this pointer to a sibling generation.
        if root.parent != self.run_dir:
            raise ValueError("SignoffBundle points outside the verified run")
        manifest = _json(_checked_bytes(root, "manifest.json", expected=receipt))
        if ((manifest.get("schema_version"), manifest.get("run_id"), manifest.get("verification_status"))
                != (1, self.run_id, "passed")):
            raise ValueError("SignoffBundle manifest does not certify this run")
        control = self.checkpoint["control"]
        for key in ("scope", "requested_stages", "completed_stages", "missing_stages"):
            if key in control and manifest.get(key) != control[key]:
                raise ValueError(f"SignoffBundle {key} differs from the checkpoint")
        entries = {}
        for entry in manifest["files"]:
            name = entry["path"]
            if name in entries or type(entry["bytes"]) is not int or entry["bytes"] < 1:
                raise ValueError("Duplicate or invalid SignoffBundle entry")
            _checked_bytes(root, name, expected=entry, limit=None)
            entries[name] = entry
        if len(entries) != receipt["artifact_count"]:
            raise ValueError("SignoffBundle artifact count differs from its receipt")
        for role in roles.keys() & ARTIFACT_NAMES.keys():
            entry = entries[ARTIFACT_NAMES[role]]
            if entry.get("source") != roles[role] or any(entry[key] != roles[role][key] for key in ("sha256", "bytes")):
                raise ValueError(f"SignoffBundle {role} differs from the published artifact")
        summary = _json(_checked_bytes(root, "pre_vs_post_summary.json", expected=entries["pre_vs_post_summary.json"]))
        audit = _json(_checked_bytes(root, "stage_decisions.json", expected=entries["stage_decisions.json"]))
        if (summary.get("run_id") != self.run_id or summary.get("verification_status") != "passed"
                or summary.get("plan_sha256") != control["plan_sha256"]
                or summary.get("requested_stages") != plan or summary.get("completed_stages") != plan
                or summary.get("best_so_far", {}).get("waiver") or audit.get("waiver")):
            raise ValueError("SignoffBundle has incomplete, inconsistent, or waived verification")
        return {"manifest_sha256": receipt["sha256"], "artifact_hashes": {
            name: entry["sha256"] for name, entry in entries.items()}}

    def verified_design(self):
        roles, stages = self.publications()

        def read(role):
            return _json(self.artifact(roles[role]))

        pex = read("pex_manifest") if "pex" in stages or "post_sim" in stages else None
        if pex is not None:
            for role in ("cdl", "pin_contract", "lvs_receipt"):
                ref = pex["request"][role]
                if roles.setdefault(role, ref) != ref:
                    raise ValueError(f"PEX {role} differs from the published source")
        pins = read("pin_contract")
        design = pins["design"]
        validate_contract("DesignRev", design)
        revision = read("schematic_rev") if "schematic_rev" in roles else design
        if revision.get("design", revision) != design:
            raise ValueError("Pin contract and schematic revision disagree")
        cdl = self.artifact(roles["cdl"])
        name, sheet = _netlist(cdl.decode("utf-8-sig"), pins["cdl_primary"], pdk=design["pdk"])
        if (name.casefold() != design["cell"].casefold()
                or [pin["name"] for pin in sheet["pins"]] != pins["ordered_pins"]):
            raise ValueError("CDL primary or ordered pins differ from the verified design")
        for stage, role in (("pre_sim", "pre_baseline"), ("lvs", "lvs_receipt"), ("post_sim", "post_report")):
            if stage in stages and stages[stage]["outputs"].get(role) != roles.get(role):
                raise ValueError(f"{stage} evidence differs from its stage publication")
        metrics = {}
        if "lvs_receipt" in roles:
            lvs = read("lvs_receipt")
            report = lvs["report"]
            require_lvs_report_producer(roles["lvs_receipt"], report)
            if (lvs["verdict"] != "correct" or lvs["cdl"] != roles["cdl"] or lvs["design"] != design
                    or "gds" in roles and lvs.get("gds") != roles["gds"]
                    or lvs["source_primary"].casefold() != name.casefold()
                    or not _SHA.fullmatch(lvs["connectivity_sha256"])
                    or not clean_lvs_report(self.artifact(report).decode("utf-8", errors="replace"))):
                raise ValueError("LVS does not prove a CORRECT comparison of the verified design")
            metrics["lvs"] = {"verdict": "CORRECT", "report_sha256": report["sha256"]}
        if "pre_baseline" in roles:
            baseline = read("pre_baseline")
            if baseline.get("design") != design:
                raise ValueError("Pre-Sim baseline differs from the verified design")
            self.report_gates(baseline, "Pre-Sim", allow_not_applicable=True)
            for point in baseline.get("points", []):
                for measurement in point.get("measurements", {}).values():
                    if measurement.get("status") == "measured" or measurement.get("analysis_file"):
                        self.measurement(measurement)
            metrics["pre_sim"] = baseline.get("metrics", baseline.get("points", []))
        if pex is not None and pex["request"]["design"] != design:
            raise ValueError("PEX extraction differs from the verified design")
        if "post_sim" in stages:
            post = read("post_report")
            if post.get("pex_id") != pex["pex_id"]:
                raise ValueError("Post-Sim evidence differs from the verified extraction")
            self.report_gates(post, "Post-Sim")
            rows = comparison_rows(post)
            for row in rows:
                if row.get("comparison_status") != "evaluated" or row.get("post", {}).get("pass") is not True:
                    raise ValueError("Post-Sim report contains failed or unevaluated measurements")
                self.measurement(row["pre"])
                self.measurement(row["post"])
            if "simulations" in post:
                for sim in post["simulations"]:
                    deck = sim.get("deck")
                    if not isinstance(deck, dict) or deck.get("kind") != "spectre_deck":
                        raise ValueError("Post-Sim simulation is missing its input deck reference")
                    self.artifact(deck, limit=None)
                    for ref in sim["phase"].get("outputs", []):
                        if ref["kind"] == "psf_index":
                            self.artifact(ref, limit=None)
                extracted = [sim for sim in post["simulations"] if sim["representation"] == "extracted"]
                if not extracted or any(sim["design"] != design or sim["pex_id"] != pex["pex_id"]
                                        or sim["phase"]["state"] != "completed"
                                        or sim["phase"]["termination_verified"] is not True
                                        or type(sim["phase"]["exit_code"]) is not int or sim["phase"]["exit_code"] != 0
                                        for sim in extracted):
                    raise ValueError("Post-Sim report lacks completed extracted simulations of the verified revision")
                for sim in extracted:
                    for measurement in sim["measurements"].values():
                        self.measurement(measurement)
                measured = [{"point": sim["point"], "measurements": sim["measurements"]} for sim in extracted]
            else:
                measured = post.get("metrics", post.get("points", []))
            if not measured and not rows:
                raise ValueError("Post-Sim report lacks measurements")
            metrics["post_sim"] = {"comparisons": rows, "extracted": measured}
        control = self.checkpoint["control"]
        proof = {"run_id": self.run_id, "plan_sha256": control["plan_sha256"], "design": design,
                 "source_sha256": roles["cdl"]["sha256"], "stages": stages}
        if receipt := control.get("signoff_bundle"):
            proof["signoff_bundle"] = self.bundle(receipt, roles, self.checkpoint["plan"]["stages"])
        return name, sheet, proof, metrics


def _array(value, field):
    if not isinstance(value, list):
        raise ValueError(f"{field} must be an array")
    return value


def _sha256(value, field):
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise ValueError(f"{field} must be a lowercase SHA-256")
    return value


def _decimal(value, field, *, zero=False):
    try:
        number = Decimal(str(value))
        if (not number.is_finite() or not math.isfinite(float(number)) or number < 0
                or not zero and float(number) <= 0):
            raise ValueError
    except (DecimalException, ValueError) as exc:
        raise ValueError(f"{field} must be a {'nonnegative' if zero else 'positive'} finite number") from exc
    return number


def _count(value, field):
    if type(value) is not int or not 1 <= value <= 10**9:
        raise ValueError(f"{field} must be a positive integer at most 10^9")
    return value


def _ratio(value):
    if isinstance(value, dict):
        value = "{}/{}".format(value.get("numerator"), value.get("denominator"))
    try:
        text = str(value)
        if len(text) > 160 or not re.fullmatch(r"\+?(?:\d+/\d+|(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d{1,2})?)", text):
            raise ValueError
        ratio = Fraction(text)
        if ratio <= 0 or ratio.numerator.bit_length() > 256 or ratio.denominator.bit_length() > 256:
            raise ValueError
    except (ValueError, ZeroDivisionError) as exc:
        raise ValueError("Group ratios must be positive rational numbers") from exc
    return ratio


def _content_id(body, supplied, field):
    checksum = digest(body)
    if supplied not in (None, "", checksum):
        raise ValueError(f"{field} differs from its canonical SHA-256")
    return checksum


def _typed_contract(contract, *, legacy=False):
    tests = []
    test_ids = set()
    for test in _array(_object(contract, "contract").get("tests"), "contract tests"):
        test = dict(_object(test, "contract test"))
        test_id = _label(test.get("id"), "test ID")
        analysis = _label(test.get("analysis"), "analysis")
        if (analysis.casefold() not in _V2_ANALYSES and not legacy) or test_id in test_ids:
            raise ValueError("Unknown contract analysis or duplicate test ID")
        test_ids.add(test_id)
        required = test.get("required", True)
        if type(required) is not bool:
            raise ValueError("Test required flag must be boolean")
        tb = _optional_text(test.get("tb_id"), "testbench ID", legacy=legacy)
        checks, check_ids = [], set()
        for check in _array(test.get("checks", []), "test checks"):
            check = dict(_object(check, "topology check"))
            check_id = _label(check.get("id"), "metric ID")
            if check_id in check_ids:
                raise ValueError("Duplicate metric ID in test")
            check_ids.add(check_id)
            limits = check.get("limits")
            if limits is not None and not legacy:
                limits = _object(limits, "check limits")
                if limits.keys() - {"min", "max", "lower", "upper", "lower_closed", "upper_closed"}:
                    raise ValueError("Check limits require numeric lower or upper bounds")
                if ("min" in limits and "lower" in limits) or ("max" in limits and "upper" in limits):
                    raise ValueError("Check limits contain duplicate bounds")
                limits = {"lower": limits.get("lower", limits.get("min")),
                          "upper": limits.get("upper", limits.get("max")),
                          "lower_closed": limits.get("lower_closed", True),
                          "upper_closed": limits.get("upper_closed", True)}
                validate_limit(limits)
            unit = _optional_text(check.get("unit"), "metric unit", legacy=legacy)
            checks.append({**check, "id": check_id, "selector": check.get("selector", check_id),
                           "unit": unit, "limits": limits})
        tests.append({**test, "id": test_id, "analysis": _V2_ANALYSES.get(analysis.casefold(), analysis),
                      "required": required, "tb_id": tb,
                      "stimuli": test.get("stimuli", {}), "sweep": test.get("sweep", {}), "checks": checks})
    if not tests:
        raise ValueError("A topology contract requires tests")
    return {"tests": tests}


def _optional_text(value, field, *, legacy):
    if value is None:
        return None
    try:
        return _label(value, field)
    except ValueError:
        if not legacy:
            raise
        return None


_ROLE_KIND = {
    "poly_resistor": "resistor", "rpoly": "resistor", "mim": "capacitor", "mim_cap": "capacitor",
    "mim_capacitor": "capacitor", "substrate_pnp": "pnp",
}
_PASSIVE_QUANTITY = {"resistor": "resistance_ohm", "capacitor": "capacitance_f", "inductor": "inductance_h",
                     "pnp": "area", "npn": "area", "diode": "area"}
_SITE_QUANTITY = {"resistance_ohm": "r_ohm", "capacitance_f": "c_f", "area": "area_m2"}
_MATCH_GROUPS = {"match", "matched", "matching", "mirror", "current_mirror", "symmetric", "symmetry", "ratio"}


def _ports(device):
    ports = device["terminals"]
    kind = device["device_kind"]
    if kind in _MOS:
        preferred = _MOS_PORTS
    elif kind in {"pnp", "npn", "substrate_pnp"}:
        preferred = ("C", "B", "E", "S")
    else:
        preferred = ("PLUS", "MINUS", "P", "N")
    return [port for port in preferred if port in ports] + sorted(ports.keys() - set(preferred))


def _normalized_sizes(raw, device_ids):
    raw = dict(_object(raw, "normalized sizes"))
    volts = _object(raw.pop("voltages", {}), "voltage knobs")
    if "devices" in raw and "devices" not in device_ids:
        raw = _object(raw["devices"], "normalized device sizes")
    if raw.keys() - device_ids:
        raise ValueError("Normalized sizes reference an unknown device")
    sizes = {}
    quantities = {"l_over_min_l", "w_over_l", "area_m2", *_PASSIVE_QUANTITY.values()}
    for device_id, hints in raw.items():
        hints = dict(_object(hints, f"{device_id} normalized size"))
        if hints.keys() - quantities - {"fingers", "ratio_group", "length_reference"}:
            raise ValueError(f"{device_id} has unsupported normalized size fields")
        for field in quantities & hints.keys():
            if hints[field] is not None:
                hints[field] = float(_decimal(hints[field], f"{device_id}.{field}"))
        if hints.get("fingers") is not None:
            hints["fingers"] = _count(hints["fingers"], "fingers")
        if "ratio_group" in hints:
            hints["ratio_group"] = _label(hints["ratio_group"], "ratio group")
        if "length_reference" in hints:
            hints["length_reference"] = _label(hints["length_reference"], "length reference")
        sizes[device_id] = hints
    if volts:
        sizes["voltages"] = {}
        for name, knob in volts.items():
            knob = _object(knob, "voltage knob")
            if len(knob) != 1 or not knob.keys() <= {"vdd_fraction", "absolute_v"}:
                raise ValueError("A voltage knob must declare vdd_fraction or absolute_v")
            field, value = next(iter(knob.items()))
            voltage = _decimal(value, name, zero=True)
            if field == "vdd_fraction" and voltage > 1:
                raise ValueError("vdd_fraction must be between 0 and 1")
            sizes["voltages"][name] = {field: float(voltage)}
    return sizes


def _normalize_skeleton(raw, *, legacy=False):
    raw = _object(raw, "topology skeleton")
    net_names = [_label(net, "net ID") for net in _array(raw.get("nets"), "skeleton nets")]
    nets = set(net_names)
    if len(nets) != len(net_names):
        raise ValueError("Duplicate net ID")
    pins, devices = [], {}
    for pin in _array(raw.get("pins"), "skeleton pins"):
        pin = _object(pin, "skeleton pin")
        net = _label(pin.get("net"), "pin net")
        binding = _label(pin.get("binding", "connected"), "pin binding")
        if net not in nets and binding != "contract_only":
            raise ValueError("Pin references an unknown net")
        pins.append({"id": _label(pin.get("id"), "pin ID"), "direction": _direction(pin.get("direction", "unknown")),
                     "role": _label(pin.get("role"), "pin role"), "net": net, "binding": binding})
    for row in _array(raw.get("devices"), "skeleton devices"):
        row = _object(row, "skeleton device")
        device_id = _label(row.get("id"), "device ID")
        terminals = {_label(port, "terminal"): _label(net, "terminal net")
                     for port, net in _object(row.get("terminals"), "device terminals").items()}
        if device_id in devices or not terminals or set(terminals.values()) - nets:
            raise ValueError("Duplicate device ID, empty terminals, or unknown terminal net")
        kind = _label(row.get("device_kind"), "device kind").casefold()
        if kind in _MOS and not set(_MOS_PORTS) <= terminals.keys():
            raise ValueError(f"{device_id} MOS requires D, G, S and B terminals")
        device = {"id": device_id, "role": _label(row.get("role"), "device role"),
                  "device_kind": kind, "terminals": terminals}
        order = _array(row.get("terminal_order", _ports(device)), "terminal order")
        if len(order) != len(terminals) or set(order) != terminals.keys():
            raise ValueError(f"{device_id} terminal order differs from its ports")
        devices[device_id] = {**device, "terminal_order": order}
    if not pins or not devices or len({pin["id"] for pin in pins}) != len(pins):
        raise ValueError("A skeleton requires unique pins and at least one device")
    connected = {net for device in devices.values() for net in device["terminals"].values()}
    if any((pin["net"] in connected) == (pin["binding"] == "contract_only") for pin in pins):
        raise ValueError("Pin connectivity differs from its declared binding")
    sizes = _normalized_sizes(raw.get("normalized_sizes", {}), devices.keys())
    groups = []
    group_ids = set()
    for row in _array(raw.get("groups", []), "skeleton groups"):
        row = _object(row, "topology group")
        kind = _label(row.get("kind"), "group kind").casefold()
        members = [_label(member, "group member") for member in _array(row.get("members"), "group members")]
        if len(members) < 2 or len(set(members)) != len(members) or set(members) - devices.keys():
            raise ValueError("A topology group requires at least two unique declared devices")
        group = {"kind": kind, "members": members}
        if "id" in row:
            group_id = _label(row["id"], "group ID")
            if group_id in group_ids:
                raise ValueError("Duplicate group ID")
            group["id"] = group_id
            group_ids.add(group_id)
        if (ratios := row.get("ratios")) is not None:
            if isinstance(ratios, list) and len(ratios) == len(members):
                ratios = dict(zip(members, ratios, strict=True))
            if _object(ratios, "group ratios").keys() != set(members):
                raise ValueError("Each group member requires a ratio")
            relative = {member: _ratio(ratios[member]) for member in members}
            group["ratios"] = {member: str(_ratio(str(ratio / relative[members[0]])))
                               for member, ratio in relative.items()}
        groups.append(group)
    for device_id in devices:
        group_id = sizes.get(device_id, {}).get("ratio_group")
        if group_id and not any(device_id in group["members"] and group_id in {group.get("id"), group["kind"]}
                                for group in groups):
            raise ValueError(f"{device_id} references an undeclared ratio group")
    description = raw.get("description", "")
    if not isinstance(description, str):
        raise ValueError("Skeleton description must be a string")
    body = {"name": _label(raw.get("name"), "skeleton name"), "family": _label(raw.get("family"), "family").casefold(),
            "description": description, "tags": _names(raw.get("tags", []), "tags"), "pins": pins,
            "nets": net_names, "devices": list(devices.values()), "groups": groups, "normalized_sizes": sizes,
            "contract": _typed_contract(raw.get("contract"), legacy=legacy)}
    _encode(body)
    return {"id": _content_id(body, raw.get("id"), "Skeleton ID"), **body}


def _master(raw, device, *, allow_partial=False):
    if isinstance(raw, str):
        lib, _, cell = raw.rpartition("/")
        raw = {"lib": lib or None, "cell": cell}
    raw = _object(raw, "device master")
    ports = raw.get("terminals", {port: port for port in device["terminal_order"]})
    if isinstance(ports, list):
        ports = dict(zip(device["terminal_order"], ports, strict=True))
    ports = {_label(port, "symbolic port"): _label(native, "master port")
             for port, native in _object(ports, "master terminal map").items()}
    if ports.keys() != device["terminals"].keys() or len(set(ports.values())) != len(ports):
        raise ValueError(f"Master does not bind the symbolic terminals of {device['id']}")
    lib = raw.get("lib")
    return {"lib": None if lib is None and allow_partial else _label(lib, "master library"),
            "cell": _label(raw.get("cell"), "master cell"), "terminals": ports}


def _metrics(rows):
    result = []
    identities = set()
    for row in _array(rows, "achieved metrics"):
        row = _object(row, "achieved metric")
        evidence = row.get("evidence_sha256")
        value = row.get("value")
        if value is not None and (type(value) not in (int, float) or not math.isfinite(value)):
            raise ValueError("Measured value must be a finite number")
        metric = {"test_id": _label(row.get("test_id"), "metric test ID"), "point": row.get("point"),
                  "metric_id": _label(row.get("metric_id"), "metric ID"), "value": value,
                  "unit": _label(row.get("unit"), "metric unit"), "status": _label(row.get("status"), "metric status"),
                  "evidence_sha256": _sha256(evidence, "metric evidence") if evidence is not None else None}
        key = _encode([metric["test_id"], metric["point"], metric["metric_id"]])
        if key in identities:
            raise ValueError("Duplicate metric for the test point")
        identities.add(key)
        result.append(metric)
    return sorted(result, key=_encode)


def _snapshot_input(snapshot):
    fields = ("skeleton_id", "pdk_id", "stack", "vdd_v", "device_masters", "concrete_w_l_fingers", "device_parameters")
    return {key: snapshot[key] for key in fields}


def _normalize_snapshot(raw, skeleton):
    raw = _object(raw, "process snapshot")
    skeleton_id = skeleton["id"]
    if raw.get("skeleton_id") not in (None, "", skeleton_id):
        raise ValueError("Snapshot belongs to a different skeleton")
    devices = {device["id"]: device for device in skeleton["devices"]}
    maps = {key: _object(raw.get(key, {}), key)
            for key in ("device_masters", "concrete_w_l_fingers", "device_parameters")}
    if any(rows.keys() - devices.keys() for rows in maps.values()):
        raise ValueError("Snapshot references an unknown device")
    masters = {key: _master(master, devices[key], allow_partial=True)
               for key, master in maps["device_masters"].items()}
    sizes = {}
    for key, values in maps["concrete_w_l_fingers"].items():
        values = _object(values, "concrete sizes")
        sizes[key] = {}
        for field in ("w_m", "l_m", "fingers", "m"):
            value = values.get(field)
            if value is not None:
                field_name = f"{key}.{field}"
                value = _count(value, field_name) if field in {"fingers", "m"} else float(_decimal(value, field_name))
            sizes[key][field] = value
    voltage, stack = raw.get("vdd_v"), raw.get("stack")
    parameters = {}
    for key, values in maps["device_parameters"].items():
        row = dict(_object(values, "device parameters"))
        context = row.get("parameter_context")
        if isinstance(context, dict):
            row.pop("parameter_context")
        parameters[key] = _parameters(row)
        if isinstance(context, dict):
            parameters[key]["parameter_context"] = _parameters(context)
    scope = raw.get("verification_scope", "structural")
    tier = raw.get("verification_tier", "draft")
    if scope not in _VERIFICATION_SCOPES or tier not in {"draft", "verified"}:
        raise ValueError("Unknown topology verification tier or scope")
    snapshot = {"skeleton_id": skeleton_id, "pdk_id": _pdk(raw.get("pdk_id")),
                "stack": _label(stack, "stack") if stack is not None else None,
                "vdd_v": float(_decimal(voltage, "VDD")) if voltage is not None else None,
                "device_masters": masters, "concrete_w_l_fingers": sizes, "device_parameters": parameters,
                "achieved_metrics": _metrics(raw.get("achieved_metrics", [])),
                "verification_tier": tier, "verification_scope": scope,
                "provenance": dict(_object(raw.get("provenance", {}), "snapshot provenance"))}
    provenance = snapshot["provenance"]
    identity = {**_snapshot_input(snapshot), "achieved_metrics": snapshot["achieved_metrics"],
                **{key: provenance.get(key) for key in ("config_sha256", "admission_sha256", "contract_sha256")}}
    _encode(snapshot)
    return {"id": _content_id(identity, raw.get("id"), "Snapshot ID"), **snapshot}


def normalize_topology_bundle(bundle: dict) -> TopologyBundleV2:
    """Validate a JSON bundle and fill canonical IDs before collecting evidence."""
    bundle = _object(bundle, "topology bundle")
    if type(bundle.get("schema_version")) is not int or bundle["schema_version"] != 2:
        raise ValueError("Topology bundle requires schema_version 2")
    skeleton = _normalize_skeleton(bundle.get("skeleton"))
    snapshots = [_normalize_snapshot(row, skeleton) for row in _array(bundle.get("snapshots"), "snapshots")]
    if len({row["id"] for row in snapshots}) != len(snapshots):
        raise ValueError("Duplicate process snapshot")
    return {"schema_version": 2, "skeleton": skeleton, "snapshots": snapshots}


def topology_receipt_binding(skeleton: TopologySkeleton, snapshot: ProcessSnapshot) -> dict:
    """Values a native baseline or release receipt must bind."""
    provenance = snapshot["provenance"]
    return {**{key: provenance.get(key) for key in ("source_sha256", "config_sha256", "admission_sha256")},
            "graph_sha256": digest({key: skeleton[key] for key in ("pins", "nets", "devices", "groups")}),
            "contract_sha256": digest(skeleton["contract"]), "snapshot_sha256": digest(_snapshot_input(snapshot))}


def _device_rule(rules, device):
    role, kind = device["role"], device["device_kind"]
    category = _ROLE_KIND.get(kind, kind)
    keys = (role, kind, category, *(key for key in _ROLE_KIND if _ROLE_KIND[key] == category))
    return next((_object(rules[key], f"{key} device rule") for key in keys if key in rules and rules[key] is not None),
                {})


def _source_geometry(device, params, rule, pdk, format_name, *, spice):
    params = {key.casefold(): value for key, value in params.items()}
    fields = rule.get("source_fields", {})
    length = _size(params.get(fields.get("length", "l").casefold()), spice=spice)
    widths = [_size(params.get(key), spice=spice) for key in ("w", "wf", "wfg")]
    w, wf, wfg = widths

    def count(keys, default):
        key = next((name for name in keys if name in params), None)
        value = _size(params[key], spice=spice) if key else None
        if key is None:
            return default
        return int(value) if value is not None and value == value.to_integral_value() and value <= 10**9 else None

    fingers = count((fields.get("fingers", "fingers").casefold(), "fingers", "nf"), 1 if spice else None)
    multiplier = count((fields.get("multiplicity", "m").casefold(), "m", "simm", "multi", "mf"), 1)
    if "finger_width" in fields:
        width = _size(params.get(fields["finger_width"].casefold()), spice=spice)
    elif format_name in {"oa_json", "fixture"} and w is not None and (
        fields.get("width_mode") == "per_finger"
        or (wf is not None and fingers is not None and wf == w * fingers)
    ):
        width = w
    elif format_name == "oa_json" and wfg is not None:
        width = wfg
    else:
        width = w if fingers == 1 else None
    return {"w_m": _safe_float(width), "l_m": _safe_float(length), "fingers": fingers, "m": multiplier}


def _safe_float(value):
    if value is not None and 0 < float(value) < math.inf:
        return float(value)
    return None


def _legacy_contract(contract):
    return {"tests": [{
        "id": check["id"], "analysis": check["analysis"], "required": True, "tb_id": check.get("tb_id"),
        "stimuli": check.get("stimuli", {}), "sweep": check.get("sweep", {}),
        "checks": [{key: value for key, value in check.items() if key not in {"analysis", "tb_id", "stimuli", "sweep"}}],
    } for check in contract["checks"]]}


class _ParameterBinding(NamedTuple):
    qualified_name: str
    value: JSONValue
    scope: ChainMap


def _parameter_scope(parent, local, overrides, prefix):
    scope = parent.new_child()
    for name, value in local.items():
        scope[name] = _ParameterBinding(prefix + name, value, scope)
    for name, value in overrides.items():
        scope[name] = _ParameterBinding(prefix + name, value, parent)
    return scope


def _literal_parameter(value, scope, *, spice):
    original = value
    seen = set()
    while isinstance(value, str) and _PARAM_REFERENCE.fullmatch(value):
        key = value.casefold() if spice else value
        binding = scope.get(key)
        if binding is None or binding.qualified_name in seen:
            return original
        seen.add(binding.qualified_name)
        value, scope = binding.value, binding.scope
    return value


def _legacy_graph(topology, *, spice, ordered_ports):
    devices, originals, resolved_params, parameter_contexts = [], {}, {}, {}
    definitions = topology.get("subcircuits", {})
    # Instance paths are stable even if a literal instance name contains a slash.
    def escaped(name):
        return name.replace("%", "%25").replace("/", "%2F")

    net_key = str.casefold if spice else str
    global_names = {net_key(net): escaped(net) for net in topology.get("global_nets", ())}
    global_names.update({net_key(net): escaped(net) for net in topology["nets"] if net_key(net) in global_names})
    remaining_terms, remaining_text = _FLATTENED_PARAMETER_LIMIT, _TEXT_LIMIT

    def capture(parameters, scope):
        nonlocal remaining_terms, remaining_text
        captured = {}
        pending = [(value, scope) for value in parameters.values() if isinstance(value, str)]
        while pending:
            value, environment = pending.pop()
            for match in _PARAM_REFERENCE.finditer(value):
                binding = environment.get(net_key(match[0]))
                if binding is None or binding.qualified_name in captured:
                    continue
                remaining_terms -= 1
                remaining_text -= len(binding.qualified_name) + len(str(binding.value))
                if remaining_terms < 0 or remaining_text < 0:
                    raise ValueError("Flattened hierarchy exceeds the parameter context budget")
                captured[binding.qualified_name] = binding.value
                if isinstance(binding.value, str):
                    pending.append((binding.value, binding.scope))
        return captured

    def flatten(sheet, prefix, bindings, parameters, overrides):
        def net_name(net):
            return bindings.get(net, global_names.get(net_key(net), prefix + escaped(net)))

        scope = _parameter_scope(parameters, sheet["parameters"], overrides, prefix)
        for device in sheet["devices"]:
            path = prefix + escaped(device["name"])
            terms = {port: net_name(net) for port, net in device["terminals"].items()}
            child = definitions.get(device["master"]) if device["class"] == "subcircuit" else None
            if child is not None:
                flatten(child, path + "/", terms, scope, device["parameters"])
                continue
            if len(devices) >= _FLATTENED_DEVICE_LIMIT:
                raise ValueError("Flattened hierarchy exceeds the topology device budget")
            kind = device["class"]
            master = device["master"].split("/")[-1].casefold()
            if kind == "resistor" and master.startswith("rppoly"):
                kind = "poly_resistor"
            elif kind == "capacitor" and master.startswith("mimcap"):
                kind = "mim_capacitor"
            leaf = {"id": path, "role": device["role"], "device_kind": kind, "terminals": terms}
            if ordered_ports:
                leaf["terminal_order"] = list(device["terminals"])
            devices.append(leaf)
            originals[path] = device
            values = device["parameters"]
            context = capture(values, scope) if scope else {}
            if context:
                parameter_contexts[path] = context
                values = {name: _literal_parameter(value, scope, spice=spice) for name, value in values.items()}
            resolved_params[path] = values

    globals_ = _parameter_scope(ChainMap(), topology.get("global_parameters", {}), {}, "/global/")
    flatten(topology, "", {}, globals_, {})
    pins = [{"id": pin["name"], "direction": pin["direction"], "role": pin["role"],
             "net": global_names.get(net_key(pin["net"]), escaped(pin["net"])),
             "binding": pin.get("binding", "connected")} for pin in topology["pins"]]
    return pins, devices, originals, resolved_params, parameter_contexts


def _legacy_groups(family, pins, devices, sizes):
    outputs = {pin["net"] for pin in pins if pin["direction"] == "output"}
    by_group = {}
    for device in devices:
        kind, role = device["device_kind"], device["role"]
        if kind not in _MOS:
            continue
        if family == "ota_5t" and role.startswith("mirror_"):
            group_id, group_kind = "load_mirror", "mirror"
        elif family in {"ota_5t", "strongarm"} and role == "differential_pair":
            group_id, group_kind = "input_pair", "matching"
        elif family == "strongarm" and role == "regenerative_latch":
            group_id, group_kind = f"latch_{kind}", "symmetry"
        elif family == "strongarm" and role == "reset":
            group_id = "output_reset" if device["terminals"]["D"] in outputs else "internal_reset"
            group_kind = "symmetry"
        else:
            continue
        by_group.setdefault((group_id, group_kind), []).append(device["id"])
    for (group_id, kind), members in by_group.items():
        if len(members) < 2:
            continue
        ratios = {}
        for member in members:
            geometry = sizes[member]
            if all(geometry.values()):
                ratios[member] = str(Fraction(str(geometry["w_m"])) / Fraction(str(geometry["l_m"]))
                                     * geometry["fingers"] * geometry["m"])
        group = {"id": group_id, "kind": kind, "members": members}
        yield {**group, "ratios": ratios} if len(ratios) == len(members) else group


def _legacy_bundle(topology, provenance, target=None, *, source_kind, source_metadata=None):
    format_name = "fixture" if source_kind == "builtin_seed" else provenance.get("format", "cdl_spice")
    detected = source_metadata or {}
    spice = detected.get("spice", format_name == "cdl_spice")
    pins, devices, originals, resolved_params, parameter_contexts = _legacy_graph(
        topology, spice=spice, ordered_ports="spice" in detected)
    pdk = topology["pdk"]
    rules = target["device_rules"] if target is not None else {}
    source_rules = {device["id"]: _device_rule(rules, device) for device in devices}
    concrete = {device_id: _source_geometry(device, resolved_params[device_id], source_rules[device_id], pdk,
                                             format_name, spice=spice) for device_id, device in originals.items()}
    source_lengths = [concrete[device["id"]]["l_m"] for device in devices if device["device_kind"] in _MOS
                      and concrete[device["id"]]["l_m"] is not None]
    min_length = min(source_lengths, default=None)
    normalized = {}
    for device in devices:
        device_id = device["id"]
        geometry = concrete[device_id]
        kind = _ROLE_KIND.get(device["device_kind"], device["device_kind"])
        if kind not in _MOS:
            quantity = _PASSIVE_QUANTITY.get(kind)
            params = {key.casefold(): value for key, value in resolved_params[device_id].items()}
            alias = {"resistance_ohm": "r", "capacitance_f": "c", "inductance_h": "l"}.get(quantity, quantity)
            value = _size(params.get(alias, params.get("value")), spice=spice)
            if quantity is not None and (sized := _safe_float(value)) is not None:
                normalized[device_id] = {quantity: sized}
            continue
        rule = source_rules[device_id]
        source_min = rule.get("min_l_m", rule.get("min_l"))
        reference = source_min if source_min is not None else min_length
        length, width = geometry["l_m"], geometry["w_m"]
        normalized[device_id] = {
            "l_over_min_l": _safe_float(Decimal(str(length)) / _decimal(reference, "source minimum L"))
            if length and reference else None,
            "w_over_l": _safe_float(Decimal(str(width)) / Decimal(str(length))) if width and length else None,
            "fingers": geometry["fingers"],
            "length_reference": "source_role_min_l" if source_min is not None else
            "skeleton_min_mos_l" if min_length is not None else "missing",
        }
    groups = list(_legacy_groups(topology["family"], pins, devices, concrete))
    for group in groups:
        for device_id in group["members"]:
            normalized[device_id]["ratio_group"] = group["id"]
    skeleton = _normalize_skeleton({**{key: topology[key] for key in ("name", "family", "description", "tags")},
                                    "pins": pins, "devices": devices,
                                    "nets": sorted({net for device in devices for net in device["terminals"].values()}),
                                    "groups": groups, "normalized_sizes": normalized,
                                    "contract": _legacy_contract(topology["verification_contract"])}, legacy=True)
    snapshots = []
    if pdk is not None:
        masters = {}
        for device in skeleton["devices"]:
            device_id = device["id"]
            native = originals[device_id]["master"]
            rule = source_rules[device_id]
            if "/" not in native:
                declared = rule.get("master")
                if declared and _master(declared, device)["cell"].casefold() == native.casefold():
                    native = declared
                elif declared and "/" in declared and native.casefold() in _CDL_MOS_PORTS_KNOWN.get(pdk, {}):
                    native = f"{declared.split('/', 1)[0]}/{native}"
            masters[device_id] = _master(native, device, allow_partial=True)
        design = provenance.get("design") or {}
        stack = target["stack"] if target is not None else provenance.get("stack", design.get("stack"))
        vdd = target["vdd_v"] if target is not None else provenance.get("vdd_v")
        binding = {key: target[key] for key in ("config_sha256", "admission_sha256")} if target is not None else {}
        parameters = {key: dict(row["parameters"]) for key, row in originals.items()}
        for key, context in parameter_contexts.items():
            if context:
                parameters[key]["parameter_context"] = context
        snapshots.append(_normalize_snapshot({
            "pdk_id": pdk, "stack": stack, "vdd_v": vdd, "device_masters": masters,
            "concrete_w_l_fingers": concrete, "device_parameters": parameters,
            "provenance": {**provenance, **binding, "source_kind": source_kind, "legacy_sha": digest(topology),
                           "contract_sha256": digest(skeleton["contract"])},
        }, skeleton))
    return {"schema_version": 2, "skeleton": skeleton, "snapshots": snapshots}


def _default_target_profile(pdk_id, stack=None, vdd_v=None, settings=None):
    """Resolve the installed registry and local Spectre admission without probing a host."""
    from . import pdk_config, pdk_registry

    pdk_id = _pdk(pdk_id)
    provider = getattr(pdk_config, "target_profile", None)
    if provider is not None:
        resolved = provider(pdk_id, stack, vdd_v)
        if resolved.get("vdd_v") is None:
            config = pdk_registry.get_pdk_config(pdk_id)
            rails = config.get("supply_rails") or {}
            first_rail = next((r for r in rails.values() if isinstance(r, dict) and r.get("nominal_v")), None)
            if first_rail is not None:
                resolved = {**resolved, "vdd_v": first_rail["nominal_v"]}
        return resolved
    config = pdk_registry.get_pdk_config(pdk_id)
    stack = config["default_metal_stack"] if stack is None else stack
    if stack not in config["supported_stacks"]:
        raise ValueError(f"No target stack {stack!r} for {pdk_id}")
    key = f"{pdk_id}/{stack}"
    declared = getattr(settings, "native_sizing_admissions", {}).get(key, {}).get("target_profile")
    if declared is not None:
        if (declared["pdk_id"] != pdk_id or declared["stack"] != stack
                or declared["config_sha256"] != config["config_sha256"]
                or vdd_v is not None and declared["vdd_v"] != vdd_v):
            raise ValueError("Configured sizing target differs from the requested registry, stack or VDD")
        return _target(declared)

    # Prefer the declared PDK target envelope. A passive master identifies a
    # cell, and its usable electrical range still requires site evidence.
    lib = config["oa_tech_lib"]
    declared_targets = config.get("device_targets")
    if declared_targets and declared_targets.get("roles"):
        rules = {key: deepcopy(value) for key, value in declared_targets["roles"].items()
                 if value is not None}
        mim_rule = rules.get("mim")
        if isinstance(mim_rule, dict) and isinstance(mim_rule.get("stacks"), (list, tuple)) and stack not in mim_rule["stacks"]:
            rules.pop("mim", None)
        nominal = declared_targets["vdd_nominal_v"]
    else:
        raise ValueError(f"No built-in topology target rules for {pdk_id}/{lib}")
    site = getattr(settings, "native_spectre_admissions", {}).get(key)
    if site and site.get("config_sha256", config["config_sha256"]) != config["config_sha256"]:
        raise ValueError("Spectre admission differs from the installed PDK configuration")
    admission = site.get("admission_sha256", digest(site)) if site else None
    return _target({"pdk_id": pdk_id, "stack": stack, "vdd_v": nominal if vdd_v is None else vdd_v,
                    "config_sha256": config["config_sha256"], "admission_sha256": admission, "device_rules": rules})


def _target(raw):
    raw = _object(raw, "target profile")
    admission = raw.get("admission_sha256")
    profile = {"pdk_id": _pdk(raw.get("pdk_id")), "stack": _label(raw.get("stack"), "target stack"),
               "vdd_v": float(_decimal(raw.get("vdd_v"), "target VDD")),
               "config_sha256": _sha256(raw.get("config_sha256"), "target config"),
               "admission_sha256": _sha256(admission, "target admission") if admission is not None else None,
               "device_rules": _object(raw.get("device_rules"), "target device rules")}
    _encode(profile)
    return profile


def _range(rule, field, *, unit=""):
    # MOS declarations carry metre suffixes. Passive declaration keys carry
    # their own quantity units (ohms, farads or the native unit of BJT area).
    minimum = rule.get(f"min_{field}{unit}", rule.get(f"min_{field}"))
    maximum = rule.get(f"max_{field}{unit}", rule.get(f"max_{field}"))
    grid = rule.get(f"{field}_grid{unit}", rule.get(f"{field}_grid"))
    low = Fraction(_decimal(minimum, f"min {field}"))
    high = Fraction(_decimal(maximum, f"max {field}")) if maximum is not None else None
    step = Fraction(_decimal(grid, f"{field} grid")) if grid is not None else None
    if high is not None and high < low:
        raise ValueError(f"inverted {field} range")
    return low, high, step


def _snap_group(plans, ratios):
    """Find a shared positive scale for rational ratios on all member grids."""
    lo = max(low / ratio for (_, low, _, _), ratio in zip(plans, ratios, strict=True))
    hi = min((high / ratio for (_, _, high, _), ratio in zip(plans, ratios, strict=True) if high is not None),
             default=None)
    wanted = sum(row[0] / ratio for row, ratio in zip(plans, ratios, strict=True)) / len(plans)
    steps = [step / ratio for (_, _, _, step), ratio in zip(plans, ratios, strict=True) if step is not None]
    if steps:
        grid = Fraction(math.lcm(*(step.numerator for step in steps)), math.gcd(*(step.denominator for step in steps)))
        lo_tick = math.ceil(lo / grid)
        hi_tick = math.floor(hi / grid) if hi is not None else None
        if hi_tick is not None and hi_tick < lo_tick:
            raise ValueError("no legal common ratio on the target grids")
        ticks = max(lo_tick, math.floor(wanted / grid + Fraction(1, 2)))
        scale = min(ticks, hi_tick) * grid if hi_tick is not None else ticks * grid
    else:
        if hi is not None and hi < lo:
            raise ValueError("no legal common ratio in the target ranges")
        scale = max(wanted, lo)
        if hi is not None:
            scale = min(scale, hi)
    return [scale * ratio for ratio in ratios]


def _ratio_components(skeleton, dimensions):
    """Compose overlapping matching groups and check that their ratios agree."""
    links = {device: {} for device in dimensions}
    for group in skeleton["groups"]:
        if group["kind"] not in _MATCH_GROUPS and "ratios" not in group:
            continue
        # A symmetry group may contain complementary devices. Explicit ratios
        # always apply to a single physical quantity.
        by_dimension = {}
        for member in group["members"]:
            if member in dimensions:
                by_dimension.setdefault(dimensions[member], []).append(member)
        if "ratios" in group and len(by_dimension) > 1:
            raise ValueError("A ratio group mixes different physical quantities")
        for members in by_dimension.values():
            first, *rest = members
            ratios = group.get("ratios", {})
            base = Fraction(ratios.get(first, "1"))
            for member in rest:
                ratio = Fraction(ratios.get(member, "1")) / base
                if links[first].get(member, ratio) != ratio:
                    raise ValueError("Conflicting ratios in overlapping topology groups")
                links[first][member] = ratio
                links[member][first] = 1 / ratio
    seen = set()
    for device in dimensions:
        if device in seen:
            continue
        component = {device: Fraction(1)}
        todo = [device]
        while todo:
            source = todo.pop()
            for dest, ratio in links[source].items():
                expected = component[source] * ratio
                if dest not in component:
                    component[dest] = expected
                    todo.append(dest)
                elif component[dest] != expected:
                    raise ValueError("Conflicting ratios in overlapping topology groups")
        seen.update(component)
        yield component


def _voltage_seeds(skeleton, target):
    voltages, blockers = {}, []
    rail = Decimal(str(target["vdd_v"]))
    for name, knob in skeleton["normalized_sizes"].get("voltages", {}).items():
        voltage = Decimal(str(knob["absolute_v"])) if "absolute_v" in knob else Decimal(str(knob["vdd_fraction"])) * rail
        if voltage > rail:
            blockers.append(f"{name}: absolute voltage exceeds target VDD")
        else:
            voltages[name] = float(voltage)
    return voltages, blockers


def _sizing_seeds(skeleton, target, snapshot=None):
    voltages, blockers = _voltage_seeds(skeleton, target)
    fields = ("device_masters", "concrete_w_l_fingers", "device_parameters", "achieved_metrics")
    if snapshot is not None:
        return {**{key: snapshot[key] for key in fields}, "voltages": voltages}, blockers

    masters, geometry, parameters = {}, {}, {}
    lengths, widths, quantities, dimensions, fingers, quantity_fields = {}, {}, {}, {}, {}, {}
    hints_by_device = skeleton["normalized_sizes"]
    for device in skeleton["devices"]:
        device_id = device["id"]
        try:
            rule = _device_rule(target["device_rules"], device)
            # LC seeds may use the portable Spectre ideal inductor when the target
            # profile explicitly permits an ideal inductor fallback.
            if (device["device_kind"] == "inductor" and not rule
                    and target.get("allow_ideal_inductor")):
                rule = {"master": "analogLib/ind", "ideal": True}
            if not rule.get("master"):
                raise ValueError(f"no target master rule for {device['device_kind']} ({device['role']})")
            master = _master(rule["master"], device)
            hints = hints_by_device.get(device_id, {})
            kind = _ROLE_KIND.get(device["device_kind"], device["device_kind"])
            if kind in _MOS:
                lmin, lmax, lgrid = _range(rule, "l", unit="_m")
                wmin, wmax, wgrid = _range(rule, "w", unit="_m")
                if lgrid is None or wgrid is None:
                    raise ValueError("missing target MOS grid")
                length = lmin * Fraction(_decimal(hints.get("l_over_min_l"), "l_over_min_l"))
                width_ratio = Fraction(_decimal(hints.get("w_over_l"), "w_over_l"))
                nf = _count(hints.get("fingers"), "seed fingers")
                if nf > _count(rule.get("max_fingers"), "target max_fingers"):
                    raise ValueError("seed fingers exceed the target limit")
                lengths[device_id], widths[device_id] = (length, lmin, lmax, lgrid), (width_ratio, wmin, wmax, wgrid)
                fingers[device_id] = nf
                dimensions[device_id] = "mos"
            elif kind in _PASSIVE_QUANTITY:
                quantity = _PASSIVE_QUANTITY[kind]
                if kind == "inductor" and rule.get("ideal") is True and rule["master"] == "analogLib/ind":
                    wanted = Fraction(_decimal(hints.get(quantity), quantity))
                    quantities[device_id] = (wanted, Fraction(0), None, None)
                    dimensions[device_id] = quantity
                    quantity_fields[device_id] = quantity
                    masters[device_id] = master
                    continue
                alias = _SITE_QUANTITY.get(quantity)
                if alias and f"min_{quantity}" not in rule and f"min_{alias}" in rule:
                    quantity = alias
                low, high, grid = _range(rule, quantity)
                if high is None:
                    raise ValueError(f"missing target max_{quantity}")
                desired = hints.get(quantity, rule.get(f"nominal_{quantity}", low))
                if quantity == "area_m2" and "area_m2" not in hints and hints.get("area") is not None:
                    desired = Fraction(_decimal(hints["area"], "area factor")) * low
                elif kind in {"resistor", "capacitor"} and quantity == alias:
                    desired = hints.get(_PASSIVE_QUANTITY[kind], desired)
                wanted = Fraction(_decimal(desired, quantity)) if not isinstance(desired, Fraction) else desired
                quantities[device_id] = (wanted, low, high, grid)
                dimensions[device_id] = _PASSIVE_QUANTITY[kind]
                quantity_fields[device_id] = quantity
            masters[device_id] = master
        except (ValueError, TypeError) as exc:
            blockers.append(f"{device_id}: {exc}")
    try:
        for component in _ratio_components(skeleton, dimensions):
            members, ratios = list(component), list(component.values())
            try:
                if dimensions[members[0]] == "mos":
                    snapped_l = _snap_group([lengths[key] for key in members], [Fraction(1)] * len(members))
                    width_plans = [(widths[key][0] * length, *widths[key][1:])
                                   for key, length in zip(members, snapped_l, strict=True)]
                    snapped_w = _snap_group(width_plans, [ratio / fingers[key]
                                            for key, ratio in zip(members, ratios, strict=True)])
                    for key, length, width in zip(members, snapped_l, snapped_w, strict=True):
                        geometry[key] = {"w_m": float(width), "l_m": float(length), "fingers": fingers[key], "m": 1}
                else:
                    values = _snap_group([quantities[key] for key in members], ratios)
                    for key, value in zip(members, values, strict=True):
                        parameters[key] = {quantity_fields[key]: float(value)}
            except (ValueError, OverflowError) as exc:
                blockers.append(f"{', '.join(members)}: {exc}")
    except ValueError as exc:
        blockers.append(str(exc))
    return {"device_masters": masters, "concrete_w_l_fingers": geometry, "device_parameters": parameters,
            "achieved_metrics": [], "voltages": voltages}, blockers


_SCHEMA = (
    """CREATE TABLE topologies(
       sha256 TEXT PRIMARY KEY, name_key TEXT NOT NULL, family TEXT NOT NULL, pdk TEXT,
       pin_count INTEGER NOT NULL, content TEXT NOT NULL)""",
    "CREATE INDEX topologies_name ON topologies(name_key)",
    "CREATE INDEX topologies_structure ON topologies(family, pdk, pin_count)",
    """CREATE TABLE topology_sources(
       id TEXT PRIMARY KEY, topology_sha256 TEXT NOT NULL REFERENCES topologies(sha256),
       source_kind TEXT NOT NULL, provenance TEXT NOT NULL)""",
    "CREATE INDEX topology_sources_content ON topology_sources(topology_sha256)",
    """CREATE TABLE learn_proposals(
       id TEXT PRIMARY KEY, card TEXT NOT NULL, approved_by TEXT, notes TEXT)""",
)

_SCHEMA_V2 = (
    """CREATE TABLE topology_skeletons(
       id TEXT PRIMARY KEY, name_key TEXT NOT NULL, family TEXT NOT NULL, content TEXT NOT NULL)""",
    "CREATE INDEX topology_skeletons_name ON topology_skeletons(name_key, id)",
    """CREATE TABLE process_snapshots(
       id TEXT PRIMARY KEY, skeleton_id TEXT NOT NULL REFERENCES topology_skeletons(id),
       pdk_id TEXT NOT NULL, stack TEXT, vdd_v REAL, content TEXT NOT NULL)""",
    "CREATE INDEX process_snapshots_target ON process_snapshots(skeleton_id, pdk_id, stack, vdd_v)",
    """CREATE TABLE topology_legacy_links(
       legacy_sha TEXT PRIMARY KEY NOT NULL REFERENCES topologies(sha256),
       skeleton_id TEXT NOT NULL REFERENCES topology_skeletons(id), snapshot_id TEXT REFERENCES process_snapshots(id))""",
    """CREATE TABLE topology_legacy_variants(
       legacy_sha TEXT NOT NULL REFERENCES topologies(sha256),
       skeleton_id TEXT NOT NULL REFERENCES topology_skeletons(id), PRIMARY KEY (legacy_sha, skeleton_id))""",
    """CREATE TABLE snapshot_sources(
       id TEXT PRIMARY KEY, snapshot_id TEXT NOT NULL REFERENCES process_snapshots(id), provenance TEXT NOT NULL)""",
    "CREATE INDEX snapshot_sources_snapshot ON snapshot_sources(snapshot_id)",
    """CREATE TABLE historical_imports(
       id TEXT PRIMARY KEY, preview TEXT NOT NULL, result TEXT)""",
    "ALTER TABLE learn_proposals ADD COLUMN decision TEXT NOT NULL DEFAULT 'pending' "
    "CHECK (decision IN ('pending', 'approved', 'rejected'))",
    "ALTER TABLE learn_proposals ADD COLUMN reviewed_at TEXT",
    "ALTER TABLE learn_proposals ADD COLUMN reviewed_by TEXT",
    "ALTER TABLE learn_proposals ADD COLUMN rejection_reason TEXT",
    "UPDATE learn_proposals SET decision='approved', reviewed_by=approved_by WHERE approved_by IS NOT NULL",
    "CREATE INDEX learn_proposals_decision ON learn_proposals(decision, id)",
)


def _backup(db, destination, *, replace=False):
    """Write an independent SQLite backup, then publish it atomically."""
    with tempfile.NamedTemporaryFile(prefix=".topologies-", suffix=".sqlite3", dir=destination.parent,
                                     delete=False) as temp:
        staging = Path(temp.name)
    try:
        with closing(sqlite3.connect(staging)) as copy:
            db.backup(copy)
            copy.execute("PRAGMA journal_mode=DELETE")
        if replace:
            os.replace(staging, destination)
        else:
            os.link(staging, destination)
    finally:
        staging.unlink(missing_ok=True)


def _page(rows, limit, key):
    return {"items": rows[:limit], "next_cursor": key(rows[limit - 1]) if len(rows) > limit else None}


def _pagination(limit, cursor):
    if type(limit) is not int or limit < 1:
        raise ValueError("limit must be a positive integer")
    if cursor is not None:
        _sha256(cursor, "cursor")


def _point_covers(point, expected):
    if not expected:
        return True
    if not isinstance(point, dict):
        return False
    values = {**point, **_object(point.get("coordinates", {}), "metric coordinates")}
    names = {name.casefold(): value for name, value in values.items()}
    for name, expected_value in expected.items():
        possible = (name.casefold(), name.casefold() + "_v")
        value = next((names[key] for key in possible if key in names), None)
        if type(expected_value) in {int, float}:
            try:
                if value is None or type(value) is bool or not math.isclose(
                    float(value), expected_value, rel_tol=1e-10, abs_tol=1e-15
                ):
                    return False
            except (OverflowError, TypeError, ValueError):
                return False
        elif value != expected_value or not any(key in names for key in possible):
            return False
    return True


def _match_sweep_points(cases, points):
    """Assign distinct measured points even when several cases overlap."""
    point_by_case, case_by_point = {}, {}
    for index in range(len(cases)):
        queue, seen_cases, reached = [index], {index}, {}
        available = None
        for case in queue:
            for point, payload in enumerate(points):
                if point in reached or not _point_covers(payload, cases[case]):
                    continue
                reached[point] = case
                owner = case_by_point.get(point)
                if owner is None:
                    available = point
                    break
                if owner not in seen_cases:
                    queue.append(owner)
                    seen_cases.add(owner)
            if available is not None:
                break
        if available is None:
            return False
        while available is not None:
            case = reached[available]
            previous = point_by_case.get(case)
            point_by_case[case] = available
            case_by_point[available] = case
            available = previous
    return True


def _require_sweep_points(test, rows, receipt, vdd):
    sweep = _object(test["sweep"], "test sweep")
    cases = [_object(point, "sweep case") for point in _array(sweep.get("cases", [{}]), "sweep cases")]
    values = _array(sweep.get("values", []), "sweep values")
    if not cases:
        raise ValueError(f"Sweep {test['id']} requires at least one case")
    coverage = _object(receipt.get("sweep_coverage", {}), "native sweep coverage")
    # A trusted producer can attest an aggregate measurement of the indexed
    # axis. The attestation must identify the exact frozen sweep.
    aggregate = coverage.get(test["id"]) == digest(sweep)
    if values and not aggregate:
        axis = _label(sweep.get("axis"), "sweep axis")
        if len(cases) * len(values) > len(rows):
            raise ValueError(f"Receipt lacks sweep points for {test['id']}")
        if sweep.get("voltage_mode") == "vdd_fraction":
            values = [float(_decimal(value, "sweep voltage fraction", zero=True) * Decimal(str(vdd)))
                      for value in values]
        cases = [{**case, axis: value} for case in cases for value in values]
    if len(cases) > len(rows) or not _match_sweep_points(cases, [row["point"] for row in rows]):
        raise ValueError(f"Receipt lacks sweep points for {test['id']}")


def _passed_tests(skeleton, receipt, metrics, vdd, scope, *, historical=False):
    results = _object(receipt.get("test_results"), "test results")
    required = [test for test in skeleton["contract"]["tests"] if test["required"]
                and not (scope == "electrical_baseline" and test["analysis"] in _PHYSICAL_ANALYSES)]
    if not any(test["analysis"] in _NATIVE_ANALYSES for test in required) and not historical and scope == "electrical_baseline":
        raise ValueError("Electrical baseline requires a native analysis in the topology contract")
    if historical and any(results.get(analysis) != "passed" for analysis in ("Connectivity", "ERC", "DC")):
        raise ValueError("Historical baseline requires passed Connectivity, ERC and DC evidence")
    missing = [test["id"] for test in required if results.get(test["id"]) != "passed"]
    if missing:
        raise ValueError("Receipt lacks passed tests: " + ", ".join(missing))
    metric_groups = {}
    for row in metrics:
        metric_groups.setdefault((row["test_id"], row["metric_id"]), []).append(row)
    for test in required:
        if test["sweep"] and not test["checks"]:
            raise ValueError(f"Required sweep {test['id']} has no measurement checks")
        for check in test["checks"]:
            rows = metric_groups.get((test["id"], check["id"]), ())
            limits = check["limits"]
            if (limits is not None or test["sweep"]) and (not rows or any(
                row["value"] is None or row["status"] not in {"passed", "measured"}
                or check["unit"] is not None and row["unit"] != check["unit"]
                or limits is not None and not measure_limit(row["value"], limits)[0] for row in rows
            )):
                raise ValueError(f"Receipt does not meet {test['id']}/{check['id']} limits")
            if test["sweep"]:
                _require_sweep_points(test, rows, receipt, vdd)


def _snapshot_summary(snapshot):
    return {key: snapshot[key] for key in ("id", "skeleton_id", "pdk_id", "stack", "vdd_v",
                                            "verification_tier", "verification_scope", "provenance")}


def _compact_metric_range(lo: float, hi: float, unit: str) -> str:
    suffix = f" {unit}" if unit else ""
    if lo == hi:
        return f"{lo:.4g}{suffix}"
    return f"{lo:.4g}..{hi:.4g}{suffix}"


def _concise_summary(text: str | None, max_chars: int = 80) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars - 3].rstrip() + "..."


def _search_summary(skeleton, snapshots, *, include_devices=False):
    verified = [row for row in snapshots if row["verification_tier"] == "verified"]
    reference = verified[0] if verified else (snapshots[0] if snapshots else None)
    metrics = []
    compact_metrics = {}
    for snapshot in verified:
        ranges = {}
        for row in snapshot["achieved_metrics"]:
            if row["status"] in {"passed", "measured"} and row["value"] is not None:
                key = (row["test_id"], row["metric_id"], row["unit"])
                ranges.setdefault(key, []).append(row["value"])
        for (test, metric, unit), values in sorted(ranges.items()):
            lo, hi = min(values), max(values)
            if include_devices:
                metrics.append({"snapshot_id": snapshot["id"], "test_id": test, "metric_id": metric,
                                "unit": unit, "min": lo, "max": hi, "points": len(values)})
            elif metric not in compact_metrics:
                compact_metrics[metric] = _compact_metric_range(lo, hi, unit)
    summary = {
        **{key: skeleton[key] for key in ("id", "name", "family", "pins")},
        "tags": list(skeleton.get("tags") or []),
        "summary": _concise_summary(skeleton.get("description")),
        "device_count": len(skeleton["devices"]),
        "verified_pdks": sorted({row["pdk_id"] for row in verified}),
        "verified_snapshots": [{key: row[key] for key in ("id", "pdk_id", "stack", "vdd_v", "verification_scope")}
                               for row in verified],
        "key_achieved_metrics": metrics if include_devices else compact_metrics,
    }
    if include_devices:
        masters = reference.get("device_masters", {}) if reference else {}
        summary["device_summary"] = [
            {"id": device["id"], "role": device["role"], "device_kind": device["device_kind"],
             "terminals": device["terminals"], "master": masters.get(device["id"])}
            for device in skeleton["devices"]
        ]
    return summary


_QUERY_STOPWORDS = frozenset({"the", "a", "an", "of", "for", "with", "and", "or", "in", "to", "on", "by"})
_PHRASE_SYNONYMS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:two|2)[\s_-]+stage\b"), "2stage"),
    (re.compile(r"\bop[\s_-]+amp\b"), "opamp"),
    (re.compile(r"\bfolded[\s_-]+cascode\b"), "folded_cascode"),
    (re.compile(r"\btelescopic[\s_-]+cascode\b"), "telescopic_cascode"),
    (re.compile(r"\bfully[\s_-]+differential\b"), "fully_differential"),
    (re.compile(r"\bcommon[\s_-]+mode[\s_-]+feedback\b"), "cmfb"),
    (re.compile(r"\bdouble[\s_-]+tail\b"), "double_tail"),
    (re.compile(r"\bcurrent[\s_-]+mirror\b"), "current_mirror"),
    (re.compile(r"\bgain[\s_-]+boost(?:ed)?\b"), "gain_boosted"),
    (re.compile(r"\brail[\s_-]+to[\s_-]+rail\b"), "rail_to_rail"),
    (re.compile(r"\bcharge[\s_-]+pump\b"), "charge_pump"),
    (re.compile(r"\bband[\s_-]+gap\b"), "bandgap"),
    (re.compile(r"\bsample[\s_-]+(?:and[\s_-]+)?hold\b"), "sample_hold"),
    (re.compile(r"\bphase[\s_-]+detector\b"), "phase_detector"),
    (re.compile(r"\bstrong[\s_-]+arm\b"), "strongarm"),
)
_TOKEN_EXPANSIONS: dict[str, tuple[str, ...]] = {
    "opamp": ("opamp", "operational", "amplifier", "amp", "ota"),
    "operational": ("operational", "opamp", "amplifier", "ota"),
    "amplifier": ("amplifier", "amp", "opamp", "ota"),
    "amp": ("amp", "amplifier", "opamp", "ota"),
    "ota": ("ota", "opamp", "amplifier", "operational", "transconductance"),
    "2stage": ("2stage", "2stg", "two", "stage"),
    "2stg": ("2stg", "2stage", "two", "stage"),
    "twostage": ("twostage", "2stage", "2stg", "two", "stage"),
    "diff": ("diff", "differential"),
    "differential": ("differential", "diff"),
    "fd": ("fd", "fully_differential", "differential"),
    "fc": ("fc", "folded_cascode", "folded", "cascode"),
    "folded": ("folded", "folded_cascode", "fc"),
    "tel": ("tel", "telescopic", "telescopic_cascode"),
    "telescopic": ("telescopic", "telescopic_cascode", "tel"),
    "cascode": ("cascode", "cascoded"),
    "cascoded": ("cascoded", "cascode"),
    "miller": ("miller",),
    "bgr": ("bgr", "bandgap"),
    "bandgap": ("bandgap", "bgr"),
    "comp": ("comp", "comparator"),
    "comparator": ("comparator", "comp"),
    "ldo": ("ldo", "regulator"),
    "regulator": ("regulator", "ldo"),
    "vref": ("vref", "reference", "bandgap", "bgr"),
    "inv": ("inv", "inverter"),
    "inverter": ("inverter", "inv"),
    "osc": ("osc", "oscillator", "vco"),
    "oscillator": ("oscillator", "osc", "vco"),
    "vco": ("vco", "oscillator", "osc"),
    "div": ("div", "divider"),
    "divider": ("divider", "div"),
    "filt": ("filt", "filter"),
    "filter": ("filter", "filt"),
    "buf": ("buf", "buffer"),
    "buffer": ("buffer", "buf"),
    "tia": ("tia", "transimpedance"),
    "ina": ("ina", "instrumentation"),
    "csa": ("csa", "charge", "sensitive"),
    "cmfb": ("cmfb",),
    "r2r": ("r2r", "rail_to_rail", "rail"),
    "ota5t": ("ota5t", "ota", "5t", "five"),
    "5t": ("5t", "ota5t", "five"),
}


def _extract_search_tokens(text: str) -> set[str]:
    lowered = text.casefold()
    tokens = set(_WORD.findall(lowered))
    for pattern, canonical in _PHRASE_SYNONYMS:
        if pattern.search(lowered):
            tokens.add(canonical)
    return tokens


def _normalize_phrase(text: str) -> str:
    return " ".join(_WORD.findall(text.casefold()))


def _parse_search_query(query: str | None) -> dict:
    stripped = (query or "").strip()
    if not stripped:
        return {"exact_key": "", "meaningful": [], "raw_tokens": [], "phrase": "", "phrase_tags": []}
    lowered = stripped.casefold()
    exact_key = lowered if not any(ch.isspace() for ch in stripped) else ""
    raw_tokens = _WORD.findall(lowered)
    dedup = list(dict.fromkeys(raw_tokens))
    meaningful = [tok for tok in dedup if tok not in _QUERY_STOPWORDS] or dedup
    phrase_tags = [canonical for pattern, canonical in _PHRASE_SYNONYMS if pattern.search(lowered)]
    return {
        "exact_key": exact_key,
        "meaningful": meaningful,
        "raw_tokens": raw_tokens,
        "phrase": " ".join(raw_tokens),
        "phrase_tags": phrase_tags,
    }


def _score_topology_match(
    parsed_query: dict,
    *,
    name: str,
    family: str,
    tags: list[str] | tuple[str, ...],
    description: str,
    extra_texts: list[str] | tuple[str, ...] = (),
    item_id: str = "",
    verified_count: int = 0,
    source_bonus: int = 0,
) -> dict | None:
    meaningful = parsed_query["meaningful"]
    if not meaningful:
        return None
    name_tokens = _extract_search_tokens(name)
    family_tokens = _extract_search_tokens(family)
    tags_text = " ".join(tags)
    tag_tokens = _extract_search_tokens(tags_text)
    desc_tokens = _extract_search_tokens(description)
    extra_tokens = _extract_search_tokens(" ".join(extra_texts))
    all_tokens = name_tokens | family_tokens | tag_tokens | desc_tokens | extra_tokens

    exact_key = parsed_query["exact_key"]
    exact_hit = 1 if exact_key and exact_key in {name.casefold(), item_id.casefold()} else 0

    direct_matched: list[str] = []
    synonym_matched: list[str] = []
    field_score = 0.0
    field_sets = (
        (name_tokens, 4.0),
        (family_tokens, 3.0),
        (tag_tokens, 2.0),
        (desc_tokens, 1.0),
        (extra_tokens, 0.5),
    )

    for qt in meaningful:
        if qt in all_tokens:
            direct_matched.append(qt)
            token_score = sum(weight for fset, weight in field_sets if qt in fset)
            field_score += token_score
            continue
        syns = tuple(s for s in _TOKEN_EXPANSIONS.get(qt, ()) if s != qt)
        if syns and any(s in all_tokens for s in syns):
            synonym_matched.append(qt)
            syn_score = sum(weight for fset, weight in field_sets if any(s in fset for s in syns))
            field_score += syn_score * 0.35

    matched_terms = [*direct_matched, *synonym_matched]
    if not exact_hit and not matched_terms:
        return None

    phrase = parsed_query["phrase"]
    phrase_hit = 0
    if len(parsed_query["raw_tokens"]) >= 2 and phrase:
        norm_fields = (
            _normalize_phrase(name),
            _normalize_phrase(family),
            _normalize_phrase(tags_text),
            _normalize_phrase(description),
        )
        if any(phrase in nf for nf in norm_fields):
            phrase_hit = 1

    core_tokens = name_tokens | family_tokens | tag_tokens | desc_tokens
    for ptag in parsed_query["phrase_tags"]:
        if ptag in core_tokens:
            field_score += 1.5

    coverage = len(matched_terms) / len(meaningful)
    has_verified = 1 if verified_count > 0 else 0
    numeric_score = round(
        exact_hit * 100.0
        + len(matched_terms) * 10.0
        + len(direct_matched) * 4.0
        + phrase_hit * 6.0
        + field_score
        + has_verified * 1.0,
        4,
    )
    rank = (
        exact_hit,
        len(matched_terms),
        len(direct_matched),
        phrase_hit,
        round(field_score, 4),
        has_verified,
        verified_count,
        source_bonus,
    )
    return {
        "rank": rank,
        "exact_hit": bool(exact_hit),
        "match_score": numeric_score,
        "matched_terms": matched_terms,
        "direct_terms": direct_matched,
        "coverage": round(coverage, 4),
    }


def _annotate_width_convention(skeleton, sizing):
    """Expose MOS widths as per-finger and total values for DSH consumers."""
    result = deepcopy(sizing)
    devices = {device["id"]: device for device in skeleton["devices"]}
    rows = result.get("concrete_w_l_fingers", {})
    for device_id, row in rows.items():
        if devices.get(device_id, {}).get("device_kind") not in _MOS or not isinstance(row, dict):
            continue
        width, fingers, multiplier = row.get("w_m"), row.get("fingers"), row.get("m", 1)
        if isinstance(width, (int, float)) and isinstance(fingers, int) and isinstance(multiplier, int):
            row.update(finger_width_m=width, total_width_m=width * fingers * multiplier,
                       width_convention="per_finger")
    return result


class TopologyLibrary:
    """SQLite catalog. Configure data_dir with the engine-owned runs directory.

    In the absence of an explicit db_path, the store is data_dir/topologies.sqlite3.
    seed_dir defaults to the repository's configs/topologies directory. Set it
    explicitly when deploying the module separately from the JSON packs.
    Lookups initialize seeds on first use. Learning only accepts a run ID,
    resolved in the configured data_dir.
    """

    def __init__(self, db_path: Path | str | None = None, *, data_dir: Path | str | None = None,
                 seed_dir: Path | str | None = None, target_profile=None, receipt_verifier=None, host_id="local"):
        if db_path is None and data_dir is None:
            raise ValueError("Provide a topology db_path or data_dir")
        self.path = Path(db_path if db_path is not None else Path(data_dir) / "topologies.sqlite3").resolve()
        self.data_dir = Path(data_dir).resolve() if data_dir is not None else self.path.parent
        self.seed_dir = Path(seed_dir) if seed_dir is not None else DEFAULT_SEED_DIR
        self.v1_backup_path = self.path.with_name(self.path.name + ".v1.bak")
        self.target_profile = target_profile
        self.receipt_verifier = receipt_verifier
        self.host_id = host_id
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._seeded = False
        with self._connect() as db:
            self._enable_wal(db)
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version != _SCHEMA_VERSION:
                db.execute("BEGIN IMMEDIATE")
                self._migrate(db, db.execute("PRAGMA user_version").fetchone()[0])

    @staticmethod
    def _enable_wal(db):
        # Concurrent first opens can return SQLITE_BUSY immediately while
        # upgrading the journal, even with a busy timeout configured.
        deadline = time.monotonic() + 30
        while True:
            try:
                if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                    raise ValueError("Topology catalog requires SQLite WAL journaling")
                return
            except sqlite3.OperationalError as exc:
                if exc.sqlite_errorcode not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    def _migrate(self, db, version):
        if version == _SCHEMA_VERSION:
            return
        if version == 0:
            for statement in _SCHEMA:
                db.execute(statement)
        elif version == 1:
            # A separate read connection backs up the exact committed state
            # while BEGIN IMMEDIATE excludes other writers.
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=30)) as reader:
                _backup(reader, self.v1_backup_path, replace=True)
        else:
            raise ValueError(f"Unsupported topology schema version {version}")
        for statement in _SCHEMA_V2:
            db.execute(statement)
        if version == 1:
            for row in db.execute("SELECT sha256, content FROM topologies ORDER BY sha256"):
                for source in db.execute("SELECT source_kind, provenance FROM topology_sources "
                                         "WHERE topology_sha256=? ORDER BY id", (row["sha256"],)):
                    self._link_legacy(db, row["sha256"], json.loads(row["content"]),
                                      source["source_kind"], json.loads(source["provenance"]))
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise ValueError("Topology migration contains broken foreign keys")
        db.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")

    @classmethod
    def from_settings(cls, settings):
        """Use the service's data directory and configured project assets."""
        seed_dir = settings.root / "configs" / "topologies"
        return cls(data_dir=settings.data_dir, seed_dir=seed_dir if seed_dir.is_dir() else None,
                   target_profile=getattr(settings, "topology_target_profile", None)
                   or partial(_default_target_profile, settings=settings),
                   receipt_verifier=getattr(settings, "topology_receipt_verifier", None),
                   host_id=getattr(settings, "effective_host_id", None) or getattr(settings, "ssh_alias", None) or "local")

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.path, timeout=30)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db

    def export_v2(self, destination: Path | str) -> Path:
        """Export a complete, independently reopenable v2 catalog before rollback."""
        self._ensure_seeds()
        destination = Path(destination).resolve()
        with self._connect() as db:
            _backup(db, destination)
        return destination

    @staticmethod
    def _store_bundle(db, bundle):
        skeleton = bundle["skeleton"]
        db.execute("INSERT INTO topology_skeletons VALUES (?, ?, ?, ?) ON CONFLICT(id) DO NOTHING",
                   (skeleton["id"], skeleton["name"].casefold(), skeleton["family"], _encode(skeleton)))
        for snapshot in bundle["snapshots"]:
            snapshot_id = snapshot["id"]
            previous = db.execute("SELECT content FROM process_snapshots WHERE id=?", (snapshot_id,)).fetchone()
            prior = json.loads(previous["content"]) if previous else None
            tier = snapshot["verification_tier"]
            if prior is None or (tier == "verified" and _VERIFICATION_SCOPES.index(snapshot["verification_scope"])
                                 > _VERIFICATION_SCOPES.index(prior["verification_scope"])):
                db.execute("""INSERT INTO process_snapshots VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET content=excluded.content""",
                           (snapshot_id, skeleton["id"], snapshot["pdk_id"], snapshot["stack"],
                            snapshot["vdd_v"], _encode(snapshot)))
            provenance = snapshot["provenance"]
            source_id = digest([snapshot_id, {key: value for key, value in provenance.items()
                                              if key not in _REVIEW_FIELDS}])
            db.execute("INSERT INTO snapshot_sources VALUES (?, ?, ?) ON CONFLICT(id) DO NOTHING",
                       (source_id, snapshot_id, _encode(provenance)))

    @staticmethod
    def _link_legacy(db, sha, topology, source_kind, provenance, bundle=None):
        bundle = bundle if bundle is not None else _legacy_bundle(topology, provenance, source_kind=source_kind)
        TopologyLibrary._store_bundle(db, bundle)
        skeleton_id = bundle["skeleton"]["id"]
        snapshot_id = bundle["snapshots"][0]["id"] if bundle["snapshots"] else None
        db.execute("""INSERT INTO topology_legacy_links VALUES (?, ?, ?)
            ON CONFLICT(legacy_sha) DO UPDATE SET snapshot_id=excluded.snapshot_id
            WHERE topology_legacy_links.skeleton_id=excluded.skeleton_id
            AND topology_legacy_links.snapshot_id IS NULL""", (sha, skeleton_id, snapshot_id))
        db.execute("INSERT INTO topology_legacy_variants VALUES (?, ?) ON CONFLICT DO NOTHING", (sha, skeleton_id))

    @staticmethod
    def _activate(db, topology, source_kind, provenance, *, bundle=None):
        sha = digest(topology)
        db.execute("INSERT INTO topologies VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(sha256) DO NOTHING",
                   (sha, topology["name"].casefold(), topology["family"], topology["pdk"],
                    len(topology["pins"]), _encode(topology)))
        receipt = digest([sha, source_kind, provenance])
        db.execute("INSERT INTO topology_sources VALUES (?, ?, ?, ?) ON CONFLICT(id) DO NOTHING",
                   (receipt, sha, source_kind, _encode(provenance)))
        TopologyLibrary._link_legacy(db, sha, topology, source_kind, provenance, bundle)
        return sha

    @staticmethod
    def _result(db, row, primary=None):
        sources = [{"source_kind": item["source_kind"], "provenance": json.loads(item["provenance"])}
                   for item in db.execute("""SELECT source_kind, provenance FROM topology_sources
                       WHERE topology_sha256=? ORDER BY CASE source_kind WHEN 'learned_verified_run' THEN 0
                       WHEN 'user_verified_import' THEN 1 ELSE 2 END, id""", (row["sha256"],))]
        return {**json.loads(row["content"]), "content_sha256": row["sha256"], "status": "active",
                **(primary or sources[0]), "sources": sources}

    def _active_target(self, target, *, required=False):
        provider = self.target_profile or _default_target_profile
        try:
            active = _target(provider(target["pdk_id"], target["stack"], target["vdd_v"]))
        except (ValueError, KeyError, OSError) as exc:
            raise TopologyConflict(f"Target admission changed or is unavailable: {exc}") from exc
        if required and active["admission_sha256"] is None:
            raise TopologyConflict("Current target admission cannot be rechecked")
        if active != target:
            raise TopologyConflict("Target config, admission, or device rules changed")

    def _native_receipt(self, receipt, payload):
        """Trust an engine-collected artifact only through its owning native job."""
        ref = _object(receipt.get("receipt_ref"), "native receipt reference")
        if ref.get("kind") != "topology_receipt" or receipt.get("run_id") != ref.get("run_id"):
            raise ValueError("Native topology receipt kind or run identity differs")
        state_path = self.data_dir / "state.sqlite3"
        try:
            with closing(sqlite3.connect(state_path.as_uri() + "?mode=ro", uri=True, timeout=30)) as ledger:
                ledger.row_factory = sqlite3.Row

                def job(job_id):
                    row = ledger.execute("SELECT run_id, status, input_hash, observation FROM jobs WHERE id=?",
                                         (job_id,)).fetchone()
                    if row is None or row["status"] != "succeeded" or row["run_id"] != ref["run_id"]:
                        raise ValueError("Topology evidence lacks a successful producer in the same run")
                    seen = _json(row["observation"]) if row["observation"] else {}
                    if (seen.get("evidence_level"), seen.get("execution_status")) != ("native", "succeeded"):
                        raise ValueError("Topology evidence producer did not complete natively")
                    if job_id == ref["job_id"] and (
                        seen.get("verification_status") != "passed" or seen.get("data", {}).get("topology_receipt") != ref
                    ):
                        raise ValueError("Native producer did not authorize this topology receipt")
                    return row

                settings = SimpleNamespace(data_dir=self.data_dir, ssh_alias=self.host_id)
                root = collected_artifact_root(settings, ref, lookup=job)
                content = _json(_checked_bytes(root, ref["path"], expected=ref))
                if content != {**payload, "receipt_sha256": receipt["receipt_sha256"]}:
                    raise ValueError("Topology receipt differs from the collected native receipt")
                for artifact in receipt["artifact_refs"]:
                    root = collected_artifact_root(settings, artifact, lookup=job)
                    _checked_bytes(root, artifact["path"], expected=artifact, limit=None)
        except (OSError, KeyError, TypeError, sqlite3.Error, ValidationError) as exc:
            raise ValueError(f"Unable to verify collected native receipt: {exc}") from exc

    def _verified_snapshot(self, skeleton, snapshot, receipt, *, packaged=False, historical=False):
        receipt = _object(receipt, "native verification receipt")
        receipt_sha = _sha256(receipt.get("receipt_sha256"), "receipt SHA-256")
        payload = {key: value for key, value in receipt.items() if key not in {"receipt_sha256", "receipt_ref"}}
        _encode(payload)
        if digest(payload) != receipt_sha:
            raise ValueError("Topology receipt SHA-256 differs from its payload")
        for name, expected in topology_receipt_binding(skeleton, snapshot).items():
            if _sha256(expected, name) != payload.get(name):
                raise ValueError(f"Topology receipt {name} differs from its bound input")
        _sha256(receipt.get("tb_sha256"), "native testbench")
        if snapshot["provenance"].get("contract_sha256") != receipt["contract_sha256"]:
            raise ValueError("Snapshot provenance refers to a different contract")
        section = receipt.get("model_section")
        prior_section = snapshot["provenance"].get("model_section")
        if section is not None and prior_section not in (None, section):
            raise ValueError("Snapshot model section differs from the native receipt")
        tool = _label(receipt.get("tool_build"), "native tool build")
        scope = receipt.get("verification_scope")
        if (scope not in _VERIFICATION_SCOPES[1:] or historical and scope != "electrical_baseline"
                or (receipt.get("execution_status"), receipt.get("verification_status"), receipt.get("evidence_level"))
                != ("succeeded", "passed", "native") or receipt.get("termination_verified") is not True
                or type(receipt.get("exit_code")) is not int or receipt["exit_code"] != 0):
            raise ValueError("Receipt does not prove a passed native execution at the requested scope")
        if not snapshot["stack"] or snapshot["vdd_v"] is None:
            raise ValueError("Verified snapshots require an explicit stack and VDD")
        for device in skeleton["devices"]:
            device_id = device["id"]
            if not snapshot["device_masters"].get(device_id, {}).get("lib"):
                raise ValueError(f"Verified snapshot lacks the native master for {device_id}")
            if device["device_kind"] in _MOS and not all(
                snapshot["concrete_w_l_fingers"].get(device_id, {}).get(field)
                for field in ("w_m", "l_m", "fingers", "m")
            ):
                raise ValueError(f"Verified snapshot lacks concrete MOS dimensions for {device_id}")
        metrics = _metrics(receipt.get("achieved_metrics", []))
        if metrics != snapshot["achieved_metrics"]:
            raise ValueError("Snapshot measurements differ from the native receipt")
        _passed_tests(skeleton, receipt, metrics, snapshot["vdd_v"], scope, historical=historical)
        artifacts = _array(receipt.get("artifact_refs"), "native artifact references")
        hashes = {_sha256(_object(ref, "native artifact").get("sha256"), "native artifact hash") for ref in artifacts}
        if not hashes or any(row["evidence_sha256"] not in hashes for row in metrics):
            raise ValueError("Receipt lacks native evidence for the snapshot measurements")
        if packaged:
            if historical or scope != "electrical_baseline" or receipt.get("source_kind") != "release":
                raise ValueError("Packaged release receipts certify an electrical baseline")
            _sha256(receipt.get("native_receipt_sha256"), "published native receipt")
        elif self.receipt_verifier is not None:
            if self.receipt_verifier(receipt) is not True:
                raise ValueError("Site verifier did not confirm this native receipt")
        else:
            self._native_receipt(receipt, payload)
        if scope in {"verified_stage_set", "full_flow_signoff"}:
            _, _, proof, _ = self._read_run(receipt.get("run_id"))
            design = proof["design"]
            if (proof["source_sha256"], design["revision_sha256"], design["pdk"], design["stack"]) != (
                receipt["source_sha256"], receipt.get("design_sha256"), snapshot["pdk_id"], snapshot["stack"]
            ):
                raise ValueError("Receipt does not refer to the same published design revision")
            if scope == "full_flow_signoff" and (proof["stages"].keys() != _FLOW_STAGES
                                                or not proof.get("signoff_bundle")
                                                or proof["signoff_bundle"]["manifest_sha256"]
                                                != receipt.get("signoff_bundle_sha256")):
                raise ValueError("Full-flow signoff requires all seven stages and a verified bundle")
        provenance = {key: value for key, value in snapshot["provenance"].items()
                      if key not in _REVIEW_FIELDS | {"run_id", "observed_at", "model_section"}}
        provenance.update(receipt_sha256=receipt_sha, tb_sha256=receipt["tb_sha256"], tool_build=tool,
                          artifact_refs=artifacts, source_kind="release" if packaged else
                          ("user_verified_import" if historical else "native_seed_validation"))
        for field in ("run_id", "approved_by", "observed_at"):
            if receipt.get(field) is not None:
                provenance[field] = _label(receipt[field], field)
        if section is not None:
            provenance["model_section"] = _label(section, "native model section")
        return {**snapshot, "provenance": provenance, "verification_scope": scope, "verification_tier": "verified"}

    @staticmethod
    def _snapshot_receipt(receipt, snapshot, count):
        if receipt is None:
            return None
        if "receipt_sha256" in receipt:
            if count == 1 or receipt.get("snapshot_sha256") == digest(_snapshot_input(snapshot)):
                return receipt
            return None
        return receipt.get(snapshot["id"])

    def _prepare_seed_bundle(self, raw, receipt, *, packaged=False):
        bundle = normalize_topology_bundle(raw)
        from .topology_seed_validation import validate_bulk_connectivity
        validate_bulk_connectivity(bundle)
        if receipt is not None:
            _object(receipt, "seed receipt")
        snapshot_count = len(bundle["snapshots"])
        used = False
        for index, snapshot in enumerate(bundle["snapshots"]):
            signed = self._snapshot_receipt(receipt, snapshot, snapshot_count)
            if signed is not None:
                _object(signed, "seed receipt")
                used = True
                release = packaged or self._is_packaged_receipt(signed, snapshot, snapshot_count)
                bundle["snapshots"][index] = self._verified_snapshot(bundle["skeleton"], snapshot, signed,
                                                                     packaged=release)
            elif snapshot["verification_tier"] == "verified":
                raise ValueError("Verified seed requires a bound native or packaged release receipt")
            else:
                bundle["snapshots"][index] = {**snapshot, "verification_scope": "structural"}
        if receipt and not used:
            raise ValueError("Seed receipt does not correspond to a process snapshot")
        return bundle

    def _is_packaged_receipt(self, receipt, snapshot, count):
        if receipt.get("source_kind") != "release":
            return False
        for path in self.seed_dir.glob("*.json"):
            doc = _json(_read_local(path))
            if (doc.get("schema_version") == 2
                    and self._snapshot_receipt(doc.get("receipts", doc.get("receipt")), snapshot, count) == receipt):
                return True
        return False

    def register_seed_bundle(self, bundle, receipt=None) -> TopologyBundleV2:
        """Register v2 structure and snapshots, deriving verification from the receipt.

        Package releases bind a receipt in the configured seed directory.
        Site receipts come from a native ledger artifact or an injected server
        verifier that rechecks independent evidence. The collector publishes
        topology_receipt in the native job's observation data. A bundle can
        provide one receipt or a map keyed by snapshot ID.

        A producer reporting aggregate sweep metrics must attest full coverage
        in sweep_coverage, keyed by test ID with the canonical SHA-256 of each
        covered test's sweep declaration.
        """
        # Packaged release files carry a signed receipt beside the bundle. Native
        # validation receipts remain explicit so a mutable in-memory object
        # cannot silently self-certify on retry.
        if receipt is None:
            candidate = bundle.get("receipts", bundle.get("receipt"))
            if isinstance(candidate, dict) and candidate.get("source_kind") == "release":
                receipt = candidate
        bundle = self._prepare_seed_bundle(bundle, receipt)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._store_bundle(db, bundle)
            bundle["snapshots"] = [
                json.loads(db.execute("SELECT content FROM process_snapshots WHERE id=?", (row["id"],)).fetchone()[0])
                for row in bundle["snapshots"]
            ]
        return bundle

    def ensure_seeded(self):
        """Register all seed files and return the v1 content keys for legacy callers."""
        entries, bundles = [], []
        paths = sorted(self.seed_dir.glob("*.json"))
        if not paths and self.seed_dir == DEFAULT_SEED_DIR:
            raise FileNotFoundError(f"No built-in topology seeds in {self.seed_dir}. "
                                    "Pass seed_dir with the repository's configs/topologies JSON files.")
        for path in paths:
            raw = _read_local(path)
            doc = _json(raw)
            version = doc.get("schema_version")
            if type(version) is int and version == 2:
                bundles.append(self._prepare_seed_bundle(doc, doc.get("receipts", doc.get("receipt")), packaged=True))
                continue
            if type(version) is not int or version != 1:
                raise ValueError(f"Unsupported topology seed schema version in {path.name}")
            sheet = _sheet([_pin(pin) for pin in doc["pins"]], [_device(device) for device in doc["devices"]],
                           doc.get("parameters", {}), seed=True)
            topology = self._topology(doc["name"], sheet, _pdk(doc["pdk"]), doc["tags"],
                                      doc["verification_contract"], family=doc["family"],
                                      description=doc["description"])
            provenance = {**_object(doc["provenance"], "seed provenance"), "seed": path.name,
                          "source_sha256": hashlib.sha256(raw).hexdigest()}
            entries.append((topology, provenance))
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            keys = [self._activate(db, topology, "builtin_seed", provenance) for topology, provenance in entries]
            for bundle in bundles:
                self._store_bundle(db, bundle)
        self._seeded = True
        return keys

    def _ensure_seeds(self):
        if not self._seeded:
            self.ensure_seeded()

    def _topology(self, name, sheet, pdk, tags, contract, *, family=None, description=""):
        inferred, inferred_pins, inferred_devices = _classify(sheet)
        for pin in sheet["pins"]:
            if pin["role"] == pin["direction"] and pin["net"] in inferred_pins:
                pin["role"] = inferred_pins[pin["net"]]
        for device in sheet["devices"]:
            if device["role"] == "unspecified" and device["name"] in inferred_devices:
                device["role"] = inferred_devices[device["name"]]
        family = inferred if family is None else _label(family, "family").casefold()
        if contract is None:
            if family in _FAMILY_SEEDS:
                seed = self.seed_dir / f"{_FAMILY_SEEDS[family]}.json"
                if not seed.is_file():
                    raise FileNotFoundError(f"Missing verification template {seed}. "
                                            "Pass seed_dir with the JSON packs or supply a contract.")
                seed_doc = _json(_read_local(seed))
                if "verification_contract" in seed_doc:
                    contract = seed_doc["verification_contract"]
                elif isinstance(seed_doc.get("skeleton"), dict) and isinstance(seed_doc["skeleton"].get("contract"), dict):
                    tests = seed_doc["skeleton"]["contract"].get("tests") or []
                    contract = {"checks": [
                        {"id": test["id"], "analysis": test["analysis"],
                         "description": f"Run topology test {test['id']}."}
                        for test in tests
                    ]}
            if contract is None:
                contract = {"checks": [{"id": "pin_connectivity", "analysis": "Connectivity",
                                        "description": "Review the ordered interface and device terminal connectivity."}]}
        return {"schema_version": 1, "name": _label(name, "topology name"), "family": family,
                "pdk": pdk, "tags": _names(tags, "tags"), "description": description,
                **sheet, "verification_contract": _contract(contract)}

    def get(self, name_or_sha256: str) -> dict | None:
        """Look up exact content or an unambiguous case-insensitive name."""
        key = _label(name_or_sha256, "topology key").casefold()
        self._ensure_seeds()
        with self._connect() as db:
            if _SHA.fullmatch(key):
                rows = db.execute("SELECT * FROM topologies WHERE sha256=?", (key,)).fetchall()
                if not rows:
                    rows = db.execute("SELECT * FROM topologies WHERE name_key=? LIMIT 2", (key,)).fetchall()
            else:
                rows = db.execute("SELECT * FROM topologies WHERE name_key=? LIMIT 2", (key,)).fetchall()
            if len(rows) > 1:
                raise ValueError("Topology name is ambiguous. Use its content SHA-256.")
            return self._result(db, rows[0]) if rows else None

    def search(self, query="", *, family=None, pdk=None, pin_count=None, pin_roles=(), device_classes=(),
               required_analyses=(), tags=(), source_kind=None, limit=50, portable_fallback=False) -> list[dict]:
        """Match requested filters and surface the matching provenance when filtering by source."""
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        if pin_count is not None and (type(pin_count) is not int or pin_count < 1):
            raise ValueError("pin_count must be a positive integer")
        if not isinstance(query, str):
            raise ValueError("query must be a string")
        parsed_query = _parse_search_query(query)
        has_query = bool(parsed_query["meaningful"])
        requested = {key: set(_names(values, key)) for key, values in {
            "pin roles": pin_roles, "device classes": device_classes, "analyses": required_analyses, "tags": tags
        }.items()}
        normalized_pdk = _pdk(pdk) if pdk is not None else None
        fields = {"family": _label(family, "family").casefold() if family is not None else None,
                  "pdk": normalized_pdk, "pin_count": pin_count}
        fields = {key: value for key, value in fields.items() if value is not None}
        where = " AND ".join(f"{key}=?" for key in fields) if fields else "1"
        self._ensure_seeds()
        results = []
        scored = []
        with self._connect() as db:
            for row in db.execute(f"SELECT * FROM topologies WHERE {where} ORDER BY name_key, sha256",
                                  tuple(fields.values())):
                doc = json.loads(row["content"])
                devices = [device for sheet in (doc, *doc.get("subcircuits", {}).values())
                           for device in sheet["devices"]]
                facets = {"pin roles": [pin["role"] for pin in doc["pins"]],
                          "device classes": [device["class"] for device in devices],
                          "analyses": doc["verification_contract"]["required_analyses"], "tags": doc["tags"]}
                if any(not requested[key] <= {value.casefold() for value in values} for key, values in facets.items()):
                    continue
                match = None
                if has_query:
                    extra_texts = [
                        doc["pdk"] or "",
                        *facets["pin roles"],
                        *facets["device classes"],
                        *facets["analyses"],
                        *(pin["name"] for pin in doc["pins"]),
                        *(device["master"] for device in devices),
                    ]
                    match = _score_topology_match(
                        parsed_query,
                        name=doc["name"],
                        family=doc["family"],
                        tags=doc["tags"],
                        description=doc["description"],
                        extra_texts=extra_texts,
                        item_id=row["sha256"],
                    )
                    if match is None:
                        continue
                result = self._result(db, row)
                if source_kind is not None:
                    source = next((item for item in result["sources"] if item["source_kind"] == source_kind), None)
                    if source is None:
                        continue
                    result.update(source)
                if not has_query:
                    results.append(result)
                    if len(results) == limit:
                        break
                else:
                    source_bonus = 1 if result.get("source_kind") in {"learned_verified_run", "user_verified_import"} else 0
                    rank = (*match["rank"][:-1], source_bonus)
                    scored.append((rank, match["exact_hit"], row["name_key"], row["sha256"], result))
        if not has_query:
            final_results = results
        else:
            if parsed_query["exact_key"] and any(item[1] for item in scored):
                scored = [item for item in scored if item[1]]
            scored.sort(key=lambda item: (tuple(-v for v in item[0]), item[2], item[3]))
            final_results = [item[4] for item in scored[:limit]]
        if not final_results and normalized_pdk is not None and portable_fallback:
            fallback = self.search(
                query,
                family=family,
                pdk=None,
                pin_count=pin_count,
                pin_roles=pin_roles,
                device_classes=device_classes,
                required_analyses=required_analyses,
                tags=tags,
                source_kind=source_kind,
                limit=limit,
                portable_fallback=False,
            )
            return [
                {**item, "verified_on_pdk": False, "portable": True}
                for item in fallback
            ]
        return final_results

    def list_skeletons(self, query=None, family=None, cursor=None, limit=50, *, pdk=None, compact=False,
                       verified_only=False, include_devices=False, portable_fallback=False):
        """Page over skeletons and their independent process snapshot summaries."""
        _pagination(limit, cursor)
        if query is not None and not isinstance(query, str):
            raise ValueError("query must be a string")
        parsed_query = _parse_search_query(query)
        has_query = bool(parsed_query["meaningful"])
        self._ensure_seeds()
        items, predicates, values = [], [], []
        if family is not None:
            predicates.append("family=?")
            values.append(_label(family, "family").casefold())
        requested_pdk = _pdk(pdk) if pdk is not None else None
        if requested_pdk is not None:
            predicates.append("EXISTS (SELECT 1 FROM process_snapshots p WHERE p.skeleton_id=topology_skeletons.id "
                              "AND p.pdk_id=?)")
            values.append(requested_pdk)
        with self._connect() as db:
            db.execute("BEGIN")
            if cursor is not None:
                anchor = db.execute("SELECT name_key FROM topology_skeletons WHERE id=?", (cursor,)).fetchone()
                if anchor is None:
                    raise ValueError("Unknown skeleton cursor")
                if not has_query:
                    predicates.append("(name_key,id)>(?,?)")
                    values.extend((anchor["name_key"], cursor))
            where = " AND ".join(predicates) or "1"
            if not has_query:
                for row in db.execute(
                    f"SELECT content FROM topology_skeletons WHERE {where} ORDER BY name_key,id", values
                ):
                    skeleton = json.loads(row["content"])
                    snapshots = [json.loads(item[0]) for item in db.execute(
                        """SELECT content FROM process_snapshots WHERE skeleton_id=? ORDER BY pdk_id, stack, vdd_v, id""",
                        (skeleton["id"],))]
                    if requested_pdk is not None:
                        snapshots = [snapshot for snapshot in snapshots if snapshot["pdk_id"] == requested_pdk]
                    if verified_only and not any(s["verification_tier"] == "verified" for s in snapshots):
                        continue
                    if compact:
                        items.append(_search_summary(skeleton, snapshots, include_devices=include_devices))
                    else:
                        items.append({"skeleton": skeleton, "snapshot_summaries": [_snapshot_summary(s) for s in snapshots]})
                    if len(items) > limit:
                        break
                page = _page(items, limit, lambda item: item["id"] if compact else item["skeleton"]["id"])
            else:
                scored = []
                for row in db.execute(
                    f"SELECT id, name_key, content FROM topology_skeletons WHERE {where} ORDER BY name_key,id", values
                ):
                    skeleton = json.loads(row["content"])
                    snapshots = [json.loads(item[0]) for item in db.execute(
                        """SELECT content FROM process_snapshots WHERE skeleton_id=? ORDER BY pdk_id, stack, vdd_v, id""",
                        (skeleton["id"],))]
                    if requested_pdk is not None:
                        snapshots = [snapshot for snapshot in snapshots if snapshot["pdk_id"] == requested_pdk]
                    verified_count = sum(1 for s in snapshots if s["verification_tier"] == "verified")
                    if verified_only and verified_count == 0:
                        continue
                    extra_texts = [
                        *(dev["device_kind"] for dev in skeleton["devices"]),
                        *(pin["role"] for pin in skeleton["pins"]),
                        *(s["pdk_id"] for s in snapshots),
                    ]
                    match = _score_topology_match(
                        parsed_query,
                        name=skeleton["name"],
                        family=skeleton["family"],
                        tags=skeleton["tags"],
                        description=skeleton["description"],
                        extra_texts=extra_texts,
                        item_id=skeleton["id"],
                        verified_count=verified_count,
                    )
                    if match is None:
                        continue
                    payload = (
                        _search_summary(skeleton, snapshots, include_devices=include_devices)
                        if compact
                        else {"skeleton": skeleton, "snapshot_summaries": [_snapshot_summary(s) for s in snapshots]}
                    )
                    scored.append((match["rank"], match["exact_hit"], row["name_key"], row["id"], payload, match))
                if parsed_query["exact_key"] and any(entry[1] for entry in scored):
                    scored = [entry for entry in scored if entry[1]]
                scored.sort(key=lambda entry: (tuple(-v for v in entry[0]), entry[2], entry[3]))
                if cursor is not None:
                    for idx, entry in enumerate(scored):
                        if entry[3] == cursor:
                            scored = scored[idx + 1:]
                            break
                page = _page([entry[4] for entry in scored], limit, lambda item: item["id"] if compact else item["skeleton"]["id"])
                page["match_metadata"] = {
                    entry[3]: {
                        "match_score": entry[5]["match_score"],
                        "matched_terms": entry[5]["matched_terms"],
                        "direct_terms": entry[5]["direct_terms"],
                        "coverage": entry[5]["coverage"],
                    }
                    for entry in scored[:limit]
                }

        if not page["items"] and requested_pdk is not None and portable_fallback and not verified_only:
            fallback = self.list_skeletons(
                query=query,
                family=family,
                cursor=cursor,
                limit=limit,
                pdk=None,
                compact=compact,
                verified_only=False,
                include_devices=include_devices,
                portable_fallback=False,
            )
            if fallback["items"]:
                fallback["items"] = [
                    {**item, "verified_on_pdk": False, "portable": True}
                    for item in fallback["items"]
                ]
                meta = dict(fallback.get("match_metadata") or {})
                meta["portable_fallback"] = True
                meta["requested_pdk"] = requested_pdk
                meta["verified_on_pdk"] = False
                meta["portable"] = True
                meta["note"] = (
                    f"No topology seed has verified process snapshots for PDK '{requested_pdk}' yet; "
                    f"returning portable circuit skeletons that can be resolved onto '{requested_pdk}' "
                    f"via topology_resolve(topology_id=..., pdk='{requested_pdk}')."
                )
                fallback["match_metadata"] = meta
                return fallback
        return page

    def resolve(self, id, target, snapshot_id=None, *, include_reference=False):
        """Reuse a verified target snapshot or derive legal sizing seeds from the graph."""
        key = _label(id, "skeleton ID")
        profile = _target(target)
        self._ensure_seeds()
        with self._connect() as db:
            db.execute("BEGIN")
            row = db.execute("SELECT content FROM topology_skeletons WHERE id=?", (key,)).fetchone()
            if row is None:
                variants = db.execute("""SELECT s.content FROM topology_skeletons s
                    JOIN topology_legacy_variants v ON v.skeleton_id=s.id WHERE v.legacy_sha=? LIMIT 2""",
                                      (key,)).fetchall()
                if len(variants) > 1:
                    raise TopologyConflict("Legacy topology has multiple skeletons. Specify skeleton_id.")
                row = variants[0] if variants else None
            if row is None:
                named = db.execute("SELECT content FROM topology_skeletons WHERE name_key=? LIMIT 2",
                                   (key.casefold(),)).fetchall()
                if len(named) > 1:
                    raise TopologyConflict("Multiple skeletons share that name. Specify skeleton_id.")
                row = named[0] if named else None
            if row is None:
                raise KeyError(f"Unknown topology skeleton {key!r}")
            skeleton = json.loads(row["content"])
            key = skeleton["id"]
            requested = None
            if snapshot_id is not None:
                _sha256(snapshot_id, "snapshot ID")
                requested = db.execute("SELECT content FROM process_snapshots WHERE skeleton_id=? AND id=?",
                                       (key, snapshot_id)).fetchone()
                if requested is None:
                    raise KeyError(f"Unknown snapshot {snapshot_id!r} for this skeleton")
            rows = (requested,) if requested is not None else db.execute(
                """SELECT content FROM process_snapshots WHERE skeleton_id=? AND pdk_id=? AND stack=? AND vdd_v=?""",
                (key, profile["pdk_id"], profile["stack"], profile["vdd_v"]))
            matches, references = [], []
            for row in rows:
                snapshot = json.loads(row["content"])
                if (snapshot["verification_tier"] != "verified"
                        or any(snapshot[field] != profile[field] for field in ("pdk_id", "stack", "vdd_v"))
                        or snapshot["provenance"].get("contract_sha256") != digest(skeleton["contract"])):
                    continue
                if all(snapshot["provenance"].get(field) == profile[field]
                       for field in ("config_sha256", "admission_sha256")):
                    matches.append(snapshot)
                    if len(matches) > 1:
                        raise TopologyConflict("Multiple verified snapshots match the target. Specify snapshot_id.")
                elif include_reference and len(references) < 2:
                    references.append(snapshot)
        snapshot = matches[0] if matches else None
        exact_match = snapshot is not None
        if include_reference and not exact_match and references:
            if len(references) > 1:
                raise TopologyConflict("Multiple reference snapshots match this process. Specify snapshot_id.")
            snapshot = references[0]
        initial_sizing, blockers = _sizing_seeds(skeleton, profile, snapshot)
        if include_reference and snapshot is not None and not exact_match:
            # A read client can reconstruct the recorded circuit. Active sizing
            # never consumes historical performance as a measurement of this site.
            initial_sizing["achieved_metrics"] = []
            blockers.append("Revalidate the reference sizing against the current PDK config and Spectre admission")
        initial_sizing = _annotate_width_convention(skeleton, initial_sizing)
        return {"skeleton": skeleton, "snapshot": snapshot, "initial_sizing": initial_sizing,
                "requires_resizing": not exact_match, "blockers": blockers}

    def resolve_for_process(self, topology_id, pdk=None, stack=None, vdd_v=None, snapshot_id=None, *, settings=None):
        """Expose reference geometry for inspection while retaining exact target admission for sizing."""
        raw_pdk = pdk or getattr(settings, "default_pdk", "") or ""
        if not raw_pdk:
            raise ValueError(
                "A target PDK profile is required for topology_resolve. Pass pdk=<your_pdk> or configure default_pdk "
                "(copy configs/pdk/foundry_example.json.example to ~/.analog-copilot/pdk/<your_pdk>.json)."
            )
        pdk = _pdk(raw_pdk)
        provider = self.target_profile or getattr(settings, "topology_target_profile", None)
        target = (provider(pdk, stack, vdd_v) if provider else _default_target_profile(pdk, stack, vdd_v, settings))
        if (target["pdk_id"] != pdk or stack is not None and stack != target["stack"]
                or vdd_v is not None and vdd_v != target["vdd_v"]):
            raise ValueError("Target provider returned a different PDK, stack or VDD")
        result = self.resolve(topology_id, target, snapshot_id, include_reference=True)
        result["target"] = {key: target[key] for key in ("pdk_id", "stack", "vdd_v", "config_sha256", "admission_sha256")}
        return result

    def _parse_user_design(self, path, *, subckt, pdk, family, tags, contract, content):
        path = Path(path)
        extension = path.suffix.casefold()
        if extension not in {".cdl", ".sp", ".spi", ".spice", ".scs", ".json"}:
            raise ValueError("Import requires a Spectre, CDL/SPICE, or OA schematic JSON file")
        raw = _read_local(path) if content is None else content
        if not isinstance(raw, bytes):
            raise ValueError("Topology source content must be bytes")
        if len(raw) > _TEXT_LIMIT:
            raise ValueError(f"{path.name} exceeds the topology text byte budget")
        pdk = _pdk(pdk) if pdk is not None else None
        source_metadata = {}
        if extension == ".json":
            native = _json(raw)
            name = _label(native.get("cell", native.get("name", path.stem)), "OA cell")
            if subckt is not None and subckt != name:
                raise ValueError("Requested DUT differs from the OA schematic cell")
            source_pdk = _pdk(native["pdk"]) if native.get("pdk") is not None else None
            if source_pdk is not None and pdk is not None and pdk != source_pdk:
                raise ValueError("Requested PDK differs from the OA schematic export")
            pdk, fmt = pdk or source_pdk, "oa_json"
            sheet = _oa_sheet(native, pdk)
            if contract is None:
                contract = native.get("verification_contract")
        else:
            name, sheet = _netlist(raw.decode("utf-8-sig"), subckt, pdk=pdk, source_metadata=source_metadata)
            fmt = "spectre" if extension == ".scs" else "cdl_spice"
        inferred, _, _ = _classify(sheet)
        topology = self._topology(name, sheet, pdk, tags, contract, family=family)
        provenance = {"source_file": path.name, "source_sha256": hashlib.sha256(raw).hexdigest(), "format": fmt}
        return topology, provenance, inferred, source_metadata

    def import_user_design(self, path: Path | str, *, subckt=None, pdk=None, family=None, tags=(),
                           contract=None, approved_by=None, preview_sha256=None, notes="",
                           content: bytes | None = None) -> dict:
        """Preview a local schematic export. Repeat with its preview hash and approver to commit."""
        topology, provenance, inferred, source_metadata = self._parse_user_design(
            path, subckt=subckt, pdk=pdk, family=family, tags=tags, contract=contract, content=content)
        checksum = digest([digest(topology), provenance])
        if approved_by is None and preview_sha256 is None:
            return {"status": "pending_human_confirmation", "preview_sha256": checksum,
                    "content_sha256": digest(topology), "inferred_family": inferred,
                    "editable_contract": topology["verification_contract"], "topology": topology,
                    "source_kind": "user_verified_import", "provenance": provenance}
        approved_by = _label(approved_by, "approver")
        if not isinstance(notes, str):
            raise ValueError("Approval notes must be a string")
        if checksum != preview_sha256:
            raise ValueError("Import preview SHA-256 differs from the source or edited contract")
        provenance = {**provenance, "preview_sha256": checksum, "approved_by": approved_by, "notes": notes}
        primary = {"source_kind": "user_verified_import", "provenance": provenance}
        bundle = _legacy_bundle(topology, **primary, source_metadata=source_metadata)
        with self._connect() as db:
            sha = self._activate(db, topology, **primary, bundle=bundle)
            result = self._result(db, db.execute("SELECT * FROM topologies WHERE sha256=?",
                                                (sha,)).fetchone(), primary)
            if db.execute("SELECT 1 FROM topology_legacy_variants WHERE legacy_sha=? LIMIT 1 OFFSET 1",
                          (sha,)).fetchone():
                result["skeleton_id"] = bundle["skeleton"]["id"]
            return result

    def preview_historical_import(self, path=None, *, filename=None, content=None, content_utf8=None, subckt=None,
                                  target, health_receipt=None, verification_tier=None, contract=None,
                                  family=None, tags=()):
        """Parse local bytes and freeze a draft or a receipt-backed historical import.

        A sandbox can first use the draft's receipt binding, then submit its
        checked native receipt with an explicit verified request.
        """
        if (path is None) == (filename is None):
            raise ValueError("Supply a path or uploaded filename")
        if content_utf8 is not None:
            if content is not None or not isinstance(content_utf8, str):
                raise ValueError("Supply uploaded content as bytes or UTF-8 text")
            content = content_utf8.encode("utf-8")
        if filename is not None and content is None:
            raise ValueError("Uploaded filename requires content")
        target = _target(target)
        tier = verification_tier if verification_tier is not None else ("verified" if health_receipt else "draft")
        if tier not in {"draft", "verified"}:
            raise ValueError("Import verification tier must be draft or verified")
        typed = _typed_contract(contract) if isinstance(contract, dict) and "tests" in contract else None
        legacy_contract = contract if typed is None else {"checks": [
            {"id": test["id"], "analysis": test["analysis"], "description": f"Run topology test {test['id']}."}
            for test in typed["tests"]]}
        source_path = str(Path(path).resolve()) if path is not None and content is None else None
        topology, provenance, _, source_metadata = self._parse_user_design(
            path if path is not None else filename, subckt=subckt, pdk=target["pdk_id"], family=family,
            tags=tags, contract=legacy_contract, content=content)
        source_kind = "user_verified_import" if tier == "verified" else "user_draft_import"
        bundle = _legacy_bundle(topology, provenance, target, source_kind=source_kind, source_metadata=source_metadata)
        skeleton, snapshot = bundle["skeleton"], bundle["snapshots"][0]
        if typed is not None:
            skeleton = _normalize_skeleton({**skeleton, "id": None, "contract": typed})
            snapshot = _normalize_snapshot({**snapshot, "id": None, "skeleton_id": skeleton["id"],
                                            "provenance": {**snapshot["provenance"],
                                                           "contract_sha256": digest(typed)}}, skeleton)
        if tier == "verified":
            self._active_target(target, required=True)
            signed = _object(health_receipt, "historical baseline receipt")
            snapshot = _normalize_snapshot({**snapshot, "id": None,
                                            "achieved_metrics": signed.get("achieved_metrics", [])}, skeleton)
            snapshot = self._verified_snapshot(skeleton, snapshot, signed, historical=True)
        preview = {"topology": topology, "provenance": provenance, "source_path": source_path,
                   "target": target, "skeleton": skeleton, "snapshot": snapshot,
                   "receipt": health_receipt if tier == "verified" else None}
        checksum = digest(preview)
        with self._connect() as db:
            db.execute("INSERT INTO historical_imports(id, preview) VALUES (?, ?) ON CONFLICT(id) DO NOTHING",
                       (checksum, _encode(preview)))
        return {"import_id": checksum, "preview_sha256": checksum, "topology": topology,
                "skeleton": skeleton, "snapshot": snapshot, "receipt_binding": topology_receipt_binding(skeleton, snapshot),
                "health": {"status": "passed" if tier == "verified" else "not_run", "verification_tier": tier,
                           "verification_scope": snapshot["verification_scope"]}}

    def commit_historical_import(self, preview_sha256, actor, notes=""):
        """Publish the preview and legacy view together after rechecking its evidence."""
        checksum = _sha256(preview_sha256, "import preview SHA-256")
        actor = _label(actor, "approver")
        if not isinstance(notes, str):
            raise ValueError("Approval notes must be a string")
        with self._connect() as db:
            row = db.execute("SELECT preview, result FROM historical_imports WHERE id=?", (checksum,)).fetchone()
        if row is None:
            raise KeyError("Unknown historical import preview")
        if row["result"] is not None:
            return json.loads(row["result"])
        preview = json.loads(row["preview"])
        if digest(preview) != checksum:
            raise TopologyConflict("Historical import preview changed")
        provenance = preview["provenance"]
        snapshot, skeleton, receipt = preview["snapshot"], preview["skeleton"], preview["receipt"]
        approval = {"approved_by": actor, "notes": notes, "preview_sha256": checksum}
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT preview, result FROM historical_imports WHERE id=?", (checksum,)).fetchone()
            if current is None or current["preview"] != row["preview"]:
                raise TopologyConflict("Historical import preview changed")
            if current["result"] is not None:
                return json.loads(current["result"])
            if receipt is not None:
                try:
                    snapshot = self._verified_snapshot(skeleton, snapshot, receipt, historical=True)
                except ValueError as exc:
                    raise TopologyConflict(f"Historical native evidence changed: {exc}") from exc
            if preview["source_path"] is not None:
                try:
                    source_hash = hashlib.sha256(_read_local(Path(preview["source_path"]))).hexdigest()
                except (OSError, ValueError) as exc:
                    raise TopologyConflict(f"Historical source unavailable: {exc}") from exc
                if source_hash != provenance["source_sha256"]:
                    raise TopologyConflict("Historical source bytes changed after preview")
            self._active_target(preview["target"], required=receipt is not None)
            snapshot["provenance"].update(approval)
            self._activate(db, preview["topology"], snapshot["provenance"]["source_kind"], {**provenance, **approval},
                           bundle={"schema_version": 2, "skeleton": skeleton, "snapshots": [snapshot]})
            result = {"skeleton_id": skeleton["id"], "snapshot_id": snapshot["id"],
                      "verification_tier": snapshot["verification_tier"], "verification_scope": snapshot["verification_scope"],
                      "content_sha256": digest(preview["topology"])}
            db.execute("UPDATE historical_imports SET result=? WHERE id=?", (_encode(result), checksum))
            return result

    def _read_run(self, run_id):
        try:
            with closing(sqlite3.connect((self.data_dir / "state.sqlite3").as_uri() + "?mode=ro",
                                         uri=True, timeout=30)) as ledger:
                ledger.row_factory = sqlite3.Row
                return _RunEvidence(self.data_dir, run_id, ledger).verified_design()
        except (KeyError, IndexError, OSError, TypeError, ValueError, ValidationError, sqlite3.Error) as exc:
            raise ValueError(f"Run {run_id!r} is not eligible for learning: {exc}") from exc

    @staticmethod
    def _proposal(row):
        card = json.loads(row["card"])
        decision = row["decision"]
        approval = {"approved_by": row["approved_by"], "notes": row["notes"]} if decision == "approved" else None
        status = {"approved": "active", "pending": "pending_human_confirmation", "rejected": "rejected"}[decision]
        return {**card, "status": status, "approval": approval, "card_sha256": digest(card), "decision": decision,
                "reviewed_at": row["reviewed_at"], "reviewed_by": row["reviewed_by"],
                "rejection_reason": row["rejection_reason"]}

    def propose_learn_from_run(self, run_id: str, *, base=None, contract=None, tags=(), family=None) -> dict:
        """Stage a fixed topology, provenance, metrics and diff for human review.

        base optionally names an active topology for comparison. Without it the
        diff shows the additions introduced by a new reference. The candidate's
        device graph is derived from the verified run's CDL, never supplied by
        the caller. Reviewers can inspect the returned card before approval.
        """
        name, sheet, proof, metrics = self._read_run(run_id)
        topology = self._topology(name, sheet, proof["design"]["pdk"], tags, contract, family=family)
        baseline = self.get(base) if base is not None else None
        if base is not None and baseline is None:
            raise ValueError("Requested comparison topology does not exist")
        sha = digest(topology)
        before = baseline or {}
        base_sha = before.get("content_sha256")
        prior_fields = set(before) - {"content_sha256", "status", "source_kind", "provenance", "sources"}
        changes = {key: {"before": before.get(key), "after": topology.get(key)}
                   for key in sorted(topology.keys() | prior_fields) if before.get(key) != topology.get(key)}
        encoded = {"content_sha256": sha, "source_kind": "learned_verified_run", "provenance": proof,
                   "metrics": metrics, "topology": topology, "diff": {"base_sha256": base_sha, "changes": changes}}
        proposal_id = digest(encoded)
        card = {**encoded, "proposal_id": proposal_id}
        with self._connect() as db:
            db.execute("INSERT INTO learn_proposals(id, card) VALUES (?, ?) ON CONFLICT(id) DO NOTHING",
                       (proposal_id, _encode(card)))
            return self._proposal(db.execute("SELECT * FROM learn_proposals WHERE id=?", (proposal_id,)).fetchone())

    def confirm_learn_from_run(self, proposal_id: str, *, approved_by: str, notes: str = "") -> dict:
        """Reverify the proposed run and atomically publish the approved topology."""
        approved_by = _label(approved_by, "approver")
        with self._connect() as db:
            card = self._read_proposal(db, proposal_id)
        approval = {"approved_by": approved_by, "notes": notes}
        return self._review_proposal(proposal_id, "approved", card["card_sha256"], approved_by, notes,
                                     legacy_approval=approval)

    def list_learn_proposals(self, status=None, cursor=None, limit=50):
        """Page through immutable cards and their current review decisions."""
        _pagination(limit, cursor)
        status = {"active": "approved", "pending_human_confirmation": "pending"}.get(status, status)
        if status is not None and status not in {"pending", "approved", "rejected"}:
            raise ValueError("Unknown proposal status")
        with self._connect() as db:
            where = "id>?" if status is None else "id>? AND decision=?"
            params = (cursor or "",) if status is None else (cursor or "", status)
            rows = db.execute(f"SELECT * FROM learn_proposals WHERE {where} ORDER BY id LIMIT ?",
                              (*params, limit + 1)).fetchall()
        return _page([self._proposal(row) for row in rows], limit, lambda card: card["proposal_id"])

    @staticmethod
    def _read_proposal(db, proposal_id):
        row = db.execute("SELECT * FROM learn_proposals WHERE id=?", (proposal_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown topology proposal {proposal_id!r}")
        return TopologyLibrary._proposal(row)

    @staticmethod
    def _review_needed(card, decision, checksum, legacy_approval):
        if card["card_sha256"] != checksum:
            raise TopologyConflict("Topology proposal card SHA-256 is stale")
        if card["decision"] == "pending":
            return True
        if card["decision"] != decision:
            raise TopologyConflict("Topology proposal already has a conflicting decision")
        if legacy_approval is not None and card["approval"] != legacy_approval:
            raise TopologyConflict("Topology proposal already has a different approval")
        return False

    def review_learn_proposal(self, id, decision, expected_card_sha256, actor, notes=""):
        """Compare-and-set an approval or rejection of the exact reviewed card."""
        if decision not in {"approve", "reject"}:
            raise ValueError("Review decision must be approve or reject")
        actor = _label(actor, "reviewer")
        return self._review_proposal(id, "approved" if decision == "approve" else "rejected",
                                     _sha256(expected_card_sha256, "card SHA-256"), actor, notes)

    def _review_proposal(self, proposal_id, decision, checksum, actor, notes, *, legacy_approval=None):
        if not isinstance(notes, str):
            raise ValueError("Approval notes must be a string")
        with self._connect() as db:
            card = self._read_proposal(db, proposal_id)
        if not self._review_needed(card, decision, checksum, legacy_approval):
            return card
        if decision == "approved":
            try:
                name, sheet, proof, metrics = self._read_run(card["provenance"]["run_id"])
                proposed = card["topology"]
                readback = self._topology(name, sheet, proof["design"]["pdk"], proposed["tags"],
                                          proposed["verification_contract"], family=proposed["family"])
            except ValueError as exc:
                if legacy_approval is not None:
                    raise
                raise TopologyConflict(f"Verified run evidence changed after proposal: {exc}") from exc
            if proof != card["provenance"] or metrics != card["metrics"] or readback != proposed:
                raise TopologyConflict("Verified run evidence changed after proposal")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            card = self._read_proposal(db, proposal_id)
            if not self._review_needed(card, decision, checksum, legacy_approval):
                return card
            approved_by = actor if decision == "approved" else None
            changed = db.execute("""UPDATE learn_proposals SET decision=?, reviewed_at=?, reviewed_by=?,
                        approved_by=?, notes=?, rejection_reason=? WHERE id=? AND decision='pending'""",
                                 (decision, datetime.now(timezone.utc).isoformat(), actor, approved_by,
                                  notes if approved_by else None, notes if approved_by is None else None, proposal_id))
            if changed.rowcount != 1:
                raise TopologyConflict("Topology proposal decision changed")
            if approved_by is not None:
                provenance = {**card["provenance"], "approved_by": actor, "notes": notes,
                              "proposal_id": proposal_id, "metrics": card["metrics"]}
                source_kind = "learned_verified_run"
                bundle = _legacy_bundle(readback, provenance, source_kind=source_kind,
                                        source_metadata={"spice": True})
                self._activate(db, card["topology"], source_kind, provenance, bundle=bundle)
            return self._read_proposal(db, proposal_id)


def build_tools(library, settings):
    """Read-only DSH discovery and inspection of the service-owned catalog."""
    def search(args, ctx):
        include_devices = bool(args.get("include_devices", False))
        verified_only = bool(args.get("verified_only", False))
        page = library.list_skeletons(query=args.get("query"), family=args.get("family"), pdk=args.get("pdk"),
                                      limit=args.get("limit", 10), compact=True,
                                      verified_only=verified_only,
                                      include_devices=include_devices,
                                      portable_fallback=not verified_only)
        meta = page.get("match_metadata")
        if isinstance(meta, dict) and meta.get("portable_fallback"):
            summary = f"Found {len(page['items'])} portable topology skeletons for {meta['requested_pdk']} (resolve via topology_resolve)"
        else:
            summary = f"Found {len(page['items'])} topology skeletons"
        return Observation(summary=summary, data=page,
                           evidence_level="administrative")

    def resolve(args, ctx):
        result = library.resolve_for_process(**args, settings=settings)
        return Observation(summary=f"Resolved topology {result['skeleton']['name']}", data=result,
                           evidence_level="administrative")

    return [
        ToolDefinition("topology_search", "Find circuit skeletons, verified process snapshots and measured metric ranges.",
                       {"type": "object", "additionalProperties": False, "properties": {
                           "query": {"type": "string"}, "family": {"type": "string"}, "pdk": {"type": "string"},
                           "verified_only": {"type": "boolean", "default": False},
                           "include_devices": {"type": "boolean", "default": False,
                                               "description": "Include verbose per-device terminal/master summaries (default false)."},
                           "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 10}}}, search),
        ToolDefinition("topology_resolve", "Read pins, terminal nets, matched devices, sizing and testbench contracts. "
                       "When requires_resizing is true, snapshot measurements apply only to their recorded process.",
                       {"type": "object", "additionalProperties": False, "required": ["topology_id"], "properties": {
                           "topology_id": {"type": "string", "minLength": 1},
                           "pdk": {"type": "string", "description": "Target PDK profile name (e.g., 'foundry_example'). Omit to use configured default_pdk."},
                           "stack": {"type": "string"}, "vdd_v": {"type": "number", "exclusiveMinimum": 0},
                           "snapshot_id": {"type": "string", "pattern": "^[0-9a-f]{64}$"}}}, resolve),
    ]
