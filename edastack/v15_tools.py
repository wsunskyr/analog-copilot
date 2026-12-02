"""First-class v1.4/v1.5 tools shared by HTTP, MCP and DSH.

The v1.5 operations used to live only in the MCP adapter.  Keeping their
definitions in this module makes the Engine the one execution owner, so every
caller receives the durable ``job_id`` and ``run_id`` envelope.
"""
from __future__ import annotations

from collections.abc import Mapping
import difflib
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Callable

from .contracts import Observation, ToolContext, ToolDefinition, VERIFICATION_STATUSES
from .interaction_mode import (
    INTERACTION_MODES,
    resolve_interaction_mode,
    set_run_interaction_mode,
)
from .state_card import EngineeringStateCard, ActionRequiredStore, sha256_json


V15_PUBLIC_TOOL_NAMES = (
    "eda_state_card",
    "eda_prompt_status",
    "eda_architecture_select",
    "verification_pvt",
    "verification_mc",
    "verification_dcop",
    "ams_bind",
)

V15_TOOL_NAMES = (
    *V15_PUBLIC_TOOL_NAMES,
    "ams_smoke",
    "design_review_export",
)

_OPTIONAL_EXECUTION_KWARGS = ("execute_live", "remote_host", "run_id")
_ARCHITECTURE_OPTIONS = {
    "OPAMP_2STG_MILLER": {
        "id": "OPAMP_2STG_MILLER",
        "label": "Two-Stage Miller OTA",
        "tradeoffs": {"gain": "high", "ugbw": "high", "swing_headroom": "medium", "power": "medium", "complexity": "medium"},
        "summary": "High gain and UGBW with explicit Miller compensation, at the cost of a second high-impedance node.",
    },
    "OTA_FC": {
        "id": "OTA_FC",
        "label": "Folded-Cascode OTA",
        "tradeoffs": {"gain": "high", "ugbw": "high", "swing_headroom": "medium", "power": "high", "complexity": "high"},
        "summary": "Strong speed and gain with a wider signal path, while consuming more bias current and headroom planning.",
    },
    "OTA5T": {
        "id": "OTA5T",
        "label": "Five-Transistor OTA",
        "tradeoffs": {"gain": "low", "ugbw": "medium", "swing_headroom": "high", "power": "low", "complexity": "low"},
        "summary": "Compact and low-power baseline with lower gain and a smaller optimization envelope.",
    },
}


def _schema(properties: dict[str, Any] | None = None, *, required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties or {},
        **({"required": required} if required else {}),
        # The verification helpers intentionally accept PDK-specific fields.
        "additionalProperties": True,
    }


_RUN_FIELDS = {
    "execute_live": {"type": "boolean", "description": "Opt into an explicitly configured live execution backend."},
    "remote_host": {"type": "string", "minLength": 1},
    "run_id": {"type": "string", "minLength": 1},
}
_INTERACTION_MODE_SCHEMA = {
    "type": "string",
    "enum": list(INTERACTION_MODES),
    "description": "Interaction policy for this call or run: 'interactive' or 'autonomous'.",
}
_TOOL_SCHEMAS = {
    "eda_state_card": _schema({
        "run_id": _RUN_FIELDS["run_id"],
        "interaction_mode": _INTERACTION_MODE_SCHEMA,
        "set_interaction_mode": _INTERACTION_MODE_SCHEMA,
    }),
    "eda_prompt_status": _schema({"prompt_id": {"type": "string", "minLength": 1}}),
    "eda_architecture_select": _schema({
        "candidate_topologies": {"type": "array", "items": {"type": "string"}, "minItems": 1},
        "candidates": {"type": "array", "items": {"type": "string"}, "minItems": 1},
        "goal": {"type": "string"},
        "pdk": {"type": "string", "minLength": 1},
        "prompt_id": {"type": "string"},
        "decision": {"type": "string"},
        "context_snapshot_sha256": {"type": "string"},
        "harness": {"type": "string"},
        "run_id": _RUN_FIELDS["run_id"],
        "interaction_mode": _INTERACTION_MODE_SCHEMA,
    }),
    "verification_pvt": _schema({
        **_RUN_FIELDS,
        "pdk": {"type": "string", "description": "Target PDK profile name (e.g., 'foundry_example', 'generic')."},
        "process_corners": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Process corners to include (case-insensitive: 'TT', 'SS', 'FF', 'SF', 'FS').",
        },
        "temperatures": {
            "type": "array",
            "items": {"type": "number"},
            "description": "Junction temperatures in degrees Celsius (default: [-40, 27, 125]).",
        },
        "supply_scales": {
            "type": "array",
            "items": {"type": "number"},
            "description": "Supply voltage scale factors applied to nominal vdd (default: [0.9, 1.0, 1.1]).",
        },
        "supply_voltages": {
            "type": "array",
            "items": {"type": "number", "exclusiveMinimum": 0},
            "minItems": 1,
            "description": "Absolute supply voltages in Volts (e.g. [1.08, 1.2, 1.32]); converted to supply_scales relative to nominal vdd when supply_scales is omitted.",
        },
        "vdd": {"type": "number", "description": "Nominal supply voltage in Volts (default: 1.2)."},
        "smart_prune": {
            "type": "boolean",
            "description": "Keep supply/temperature extremes per process corner plus the nominal TT/27C anchor.",
        },
        "corners": {
            "type": "array",
            "minItems": 1,
            "items": {"type": ["string", "object"]},
            "description": "Optional explicit list of planned PVT corners (engineer corner names such as 'FF_125C_0p81V' or {name, process, supply_v, temperature} dicts) to evaluate instead of expanding the full Cartesian grid.",
        },
        "corner_ids": {
            "type": "array",
            "minItems": 1,
            "items": {"type": ["string", "object"]},
            "description": "Alias for corners: explicit list of planned PVT corner IDs.",
        },
        "specs": {
            "type": "object",
            "description": "Metric specification bounds mapping metric name to {min, max, target} constraints. Plain numbers and SI-unit strings (e.g. '40M', '72MHz', '165uA', '810mV', '-40C', '60dB') are accepted.",
        },
        "corner_results": {
            "description": "Observed per-corner metrics keyed by corner_id or case-insensitive process corner (alias for results). Metric values accept plain numbers or SI-unit strings (e.g. '165u', '165uA', '72MHz').",
        },
        "results": {
            "description": "Observed per-corner metrics keyed by corner_id or case-insensitive process corner. Metric values accept plain numbers or SI-unit strings (e.g. '165u', '165uA', '72MHz').",
        },
        "spectre_timeout": {
            "type": "number",
            "description": "Per-corner Spectre execution timeout in seconds when execute_live is true (default: 180).",
        },
        "timeout_seconds": {
            "type": "number",
            "description": "Alias for spectre_timeout (per-corner Spectre execution timeout in seconds).",
        },
        "netlist": {
            "description": "Optional custom Spectre netlist body or path for live PVT execution.",
        },
        "lib": {"type": "string", "description": "Optional informational library name."},
        "cell": {"type": "string", "description": "Optional informational cell name."},
        "interaction_mode": _INTERACTION_MODE_SCHEMA,
    }),
    "verification_mc": _schema({
        **_RUN_FIELDS,
        "samples": {"type": "array", "description": "Observed Monte Carlo sample array for offline capability/yield analysis."},
        "values": {"type": "array", "description": "Alias for samples."},
        "metric": {"type": "string", "description": "Metric name being evaluated (e.g. 'Voff', 'dc_gain_db')."},
        "min_samples": {
            "type": "integer",
            "minimum": 1,
            "default": 30,
            "description": "Minimum valid samples required before computing Cp/Cpk/yield (default: 30; lower explicitly, e.g. min_samples=10, for quick smoke runs; <min_samples returns not_evaluated).",
        },
        "max_samples": {
            "type": "integer",
            "minimum": 1,
            "default": 1000,
            "description": "Maximum samples accepted in one analysis call (default: 1000).",
        },
        "lower_spec": {"type": "number", "description": "Lower specification limit (alias: lsl, min)."},
        "upper_spec": {"type": "number", "description": "Upper specification limit (alias: usl, max)."},
        "lsl": {"type": "number", "description": "Lower specification limit (alias for lower_spec)."},
        "usl": {"type": "number", "description": "Upper specification limit (alias for upper_spec)."},
        "min": {"type": "number", "description": "Alias for lower_spec / lsl."},
        "max": {"type": "number", "description": "Alias for upper_spec / usl."},
        "target_cpk": {"type": "number", "description": "Capability pass threshold (defaults to 1.33 when spec limits are supplied and no explicit target is set)."},
        "target_yield": {"type": "number", "minimum": 0, "maximum": 1, "description": "Minimum required yield fraction in [0, 1]."},
        "target_sigma": {"type": "number", "exclusiveMinimum": 0, "description": "Minimum required sigma margin (mapped to target_cpk = target_sigma / 3)."},
        "outlier_sigma": {"type": "number", "default": 3.0, "description": "Z-score threshold for flagging outliers (default: 3.0)."},
        "allow_zero_variance": {
            "type": "boolean",
            "default": False,
            "description": "Explicit opt-in (default: false) allowing zero-variance (std=0.0 across >=2 samples) constant arrays to pass; disabled by default to catch inactive PDK mismatch models.",
        },
        "pdk": {"type": "string", "description": "Target PDK profile name when execute_live is true (e.g., 'foundry_example')."},
        "model_section": {"type": "string", "description": "Optional Spectre statistical model section override when execute_live is true (e.g. 'mos_mc', 'mismatch_lib')."},
        "num_runs": {"type": "integer", "minimum": 3, "maximum": 50, "default": 8, "description": "Live Spectre Monte Carlo sample count when execute_live is true (3..50; aliases: num_samples, runs, numruns)."},
        "num_samples": {"type": "integer", "minimum": 3, "maximum": 50, "description": "Alias for num_runs when execute_live is true."},
        "runs": {"type": "integer", "minimum": 3, "maximum": 50, "description": "Alias for num_runs when execute_live is true."},
        "netlist": {"description": "Optional custom Spectre netlist body or file path when execute_live is true."},
        "spectre_timeout": {"type": "number", "description": "Live Spectre execution timeout in seconds (default: 180)."},
        "timeout_seconds": {"type": "number", "description": "Alias for spectre_timeout."},
        "interaction_mode": _INTERACTION_MODE_SCHEMA,
    }),
    "verification_dcop": _schema({
        **_RUN_FIELDS,
        "devices": {}, "data": {},
        "spectre_timeout": {"type": "number"},
        "timeout_seconds": {"type": "number"},
        "interaction_mode": _INTERACTION_MODE_SCHEMA,
    }),
    "ams_bind": _schema({
        "contract": {
            "type": "object",
            "description": "BlockContract dict ({name, ports: [{name, direction, domain/discipline, width}], parameters}).",
        },
        "views": {
            "description": "Mapping of view type ('veriloga', 'verilog-ams', 'verilog', 'schematic', 'extracted') to inline source or file path.",
        },
        "preferred_view": {
            "type": "string",
            "description": "Preferred view name to select when multiple views are bound.",
        },
        "block_name": {
            "type": "string",
            "description": "Ergonomic flat alias for contract.name when passing ports/source directly.",
        },
        "lib": {
            "type": "string",
            "description": "Optional Cadence/OA library name recorded in returned binding metadata.",
        },
        "cell": {
            "type": "string",
            "description": "Optional Cadence/OA cell name (also used as fallback block/module name when block_name/contract.name is omitted).",
        },
        "module_name": {
            "type": "string",
            "description": "Optional module name alias when block_name/cell is omitted.",
        },
        "ports": {
            "type": "array",
            "description": "Port list for flat invocation, e.g. [{'name': 'in', 'direction': 'input', 'domain': 'electrical'}]; optional 'discipline' is accepted as an alias for 'domain'.",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "direction": {"type": "string", "enum": ["input", "output", "inout"]},
                    "domain": {"type": "string", "enum": ["electrical", "logic", "wreal"]},
                    "discipline": {"type": "string", "description": "Optional alias for domain (e.g. 'electrical')."},
                    "width": {"type": "integer", "minimum": 1},
                    "optional": {"type": "boolean"},
                },
                "required": ["name"],
                "additionalProperties": True,
            },
        },
        "view_type": {
            "type": "string",
            "description": "View type for flat invocation ('veriloga', 'verilog-ams', 'verilog', 'schematic', 'extracted').",
        },
        "source_code": {
            "type": "string",
            "description": "Inline Verilog-A / Verilog-AMS / Verilog source text for flat invocation.",
        },
        "va_source": {
            "type": "string",
            "description": "Alias for source_code (inline Verilog-A text or path).",
        },
        "verilog_a_code": {
            "type": "string",
            "description": "Alias for source_code (inline Verilog-A source text).",
        },
        "source_path": {
            "type": "string",
            "description": "File path to Verilog-A / Verilog-AMS / Verilog view for flat invocation.",
        },
        "workspace_root": {
            "type": "string",
            "description": "Optional workspace boundary root for validating include paths.",
        },
        "run_id": _RUN_FIELDS["run_id"],
        "interaction_mode": _INTERACTION_MODE_SCHEMA,
    }),
    "ams_smoke": _schema({
        "digital_source": {}, "digital_testbench": {}, "analog_source": {}, "timeout": {"type": "number"},
        "interaction_mode": _INTERACTION_MODE_SCHEMA,
    }),
    "design_review_export": _schema({
        "enabled": {"type": "boolean"}, "config": {}, "output_dir": {"type": "string"}, "data": {},
        "interaction_mode": _INTERACTION_MODE_SCHEMA,
    }),
}


