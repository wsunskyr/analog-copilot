"""Bounded, evidence-driven pre-layout sizing."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from fractions import Fraction
import json
import math
from pathlib import Path
import re
import subprocess
import time
import uuid

from .contracts import Observation, ToolContext, ToolDefinition
from .native_contracts import (canonical_hash, emit_stage_receipt, make_gate, measure_limit, publish_json,
                               published_schema, read_artifact, read_json_artifact, validate, validate_limit)
from .pdk_config import cdf_parameter_map
from .pdk_profile import load_pdk_profile
from .post_sim import (NetlistSnapshot, PointRunIncomplete, _missing, _spectre_analysis_file, _spectre_site,
                       freeze_maestro_input, markdown_table, measure_definition, metric_limit, metric_value,
                       model_replay_evidence, point_label, run_spectre_point)
from .sizing_optimizers import SizingEvaluation, _has_simulation_evidence, create_optimizer, score_candidate
from .sizing_plots import render_progress_plot, render_topk_table
from .spectre_guard import SpectreRedlineError, netlist_violations, require_accuracy, skill_violations


# Checkpoints with this marker used coordinate-aware DC measurements.
_DC_MEASUREMENT_CONTRACT = 1
_DC_MEASUREMENT_ANALYSES = {"dc", "op", "oppoint"}
_CDF_INSTANCE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


SIZING_DEFS = json.loads(r'''{
  "A": {"$ref": "urn:edastack:m2:common:v1#/$defs/ArtifactRef"},
  "Id": {"$ref": "urn:edastack:m2:common:v1#/$defs/Id"},
  "Sha": {"$ref": "urn:edastack:m2:common:v1#/$defs/Sha"},
  "Name": {"$ref": "urn:edastack:m2:common:v1#/$defs/Name"},
  "Point": {"$ref": "urn:edastack:m2:common:v1#/$defs/PointKey"},
  "Gate": {"$ref": "urn:edastack:m2:common:v1#/$defs/Gate"},
  "Design": {"$ref": "urn:edastack:m2:common:v1#/$defs/DesignRev"},
  "Spec": {"$ref": "urn:edastack:m2:common:v1#/$defs/MetricSpec"},
  "Axis": {"type": "object", "additionalProperties": false,
    "required": ["var", "unit", "tick_size", "min_tick", "max_tick", "start_tick", "step_ticks"],
    "properties": {
      "var": {"$ref": "#/$defs/Name"},
      "unit": {"enum": ["m", "1"]},
      "tick_size": {"type": "string", "pattern": "^(0\\.[0-9]*[1-9]|[1-9][0-9]*(\\.[0-9]*[1-9])?)$"},
      "min_tick": {"type": "integer", "minimum": 1},
      "max_tick": {"type": "integer", "minimum": 1},
      "start_tick": {"type": "integer", "minimum": 1},
      "step_ticks": {"type": "integer", "minimum": 1}}},
  "CdfBinding": {"type": "object", "additionalProperties": false,
    "required": ["axis", "instance_path", "master_lib", "master_cell", "field", "expected_old", "cdf_role"],
    "properties": {
      "axis": {"$ref": "#/$defs/Name"},
      "instance_path": {"type": "string", "minLength": 1},
      "master_lib": {"$ref": "#/$defs/Name"},
      "master_cell": {"$ref": "#/$defs/Name"},
      "field": {"$ref": "#/$defs/Name"},
      "expected_old": {"type": "string", "minLength": 1},
      "cdf_role": {"enum": ["finger_width", "length", "fingers", "multiplicity"]}}},
  "OperatingCheck": {"type": "object", "additionalProperties": false,
    "required": ["id", "point", "kind", "selector", "limit", "profile_rule"],
    "properties": {
      "id": {"$ref": "#/$defs/Id"},
      "point": {"$ref": "#/$defs/Point"},
      "kind": {"enum": ["functional_metric", "region", "vdsat_headroom"]},
      "selector": {"type": "string", "minLength": 1, "maxLength": 220},
      "limit": {"anyOf": [{"$ref": "urn:edastack:m2:common:v1#/$defs/Limit"}, {"type": "null"}]},
      "profile_rule": {"type": ["string", "null"], "maxLength": 200}}},
  "Objective": {"type": "object", "additionalProperties": false,
    "required": ["metric_id", "direction", "origin", "scale", "weight"],
    "properties": {
      "metric_id": {"$ref": "#/$defs/Id"},
      "direction": {"enum": ["min", "max"]},
      "origin": {"type": "number"},
      "scale": {"type": "number", "exclusiveMinimum": 0},
      "weight": {"type": "number", "exclusiveMinimum": 0}}},
  "SizingBudget": {"type": "object", "additionalProperties": false,
    "required": ["max_search_points", "max_wall_s", "per_point_s", "no_improve_limit", "no_valid_limit", "reserved_search_points", "reserved_recheck_s"],
    "properties": {
      "max_search_points": {"type": "integer", "minimum": 1, "maximum": 50, "default": 9},
      "max_wall_s": {"type": "integer", "minimum": 60, "maximum": 1800, "default": 600},
      "per_point_s": {"type": "integer", "minimum": 10, "maximum": 600, "default": 120},
      "no_improve_limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 3},
      "no_valid_limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 3},
      "reserved_search_points": {"type": "integer", "minimum": 0, "maximum": 10, "default": 0},
      "reserved_recheck_s": {"type": "integer", "minimum": 10, "maximum": 600, "default": 120}}},
  "SeedRef": {"type": "object", "additionalProperties": false,
    "required": ["skeleton_id", "expected_admission_sha256"],
    "properties": {
      "skeleton_id": {"$ref": "#/$defs/Sha"},
      "snapshot_id": {"$ref": "#/$defs/Sha"},
      "expected_admission_sha256": {"$ref": "#/$defs/Sha"}}},
  "SizingStart": {"type": "object", "additionalProperties": false,
    "required": ["action", "schema_version", "route", "dut", "tb", "test_plan", "expected_points", "gate1_checks", "specs", "objectives", "axes", "bindings", "budget", "apply"],
    "properties": {
      "action": {"const": "start"},
      "schema_version": {"const": 1},
      "route": {"enum": ["auto", "A", "B"]},
      "strategy": {"type": "string", "enum": ["coord_search", "adaptive_surrogate", "optuna_tpe"], "default": "coord_search"},
      "dut": {"$ref": "#/$defs/Design"},
      "tb": {"$ref": "#/$defs/Design"},
      "test_plan": {"$ref": "#/$defs/A"},
      "expected_points": {"type": "array", "minItems": 1, "uniqueItems": true, "items": {"$ref": "#/$defs/Point"}},
      "gate1_checks": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/OperatingCheck"}},
      "specs": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/Spec"}},
      "objectives": {"type": "array", "items": {"$ref": "#/$defs/Objective"}},
      "axes": {"type": "array", "minItems": 1, "maxItems": 6, "items": {"$ref": "#/$defs/Axis"}},
      "bindings": {"type": "array", "minItems": 1, "maxItems": 128, "items": {"$ref": "#/$defs/CdfBinding"}},
      "seed_ref": {"$ref": "#/$defs/SeedRef"},
      "budget": {"$ref": "#/$defs/SizingBudget"},
      "apply": {"type": "boolean"}}},
  "SizingStatus": {"type": "object", "additionalProperties": false,
    "required": ["action", "schema_version", "sizing_id"],
    "properties": {
      "action": {"const": "status"},
      "schema_version": {"const": 1},
      "sizing_id": {"$ref": "#/$defs/Id"}}},
  "SizingResume": {"type": "object", "additionalProperties": false,
    "required": ["action", "schema_version", "sizing_id", "expected_revision"],
    "properties": {
      "action": {"const": "resume"},
      "schema_version": {"const": 1},
      "sizing_id": {"$ref": "#/$defs/Id"},
      "expected_revision": {"type": "integer", "minimum": 0},
      "decision_receipt": {"$ref": "#/$defs/A"}}},
  "SizingToolArgs": {"oneOf": [{"$ref": "#/$defs/SizingStart"}, {"$ref": "#/$defs/SizingStatus"}, {"$ref": "#/$defs/SizingResume"}]},
  "FrozenTB": {"type": "object", "additionalProperties": false,
    "required": ["schema_version", "tb_sha256", "request", "tb_connectivity", "input_manifest", "bindings_manifest", "model_and_include_manifest", "profile_sha256", "gate_definition_sha256"],
    "properties": {
      "schema_version": {"const": 1},
      "tb_sha256": {"$ref": "#/$defs/Sha"},
      "request": {"$ref": "#/$defs/SizingStart"},
      "tb_connectivity": {"$ref": "#/$defs/A"},
      "input_manifest": {"$ref": "#/$defs/A"},
      "bindings_manifest": {"$ref": "#/$defs/A"},
      "model_and_include_manifest": {"$ref": "#/$defs/A"},
      "profile_sha256": {"$ref": "#/$defs/Sha"},
      "gate_definition_sha256": {"$ref": "#/$defs/Sha"},
      "seed_binding": {"type": "object", "additionalProperties": false,
        "required": ["skeleton_id", "snapshot_id", "contract_sha256", "target_admission_sha256", "target_profile_sha256", "spectre_admission_sha256", "initial_sizing_sha256"],
        "properties": {
          "skeleton_id": {"$ref": "#/$defs/Sha"},
          "snapshot_id": {"anyOf": [{"$ref": "#/$defs/Sha"}, {"type": "null"}]},
          "contract_sha256": {"$ref": "#/$defs/Sha"},
          "target_admission_sha256": {"$ref": "#/$defs/Sha"},
          "target_profile_sha256": {"$ref": "#/$defs/Sha"},
          "spectre_admission_sha256": {"$ref": "#/$defs/Sha"},
          "initial_sizing_sha256": {"$ref": "#/$defs/Sha"}}}}},
  "CandidateEvidence": {"type": "object", "additionalProperties": false,
    "required": ["candidate_id", "tb_sha256", "route", "vector", "native_run", "history", "point_id", "results", "netlists", "gate1", "gate2", "pareto_vector"],
    "properties": {
      "candidate_id": {"$ref": "#/$defs/Sha"},
      "tb_sha256": {"$ref": "#/$defs/Sha"},
      "route": {"enum": ["A", "B"]},
      "vector": {"type": "object", "minProperties": 1, "additionalProperties": {"type": "integer", "minimum": 1}},
      "native_run": {"$ref": "urn:edastack:m2:common:v1#/$defs/ExecRef"},
      "history": {"type": "string", "minLength": 1},
      "point_id": {"type": "string", "minLength": 1},
      "results": {"$ref": "#/$defs/A"},
      "netlists": {"type": "array", "items": {"$ref": "#/$defs/A"}},
      "gate1": {"$ref": "#/$defs/Gate"},
      "gate2": {"$ref": "#/$defs/Gate"},
      "pareto_vector": {"anyOf": [{"type": "array", "minItems": 1, "items": {"type": "integer"}}, {"type": "null"}]}}},
  "CandidatePoint": {"type": "object", "additionalProperties": false,
    "required": ["point", "completion", "log", "measurements", "oppoint"],
    "properties": {
      "point": {"$ref": "#/$defs/Point"},
      "completion": {"enum": ["complete", "failed", "missing", "unknown"]},
      "log": {"anyOf": [{"$ref": "#/$defs/A"}, {"type": "null"}]},
      "measurements": {"type": "object", "additionalProperties": {"$ref": "urn:edastack:m2:common:v1#/$defs/Measurement"}},
      "oppoint": {"type": "object", "additionalProperties": {"type": "object", "additionalProperties": {"type": ["number", "string", "null"]}}}}},
  "CandidateResults": {"type": "object", "additionalProperties": false,
    "required": ["run_id", "history", "point_id", "vector", "points"],
    "properties": {
      "run_id": {"type": "string", "minLength": 1},
      "history": {"type": "string", "minLength": 1},
      "point_id": {"type": "string", "minLength": 1},
      "vector": {"type": "object", "minProperties": 1, "additionalProperties": {"type": "integer", "minimum": 1}},
      "points": {"type": "array", "minItems": 1, "items": {"$ref": "#/$defs/CandidatePoint"}}}},
  "BestSoFar": {"type": "object", "additionalProperties": false,
    "required": ["schema_version", "sizing_id", "revision", "tb_sha256", "route_requested", "routes_used", "fallback_reason", "stop_reason", "charged_points", "no_improve", "no_valid", "frontier", "best_feasible", "best_diagnostic"],
    "properties": {
      "schema_version": {"const": 1},
      "sizing_id": {"$ref": "#/$defs/Id"},
      "revision": {"type": "integer", "minimum": 0},
      "tb_sha256": {"$ref": "#/$defs/Sha"},
      "route_requested": {"enum": ["auto", "A", "B"]},
      "routes_used": {"type": "array", "uniqueItems": true, "items": {"enum": ["A", "B"]}},
      "fallback_reason": {"type": ["string", "null"]},
      "stop_reason": {"enum": ["feasible", "no_improvement", "no_valid_points", "points_exhausted", "wall_exhausted", "grid_exhausted", "input_drift", "cancelled", "unknown_execution", "writeback_failed", "unavailable", null]},
      "charged_points": {"type": "integer", "minimum": 0},
      "no_improve": {"type": "integer", "minimum": 0},
      "no_valid": {"type": "integer", "minimum": 0},
      "frontier": {"type": "array", "items": {"$ref": "#/$defs/A"}},
      "best_feasible": {"anyOf": [{"$ref": "#/$defs/A"}, {"type": "null"}]},
      "best_diagnostic": {"anyOf": [{"$ref": "#/$defs/A"}, {"type": "null"}]}}},
  "CommitReceipt": {"type": "object", "additionalProperties": false,
    "required": ["candidate_id", "tb_sha256", "before", "after", "check_errors", "patch_receipt", "final_evidence", "state"],
    "properties": {
      "candidate_id": {"$ref": "#/$defs/Sha"},
      "tb_sha256": {"$ref": "#/$defs/Sha"},
      "before": {"$ref": "#/$defs/Design"},
      "after": {"anyOf": [{"$ref": "#/$defs/Design"}, {"type": "null"}]},
      "check_errors": {"type": ["integer", "null"], "minimum": 0},
      "patch_receipt": {"anyOf": [{"$ref": "#/$defs/A"}, {"type": "null"}]},
      "final_evidence": {"anyOf": [{"$ref": "#/$defs/A"}, {"type": "null"}]},
      "state": {"enum": ["not_run", "discarded", "unknown", "committed"]}}},
  "Tradeoff": {"type": "object", "additionalProperties": false,
    "required": ["sizing_id", "revision", "tb_sha256", "stop_reason", "best_so_far", "unmet_specs", "option_ids", "reserved_points", "deadline"],
    "properties": {
      "sizing_id": {"$ref": "#/$defs/Id"},
      "revision": {"type": "integer", "minimum": 0},
      "tb_sha256": {"$ref": "#/$defs/Sha"},
      "stop_reason": {"type": "string", "minLength": 1},
      "best_so_far": {"$ref": "#/$defs/A"},
      "unmet_specs": {"type": "array", "items": {"type": "object", "additionalProperties": false,
    "required": ["metric_id", "point", "measured", "unit", "limit", "margin", "evidence"],
    "properties": {
      "metric_id": {"$ref": "#/$defs/Id"},
      "point": {"$ref": "#/$defs/Point"},
      "measured": {"type": ["number", "null"]},
      "unit": {"type": "string"},
      "limit": {"$ref": "urn:edastack:m2:common:v1#/$defs/Limit"},
      "margin": {"type": ["number", "null"]},
      "evidence": {"anyOf": [{"$ref": "#/$defs/A"}, {"type": "null"}]}}}},
      "option_ids": {"type": "array", "minItems": 2, "maxItems": 3, "uniqueItems": true, "items": {"enum": ["stop_keep_evidence", "continue_reserved", "revise_specs"]}},
      "reserved_points": {"type": "integer", "minimum": 0},
      "deadline": {"type": "string", "format": "date-time"}}},
  "SizingResult": {"type": "object", "additionalProperties": false,
    "required": ["schema_version", "sizing_id", "revision", "state", "best", "active_ref", "commit", "tradeoff"],
    "properties": {
      "schema_version": {"const": 1},
      "sizing_id": {"$ref": "#/$defs/Id"},
      "revision": {"type": "integer", "minimum": 0},
      "state": {"enum": ["freezing", "preflight", "searching", "reconcile_required", "awaiting_tradeoff", "validating_choice", "writeback", "fixed_recheck", "completed", "stopped", "failed", "cancelled"]},
      "best": {"anyOf": [{"$ref": "#/$defs/A"}, {"type": "null"}]},
      "active_ref": {"anyOf": [{"$ref": "urn:edastack:m2:common:v1#/$defs/ExecRef"}, {"type": "null"}]},
      "commit": {"anyOf": [{"$ref": "#/$defs/CommitReceipt"}, {"type": "null"}]},
      "tradeoff": {"anyOf": [{"$ref": "#/$defs/A"}, {"type": "null"}]}}}
}''')


@dataclass(frozen=True)
class FrozenTB:
    manifest: dict
    snapshots: tuple[NetlistSnapshot, ...]
    setup: dict
    rules: dict

    @property
    def request(self) -> dict:
        return self.manifest["request"]

    @property
    def sha256(self) -> str:
        return self.manifest["tb_sha256"]


def _validate_start(args, *, use_seed=False):
    validate("sizing", "SizingStart", args, sizing=SIZING_DEFS)
    if (args["dut"]["pdk"], args["dut"]["stack"]) != (args["tb"]["pdk"], args["tb"]["stack"]):
        raise ValueError("DUT and testbench PDK/stack differ")
    points = {canonical_hash(p) for p in args["expected_points"]}
    metrics = {(spec["id"], canonical_hash(spec["point"])) for spec in args["specs"]}
    if len(metrics) != len(args["specs"]) or {pair[1] for pair in metrics} - points:
        raise ValueError("Specifications must identify unique measurements on declared points")
    for spec in args["specs"]:
        validate_limit(spec["limit"])
    objectives = [row["metric_id"] for row in args["objectives"]]
    if len(set(objectives)) != len(objectives) or not set(objectives) <= {pair[0] for pair in metrics}:
        raise ValueError("Every objective must refer to a declared metric once")
    checks = args["gate1_checks"]
    check_keys = {(check["id"], canonical_hash(check["point"])) for check in checks}
    if len(check_keys) != len(checks) or {key[1] for key in check_keys} - points:
        raise ValueError("Operating checks must identify unique declared points")
    if check_keys & metrics:
        raise ValueError("Operating checks and specs must use different IDs at the same point")
    if not any(check["kind"] == "functional_metric" for check in checks):
        raise ValueError("Gate 1 requires at least one functional measurement")
    for check in checks:
        if (check["kind"] != "region" and check["limit"] is None
                or check["kind"] != "functional_metric" and not check["profile_rule"]):
            raise ValueError("Operating check does not declare its required limit or profile rule")
        if check["limit"] is not None:
            validate_limit(check["limit"])
    axes = {axis["var"]: axis for axis in args["axes"]}
    if len(axes) != len(args["axes"]):
        raise ValueError("Duplicate sizing axis")
    for axis in axes.values():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", axis["var"]):
            raise ValueError("Sizing axis must be a Spectre parameter")
        if axis["min_tick"] > axis["max_tick"] or (
            not use_seed and not axis["min_tick"] <= axis["start_tick"] <= axis["max_tick"]
        ):
            raise ValueError("Sizing start is outside its legal grid")
        if len(axis["tick_size"]) > 24 or axis["max_tick"] > 10**12:
            raise ValueError("Sizing axis exceeds the numerical grid bound")
    bound = set()
    for binding in args["bindings"]:
        if use_seed and args["apply"] and not _CDF_INSTANCE_NAME.fullmatch(binding["instance_path"]):
            raise ValueError("Sizing writeback requires top-level CDF instance bindings")
        mapping = cdf_parameter_map(args["dut"]["pdk"], binding["master_lib"], binding["master_cell"])
        role = binding["cdf_role"]
        identity = (binding["instance_path"], binding["field"])
        fields = mapping.get("fields", {})
        if role not in fields:
            raise ValueError(f"CDF role {role} is unsupported for {binding['master_lib']}/{binding['master_cell']}")
        if (binding["axis"] not in axes or fields[role] != binding["field"] or identity in bound):
            raise ValueError("CDF binding is absent, duplicated or inconsistent with the PDK map")
        bound.add(identity)
        axis = axes[binding["axis"]]
        if role in ("fingers", "multiplicity"):
            if axis["unit"] != "1" or axis["tick_size"] != "1":
                raise ValueError("Fingers and multiplicity use positive integer ticks")
        elif axis["unit"] != "m":
            raise ValueError("Width and length require metre grid ticks")
    if set(axes) != {binding["axis"] for binding in args["bindings"]}:
        raise ValueError("Every sizing axis must bind a CDF parameter")
    budget = args["budget"]
    if budget["reserved_search_points"] >= budget["max_search_points"] or budget["reserved_recheck_s"] >= budget["max_wall_s"]:
        raise ValueError("Reserved work must fit within the total sizing budget")


_SEED_AXIS_FIELDS = {"finger_width": "w_m", "length": "l_m", "fingers": "fingers", "multiplicity": "m"}


def _resolve_sizing_seed(request, plan, ctx, config_sha):
    from .topology_library import TopologyLibrary, _device_rule, _range, _target

    ref, dut = request["seed_ref"], request["dut"]
    library = TopologyLibrary.from_settings(ctx.settings)
    supplies = {Decimal(value) for name, value in plan["nominal"]["coordinates"].items()
                if name.casefold() in {"vdd_v", "vdd"}}
    if len(supplies) > 1:
        raise ValueError("Conflicting nominal supply coordinates in the testbench")
    nominal_vdd = next(iter(supplies), None)
    profile = library.target_profile(dut["pdk"], dut["stack"], float(nominal_vdd) if nominal_vdd is not None else None)
    if profile is None:
        raise ValueError("Topology seed requires an admitted target PDK profile")
    target = _target(profile)
    if ((target["pdk_id"], target["stack"], target["config_sha256"]) != (dut["pdk"], dut["stack"], config_sha)
            or nominal_vdd is not None and nominal_vdd != Decimal(str(target["vdd_v"]))):
        raise ValueError("Topology target profile differs from the frozen DUT process or testbench supply")
    if target["admission_sha256"] != ref["expected_admission_sha256"]:
        raise ValueError("Topology target admission SHA-256 drifted")
    resolved = library.resolve(ref["skeleton_id"], target, ref.get("snapshot_id"))
    if resolved["blockers"]:
        raise ValueError("Topology seed is blocked: " + "; ".join(resolved["blockers"]))
    skeleton, sizing = resolved["skeleton"], resolved["initial_sizing"]
    devices = {item["id"]: item for item in skeleton["devices"]}
    axes = {item["var"]: dict(item) for item in request["axes"]}
    starts = {}
    for binding in request["bindings"]:
        path, axis_name, role = binding["instance_path"], binding["axis"], binding["cdf_role"]
        master = sizing["device_masters"].get(path)
        if master is None or (master["lib"], master["cell"]) != (binding["master_lib"], binding["master_cell"]):
            raise ValueError(f"Topology seed master differs from the declared CDF binding for {path}")
        value = sizing["concrete_w_l_fingers"].get(path, {}).get(_SEED_AXIS_FIELDS[role])
        if value is None:
            raise ValueError(f"Topology seed lacks a concrete {role} for {path}")
        axis = axes[axis_name]
        step = Fraction(axis["tick_size"])
        ticks = Fraction(str(value)) / step
        if ticks.denominator != 1 or not axis["min_tick"] <= ticks <= axis["max_tick"]:
            raise ValueError(f"Topology seed for {path}/{role} is outside the legal axis grid")
        rule = _device_rule(target["device_rules"], devices[path])
        if role in {"finger_width", "length"}:
            low, high, grid = _range(rule, "w" if role == "finger_width" else "l", unit="_m")
            bottom, top = axis["min_tick"] * step, axis["max_tick"] * step
            if grid is None or step % grid or bottom < low or high is not None and top > high:
                raise ValueError(f"Axis range or ticks for {path}/{role} exceed the target rules")
        elif role == "fingers" and axis["max_tick"] > rule.get("max_fingers", 0):
            raise ValueError(f"Axis range for {path}/fingers exceeds the target rules")
        start_tick = int(ticks)
        if axis_name in starts and starts[axis_name] != start_tick:
            raise ValueError(f"Topology seed has inconsistent starts for the shared axis {axis_name}")
        starts[axis_name] = start_tick
        axis["start_tick"] = start_tick
    manifest = {"skeleton_id": skeleton["id"], "snapshot_id": (resolved["snapshot"] or {}).get("id"),
                "contract_sha256": canonical_hash(skeleton["contract"]),
                "target_admission_sha256": target["admission_sha256"], "target_profile_sha256": canonical_hash(target),
                "initial_sizing_sha256": canonical_hash(sizing)}
    return {**request, "axes": list(axes.values())}, manifest


def freeze_testbench(request: dict, ctx: ToolContext) -> FrozenTB:
    seeded = "seed_ref" in request
    _validate_start(request, use_seed=seeded)
    plan = read_json_artifact(ctx, request["test_plan"])
    if plan["tb"] != request["tb"] or plan["dut"] != request["dut"]:
        raise ValueError("Saved test plan does not match the DUT and testbench revisions")
    if plan["nominal"] not in request["expected_points"]:
        raise ValueError("The nominal operating point is absent from the sizing plan")
    if plan["saved_bindings"] != request["bindings"]:
        raise ValueError("Saved CDF binding and original values differ from the request")
    from .pdk_registry import get_pdk_config
    profile_sha = get_pdk_config(request["dut"]["pdk"])["config_sha256"]
    seed_binding = {}
    if seeded:
        request, seed = _resolve_sizing_seed(request, plan, ctx, profile_sha)
        seed_binding["seed_binding"] = seed
    refs = [plan[k] for k in ("tb_connectivity", "input_manifest", "bindings_manifest", "model_and_include_manifest")]
    for ref in refs:
        read_artifact(ctx, ref, limit=8 * 1024 * 1024)
    snapshot_index = read_json_artifact(ctx, plan["input_manifest"])
    rows = snapshot_index["snapshots"]
    snapshots = {}
    for ref in rows:
        source = read_json_artifact(ctx, ref)
        point = source["point"]
        key = canonical_hash(point)
        if key in snapshots or source["design"] != request["dut"]:
            raise ValueError("Duplicate point or wrong DUT revision in testbench snapshot")
        snapshots[key] = freeze_maestro_input(source, point, ctx)
    expected = [canonical_hash(row) for row in request["expected_points"]]
    if snapshots.keys() != set(expected):
        raise ValueError("Frozen testbench does not cover all test/corner/analysis coordinates")
    for spec in request["specs"]:
        definitions = snapshots[canonical_hash(spec["point"])].measurements
        if spec["id"] not in definitions or canonical_hash(definitions[spec["id"]]) != spec["definition_sha256"]:
            raise ValueError("A required metric differs from the frozen evaluator")
    site = _spectre_site(ctx, request["dut"])
    if seeded:
        site_sha = canonical_hash(site)
        if site.get("admission_sha256", site_sha) != seed["target_admission_sha256"]:
            raise ValueError("Native Spectre admission differs from the topology target")
        seed["spectre_admission_sha256"] = site_sha
    rules = site.get("operating_rules", {})
    gate_sha = canonical_hash({name: request[name] for name in ("expected_points", "gate1_checks", "specs", "objectives")})
    inputs = {"dut": request["dut"], "tb": request["tb"], "gate": gate_sha, "profile": profile_sha,
              "axes": request["axes"], "bindings": request["bindings"], "rules": rules,
              "artifacts": [r["sha256"] for r in refs],
              "snapshots": [snapshots[key].manifest["freeze_sha256"] for key in expected], **seed_binding}
    fingerprint = canonical_hash(inputs)
    manifest = validate("sizing", "FrozenTB", {
        "schema_version": 1, "tb_sha256": fingerprint, "request": request,
        "tb_connectivity": refs[0], "input_manifest": refs[1], "bindings_manifest": refs[2],
        "model_and_include_manifest": refs[3], "profile_sha256": profile_sha, "gate_definition_sha256": gate_sha,
        **seed_binding,
    }, sizing=SIZING_DEFS)
    return FrozenTB(manifest, tuple(snapshots[key] for key in expected), plan, rules)


def verify_frozen_tb(freeze: FrozenTB, active: FrozenTB, *, candidate: dict | None = None) -> None:
    if freeze.sha256 != active.sha256 or len(freeze.snapshots) != len(active.snapshots):
        raise ValueError("Frozen testbench, design revision, or model inputs drifted")
    if any(left.readback() != right.readback() for left, right in zip(freeze.snapshots, active.snapshots)):
        raise ValueError("Readback of frozen Spectre bundle differs")
    if candidate is not None:
        axes = {a["var"]: a for a in freeze.request["axes"]}
        if candidate.keys() != axes.keys() or any(
               type(tick) is not int or not axes[name]["min_tick"] <= tick <= axes[name]["max_tick"]
               for name, tick in candidate.items()):
            raise ValueError("Candidate vector is outside the frozen domain")


def _point_map(evidence: dict) -> dict:
    points = {}
    for row in evidence.get("points", []):
        key = canonical_hash(row["point"])
        if key in points:
            raise ValueError("Sizing evidence contains duplicate result points")
        points[key] = row
    return points


def _verify_resumed_candidates(freeze, frontier, ctx, dc_measurement_contract):
    if any(model_replay_evidence(candidate.get("simulations", ())) for candidate in frontier):
        raise ValueError("Saved sizing candidates lack verified historical model fingerprints")
    dc_snapshots = [snapshot for snapshot in freeze.snapshots
                    if snapshot.manifest["point"]["analysis"] in _DC_MEASUREMENT_ANALYSES]
    if not dc_snapshots or not frontier:
        return
    if dc_measurement_contract != _DC_MEASUREMENT_CONTRACT:
        measured = [(spec["point"], spec["id"]) for spec in freeze.request["specs"]]
        measured.extend((check["point"], check["selector"]) for check in freeze.request["gate1_checks"]
                        if check["kind"] == "functional_metric")
        definitions = (snapshot.measurements.get(name, {}) for snapshot in dc_snapshots for point, name in measured
                       if point == snapshot.manifest["point"])
        if any({"axis_signal", "at"} & definition.keys()
               or definition.get("kind") in {"idd", "icc", "power_w", "dc_offset_v", "offset_v"}
               for definition in definitions):
            raise ValueError("Saved sizing candidates lack verification under the current DC measurement rules")
    site = _spectre_site(ctx, freeze.request["dut"])
    expected = {canonical_hash(snapshot.manifest["point"]):
                _spectre_analysis_file(snapshot, snapshot.manifest["point"]["analysis"], ctx, site)
                for snapshot in dc_snapshots}
    for candidate in frontier:
        results = _point_map({"points": candidate["simulations"]})
        for key, filename in expected.items():
            files = results.get(key, {}).get("raw_results", ())
            if not files or files[0]["kind"] != "psfascii" or not files[0]["path"].endswith(f"/result.raw/{filename}"):
                raise ValueError(f"Saved sizing candidate uses a different DC result file. Expected {filename}.")


def _functional_check(freeze, point, check):
    if check["kind"] == "functional_metric":
        measured = point["measurements"].get(check["id"])
        if not measured or measured["status"] != "measured" or measured["analysis_file"] is None:
            return None
        return measure_limit(measured["value"], check["limit"])[0]
    rule = freeze.rules.get(check["profile_rule"])
    values = point["oppoint"].get(check["selector"])
    if not rule or not values or rule.get("build") != point.get("build") or values.get("model") != rule.get("model"):
        return None
    if check["kind"] == "region":
        actual = values.get(rule.get("region_param", "region"))
        return actual in rule["allowed_regions"] if actual is not None and rule.get("allowed_regions") else None
    vds, vdsat = values.get("vds"), values.get("vdsat")
    polarity = rule.get("polarities", {}).get(values.get("direction"))
    if (polarity not in (1, -1) or any(type(v) not in (int, float) or not math.isfinite(v) for v in (vds, vdsat))):
        return None
    return measure_limit(polarity * (vds - vdsat), check["limit"])[0]


def evaluate_gate1(freeze: FrozenTB, evidence: dict) -> dict:
    expected = {canonical_hash(p) for p in freeze.request["expected_points"]}
    checks = freeze.request["gate1_checks"]
    points = _point_map(evidence)
    reasons, refs = set(), []
    evaluated = failed = 0
    if points.keys() - expected or evidence.get("tb_sha256") != freeze.sha256:
        return make_gate(len(expected) + len(checks), 1, 1, reasons=["point_identity_mismatch"])
    for key in expected:
        point = points.get(key)
        if not point or point.get("log") is None or point["completion"] in ("missing", "unknown"):
            reasons.add("missing_point")
            continue
        refs.append(point["log"])
        evaluated += 1
        if point["completion"] != "complete":
            failed += 1
            reasons.add("convergence_failed")
    for check in checks:
        row = points.get(canonical_hash(check["point"]))
        answer = _functional_check(freeze, row, check) if row and row["completion"] == "complete" and row["log"] else None
        if answer is None:
            reasons.add("missing_operating_evidence")
        else:
            evaluated += 1
            if not answer:
                failed += 1
                reasons.add("operating_check_failed")
    replays = model_replay_evidence(evidence.get("simulations", ()))
    if replays:
        reasons.add("historical_model_unverified")
        refs.extend(replays)
    return make_gate(len(expected) + len(checks) + len(replays), evaluated, failed, reasons=reasons, evidence=refs)


def evaluate_gate2(freeze: FrozenTB, evidence: dict, gate1: dict) -> dict:
    specs = freeze.request["specs"]
    if gate1["status"] != "passed":
        return make_gate(len(specs), 0, 0, reasons=["gate1_not_passed"])
    points = _point_map(evidence)
    refs, missing, failed = [], 0, 0
    for spec in specs:
        value = points[canonical_hash(spec["point"])]["measurements"].get(spec["id"])
        if (not value or value["status"] != "measured" or value["unit"] != spec["unit"]
                or value["analysis_file"] is None):
            missing += 1
            continue
        passed, _margin = measure_limit(value["value"], spec["limit"])
        failed += not passed
        refs.append(value["analysis_file"])
    return make_gate(len(specs), len(specs) - missing, failed,
                     reasons=["missing_spec_measurement"] if missing else (), evidence=refs)


def _ticks(value: Decimal) -> int:
    return int(value.to_integral_value(rounding=ROUND_HALF_UP))


def _pareto_vector(freeze, evidence):
    if (evidence["gate1"]["status"] != "passed" or
            evidence["gate2"]["required"] != evidence["gate2"]["evaluated"]):
        return None
    points = _point_map(evidence)
    violations, measured = {}, {}
    for spec in freeze.request["specs"]:
        value = points[canonical_hash(spec["point"])]["measurements"][spec["id"]]["value"]
        passed, margin = measure_limit(value, spec["limit"])
        ticks = 0 if passed else max(1, _ticks(Decimal(str(-margin)) / Decimal(str(spec["epsilon"]))))
        violations[spec["id"]] = max(violations.get(spec["id"], 0), ticks)
        measured.setdefault(spec["id"], []).append(value)
    scores = []
    for target in sorted(freeze.request["objectives"], key=lambda row: row["metric_id"]):
        values = measured[target["metric_id"]]
        worst, sign = (max(values), 1) if target["direction"] == "min" else (min(values), -1)
        scores.append(_ticks(sign * (Decimal(str(worst)) - Decimal(str(target["origin"]))) / Decimal(str(target["scale"]))))
    return [violations[key] for key in sorted(violations)] + scores


def _dominates(left, right) -> bool:
    return left != right and all(a <= b for a, b in zip(left, right, strict=True))


class ParetoCircuitBreaker:
    """Rank only complete, comparable candidates from the frozen problem."""

    def __init__(self, freeze: FrozenTB, budget: dict, *, resume: dict | None = None):
        self.freeze = freeze
        self.budget = budget
        self.charged = resume["charged_points"] if resume else 0
        self.no_improve = resume["no_improve"] if resume else 0
        self.no_valid = resume["no_valid"] if resume else 0
        self.seen = set(resume["seen"]) if resume else set()
        self.frontier = list(resume["frontier"]) if resume else []

    def observe(self, evidence: dict, *, require_simulation_evidence: bool = False) -> dict:
        candidate_id = evidence["candidate_id"]
        if candidate_id in self.seen:
            return {"advance": self.stop_reason() is None, "improved": False, "stop_reason": self.stop_reason()}
        self.seen.add(candidate_id)
        g1 = evaluate_gate1(self.freeze, evidence)
        if require_simulation_evidence and not _has_simulation_evidence(self.freeze, evidence):
            g1 = make_gate(g1["required"], 0, 0, reasons=["unverified_simulation_evidence"])
        g2 = evaluate_gate2(self.freeze, evidence, g1)
        point = {**evidence, "gate1": g1, "gate2": g2}
        vector = _pareto_vector(self.freeze, point)
        point["pareto_vector"] = vector
        if vector is None:
            self.no_valid += 1
            return {"advance": self.stop_reason() is None, "improved": False, "stop_reason": self.stop_reason(),
                    "candidate": point}
        self.no_valid = 0
        improved = not any(old["pareto_vector"] == vector or _dominates(old["pareto_vector"], vector)
                           for old in self.frontier)
        if improved:
            self.frontier = [old for old in self.frontier if not _dominates(vector, old["pareto_vector"])]
            self.frontier.append(point)
            self.no_improve = 0
        else:
            for index, old in enumerate(self.frontier):
                if old["pareto_vector"] == vector and self._selection_key(point) < self._selection_key(old):
                    self.frontier[index] = point
                    break
            self.no_improve += 1
        return {"advance": self.stop_reason() is None, "improved": improved, "stop_reason": self.stop_reason(),
                "candidate": point}

    def stop_reason(self) -> str | None:
        if self.select_best(require_feasible=True) is not None:
            return "feasible"
        if self.no_valid >= self.budget["no_valid_limit"]:
            return "no_valid_points"
        if self.no_improve >= self.budget["no_improve_limit"]:
            return "no_improvement"
        return None

    def _selection_key(self, point):
        spec_weights = {spec["id"]: spec["weight"] for spec in self.freeze.request["specs"]}
        order = sorted(spec_weights)
        vector = point["pareto_vector"]
        objectives = sorted(self.freeze.request["objectives"], key=lambda row: row["metric_id"])
        return (point["gate2"]["status"] != "passed", max(vector[:len(order)]),
                sum(Decimal(str(spec_weights[name])) * tick for name, tick in zip(order, vector)),
                sum(Decimal(str(target["weight"])) * tick for target, tick in zip(objectives, vector[len(order):])),
                point["candidate_id"])

    def select_best(self, *, require_feasible: bool) -> dict | None:
        return min((row for row in self.frontier if not require_feasible or row["gate2"]["status"] == "passed"),
                   key=self._selection_key, default=None)

    def snapshot(self, *, stop_reason: str | None = None) -> dict:
        return {"charged_points": self.charged, "no_improve": self.no_improve, "no_valid": self.no_valid,
                "seen": sorted(self.seen), "frontier": self.frontier, "stop_reason": stop_reason}


def _candidate_parameters(freeze, vector) -> dict:
    return {axis["var"]: format(Decimal(axis["tick_size"]) * vector[axis["var"]], "f")
            for axis in freeze.request["axes"]}


def _candidate_a(freeze, vector, ctx, deadline, *, apply_parameters=True) -> dict:
    from .post_sim import read_psf_point
    from .native_contracts import artifact_root, artifact_ref, relative_parts

    specs_by_point, function_by_point = {}, {}
    for spec in freeze.request["specs"]:
        specs_by_point.setdefault(canonical_hash(spec["point"]), []).append(spec)
    for check in freeze.request["gate1_checks"]:
        function_by_point.setdefault(canonical_hash(check["point"]), []).append(check)
    params = _candidate_parameters(freeze, vector) if apply_parameters else None
    site = _spectre_site(ctx, freeze.request["dut"])
    rows, runs = [], []
    for snapshot in freeze.snapshots:
        point = snapshot.manifest["point"]
        key = canonical_hash(point)
        checks = function_by_point.get(key, ())
        left = min(deadline - time.monotonic(), freeze.request["budget"]["per_point_s"])
        if left < 1:
            break
        sim, psf = run_spectre_point(snapshot, point, ctx, specs=specs_by_point.get(key, ()),
                                     parameters=params, timeout=int(left))
        runs.append(sim)
        measurements = dict(sim["measurements"])
        for check in checks:
            if check["kind"] != "functional_metric":
                continue
            definition = snapshot.measurements.get(check["selector"])
            if definition is None:
                measurements[check["id"]] = _missing("unknown", "Frozen functional evaluator is absent")
                continue
            try:
                value = measure_definition(psf, definition, point["analysis"])
                passed, margin = measure_limit(value, check["limit"])
                measurements[check["id"]] = {"status": "measured", "value": value, "unit": definition["unit"],
                    "pass": passed, "margin": margin, "analysis_file": sim["raw_results"][0],
                    "signals": [definition["signal"]], "reason": None}
            except (ValueError, KeyError, TypeError) as exc:
                measurements[check["id"]] = _missing(definition.get("unit", "unknown"), str(exc)[:200], "invalid")
        oppoint = {}
        if any(row["kind"] != "functional_metric" for row in checks) and site.get("oppoint_file"):
            op = site["oppoint_file"]
            relative_parts(op)
            raw = sim["raw_results"][0]
            parent = raw["path"].split("/result.raw/", 1)[0] + "/result.raw"
            path = artifact_root(ctx, raw) / parent / op
            if path.is_file():
                op_ref = artifact_ref(ctx, path, "spectre_oppoint")
                op_data = read_psf_point(ctx.settings, path, path.parents[2] / "oppoint.json")
                for check in checks:
                    selector = check["selector"]
                    values = op_data.get(selector)
                    if isinstance(values, dict):
                        oppoint[selector] = values
                sim["raw_results"].append(op_ref)
        rows.append({"point": point, "completion": "complete", "log": sim["phase"]["log"],
                     "measurements": measurements, "oppoint": oppoint, "build": site["build"]})
    return {"candidate_id": canonical_hash({"tb_sha256": freeze.sha256, "vector": vector}),
            "tb_sha256": freeze.sha256, "route": "A", "vector": vector, "points": rows,
            "simulations": runs}


def _site_driver(ctx, freeze, kind):
    profile = getattr(ctx.settings, "native_sizing_admissions", {}).get(
        f"{freeze.request['dut']['pdk']}/{freeze.request['dut']['stack']}", {})
    driver = profile.get(kind)
    if not driver:
        return None
    path = driver["path"]
    if not re.fullmatch(r"/[A-Za-z0-9_./+-]+", path) or ".." in Path(path).parts:
        raise ValueError("Sizing driver path is not a trusted absolute launcher")
    validate("common", "Sha", driver["sha256"])
    if driver["spectre_build"] != _spectre_site(ctx, freeze.request["dut"])["build"]:
        return None
    return driver


_SITE_DRIVER = r'''
import hashlib
import os
from pathlib import Path
import sys

launcher, expected = sys.argv[1:]
source = Path(launcher)
if (source.resolve() != source or not source.is_file() or not 0 < source.stat().st_size <= 32*1024*1024
        or hashlib.sha256(source.read_bytes()).hexdigest() != expected):
    print("Trusted sizing launcher no longer matches its admission", file=sys.stderr)
    sys.exit(78)
os.execv(launcher, [launcher, str(Path.cwd() / "request.json")])
'''


def _run_site_driver(ctx, driver, label, request, deadline) -> tuple:
    from .eda import RemoteJob, run_with_native_limits
    job = RemoteJob(ctx, label)
    budget = int(deadline - time.monotonic())
    if budget < 1:
        raise ValueError("Sizing wall budget expired before native submission")
    state = run_with_native_limits(job, {"trusted-driver.py": _SITE_DRIVER, "request.json": json.dumps(request)},
                                   ["/usr/bin/python3", "trusted-driver.py", driver["path"], driver["sha256"]],
                                   timeout=budget, collect=("run/native-sizing",))
    if state.get("state") == "unknown" or not state.get("termination_verified"):
        raise PointRunIncomplete(job.observation("Original sizing driver operation needs reconciliation"))
    if state.get("state") != "completed" or state.get("returncode") != 0 or state.get("collection_error"):
        return None, job
    path = job.local / "evidence/run/native-sizing/receipt.json"
    from .native_contracts import artifact_ref
    if not path.is_file():
        raise PointRunIncomplete(job.observation("Native sizing driver did not provide an identifiable receipt", "partial"))
    ref = artifact_ref(ctx, path, "native_sizing_receipt")
    return read_json_artifact(ctx, ref), job


def _search_b(freeze, ctx, slots, deadline) -> tuple[dict | None, int, str | None]:
    from .maestro_setup import build_artist_preflight, build_sizing_setup, find_explicit_session_skill
    driver = _site_driver(ctx, freeze, "artist")
    if (not driver or driver.get("feature") != "95275" or slots < 2 or not driver.get("headless_admission")
            or not freeze.setup.get("artist_binding")):
        return None, 0, "artist_capability_unavailable"
    binding = freeze.setup["artist_binding"]
    if binding["build"] != driver.get("virtuoso_build") or not binding.get("session"):
        return None, 0, "artist_build_mismatch"
    session = binding["session"]
    lcv = binding["lcv"]
    scripts = {
        "select": find_explicit_session_skill(*lcv, application="Artist", open_new=False),
        "preflight": build_artist_preflight(freeze, session),
        "setup": build_sizing_setup(freeze, {"session": session}, artist=True),
    }
    require_accuracy([violation for name, script in scripts.items()
                      for code in ((script,) if isinstance(script, str) else script)
                      for violation in skill_violations(code, f"Artist {name} SKILL")])
    budget = slots - 1  # qualified B candidates are always rerun through A
    result, job = _run_site_driver(ctx, driver, "artist-optimize", {
        "action": "artist", "build": binding["build"], "binding": binding, "scripts": scripts,
        "tb_sha256": freeze.sha256, "points": budget, "feature": "95275"}, deadline)
    if result is None:
        return None, budget, "artist_terminated_without_candidates"
    if result.get("tb_sha256") != freeze.sha256 or result.get("state") not in ("unavailable", "completed"):
        raise PointRunIncomplete(job.observation("Original Artist history has no reconciled terminal state", "partial"))
    if result["state"] == "unavailable" and result.get("charged_points") == 0 and result.get("submitted") is False:
        return None, 0, "artist_license_or_mode_unavailable"
    vectors = result.get("vectors", [])
    used = result.get("charged_points")
    if (result["state"] != "completed" or type(used) is not int or not len(vectors) <= used <= budget
            or not result.get("native_run_id") or not result.get("history")
            or result.get("checked_out_feature") != "95275"):
        raise PointRunIncomplete(job.observation("Artist point count or native history could not be reconciled", "partial"))
    for vector in vectors:
        verify_frozen_tb(freeze, freeze, candidate=vector)
    if vectors:
        from .native_contracts import artifact_ref, relative_parts

        netlists = result.get("netlists")
        if not isinstance(netlists, list) or not used <= len(netlists) <= 128:
            return None, used, "artist_netlist_readback_missing"
        try:
            violations = []
            if len(set(netlists)) != len(netlists):
                raise ValueError("Artist receipt repeats a netlist readback")
            for name in sorted(netlists):
                relative_parts(name)
                ref = artifact_ref(ctx, job.local / "evidence/run/native-sizing" / name, "spectre_deck")
                text = read_artifact(ctx, ref, limit=8 * 1024 * 1024).decode("utf-8")
                violations.extend(netlist_violations(text, f"Artist readback/{name}"))
            require_accuracy(violations)
        except SpectreRedlineError as exc:
            raise PointRunIncomplete(job.observation(str(exc), "failed", data=exc.data)) from exc
        except (ValueError, TypeError, OSError):
            return None, used, "artist_netlist_readback_invalid"
    return (vectors[0] if vectors else None), used, None if vectors else "artist_produced_no_candidate"


def validate_draft_target(before, target):
    validate("common", "DesignRev", target)
    if (any(target[key] != before[key] for key in ("view", "pdk", "stack", "interface_sha256"))
            or target["lib"].casefold() == before["lib"].casefold() or target["view"] != "schematic"):
        raise ValueError("CDF draft must be isolated from the frozen source design")
    return target


def _patch_plan(freeze, point) -> dict:
    from .schematic_draw import si

    info = freeze.setup.get("writer")
    if not info:
        raise ValueError("No owned CDF draft was reserved")
    before = freeze.request["dut"]
    target = validate_draft_target(before, info["target"])
    values = _candidate_parameters(freeze, point["vector"])
    grouped = {}
    for binding in freeze.request["bindings"]:
        instance = binding["instance_path"]
        if not _CDF_INSTANCE_NAME.fullmatch(instance):
            raise ValueError("v1 CDF patch supports exact top-level instance names")
        mapping = cdf_parameter_map(before["pdk"], binding["master_lib"], binding["master_cell"])
        group = grouped.setdefault(instance, {"instance": instance, "master_lib": binding["master_lib"],
                    "master_cell": binding["master_cell"], "original": {}, "values": {},
                    "expected": dict(info["original_fields"][instance]), "mapping": mapping})
        if (group["master_lib"], group["master_cell"]) != (binding["master_lib"], binding["master_cell"]):
            raise ValueError("Conflicting master identity for CDF patch")
        field = binding["field"]
        group["original"][field] = binding["expected_old"]
        group["values"][field] = values[binding["axis"]]
    for group in grouped.values():
        mapping = group.pop("mapping")
        fields = mapping["fields"]
        expected = group["expected"]
        if set(mapping["readback"]) - expected.keys() or not set(fields.values()) <= expected.keys():
            raise ValueError("Missing coupled CDF baseline fields for writeback")
        group["original"].update({key: expected[key] for key in expected if key not in group["original"]})
        for key in fields.values():
            group["values"].setdefault(key, expected[key])
        expected.update(group["values"])
        width, fingers, multiplier = (si(expected[fields[role]]) for role in ("finger_width", "fingers", "multiplicity"))
        if width is None or fingers is None or multiplier is None:
            raise ValueError("Invalid derived CDF width, fingers or multiplier")
        profile = load_pdk_profile(before["pdk"])
        if mapping["family"] == "mos" and profile.cdf.get("width_mode") == "per_finger":
            expected["wf"] = format(Decimal(str(width * fingers)), "f")
        elif mapping["family"] == "mos":
            expected["w"] = format(Decimal(str(width * fingers)), "f")
            expected["totalM"] = format(Decimal(str(fingers * multiplier)), "f")
        elif "totalW" in expected:
            expected["totalW"] = format(Decimal(str(width * fingers)), "f")
        group["netlist_fields"] = list(mapping["netlist_fields"])
        group["cdf_role_fields"] = fields
    return {"target": target, "expected_dut_sha256": target["revision_sha256"], "updates": list(grouped.values())}


def _check_netlist_aliases(plan, driver) -> None:
    # Some PDK masters use different Spectre field mappings for the same CDF
    # field. The native readback admission pins the mapping per master/build.
    for group in plan["updates"]:
        identity = f"{group['master_lib']}/{group['master_cell']}"
        aliases = driver.get("cdf_netlist_aliases", {}).get(identity)
        if not isinstance(aliases, dict) or not aliases:
            raise ValueError("No verified CDF-to-Spectre mapping for " + identity)
        if aliases.keys() - set(group["netlist_fields"]) or set(aliases.values()) - group["expected"].keys():
            raise ValueError("CDF-to-Spectre mapping refers to unknown fields")
        sizes = set(group["cdf_role_fields"].values())
        passed = sizes & set(aliases.values())
        # A width alias can point at the callback-derived total width.
        width = group["cdf_role_fields"]["finger_width"]
        total = {"w": "wf", "Wfg": "w"}.get(width)
        if total is not None and total in aliases.values():
            passed.add(width)
        if passed != sizes:
            raise ValueError("CDF-to-Spectre map does not cover every sizing parameter")
        group["expected_netlist_values"] = {name: group["expected"][cdf] for name, cdf in aliases.items()}


def _netlist_has_candidate(text, plan) -> bool:
    from .post_sim import _netlist_lines
    from .schematic_draw import si

    lines = list(_netlist_lines(text))
    for group in plan["updates"]:
        prefix = re.compile(r"^" + re.escape(group["instance"]) + r"\s+\([^)]*\)\s+\S+\s+(.*)$")
        instances = [match[1] for line in lines if (match := prefix.fullmatch(line))]
        if len(instances) != 1:
            return False
        fields = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(\S+)", instances[0])
        actual = dict(fields)
        if len(actual) != len(fields) or set(group["netlist_fields"]) - actual.keys():
            return False
        for name, expected in group["expected_netlist_values"].items():
            left, right = si(actual[name]), si(expected)
            if left is None or right is None or not math.isclose(left, right, rel_tol=1e-9, abs_tol=0):
                return False
    return True


def _fixed_recheck(freeze, point, after, plan, driver, ctx, deadline) -> dict | None:
    native, job = _run_site_driver(ctx, driver, "fixed-cdf-recheck", {
        "action": "cdf_recheck", "tb_sha256": freeze.sha256, "draft": after, "checks": plan["updates"],
        "points": freeze.request["expected_points"]}, deadline)
    if native is None:
        return None
    if (native.get("draft") != after or native.get("tb_sha256") != freeze.sha256 or native.get("sizing_overrides") is not False
            or native.get("state") != "completed" or not native.get("native_run_id") or not native.get("history")):
        return None
    from .native_contracts import artifact_ref, relative_parts
    points = []
    frozen_by_point = {canonical_hash(row.manifest["point"]): row for row in freeze.snapshots}
    for row in native["points"]:
        key = canonical_hash(row["point"])
        if key not in frozen_by_point or row.get("completion") != "complete":
            return None
        log_name, result_name, netlist_name = row["log"], row["psf"], row["netlist"]
        for name in (log_name, result_name, netlist_name):
            relative_parts(name)
        evidence_root = job.local / "evidence/run/native-sizing"
        log_ref = artifact_ref(ctx, evidence_root / log_name, "spectre_log")
        result_ref = artifact_ref(ctx, evidence_root / result_name, "psfascii")
        netlist_ref = artifact_ref(ctx, evidence_root / netlist_name, "spectre_deck")
        from .post_sim import _completion_log, read_psf_point
        text = read_artifact(ctx, log_ref, limit=8 * 1024 * 1024).decode(errors="replace")
        if not _completion_log(text) or row.get("build") not in text:
            return None
        netlist = read_artifact(ctx, netlist_ref, limit=8 * 1024 * 1024).decode("utf-8")
        require_accuracy(netlist_violations(netlist, f"Fixed sizing readback/{netlist_name}"))
        if not _netlist_has_candidate(netlist, plan):
            return None
        data = read_psf_point(ctx.settings, evidence_root / result_name, job.local / (key + ".json"))
        snapshot = frozen_by_point[key]
        targets = [(spec["id"], spec["id"], spec["limit"]) for spec in freeze.request["specs"] if spec["point"] == row["point"]]
        targets.extend((item["id"], item["selector"], item["limit"]) for item in freeze.request["gate1_checks"]
                       if item["point"] == row["point"] and item["kind"] == "functional_metric")
        measurements = {}
        for name, definition_id, limits in targets:
            definition = snapshot.measurements[definition_id]
            value = measure_definition(data, definition, row["point"]["analysis"])
            passed, margin = measure_limit(value, limits)
            measurements[name] = {"status": "measured", "value": value, "unit": definition["unit"], "pass": passed,
                                  "margin": margin, "analysis_file": result_ref, "signals": [definition["signal"]], "reason": None}
        points.append({"point": row["point"], "completion": "complete", "log": log_ref, "measurements": measurements,
                       "oppoint": row.get("oppoint", {}), "build": row["build"], "netlist": netlist_ref})
    evidence = {**point, "points": points}
    gate1 = evaluate_gate1(freeze, evidence)
    gate2 = evaluate_gate2(freeze, evidence, gate1)
    if gate1["status"] != "passed" or gate2["status"] != "passed":
        return None
    return publish_json(ctx, f"{job.id}/fixed-recheck.json", "fixed_recheck",
                        {"design": after, "tb_sha256": freeze.sha256, "gate1": gate1, "gate2": gate2, "points": points})


def commit_candidate(freeze: FrozenTB, point: dict, ctx: ToolContext, *, deadline=None, redlines=None) -> dict:
    from .virtuoso_adapter import _managed_call, _managed_profile, _side_launch

    initial = {"candidate_id": point["candidate_id"], "tb_sha256": freeze.sha256,
               "before": freeze.request["dut"], "after": None, "check_errors": None,
               "patch_receipt": None, "final_evidence": None, "state": "not_run"}
    if not freeze.request["apply"] or not all(point[g]["status"] == "passed" for g in ("gate1", "gate2")):
        return initial
    driver = _site_driver(ctx, freeze, "cdf_recheck")
    writer = freeze.setup.get("writer")
    if not driver or not writer or not _managed_profile(ctx, writer.get("profile"))[1]:
        return initial
    verify_frozen_tb(freeze, freeze_testbench(freeze.request, ctx), candidate=point["vector"])
    plan = _patch_plan(freeze, point)
    _check_netlist_aliases(plan, driver)
    if deadline is None:
        deadline = time.monotonic() + freeze.request["budget"]["reserved_recheck_s"]
    timeout = min(120, int(deadline - time.monotonic()))
    if timeout < 1:
        return initial
    request = {"operation": "checked_cdf_patch", "profile": writer["profile"],
               "plan": plan, "timeout_seconds": timeout}
    directory = ctx.work_dir / "cdf-commit"

    def execute(bound):
        return Observation(**_side_launch(bound, directory, ctx))

    result = _managed_call(ctx, request, execute)
    if result.execution_status == "unknown":
        return {**initial, "state": "unknown"}
    readback = result.data.get("receipt", {})
    if not readback:
        return initial
    patch = publish_json(ctx, "cdf_commit.json", "cdf_patch_receipt", readback)
    initial.update(patch_receipt=patch, check_errors=readback.get("check_errors"))
    if readback["state"] != "saved":
        return {**initial, "state": "discarded"}
    after = {**plan["target"], "revision_sha256": readback["after_sha256"]}
    try:
        recheck = _fixed_recheck(freeze, point, after, plan, driver, ctx, deadline)
    except SpectreRedlineError as exc:
        if redlines is None:
            raise
        redlines.extend(exc.data["redline_violations"])
        return {**initial, "state": "discarded"}
    except PointRunIncomplete as incomplete:
        return {**initial, "state": "unknown" if incomplete.observation.execution_status == "unknown" else "discarded"}
    except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired):
        return {**initial, "state": "discarded"}
    if recheck is None:
        return {**initial, "state": "discarded"}
    return validate("sizing", "CommitReceipt", {**initial, "after": after, "final_evidence": recheck,
                                                "state": "committed"}, sizing=SIZING_DEFS)


def _sizing_state_dir(ctx, sizing_id):
    validate("common", "Id", ctx.run_id)
    validate("common", "Id", sizing_id)
    return ctx.settings.data_dir / "runs" / ctx.run_id / "sizing" / sizing_id


def _persist(directory, state):
    from .state import atomic_json
    state["revision"] += 1
    atomic_json(directory / "state.json", state)


def _neighbors(freeze, center, steps):
    for axis in sorted(freeze.request["axes"], key=lambda row: row["var"]):
        name = axis["var"]
        for sign in (1, -1):
            value = max(axis["min_tick"], min(center[name] + steps[name] * sign, axis["max_tick"]))
            if value != center[name]:
                yield {**center, name: value}


def _candidate_artifact(ctx, point):
    runs = point["simulations"]
    if not runs or not point["points"]:
        return None
    identity = point["candidate_id"]
    native_run = runs[0]["phase"]["ref"]
    results = validate("sizing", "CandidateResults", {
        "run_id": native_run["operation_id"], "history": "spectre-batch-" + identity[:12],
        "point_id": identity[:16], "vector": point["vector"],
        "points": [{k: v for k, v in row.items() if k != "build"} for row in point["points"]],
    }, sizing=SIZING_DEFS)
    result_ref = publish_json(ctx, f"sizing/{identity}-results.json", "candidate_results", results)
    manifest = validate("sizing", "CandidateEvidence", {
        "candidate_id": identity, "tb_sha256": point["tb_sha256"], "route": point["route"], "vector": point["vector"],
        "native_run": native_run, "history": results["history"], "point_id": results["point_id"], "results": result_ref,
        "netlists": [sim["deck"] for sim in runs], "gate1": point["gate1"], "gate2": point["gate2"],
        "pareto_vector": point["pareto_vector"],
    }, sizing=SIZING_DEFS)
    return publish_json(ctx, f"sizing/{identity}.json", "candidate_evidence", manifest)


def _make_tradeoff(ctx, freeze, state, best_ref, best):
    reserve = freeze.request["budget"]["reserved_search_points"]
    available = reserve > 0 and not state["continued"] and time.time() < state["deadline"]
    options = [("stop_keep_evidence", "保留证据并停止 (Recommended)", "保存候选结果，维持当前原理图。")]
    if available:
        options.append(("continue_reserved", f"继续评估 {reserve} 个候选", "沿用当前试验台，在原截止时间内评估剩余候选。"))
    options.append(("revise_specs", "修改目标规格", "按更新后的规格建立新的 sizing 运行。"))
    unmet = []
    results = _point_map(best) if best else {}
    for spec in freeze.request["specs"]:
        measurement = results.get(canonical_hash(spec["point"]), {}).get("measurements", {}).get(spec["id"])
        if measurement and measurement.get("pass") is True:
            continue
        unmet.append({"metric_id": spec["id"], "point": spec["point"], "measured": (measurement or {}).get("value"),
                      "unit": spec["unit"], "limit": spec["limit"], "margin": (measurement or {}).get("margin"),
                      "evidence": (measurement or {}).get("analysis_file")})
    revision = state["revision"] + 1  # final publication increments once
    tradeoff = validate("sizing", "Tradeoff", {
        "sizing_id": state["id"], "revision": revision, "tb_sha256": freeze.sha256,
        "stop_reason": state["stop_reason"], "best_so_far": best_ref, "unmet_specs": unmet,
        "option_ids": [option[0] for option in options], "reserved_points": reserve if available else 0,
        "deadline": datetime.fromtimestamp(state["deadline"], timezone.utc).isoformat(),
    }, sizing=SIZING_DEFS)
    ref = publish_json(ctx, "tradeoff.json", "sizing_tradeoff", tradeoff)
    card_id = "sizing_" + canonical_hash([ctx.run_id, state["id"], revision, ref["sha256"]])[:18]
    question = f"尺寸搜索已停止，共计 {state['breaker']['charged_points']} 个候选。如何继续？"
    payload = {"questions": [{"id": card_id, "header": "尺寸权衡", "question": question, "multi_select": False,
                             "options": [{"label": label, "description": description} for _, label, description in options]}]}
    return ref, {"kind": "sizing_tradeoff", "card_id": card_id, "ask_user_question": payload,
                 "options": {key: label for key, label, _ in options}}


def render_sizing_summary(freeze, candidate, *, phase, charged, routes, stop, fallback=None) -> str:
    status = markdown_table(("State", "Points used", "Routes", "Stop reason", "Route fallback"),
                            [(phase, charged, ", ".join(routes), stop, fallback)])
    if not candidate:
        return status + "\n\nNo measured candidate."
    gates = [(f"Gate {index}", gate["status"], gate["evaluated"], gate["required"], gate["failed"],
              ", ".join(gate["reason_codes"])) for index, gate in enumerate((candidate["gate1"], candidate["gate2"]), 1)]
    values = _candidate_parameters(freeze, candidate["vector"])
    axes = sorted((axis["var"], values[axis["var"]], axis["unit"]) for axis in freeze.request["axes"])
    points = _point_map(candidate)
    measures = []
    for spec in freeze.request["specs"]:
        point = spec["point"]
        metric = points.get(canonical_hash(point), {}).get("measurements", {}).get(spec["id"], {})
        value = None
        verdict = "not evaluated"
        if metric.get("status") == "measured" and metric.get("unit") == spec["unit"] and metric.get("analysis_file"):
            value = metric_value(metric["value"], spec["unit"])
            if candidate["gate1"]["status"] == "passed":
                verdict = "pass" if measure_limit(metric["value"], spec["limit"])[0] else "fail"
        measures.append((point_label(point), spec["id"], value or metric.get("status"),
                         metric_limit(spec["limit"], spec["unit"]), verdict))
    return "\n\n".join([
        status,
        markdown_table(("Gate", "Status", "Evaluated", "Required", "Failed", "Reasons"), gates),
        markdown_table(("Sizing variable", "Candidate value", "Unit"), axes),
        markdown_table(("Point", "Metric", "Measured", "Limit", "Pass/Fail"), sorted(measures, key=lambda row: row[:2])),
    ])


# Default output signal naming guidance for standalone Spectre optimization decks.
DEFAULT_OPTIMIZE_OUTPUT_SIGNALS: tuple[str, ...] = ("VOUT", "OUT", "v(out)", "out")
_COMPACT_RAW_DROP_KEYS: frozenset[str] = frozenset({
    "waveforms", "waveform", "raw_waveforms", "time", "netlist", "deck", "stdout", "stderr", "psf",
})


def _compact_eval_row(row: dict) -> dict:
    """Project one evaluation row to compact summary scalars without raw waveforms/netlists."""
    keep_keys = (
        "iteration", "candidate_id", "parameters", "vector", "loss", "objective",
        "total_violation", "feasible", "execution_status", "verification_status",
        "metrics", "errors",
    )
    compact: dict = {}
    for key in keep_keys:
        if key not in row or key in _COMPACT_RAW_DROP_KEYS:
            continue
        val = row[key]
        if key == "errors" and isinstance(val, list):
            compact[key] = [str(item)[:200] for item in val[:3]]
        else:
            compact[key] = val
    checks = row.get("checks")
    if isinstance(checks, dict):
        compact["checks_passed"] = sum(1 for item in checks.values() if isinstance(item, dict) and item.get("passed"))
        compact["checks_total"] = len(checks)
    return compact


def compact_optimize_payload(payload: dict, *, top_k: int = 5, max_artifacts: int = 12) -> dict:
    """Trim verbose per-evaluation history/waveforms/artifacts for compact (<25 KB) MCP responses.

    Preserves ``best``, ``pareto_front`` / ``top_candidates`` (top-K summary),
    ``evaluations_count``, ``metrics``, ``parameters``, ``verification_status``,
    and bounded key artifact references (e.g. ``optimization.json``).
    """
    if not isinstance(payload, dict):
        return payload
    out = dict(payload)
    data = dict(out["data"]) if isinstance(out.get("data"), dict) else None
    target = data if data is not None else out

    # Strip raw waveform/netlist arrays if attached directly.
    for raw_key in _COMPACT_RAW_DROP_KEYS:
        target.pop(raw_key, None)

    history = target.get("history")
    if isinstance(history, list):
        target["evaluations_count"] = len(history)
        scored = [
            (
                0 if row.get("verification_status") == "passed" or row.get("feasible") is True else 1,
                row["loss"] if isinstance(row.get("loss"), (int, float)) and math.isfinite(row["loss"]) else float("inf"),
                idx,
                row,
            )
            for idx, row in enumerate(history)
            if isinstance(row, dict)
        ]
        scored.sort(key=lambda item: (item[0], item[1], item[2]))
        top_rows = [_compact_eval_row(item[3]) for item in scored[: max(1, int(top_k))]]
        target["top_candidates"] = top_rows
        target.setdefault("pareto_front", top_rows)
        if len(history) > max(1, int(top_k)):
            target["history_truncated"] = True
            target["history"] = top_rows
        else:
            target["history"] = [_compact_eval_row(row) if isinstance(row, dict) else row for row in history]

    best = target.get("best")
    if isinstance(best, dict):
        cleaned_best = {k: v for k, v in best.items() if k not in _COMPACT_RAW_DROP_KEYS}
        target["best"] = cleaned_best
        if "parameters" not in target and isinstance(cleaned_best.get("parameters"), dict):
            target["parameters"] = cleaned_best["parameters"]
        if "metrics" not in target and isinstance(cleaned_best.get("metrics"), dict):
            target["metrics"] = cleaned_best["metrics"]

    artifacts = out.get("artifacts")
    if isinstance(artifacts, list) and len(artifacts) > max_artifacts:
        priority = [
            a for a in artifacts
            if isinstance(a, dict) and a.get("kind") in {
                "optimization", "sizing_topk_csv", "sizing_topk_markdown",
                "sizing_progress_plot", "sizing_best", "measurement",
            }
        ]
        seen_paths: set[str] = set()
        kept: list[dict] = []
        for item in [*priority, *artifacts[-max_artifacts:]]:
            if not isinstance(item, dict):
                continue
            path_key = str(item.get("path") or id(item))
            if path_key in seen_paths:
                continue
            seen_paths.add(path_key)
            kept.append(item)
            if len(kept) >= max_artifacts:
                break
        target["total_artifacts_count"] = len(artifacts)
        out["artifacts"] = kept

    if data is not None:
        out["data"] = data
    return out


def _sizing_diagnostics(ctx, freeze, history, data, errors):
    from .eda import _artifact

    work = Path(ctx.work_dir)
    csv_path, markdown_path = work / "topk_candidates.csv", work / "topk_candidates.md"
    artifacts = []
    try:
        table = render_topk_table(history, space=freeze.request["axes"], csv_path=csv_path)
        data["topk_candidates"] = table["rows"]
        data["evaluations_count"] = len(history)
        markdown_path.write_text(table["markdown"] + "\n", encoding="utf-8")
        artifacts.append(_artifact(csv_path, "sizing_topk_csv"))
        artifacts.append(_artifact(markdown_path, "sizing_topk_markdown"))
        plot = render_progress_plot(history, work / "progress_plot.png")
        artifacts.append(_artifact(plot, "sizing_progress_plot"))
    except (OSError, ValueError, ArithmeticError) as exc:
        errors.append(f"Sizing diagnostics could not be fully published: {exc}")
    return artifacts


def _finish_sizing(ctx, freeze, state, directory, breaker, stop, execution, errors):
    chosen = breaker.select_best(require_feasible=True)
    best = breaker.select_best(require_feasible=False)
    refs = state["candidate_refs"]
    feasible_ref = refs.get(chosen["candidate_id"]) if chosen else None
    diagnostic_ref = refs.get(best["candidate_id"]) if best else None
    state.update(breaker=breaker.snapshot(stop_reason=stop), stop_reason=stop)
    revision = state["revision"] + 1
    best_manifest = validate("sizing", "BestSoFar", {
        "schema_version": 1, "sizing_id": state["id"], "revision": revision, "tb_sha256": freeze.sha256,
        "route_requested": freeze.request["route"], "routes_used": state["routes_used"],
        "fallback_reason": state["fallback_reason"], "stop_reason": stop,
        "charged_points": breaker.charged, "no_improve": breaker.no_improve, "no_valid": breaker.no_valid,
        "frontier": [refs[row["candidate_id"]] for row in sorted(breaker.frontier, key=lambda v: v["candidate_id"])],
        "best_feasible": feasible_ref, "best_diagnostic": diagnostic_ref,
    }, sizing=SIZING_DEFS)
    best_ref = publish_json(ctx, "best_so_far.json", "sizing_best", best_manifest)
    data = {"best": best_ref, "best_feasible": feasible_ref, "stop_reason": stop, "fallback_reason": state["fallback_reason"]}
    phase = state["state"]
    tradeoff = None
    if phase == "awaiting_tradeoff":
        tradeoff, card = _make_tradeoff(ctx, freeze, state, best_ref, best)
        state["decision"] = {"tradeoff": tradeoff, "card": card}
        data.update(sizing_tradeoff={**card, "details": tradeoff})
    result = validate("sizing", "SizingResult", {"schema_version": 1, "sizing_id": state["id"], "revision": revision,
                  "state": phase, "best": best_ref, "active_ref": state["active_ref"], "commit": state.get("commit"),
                  "tradeoff": tradeoff}, sizing=SIZING_DEFS)
    overall = "passed" if (phase == "completed" and chosen) else "partial" if best or breaker.seen else "not_evaluated"
    if state.get("commit", {}).get("state") == "committed":
        commit = state["commit"]
        rev = publish_json(ctx, "sized-dut.json", "schematic_rev", commit["after"])
        data["native_receipt"] = emit_stage_receipt("pre_sim", state["request"], "completed", [ctx.job_id],
                                                   [commit["final_evidence"], best_ref], {"schematic_rev": rev,
                                                   "pre_baseline": commit["final_evidence"]})
    if "seed_binding" in state:
        data["seed_binding"] = state["seed_binding"]
    if chosen:
        data.update(gate1=chosen["gate1"], gate2=chosen["gate2"])
    if state.get("redline_violations"):
        data["redline_violations"] = state["redline_violations"]
        overall = "not_evaluated" if execution == "not_run" else "failed"
    data["summary_markdown"] = render_sizing_summary(freeze, chosen or best, phase=phase, charged=breaker.charged,
                                                    routes=state["routes_used"], stop=stop, fallback=state["fallback_reason"])
    if "optimizer" in state:
        data["optimizer"] = state["optimizer"]
    artifacts = _sizing_diagnostics(ctx, freeze, state.get("history", ()), data, errors)
    observation = Observation(execution_status=execution, verification_status=overall,
                              evidence_level="native" if execution == "succeeded" else "administrative",
                              summary=f"Pre-sim sizing {phase.replace('_', ' ')}", errors=errors, artifacts=artifacts,
                              data={**data, "sizing_result": result})
    state["observation"] = observation.model_dump(mode="json")
    _persist(directory, state)
    return observation


def _search(ctx, freeze, state, directory):
    budget = freeze.request["budget"]
    breaker = ParetoCircuitBreaker(freeze, budget, resume=state["breaker"])
    wall = time.monotonic() + max(0, state["deadline"] - time.time())
    search_deadline = wall - (budget["reserved_recheck_s"] if freeze.request["apply"] else 0)
    slots = budget["max_search_points"] - (0 if state["continued"] else budget["reserved_search_points"])
    start = {axis["var"]: axis["start_tick"] for axis in freeze.request["axes"]}
    steps = {axis["var"]: axis["step_ticks"] for axis in freeze.request["axes"]}
    strategy = freeze.request.get("strategy", "coord_search")
    coordinate = strategy == "coord_search"
    history = state.setdefault("history", [])
    state.setdefault("optimizer", {"strategy_requested": strategy, "backend_used": strategy if coordinate else None,
                                   "fallback_reason": None})
    optimizer = None
    pending, errors = [], []
    stop, execution = None, "succeeded"
    state["state"] = "searching"
    _persist(directory, state)

    def is_seen(vector):
        return canonical_hash({"tb_sha256": freeze.sha256, "vector": vector}) in breaker.seen

    def evaluate(vector):
        verify_frozen_tb(freeze, freeze_testbench(freeze.request, ctx), candidate=vector)
        breaker.charged += 1
        state.update(breaker=breaker.snapshot(), active={"route": "A", "vector": vector})
        _persist(directory, state)
        candidate = _candidate_a(freeze, vector, ctx, search_deadline)
        verify_frozen_tb(freeze, freeze_testbench(freeze.request, ctx), candidate=vector)
        if optimizer is not None:
            metadata = state["optimizer"]
            # The surrogate needs two scores for a fit. Optuna's sampler uses four completed trials for startup.
            warmup = 4 if metadata["backend_used"] == "optuna_tpe" else 2
            if sum(item["total_violation"] is not None for item in history) >= warmup:
                metadata["proposal_phase"] = "post_warmup"
            else:
                metadata.setdefault("proposal_phase", "initial_sampling")
            row = optimizer.tell(vector, candidate)
        else:
            try:
                score = score_candidate(freeze, candidate)
            except (ArithmeticError, ValueError):
                score = SizingEvaluation()
            row = {"iteration": len(breaker.seen), "vector": vector, "candidate_id": candidate["candidate_id"],
                   "tb_sha256": freeze.sha256, "feasible": score.total_violation == 0,
                   "objective": score.objective, "total_violation": score.total_violation,
                   "max_violation": score.max_violation, "specs": list(score.specs)}
        decision = breaker.observe(candidate, require_simulation_evidence=not coordinate)
        ref = _candidate_artifact(ctx, decision["candidate"])
        if ref:
            state["candidate_refs"][candidate["candidate_id"]] = ref
        history.append(row)
        state.update(breaker=breaker.snapshot(), active=None, active_ref=None)
        _persist(directory, state)
        return decision

    try:
        route = freeze.request["route"]
        if route != "A" and not state["artist_attempted"] and slots and time.monotonic() < search_deadline:
            state.update(artist_attempted=True, active={"route": "B", "maximum_points": max(0, slots - 1)})
            _persist(directory, state)
            try:
                candidate, charge, reason = _search_b(freeze, ctx, slots, search_deadline)
            except PointRunIncomplete:
                breaker.charged += max(0, slots - 1)
                raise
            if charge:
                state["routes_used"].append("B")
                breaker.charged += charge
            state.update(fallback_reason=reason, active=None, breaker=breaker.snapshot())
            if candidate is not None:
                pending.append(candidate)
        if coordinate:
            pending.append(start)
        if "A" not in state["routes_used"] and breaker.charged < slots:
            state["routes_used"].append("A")
        center = start
        while not stop:
            feasible = breaker.stop_reason() == "feasible"
            if ctx.cancelled() or feasible or time.monotonic() >= search_deadline or breaker.charged >= slots:
                if ctx.cancelled():
                    stop, execution = "cancelled", "cancelled"
                elif feasible:
                    stop = "feasible"
                else:
                    stop = "wall_exhausted" if time.monotonic() >= search_deadline else "points_exhausted"
                break
            if breaker.stop_reason():
                stop = breaker.stop_reason()
                break
            if not pending and not coordinate:
                if optimizer is None:
                    # Keep only the baseline fixed so the bounded native run can use the learned proposals.
                    optimizer = create_optimizer(strategy=strategy, space=freeze.request["axes"], freeze=freeze,
                                                 history=history, is_seen=is_seen, initial_points=0)
                    state["optimizer"].update(optimizer.metadata)
                vector = optimizer.ask()
                if vector is None:
                    stop = "grid_exhausted"
                    break
                if ctx.cancelled() or time.monotonic() >= search_deadline:
                    optimizer.withdraw(vector)
                    continue
                evaluate(vector)
                continue
            if not pending:
                best = breaker.select_best(require_feasible=False)
                next_center = (best or {}).get("vector", start)
                pending = [vector for vector in _neighbors(freeze, next_center, steps) if not is_seen(vector)]
                if not pending:
                    if all(step == 1 for step in steps.values()):
                        stop = "grid_exhausted"
                        break
                    steps = {axis: max(1, value // 2) for axis, value in steps.items()}
                    continue
                center = next_center
            vector = pending.pop(0)
            if is_seen(vector):
                continue
            decision = evaluate(vector)
            selected = breaker.select_best(require_feasible=False)
            if decision["improved"] and selected and selected["vector"] != center and vector != start:
                center = selected["vector"]
                pending.clear()
    except PointRunIncomplete as exc:
        errors.append(exc.observation.summary)
        execution = exc.observation.execution_status
        if execution == "unknown":
            stop = "unknown_execution"
        elif execution == "cancelled":
            stop = "cancelled"
        else:
            stop = "unavailable"
        if redlines := exc.observation.data.get("redline_violations"):
            state["redline_violations"] = redlines
        state["native_observation"] = exc.observation.model_dump(mode="json")
    except SpectreRedlineError as exc:
        errors.append(str(exc))
        execution, stop = "not_run", "input_drift"
        state.update(exc.data, active=None)
    except ImportError as exc:
        errors.append(str(exc))
        execution, stop = "not_run", "unavailable"
    except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired) as exc:
        errors.append(str(exc))
        execution = "not_run" if not breaker.seen else "succeeded"
        stop = "input_drift"

    state["state"] = ("reconcile_required" if stop == "unknown_execution"
                      else "cancelled" if stop == "cancelled"
                      else "failed" if stop in ("input_drift", "unavailable")
                      else "completed" if stop == "feasible" else "awaiting_tradeoff")
    if state["state"] == "completed" and freeze.request["apply"]:
        state["state"] = "writeback"
        _persist(directory, state)
        try:
            state["commit"] = commit_candidate(freeze, breaker.select_best(require_feasible=True), ctx, deadline=wall,
                                              redlines=state.setdefault("redline_violations", []))
        except SpectreRedlineError as exc:
            errors.append(str(exc))
            state.update(exc.data)
        except (ValueError, KeyError, TypeError, OSError) as exc:
            errors.append(str(exc))
        disposition = state.get("commit", {}).get("state")
        if disposition == "unknown":
            state["state"], stop, execution = "reconcile_required", "unknown_execution", "unknown"
        elif disposition != "committed":
            state["state"], stop = "failed", "writeback_failed"
        else:
            state["state"] = "completed"
    return _finish_sizing(ctx, freeze, state, directory, breaker, stop, execution, errors)


def _decision(ctx, ref, state):
    from .state import State

    receipt = read_json_artifact(ctx, ref)
    producer = State(ctx.settings.data_dir).job(ref["job_id"])
    if (producer["run_id"] != ctx.run_id or producer["tool"] != "workflow_stage" or producer["status"] != "succeeded"
            or producer["arguments"].get("op") != "host_sizing_decision"
            or receipt.get("source") != "host_question"):
        raise ValueError("Sizing resume requires a verified stage-control decision")
    published = producer["observation"]["data"].get("decision_receipt")
    if published != ref:
        raise ValueError("The control job did not publish this decision artifact")
    current = state["decision"]
    if (receipt.get("run_id") != ctx.run_id or receipt.get("sizing_id") != state["id"]
            or receipt.get("card_id") != current["card"]["card_id"] or receipt.get("revision") != state["revision"]
            or receipt.get("tradeoff_sha256") != current["tradeoff"]["sha256"]
            or receipt.get("selected") not in current["card"]["options"]):
        raise ValueError("Decision receipt belongs to a different sizing card")
    return receipt["selected"]


def run_sizing(args: dict, ctx: ToolContext) -> Observation:
    from .virtuoso_adapter import _gui_lock

    try:
        validate("sizing", "SizingToolArgs", args, sizing=SIZING_DEFS)
        action = args["action"]
        if action == "start":
            freeze = freeze_testbench(args, ctx)
            sizing_id = "sizing-" + uuid.uuid4().hex
            directory = _sizing_state_dir(ctx, sizing_id)
            directory.mkdir(mode=0o700, parents=True)
            with _gui_lock(directory / "state.lock", 1, ctx.cancelled):
                state = {"id": sizing_id, "revision": -1, "state": "freezing", "request": args, "tb_sha256": freeze.sha256,
                         "deadline": time.time() + args["budget"]["max_wall_s"], "routes_used": [], "fallback_reason": None,
                         "artist_attempted": False, "continued": False, "breaker": None, "active_ref": None,
                         "candidate_refs": {}, "active": None, "dc_measurement_contract": _DC_MEASUREMENT_CONTRACT}
                if "seed_binding" in freeze.manifest:
                    state["seed_binding"] = freeze.manifest["seed_binding"]
                _persist(directory, state)
                return _search(ctx, freeze, state, directory)
        directory = _sizing_state_dir(ctx, args["sizing_id"])
        path = directory / "state.json"
        if not path.is_file():
            raise ValueError("Sizing checkpoint was not found in this run")
        if action == "status":
            state = json.loads(path.read_text())
            if state["state"] in {"searching", "freezing", "writeback"}:
                return Observation(execution_status="unknown", evidence_level="administrative",
                                   summary="Sizing operation has no terminal receipt",
                                   data={"sizing_id": state["id"], "revision": state["revision"],
                                         "state": state["state"], "active": state["active"]})
            recorded = state["observation"]
            return Observation(execution_status="succeeded", evidence_level="administrative",
                               summary="Sizing checkpoint read", data={**recorded["data"],
                               "original_execution_status": recorded["execution_status"]})
        with _gui_lock(directory / "state.lock", 1, ctx.cancelled):
            state = json.loads(path.read_text())
            if state["state"] != "awaiting_tradeoff" or state["revision"] != args["expected_revision"]:
                raise ValueError("Sizing checkpoint is stale or cannot be resumed")
            selected = _decision(ctx, args["decision_receipt"], state)
            freeze = freeze_testbench(state["request"], ctx)
            if freeze.sha256 != state["tb_sha256"]:
                raise ValueError("Sizing inputs drifted while the tradeoff was pending")
            _verify_resumed_candidates(freeze, state["breaker"]["frontier"], ctx, state.get("dc_measurement_contract"))
            if selected != "continue_reserved":
                state["state"] = "stopped"
                breaker = ParetoCircuitBreaker(freeze, state["request"]["budget"], resume=state["breaker"])
                return _finish_sizing(ctx, freeze, state, directory, breaker, state["stop_reason"], "succeeded", [])
            if state["continued"] or time.time() >= state["deadline"]:
                raise ValueError("The original reserve has already been used or expired")
            state["continued"] = True
            state["breaker"].update(no_improve=0, no_valid=0)
            _persist(directory, state)
            return _search(ctx, freeze, state, directory)
    except SpectreRedlineError as exc:
        return Observation(execution_status="not_run", summary="Sizing blocked by the Spectre accuracy redline",
                           evidence_level="administrative", errors=[str(exc)], data={**exc.data,
                           "summary_markdown": markdown_table(("State", "Finding"), [("Blocked", str(exc))])})
    except (ValueError, TypeError, KeyError, OSError, RuntimeError) as exc:
        return Observation(execution_status="not_run", summary="Sizing request did not pass admission",
                           evidence_level="administrative", errors=[str(exc)],
                           data={"summary_markdown": markdown_table(("State", "Finding"), [("Blocked", str(exc))])})


def sizing_tool(settings) -> ToolDefinition:
    return ToolDefinition("virtuoso_pre_sim_size", "Search a frozen Virtuoso testbench with functional and specification gates",
                          {"type": "object", **published_schema("sizing", "SizingToolArgs", sizing=SIZING_DEFS)},
                          run_sizing, mutability="write", replay_safe=False, timeout_seconds=1960,
                          stage_outputs=("pre_baseline", "schematic_rev"), public=False)
