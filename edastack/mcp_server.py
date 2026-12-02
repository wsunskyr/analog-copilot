"""MCP transport backed by the durable state-card, KB/KG, and interaction-mode policy store."""
import asyncio
import copy
import json
import math
import os
import re
import time
from contextlib import nullcontext
from pathlib import Path

import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.lowlevel.server import ReadResourceContents, request_ctx
from mcp.server.stdio import stdio_server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings

from . import __version__
from .contracts import Observation, ToolDefinition
from .doc_registry import DocumentRegistry
from .interaction_mode import (
    INTERACTION_MODES,
    bind_http_interaction_mode,
    resolve_interaction_mode,
)
from .skill_signposts import attach_recommended_skills
from .state import TERMINAL
from .state_card import ActionRequiredStore, EngineeringStateCard, SCHEMA_VERSION, sha256_json
from .v15_tools import (
    V15_TOOL_NAMES,
    build_tools as build_v15_tools,
    call_v15,
    read_engineering_state_card as read_v15_state_card,
    read_prompt_status as read_v15_prompt_status,
)


def context_snapshot_sha256(snapshot):
    """Return the shared UTF-8 canonical SHA-256 for a context snapshot."""
    return sha256_json(snapshot)


class ActionRequiredRegistry:
    """Compatibility facade over the durable SQLite ActionRequiredStore."""

    def __init__(self, live_state_probe=None, data_dir=None):
        root = Path(data_dir or os.environ.get("ANALOG_COPILOT_DATA") or os.environ.get("EDASTACK_DATA", ".runtime")).expanduser()
        self.store = ActionRequiredStore(root)
        self._live_state_probe = live_state_probe

    def issue(self, *, kind, title, summary, options, context_snapshot, resume_tool,
              resume_args_template=None, live_state_probe=None, prompt_id=None):
        return self.store.create_action_prompt(
            kind=kind,
            title=title,
            summary=summary,
            options=options,
            context_snapshot=context_snapshot,
            resume_tool=resume_tool,
            resume_args_template=resume_args_template,
            prompt_id=prompt_id,
        )

    def status(self, prompt_id=None):
        if prompt_id:
            try:
                prompt = self.store.get(prompt_id)
            except KeyError:
                return {"status": "unknown", "prompt_id": prompt_id}
            if prompt.get("status") != "pending":
                return {"status": prompt.get("status"), "prompt_id": prompt_id, "action_required": prompt}
            return {"status": "pending", "action_required": prompt}
        return {"status": "ok", "prompts": self.store.pending()}

    def resume(self, prompt_id, decision, *, live_context_snapshot=None, live_state_probe=None):
        try:
            prompt = self.store.get(prompt_id)
        except KeyError:
            return {"status": "unknown", "prompt_id": prompt_id}
        probe = live_state_probe or self._live_state_probe
        if probe is None and live_context_snapshot is not None:
            probe = lambda _prompt=None: live_context_snapshot
        if probe is None:
            waiting = dict(prompt)
            waiting["verification_required"] = True
            return {"status": "action_required", "action_required": waiting}
        result = self.store.resolve_action_prompt(prompt_id, decision, live_snapshot_fn=probe)
        if result.get("status") == "resolved":
            result["status"] = "resumed"
            result["verified"] = True
            result["context_snapshot_sha256"] = prompt["context_snapshot_sha256"]
        if result.get("status") == "action_required":
            result["action_required"]["stale_prompt_id"] = prompt_id
        return result


def _store_for(data_dir=None, settings=None):
    if data_dir is None and settings is not None:
        data_dir = getattr(settings, "data_dir", None)
    root = Path(data_dir or os.environ.get("ANALOG_COPILOT_DATA") or os.environ.get("EDASTACK_DATA", ".runtime")).expanduser()
    return ActionRequiredStore(root)


def issue_action_required(**kwargs):
    """Issue a durable action card through the shared SQLite store."""
    data_dir = kwargs.pop("data_dir", None)
    settings = kwargs.pop("settings", None)
    kwargs.pop("live_state_probe", None)
    return _store_for(data_dir, settings).create_action_prompt(**kwargs)