def _store_for(data_dir: Path | str | None = None, settings: Any | None = None) -> ActionRequiredStore:
    if data_dir is None and settings is not None:
        data_dir = getattr(settings, "data_dir", None)
    root = Path(data_dir or os.environ.get("EDASTACK_DATA", ".runtime")).expanduser()
    return ActionRequiredStore(root)


def read_prompt_status(prompt_id: str | None = None, data_dir: Path | str | None = None, *, settings: Any | None = None) -> dict[str, Any]:
    store = _store_for(data_dir, settings)
    if prompt_id:
        try:
            prompt = store.get(prompt_id)
        except KeyError:
            return {"status": "unknown", "prompt_id": prompt_id}
        return {"status": prompt.get("status", "pending"), "action_required": prompt}
    return {"status": "ok", "prompts": store.pending()}


def _json_value(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            return value.hex()
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value
    return value


def _read_run_jobs(state_path: Path, run_id: str) -> list[dict[str, Any]]:
    """Read exact jobs and observations for one run without creating state."""
    if not state_path.is_file():
        return []
    try:
        db = sqlite3.connect(f"file:{state_path.resolve()}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return []
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute(
            "SELECT id, run_id, parent_id, tool, args, input_hash, status, created, updated, observation, idempotency_key "
            "FROM jobs WHERE run_id=? ORDER BY created DESC, id DESC", (run_id,),
        ).fetchall()
    except sqlite3.Error:
        db.close()
        return []
    try:
        jobs = []
        for row in rows:
            item = dict(row)
            item["arguments"] = _json_value(item.pop("args"))
            item["observation"] = _json_value(item["observation"])
            jobs.append(item)
        return jobs
    finally:
        db.close()


def _mapping_objects(value: Any) -> list[dict[str, Any]]:
    objects: list[dict[str, Any]] = []
    if isinstance(value, Mapping):
        objects.append(dict(value))
        for child in value.values():
            objects.extend(_mapping_objects(child))
    elif isinstance(value, list):
        for child in value:
            objects.extend(_mapping_objects(child))
    return objects


def _first_alias(objects: list[dict[str, Any]], aliases: tuple[str, ...]) -> Any:
    wanted = {re.sub(r"[^a-z0-9]", "", name.casefold()) for name in aliases}
    for obj in objects:
        for key, value in obj.items():
            if re.sub(r"[^a-z0-9]", "", str(key).casefold()) in wanted and value not in (None, "", [], {}):
                return value
    return None


def _revision_value(value: Any) -> tuple[Any, str | None]:
    if isinstance(value, Mapping):
        sha = _first_alias(_mapping_objects(value), (
            "revision_sha256", "sha256", "schematic_sha256", "schematic_hash", "hash", "digest",
        ))
        return value, str(sha) if sha not in (None, "") else None
    return value, str(value) if isinstance(value, str) and value else None


def _stage_from_job(job: Mapping[str, Any]) -> list[str]:
    stages: list[str] = []
    args = job.get("arguments") if isinstance(job.get("arguments"), Mapping) else {}
    obs = job.get("observation") if isinstance(job.get("observation"), Mapping) else {}
    data = obs.get("data") if isinstance(obs.get("data"), Mapping) else {}
    for source in (args, data, obs):
        value = source.get("stage") if isinstance(source, Mapping) else None
        if isinstance(value, str) and value in {"schematic", "pre_sim", "layout", "drc", "lvs", "pex", "post_sim"}:
            stages.append(value)
        completed = source.get("completed_stages") if isinstance(source, Mapping) else None
        if isinstance(completed, list):
            stages.extend(item for item in completed if isinstance(item, str))
        control = source.get("stage_control") if isinstance(source, Mapping) else None
        if isinstance(control, Mapping) and isinstance(control.get("stage"), str):
            stages.append(control["stage"])
    tool = str(job.get("tool") or "")
    mapped = {
        "virtuoso_schematic_draw": "schematic", "virtuoso_schematic_patch": "schematic",
        "virtuoso_symbol_generate": "schematic", "virtuoso_maestro": "pre_sim",
        "verification_pvt": "pre_sim", "verification_mc": "pre_sim", "verification_dcop": "pre_sim",
        "ams_bind": "pre_sim", "ams_smoke": "pre_sim", "virtuoso_vxl": "layout",
        "virtuoso_pv": str(args.get("action") or ""), "eda_pex_dspf": "pex", "eda_post_simulate": "post_sim",
    }.get(tool)
    if mapped in {"schematic", "pre_sim", "layout", "drc", "lvs", "pex", "post_sim"}:
        stages.append(mapped)
    return stages


def _run_projection(card: dict[str, Any], settings: Any, run_id: str) -> dict[str, Any]:
    jobs = _read_run_jobs(Path(settings.data_dir) / "state.sqlite3", run_id)
    objects: list[dict[str, Any]] = []
    for job in jobs:
        arguments = job.get("arguments")
        observation = job.get("observation")
        objects.extend(_mapping_objects(arguments))
        objects.extend(_mapping_objects(observation))
    lib = _first_alias(objects, ("lib", "library", "library_name", "design_lib", "cds_lib"))
    cell = _first_alias(objects, ("cell", "cell_name", "design_cell"))
    pdk = _first_alias(objects, ("pdk", "technology", "technology_node", "tech"))
    revision_raw = _first_alias(objects, (
        "schematic_rev", "schematic_revision", "revision_sha256", "revision_sha", "schematic_sha256", "schematic_hash",
    ))
    revision, revision_sha = _revision_value(revision_raw)
    active = dict(card.get("active_design") or {})
    for key, value in (("lib", lib), ("cell", cell), ("pdk", pdk)):
        if value not in (None, ""):
            active[key] = value
    active["scope_id"] = run_id
    revisions = dict(card.get("revisions") or {})
    if revision is not None:
        revisions["schematic_rev"] = revision
    if revision_sha:
        revisions["revision_sha256"] = revision_sha
        revisions["schematic_sha256"] = revision_sha
    completed: list[str] = []
    for job in reversed(jobs):
        if job.get("status") != "succeeded":
            continue
        for stage in _stage_from_job(job):
            if stage not in completed:
                completed.append(stage)
    order = {name: index for index, name in enumerate(("schematic", "pre_sim", "layout", "drc", "lvs", "pex", "post_sim"))}
    completed.sort(key=lambda item: order.get(item, len(order)))
    observations = [{"job_id": job.get("id"), "status": job.get("status"), "observation": job.get("observation")} for job in jobs]
    projection = {
        "run_id": run_id,
        "active_design": active,
        "revisions": revisions,
        "lib": lib,
        "cell": cell,
        "pdk": pdk,
        "schematic_rev": revision,
        "revision_sha256": revision_sha,
        "completed_stages": completed,
        "jobs": jobs,
        "observations": observations,
    }
    card.update({
        "run_id": run_id,
        "active_design": active,
        "revisions": revisions,
        "completed_stages": completed,
        "jobs": jobs,
        "observations": observations,
        "run": projection,
    })
    # Keep direct field access lossless for relay clients while preserving the
    # established nested state-card projection.
    for key, value in (("lib", lib), ("cell", cell), ("pdk", pdk), ("schematic_rev", revision), ("revision_sha256", revision_sha)):
        if value is not None:
            card[key] = value
    return card


def read_engineering_state_card(
    data_dir: Path | str | None = None,
    *,
    settings: Any | None = None,
    run_id: str | None = None,
    interaction_mode: str | None = None,
    set_interaction_mode: str | None = None,
) -> dict[str, Any]:
    """Read the global card or a lossless run-scoped relay projection."""
    if data_dir is None and settings is not None:
        data_dir = getattr(settings, "data_dir", None)
    root = Path(data_dir or os.environ.get("EDASTACK_DATA", ".runtime")).expanduser()
    requested_mode = set_interaction_mode if set_interaction_mode is not None else interaction_mode
    if requested_mode is not None and run_id:
        set_run_interaction_mode(root, str(run_id), requested_mode)
    workspace_target = None
    if settings is not None:
        workspace_target = {
            "project_dir": getattr(settings, "workspace_publish_project_dir", None),
            "cds_lib": getattr(settings, "workspace_publish_cds_lib", None),
        }
    card = EngineeringStateCard(
        root,
        security_profile=getattr(settings, "security_profile", None)
        or os.environ.get("EDASTACK_SECURITY_PROFILE", os.environ.get("EDA_SECURITY_PROFILE", "personal")),
        workspace_target=workspace_target,
        root=getattr(settings, "root", None),
    ).to_dict()
    if run_id:
        _run_projection(card, settings or type("Settings", (), {"data_dir": root})(), str(run_id))
    else:
        active = card.get("active_design")
        if isinstance(active, dict) and not any(
            active.get(k) not in (None, "")
            for k in ("scope_id", "lib", "cell", "view", "pdk", "stage", "stage_status")
        ):
            card["active_design"] = None
    mode_info = resolve_interaction_mode(
        arguments=({"interaction_mode": requested_mode} if (requested_mode is not None and not run_id) else None),
        run_id=str(run_id) if run_id else None,
        data_dir=root,
        settings=settings,
    )
    card["interaction_mode"] = mode_info["interaction_mode"]
    card["interaction_mode_source"] = mode_info["source"]
    card["suppress_user_prompt"] = mode_info["suppress_user_prompt"]
    return card


def _architecture_context(settings: Any, candidates: list[str], goal: str) -> dict[str, Any]:
    state = EngineeringStateCard(settings.data_dir).context_snapshot()
    return {
        "candidate_topologies": list(candidates),
        "goal": goal,
        "engineering_state": state,
        "engineering_state_sha256": sha256_json(state),
    }


def _request_harness(arguments: Mapping[str, Any] | None) -> str | None:
    value = (arguments or {}).get("harness") or (arguments or {}).get("client")
    return value.strip().casefold() if isinstance(value, str) and value.strip() else None


def _presentation_contract(harness: str | None = None) -> dict[str, Any]:
    name = str(harness or "").casefold()
    if "antigravity" in name or re.search(r"\bagy\b", name):
        hint = "antigravity"
    elif "codex" in name:
        hint = "codex"
    elif "claude" in name:
        hint = "claude"
    elif "dsh" in name or "deepseek" in name:
        hint = "dsh"
    else:
        hint = "generic"
    return {
        "native_ui_hint": hint,
        "presentation_contract": {
            "kind": "multi_choice_action_required",
            "native_tool": {"antigravity": "ask_question", "codex": "request_user_input", "claude": "AskUserQuestion", "dsh": "action_required"}.get(hint, "structured_options"),
            "non_interactive_fallback": "structured numbered options with prompt_id and context_snapshot_sha256",
        },
        "per_harness_native_tools": {
            "antigravity": "ask_question", "codex": "request_user_input", "claude": "AskUserQuestion",
            "dsh": "action_required card with /dashboard Decisions drawer fallback",
        },
    }


_ARCHITECTURE_ALIASES: dict[str, str] = {
    # OPAMP_2STG_MILLER aliases
    "opamp2stgmiller": "OPAMP_2STG_MILLER",
    "miller2stg": "OPAMP_2STG_MILLER",
    "2stgmiller": "OPAMP_2STG_MILLER",
    "twostagemiller": "OPAMP_2STG_MILLER",
    "2stagemiller": "OPAMP_2STG_MILLER",
    "milleropamp": "OPAMP_2STG_MILLER",
    "millerota": "OPAMP_2STG_MILLER",
    "twostageopamp": "OPAMP_2STG_MILLER",
    "twostageota": "OPAMP_2STG_MILLER",
    "2stageopamp": "OPAMP_2STG_MILLER",
    "2stageota": "OPAMP_2STG_MILLER",
    "opampmiller": "OPAMP_2STG_MILLER",
    "opamp2stage": "OPAMP_2STG_MILLER",
    "opamp2stg": "OPAMP_2STG_MILLER",
    "miller": "OPAMP_2STG_MILLER",
    "twostagemillerota": "OPAMP_2STG_MILLER",
    "twostagemilleropamp": "OPAMP_2STG_MILLER",
    "millercompensatedopamp": "OPAMP_2STG_MILLER",
    # OTA_FC aliases
    "otafc": "OTA_FC",
    "foldedcascode": "OTA_FC",
    "foldedcascodeota": "OTA_FC",
    "foldedcascodeopamp": "OTA_FC",
    "fcota": "OTA_FC",
    "fcopamp": "OTA_FC",
    "opampfc": "OTA_FC",
    # OTA5T aliases
    "ota5t": "OTA5T",
    "5tota": "OTA5T",
    "fivetransistorota": "OTA5T",
    "5transistorota": "OTA5T",
    "fivetota": "OTA5T",
    "5topamp": "OTA5T",
    "opamp5t": "OTA5T",
    "5transistoropamp": "OTA5T",
}

_TOPOLOGY_ACRONYMS = frozenset({
    "OTA", "OPAMP", "CMFB", "FD", "FC", "TEL", "LDO", "BGR", "VCO", "PLL",
    "ADC", "DAC", "TIA", "LNA", "RF", "IO", "CML", "CMOS", "NMOS", "PMOS",
    "RC", "LC", "AB", "R2R", "CSA", "INA", "POR", "5T", "2STG", "3S", "2S",
    "4B", "2B", "LV", "CT", "SA", "SH", "PFD", "CP", "CDR", "ZTC", "CDS",
})

_CATALOG_KEYWORDS: dict[str, set[str]] = {
    "OPAMP_2STG_MILLER": {"opamp", "amp", "amplifier", "miller", "2stg", "two", "stage", "gain", "cmfb", "fd"},
    "OTA_FC": {"ota", "fc", "folded", "cascode", "telescopic", "tel", "wideband", "speed", "boosted"},
    "OTA5T": {"ota", "5t", "ota5t", "five", "simple", "compact", "low", "power", "diff"},
}


_TOPOLOGY_SEED_CACHE: dict[str, tuple[tuple[tuple[str, int, int], ...], dict[str, dict[str, Any]]]] = {}


def _norm_candidate_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.casefold())


def _default_topology_seed_dir(settings: Any | None = None) -> Path:
    root = getattr(settings, "root", None) if settings is not None else None
    if root is not None:
        candidate = Path(root) / "configs" / "topologies"
        if candidate.is_dir():
            return candidate
    return Path(__file__).resolve().parents[1] / "configs" / "topologies"


def _load_seed_topology_records(seed_dir: Path) -> dict[str, dict[str, Any]]:
    if not seed_dir.is_dir():
        return {}
    key = str(seed_dir.resolve())
    entries: list[tuple[str, int, int]] = []
    paths: list[Path] = []
    for path in sorted(seed_dir.glob("*.json")):
        try:
            st = path.stat()
        except OSError:
            continue
        entries.append((path.name, st.st_mtime_ns, st.st_size))
        paths.append(path)
    fingerprint = tuple(entries)
    cached = _TOPOLOGY_SEED_CACHE.get(key)
    if cached is not None and cached[0] == fingerprint:
        return cached[1]
    records: dict[str, dict[str, Any]] = {}
    for path in paths:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict):
            continue
        skel = raw.get("skeleton") if raw.get("schema_version") == 2 and isinstance(raw.get("skeleton"), dict) else raw
        name = skel.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        name = name.strip()
        records[name] = {
            "id": str(skel.get("id") or ""),
            "name": name,
            "family": str(skel.get("family") or "unclassified"),
            "description": str(skel.get("description") or "").strip(),
            "tags": [str(t) for t in (skel.get("tags") or []) if isinstance(t, str)],
            "device_count": len(skel.get("devices") or []),
            "pin_count": len(skel.get("pins") or []),
        }
    _TOPOLOGY_SEED_CACHE[key] = (fingerprint, records)
    return records


