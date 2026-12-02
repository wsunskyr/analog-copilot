"""Calibre xRC execution and source-named DSPF evidence."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from decimal import DecimalException
from io import BytesIO
from itertools import chain
from pathlib import Path, PurePosixPath
import inspect
import json
import math
import re
from typing import Iterable

from .contracts import Observation, ToolContext
from .native_contracts import (ArtifactRef, artifact_ref, canonical_hash, emit_stage_receipt,
                               make_gate, publish_json, read_artifact, read_json_artifact,
                               relative_parts, validate, verified_artifact)
from .pdk_config import PexProfile, resolve_pex_profile
from .spectre_guard import _CDL_COMMENT, _SPICE_COMMENT, netlist_number
from .virtuoso_vxl_pv import _MOS_MODEL, _MOS_TERMS


PEX_DEFS = json.loads(r'''{
  "A": {"$ref": "urn:edastack:m2:common:v1#/$defs/ArtifactRef"},
  "Id": {"$ref": "urn:edastack:m2:common:v1#/$defs/Id"},
  "S": {"$ref": "urn:edastack:m2:common:v1#/$defs/Sha"},
  "D": {"$ref": "urn:edastack:m2:common:v1#/$defs/DesignRev"},
  "P": {"$ref": "urn:edastack:m2:common:v1#/$defs/PointKey"},
  "M": {"$ref": "urn:edastack:m2:common:v1#/$defs/MetricSpec"},
  "N": {"$ref": "urn:edastack:m2:common:v1#/$defs/Name"},
  "Ms": {"$ref": "urn:edastack:m2:common:v1#/$defs/Measurement"},
  "PexRequest": {"type": "object", "additionalProperties": false,
    "required": ["schema_version", "design", "gds", "cdl", "layout_primary", "source_primary", "rc_corner", "mode", "lvs_receipt", "pin_contract"],
    "properties": {
      "schema_version": {"const": 1},
      "design": {"$ref": "#/$defs/D"},
      "gds": {"$ref": "#/$defs/A"},
      "cdl": {"$ref": "#/$defs/A"},
      "layout_primary": {"$ref": "#/$defs/N"},
      "source_primary": {"$ref": "#/$defs/N"},
      "rc_corner": {"$ref": "#/$defs/N"},
      "mode": {"enum": ["rc", "rcc"]},
      "turbo": {"enum": [1, 2], "default": 2},
      "lvs_receipt": {"$ref": "#/$defs/A"},
      "pin_contract": {"$ref": "#/$defs/A"}}},
  "PinContract": {"type": "object", "additionalProperties": false,
    "required": ["design", "cdl_primary", "ordered_pins", "aliases", "ground"],
    "properties": {
      "design": {"$ref": "#/$defs/D"},
      "cdl_primary": {"$ref": "#/$defs/N"},
      "ordered_pins": {"type": "array", "minItems": 1, "uniqueItems": true, "items": {"type": "string", "minLength": 1}},
      "aliases": {"type": "object", "additionalProperties": {"type": "string", "minLength": 1}},
      "ground": {"type": "string", "minLength": 1}}},
  "LvsReceipt": {"type": "object", "additionalProperties": false,
    "required": ["design", "layout", "gds", "cdl", "layout_primary", "source_primary", "connectivity_sha256", "deck_sha256", "report", "verdict"],
    "properties": {
      "design": {"$ref": "#/$defs/D"},
      "layout": {"$ref": "#/$defs/D"},
      "gds": {"$ref": "#/$defs/A"},
      "cdl": {"$ref": "#/$defs/A"},
      "layout_primary": {"$ref": "#/$defs/N"},
      "source_primary": {"$ref": "#/$defs/N"},
      "connectivity_sha256": {"$ref": "#/$defs/S"},
      "deck_sha256": {"$ref": "#/$defs/S"},
      "report": {"$ref": "#/$defs/A"},
      "verdict": {"const": "correct"},
      "mim_lvs_binding": {"type": "object"}}},
  "DutTarget": {"type": "object", "additionalProperties": false,
    "required": ["instance_path", "schematic_subckt", "dspf_subckt"],
    "properties": {
      "instance_path": {"type": "string", "minLength": 1, "maxLength": 240},
      "schematic_subckt": {"$ref": "#/$defs/N"},
      "dspf_subckt": {"$ref": "#/$defs/N"}}},
  "PortBinding": {"type": "object", "additionalProperties": false,
    "required": ["sch_index", "sch_pin", "dspf_index", "dspf_pin", "tb_net", "mapping_source"],
    "properties": {
      "sch_index": {"type": "integer", "minimum": 0},
      "sch_pin": {"type": "string", "minLength": 1},
      "dspf_index": {"type": "integer", "minimum": 0},
      "dspf_pin": {"type": "string", "minLength": 1},
      "tb_net": {"type": "string", "minLength": 1},
      "mapping_source": {"enum": ["exact", "case_insensitive", "profile_alias"]}}},
  "PhaseExecRef": {"type": "object", "additionalProperties": false,
    "required": ["backend", "host_id", "run_id", "job_id", "operation_id", "request_sha256", "native_id"],
    "properties": {
      "backend": {"enum": ["local", "local_ssh", "bridge"]},
      "host_id": {"$ref": "#/$defs/Id"},
      "run_id": {"$ref": "#/$defs/Id"},
      "job_id": {"$ref": "#/$defs/Id"},
      "operation_id": {"$ref": "#/$defs/Id"},
      "request_sha256": {"$ref": "#/$defs/S"},
      "native_id": {"type": ["string", "null"], "maxLength": 240}}},
  "Phase": {"type": "object", "additionalProperties": false,
    "required": ["phase", "ref", "argv", "build", "state", "exit_code", "termination_verified", "log", "outputs"],
    "properties": {
      "phase": {"enum": ["prepare_lvs", "pdb", "fmt", "check", "spectre"]},
      "ref": {"$ref": "#/$defs/PhaseExecRef"},
      "argv": {"type": "array", "minItems": 1, "items": {"type": "string"}},
      "build": {"type": "string"},
      "state": {"enum": ["not_run", "running", "completed", "failed", "cancelled", "unknown"]},
      "exit_code": {"type": ["integer", "null"]},
      "termination_verified": {"type": "boolean"},
      "log": {"anyOf": [{"$ref": "#/$defs/A"}, {"type": "null"}]},
      "outputs": {"type": "array", "items": {"$ref": "#/$defs/A"}}}},
  "PexManifest": {"type": "object", "additionalProperties": false,
    "required": ["schema_version", "pex_id", "request", "input_tuple_sha256", "profile_sha256", "deck", "deck_inputs", "connectivity_sha256", "naming", "ground", "excluded_nets", "phases", "netlist", "netlist_includes", "graph", "pin_contract_sha256"],
    "properties": {
      "schema_version": {"const": 1},
      "pex_id": {"$ref": "#/$defs/Id"},
      "request": {"$ref": "#/$defs/PexRequest"},
      "input_tuple_sha256": {"$ref": "#/$defs/S"},
      "profile_sha256": {"$ref": "#/$defs/S"},
      "deck": {"$ref": "#/$defs/A"},
      "deck_inputs": {"type": "array", "items": {"$ref": "#/$defs/A"}},
      "connectivity_sha256": {"$ref": "#/$defs/S"},
      "naming": {"const": "source"},
      "ground": {"type": "string", "minLength": 1},
      "excluded_nets": {"type": "array", "uniqueItems": true, "items": {"type": "string"}},
      "phases": {"type": "array", "minItems": 4, "maxItems": 4, "items": {"$ref": "#/$defs/Phase"}},
      "netlist": {"$ref": "#/$defs/A"},
      "dspf_path": {"type": "string", "minLength": 1},
      "netlist_includes": {"type": "array", "items": {"$ref": "#/$defs/A"}},
      "graph": {"$ref": "#/$defs/A"},
      "pin_contract_sha256": {"$ref": "#/$defs/S"}}},
  "IncludeEdge": {"type": "object", "additionalProperties": false,
    "required": ["from", "to", "literal", "section"],
    "properties": {
      "from": {"$ref": "#/$defs/Id"},
      "to": {"$ref": "#/$defs/A"},
      "literal": {"type": "string", "minLength": 1},
      "section": {"type": ["string", "null"]}}},
  "NetlistSnapshot": {"type": "object", "additionalProperties": false,
    "required": ["schema_version", "design", "freeze_sha256", "history_receipt", "point", "entry", "include_graph", "closure_sha256"],
    "properties": {
      "schema_version": {"const": 1},
      "design": {"$ref": "#/$defs/D"},
      "freeze_sha256": {"$ref": "#/$defs/S"},
      "history_receipt": {"$ref": "#/$defs/A"},
      "point": {"$ref": "#/$defs/P"},
      "entry": {"$ref": "#/$defs/A"},
      "include_graph": {"type": "array", "items": {"$ref": "#/$defs/IncludeEdge"}},
      "closure_sha256": {"$ref": "#/$defs/S"}}},
  "TapPair": {"type": "array", "minItems": 2, "maxItems": 2, "items": {"type": "string", "minLength": 1}},
  "AttributionScope": {"type": "object", "additionalProperties": false,
    "required": ["metric_id", "net_ids", "tap_pairs", "include_coupling_neighbors", "noise_floor"],
    "properties": {
      "metric_id": {"$ref": "#/$defs/Id"},
      "net_ids": {"type": "array", "minItems": 1, "uniqueItems": true, "items": {"type": "string", "minLength": 1}},
      "tap_pairs": {"type": "array", "items": {"$ref": "#/$defs/TapPair"}},
      "include_coupling_neighbors": {"type": "boolean"},
      "noise_floor": {"type": "number", "exclusiveMinimum": 0}}},
  "PostSimRequest": {"type": "object", "additionalProperties": false,
    "required": ["schema_version", "pex_manifest", "snapshots", "dut", "specs", "compare", "attribution"],
    "properties": {
      "schema_version": {"const": 1},
      "pex_manifest": {"$ref": "#/$defs/A"},
      "snapshots": {"type": "array", "minItems": 1, "uniqueItems": true, "items": {"$ref": "#/$defs/A"}},
      "dut": {"$ref": "#/$defs/DutTarget"},
      "specs": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/M"}},
      "compare": {"type": "boolean"},
      "attribution": {"type": "object", "additionalProperties": false,
    "required": ["top_n", "scopes", "max_variants"],
    "properties": {
      "top_n": {"type": "integer", "minimum": 1, "maximum": 20},
      "scopes": {"type": "array", "items": {"$ref": "#/$defs/AttributionScope"}},
      "max_variants": {"type": "integer", "minimum": 0, "maximum": 12, "default": 0}}}}},
  "SimulationPoint": {"type": "object", "additionalProperties": false,
    "required": ["sim_id", "representation", "design", "point", "pex_id", "phase", "deck", "closure_sha256", "ports", "raw_results", "measurements"],
    "properties": {
      "sim_id": {"$ref": "#/$defs/Id"},
      "representation": {"enum": ["schematic", "extracted", "variant"]},
      "design": {"$ref": "#/$defs/D"},
      "point": {"$ref": "#/$defs/P"},
      "pex_id": {"type": ["string", "null"]},
      "phase": {"$ref": "#/$defs/Phase"},
      "deck": {"$ref": "#/$defs/A"},
      "closure_sha256": {"$ref": "#/$defs/S"},
      "ports": {"type": "array", "items": {"$ref": "#/$defs/PortBinding"}},
      "raw_results": {"type": "array", "items": {"$ref": "#/$defs/A"}},
      "measurements": {"type": "object", "additionalProperties": {"$ref": "#/$defs/Ms"}}}},
  "DeltaRow": {"type": "object", "additionalProperties": false,
    "required": ["design_sha256", "point", "metric", "pex_id", "rc_corner", "pre_sim_id", "post_sim_id", "pre", "post", "comparison_status", "reasons", "delta_abs", "delta_unit", "delta_rel", "delta_margin", "transition"],
    "properties": {
      "design_sha256": {"$ref": "#/$defs/S"},
      "point": {"$ref": "#/$defs/P"},
      "metric": {"$ref": "#/$defs/M"},
      "pex_id": {"$ref": "#/$defs/Id"},
      "rc_corner": {"$ref": "#/$defs/N"},
      "pre_sim_id": {"type": ["string", "null"]},
      "post_sim_id": {"type": ["string", "null"]},
      "pre": {"$ref": "#/$defs/Ms"},
      "post": {"$ref": "#/$defs/Ms"},
      "comparison_status": {"enum": ["evaluated", "missing_pre", "missing_post", "incomparable", "unsupported"]},
      "reasons": {"type": "array", "items": {"$ref": "#/$defs/Id"}},
      "delta_abs": {"type": ["number", "null"]},
      "delta_unit": {"type": ["string", "null"]},
      "delta_rel": {"type": ["number", "null"]},
      "delta_margin": {"type": ["number", "null"]},
      "transition": {"enum": ["pass_to_fail", "fail_to_pass", "pass_to_pass", "fail_to_fail", null]}}},
  "LineRef": {"type": "object", "additionalProperties": false,
    "required": ["artifact_id", "line_start", "line_end"],
    "properties": {
      "artifact_id": {"$ref": "#/$defs/Id"},
      "line_start": {"type": "integer", "minimum": 1},
      "line_end": {"type": "integer", "minimum": 1}}},
  "RcElement": {"type": "object", "additionalProperties": false,
    "required": ["id", "kind", "scope", "endpoints", "owner_nets", "value_si", "raw_value", "source"],
    "properties": {
      "id": {"type": "string", "minLength": 1},
      "kind": {"enum": ["r", "ground_c", "same_net_c", "coupling_c"]},
      "scope": {"type": "string", "minLength": 1},
      "endpoints": {"$ref": "#/$defs/TapPair"},
      "owner_nets": {"type": "array", "minItems": 1, "maxItems": 2, "items": {"type": "string"}},
      "value_si": {"type": "number", "minimum": 0},
      "raw_value": {"type": "string"},
      "source": {"$ref": "#/$defs/LineRef"}}},
  "RcNet": {"type": "object", "additionalProperties": false,
    "required": ["id", "schematic_name", "declared_total_f", "ground_cap_f", "coupling_incident_f", "same_net_cap_f", "pairs", "coverage", "sources"],
    "properties": {
      "id": {"type": "string"},
      "schematic_name": {"type": ["string", "null"]},
      "declared_total_f": {"type": ["number", "null"]},
      "ground_cap_f": {"type": ["number", "null"]},
      "coupling_incident_f": {"type": ["number", "null"]},
      "same_net_cap_f": {"type": ["number", "null"]},
      "pairs": {"type": "array", "items": {"type": "object", "additionalProperties": false,
    "required": ["taps", "ohm"],
    "properties": {
      "taps": {"$ref": "#/$defs/TapPair"},
      "ohm": {"type": ["number", "null"]}}}},
      "coverage": {"enum": ["complete", "partial", "excluded", "grounded_by_extraction", "unmapped"]},
      "sources": {"type": "array", "items": {"$ref": "#/$defs/LineRef"}}}},
  "DspfHeader": {"type": "object", "additionalProperties": false,
    "required": ["format_version", "hierarchy_divider", "bus_delimiters", "ground"],
    "properties": {
      "format_version": {"type": "string", "minLength": 1},
      "hierarchy_divider": {"type": "string", "minLength": 1},
      "bus_delimiters": {"type": ["string", "null"]},
      "ground": {"type": "string", "minLength": 1}}},
  "DspfSubckt": {"type": "object", "additionalProperties": false,
    "required": ["name", "ordered_pins", "source"],
    "properties": {
      "name": {"type": "string", "minLength": 1},
      "ordered_pins": {"type": "array", "uniqueItems": true, "minItems": 1, "items": {"type": "string", "minLength": 1}},
      "source": {"$ref": "#/$defs/LineRef"}}},
  "ParasiticGraph": {"type": "object", "additionalProperties": false,
    "required": ["pex_id", "header", "subckts", "nets", "elements", "device_taps", "unresolved"],
    "properties": {
      "pex_id": {"$ref": "#/$defs/Id"},
      "header": {"$ref": "#/$defs/DspfHeader"},
      "subckts": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/DspfSubckt"}},
      "nets": {"type": "array", "items": {"$ref": "#/$defs/RcNet"}},
      "elements": {"type": "array", "items": {"$ref": "#/$defs/RcElement"}},
      "device_taps": {"type": "array", "items": {"type": "object", "additionalProperties": false,
    "required": ["device_id", "model", "schematic_ids", "pins", "source"],
    "properties": {
      "device_id": {"type": "string"},
      "model": {"type": "string"},
      "schematic_ids": {"type": "array", "items": {"type": "string"}},
      "pins": {"type": "object", "additionalProperties": {"type": "string"}},
      "source": {"$ref": "#/$defs/LineRef"}}}},
      "unresolved": {"type": "array", "items": {"$ref": "#/$defs/LineRef"}}}},
  "Perturbation": {"type": "object", "additionalProperties": false,
    "required": ["sim_id", "element_ids", "scale", "metric_shift", "noise_floor", "diff"],
    "properties": {
      "sim_id": {"$ref": "#/$defs/Id"},
      "element_ids": {"type": "array", "minItems": 1, "uniqueItems": true, "items": {"type": "string"}},
      "scale": {"const": 0.9},
      "metric_shift": {"type": "number"},
      "noise_floor": {"type": "number", "exclusiveMinimum": 0},
      "diff": {"$ref": "#/$defs/A"}}},
  "Suspect": {"type": "object", "additionalProperties": false,
    "required": ["metric_id", "point", "rank", "subject_kind", "subject_id", "method", "score", "score_inputs", "coverage", "sources", "perturbation"],
    "properties": {
      "metric_id": {"$ref": "#/$defs/Id"},
      "point": {"$ref": "#/$defs/P"},
      "rank": {"type": "integer", "minimum": 1},
      "subject_kind": {"enum": ["net", "device"]},
      "subject_id": {"type": "string"},
      "method": {"enum": ["static_rc", "controlled_perturbation"]},
      "score": {"type": "number", "minimum": 0},
      "score_inputs": {"type": "object", "additionalProperties": {"type": ["number", "null"]}},
      "coverage": {"enum": ["complete", "partial", "excluded", "grounded_by_extraction", "unmapped"]},
      "sources": {"type": "array", "items": {"$ref": "#/$defs/LineRef"}},
      "perturbation": {"anyOf": [{"$ref": "#/$defs/Perturbation"}, {"type": "null"}]}}},
  "PostReport": {"type": "object", "additionalProperties": false,
    "required": ["schema_version", "pex_id", "simulations", "pre_vs_post", "top_rc", "gate1", "gate2"],
    "properties": {
      "schema_version": {"const": 1},
      "pex_id": {"$ref": "#/$defs/Id"},
      "simulations": {"type": "array", "items": {"$ref": "#/$defs/SimulationPoint"}},
      "pre_vs_post": {"type": "array", "items": {"$ref": "#/$defs/DeltaRow"}},
      "top_rc": {"type": "array", "items": {"$ref": "#/$defs/Suspect"}},
      "gate1": {"$ref": "urn:edastack:m2:common:v1#/$defs/Gate"},
      "gate2": {"$ref": "urn:edastack:m2:common:v1#/$defs/Gate"}}}
}''')


PHASE_NAMES = ("prepare_lvs", "pdb", "fmt", "check")
_TEXT_LIMIT = 32 * 1024 * 1024
CDL_LIMIT = 24 * 1024 * 1024
_DSPF_INCLUDE = re.compile(r"""^\s*\.include\s+(?:"([^"]+)"|'([^']+)'|(\S+))\s*(?:\$.*)?$""", re.I)