def resume_action_required(prompt_id, decision, **kwargs):
    """Resolve a durable card after a mandatory live-state probe."""
    data_dir = kwargs.pop("data_dir", None)
    settings = kwargs.pop("settings", None)
    live_state_probe = kwargs.pop("live_state_probe", None)
    live_context_snapshot = kwargs.pop("live_context_snapshot", None)
    if live_state_probe is None and live_context_snapshot is not None:
        live_state_probe = lambda _prompt=None: live_context_snapshot
    return _store_for(data_dir, settings).resolve_action_prompt(
        prompt_id, decision, live_snapshot_fn=live_state_probe,
    )


def prompt_status(prompt_id=None, *, data_dir=None, settings=None):
    store = _store_for(data_dir, settings)
    if prompt_id:
        try:
            prompt = store.get(prompt_id)
        except KeyError:
            return {"status": "unknown", "prompt_id": prompt_id}
        return {"status": prompt.get("status", "pending"), "action_required": prompt}
    return {"status": "ok", "prompts": store.pending()}


action_required = issue_action_required
make_action_required = issue_action_required
resume_action = resume_action_required


def read_engineering_state_card(data_dir=None, *, settings=None, run_id=None):
    """Build the authoritative global or run-scoped SQLite state card."""
    return read_v15_state_card(data_dir, settings=settings, run_id=run_id)


def read_prompt_status(prompt_id=None, data_dir=None, *, settings=None):
    """Read the same durable prompt rows used by HTTP and state-card views."""
    return read_v15_prompt_status(prompt_id, data_dir=data_dir, settings=settings)


eda_state_card = read_engineering_state_card
eda_prompt_status = read_prompt_status


def _request_header(header_name: str) -> str | None:
    try:
        context = request_ctx.get()
        request = getattr(context, "request", None)
        headers = getattr(request, "headers", None)
        if headers is not None:
            val = headers.get(header_name)
            if isinstance(val, str) and val.strip():
                return val.strip()
    except (LookupError, AttributeError, RuntimeError):
        pass
    return None


def _request_interaction_header() -> str | None:
    raw = _request_header("x-analog-copilot-interaction-mode")
    if raw is None:
        return None
    normalized = raw.casefold()
    if normalized not in INTERACTION_MODES:
        raise ValueError(f"Invalid X-Analog-Copilot-Interaction-Mode header: {raw!r}")
    return normalized


_NATIVE_UI_TOOLS = {
    "antigravity": "ask_question",
    "agy": "ask_question",
    "gemini": "ask_question",
    "codex": "request_user_input",
    "claude": "AskUserQuestion",
}


def _request_harness(arguments=None):
    """Infer a client label without making it part of the MCP protocol state."""
    arguments = arguments if isinstance(arguments, dict) else {}
    explicit = arguments.get("harness") or arguments.get("client")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip().casefold()
    try:
        context = request_ctx.get()
        client = getattr(getattr(context, "session", None), "client_params", None)
        info = getattr(client, "clientInfo", None) or getattr(client, "client_info", None)
        name = getattr(info, "name", None)
        if isinstance(name, str) and name.strip():
            return name.casefold()
        user_agent = _request_header("user-agent") or ""
        if user_agent:
            return user_agent.casefold()
    except (LookupError, AttributeError, RuntimeError):
        pass
    return None


def presentation_contract(harness=None, *, interaction_mode: str = "interactive"):
    """Return the native interaction mapping carried by action cards and policy."""
    name = str(harness or "").casefold()
    if "antigravity" in name or re.search(r"\bagy\b", name) or "gemini" in name:
        hint = "antigravity"
    elif "codex" in name:
        hint = "codex"
    elif "claude" in name:
        hint = "claude"
    else:
        hint = "generic"
    autonomous = interaction_mode == "autonomous"
    return {
        "native_ui_hint": hint,
        "interaction_mode": interaction_mode,
        "suppress_user_prompt": autonomous,
        "presentation_contract": {
            "kind": "autonomous_non_blocking" if autonomous else "multi_choice_action_required",
            "native_tool": None if autonomous else _NATIVE_UI_TOOLS.get(hint, "structured_options"),
            "suppress_user_prompt": autonomous,
            "non_interactive_fallback": (
                "autonomous policy active: do NOT prompt user; safe recommendation or side-by-side draft applied"
                if autonomous
                else "structured numbered options with prompt_id and context_snapshot_sha256"
            ),
        },
        "per_harness_native_tools": {
            "antigravity": "ask_question",
            "codex": "request_user_input",
            "claude": "AskUserQuestion",
        },
    }