def _load_topology_library_catalog(settings: Any | None = None) -> dict[str, Any]:
    """Load read-only TopologyLibrary catalog entries (repo seeds + local SQLite DB if present)."""
    by_name: dict[str, dict[str, Any]] = dict(_load_seed_topology_records(_default_topology_seed_dir(settings)))
    data_dir = getattr(settings, "data_dir", None) if settings is not None else None
    if data_dir is not None:
        topo_db = Path(data_dir) / "topologies.sqlite3"
        if topo_db.is_file():
            try:
                db = sqlite3.connect(f"file:{topo_db.resolve()}?mode=ro", uri=True, timeout=2)
                try:
                    rows = db.execute("SELECT id, content FROM topology_skeletons").fetchall()
                finally:
                    db.close()
                for row_id, content in rows:
                    try:
                        skel = json.loads(content)
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(skel, dict):
                        continue
                    name = skel.get("name")
                    if not isinstance(name, str) or not name.strip():
                        continue
                    name = name.strip()
                    by_name[name] = {
                        "id": str(skel.get("id") or row_id or ""),
                        "name": name,
                        "family": str(skel.get("family") or "unclassified"),
                        "description": str(skel.get("description") or "").strip(),
                        "tags": [str(t) for t in (skel.get("tags") or []) if isinstance(t, str)],
                        "device_count": len(skel.get("devices") or []),
                        "pin_count": len(skel.get("pins") or []),
                    }
            except sqlite3.Error:
                pass
    by_lower: dict[str, str] = {}
    by_norm: dict[str, str] = {}
    by_id: dict[str, str] = {}
    by_family: dict[str, list[str]] = {}
    for name, rec in sorted(by_name.items()):
        by_lower[name.casefold()] = name
        by_norm.setdefault(_norm_candidate_key(name), name)
        if rec.get("id"):
            by_id[rec["id"].casefold()] = name
        fam = str(rec.get("family") or "").strip().casefold()
        if fam and fam != "unclassified":
            by_family.setdefault(fam, []).append(name)
    return {
        "by_name": by_name,
        "by_lower": by_lower,
        "by_norm": by_norm,
        "by_id": by_id,
        "by_family": by_family,
    }