@dataclass(frozen=True)
class XrcPlan:
    profile_sha256: str
    deck: str
    input_tuple_sha256: str
    cwd: Path
    phases: tuple[tuple[str, ...], ...]
    dspf: str


def _dspf_path(primary: str) -> str:
    return f"dspf/{primary}.pex.dspf"


def _formatter_outputs(root: Path, primary: str) -> dict:
    prefix = f"{primary}.pex"
    paths = {}
    for kind, names in {
        "pex_report": (f"out/{prefix}.report", f"{prefix}.report", "out/pex.report"),
        "pex_netlist": (f"out/{prefix}.netlist", f"dspf/{prefix}.netlist", f"{prefix}.netlist"),
    }.items():
        present = [root / name for name in names if (root / name).exists() or (root / name).is_symlink()]
        if len(present) > 1 or (not present and kind == "pex_report"):
            raise ValueError(f"Missing or ambiguous Calibre formatter {kind}")
        if present:
            path = present[0]
            if path.resolve() != path.absolute() or not path.is_file() or not 0 < path.stat().st_size <= 64 * 1024 * 1024:
                raise ValueError(f"Invalid Calibre formatter {kind}")
            paths[kind] = path
    return paths


def build_xrc_plan(request: dict, profile: PexProfile, root: Path) -> XrcPlan:
    validate("pex", "PexRequest", request, pex=PEX_DEFS)
    if request["layout_primary"] != request["source_primary"] or request["source_primary"] != request["design"]["cell"]:
        raise ValueError("Source, layout and target DUT primary must match")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", request["layout_primary"]):
        raise ValueError("Invalid Calibre primary name")
    if (request["design"]["pdk"], request["design"]["stack"], request["rc_corner"], request["mode"]) != (
        profile.pdk, profile.stack, profile.rc_corner, profile.mode
    ):
        raise ValueError("Request does not match the resolved xRC profile")
    name = request["layout_primary"]
    calibre = (profile.calibre, "-64")
    turbo = ("-turbo", str(request.get("turbo", 2)))
    formatter = calibre + ("-xrc", "-fmt", "-all")
    if profile.mode == "rc":
        formatter += ("-g",)
    phases = (
        calibre + ("-lvs", "-hier", "-spice", f"svdb/{name}.sp", *turbo, "run.pex"),
        calibre + ("-xrc", "-pdb", "-" + profile.mode, *turbo, "run.pex"),
        formatter + ("run.pex",),
        (profile.spfchecker, _dspf_path(name)),
    )
    return XrcPlan(profile.profile_sha256, "run.pex", canonical_hash(request), root, phases, _dspf_path(name))