def _decorate_action_required(
    value,
    harness=None,
    *,
    interaction_mode: str | None = None,
    interaction_mode_source: str | None = None,
    _is_root: bool = True,
):
    """Attach cross-Harness native card contract and root-only interaction_mode metadata."""
    if isinstance(value, list):
        return [
            _decorate_action_required(item, harness, interaction_mode=interaction_mode, _is_root=False)
            for item in value
        ]
    if not isinstance(value, dict):
        return value
    detected = _request_harness(value) or _request_harness({"harness": harness})
    explicit_mode = value.get("interaction_mode") if isinstance(value.get("interaction_mode"), str) else None
    mode = explicit_mode or interaction_mode or "interactive"
    child_mode = explicit_mode or interaction_mode
    child_harness = detected or harness
    result_value = {
        key: _decorate_action_required(item, child_harness, interaction_mode=child_mode, _is_root=False)
        for key, item in value.items()
    }
    card = result_value.get("action_required")
    if isinstance(card, dict):
        updated = dict(card)
        for key, item in presentation_contract(detected, interaction_mode=mode).items():
            updated.setdefault(key, item)
        result_value["action_required"] = updated
    if _is_root and interaction_mode is not None:
        result_value.setdefault("interaction_mode", mode)
        result_value.setdefault("suppress_user_prompt", mode == "autonomous")
        if interaction_mode_source is not None:
            result_value.setdefault("interaction_mode_source", interaction_mode_source)
    return result_value


def _sanitize_json_numbers(value):
    """Recursively replace non-finite floats (NaN, Inf, -Inf) with None for RFC-8259 JSON."""
    if isinstance(value, bool):
        return value
    if isinstance(value, float):
        return None if (math.isnan(value) or math.isinf(value)) else value
    if isinstance(value, dict):
        return {k: _sanitize_json_numbers(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_json_numbers(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_json_numbers(item) for item in value)
    return value


def result(
    payload,
    error=False,
    *,
    interaction_mode: str | None = None,
    interaction_mode_source: str | None = None,
    tool_name: str | None = None,
    arguments: dict | None = None,
):
    payload = _decorate_action_required(
        payload,
        interaction_mode=interaction_mode,
        interaction_mode_source=interaction_mode_source,
    )
    payload = attach_recommended_skills(
        payload,
        tool_name=tool_name,
        arguments=arguments,
        is_error=error,
    )
    payload = _sanitize_json_numbers(payload)
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, allow_nan=False))],
        structuredContent=payload if isinstance(payload, dict) else {"value": payload},
        isError=error,
    )


_FAST_SYNC_TOOL_NAMES = frozenset({
    "eda_kb_search",
    "eda_kb_read",
    "skill_search",
    "skill_read",
    "topology_search",
    "topology_resolve",
    "eda_state_card",
    "eda_prompt_status",
    "eda_architecture_select",
})

_NON_BLOCKING_EXTRA_KEYS = (
    "stale_prompt_id",
    "drift_detected",
    "interaction_mode",
    "interaction_mode_source",
    "suppress_user_prompt",
    "warnings",
    "closest_catalog_suggestions",
    "catalog_suggestions",
    "known_catalog_candidates",
    "mapped_aliases",
    "recommended_skills",
)