def _lookup_topology_record(cleaned: str, topology_catalog: Mapping[str, Any] | None) -> tuple[str, dict[str, Any]] | None:
    if not topology_catalog:
        return None
    by_name = topology_catalog.get("by_name") or {}
    if cleaned in by_name:
        return cleaned, by_name[cleaned]
    lowered = cleaned.casefold()
    by_lower = topology_catalog.get("by_lower") or {}
    if lowered in by_lower:
        canonical = by_lower[lowered]
        return canonical, by_name[canonical]
    by_id = topology_catalog.get("by_id") or {}
    if lowered in by_id:
        canonical = by_id[lowered]
        return canonical, by_name[canonical]
    norm = _norm_candidate_key(cleaned)
    by_norm = topology_catalog.get("by_norm") or {}
    if norm in by_norm:
        canonical = by_norm[norm]
        return canonical, by_name[canonical]
    by_family = topology_catalog.get("by_family") or {}
    fam_matches = by_family.get(lowered) or []
    if len(fam_matches) == 1:
        canonical = fam_matches[0]
        return canonical, by_name[canonical]
    return None


def _humanize_topology_label(topology_id: str) -> str:
    parts = [part for part in re.split(r"[_\-\s]+", topology_id.strip()) if part]
    if not parts:
        return topology_id.strip()
    rendered = []
    for part in parts:
        upper = part.upper()
        if upper in _TOPOLOGY_ACRONYMS or (len(part) <= 3 and any(ch.isdigit() for ch in part)):
            rendered.append(upper)
        else:
            rendered.append(part.capitalize())
    return " ".join(rendered)


def _infer_topology_tradeoffs(topology_id: str, record: Mapping[str, Any]) -> dict[str, str]:
    blob = " ".join([
        topology_id,
        str(record.get("family") or ""),
        " ".join(record.get("tags") or ()),
        str(record.get("description") or ""),
    ]).casefold()
    tokens = set(re.findall(r"[a-z0-9]+", blob))
    tradeoffs = {
        "gain": "medium",
        "ugbw": "medium",
        "swing_headroom": "medium",
        "power": "medium",
        "complexity": "medium",
    }
    if tokens & {"tel", "telescopic"}:
        tradeoffs["gain"] = "high"
        tradeoffs["ugbw"] = "high"
        tradeoffs["swing_headroom"] = "low"
        tradeoffs["power"] = "low"
    elif "folded" in tokens and "cascode" in tokens:
        tradeoffs["gain"] = "high"
        tradeoffs["ugbw"] = "high"
        tradeoffs["power"] = "high"
        tradeoffs["complexity"] = "high"
    elif "cascode" in tokens:
        tradeoffs["gain"] = "high"
    if tokens & {"boosted", "boost", "regulated"}:
        tradeoffs["gain"] = "very_high"
        tradeoffs["power"] = "high"
        tradeoffs["complexity"] = "high"
    if tokens & {"cmfb", "fd"} or {"fully", "differential"} <= tokens:
        tradeoffs["complexity"] = "high"
        if not (tokens & {"tel", "telescopic"}):
            tradeoffs["swing_headroom"] = "high"
    if tokens & {"miller"} or {"two", "stage"} <= tokens:
        tradeoffs["gain"] = "high"
        tradeoffs["swing_headroom"] = "high"
    if tokens & {"comparator", "strongarm", "dtail"}:
        tradeoffs["ugbw"] = "high"
        tradeoffs["power"] = "low"
    if tokens & {"bandgap", "bgr", "vref", "bias"}:
        tradeoffs["power"] = "low"
    return tradeoffs


def _infer_custom_tradeoffs(topology_id: str) -> dict[str, str]:
    tokens = set(re.findall(r"[a-z0-9]+", topology_id.casefold()))
    tradeoffs = {
        "gain": "user_specified",
        "ugbw": "user_specified",
        "swing_headroom": "user_specified",
        "power": "user_specified",
        "complexity": "user_specified",
    }
    if tokens & {"tel", "telescopic"}:
        tradeoffs["gain"] = "high"
        tradeoffs["swing_headroom"] = "low"
    elif "cascode" in tokens:
        tradeoffs["gain"] = "high"
    if tokens & {"cmfb", "fd"} or {"fully", "differential"} <= tokens:
        tradeoffs["complexity"] = "high"
    if tokens & {"boosted", "boost"}:
        tradeoffs["gain"] = "high"
        tradeoffs["complexity"] = "high"
    return tradeoffs