def derive_pex_deck(raw: bytes, primary: str, expected_counts: dict[str, int] | None = None) -> bytes:
    """Replace the known control directives while preserving the remaining TVF bytes."""
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", primary):
        raise ValueError("Unsafe Calibre primary")
    directives = {
        "layout": r"LAYOUT\s+(?:PATH|PRIMARY|SYSTEM)\b",
        "source": r"SOURCE\s+(?:PATH|PRIMARY|SYSTEM)\b",
        "lvs_report": r"LVS\s+REPORT\s+\"",
        "svdb": r"MASK\s+SVDB\s+DIRECTORY\b",
        "netlist": r"PEX\s+NETLIST\s+(?:SIMPLE\s+)?\"",
        "pex_report": r"PEX\s+REPORT\s+(?:(?:DISTRIBUTED|LUMPED)\s+)?(?:\"|NONE\b)",
        "virtual_connect": r"VIRTUAL\s+CONNECT\s+COLON\s+",
        "power_exclusion": r"PEX\s+EXTRACT\s+EXCLUDE\s+",
    }
    matchers = {key: re.compile(r"^\s*" + pattern, re.I) for key, pattern in directives.items()}
    lines = raw.decode("latin-1").splitlines(keepends=True)
    if not lines or not re.match(r"^#!\s*tvf\b", lines[0], re.I):
        raise ValueError("xRC deck must be a known TVF source")
    body = []
    counts = {name: 0 for name in directives}
    depth = 0
    opaque = False
    for line in lines[1:]:
        in_verbatim = depth > 0
        if in_verbatim or re.match(r"^\s*tvf::VERBATIM\s*\{", line):
            braces = re.findall(r"\\.|[{}]", line)
            depth += braces.count("{") - braces.count("}")
        if re.match(r"^\s*#\s*ENCRYPT\b", line, re.I):
            opaque = True
        elif re.match(r"^\s*#\s*END(?:_)?ENCRYPT\b", line, re.I):
            opaque = False
        directive = next((key for key, pattern in matchers.items() if pattern.match(line)), None)
        if directive and in_verbatim and not opaque:
            if line.rstrip().endswith("\\"):
                raise ValueError("Unexpected continued Calibre directive")
            counts[directive] += 1
            body.append("// edastack replacement: " + line)
        else:
            body.append(line)
    if (depth != 0 or any(counts[key] == 0 for key in ("layout", "source", "svdb", "netlist"))
            or expected_counts is not None and counts != expected_counts):
        raise ValueError("xRC deck control directives differ from the approved template")
    if not re.search(rb"(?im)^\s*#\s*DEFINE\s+RC_DECK\b", raw):
        raise ValueError("The RC_DECK branch is not enabled")
    header = (
        '#!tvf\ntvf::VERBATIM {\n'
        'LAYOUT PATH "inputs/layout.gds"\n'
        f'LAYOUT PRIMARY "{primary}"\nLAYOUT SYSTEM GDSII\n'
        'SOURCE PATH "inputs/source.cdl"\n'
        f'SOURCE PRIMARY "{primary}"\nSOURCE SYSTEM SPICE\n'
        'MASK SVDB DIRECTORY "svdb" XRC\n'
        'LVS REPORT "out/pex_lvs.report"\n'
        'VIRTUAL CONNECT COLON NO\n'
        f'PEX NETLIST "{_dspf_path(primary)}" DSPF SOURCENAMES\n'
        f'PEX REPORT DISTRIBUTED "out/{primary}.pex.report" ASCII LAYOUT MASK DIRECT\n}}\n'
    )
    return header.encode("ascii") + "".join(body).encode("latin-1")


def compile_pex_deck(profile: PexProfile, inputs: dict, root: Path, *, deck_bytes: bytes | None = None,
                     expected_counts: dict | None = None) -> Path:
    plan = build_xrc_plan(inputs, profile, root)
    raw = deck_bytes if deck_bytes is not None else Path(profile.deck).read_bytes()
    if not 0 < len(raw) <= _TEXT_LIMIT:
        raise ValueError("xRC template exceeds the byte bound or is empty")
    path = root / plan.deck
    with path.open("xb") as stream:
        stream.write(derive_pex_deck(raw, inputs["source_primary"], expected_counts))
    return path


def _logical_dspf(stream: Iterable[bytes], *, max_items: int, cdl: bool = False):
    previous = None
    seen = 0
    inline_comment = _CDL_COMMENT if cdl else _SPICE_COMMENT
    for number, raw in enumerate(stream, 1):
        if len(raw) > 65536:
            raise ValueError("DSPF physical line exceeds the parser bound")
        line = raw.decode("ascii").strip()
        # Preserve DSPF metadata records and strip inline comments before joining continuations.
        if not line.startswith("*"):
            line = inline_comment.sub(lambda match: "" if match["comment"] else match[0], line).rstrip()
        if not line:
            continue
        if line.startswith("+"):
            if previous is None:
                raise ValueError("Orphan DSPF continuation")
            previous = (previous[0] + " " + line[1:].strip(), previous[1], number)
            if len(previous[0]) > 65536:
                raise ValueError("DSPF logical line exceeds the parser bound")
        else:
            if previous:
                yield previous
            previous = (line, number, number)
            seen += 1
            if seen > max_items:
                raise ValueError("DSPF exceeds the item budget")
    if previous:
        yield previous


def read_dspf_interface(stream) -> tuple[str, list[str]]:
    """Read the DSPF header and complete primary port declaration within a byte bound."""
    remaining = 1024 * 1024

    def lines():
        nonlocal remaining
        while row := stream.readline(min(65537, remaining + 1)):
            remaining -= len(row)
            if remaining < 0:
                raise ValueError("DSPF interface exceeds the header byte bound")
            yield row

    header = False
    for line, _, _ in _logical_dspf(lines(), max_items=100000):
        tag, *tokens = line.split()
        if tag.upper() == "*|DSPF":
            header = bool(tokens)
        if tag.upper() == ".SUBCKT" and header and len(tokens) >= 2:
            return tokens[0], tokens[1:]
    raise ValueError("PEX netlist lacks a DSPF header or source subcircuit")


def _rc_value(value: str, kind: str) -> float:
    match = re.fullmatch(r"([+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[Ee][+-]?[0-9]+)?)([a-zA-Z]*)", value)
    if not match:
        raise ValueError(f"Invalid DSPF {kind} value {value!r}")
    number, suffix = match.groups()
    suffix = suffix.lower()
    unit = "ohm" if kind == "r" else "f"
    if suffix.endswith(unit) and suffix != "f":
        suffix = suffix[:-len(unit)]
    scale = {"": 1, "meg": 1e6, "k": 1e3, "m": 1e-3, "u": 1e-6, "n": 1e-9,
             "p": 1e-12, "f": 1e-15, "a": 1e-18}.get(suffix)
    if scale is None:
        raise ValueError(f"Unsupported DSPF {kind} units")
    result = float(number) * scale
    if result < 0 or not math.isfinite(result):
        raise ValueError(f"Invalid DSPF {kind} magnitude")
    return result


def _include_target(path: str, literal: str) -> str:
    relative_parts(literal)
    return (PurePosixPath(path).parent / literal).as_posix()