def _compact_topology_search_payload(value):
    """Keep MCP topology_search responses compact (<10 KB for 14 hits) when include_devices is false."""
    if not isinstance(value, dict):
        return value
    observation = value.get("observation")
    if not isinstance(observation, dict):
        return value
    data = observation.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return value
    match_meta = data.get("match_metadata") if isinstance(data.get("match_metadata"), dict) else {}
    compact_items = []
    for item in data["items"]:
        if not isinstance(item, dict):
            compact_items.append(item)
            continue
        pins_raw = item.get("pins")
        if isinstance(pins_raw, list):
            pins = [p["id"] if isinstance(p, dict) and "id" in p else p for p in pins_raw]
        else:
            pins = pins_raw
        metrics_raw = item.get("key_achieved_metrics")
        if isinstance(metrics_raw, dict) and len(metrics_raw) > 4:
            compact_metrics = dict(list(metrics_raw.items())[:4])
        else:
            compact_metrics = metrics_raw or {}
        snaps_raw = item.get("verified_snapshots") or []
        compact_snaps = [
            {"pdk": s.get("pdk_id"), "vdd_v": s.get("vdd_v"), "scope": s.get("verification_scope")}
            for s in snaps_raw
            if isinstance(s, dict)
        ]
        summary_text = str(item.get("summary") or "")
        if len(summary_text) > 64:
            summary_text = summary_text[:61].rstrip() + "..."
        tags_raw = item.get("tags")
        compact_tags = list(tags_raw[:4]) if isinstance(tags_raw, list) else []
        compact_item = {
            "id": item.get("id"),
            "name": item.get("name"),
            "family": item.get("family"),
            "pins": pins,
            "device_count": item.get("device_count"),
            "verified_pdks": item.get("verified_pdks", []),
            "verified_snapshots": compact_snaps,
            "key_achieved_metrics": compact_metrics,
        }
        if summary_text:
            compact_item["summary"] = summary_text
        if compact_tags:
            compact_item["tags"] = compact_tags
        meta_entry = match_meta.get(item.get("id"))
        if isinstance(meta_entry, dict) and "match_score" in meta_entry:
            compact_item["match_score"] = meta_entry["match_score"]
        compact_items.append(compact_item)
    compact_data = {
        "items": compact_items,
        "next_cursor": data.get("next_cursor"),
    }
    compact_obs = dict(observation)
    compact_obs["data"] = compact_data
    compact_value = dict(value)
    compact_value["observation"] = compact_obs
    return compact_value


_MCP_SYNC_WAIT_ENV = "ANALOG_COPILOT_MCP_SYNC_WAIT_SECONDS"


def _sync_wait_seconds(name: str, args: dict, *, knowledge_only: bool) -> float:
    """Resolve synchronous MCP completion wait budget before returning status='pending'."""
    env_raw = os.environ.get(_MCP_SYNC_WAIT_ENV)
    if env_raw is not None and str(env_raw).strip() != "":
        try:
            parsed = float(env_raw)
            if math.isfinite(parsed) and parsed >= 0.0:
                return parsed
        except ValueError:
            pass
    if knowledge_only:
        return 58.0
    if name in _FAST_SYNC_TOOL_NAMES:
        return 15.0
    wait_arg = args.get("waitSeconds")
    if isinstance(wait_arg, (int, float)) and not isinstance(wait_arg, bool) and math.isfinite(float(wait_arg)):
        return min(max(float(wait_arg), 5.0), 50.0)
    return 45.0


def _non_blocking_payload(value):
    """Lift an action card from a durable observation without waiting on UI."""
    candidates = [value]
    if isinstance(value, dict) and isinstance(value.get("observation"), dict):
        candidates.append(value["observation"])
        if isinstance(value["observation"].get("data"), dict):
            candidates.append(value["observation"]["data"])
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        if isinstance(candidate.get("action_required"), dict):
            card = candidate["action_required"]
            lifted = {"status": "action_required", "action_required": card}
            for extra in _NON_BLOCKING_EXTRA_KEYS:
                if extra in candidate:
                    lifted[extra] = candidate[extra]
                elif extra in card:
                    lifted[extra] = card[extra]
                else:
                    for outer in candidates:
                        if isinstance(outer, dict) and extra in outer:
                            lifted[extra] = outer[extra]
                            break
            return lifted
    return value