def _suggest_catalog_matches(
    raw_id: str,
    topology_catalog: Mapping[str, Any] | None = None,
    *,
    limit: int = 5,
) -> list[str]:
    raw_tokens = set(re.findall(r"[a-z0-9]+", raw_id.casefold()))
    raw_norm = _norm_candidate_key(raw_id)
    scored: list[tuple[float, int, str]] = []
    seen: set[str] = set()
    for idx, catalog_id in enumerate(_ARCHITECTURE_OPTIONS):
        seen.add(catalog_id)
        kw_hits = len(raw_tokens & _CATALOG_KEYWORDS.get(catalog_id, set()))
        ratio = difflib.SequenceMatcher(None, raw_norm, _norm_candidate_key(catalog_id)).ratio()
        label_ratio = difflib.SequenceMatcher(
            None, raw_id.casefold(), _ARCHITECTURE_OPTIONS[catalog_id]["label"].casefold()
        ).ratio()
        scored.append((kw_hits * 2.0 + max(ratio, label_ratio), -idx, catalog_id))
    by_name = (topology_catalog or {}).get("by_name") or {}
    offset = len(_ARCHITECTURE_OPTIONS)
    for idx, (topo_name, rec) in enumerate(sorted(by_name.items())):
        if topo_name in seen:
            continue
        seen.add(topo_name)
        topo_tokens = set(re.findall(
            r"[a-z0-9]+",
            " ".join([topo_name, str(rec.get("family") or ""), " ".join(rec.get("tags") or ())]).casefold(),
        ))
        kw_hits = len(raw_tokens & topo_tokens)
        ratio = difflib.SequenceMatcher(None, raw_norm, _norm_candidate_key(topo_name)).ratio()
        fam_ratio = difflib.SequenceMatcher(
            None, raw_id.casefold(), str(rec.get("family") or "").casefold()
        ).ratio()
        scored.append((kw_hits * 2.0 + max(ratio, fam_ratio), -(offset + idx), topo_name))
    scored.sort(reverse=True)
    return [cid for _, _, cid in scored[:limit]]


def _resolve_candidate_entry(
    raw: str,
    *,
    topology_catalog: Mapping[str, Any] | None = None,
) -> tuple[str, dict[str, Any], bool, str | None, str | None]:
    """Resolve one candidate topology string into a built-in, TopologyLibrary, aliased, or synthesized custom option.

    Returns ``(canonical_id, option_dict, is_custom, mapped_from, warning)``.
    """
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("candidate_topologies entries must be non-empty strings")
    if cleaned in _ARCHITECTURE_OPTIONS:
        option = dict(_ARCHITECTURE_OPTIONS[cleaned])
        option.setdefault("custom_candidate", False)
        option.setdefault("catalog_source", "builtin")
        return cleaned, option, False, None, None
    norm = _norm_candidate_key(cleaned)
    aliased = _ARCHITECTURE_ALIASES.get(norm)
    if aliased is not None:
        option = dict(_ARCHITECTURE_OPTIONS[aliased])
        option["custom_candidate"] = False
        option["catalog_source"] = "builtin"
        option["mapped_from"] = cleaned
        warning = f"Aliased candidate {cleaned!r} to built-in catalog topology {aliased!r}."
        return aliased, option, False, cleaned, warning
    topo_match = _lookup_topology_record(cleaned, topology_catalog)
    if topo_match is not None:
        canonical_name, rec = topo_match
        summary = rec.get("description") or f"TopologyLibrary reference architecture ({canonical_name}, family={rec.get('family', 'analog')})."
        option = {
            "id": canonical_name,
            "label": _humanize_topology_label(canonical_name),
            "custom_candidate": False,
            "catalog_source": "topology_library",
            "family": rec.get("family") or "unclassified",
            "tradeoffs": _infer_topology_tradeoffs(canonical_name, rec),
            "summary": summary,
        }
        mapped_from = None
        if cleaned != canonical_name:
            option["mapped_from"] = cleaned
            mapped_from = cleaned
        return canonical_name, option, False, mapped_from, None
    suggestions = _suggest_catalog_matches(cleaned, topology_catalog)
    option = {
        "id": cleaned,
        "label": _humanize_topology_label(cleaned),
        "custom_candidate": True,
        "catalog_source": "custom",
        "tradeoffs": _infer_custom_tradeoffs(cleaned),
        "summary": f"Custom architecture candidate supplied by caller ({cleaned}); not in built-in catalog.",
    }
    warning = (
        f"Candidate {cleaned!r} is not in the built-in architecture or TopologyLibrary catalog; "
        f"synthesized custom candidate option. "
        f"Closest catalog suggestions: {', '.join(suggestions)}."
    )
    return cleaned, option, True, None, warning