_DEVICE_PARAMETERS = re.compile(r"(?<!\S)(\$?)([A-Za-z_]\w*)\s*=\s*(\S+)")
_MOS_FINGERS = {"nf", "fingers"}
_MULTIPLIERS = {"m", "mf", "mr", "simM", "multi"} | _MOS_FINGERS
_DEVICE_DIMENSIONS = {"l", "w", "lt", "wt", "mimflag"}


@dataclass(frozen=True)
class _SpiceDevice:
    name: str
    nodes: tuple[str, ...]
    model: str
    parameters: dict[str, str]

    @property
    def mos(self):
        return len(self.nodes) == 4 and (self.name[0].upper() == "M" or bool(_MOS_MODEL.match(self.model)))


def _spice_device(line, *, cdl=False, multiplier_names: Iterable[str] = ()) -> _SpiceDevice | None:
    # Parameters and CDL annotations follow the model, including m/mf and
    # Calibre's geometry fields. Neither changes the positional terminals.
    fields = re.split(r"\s+(?:params:|\$?[A-Za-z_]\w*\s*=)", line, maxsplit=1, flags=re.I)[0].split()
    if len(fields) < 3:
        return None
    name, *nodes, model = fields
    if name[0].upper() == "X" and nodes[-1] == "/":
        nodes.pop()
    allowed_multipliers = _MULTIPLIERS | {str(name).casefold() for name in multiplier_names}
    parameters = {key.casefold(): value for dollar, key, value in _DEVICE_PARAMETERS.findall(line)
                  if (cdl or not dollar) and (key.casefold() in allowed_multipliers
                                               or key.casefold() in _DEVICE_DIMENSIONS)}
    return _SpiceDevice(name, tuple(nodes), model, parameters)


def _source_devices(cdl, subckt):
    devices = {}
    named_nets = set()
    inside = False
    for line, _, _ in _logical_dspf(BytesIO(cdl), max_items=1000000, cdl=True):
        tag, *tokens = line.split(maxsplit=2)
        if tag.upper() == ".SUBCKT":
            inside = bool(tokens) and matches_source_primary(tokens[0], subckt)
        elif inside and tag.upper() == ".ENDS":
            break
        elif inside and tag[0].upper() in "MX" and (device := _spice_device(line, cdl=True)):
            named_nets.update(net.casefold() for net in device.nodes)
            if device.mos or device.model.casefold().startswith(("rppoly", "mimcap")):
                key = device.name.casefold()
                if key in devices:
                    raise ValueError(f"Ambiguous CDL device {device.name}")
                devices[key] = device
        elif inside and tag[0].upper() in "RC":
            named_nets.update(net.casefold() for net in line.split()[1:3])
    return devices, named_nets


def _device_taps_agree(pins, nodes, roles, aliases, *, symmetric):
    by_role = {aliases.get(pin.upper(), pin.upper()): node for pin, node in pins.items()}
    if len(by_role) != len(pins) or not set(by_role.values()) <= set(nodes):
        return False
    orders = (nodes, nodes[::-1]) if symmetric else (nodes,)
    if not any(all(by_role.get(role, node) == node for role, node in zip(roles, order)) for order in orders):
        return False
    return True if by_role.keys() <= set(roles) else None


def _device_numbers(device, keys):
    try:
        return {key: netlist_number(value, spice=True) for key, value in device.parameters.items() if key in keys}
    except (DecimalException, KeyError, ValueError):
        return None


def _device_counts(device):
    factors = _device_numbers(device, _MULTIPLIERS)
    if factors is None or any(value <= 0 or value > 1000000 or value != value.to_integral_value()
                              for value in factors.values()):
        return None
    finger_fields = _MOS_FINGERS if device.mos else ()
    fingers = {int(value) for key, value in factors.items() if key in finger_fields}
    replicas = [int(value) for key, value in factors.items() if key not in finger_fields and value != 1]
    if len(replicas) > 1 or len(fingers) > 1:
        return None
    return (replicas[0] if replicas else 1, next(iter(fingers), 1))


def _matching_multiplicity(source, instances):
    devices = [source, *(device for device, _ in instances)]
    counts = [_device_counts(device) for device in devices]
    if None in counts:
        return False
    if any(m > 1 and nf > 1 for m, nf in counts):
        # With independent finger and replica counts, a split MOS must
        # preserve the finger geometry of each parallel copy.
        if len({nf for _, nf in counts}) != 1:
            return False
        expected, *factors = (m for m, _ in counts)
    else:
        expected, *factors = (m * nf for m, nf in counts)
    actual = sum(factors)
    dimensions = _device_numbers(source, _DEVICE_DIMENSIONS)
    extracted = [_device_numbers(device, _DEVICE_DIMENSIONS) for device, _ in instances]
    if dimensions is None or None in extracted:
        return False
    if all(geometry == dimensions for geometry in extracted):
        if actual != expected:
            raise ValueError(f"DSPF multiplicity for {source.name} differs from CDL ({actual} versus {expected})")
        return True
    # Calibre can divide or combine MOS widths at fixed length. Width and m
    # describe the parallel channel here. Finger parameters use model rules.
    if (source.mos and {"l", "w"} <= dimensions.keys()
            and all(not {"mf", "nf", "fingers"} & device.parameters.keys() for device in devices)
            and all(geometry.keys() == dimensions.keys() and all(
                geometry[key] == value for key, value in dimensions.items() if key != "w"
            ) for geometry in extracted)):
        return expected * dimensions["w"] == sum(scale * geometry["w"] for scale, geometry in zip(factors, extracted))
    return False


def _bind_device_taps(taps, instances, owners, subckt, ground, source_cdl):
    main = subckt["name"]
    sources, named_nets = _source_devices(source_cdl, main)
    grounds = {ground.casefold(), "0"}
    named_nets.update(grounds, (pin.casefold() for pin in subckt["ordered_pins"]))
    groups = defaultdict(list)
    unresolved_groups = set()

    def net_name(net):
        name = net.casefold()
        return "0" if name in grounds else name

    for key in dict.fromkeys(chain(instances, (key for _, key in taps))):
        # Match exact source names first. Calibre may retain a multiplier on
        # one row or split it into source-named @N devices.
        source = sources.get(key)
        if source is None and (replica := re.fullmatch(r"(.+)@[0-9]+", key)):
            source = sources.get(replica[1])
        if source is None:
            continue
        instance = instances.get(key)
        device = taps.get((main, key))
        if instance is None:
            raise ValueError(f"DSPF tap has no instance for {device['device_id']}")
        nodes = instance.nodes
        if instance.model.casefold() != source.model.casefold() or len(nodes) != len(source.nodes):
            raise ValueError(f"DSPF instance {instance.name} differs from its CDL model or terminal count")
        symmetric = len(nodes) == 2 and source.model.casefold().startswith("rppoly")
        taps_match = None
        if device is not None:
            roles = ("D", "G", "S", "B") if source.mos else ()
            if len(nodes) == 2:
                roles = ("PLUS", "MINUS")
            aliases = _MOS_TERMS if source.mos else {"POS": "PLUS", "NEG": "MINUS"}
            taps_match = _device_taps_agree(device["pins"], nodes, roles, aliases, symmetric=symmetric)
            if taps_match is False:
                raise ValueError(f"DSPF instance {instance.name} differs from its DSPF tap labels")
        nets = [owners.get((main, node), node if node.casefold() in named_nets else None) for node in nodes]
        observed = tuple(net_name(net) if net is not None else None for net in nets)
        expected = tuple(net_name(net) for net in source.nodes)
        orders = (expected, expected[::-1]) if symmetric else (expected,)
        if not any(all(net is None or net == source_net for net, source_net in zip(observed, order)) for order in orders):
            raise ValueError(f"DSPF instance {instance.name} has different terminal nets from CDL device {source.name}")
        source_key = source.name.casefold()
        if None in observed:
            unresolved_groups.add(source_key)
        groups[source_key].append((instance, device if taps_match is True else None))
    for key, group in groups.items():
        source = sources[key]
        if key not in unresolved_groups and _matching_multiplicity(source, group):
            for instance, bound in group:
                if bound is not None:
                    bound.update(model=instance.model, schematic_ids=[source.name])