def _v15_call(name, arguments, settings):
    """Compatibility entry point for direct v1.5 verification calls."""
    return call_v15(name, arguments, settings)


def v15_tool_definitions(settings, engine=None):
    return build_v15_tools(settings, engine)


def make_server(engine, knowledge_only=False, registry=None):
    """Create the Analog Copilot MCP server with dynamic policy and on-demand resources."""
    registry = registry or DocumentRegistry(getattr(engine.settings, "root", None))
    registry.settings = getattr(engine, "settings", None)
    v15_definitions = {item.name: item for item in v15_tool_definitions(engine.settings, engine)}
    server = Server(
        "analog-copilot-knowledge" if knowledge_only else "analog-copilot",
        version=__version__,
        instructions=(
            "Analog Copilot v1.0: EDA execution success and engineering acceptance are separate. "
            "Poll job_status for pending receipts. Read eda_state_card and analog-copilot://runtime/policy "
            "for live SQLite state and interaction_mode (interactive vs autonomous). "
            "In interactive mode, present status=action_required cards through the Harness native question tool "
            "(ask_question / request_user_input / AskUserQuestion) and resume with prompt_id + decision. "
            "In autonomous mode (suppress_user_prompt=true), never prompt the user; safe recommendations and "
            "isolated side-by-side drafts proceed automatically."
        ),
    )
    knowledge_names = {
        "eda_kb_search",
        "eda_kb_read",
        "skill_search",
        "skill_read",
        "eda_state_card",
        "eda_prompt_status",
    }
    receipt_schema = {"type": "object", "properties": {"job_id": {"type": "string"}}, "required": ["job_id"], "additionalProperties": False}
    receipt_tools = {
        "job_status": ToolDefinition("job_status", "Read a durable EDA job receipt and its acceptance result", receipt_schema, None, "read", public=True),
        "job_cancel": ToolDefinition("job_cancel", "Request cancellation of one task-owned job", receipt_schema, None, "control", public=False),
    }
    state_tools = {name: v15_definitions[name] for name in ("eda_state_card", "eda_prompt_status")}

    @server.list_tools()
    async def list_tools():
        tools = []
        seen = set()
        for original in engine.schemas():
            if knowledge_only and original["name"] not in knowledge_names:
                continue
            t = copy.deepcopy(original)
            if not knowledge_only:
                t["inputSchema"].setdefault("properties", {})["_execution"] = {
                    "type": "object",
                    "properties": {
                        "run_id": {"type": "string"},
                        "idempotency_key": {"type": "string"},
                        "interaction_mode": {"type": "string", "enum": ["interactive", "autonomous"]},
                    },
                    "additionalProperties": False,
                    "description": "Optional durable execution envelope and per-call interaction_mode override",
                }
            tools.append(types.Tool.model_validate(t))
            seen.add(original["name"])
        extra_tools = state_tools if knowledge_only else {**receipt_tools, **state_tools, **v15_definitions}
        for name, tool in extra_tools.items():
            if not getattr(tool, "public", True):
                continue
            if knowledge_only and name not in knowledge_names:
                continue
            if name not in seen and name not in engine.tools and engine.policy.permits(tool):
                schema = tool.schema()
                if not knowledge_only:
                    schema["inputSchema"].setdefault("properties", {})["_execution"] = {
                        "type": "object",
                        "properties": {
                            "run_id": {"type": "string"},
                            "idempotency_key": {"type": "string"},
                            "interaction_mode": {"type": "string", "enum": ["interactive", "autonomous"]},
                        },
                        "additionalProperties": False,
                        "description": "Optional durable execution envelope and per-call interaction_mode override",
                    }
                tools.append(types.Tool.model_validate(schema))
                seen.add(name)
        return tools

    @server.call_tool()
    async def call_tool(name, arguments):
        args = dict(arguments or {})
        envelope = args.pop("_execution", {})
        job = None
        try:
            header_mode = _request_interaction_header()
            if knowledge_only and name not in knowledge_names:
                raise ValueError("Only retrieval and state-card tools are exposed on the knowledge endpoint")
            if not isinstance(envelope, dict) or set(envelope) - {"run_id", "idempotency_key", "interaction_mode"}:
                raise ValueError("Invalid execution envelope")
            env_mode = envelope.get("interaction_mode")
            if env_mode is not None and "interaction_mode" not in args:
                if env_mode not in INTERACTION_MODES:
                    raise ValueError(f"Invalid interaction_mode: {env_mode!r}")
                if name in engine.tools:
                    schema = engine.tools[name].input_schema
                    if "interaction_mode" in schema.get("properties", {}) or schema.get("additionalProperties", False):
                        args["interaction_mode"] = env_mode
            effective_run_id = envelope.get("run_id") or (args.get("run_id") if isinstance(args.get("run_id"), str) else None)
            mode_info = resolve_interaction_mode(
                arguments={"interaction_mode": args.get("interaction_mode") or env_mode},
                run_id=effective_run_id,
                data_dir=getattr(engine.settings, "data_dir", None),
                settings=engine.settings,
                header_mode=header_mode,
            )
            active_mode = mode_info["interaction_mode"]
            active_mode_source = mode_info["source"]
            if name == "eda_state_card" and envelope.get("run_id") and "run_id" not in args:
                args["run_id"] = envelope["run_id"]
            effective_header_ctx = bind_http_interaction_mode(env_mode or header_mode) if (env_mode or header_mode) else nullcontext()
            with effective_header_ctx:
                if name not in engine.tools:
                    fallback = (state_tools if knowledge_only else {**receipt_tools, **v15_definitions}).get(name)
                    if fallback is None:
                        raise KeyError("Unknown tool: " + name)
                    engine._validate_arguments(fallback, args)
                    engine.policy.authorize(fallback, args)
                    if name == "job_status":
                        job_record = engine.state.job(args["job_id"])
                        job_tool = job_record.get("tool") if isinstance(job_record, dict) else None
                        job_args = job_record.get("arguments") if isinstance(job_record, dict) and isinstance(job_record.get("arguments"), dict) else None
                        return result(
                            _non_blocking_payload(job_record),
                            interaction_mode=active_mode,
                            interaction_mode_source=active_mode_source,
                            tool_name=job_tool,
                            arguments=job_args,
                        )
                    if name == "job_cancel":
                        return result(
                            _non_blocking_payload(engine.state.cancel(args["job_id"])),
                            interaction_mode=active_mode,
                            interaction_mode_source=active_mode_source,
                        )
                    value = fallback.handler(args, None)
                    payload = value.model_dump() if hasattr(value, "model_dump") else value
                    return result(
                        _non_blocking_payload(payload),
                        error=payload.get("verification_status") == "failed",
                        interaction_mode=active_mode,
                        interaction_mode_source=active_mode_source,
                        tool_name=name,
                        arguments=args,
                    )
                # Forward resolved interaction_mode into tools that explicitly accept it when header/envelope set it.
                tool_schema = engine.tools[name].input_schema
                if (env_mode or header_mode) and "interaction_mode" not in args:
                    if "interaction_mode" in tool_schema.get("properties", {}):
                        args["interaction_mode"] = active_mode
                job = engine.submit(name, args, envelope.get("run_id"), envelope.get("idempotency_key"))
                max_wait = _sync_wait_seconds(name, args, knowledge_only=knowledge_only)
                deadline = time.monotonic() + max_wait
                poll_interval = 0.005
                while True:
                    value = engine.state.job(job["id"])
                    if value["status"] in TERMINAL:
                        payload = _non_blocking_payload(value)
                        if name == "topology_search" and not args.get("include_devices"):
                            payload = _compact_topology_search_payload(payload)
                        if not knowledge_only and name in V15_TOOL_NAMES:
                            observation = payload.get("observation") if isinstance(payload, dict) else None
                            if isinstance(observation, dict):
                                legacy = (
                                    observation.get("data")
                                    if name in {"eda_state_card", "eda_prompt_status", "eda_architecture_select"}
                                    else observation
                                )
                                legacy = dict(legacy or {})
                            else:
                                legacy = dict(payload or {})
                            legacy.setdefault("job_id", value["id"])
                            legacy.setdefault("run_id", value["run_id"])
                            effective_mode = legacy.get("interaction_mode") or active_mode
                            effective_mode_source = legacy.get("interaction_mode_source") or active_mode_source
                            failed = value["status"] != "succeeded"
                            if isinstance(observation, dict) and observation.get("verification_status") == "failed":
                                failed = True
                            return result(
                                legacy,
                                error=failed,
                                interaction_mode=effective_mode,
                                interaction_mode_source=effective_mode_source,
                                tool_name=name,
                                arguments=args,
                            )
                        return result(
                            payload,
                            error=value["status"] != "succeeded",
                            interaction_mode=active_mode,
                            interaction_mode_source=active_mode_source,
                            tool_name=name,
                            arguments=args,
                        )
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    await asyncio.sleep(min(poll_interval, remaining))
                    poll_interval = min(0.1, poll_interval * 2)
                if knowledge_only:
                    engine.state.cancel(job["id"])
                    return result(
                        {"error": "Knowledge deadline exceeded; cancellation requested", "job_id": job["id"],
                         "result_url": f"/api/jobs/{job['id']}"},
                        error=True,
                        interaction_mode=active_mode,
                        interaction_mode_source=active_mode_source,
                    )
                return result(
                    {"job_id": job["id"], "run_id": job["run_id"], "status": "pending", "next": "job_status"},
                    interaction_mode=active_mode,
                    interaction_mode_source=active_mode_source,
                )
        except asyncio.CancelledError:
            if job:
                engine.state.cancel(job["id"])
            raise
        except (ValueError, KeyError, PermissionError) as exc:
            return result({"error": str(exc)}, error=True, tool_name=name, arguments=args)

    @server.list_resources()
    async def list_resources():
        header_mode = _request_interaction_header()
        with (bind_http_interaction_mode(header_mode) if header_mode else nullcontext()):
            return [types.Resource.model_validate(item) for item in registry.list_resources()]

    @server.list_resource_templates()
    async def list_resource_templates():
        return [types.ResourceTemplate.model_validate(item) for item in registry.list_templates()]

    @server.read_resource()
    async def read_resource(uri):
        header_mode = _request_interaction_header()
        with (bind_http_interaction_mode(header_mode) if header_mode else nullcontext()):
            value = registry.read(str(uri))
            entry = registry.get(str(uri))
            return [ReadResourceContents(content=value, mime_type=entry.get("mimeType", "text/plain"))]

    return server