def _resolve_candidates(
    raw_candidates: list[str],
    *,
    topology_catalog: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    candidate_ids: list[str] = []
    options_by_id: dict[str, dict[str, Any]] = {}
    custom_ids: list[str] = []
    mapped_aliases: dict[str, str] = {}
    warnings: list[str] = []
    closest_suggestions: dict[str, list[str]] = {}
    seen_lower: set[str] = set()

    for raw in raw_candidates:
        cid, option, is_custom, mapped_from, warning = _resolve_candidate_entry(
            raw, topology_catalog=topology_catalog
        )
        dedup_key = cid.casefold()
        if dedup_key in seen_lower:
            continue
        seen_lower.add(dedup_key)
        candidate_ids.append(cid)
        options_by_id[cid] = option
        if is_custom:
            custom_ids.append(cid)
            closest_suggestions[cid] = _suggest_catalog_matches(cid, topology_catalog)
        if mapped_from is not None:
            mapped_aliases[mapped_from] = cid
        if warning is not None:
            warnings.append(warning)

    return {
        "candidate_ids": candidate_ids,
        "options_by_id": options_by_id,
        "custom_ids": custom_ids,
        "mapped_aliases": mapped_aliases,
        "warnings": warnings,
        "closest_suggestions": closest_suggestions,
    }


def _catalog_metadata_fields(
    resolved_info: dict[str, Any],
    *,
    topology_catalog: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    known = list(_ARCHITECTURE_OPTIONS)
    by_name = (topology_catalog or {}).get("by_name") or {}
    for topo_name in sorted(by_name):
        if topo_name not in _ARCHITECTURE_OPTIONS:
            known.append(topo_name)
    meta: dict[str, Any] = {
        "known_catalog_candidates": known,
    }
    if resolved_info["closest_suggestions"]:
        meta["closest_catalog_suggestions"] = dict(resolved_info["closest_suggestions"])
        meta["catalog_suggestions"] = dict(resolved_info["closest_suggestions"])
    if resolved_info["mapped_aliases"]:
        meta["mapped_aliases"] = dict(resolved_info["mapped_aliases"])
    if resolved_info["warnings"]:
        meta["warnings"] = list(resolved_info["warnings"])
    return meta


def _rank_architecture_candidates(
    candidates: list[str],
    goal: str,
    options_by_id: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[str, str, list[dict[str, Any]]]:
    """Deterministically score candidate topologies for autonomous mode."""
    goal_text = str(goal or "").casefold()
    goal_tokens = set(re.findall(r"[a-z0-9]+", goal_text))
    low_power_terms = (
        "low power", "low-power", "ultra-low", "power", "compact", "area",
        "simple", "minimal", "低功耗", "省电", "小面积", "紧凑",
    )
    high_speed_terms = (
        "high speed", "high-speed", "fast", "wide swing", "wide-swing",
        "wideband", "folded", "cascode", "high ugbw", "slew", "高速",
        "宽摆幅", "高带宽", "折叠",
    )
    high_gain_terms = (
        "high gain", "high-gain", "miller", "two-stage", "two stage",
        "opamp", "高增益", "米勒", "两级",
    )
    wants_low_power = any(term in goal_text for term in low_power_terms)
    wants_high_speed = any(term in goal_text for term in high_speed_terms)
    wants_high_gain = any(term in goal_text for term in high_gain_terms)

    catalog = options_by_id or _ARCHITECTURE_OPTIONS
    base_priority = {"OPAMP_2STG_MILLER": 3, "OTA_FC": 2, "OTA5T": 1}
    scored: list[dict[str, Any]] = []
    for idx, topology_id in enumerate(candidates):
        opt = catalog.get(topology_id) or {}
        is_topology_lib = opt.get("catalog_source") == "topology_library"
        score = base_priority.get(topology_id, 1 if is_topology_lib else 0)
        reasons: list[str] = []
        if topology_id == "OTA5T" and wants_low_power:
            score += 6
            reasons.append("matches low-power/compact goal")
        if topology_id == "OTA_FC" and wants_high_speed:
            score += 6
            reasons.append("matches high-speed/wide-swing goal")
        if topology_id == "OPAMP_2STG_MILLER" and wants_high_gain:
            score += 4
            reasons.append("matches high-gain/two-stage goal")
        if topology_id not in _ARCHITECTURE_OPTIONS:
            id_lower = topology_id.casefold()
            meta_blob = " ".join([
                id_lower,
                str(opt.get("family") or "").casefold(),
                str(opt.get("label") or "").casefold(),
            ])
            id_tokens = {tok for tok in re.findall(r"[a-z0-9]+", meta_blob) if len(tok) >= 2}
            overlap = id_tokens & goal_tokens
            if id_lower in goal_text:
                score += 5
                reasons.append("explicitly requested in goal")
            elif overlap:
                score += min(5, len(overlap) * 2)
                reasons.append(f"matches goal keywords ({', '.join(sorted(overlap))})")
        if not reasons:
            if topology_id == "OPAMP_2STG_MILLER":
                reasons.append("balanced high-gain default recommendation")
            elif topology_id in _ARCHITECTURE_OPTIONS:
                reasons.append("candidate baseline")
            elif is_topology_lib:
                reasons.append("TopologyLibrary reference architecture")
            else:
                reasons.append("caller-specified custom candidate")
        scored.append({
            "topology_id": topology_id,
            "score": score,
            "order": idx,
            "reasons": reasons,
        })
    scored.sort(key=lambda item: (-item["score"], item["order"]))
    chosen = scored[0]["topology_id"]
    chosen_label = catalog.get(chosen, {}).get("label") or _humanize_topology_label(chosen)
    rationale = (
        f"Autonomously selected {chosen} ({chosen_label}) "
        f"for goal {goal!r}: {', '.join(scored[0]['reasons'])}."
    )
    ranked = [
        {"topology_id": item["topology_id"], "score": item["score"], "reasons": item["reasons"]}
        for item in scored
    ]
    return chosen, rationale, ranked


def _validate_architecture_pdk(pdk: Any, settings: Any | None = None) -> str | None:
    if pdk is None:
        return None
    if not isinstance(pdk, str) or not pdk.strip():
        raise ValueError("pdk must be a non-empty string")
    cleaned = pdk.strip()
    from .pdk_registry import list_pdks

    try:
        available = list_pdks(root=getattr(settings, "root", None))
    except ValueError:
        available = []
    allowed = sorted(set(available) | {"generic"})
    allowed_map = {item.casefold(): item for item in allowed}
    canonical = allowed_map.get(cleaned.casefold())
    if canonical is None:
        raise ValueError(
            f"Unknown PDK {cleaned!r}. Available PDKs: {', '.join(allowed)}"
        )
    return canonical


def _architecture_selection(
    arguments: Mapping[str, Any] | None,
    settings: Any,
    context: ToolContext | None = None,
) -> dict[str, Any]:
    args = dict(arguments or {})
    validated_pdk = _validate_architecture_pdk(args.get("pdk"), settings)
    explicit_candidates = "candidate_topologies" in args or "candidates" in args
    raw_candidates = args.get("candidate_topologies", args.get("candidates"))
    explicit_goal = "goal" in args
    goal = str(args.get("goal", "Select the best topology for the requested analog specification"))
    harness = _request_harness(args)
    store = _store_for(settings=settings)
    effective_run_id = args.get("run_id") or (context.run_id if context is not None else None)
    mode_info = resolve_interaction_mode(
        arguments=args,
        run_id=str(effective_run_id) if effective_run_id else None,
        data_dir=getattr(settings, "data_dir", None),
        settings=settings,
    )
    mode = mode_info["interaction_mode"]
    suppress = mode_info["suppress_user_prompt"]
    prompt_id, decision = args.get("prompt_id"), args.get("decision")
    expected_snapshot_sha256 = args.get("context_snapshot_sha256")

    existing_prompt: dict[str, Any] | None = None
    if prompt_id is not None or decision is not None:
        if not isinstance(prompt_id, str) or not isinstance(decision, str) or not decision.strip():
            raise ValueError("prompt_id and decision are required together")
        try:
            existing_prompt = store.get(prompt_id)
        except KeyError:
            existing_prompt = None
        if existing_prompt is not None:
            snap = existing_prompt.get("context_snapshot") or {}
            if not explicit_candidates and isinstance(snap.get("candidate_topologies"), list) and snap["candidate_topologies"]:
                raw_candidates = list(snap["candidate_topologies"])
            if not explicit_goal and isinstance(snap.get("goal"), str):
                goal = snap["goal"]

    if raw_candidates is None:
        raw_candidates = list(_ARCHITECTURE_OPTIONS)
    if not isinstance(raw_candidates, list) or not raw_candidates or not all(isinstance(item, str) for item in raw_candidates):
        raise ValueError("candidate_topologies must be a non-empty list of topology IDs")

    topology_catalog = _load_topology_library_catalog(settings)
    resolved_info = _resolve_candidates(raw_candidates, topology_catalog=topology_catalog)
    candidates = resolved_info["candidate_ids"]
    options_by_id = resolved_info["options_by_id"]

    if prompt_id is not None or decision is not None:
        assert isinstance(prompt_id, str) and isinstance(decision, str)
        stored_options = {
            opt["id"]: dict(opt)
            for opt in (existing_prompt.get("options", []) if existing_prompt else [])
            if isinstance(opt, dict) and isinstance(opt.get("id"), str)
        }
        decision_cleaned = decision.strip()
        resolved_decision = decision_cleaned
        if stored_options:
            if decision_cleaned in stored_options:
                resolved_decision = decision_cleaned
            else:
                # Match case-insensitively, by mapped_from, or via alias / TopologyLibrary resolution.
                norm_dec = _norm_candidate_key(decision_cleaned)
                aliased_dec = _ARCHITECTURE_ALIASES.get(norm_dec)
                matched_id = None
                if aliased_dec and aliased_dec in stored_options:
                    matched_id = aliased_dec
                else:
                    topo_dec = _lookup_topology_record(decision_cleaned, topology_catalog)
                    if topo_dec is not None and topo_dec[0] in stored_options:
                        matched_id = topo_dec[0]
                if matched_id is None:
                    for opt_id, opt in stored_options.items():
                        if opt_id.casefold() == decision_cleaned.casefold():
                            matched_id = opt_id
                            break
                        mapped = opt.get("mapped_from")
                        if isinstance(mapped, str) and mapped.casefold() == decision_cleaned.casefold():
                            matched_id = opt_id
                            break
                if matched_id is not None:
                    resolved_decision = matched_id

        live = _architecture_context(settings, candidates, goal)
        if expected_snapshot_sha256 is not None and existing_prompt is not None:
            recorded_sha = existing_prompt.get("context_snapshot_sha256")
            provided_sha = str(expected_snapshot_sha256).strip()
            if not recorded_sha or provided_sha != recorded_sha:
                return {
                    "status": "drift_detected",
                    "drift_detected": True,
                    "reason": "context_snapshot_sha256_mismatch",
                    "prompt_id": prompt_id,
                    "expected_context_snapshot_sha256": recorded_sha,
                    "provided_context_snapshot_sha256": str(expected_snapshot_sha256),
                    "live_context_snapshot_sha256": sha256_json(live),
                    **_catalog_metadata_fields(resolved_info, topology_catalog=topology_catalog),
                    "interaction_mode": mode,
                    "interaction_mode_source": mode_info["source"],
                    "suppress_user_prompt": suppress,
                }
        if existing_prompt is not None and resolved_decision not in stored_options:
            # Handle custom/unknown decision outside the prompt's listed options without crashing.
            if existing_prompt.get("status") == "resolved":
                resolved = store.resolve_action_prompt(
                    prompt_id,
                    existing_prompt["decision"],
                    live_snapshot_fn=lambda _prompt=None: live,
                    expected_snapshot_sha256=expected_snapshot_sha256,
                )
            elif sha256_json(live) != existing_prompt["context_snapshot_sha256"]:
                # Preserve drift detection when live state changed.
                fallback_choice = next(iter(stored_options))
                resolved = store.resolve_action_prompt(
                    prompt_id,
                    fallback_choice,
                    live_snapshot_fn=lambda _prompt=None: live,
                    expected_snapshot_sha256=expected_snapshot_sha256,
                )
            else:
                custom_id, custom_opt, is_custom, mapped_from, warn = _resolve_candidate_entry(
                    decision_cleaned, topology_catalog=topology_catalog
                )
                override_options = list(stored_options.values())
                if custom_id not in stored_options:
                    override_options.append(custom_opt)
                override_candidates = [opt["id"] for opt in override_options]
                override_snapshot = _architecture_context(settings, override_candidates, goal)
                override_prompt = store.create_action_prompt(
                    kind="architecture_choice",
                    title="Choose the analog architecture",
                    summary=f"[custom decision] {goal}",
                    options=override_options,
                    context_snapshot=override_snapshot,
                    resume_tool="eda_architecture_select",
                    resume_args_template={"candidate_topologies": override_candidates, "goal": goal},
                )
                override_prompt_id = override_prompt["action_required"]["prompt_id"]
                resolved = store.resolve_action_prompt(
                    override_prompt_id,
                    custom_id,
                    live_snapshot_fn=lambda _prompt=None: override_snapshot,
                )
                extra_info = {
                    "closest_suggestions": dict(resolved_info["closest_suggestions"]),
                    "mapped_aliases": dict(resolved_info["mapped_aliases"]),
                    "warnings": list(resolved_info["warnings"]),
                }
                if is_custom:
                    extra_info["closest_suggestions"][custom_id] = _suggest_catalog_matches(
                        custom_id, topology_catalog
                    )
                if mapped_from is not None:
                    extra_info["mapped_aliases"][mapped_from] = custom_id
                if warn is not None and warn not in extra_info["warnings"]:
                    extra_info["warnings"].append(warn)
                return {
                    **resolved,
                    "original_prompt_id": prompt_id,
                    "custom_decision_override": True,
                    "architecture": custom_opt,
                    "contract": {
                        "topology_id": custom_id,
                        "goal": goal,
                        "tradeoffs": custom_opt["tradeoffs"],
                        **({"pdk": validated_pdk} if validated_pdk is not None else {}),
                    },
                    **_catalog_metadata_fields(extra_info, topology_catalog=topology_catalog),
                    "interaction_mode": mode,
                    "interaction_mode_source": mode_info["source"],
                    "suppress_user_prompt": suppress,
                    **_presentation_contract(harness),
                }
        else:
            resolved = store.resolve_action_prompt(
                prompt_id,
                resolved_decision,
                live_snapshot_fn=lambda _prompt=None: live,
                expected_snapshot_sha256=expected_snapshot_sha256,
            )

        if resolved.get("status") == "resolved":
            final_id = str(resolved.get("decision") or resolved_decision)
            selected = (
                options_by_id.get(final_id)
                or stored_options.get(final_id)
                or _resolve_candidate_entry(final_id, topology_catalog=topology_catalog)[1]
            )
            return {
                **resolved,
                "architecture": selected,
                "contract": {"topology_id": final_id, "goal": goal, "tradeoffs": selected["tradeoffs"]},
                **_catalog_metadata_fields(resolved_info, topology_catalog=topology_catalog),
                "interaction_mode": mode,
                "interaction_mode_source": mode_info["source"],
                "suppress_user_prompt": suppress,
                **_presentation_contract(harness),
            }
        return {
            **resolved,
            **_catalog_metadata_fields(resolved_info, topology_catalog=topology_catalog),
            "interaction_mode": mode,
            "interaction_mode_source": mode_info["source"],
            "suppress_user_prompt": suppress,
        }

    context_snapshot = _architecture_context(settings, candidates, goal)
    option_list = [options_by_id[item] for item in candidates]
    catalog_meta = _catalog_metadata_fields(resolved_info, topology_catalog=topology_catalog)
    if mode == "autonomous":
        chosen_id, rationale, ranked = _rank_architecture_candidates(candidates, goal, options_by_id=options_by_id)
        prompt = store.create_action_prompt(
            kind="architecture_choice",
            title="Choose the analog architecture",
            summary=f"[autonomous] {goal}",
            options=option_list,
            context_snapshot=context_snapshot,
            resume_tool="eda_architecture_select",
            resume_args_template={"candidate_topologies": candidates, "goal": goal},
        )
        auto_prompt_id = prompt["action_required"]["prompt_id"]
        resolved = store.resolve_action_prompt(
            auto_prompt_id,
            chosen_id,
            live_snapshot_fn=lambda _prompt=None: context_snapshot,
        )
        selected = options_by_id[chosen_id]
        return {
            **resolved,
            "status": "resolved",
            "prompt_id": auto_prompt_id,
            "decision": chosen_id,
            "architecture": selected,
            "contract": {"topology_id": chosen_id, "goal": goal, "tradeoffs": selected["tradeoffs"]},
            "autonomous_decision": {
                "selected": chosen_id,
                "rationale": rationale,
                "ranked_candidates": ranked,
                "source": mode_info["source"],
            },
            **catalog_meta,
            "interaction_mode": "autonomous",
            "interaction_mode_source": mode_info["source"],
            "suppress_user_prompt": True,
            **_presentation_contract(harness),
        }
    prompt = store.create_action_prompt(
        kind="architecture_choice", title="Choose the analog architecture", summary=goal,
        options=option_list, context_snapshot=context_snapshot,
        resume_tool="eda_architecture_select", resume_args_template={"candidate_topologies": candidates, "goal": goal},
    )
    prompt["action_required"].update(
        _presentation_contract(harness),
        interaction_mode="interactive",
        interaction_mode_source=mode_info["source"],
        suppress_user_prompt=False,
    )
    for meta_key in (
        "known_catalog_candidates",
        "closest_catalog_suggestions",
        "catalog_suggestions",
        "mapped_aliases",
        "warnings",
    ):
        if catalog_meta.get(meta_key):
            prompt["action_required"][meta_key] = catalog_meta[meta_key]
    prompt.update(catalog_meta)
    prompt["interaction_mode"] = "interactive"
    prompt["interaction_mode_source"] = mode_info["source"]
    prompt["suppress_user_prompt"] = False
    return prompt


def _optional_call(callable_: Callable[..., Any], kwargs: dict[str, Any]) -> Any:
    """Call a Gap-4-aware helper, retrying only old optional-kwarg failures."""
    try:
        return callable_(**kwargs)
    except TypeError as exc:
        message = str(exc)
        if not any(name in message for name in _OPTIONAL_EXECUTION_KWARGS):
            raise
        fallback = {key: value for key, value in kwargs.items() if key not in _OPTIONAL_EXECUTION_KWARGS}
        return callable_(**fallback)


def _normalize_verification_status(value: Any, *, has_partial_progress: bool = False) -> str:
    text = str(value or "not_evaluated").strip().lower()
    if text in VERIFICATION_STATUSES:
        return text
    if text in {"error", "fail"}:
        return "failed"
    if text == "incomplete":
        return "partial" if has_partial_progress else "not_evaluated"
    return "not_evaluated"


def _v15_observation(summary: str, data: dict[str, Any], *, verification: str = "passed", level: str = "behavioral") -> Observation:
    normalized = _normalize_verification_status(verification)
    return Observation(execution_status="succeeded", verification_status=normalized, summary=summary, data=data, evidence_level=level)


def _v15_output_dir(settings: Any, value: Any = None) -> Path:
    root_lexical = Path(os.path.abspath(os.fspath(Path(getattr(settings, "data_dir", Path.cwd())).expanduser())))
    for candidate in (root_lexical, *root_lexical.parents):
        if candidate.is_symlink():
            raise ValueError(f"Design-review data directory contains a symlink: {candidate}")
    root = root_lexical.resolve()
    target = Path(value or root / "design_reviews").expanduser()
    lexical = Path(os.path.abspath(os.fspath(target)))
    for candidate in (lexical, *lexical.parents):
        if candidate.is_symlink():
            raise ValueError(f"Design-review output contains a symlink: {candidate}")
    if not lexical.is_relative_to(root):
        raise ValueError("Design-review output must stay inside the service data directory")
    return lexical


def call_v15(name: str, arguments: Mapping[str, Any] | None, settings: Any, context: ToolContext | None = None) -> Any:
    """Execute one operation for compatibility routes and Engine handlers."""
    from . import ams_modeling, design_review, verification_matrix

    args = dict(arguments or {})
    if name in {"eda_state_card", "state_card"}:
        # A generated Engine run is an execution envelope, not an implicit
        # relay target.  Callers opt into a run-scoped query by passing
        # ``run_id`` explicitly.  MCP/HTTP adapters bind their envelope into
        # this argument when a relay identity is supplied there.
        requested = args.pop("run_id", None)
        interaction_mode = args.pop("interaction_mode", None)
        set_interaction_mode = args.pop("set_interaction_mode", None)
        return _v15_observation(
            "Engineering State Card read",
            read_engineering_state_card(
                settings=settings,
                run_id=requested,
                interaction_mode=interaction_mode,
                set_interaction_mode=set_interaction_mode,
            ),
            verification="not_evaluated",
            level="administrative",
        )
    if name in {"eda_prompt_status", "prompt_status"}:
        args.pop("interaction_mode", None)
        return _v15_observation("Prompt status read", read_prompt_status(args.get("prompt_id"), settings=settings), verification="not_evaluated", level="administrative")
    if name in {"architecture_select", "eda_architecture_select"}:
        return _architecture_selection(args, settings, context=context)
    if name in {"verification_pvt", "verification_matrix_pvt"}:
        args.pop("interaction_mode", None)
        requested_run_id = args.pop("run_id", None)
        args.pop("lib", None)
        args.pop("cell", None)
        if "timeout_seconds" in args:
            timeout_alias = args.pop("timeout_seconds")
            if "spectre_timeout" not in args and timeout_alias is not None:
                args["spectre_timeout"] = timeout_alias
        if "remote_host" in args and "ssh_host" not in args:
            args["ssh_host"] = args.pop("remote_host")
        corner_results = args.pop("corner_results", None)
        results = args.pop("results", None)
        if results is None:
            results = corner_results
        specs = args.pop("specs", None)
        planner = _optional_call(verification_matrix.PVTMatrixPlanner, args)
        if results is not None:
            planner.record_results(results)
        summary = planner.aggregate(specs)
        evidence_level = summary.get("evidence_level", "behavioral")
        data = {
            "matrix": [item.to_dict() for item in planner.plan()],
            "summary": summary,
            "evidence_level": evidence_level,
        }
        if summary.get("recommended_skill"):
            data["recommended_skill"] = summary["recommended_skill"]
        if summary.get("diagnostic_hints"):
            data["diagnostic_hints"] = summary["diagnostic_hints"]
        if requested_run_id:
            data["run_id"] = requested_run_id
        obs_level = "native" if evidence_level == "native_spectre" else "behavioral"
        verification = _normalize_verification_status(
            summary.get("verification_status", summary.get("status", "not_evaluated")),
            has_partial_progress=bool(summary.get("recorded_corners")),
        )
        return _v15_observation("PVT matrix planned and aggregated", data, verification=verification, level=obs_level)
    if name in {"verification_mc", "verification_monte_carlo"}:
        args.pop("interaction_mode", None)
        requested_run_id = args.pop("run_id", None)
        if "timeout_seconds" in args:
            timeout_alias = args.pop("timeout_seconds")
            if "spectre_timeout" not in args and timeout_alias is not None:
                args["spectre_timeout"] = timeout_alias
        if "remote_host" in args and "ssh_host" not in args:
            args["ssh_host"] = args.pop("remote_host")
        samples = args.pop("samples", args.pop("values", None))
        if samples is None and not args.get("execute_live"):
            raise ValueError("samples is required for Monte Carlo analysis")
        run_aliases = [
            (key, args.pop(key))
            for key in ("num_runs", "numruns", "num_samples", "runs")
            if key in args and args[key] is not None
        ]
        if len({val for _, val in run_aliases}) > 1:
            joined = ", ".join(f"{k}={v}" for k, v in run_aliases)
            raise ValueError(f"Conflicting Monte Carlo run-count aliases: {joined}")
        if run_aliases:
            args["num_runs"] = run_aliases[0][1]
        analyzer_options = {key: args.pop(key) for key in tuple(args) if key in {"min_samples", "max_samples"}}
        analyzer = verification_matrix.MonteCarloAnalyzer(**analyzer_options)
        result = _optional_call(lambda **kwargs: analyzer.analyze(samples, **kwargs), args)
        if requested_run_id:
            result.setdefault("run_id", requested_run_id)
        raw_status = result.get("verification_status")
        if raw_status is None:
            raw_status = "passed" if result.get("passed") is True else "failed" if result.get("passed") is False else "not_evaluated"
        status = _normalize_verification_status(raw_status)
        obs_level = "native" if result.get("evidence_level") == "native_spectre" else "behavioral"
        return _v15_observation("Monte Carlo capability analysis completed", result, verification=status, level=obs_level)
    if name in {"verification_dcop", "verification_dc_op"}:
        args.pop("interaction_mode", None)
        requested_run_id = args.pop("run_id", None)
        if "timeout_seconds" in args:
            timeout_alias = args.pop("timeout_seconds")
            if "spectre_timeout" not in args and timeout_alias is not None:
                args["spectre_timeout"] = timeout_alias
        if "remote_host" in args and "ssh_host" not in args:
            args["ssh_host"] = args.pop("remote_host")
        devices = args.pop("devices", args.pop("data", None))
        if devices is None and not args.get("execute_live"):
            raise ValueError("devices is required for DC operating-point analysis")
        result = _optional_call(lambda **kwargs: verification_matrix.check_dc_op(devices, **kwargs), args)
        if requested_run_id:
            result.setdefault("run_id", requested_run_id)
        obs_level = "native" if result.get("evidence_level") == "native_spectre" else "behavioral"
        status = _normalize_verification_status(result.get("verification_status", result.get("status", "not_evaluated")))
        return _v15_observation("DC operating-point health analysis completed", result, verification=status, level=obs_level)
    if name in {"ams_bind", "ams_model_bind"}:
        args.pop("interaction_mode", None)
        requested_run_id = args.pop("run_id", None)
        contract = args.pop("contract", None)
        views = args.pop("views", None)
        lib = args.pop("lib", None)
        cell = args.pop("cell", args.pop("cell_name", None))
        module_name = args.pop("module_name", None)
        block_name = args.pop("block_name", args.pop("name", None)) or cell or module_name
        ports = args.pop("ports", None)
        parameters = args.pop("parameters", None)
        view_type = args.pop("view_type", None)
        source_code = args.pop(
            "source_code",
            args.pop(
                "va_source",
                args.pop(
                    "verilog_a_code",
                    args.pop("veriloga_code", args.pop("source", None)),
                ),
            ),
        )
        source_path = args.pop("source_path", None)
        if contract is None and block_name is not None:
            contract = {"name": block_name, "ports": ports if ports is not None else ()}
            if parameters is not None:
                contract["parameters"] = parameters
        elif isinstance(contract, Mapping) and not any(contract.get(k) for k in ("name", "block_name", "block")) and block_name is not None:
            contract = {**contract, "name": block_name}
        if contract is None:
            raise ValueError("contract (or block_name / cell) is required for AMS view binding")
        if views is None and (source_code is not None or source_path is not None):
            effective_source = source_code if source_code is not None else source_path
            effective_view = view_type or "veriloga"
            views = {effective_view: effective_source}
        result = ams_modeling.bind_views(contract, views, lib=lib, cell=cell, **args)
        result["evidence_level"] = "behavioral"
        if requested_run_id:
            result.setdefault("run_id", requested_run_id)
        return _v15_observation("AMS model views bound", result, verification="passed" if result.get("valid") else "failed", level="behavioral")
    if name in {"ams_smoke", "ams_model_smoke"}:
        args.pop("interaction_mode", None)
        requested_run_id = args.pop("run_id", None)
        result = ams_modeling.run_closed_loop(**args)
        result["evidence_level"] = "behavioral"
        if requested_run_id:
            result.setdefault("run_id", requested_run_id)
        status = _normalize_verification_status(result.get("verification_status", result.get("status", "not_evaluated")))
        return _v15_observation("AMS behavioral smoke check completed", result, verification=status, level="behavioral")
    if name == "design_review_export":
        args.pop("interaction_mode", None)
        requested_run_id = args.pop("run_id", None)
        config = dict(args.pop("config", {}) or {})
        enabled = bool(args.pop("enabled", config.get("enabled", False)))
        config["enabled"] = enabled
        config["output_dir"] = str(_v15_output_dir(settings, args.pop("output_dir", config.get("output_dir"))))
        result = design_review.export_design_review(config, **args)
        status = "passed" if result.get("enabled") and result.get("generated") else "not_evaluated"
        ev_level = design_review._evidence_level(result.get("data", {})) if result.get("enabled") else "synthetic"
        if result.get("enabled"):
            result["evidence_level"] = ev_level
        if requested_run_id:
            result.setdefault("run_id", requested_run_id)
        obs_level = "native" if ev_level == "native_spectre" else "synthetic"
        observation = _v15_observation("Design review export completed" if result.get("enabled") else "Design review export is disabled", result, verification=status, level=obs_level)
        observation.artifacts = [{"path": path, "kind": "design_review"} for path in result.get("generated", [])]
        return observation
    raise KeyError(name)


def _engine_handler(name: str, settings: Any) -> Callable[[dict[str, Any], ToolContext | None], Observation]:
    def handler(arguments: dict[str, Any], context: ToolContext | None) -> Observation:
        value = call_v15(name, arguments, settings, context)
        if isinstance(value, Observation):
            observation = value
        elif isinstance(value, Mapping):
            verification = value.get("verification_status", "not_evaluated")
            status = value.get("status")
            if status == "drift_detected":
                observation = Observation(
                    execution_status="failed",
                    verification_status="not_evaluated",
                    summary="Context snapshot drift detected: prompt resolution rejected",
                    errors=[str(value.get("reason") or "context_snapshot_sha256_mismatch")],
                    data=dict(value),
                    evidence_level="administrative",
                )
            else:
                observation = _v15_observation(
                    "Architecture selection requires a decision" if status == "action_required" else "v1.5 operation completed",
                    dict(value),
                    verification=verification,
                    level="administrative",
                )
        else:
            observation = _v15_observation("v1.5 operation completed", {"result": value}, verification="not_evaluated", level="administrative")
        if context is not None:
            observation.data.setdefault("run_id", context.run_id)
            observation.data.setdefault("job_id", context.job_id)
        return observation
    return handler


def build_tools(settings: Any, engine: Any | None = None) -> list[ToolDefinition]:
    """Build all nine first-class v1.4/v1.5 tool definitions."""
    descriptions = {
        "eda_state_card": "Read the lossless SQLite Engineering State Card, optionally scoped to a run_id.",
        "eda_prompt_status": "Read pending non-blocking human decision cards.",
        "eda_architecture_select": "Choose among candidate analog topologies with a drift-safe native action card.",
        "verification_pvt": "Plan and aggregate an offline PVT corner matrix.",
        "verification_mc": "Analyze offline Monte Carlo Cpk and yield statistics.",
        "verification_dcop": "Classify transistor DC operating points and headroom health.",
        "ams_bind": "Validate and bind hierarchical Verilog-A, AMS and digital views.",
        "ams_smoke": "Run local ngspice or Spectre Verilog-A behavioral smoke checks when installed.",
        "design_review_export": "Opt-in export of a self-contained offline design-review receipt.",
    }
    return [ToolDefinition(
        name, descriptions[name], _TOOL_SCHEMAS[name], _engine_handler(name, settings),
        mutability="write" if name == "design_review_export" else "read", timeout_seconds=120,
        owner="v15-ams-pvt", replay_safe=name != "design_review_export",
        public=name in V15_PUBLIC_TOOL_NAMES,
    ) for name in V15_TOOL_NAMES]


__all__ = [
    "V15_PUBLIC_TOOL_NAMES", "V15_TOOL_NAMES", "build_tools", "call_v15",
    "read_engineering_state_card", "read_prompt_status",
]