def parse_dspf(pex_id: str, root: Path, netlist: ArtifactRef, includes: tuple[ArtifactRef, ...] = (),
               *, source_cdl: bytes | None = None, max_items: int = 1000000,
               pdk_profile=None) -> dict:
    if not 1 <= max_items <= 1000000:
        raise ValueError("Invalid DSPF parser budget")
    refs = {ref["path"]: ref for ref in (netlist, *includes)}
    multiplier_names = ()
    instance_tags = {"*|I"}
    port_tags = {"*|P", "*|S"}
    if pdk_profile is not None:
        try:
            multiplier_names = (pdk_profile.netlist_multiplier_attr,
                                pdk_profile.cdf.get("lvs_multiplier_name", ""))
            instance_tags = {str(value).upper() for value in pdk_profile.dspf_instance_prefixes}
            port_tags = {str(value).upper() for value in pdk_profile.dspf_port_prefixes}
        except AttributeError:
            multiplier_names = ()
    if len(refs) != len(includes) + 1 or any(
        (ref["host_id"], ref["run_id"], ref["job_id"]) != (netlist["host_id"], netlist["run_id"], netlist["job_id"])
        for ref in includes
    ):
        raise ValueError("DSPF includes have duplicate paths or different producer identities")
    if sum(ref["bytes"] for ref in refs.values()) > 128 * 1024 * 1024:
        raise ValueError("DSPF closure exceeds the total byte budget")
    active, visited = set(), set()
    header = {"format_version": "", "hierarchy_divider": "/", "bus_delimiters": None, "ground": ""}
    subckts, nets, owners, rc, device_taps, instances = {}, {}, {}, {}, {}, {}
    scope = [None, None]
    in_instances = False
    remaining = max_items

    def parse(ref):
        nonlocal remaining, in_instances
        path = ref["path"]
        if path in active or path in visited:
            raise ValueError("DSPF include cycle or repeated include")
        if len(active) >= 32:
            raise ValueError("DSPF include graph exceeds parser depth")
        active.add(path)
        with verified_artifact(root, ref) as stream:
            for line, start, end in _logical_dspf(stream, max_items=remaining):
                remaining -= 1
                if remaining < 0:
                    raise ValueError("DSPF closure exceeds the item budget")
                tokens = line.split()
                tag = tokens[0].upper()
                source = {"artifact_id": ref["artifact_id"], "line_start": start, "line_end": end}
                if tag == ".INCLUDE":
                    match = _DSPF_INCLUDE.fullmatch(line)
                    if not match:
                        raise ValueError("Unsupported DSPF include syntax")
                    target = _include_target(path, next(word for word in match.groups() if word is not None))
                    if target not in refs:
                        raise ValueError(f"DSPF dependency is missing: {target}")
                    parse(refs[target])
                elif tag in ("*|DSPF", "*|DIVIDER", "*|BUSBIT", "*|GROUND_NET"):
                    name = {"*|DSPF": "format_version", "*|DIVIDER": "hierarchy_divider",
                            "*|BUSBIT": "bus_delimiters", "*|GROUND_NET": "ground"}[tag]
                    if not tokens[1:]:
                        raise ValueError("Incomplete DSPF header")
                    header[name] = "".join(tokens[1:])
                elif tag == ".SUBCKT":
                    if scope[0] or len(tokens) < 3 or len(tokens[2:]) != len({pin.casefold() for pin in tokens[2:]}):
                        raise ValueError("Invalid or repeated DSPF subcircuit pins")
                    name = tokens[1]
                    if name.casefold() in subckts:
                        raise ValueError("Ambiguous DSPF subcircuit")
                    subckts[name.casefold()] = {"name": name, "ordered_pins": tokens[2:], "source": source}
                    scope[:] = [name, None]
                    in_instances = False
                elif re.fullmatch(r"\*\s*instance\s+section\s*", line, re.I):
                    in_instances = True
                elif tag == ".ENDS":
                    if not scope[0] or (len(tokens) > 1 and not matches_source_primary(tokens[1], scope[0])):
                        raise ValueError("DSPF subcircuit END does not match")
                    scope[:] = [None, None]
                    in_instances = False
                elif tag == "*|NET" and scope[0]:
                    if len(tokens) != 3 or (scope[0], tokens[1]) in nets:
                        raise ValueError("Invalid or duplicate DSPF net")
                    name, raw_cap = tokens[1:]
                    scope[1] = name
                    nets[scope[0], name] = {
                        "id": name, "schematic_name": name, "declared_total_f": _rc_value(raw_cap, "c"),
                        "ground_cap_f": 0.0, "coupling_incident_f": 0.0, "same_net_cap_f": 0.0,
                        "pairs": [], "coverage": "complete", "sources": [source],
                    }
                    owners[scope[0], name] = name
                elif tag in instance_tags | port_tags and scope[1]:
                    fields = line[len(tag):].strip().strip("()").split()
                    if not fields:
                        raise ValueError("DSPF tap has no node")
                    node = fields[0]
                    owner = owners.setdefault((scope[0], node), scope[1])
                    if owner != scope[1]:
                        raise ValueError("DSPF tap belongs to multiple nets")
                    if tag in instance_tags:
                        if len(fields) < 3:
                            raise ValueError("DSPF device tap is incomplete")
                        inst, pin = fields[1:3]
                        device = device_taps.setdefault((scope[0], inst.casefold()), {"device_id": inst, "model": "",
                                                    "schematic_ids": [], "pins": {}, "source": source})
                        if device["pins"].setdefault(pin, node) != node:
                            raise ValueError("Conflicting DSPF device pin mapping")
                elif source_cdl is not None and scope[0] and tag[0] in "MX":
                    if row := _spice_device(line, multiplier_names=multiplier_names):
                        name = row.name.casefold()
                        if name in instances:
                            raise ValueError("Duplicate DSPF instance")
                        instances[name] = row
                elif (not tag.startswith(("*", ".")) and tag[0] in "RC"
                      and ((scope[0] and not in_instances) or ref is not netlist)):
                    if len(tokens) < 4:
                        raise ValueError("Incomplete DSPF RC element")
                    key = (scope[0], tag)
                    if key in rc:
                        raise ValueError("Duplicate DSPF RC element")
                    rc[key] = (tokens[0], tokens[1:3], tokens[3], source, scope[1])
        active.remove(path)
        visited.add(path)

    parse(netlist)
    if visited != set(refs) or scope[0] or not subckts or not header["format_version"] or not header["ground"]:
        raise ValueError("DSPF header, subcircuit, or referenced closure is incomplete")
    if len(subckts) != 1:
        raise ValueError("v1 flat extraction requires exactly one DSPF subcircuit")
    subckt = next(iter(subckts.values()))
    main = subckt["name"]
    if source_cdl is not None and (instances or device_taps):
        _bind_device_taps(device_taps, instances, owners, subckt, header["ground"], source_cdl)
    elements = []
    element_ids = set()
    for (subckt, tag), (name, endpoints, raw, source, section) in rc.items():
        subckt = subckt or main
        if (subckt, tag) in element_ids:
            raise ValueError("Duplicate DSPF RC element across companion files")
        element_ids.add((subckt, tag))
        values = [None if pin == header["ground"] or pin == "0" else owners.get((subckt, pin)) for pin in endpoints]
        if any(value is None and pin not in (header["ground"], "0") for value, pin in zip(values, endpoints)):
            raise ValueError(f"Unmapped DSPF endpoint in {name} ({section or subckt})")
        nets_for_element = sorted(set(value for value in values if value is not None))
        if not nets_for_element:
            raise ValueError(f"DSPF element {name} has no signal net")
        if tag.startswith("R"):
            if len(nets_for_element) != 1 or any(value is None for value in values):
                raise ValueError(f"DSPF resistor {name} does not stay in its source net")
            kind = "r"
        else:
            kind = "ground_c" if None in values else "same_net_c" if len(nets_for_element) == 1 else "coupling_c"
        value = _rc_value(raw, kind)
        for net in nets_for_element:
            field = {"ground_c": "ground_cap_f", "same_net_c": "same_net_cap_f",
                     "coupling_c": "coupling_incident_f"}.get(kind)
            if field:
                nets[subckt, net][field] += value
        elements.append({"id": name, "kind": kind, "scope": subckt, "endpoints": endpoints,
                         "owner_nets": nets_for_element, "value_si": value, "raw_value": raw, "source": source})
    if not nets or not elements:
        raise ValueError("DSPF has no measured parasitic network")
    graph = {"pex_id": pex_id, "header": header, "subckts": list(subckts.values()),
             "nets": list(nets.values()), "elements": elements, "device_taps": list(device_taps.values()),
             "unresolved": []}
    return validate("pex", "ParasiticGraph", graph, pex=PEX_DEFS)


def matches_source_primary(extracted: str, source: str) -> bool:
    """DSPF uses SPICE subcircuit names."""
    return extracted.casefold() == source.casefold()


def dspf_pin_order(schematic: list[str], extracted: list[str]) -> list[int]:
    """Map unambiguous source pins to their DSPF indices, preserving native spelling."""
    indices = {pin.casefold(): i for i, pin in enumerate(extracted)}
    names = [pin.casefold() for pin in schematic]
    if len(indices) != len(extracted) or len(set(names)) != len(names) or set(names) != indices.keys():
        raise ValueError("DSPF ports differ from the frozen pin contract or collide by case")
    return [indices[name] for name in names]


def verified_dspf_path(manifest: dict) -> str:
    path = manifest["netlist"]["path"]
    if manifest.get("dspf_path", path) != path:
        raise ValueError("DSPF path differs from the formatter's published ArtifactRef")
    return path


def resolve_ports(snapshot: dict, dspf: dict, target: dict) -> tuple[dict, ...]:
    """Resolve Spectre formal pins to source-named DSPF pins on the frozen instance."""
    validate("pex", "DutTarget", target, pex=PEX_DEFS)
    sch = target["schematic_subckt"]
    dspf_master = target["dspf_subckt"]
    if not matches_source_primary(dspf_master, sch):
        raise ValueError("Spectre dspf_include requires identical schematic and DSPF masters")
    pins, nets = snapshot["formal_pins"], snapshot["actual_nets"]
    if snapshot["instance_path"] != target["instance_path"] or snapshot["subckt"] != sch:
        raise ValueError("DSPF target does not match the unique frozen schematic instance")
    matches = [entry["ordered_pins"] for entry in dspf["subckts"] if matches_source_primary(entry["name"], dspf_master)]
    if len(matches) != 1:
        raise ValueError("DSPF target is missing or ambiguous")
    extracted = matches[0]
    if len(pins) != len(nets):
        raise ValueError("Schematic DUT instance has a different number of actual nets and formal ports")
    return tuple({"sch_index": i, "sch_pin": pin, "dspf_index": j, "dspf_pin": extracted[j], "tb_net": nets[i],
                  "mapping_source": "exact" if pin == extracted[j] else "case_insensitive"}
                 for i, (pin, j) in enumerate(zip(pins, dspf_pin_order(pins, extracted))))