def manager(server):
    return StreamableHTTPSessionManager(
        app=server,
        stateless=True,
        json_response=True,
        security_settings=TransportSecuritySettings(
            allowed_hosts=["localhost:*", "127.0.0.1:*", "testserver"],
            allowed_origins=["http://localhost:*", "http://127.0.0.1:*"],
        ),
    )


async def stdio_proxy(settings):
    """Proxy to the single HTTP owner; do not create a competing job engine."""
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async with httpx.AsyncClient(headers={"Authorization": "Bearer " + settings.api_token}, timeout=600) as http:
        async with streamable_http_client(f"http://127.0.0.1:{settings.port}/mcp/", http_client=http) as (read, write, _):
            async with ClientSession(read, write) as upstream:
                await upstream.initialize()
                server = Server("analog-copilot-stdio", version=__version__)

                @server.list_tools()
                async def listing():
                    return (await upstream.list_tools()).tools

                @server.call_tool()
                async def calling(name, arguments):
                    return await upstream.call_tool(name, arguments or {})

                @server.list_resources()
                async def resources():
                    return (await upstream.list_resources()).resources

                @server.list_resource_templates()
                async def resource_templates():
                    return (await upstream.list_resource_templates()).resourceTemplates

                @server.read_resource()
                async def resource_read(uri):
                    response = await upstream.read_resource(uri)
                    return response.contents

                async with stdio_server() as (input_stream, output_stream):
                    await server.run(input_stream, output_stream, server.create_initialization_options())