def _pair_resistance(elements: list[dict], left: str, right: str) -> float | None:
    # Parallel paths require conductance, not shortest-path resistance.
    links = [row for row in elements if row["kind"] == "r"]
    adjacency = defaultdict(set)
    for row in links:
        a, b = row["endpoints"]
        adjacency[a].add(b)
        adjacency[b].add(a)
    if left not in adjacency or right not in adjacency:
        return None
    if left == right:
        return 0.0
    connected, frontier = {left}, [left]
    while frontier:
        node = frontier.pop()
        for peer in adjacency[node] - connected:
            connected.add(peer)
            frontier.append(peer)
    if right not in connected:
        return None
    if len(connected) > 128:
        return None  # bounded dense nodal solve
    parents = {node: node for node in connected}

    def representative(node):
        while parents[node] != node:
            node = parents[node]
        return node

    links = [row for row in links if row["endpoints"][0] in connected]
    for row in links:
        a, b = row["endpoints"]
        if row["value_si"] == 0:
            parents[representative(a)] = representative(b)
    ground = representative(right)
    source = representative(left)
    if ground == source:
        return 0.0
    nodes = sorted({representative(node) for node in connected} - {ground})
    indices = {node: i for i, node in enumerate(nodes)}
    size = len(nodes)
    matrix = [[0.0] * (size + 1) for _ in nodes]
    resistances = [row["value_si"] for row in links if row["value_si"] > 0]
    scale = min(resistances)
    for row in links:
        a, b = map(representative, row["endpoints"])
        if a == b:
            continue
        conductance = scale / row["value_si"]
        for first, second in ((a, b), (b, a)):
            if first != ground:
                i = indices[first]
                matrix[i][i] += conductance
                if second != ground:
                    matrix[i][indices[second]] -= conductance
    matrix[indices[source]][-1] = 1.0
    for i in range(size):
        pivot = max(range(i, size), key=lambda j: abs(matrix[j][i]))
        matrix[i], matrix[pivot] = matrix[pivot], matrix[i]
        coefficient = matrix[i][i]
        if coefficient == 0:
            return None
        matrix[i] = [value / coefficient for value in matrix[i]]
        for j in range(size):
            if j != i and matrix[j][i]:
                factor = matrix[j][i]
                matrix[j] = [value - factor * other for value, other in zip(matrix[j], matrix[i])]
    value = matrix[indices[source]][-1] * scale
    return value if math.isfinite(value) and value >= 0 else None


def rank_parasitics(graph: dict, scope: dict, point: dict, *, top_n: int) -> tuple[dict, ...]:
    validate("pex", "AttributionScope", scope, pex=PEX_DEFS)
    if not 1 <= top_n <= 20:
        raise ValueError("Invalid Top-N bound")
    wanted = set(scope["net_ids"])
    if scope["include_coupling_neighbors"]:
        for edge in graph["elements"]:
            if edge["kind"] == "coupling_c" and wanted.intersection(edge["owner_nets"]):
                wanted.update(edge["owner_nets"])
    by_net = defaultdict(list)
    for edge in graph["elements"]:
        for name in wanted.intersection(edge["owner_nets"]):
            by_net[name].append(edge)
    candidates = []
    for net in graph["nets"]:
        if net["id"] not in wanted:
            continue
        related = by_net[net["id"]]
        pairs = [v for a, b in scope["tap_pairs"] if (v := _pair_resistance(related, a, b)) is not None]
        candidates.append((net, {"ground_cap_f": net["ground_cap_f"],
                                "coupling_incident_f": net["coupling_incident_f"],
                                "max_pair_res_ohm": max(pairs, default=None)}))
    keys = ("ground_cap_f", "coupling_incident_f", "max_pair_res_ohm")
    denominator = {key: max((v[key] or 0 for _, v in candidates), default=0) for key in keys}
    suspects = []
    for net, values in candidates:
        if all(value is None for value in values.values()):
            continue
        score = max((values[key] or 0) / denominator[key] if denominator[key] else 0.0 for key in keys)
        suspects.append({"metric_id": scope["metric_id"], "point": point, "subject_kind": "net", "subject_id": net["id"],
                         "method": "static_rc", "score": score, "coverage": net["coverage"], "sources": net["sources"],
                         "score_inputs": {**values, **{key + "_max": v for key, v in denominator.items()}},
                         "perturbation": None})
    suspects.sort(key=lambda row: (-row["score"], row["subject_id"]))
    return tuple(dict(row, rank=i) for i, row in enumerate(suspects[:top_n], 1))


def _site_admission(ctx: ToolContext, profile: PexProfile, primary: str) -> dict:
    from .onboarding import native_admission

    key = "/".join((profile.pdk, profile.stack, profile.rc_corner, profile.mode))
    admission = native_admission(ctx.settings, "pex", key)
    if admission is None:
        admission = getattr(ctx.settings, "native_pex_admissions", {}).get(key)
    if admission is None:
        raise ValueError("xRC profile has no site admission for this build and extraction mode")
    equivalent = {admission.get("profile_sha256")}
    extra = admission.get("equivalent_profile_sha256s")
    if isinstance(extra, (list, tuple, set)):
        equivalent.update(extra)
    if profile.profile_sha256 not in equivalent:
        raise ValueError("xRC site admission refers to a different PDK profile")
    for field in ("deck_sha256", "connectivity_sha256", "lvs_deck_sha256", "layermap_sha256"):
        validate("common", "Sha", admission[field])
    if not set(profile.required_aux) <= admission["auxiliary_sha256"].keys():
        raise ValueError("Site admission is missing required auxiliary fingerprints")
    if admission["auxiliary_sha256"].keys() - profile.aux_by_relative_name.keys():
        raise ValueError("Site admission has undeclared Calibre auxiliaries")
    for checksum in admission["auxiliary_sha256"].values():
        validate("common", "Sha", checksum)
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", primary):
        raise ValueError("Invalid Calibre primary name")
    declared = admission.get("required_outputs", {})
    if declared.keys() - set(PHASE_NAMES):
        raise ValueError("Site admission specifies outputs for an unknown xRC phase")
    required_outputs = {}
    for phase in PHASE_NAMES:
        if not isinstance(admission["terminal_markers"][phase], str) or not admission["terminal_markers"][phase].strip():
            raise ValueError("Site admission must identify each native terminal marker")
        paths = declared.get(phase, ())
        if not isinstance(paths, (tuple, list)) or any(not isinstance(path, str) for path in paths):
            raise ValueError("Site admission output paths must be a list of strings")
        resolved = []
        for path in paths:
            relative = path.replace("{primary_cell}", primary)
            relative_parts(relative)
            # Older site profiles recorded the native SVDB's design-specific filenames.
            suffix = {"prepare_lvs": "lvsf", "pdb": "pexf"}.get(phase)
            if suffix and re.fullmatch(rf"svdb/[A-Za-z0-9_.-]+\.{suffix}", relative):
                relative = f"svdb/{primary}.{suffix}"
            elif phase in {"fmt", "check"} and re.fullmatch(r"dspf/[A-Za-z0-9_.-]+\.dspf", relative):
                relative = _dspf_path(primary)
            resolved.append(relative)
        if len(set(resolved)) != len(resolved):
            raise ValueError("Duplicate xRC output after primary expansion")
        required_outputs[phase] = resolved
    if not all(isinstance(admission[field], str) and admission[field].strip()
               for field in ("engine_build", "checker_build", "ground")):
        raise ValueError("Site admission requires native build and ground identities")
    if not all(required_outputs[phase] for phase in ("prepare_lvs", "pdb")):
        raise ValueError("Site admission requires PHDB/xref and PDB evidence paths")
    return {**admission, "required_outputs": required_outputs}


def require_lvs_report_producer(receipt_ref: ArtifactRef, report_ref: ArtifactRef) -> None:
    if any(report_ref[key] != receipt_ref[key] for key in ("host_id", "run_id", "job_id")):
        raise ValueError("LVS report and receipt belong to different producers")


def _validate_lvs(args, ctx, site) -> tuple[dict, str, bytes, bytes]:
    lvs = validate("pex", "LvsReceipt", read_json_artifact(ctx, args["lvs_receipt"]), pex=PEX_DEFS)
    pins = validate("pex", "PinContract", read_json_artifact(ctx, args["pin_contract"]), pex=PEX_DEFS)
    layout = lvs["layout"]
    design = args["design"]
    if any(layout[name] != design[name] for name in ("lib", "cell", "stack", "pdk", "interface_sha256")) or layout["view"] == design["view"]:
        raise ValueError("LVS layout revision does not match the PEX design")
    if any(lvs[key] != args[key] for key in ("design", "gds", "cdl", "layout_primary", "source_primary")):
        raise ValueError("Clean LVS was not produced from these source/layout inputs")
    if lvs["connectivity_sha256"] != site["connectivity_sha256"] or lvs["deck_sha256"] != site["lvs_deck_sha256"]:
        raise ValueError("lvs_policy_mismatch")
    if pins["design"] != design or pins["cdl_primary"] != args["source_primary"] or pins["ground"] != site["ground"]:
        raise ValueError("Pin contract differs from the design, source primary or approved ground")
    if pins["aliases"]:
        raise ValueError("v1 requires exact source pin names")
    if len({p.casefold() for p in pins["ordered_pins"]}) != len(pins["ordered_pins"]):
        raise ValueError("Source pins collide under case-folding")
    require_lvs_report_producer(args["lvs_receipt"], lvs["report"])
    report = read_artifact(ctx, lvs["report"], limit=_TEXT_LIMIT).decode("utf-8", errors="replace")
    if not clean_lvs_report(report):
        raise ValueError("Frozen LVS report does not prove a clean comparison")
    gds = read_artifact(ctx, args["gds"], limit=72 * 1024 * 1024)
    cdl = read_artifact(ctx, args["cdl"], limit=CDL_LIMIT)
    target = [tokens for row, _, _ in _logical_dspf(BytesIO(cdl), max_items=1000000, cdl=True)
              if (tokens := row.split())[0].upper() == ".SUBCKT" and len(tokens) > 1
              and matches_source_primary(tokens[1], args["source_primary"])]
    if len(target) != 1 or target[0][1] != args["source_primary"] or target[0][2:] != pins["ordered_pins"]:
        raise ValueError("CDL primary and ordered pins differ from the frozen interface")
    tuple_sha = canonical_hash({"gds": args["gds"]["sha256"], "cdl": args["cdl"]["sha256"],
                               "layout": layout, "design": design, "sources": target[0][1:],
                               "connectivity": lvs["connectivity_sha256"], "deck": site["deck_sha256"],
                               "layermap": site["layermap_sha256"], "aux": site["auxiliary_sha256"],
                               "scope": ctx.run_id})
    return pins, tuple_sha, gds, cdl


def clean_lvs_report(report: str) -> bool:
    if re.search(r"(?i)\b(?:INCORRECT|NOT\s+EXTRACTED)\b", report):
        return False
    overall = re.search(r"(?im)^[ \t#*=-]*OVERALL[ \t]+COMPARISON[ \t]+RESULTS?[ \t]*(?::[ \t]*)?", report)
    if overall is None:
        return bool(re.fullmatch(r"(?i)COMPARISON[ \t]+RESULT[ \t]*:[ \t]*CORRECT", report.strip()))
    # Calibre places its whole-design verdict inside an ASCII art box.
    section = re.split(r"(?im)^[ \t*#=-]*CELL[ \t]+(?:SUMMARY|COMPARISON[ \t]+RESULTS?)\b",
                       report[overall.end():], maxsplit=1)[0]
    return bool(re.search(r"(?im)^[ \t#*=_|\\-]*CORRECT[ \t#*=_|\\-]*$", section))


_XRC_RUNNER = r'''
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

ROOT = Path.cwd()
spec = json.loads(Path("xrc.json").read_text())
site, profile = spec["site"], spec["profile"]
outputs = ROOT / "out"
outputs.mkdir()
phases = []

def persist(name, value):
    path = outputs / name
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, allow_nan=False))
    temporary.replace(path)

def sha(path):
    if not path.is_file() or not path.stat().st_size or path.stat().st_size > 64 * 1024 * 1024:
        raise ValueError("Missing or oversized native input: " + str(path))
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()

def site_input(name):
    path = Path(name).resolve(strict=True)
    allowed = tuple(Path(r) for r in (spec.get("readonly_roots") or spec.get("pdk_roots") or ("/opt/pdk", "/opt/eda")))
    if not any(path.is_relative_to(root) for root in allowed):
        raise ValueError("PDK input resolves outside the site PDK root")
    return path

def stage_aux(source, name, checksum):
    source = site_input(source)
    if source.is_dir():
        entries = {}
        target = Path(name)
        target.mkdir()
        total = 0
        for file in sorted(source.rglob("*")):
            if file.is_symlink() or len(entries) > 10000:
                raise ValueError("Unexpected directory layout in PDK auxiliary")
            if file.is_dir():
                continue
            total += file.stat().st_size
            if total > 128 * 1024 * 1024:
                raise ValueError("PDK auxiliary exceeds staging budget")
            relative = file.relative_to(source).as_posix()
            entries[relative] = sha(file)
            staged = target / relative
            staged.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(file, staged)
            if sha(staged) != entries[relative]:
                raise ValueError("PDK auxiliary changed during staging")
        encoded = json.dumps(entries, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        observed = hashlib.sha256(encoded).hexdigest()
    else:
        shutil.copyfile(source, name)
        observed = sha(Path(name))
    if observed != checksum:
        raise ValueError("PDK auxiliary fingerprint changed: " + name)
    return observed

def checked_closure(entry):
    paths = {}
    active = set()
    def visit(path):
        if path in paths or path in active:
            raise ValueError("Repeated or recursive DSPF include")
        if len(paths) + len(active) >= 128 or len(active) >= 32:
            raise ValueError("DSPF companion limit exceeded")
        if path.resolve() != path or not path.is_relative_to(ROOT / "dspf"):
            raise ValueError("DSPF companion path escaped its private root")
        checksum = sha(path)
        active.add(path)
        with path.open("r", encoding="ascii") as stream:
            for line in stream:
                if not re.match(r"^\s*\.include\b", line, re.I):
                    continue
                match = re.fullmatch(r"""\s*\.include\s+(?:"([^"]+)"|'([^']+)'|(\S+))\s*(?:\$.*)?""", line, re.I)
                literal = next((s for s in match.groups() if s is not None), "") if match else ""
                if not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*", literal) or set(literal.split("/")) & {".", ".."}:
                    raise ValueError("Invalid DSPF companion path")
                visit(path.parent / literal)
        active.remove(path)
        if sha(path) != checksum:
            raise ValueError("DSPF companion changed while reading its includes")
        paths[path] = checksum
    visit(entry)
    return {p.relative_to(ROOT).as_posix(): paths[p] for p in sorted(paths)}

def main():
    for directory in ("svdb", "dspf"):
        Path(directory).mkdir()
    deck_file = site_input(profile["deck"])
    if deck_file.stat().st_size > 32 * 1024 * 1024:
        raise ValueError("xRC deck exceeds size bound")
    deck = deck_file.read_bytes()
    if hashlib.sha256(deck).hexdigest() != site["deck_sha256"]:
        raise ValueError("xRC deck fingerprint changed")
    if sha(site_input(profile["layermap"])) != site["layermap_sha256"]:
        raise ValueError("Layer map fingerprint changed")
    staged = {}
    for name, checksum in site["auxiliary_sha256"].items():
        staged[name] = stage_aux(profile["aux_by_relative_name"][name], name, checksum)
    persist("deck_inputs.json", {"deck_sha256": site["deck_sha256"], "layermap_sha256": site["layermap_sha256"], "aux": staged})
    with Path("run.pex").open("xb") as stream:
        stream.write(derive_pex_deck(deck, spec["primary"], site.get("replacement_counts")))
    closure = []
    formatter_outputs = {}
    report_path = None
    for phase, argv in zip(("prepare_lvs", "pdb", "fmt", "check"), spec["argv"]):
        log = outputs / (phase + ".log")
        with log.open("xb") as stream:
            completed = subprocess.run(argv, stdout=stream, stderr=subprocess.STDOUT, check=False)
        if log.stat().st_size > 16 * 1024 * 1024:
            raise ValueError("Native log exceeds evidence budget")
        output = log.read_text(errors="replace")
        row = {"phase": phase, "exit_code": completed.returncode, "passed": False}
        phases.append(row)
        persist("phase_receipts.json", phases)
        build = site["checker_build"] if phase == "check" else site["engine_build"]
        if completed.returncode or site["terminal_markers"][phase] not in output or build not in output:
            row["reason"] = "native_terminal_or_build_mismatch"
            persist("phase_receipts.json", phases)
            return 3
        if phase == "prepare_lvs":
            if not clean_lvs_report(Path("out/pex_lvs.report").read_text(errors="replace")):
                row["reason"] = "lvs_not_correct"
                persist("phase_receipts.json", phases)
                return 4
            sha(Path("svdb") / (spec["primary"] + ".sp"))
        if phase == "fmt":
            closure = checked_closure(ROOT / spec["dspf"])
            declared = {name for paths in site.get("required_outputs", {}).values() for name in paths}
            for kind, path in _formatter_outputs(ROOT, spec["primary"]).items():
                if path.parent == ROOT and path.name not in declared:
                    # The normal collection roots are out/ and dspf/.
                    staged = outputs / path.name
                    shutil.copyfile(path, staged)
                    if sha(staged) != sha(path):
                        raise ValueError("Calibre formatter output changed during staging")
                    path = staged
                if kind == "pex_report":
                    report_path = path
                formatter_outputs[path.relative_to(ROOT).as_posix()] = sha(path)
            persist("closure.json", {"files": list(closure), "sha256": closure,
                                     "formatter_outputs": formatter_outputs})
        if phase == "check":
            if closure != checked_closure(ROOT / spec["dspf"]):
                raise ValueError("DSPF include closure changed during check")
            if any(sha(ROOT / name) != checksum for name, checksum in formatter_outputs.items()):
                raise ValueError("Calibre formatter output changed during check")
            if re.search(r"(?im)\b(?:ERROR|FATAL)\s*:|\bfound errors\b|\b[1-9][0-9]*\s+errors\b", output):
                row["reason"] = "spfchecker_errors"
                persist("phase_receipts.json", phases)
                return 4
        for artifact in site.get("required_outputs", {}).get(phase, ()):
            target = report_path if phase in ("fmt", "check") and artifact == "out/pex.report" else ROOT / artifact
            if target.resolve() != target or not target.is_relative_to(ROOT):
                raise ValueError("Native evidence escaped the private xRC directory")
            sha(target)
        row["passed"] = True
        persist("phase_receipts.json", phases)
    return 0

try:
    sys.exit(main())
except Exception as error:
    persist("error.json", {"error": str(error)})
    raise
'''


def _run_pex_native(ctx, request, profile, plan, site, gds, cdl):
    from .eda import RemoteJob, run_with_native_limits
    from .settings import configured_readonly_prefixes
    job = RemoteJob(ctx, "pex-xrc")
    if job.backend_name not in ("local", "local_ssh"):
        raise ValueError("xRC requires the admitted local or local SSH backend")
    runner = "\n\n".join(inspect.getsource(fn) for fn in (_dspf_path, _formatter_outputs, derive_pex_deck,
                                                         clean_lvs_report)) + _XRC_RUNNER
    readonly_roots = list(configured_readonly_prefixes(ctx.settings))
    for field_path in (getattr(profile, "deck", None), getattr(profile, "lvs_deck", None),
                       getattr(profile, "layermap", None), getattr(profile, "connectivity", None)):
        if isinstance(field_path, str) and field_path.startswith("/"):
            parent = str(PurePosixPath(field_path).parent)
            if parent not in readonly_roots:
                readonly_roots.append(parent)
    # The runner executes all phases in the same private cwd and SVDB.
    sources = {"inputs/layout.gds": gds, "inputs/source.cdl": cdl, "xrc.py": "from __future__ import annotations\n" + runner,
               "xrc.json": json.dumps({"profile": asdict(profile), "site": site,
                                       "readonly_roots": readonly_roots,
                                       "primary": request["source_primary"], "dspf": plan.dspf, "argv": plan.phases})}
    paths = {"run/out", "run/dspf", "run/run.pex", "run/svdb/" + request["source_primary"] + ".sp"}
    for phase, names in site.get("required_outputs", {}).items():
        # The legacy report name stands for the formatter's report, collected under out/.
        paths.update("run/" + name for name in names if phase not in {"fmt", "check"} or name != "out/pex.report")
    state = run_with_native_limits(job, sources, ["/usr/bin/python3", "xrc.py"], timeout=1200,
                                   collect=tuple(sorted(paths)))
    return job, state


def validate_pex_manifest(value: dict) -> dict:
    validate("pex", "PexManifest", value, pex=PEX_DEFS)
    if tuple(row["phase"] for row in value["phases"]) != PHASE_NAMES:
        raise ValueError("PEX manifest phase order is invalid")
    producer = value["netlist"]
    verified_dspf_path(value)
    identity = (producer["host_id"], producer["run_id"], producer["job_id"])
    if (producer["kind"] != "dspf" or any(
        (ref["host_id"], ref["run_id"], ref["job_id"]) != identity
        for ref in (value["graph"], value["deck"], *value["netlist_includes"])
    )):
        raise ValueError("PEX artifacts have inconsistent producer identities")
    for row in value["phases"]:
        ref = row["ref"]
        if ((ref["host_id"], ref["run_id"], ref["job_id"]) != identity or row["exit_code"] != 0
                or row["state"] != "completed" or not row["termination_verified"] or row["log"] is None):
            raise ValueError("PEX phase has no verified terminal success")
    if value["pin_contract_sha256"] != value["request"]["pin_contract"]["sha256"]:
        raise ValueError("PEX pin contract fingerprint does not agree with the request")
    if any(ref not in value["phases"][2]["outputs"] for ref in (producer, *value["netlist_includes"])):
        raise ValueError("PEX formatter did not publish the complete DSPF closure")
    return value


def _phase(job, ctx, name, argv, build, log, outputs) -> dict:
    backend = "local" if getattr(job, "backend_name", None) == "local" else "local_ssh"
    host_id = getattr(ctx.settings, "effective_host_id", ctx.settings.ssh_alias)
    return {"phase": name, "ref": {"backend": backend, "host_id": host_id, "run_id": ctx.run_id,
                                   "job_id": ctx.job_id, "operation_id": job.id, "request_sha256": job.ref.request_sha256,
                                   "native_id": name},
            "argv": list(argv), "build": build, "state": "completed", "exit_code": 0,
            "termination_verified": True, "log": log, "outputs": outputs}


def run_pex(args: dict, ctx: ToolContext) -> Observation:
    job = None
    try:
        validate("pex", "PexRequest", args, pex=PEX_DEFS)
        design = args["design"]
        profile = resolve_pex_profile(design["pdk"], design["stack"], args["rc_corner"], args["mode"])
        plan = build_xrc_plan(args, profile, Path("xrc"))
        site = _site_admission(ctx, profile, args["source_primary"])
        pins, tuple_sha, gds, cdl = _validate_lvs(args, ctx, site)
        job, state = _run_pex_native(ctx, args, profile, plan, site, gds, cdl)
        evidence = job.local / "evidence/run"
        phases_path = evidence / "out/phase_receipts.json"
        receipts = json.loads(phases_path.read_text()) if phases_path.is_file() else []
        if not state.get("termination_verified") or state.get("state") == "unknown":
            return job.observation("Original Calibre xRC job requires reconciliation").model_copy(
                update={"execution_status": "unknown", "evidence_level": "administrative"})
        if state["state"] != "completed" or state.get("returncode") != 0 or state.get("collection_error"):
            reason = next((r["reason"] for r in receipts if "reason" in r), None)
            publish_json(ctx, "xrc-diagnostic.json", "xrc_diagnostic", {"reason": reason, "phases": receipts})
            if reason in ("lvs_not_correct", "spfchecker_errors"):
                return Observation(execution_status="succeeded", verification_status="failed",
                                   summary="Native xRC prerequisite or checker rejected the extraction",
                                   data={"reason": reason})
            return job.observation("Calibre xRC stopped before DSPF publication", data={"reason": "xrc_incomplete"})
        if [(r["phase"], r["exit_code"], r["passed"]) for r in receipts] != [(p, 0, True) for p in PHASE_NAMES]:
            raise ValueError("Missing successful native phase receipt")
        netlist = artifact_ref(ctx, evidence / plan.dspf, "dspf")
        attestation = json.loads((evidence / "out/closure.json").read_text())
        closure = attestation["files"]
        companions = tuple(artifact_ref(ctx, evidence / relative, "dspf_include")
                           for relative in closure if relative != plan.dspf)
        observed = {ref["path"].removeprefix((evidence.relative_to(ctx.work_dir)).as_posix() + "/"): ref["sha256"]
                    for ref in (netlist, *companions)}
        if len(closure) != len(observed) or attestation["sha256"] != observed or set(closure) != observed.keys():
            raise ValueError("Collected DSPF differs from the checked native include closure")
        formatter = []
        formatter_hashes = {}
        formatted_paths = _formatter_outputs(evidence, args["source_primary"])
        for kind, path in formatted_paths.items():
            relative = path.relative_to(evidence).as_posix()
            ref = artifact_ref(ctx, path, kind)
            formatter_hashes[relative] = ref["sha256"]
            if relative not in observed:
                formatter.append(ref)
        if formatter_hashes != attestation["formatter_outputs"]:
            raise ValueError("Collected Calibre report or netlist differs from the native formatter output")
        pex_id = job.id
        graph = parse_dspf(pex_id, ctx.work_dir, netlist, companions, source_cdl=cdl)
        if (graph["header"]["ground"] != pins["ground"]
                or not matches_source_primary(graph["subckts"][0]["name"], args["source_primary"])):
            raise ValueError("DSPF source interface differs from the clean LVS pin contract")
        dspf_pin_order(pins["ordered_pins"], graph["subckts"][0]["ordered_pins"])
        if args["mode"] == "rc":
            if any(edge["kind"] == "coupling_c" for edge in graph["elements"]):
                raise ValueError("Grounded RC extraction unexpectedly contains cross-net coupling")
            for net in graph["nets"]:
                net.update(coupling_incident_f=None, coverage="grounded_by_extraction")
        graph_ref = publish_json(ctx, f"{job.id}/parasitics.json", "parasitic_graph", graph)
        phase_output = {
            "prepare_lvs": [artifact_ref(ctx, evidence / "out/pex_lvs.report", "lvs_report"),
                            artifact_ref(ctx, evidence / "svdb" / (args["source_primary"] + ".sp"), "layout_spice")],
            "fmt": [netlist, *companions, *formatter],
        }
        for name, paths in site.get("required_outputs", {}).items():
            outputs = phase_output.setdefault(name, [])
            collected = {ref["path"] for ref in outputs}
            for path in paths:
                output = formatted_paths["pex_report"] if name in {"fmt", "check"} and path == "out/pex.report" else evidence / path
                relative = output.relative_to(ctx.work_dir).as_posix()
                if relative not in collected:
                    outputs.append(artifact_ref(ctx, output, "xrc_database"))
                    collected.add(relative)
        phases = [_phase(job, ctx, name, argv, site["checker_build"] if name == "check" else site["engine_build"],
                         artifact_ref(ctx, evidence / "out" / (name + ".log"), "native_log"),
                         phase_output.get(name, [])) for name, argv in zip(PHASE_NAMES, plan.phases)]
        manifest = validate_pex_manifest({
            "schema_version": 1, "pex_id": pex_id, "request": args, "input_tuple_sha256": tuple_sha,
            "profile_sha256": profile.profile_sha256, "deck": artifact_ref(ctx, evidence / "run.pex", "xrc_deck"),
            "deck_inputs": [artifact_ref(ctx, evidence / "out/deck_inputs.json", "deck_inputs")],
            "connectivity_sha256": site["connectivity_sha256"], "naming": "source", "ground": graph["header"]["ground"],
            "excluded_nets": sorted(set(site.get("excluded_nets", []))), "phases": phases, "netlist": netlist,
            "dspf_path": netlist["path"],
            "netlist_includes": list(companions), "graph": graph_ref, "pin_contract_sha256": args["pin_contract"]["sha256"]})
        manifest_ref = publish_json(ctx, f"{job.id}/pex.json", "pex_manifest", manifest)
        receipt = emit_stage_receipt("pex", args, "completed", [ctx.job_id],
                                     [netlist, graph_ref, *(row["log"] for row in phases)],
                                     {"pex_manifest": manifest_ref})
        return job.observation("Calibre xRC and SPF checker produced a source-named DSPF", "passed",
                               data={"pex_manifest": manifest_ref, "dspf": netlist, "native_receipt": receipt,
                                     "gate1": make_gate(4, 4, 0, evidence=[r["log"] for r in phases]),
                                     "gate2": make_gate(1, 1, 0, evidence=[netlist]),
                                     "dspf_path": manifest["dspf_path"],
                                     # The legacy workflow consumes a direct DSPF file reference.
                                     "stage_outputs": {"pex_manifest": {"path": str(ctx.work_dir / netlist["path"]),
                                                                        "sha256": netlist["sha256"]}}})
    except (ValueError, TypeError, KeyError, OSError) as exc:
        if job is not None:
            publish_json(ctx, "xrc-diagnostic.json", "xrc_diagnostic", {"reason": str(exc)})
        return Observation(execution_status="succeeded" if job is not None else "not_run",
                           verification_status="failed" if job is not None else "not_evaluated",
                           evidence_level="native" if job is not None else "administrative",
                           summary="PEX evidence rejected" if job is not None else "PEX admission rejected",
                           data={"reason": str(exc)}, errors=[str(exc)])
