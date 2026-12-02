"""Virtuoso adapters for attached GUI sessions and managed native stages.

An optional external bridge virtualenv supplies the Virtuoso bridge runtime; importing this module needs no bridge.
Managed tools use a bounded private generation and a sealed instance binding.
A local timeout is not a remote cancellation acknowledgement.
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, redirect_stdout
from contextvars import ContextVar
from dataclasses import asdict
from importlib import import_module
from importlib.util import module_from_spec, spec_from_file_location
import base64
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import struct
import subprocess
import sys
from threading import Thread
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from typing import Any
import uuid

if __package__:
    from ..virtuoso_lineage import virtuoso_process_lineage as _mcp_process_lineage
else:
    from virtuoso_lineage import virtuoso_process_lineage as _mcp_process_lineage

_MCP_BRIDGE_EVIDENCE = "edastack/virtuoso-bridge"
_MCP_MAESTRO_MARKER = re.compile(r"/tmp/vb_sim_done_[a-f0-9]{8}")
_MCP_SUBMISSION_META = "edastack/attached-submission"
_MCP_STATE_ENV = "EDASTACK_VIRTUOSO_MCP_STATE"
_MCP_PREFLIGHT_ENV = "EDASTACK_VIRTUOSO_MCP_MAESTRO_PREFLIGHT"
GUI_PROFILES = frozenset({"gui", "gui_attached"})
_mcp_submission = ContextVar("attached_mcp_submission", default=None)
_RECEIPT_HANDLE_HINT = ("Open job_status(job_id=...) for the original EDA job and copy the full request_handle "
                        "(request_id, daemon_instance, virtuoso_pid). For managed jobs, look in the job's observation.data.pending.handle. "
                        "If the handle is unavailable, use job_reconcile(job_id=...). Find the original job_id with eda_job_list.")
_HEADLESS_FILE_HINT = ("Use artifact_read(path=...) with a collected runs/... path, "
                       "virtuoso_query(query='inspect_pdk_devices', lib=..., cells=[...]) for PDK/CDF, "
                       "or cadence_asset_search(query=...) for imported references.")


def _write(path: Path, value: Any, *, durable=False) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            if durable:
                stream.flush()
                os.fsync(stream.fileno())
        temporary.replace(path)
        if durable:
            parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(parent)
            finally:
                os.close(parent)
    finally:
        temporary.unlink(missing_ok=True)


_BRIDGE_AUTH_OR_RECEIPT_RE = re.compile(
    r"no authenticated recoverable receipt|daemon did not authenticate|token authentication|"
    r"requires authentication|cannot verify original receipt|daemonautherror|recoverable receipt",
    re.I,
)


def is_bridge_auth_or_receipt_error(value: Any) -> bool:
    """Return True when an exception, error list, or diagnostic signals a bridge auth/receipt failure."""
    if value is None:
        return False
    if isinstance(value, BaseException):
        if type(value).__name__ == "DaemonAuthError":
            return True
        text = str(value)
    elif isinstance(value, (list, tuple)):
        text = " ".join(str(item) for item in value)
    else:
        text = str(value)
    return bool(_BRIDGE_AUTH_OR_RECEIPT_RE.search(text))


def classify_bridge(result: dict) -> str:
    """Distinguish confirmed SKILL error from an unobserved transport outcome."""
    metadata = result.get("metadata") or {}
    if metadata.get("outcome") == "not_started" or metadata.get("request_sent") is False:
        return "not_run"
    if metadata.get("outcome") == "unknown" or metadata.get("request_state") in {"running", "unknown"}:
        return "unknown"
    if result.get("status") in {"success", "ok"} and not result.get("errors"):
        return "succeeded"
    if metadata.get("outcome") == "completed" or metadata.get("request_state") == "completed":
        return "failed"
    errors = " ".join(map(str, result.get("errors", [])))
    if re.search(r"timeout|timed out|connection|socket|EOF|broken pipe|receipt|authenticate|token auth", errors, re.I):
        return "unknown"
    return "failed"


def _mcp_endpoint(profile, tunnel, port=None):
    endpoint = {"profile": profile, "daemon_host": tunnel.daemon_host, "local": tunnel.ssh_runner is None}
    if type(port) is int and 1 <= port <= 65535:
        endpoint["port"] = port
    return endpoint


def _mcp_client_endpoint(client, profile, *, instance=True):
    identity = {}
    if instance:
        try:
            identity = client.requests.endpoint_identity(timeout=5)
        except Exception:
            pass
    endpoint = _mcp_endpoint(profile, client._tunnel, getattr(client, "port", None))
    for key in ("daemon_instance", "virtuoso_pid"):
        if identity.get(key) is not None:
            endpoint[key] = identity[key]
    return endpoint


def _mcp_process_origin(client, endpoint):
    caps = getattr(client, "_daemon_caps", None) or {}
    if (caps.get("auth") != "on" or caps.get("instance_bound_requests") != 1
            or not endpoint.get("virtuoso_pid") or not endpoint.get("daemon_instance")
            or any(caps.get(key) != endpoint[key] for key in ("virtuoso_pid", "daemon_instance"))):
        return None
    origin = {"profile": endpoint["profile"], "host": endpoint["daemon_host"], "local": endpoint["local"],
              "virtuoso_pid": endpoint["virtuoso_pid"], "daemon_instance": endpoint["daemon_instance"],
              "boot_id": caps.get("boot_id"), "startticks": caps.get("virtuoso_startticks")}
    try:
        proof = _mcp_process_lineage(origin, client._tunnel.ssh_runner, 6)
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired):
        return None
    native = proof.get("original")
    if (not native or native.get("uid", proof["uid"]) != proof["uid"]
            or origin["boot_id"] not in (None, proof["boot_id"])):
        return None
    return {**origin, "boot_id": proof["boot_id"], "startticks": native["startticks"], "processes": proof}


def _mcp_request_evidence(payload):
    """Interpret native completion independently of MCP reply retention."""
    domain = payload.get("observation")
    if not isinstance(domain, dict):
        domain = payload
    metadata = domain.get("request_metadata") or domain.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    request_state = metadata.get("request_state")
    errors = domain.get("errors")
    # The legacy parser marks a returned SKILL interpreter error with *Error*.
    errors = [item for item in errors if not str(item).lstrip().startswith("*Error*")] if isinstance(errors, list) else []
    native_status = classify_bridge({"metadata": metadata, "status": domain.get("status"),
                                     "errors": errors})
    request_terminal = request_state == "completed" or native_status == "not_run"
    native_unknown = (payload.get("outcome") == "unknown" or domain.get("outcome") == "unknown"
                      or native_status == "unknown"
                      or (bool(metadata.get("request_handle") or request_state) and not request_terminal)
                      or domain.get("execution_status", "succeeded") not in {"succeeded", "failed", "cancelled", "not_run"})
    return metadata, native_unknown


def _mcp_payload(raw):
    payload = raw.get("structuredContent")
    if isinstance(payload, dict):
        return payload
    for item in raw.get("content", ()):
        text = item.get("text") if item.get("type") == "text" else None
        if isinstance(text, str) and text.lstrip().startswith("{"):
            if len(text) > 65536:
                return {"outcome": "unknown"}
            try:
                payload = json.loads(text)
            except ValueError:
                continue
            if isinstance(payload, dict):
                return payload
    return None


def _mcp_bridge_evidence(raw):
    evidence = (raw.get("_meta") or {}).get(_MCP_BRIDGE_EVIDENCE)
    if not isinstance(evidence, dict):
        return {}
    if evidence.get("request_sent") is False and raw.get("isError") is True:
        return {"request_sent": False}
    result = {}
    endpoint = evidence.get("endpoint")
    if isinstance(endpoint, dict):
        profile, host, local = (endpoint.get(key) for key in ("profile", "daemon_host", "local"))
        if ((profile is None or isinstance(profile, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", profile))
                and isinstance(host, str) and 0 < len(host) <= 253 and host.isprintable() and type(local) is bool):
            selected = _mcp_endpoint_record(endpoint)
            result["endpoint"] = {"profile": profile, "daemon_host": host, "local": local, **selected}
    maestro = evidence.get("maestro")
    if isinstance(maestro, dict):
        marker = maestro.get("completion_marker")
        session = maestro.get("session")
        if (isinstance(marker, str) and _MCP_MAESTRO_MARKER.fullmatch(marker)
                and isinstance(session, str) and 0 < len(session) <= 200 and session.isprintable()):
            result["maestro"] = {"session": session, "completion_marker": marker}
            if handle := _mcp_handle(maestro.get("start_handle")):
                result["maestro"]["start_handle"] = handle
    return result


def _mcp_endpoint_record(endpoint):
    selected = {}
    if type(endpoint.get("port")) is int and 1 <= endpoint["port"] <= 65535:
        selected["port"] = endpoint["port"]
    if isinstance(endpoint.get("daemon_instance"), str) and re.fullmatch(r"[a-f0-9]{32}", endpoint["daemon_instance"]):
        selected["daemon_instance"] = endpoint["daemon_instance"]
    if type(endpoint.get("virtuoso_pid")) is int and 0 < endpoint["virtuoso_pid"] < 2**32:
        selected["virtuoso_pid"] = endpoint["virtuoso_pid"]
    return selected


def _mcp_handle(handle):
    if (isinstance(handle, dict)
            and all(isinstance(handle.get(key), str) and re.fullmatch(r"[a-f0-9]{32}", handle[key])
                    for key in ("request_id", "daemon_instance"))
            and type(handle.get("virtuoso_pid")) is int and 0 < handle["virtuoso_pid"] < 2**32):
        return {key: handle[key] for key in ("request_id", "daemon_instance", "virtuoso_pid")}
    return None


def _mcp_maestro_history_completed(payload, bridge):
    """The bridge observed this history's callback before reading its results."""
    session = (bridge.get("maestro") or {}).get("session")
    history = payload.get("history")
    return (session is not None and payload.get("session") == session and payload.get("completion_status") == "done"
            and isinstance(history, str) and history != "nil" and re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", history) is not None)


def _bounded_mcp_reply(raw):
    """Keep just the native reconciliation fields when the MCP body is too large."""
    result = {"isError": raw.get("isError") is True,
              "_meta": {_MCP_BRIDGE_EVIDENCE: _mcp_bridge_evidence(raw)}}
    payload = _mcp_payload(raw)
    if payload is None:
        return result
    metadata, unknown = _mcp_request_evidence(payload)
    saved = {key: metadata[key] for key in ("request_state", "outcome", "session", "history", "phase",
                                            "completion_marker", "maestro_phase")
             if isinstance(metadata.get(key), str) and len(metadata[key]) <= 200}
    saved.update({key: metadata[key] for key in ("request_sent", "simulation_start_sent")
                  if type(metadata.get(key)) is bool})
    if handle := _mcp_handle(metadata.get("request_handle")):
        saved["request_handle"] = handle
    result["structuredContent"] = {"metadata": saved, **({"outcome": "unknown"} if unknown else {}),
                                   **{key: payload[key] for key in ("session", "history", "completion_status")
                                      if isinstance(payload.get(key), str) and 0 < len(payload[key]) <= 200}}
    return result


def _mcp_snapshot_path(state_dir, submission):
    if not isinstance(submission, str) or not re.fullmatch(r"[a-f0-9]{32}", submission):
        raise ValueError("Invalid attached MCP submission ID")
    return Path(state_dir) / "virtuoso-mcp-replies" / (submission + ".json")


@contextmanager
def _journal_lock(path, *, blocking=True):
    lock = path.with_name(path.name + ".lock")
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
    finally:
        os.close(fd)


def _mcp_snapshot_child(snapshot, argv):
    from virtuoso_bridge import VirtuosoClient
    from virtuoso_bridge.cli import main

    acquire = VirtuosoClient.from_env

    def client(*args, **kwargs):
        selected = acquire(*args, **kwargs)
        endpoint = _mcp_client_endpoint(selected, getattr(selected._tunnel, "_profile", None))
        _write(Path(snapshot), {"endpoint": endpoint}, durable=True)
        return selected

    VirtuosoClient.from_env = staticmethod(client)
    return main(argv)


def _run_mcp_snapshot(server, args, snapshot):
    from virtuoso_bridge.env import get_runtime_env_file

    out = server._safe_out_dir(args.get("out"), "snapshot_out")
    command = [sys.executable, str(Path(__file__).resolve().parents[1] / "virtuoso_adapter.py"), "--mcp-snapshot", str(snapshot), "snapshot", "-o", str(out)]
    if env_file := get_runtime_env_file():
        command.extend(["--env", str(env_file)])
    if history := args.get("history"):
        command.extend(["--history", history])
    result = subprocess.run(command, capture_output=True, text=True, timeout=server.TIMEOUT_SNAPSHOT)
    output = ((result.stdout or "") + (result.stderr or ""))[-6000:]
    if result.returncode:
        return server._tool_error("snapshot failed: " + output)
    return server._text_result(output or "(empty snapshot)", {"output_dir": str(out), "cli_exit_code": 0})


def _start_callback(skill):
    if re.search(r"\bmaeRunSimulation\s*\(", skill):
        match = re.search(r'\?callback\s+"_vb_sim_done_([a-f0-9]{8})"', skill)
        if match:
            return "/tmp/vb_sim_done_" + match[1]
    return None


def _bind_mcp_server_evidence(server, state_dir=None, maestro_preflight=None):
    """Attach submission evidence at the bridge's actual client acquisition."""
    active = ContextVar("bridge_call_evidence", default=None)
    acquire, dispatch = server._client, server.dispatch_tool

    def save(path, value):
        if path is not None:
            try:
                path.parent.mkdir(mode=0o700, exist_ok=True)
                _write(path, value, durable=True)
            except OSError:
                # The live MCP reply can still carry its own evidence.
                pass

    def client():
        evidence = active.get()
        try:
            selected = acquire()
        except Exception:
            if evidence is not None and "endpoint" not in evidence:
                evidence["request_sent"] = False
            raise
        if evidence is not None:
            evidence.pop("request_sent", None)
            tunnel = selected._tunnel
            if "endpoint" not in evidence:
                endpoint = _mcp_client_endpoint(selected, getattr(tunnel, "_profile", None))
                evidence["endpoint"] = endpoint
                snapshot = evidence["snapshot"]
                if snapshot is not None:
                    record = {"endpoint": endpoint}
                    if not evidence["maestro_call"] and (original := _mcp_process_origin(selected, endpoint)):
                        record["original_process"] = original
                    evidence["request_snapshot"] = record
                    save(snapshot, record)
                    if not evidence["maestro_call"] and hasattr(requests := getattr(selected, "requests", None),
                                                               "before_submit"):
                        before = requests.before_submit
                        execute = getattr(selected, "execute_skill", None)

                        def remember(handle, skill):
                            identity = handle.model_dump(mode="json")
                            if any(identity[key] != endpoint.get(key) for key in ("daemon_instance", "virtuoso_pid")):
                                raise ValueError("Attached Virtuoso endpoint changed before submission")
                            if before is not None:
                                before(handle, skill)
                            record["request_handle"] = identity
                            _write(snapshot, record, durable=True)

                        def execute_once(skill, *args, **kwargs):
                            # The handle must describe the last native call, including legacy calls.
                            if "request_handle" in record:
                                record.pop("request_handle")
                                _write(snapshot, record, durable=True)
                            return execute(skill, *args, **{**kwargs, "retry_connect": False})

                        requests.before_submit = remember
                        if execute is not None:
                            selected.execute_skill = execute_once
                        evidence["restore_hook"] = (selected, requests, before, execute)
        return selected

    def preflight(evidence):
        try:
            with redirect_stdout(sys.stderr):
                result = client().execute_skill(maestro_preflight, timeout=30, retry_connect=False)
        except Exception as exc:
            return server._exception_result(exc)
        raw = result.model_dump(mode="json")
        status = classify_bridge(raw)
        if status == "unknown":
            return server._bridge_result(result)
        output = raw.get("output") or ""
        if status != "succeeded" or not re.fullmatch(r'\s*\(\s*"ok"\s*\)\s*', output):
            evidence["request_sent"] = False
            return server._tool_error("Maestro saved-view preflight did not pass: " + output[:1000])
        return None

    def run_maestro(args, params, evidence):
        checked = preflight(evidence)
        if checked is not None:
            return checked
        selected = client()
        execute = selected.execute_skill
        requests = getattr(selected, "requests", None)
        before = getattr(requests, "before_submit", None)
        dialogs = getattr(selected, "dialogs", None)
        attrs = ("_target", "_endpoint", "_protect_inflight")
        guard = {key: getattr(dialogs, key) for key in attrs} if dialogs is not None else {}

        def keep_start(marker, handle=None):
            identity = {"session": args.get("session"), "completion_marker": marker,
                        **({"start_handle": handle} if handle is not None else {})}
            evidence["maestro"] = identity
            if evidence["snapshot"] is not None:
                try:
                    _write(evidence["snapshot"], {"endpoint": evidence.get("endpoint"), "maestro": identity}, durable=True)
                except OSError:
                    evidence["request_sent"] = False
                    raise

        def observed_skill(skill, *positional, **kwargs):
            if marker := _start_callback(skill):
                keep_start(marker)
            return execute(skill, *positional, **kwargs)

        def before_submit(handle, skill):
            if marker := _start_callback(skill):
                keep_start(marker, handle.model_dump(mode="json"))
            if before is not None:
                before(handle, skill)

        try:
            caps = getattr(selected, "_daemon_caps", None) or {}
            if dialogs is not None and caps.get("recoverable_requests") == 1 and evidence["endpoint"].get("virtuoso_pid"):
                try:
                    with redirect_stdout(sys.stderr):
                        dialogs.enable_guard(pid=evidence["endpoint"]["virtuoso_pid"], protect_inflight=True,
                                             local_gui=evidence["endpoint"]["local"], timeout=10)
                except Exception as exc:
                    evidence["request_sent"] = False
                    return server._exception_result(exc)
            if requests is not None:
                requests.before_submit = before_submit
            selected.execute_skill = observed_skill
            return dispatch("run_test", args, params)
        except Exception as exc:
            return server._exception_result(exc)
        finally:
            selected.execute_skill = execute
            if requests is not None:
                requests.before_submit = before
            for key, value in guard.items():
                setattr(dialogs, key, value)

    implementations = getattr(server, "IMPL", {})
    if original_capture := implementations.get("capture_session"):
        def capture(args):
            evidence = active.get()
            snapshot = evidence["snapshot"] if evidence is not None else None
            if snapshot is None:
                return original_capture(args)
            try:
                return _run_mcp_snapshot(server, args, snapshot)
            finally:
                if snapshot.is_file():
                    evidence.update(json.loads(snapshot.read_text()))

        implementations["capture_session"] = capture

    def tool(name, args, params):
        snapshot = None
        submission = (params.get("_meta") or {}).get(_MCP_SUBMISSION_META)
        if state_dir is not None and submission:
            try:
                pending = json.loads((Path(state_dir) / "virtuoso.pending.json").read_text())
                if (pending.get("mcp_submission"), pending.get("tool")) == (submission, name):
                    snapshot = _mcp_snapshot_path(state_dir, submission)
            except (OSError, ValueError):
                pass
        with ExitStack() as locks:
            if snapshot is not None:
                snapshot.parent.mkdir(mode=0o700, exist_ok=True)
                locks.enter_context(_journal_lock(snapshot))
            evidence = {"snapshot": snapshot, "maestro_call": name == "run_test"}
            token = active.set(evidence)
            try:
                if maestro_preflight and name == "run_test":
                    result = run_maestro(args, params, evidence)
                else:
                    result = dispatch(name, args, params)
            finally:
                active.reset(token)
                if restored := evidence.pop("restore_hook", None):
                    selected, requests, before, execute = restored
                    requests.before_submit = before
                    if execute is not None:
                        selected.execute_skill = execute
            record = evidence.pop("request_snapshot", {})
            evidence.pop("snapshot")
            evidence.pop("maestro_call")
            if evidence:
                result.setdefault("_meta", {})[_MCP_BRIDGE_EVIDENCE] = evidence
            if snapshot is not None:
                save(snapshot, {**record, "endpoint": evidence.get("endpoint"), "reply": _bounded_mcp_reply(result)})
            return result

    server._client, server.dispatch_tool = client, tool


def _serve_mcp_bridge(path):
    spec = spec_from_file_location("_edastack_virtuoso_mcp", path)
    server = module_from_spec(spec)
    sys.modules[spec.name] = server
    sys.path.insert(0, str(Path(path).parent))
    spec.loader.exec_module(server)
    _bind_mcp_server_evidence(server, os.environ.get(_MCP_STATE_ENV), os.environ.get(_MCP_PREFLIGHT_ENV))
    server.main()


# The stdio launcher runs with only the upstream bridge runtime installed.
if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[1] == "--mcp-server":
    _serve_mcp_bridge(sys.argv[2])
    raise SystemExit(0)
if __name__ == "__main__" and len(sys.argv) >= 4 and sys.argv[1] == "--mcp-snapshot":
    raise SystemExit(_mcp_snapshot_child(sys.argv[2], sys.argv[3:]))


from ..contracts import Observation, ToolContext, ToolDefinition
from ..state import State, identifier
from ..virtuoso_vxl_pv import _SkillRecordError, _skill_record


_LINEAGE_OPERATIONS = {"schematic_patch", "maestro", "vxl", "pv"}
_JOURNALED_OPERATIONS = {"draw", "schematic_patch", "symbol_generate", "maestro", "vxl", "skill", "interpret",
                         "session_ensure"}
_REQUEST_SUBMISSION_FENCE = "request_submission_fence.json"
_CELL_QUERIES = {"cell_summary", "inspect_cell", "dbIsIdModified"}
_QUERIES = ("version", "libraries", "open_cellviews", "cell_summary", "inspect_cell",
            "dbIsIdModified", "inspect_pdk_devices")
_GUI_EVIDENCE_OPERATIONS = {"animate", "capture", "dialog", "shortcut", "close"}
_OPTIONAL_TOOLS = {
    "symbol_generate": ("virtuoso_symbol", "SYMBOL_GENERATE_SCHEMA",
                        "Generate a verified symbol from a saved schematic.", "write"),
    "waveform_plot": ("maestro_waveform", "WAVEFORM_PLOT_SCHEMA",
                      "Read and export Spectre waveforms to PNG and CSV in a GUI or managed headless session.", "read"),
}


def _optional_module(operation):
    package = __package__.rpartition(".")[0] if __package__.endswith(".virtuoso") else __package__
    name = f"{package}.{_OPTIONAL_TOOLS[operation][0]}"
    try:
        return import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name:
            raise
        return None


class NotConfigured(RuntimeError):
    """No existing, verifiable endpoint is available; no SKILL was sent."""


VIRTUOSO_BRIDGE_REPO_URL = "https://github.com/Arcadia-1/virtuoso-bridge-lite"
VIRTUOSO_BRIDGE_INSTALL_HINT = (
    "Live Cadence Virtuoso operations require the optional open-source 'virtuoso-bridge' "
    "backend (MIT License, not bundled in this repository). Install it with: "
    'pip install -e ".[virtuoso]" (or pip install '
    f'"git+{VIRTUOSO_BRIDGE_REPO_URL}.git", or set ANALOG_COPILOT_BRIDGE_SRC / '
    'config.local.json "bridge_src" to an existing checkout).'
)


def is_missing_virtuoso_bridge(exc: BaseException) -> bool:
    """Return True when exc is a ModuleNotFoundError for the optional virtuoso_bridge package."""
    return isinstance(exc, ModuleNotFoundError) and (
        exc.name == "virtuoso_bridge" or (exc.name or "").startswith("virtuoso_bridge.")
    )


def _quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t") + '"'


def _cell(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or set(value) != {"lib", "cell", "view"}:
        raise ValueError("expected_cell must contain exactly lib, cell and view")
    if any(not isinstance(v, str) or not v or len(v) > 256 or
           any(ord(c) < 32 or ord(c) > 126 for c in v) for v in value.values()):
        raise ValueError("cell identity must use nonempty printable ASCII strings")
    return dict(value)


MAX_PROTOTYPES = 12
ANIMATE_POLL_SECONDS = 3
ANIMATE_EMPTY_STALL_SECONDS = 12
ANIMATE_FALLBACK = ("Switch to virtuoso_vxl: gen_from_source -> place_pins -> route. "
                    "Generation from source and pin placement provide placement evidence only.")


def _variants(variants) -> list[dict]:
    """Constraint changes for Layout Explorer, checked against the values its menus offer."""
    from ..layout_explorer_driver import value_index
    if not isinstance(variants, list) or not 1 <= len(variants) <= 6:
        raise ValueError("variants must list 1 to 6 changes {match, constraint, value}")
    checked = []
    for variant in variants:
        if not isinstance(variant, dict) or set(variant) != {"match", "constraint", "value"}:
            raise ValueError("each variant needs exactly match, constraint and value")
        match, constraint, value = variant["match"], variant["constraint"], variant["value"]
        if not isinstance(match, str) or not re.fullmatch(r"[A-Za-z0-9 ():_-]{1,80}", match):
            raise ValueError("match names a Match constraint, e.g. 'Diff Pair' or '( M1 M2 )'")
        if type(value) not in (str, int):
            raise ValueError("value must be a string or integer")
        value_index(constraint, value)
        checked.append({"match": match, "constraint": constraint, "value": str(value)})
    return checked


def _rpc_fields(args, *, default=30):
    timeout = args.get("timeout_seconds", default)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 300:
        raise ValueError("timeout_seconds must be between 1 and 300")
    profile = args.get("profile")
    if profile is not None and (not isinstance(profile, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", profile)):
        raise ValueError("profile must be an existing bridge profile name")
    return {"timeout_seconds": timeout}


def is_gui_profile(profile: str | None) -> bool:
    """Whether a request explicitly selects the dedicated GUI endpoint."""
    return isinstance(profile, str) and profile in GUI_PROFILES


def _validate_maestro(args):
    from .. import maestro_setup

    action = "results" if args.get("action") == "status" else args.get("action", "setup")
    checked = {**args, "action": action}
    try:
        return maestro_setup.validate(checked)
    except ValueError as exc:
        # Older standalone worktrees have no saved-setup compatibility fields.
        prefix = f"action {action} does not take: "
        if action not in {"run", "results"} or not str(exc).startswith(prefix):
            raise
        extra = set(str(exc).removeprefix(prefix).split(", "))
        if not extra or extra - {"pdk", "view", "allow_floating_ground"}:
            raise
        canonical = {key: value for key, value in checked.items() if key not in extra}
        result = maestro_setup.validate(canonical)
        if "view" in extra and args["view"] not in ("maestro", "schematic"):
            retry = {key: result[key] for key in ("action", "lib", "cell", "tests", "waitSeconds", "history", "marker")
                     if key in result}
            raise ValueError(f"Saved Maestro setup requires the maestro view. Retry with {json.dumps(retry)}") from exc
        if "allow_floating_ground" in extra and action != "run":
            raise
        if "allow_floating_ground" in extra and type(args["allow_floating_ground"]) is not bool:
            raise ValueError("allow_floating_ground must be true or false") from exc
        if "pdk" in extra and (not isinstance(args["pdk"], str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", args["pdk"])):
            raise ValueError("pdk must be a preset name") from exc
        result["ignored_redundant_args"] = {key: args[key] for key in ("pdk", "view") if key in extra}
        return result


def _validate(operation: str, args: dict[str, Any]) -> dict[str, Any]:
    if operation in _OPTIONAL_TOOLS:
        module = _optional_module(operation)
        if module is None:
            raise ValueError(f"Virtuoso {operation} is unavailable in this checkout")
        request = getattr(module, f"validate_{operation}")(args)
        return {**request, **_rpc_fields(request, default=120 if operation == "symbol_generate" else 60),
                "operation": operation}
    allowed = {"profile", "timeout_seconds"}
    allowed |= {"query", "expected_cell", "lib", "cells", "view"} if operation == "query" else (
        {"script", "expected_cell", "require_current", "expected_virtuoso_pid"} if operation == "skill" else
        {"code", "expected_virtuoso_pid"} if operation == "interpret" else
        {"path", "additionalContext"} if operation == "context" else
        {"filePath", "startLine", "endLine"} if operation == "read_file" else
        {"filePath", "pattern", "maxMatches"} if operation == "grep_file" else
        {"window", "cellview", "imagePath", "name", "assistant", "animate"} if operation == "capture" else
        {"lib", "pdk"} if operation == "session_ensure" else
        {"cellview", "action", "maxLayouts", "waitSeconds", "prototype", "view", "variants", "expected_endpoint"} if operation == "animate" else
        {"action", "window", "button", "expected_endpoint", "save_job_id"} if operation == "dialog" else
        {"unsaved", "lib", "cell"} if operation == "close" else
        {"lib", "cell", "replace", "devices", "pins", "symbol", "purpose", "allow_floating_ground", "open_window"} if operation == "draw" else
        {"action", "lib", "cell", "view", "pdk", "tests", "vars", "variables", "corners", "model_file", "section", "nominal", "replace",
         "sweeps", "run_mode", "mc_options", "waitSeconds", "history", "marker", "allow_floating_ground"} if operation == "maestro" else
        {"filePath", "content", "append", "createParents"} if operation == "write_file" else
        {"template", "command", "params", "expected_virtuoso_pid"} if operation == "shortcut" else
        {"lib", "cell", "view", "updates"} if operation == "schematic_patch" else
        {"action", "lib", "cell", "layout_view", "sch_view", "source_view", "source_revision", "expected_endpoint",
         "replace", "pin_layer", "pin_size", "pins",
         "pdk", "nets", "channel_spacing_um"} if operation == "vxl" else
        {"action", "pdk", "lib", "cell", "view", "sch_view", "turbo", "block_mode", "extract_type", "deck_path", "gds_path", "cdl_path",
         "open_rve", "results_db", "rve_title", "layout_server_port"} if operation == "pv" else
        {"action", "lib", "cell", "view", "pdk", "workspace", "decision", "prompt_id", "context_snapshot_sha256",
         "side_by_side_path", "cds_lib"} if operation == "gui_handoff" else
        {"request_handle", "maestro_run_id", "local_root", "remote_root"})
    if operation == "draw":
        from .. import schematic_draw

        allowed.update(getattr(schematic_draw, "DRAW_PROPERTIES", {}))
    if operation in _LINEAGE_OPERATIONS:
        allowed.add("prior_job_id")
    if set(args) - allowed:
        raise ValueError("Unknown arguments: " + ", ".join(sorted(set(args) - allowed)))
    if args.get("prior_job_id") is not None and not isinstance(args["prior_job_id"], str):
        raise ValueError("prior_job_id must be a string or null")
    if "expected_endpoint" in args and (not isinstance(args["expected_endpoint"], str)
                                         or not re.fullmatch(r"[0-9a-f]{64}", args["expected_endpoint"])):
        raise ValueError("expected_endpoint must be the captured Virtuoso endpoint SHA-256")
    request = {"operation": operation, **args, **_rpc_fields(args, default=120 if operation == "session_ensure" else 30)}
    if operation == "query":
        query = args.get("query")
        if query not in _QUERIES:
            raise ValueError("Unknown Virtuoso query")
        if query in _CELL_QUERIES:
            request["expected_cell"] = _cell(args.get("expected_cell"))
        elif query == "inspect_pdk_devices":
            names = args.get("cells")
            if not isinstance(names, list) or not 1 <= len(names) <= 16:
                raise ValueError("inspect_pdk_devices requires 1 to 16 exact cell names")
            request["device_targets"] = [
                _cell({"lib": args.get("lib"), "cell": name, "view": args.get("view", "symbol")})
                for name in names
            ]
            if len(set(names)) != len(names):
                raise ValueError("Duplicate PDK cell name")
    elif operation == "session_ensure":
        from ..managed_workspace import DEFAULT_PDK, library_name

        request["pdk"] = args.get("pdk") or DEFAULT_PDK
        if "lib" in args:
            library_name(args["lib"])
    elif operation == "context":
        from .. import virtuoso_context
        if not isinstance(args.get("path"), str):
            raise ValueError("path must be a context path string")
        context = args.get("additionalContext") or {}
        if isinstance(context, str):
            context = json.loads(context) if context.strip() else {}
        if not isinstance(context, dict):
            raise ValueError("additionalContext must be an object")
        virtuoso_context.validate(args["path"], context)
        request["additionalContext"] = context
    elif operation in ("read_file", "grep_file"):
        from .. import virtuoso_context
        virtuoso_context.file_skill(operation[:-5], args)
    elif operation == "capture":
        sources = [key for key in ("window", "cellview", "imagePath") if key in args]
        if len(sources) != 1:
            raise ValueError("Supply exactly one of window, cellview or imagePath")
        if "window" in args and (type(args["window"]) is not int or not 1 <= args["window"] <= 100000):
            raise ValueError("window must be a Virtuoso window number")
        if "cellview" in args:
            request["cellview"] = _cell(args["cellview"])
        if "assistant" in args and ("imagePath" in args or not isinstance(args["assistant"], str)
                                    or not re.fullmatch(r"[A-Za-z][A-Za-z0-9 _-]{0,63}", args["assistant"])):
            raise ValueError("assistant must be an assistant title such as 'Layout Prototypes', with window or cellview")
        if "animate" in args and (args["animate"] not in ANIMATE_WIDGETS or "imagePath" in args or "assistant" in args):
            raise ValueError("animate must be 'prototypes' or 'results', with the schematic's window or cellview")
        if "name" in args and (not isinstance(args["name"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", args["name"])):
            raise ValueError("name must be 1-40 letters, digits, - or _")
        if "imagePath" in args:
            path = args["imagePath"]
            if (not isinstance(path, str) or not path.startswith("/") or not path.lower().endswith(".png")
                    or "\x00" in path or ".." in path.split("/")):
                raise ValueError("imagePath must be an absolute .png path on the Virtuoso host")
    elif operation == "animate":
        request["cellview"] = _cell(args.get("cellview"))
        if args.get("action", "status") not in ("start", "status", "save", "vary"):
            raise ValueError("action must be start, status, vary or save")
        request["action"] = args.get("action", "status")
        if request["action"] == "vary":
            # Without variants Layout Explorer's own matches are explored (rows 2, then 1, per match).
            request["variants"] = _variants(args["variants"]) if "variants" in args else []
            request["timeout_seconds"] = 300
        elif "variants" in args:
            raise ValueError("variants are only used with action vary")
        if request["action"] == "save":
            if type(args.get("prototype")) is not int or not 1 <= args["prototype"] <= MAX_PROTOTYPES:
                raise ValueError("save needs prototype, the 1-based number P1, P2, ... from virtuoso_capture animate")
            request["timeout_seconds"] = max(request["timeout_seconds"], 180)
            if "view" in args and (not isinstance(args["view"], str) or not re.fullmatch(r"layout_pulsic\d{1,4}", args["view"])):
                raise ValueError("view must be the chosen prototype's cache view from virtuoso_capture data.prototypes, e.g. layout_pulsic005")
        elif "prototype" in args or "view" in args or "expected_endpoint" in args:
            raise ValueError("prototype, view and expected_endpoint are only used with action save")
        layouts = args.get("maxLayouts", 4)
        if type(layouts) is not int or not 1 <= layouts <= 8:
            raise ValueError("maxLayouts must be an integer from 1 to 8")
        request["maxLayouts"] = layouts
        wait = args.get("waitSeconds", 0)
        if type(wait) is not int or not 0 <= wait <= 120:
            raise ValueError("waitSeconds must be an integer from 0 to 120")
        request["waitSeconds"] = wait
        request["timeout_seconds"] = max(request["timeout_seconds"], wait + 30)
    elif operation == "dialog":
        if args.get("action", "inspect") not in ("inspect", "press"):
            raise ValueError("action must be inspect or press")
        request["action"] = args.get("action", "inspect")
        if "expected_endpoint" in args or "save_job_id" in args:
            source = args.get("save_job_id")
            if ("expected_endpoint" not in args or not isinstance(source, str)
                    or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", source)):
                raise ValueError("Animate recovery requires the original save_job_id and expected_endpoint")
        if request["action"] == "press":
            if not isinstance(args.get("window"), str) or not re.fullmatch(r"0x[0-9a-fA-F]{1,10}", args["window"]):
                raise ValueError("press needs window, the X11 id (e.g. 0xc1ec91) that inspect reported")
            if not isinstance(args.get("button"), str) or not 0 < len(args["button"]) <= 40:
                raise ValueError("press needs button, one of the labels that inspect reported")
            if "save_job_id" in args and args["button"] != "Close":
                raise ValueError("Animate recovery may only press Close")
        elif {"window", "button"} & args.keys():
            raise ValueError("Dialog press arguments require action press")
        # The OCR model loads in the worker (about 10 s).
        request["timeout_seconds"] = max(request["timeout_seconds"], 90)
    elif operation == "draw":
        for key in ("lib", "cell"):
            if not isinstance(args.get(key), str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", args[key]):
                raise ValueError(f"{key} must be a library or cell name")
        if not isinstance(args.get("replace", False), bool):
            raise ValueError("replace must be true or false")
        if type(args.get("open_window", False)) is not bool:
            raise ValueError("open_window must be a boolean")
        request.update(schematic_draw.validate(args), replace=args.get("replace", False))
        request["timeout_seconds"] = max(request["timeout_seconds"], 120)
    elif operation == "maestro":
        if args.get("action") in {"run", "results", "status"}:
            request.pop("view", None)
            request.pop("pdk", None)
        request.update(_validate_maestro(args))
        # A run waits up to waitSeconds for Spectre, then reads every test x corner.
        request["timeout_seconds"] = max(request["timeout_seconds"], min(300, request.get("waitSeconds", 0) + 60), 120)
    elif operation == "write_file":
        from .. import virtuoso_vxl_pv
        request.update(virtuoso_vxl_pv.validate_write_file(args))
        request["timeout_seconds"] = max(request["timeout_seconds"], 60)
    elif operation == "shortcut":
        from .. import virtuoso_vxl_pv
        request.update(virtuoso_vxl_pv.validate_shortcut(args))
        request["timeout_seconds"] = max(request["timeout_seconds"], 60)
    elif operation == "schematic_patch":
        from .. import virtuoso_vxl_pv
        request.update(virtuoso_vxl_pv.validate_schematic_patch(args))
        request["timeout_seconds"] = max(request["timeout_seconds"], 120)
    elif operation == "vxl":
        from .. import virtuoso_vxl_pv
        if args.get("action") == "export_gds" and "export_gds" not in virtuoso_vxl_pv.VXL_ACTIONS:
            request.update(virtuoso_vxl_pv.validate_vxl({**args, "action": "check_binding"}))
            request["action"] = "export_gds"
        else:
            request.update(virtuoso_vxl_pv.validate_vxl(args))
        if {"source_revision", "expected_endpoint"} & args.keys():
            revision = args.get("source_revision")
            if (request["action"] != "promote_pulsic" or "expected_endpoint" not in args
                    or not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision)):
                raise ValueError("Checked promotion requires expected_endpoint and source_revision")
        request["timeout_seconds"] = max(request["timeout_seconds"], 180)
    elif operation == "pv":
        from .. import virtuoso_vxl_pv
        request.update(virtuoso_vxl_pv.validate_pv(args))
        request["timeout_seconds"] = max(request["timeout_seconds"], 240)
    elif operation == "gui_handoff":
        action = args.get("action", "handoff")
        if action not in {"handoff", "preflight", "resolve", "resume"}:
            raise ValueError("gui_handoff action must be handoff, preflight, resolve or resume")
        request["action"] = action
        for key in ("lib", "cell", "view"):
            if key in args and (not isinstance(args[key], str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", args[key])):
                raise ValueError(f"{key} must be a valid library, cell or view name")
        if not request.get("lib") or not request.get("cell"):
            raise ValueError("gui_handoff requires lib and cell")
        if "workspace" in args and (not isinstance(args["workspace"], str) or not args["workspace"].startswith("/")):
            raise ValueError("workspace must be an absolute POSIX path")
        if action in {"resolve", "resume"}:
            if not isinstance(args.get("prompt_id"), str) or not re.fullmatch(r"prm_[0-9a-f]{24}", args["prompt_id"]):
                raise ValueError("resolve requires a valid prompt_id")
            if args.get("decision") not in {"save_and_continue", "create_side_by_side_draft", "abort"}:
                raise ValueError("resolve requires save_and_continue, create_side_by_side_draft or abort")
        if "side_by_side_path" in args and (not isinstance(args["side_by_side_path"], str)
                                              or not args["side_by_side_path"].startswith("/")):
            raise ValueError("side_by_side_path must be an absolute POSIX path")
        request["timeout_seconds"] = max(request["timeout_seconds"], 120)
    elif operation == "close":
        request["unsaved"] = args.get("unsaved", "refuse")
        if request["unsaved"] not in ("refuse", "save", "discard"):
            raise ValueError("unsaved must be refuse, save or discard")
        for key in ("lib", "cell"):
            if key in args and (not isinstance(args[key], str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", args[key])):
                raise ValueError(f"{key} must be a library or cell name")
        # Each Save Changes box is read by OCR before it is answered.
        request["timeout_seconds"] = max(request["timeout_seconds"], 180)
    elif operation in ("skill", "interpret"):
        field = "script" if operation == "skill" else "code"
        script = args.get(field)
        if not isinstance(script, str) or not script.strip() or len(script.encode()) > 100_000:
            raise ValueError(f"{field} must be nonempty and at most 100000 bytes")
        if not script.isascii() or "\x00" in script:
            raise ValueError("raw SKILL transport requires ASCII source without NUL")
        reason = interactive_call(script)
        if reason:
            raise ValueError(f"Not sent: {reason}")
        if operation == "skill":
            request["expected_cell"] = _cell(args.get("expected_cell"))
            if type(args.get("require_current", True)) is not bool:
                raise ValueError("require_current must be a boolean")
            request["require_current"] = args.get("require_current", True)
        pid = args.get("expected_virtuoso_pid")
        if pid is not None and (type(pid) is not int or pid <= 0):
            raise ValueError("expected_virtuoso_pid must be positive")
    else:
        if ("request_handle" in args) == ("maestro_run_id" in args):
            raise ValueError(f"Supply exactly one of request_handle or maestro_run_id. {_RECEIPT_HANDLE_HINT} "
                             "For an attached Maestro manifest, pass maestro_run_id and its absolute local_root.")
        if "request_handle" in args:
            handle = args["request_handle"]
            if not isinstance(handle, dict) or set(handle) != {"request_id", "daemon_instance", "virtuoso_pid"}:
                raise ValueError(f"Invalid request_handle fields. {_RECEIPT_HANDLE_HINT}")
            if any(not isinstance(handle[k], str) or not re.fullmatch(r"[0-9a-f]{32}", handle[k]) for k in ("request_id", "daemon_instance")) or type(handle["virtuoso_pid"]) is not int or handle["virtuoso_pid"] <= 0:
                raise ValueError(f"Invalid request_handle identity. {_RECEIPT_HANDLE_HINT}")
        else:
            if not isinstance(args["maestro_run_id"], str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]{2,63}", args["maestro_run_id"]):
                raise ValueError("Invalid maestro_run_id. Copy the attached Maestro job's manifest directory name.")
            root = args.get("local_root")
            if not isinstance(root, str) or not Path(root).is_absolute():
                raise ValueError("Pass the original absolute local_root containing <maestro_run_id>/manifest.json.")
            remote_root = args.get("remote_root")
            if remote_root is not None and (not isinstance(remote_root, str) or not remote_root.startswith("/") or "\x00" in remote_root):
                raise ValueError("remote_root must be the existing Maestro absolute work root")
    return request


def session_skill(code: str) -> str:
    """ViraStack-style interpreter call: same wrapper result as guarded_skill, no cell precondition."""
    program = _quote("(progn " + code + "\n)")
    return f'list("executed" evalstring({program}))'


_RUN_CALL = re.compile(r"(?<![\w?])(maeRunSimulation|maeRunTest|axlRunSimulation|axlRunAllTests)\s*\(")


# A schematic saved after its last check: the file is newer than its extraction stamp.
_STALE_SCHEMATIC = ('procedure(_esStale(esC) let((esF esX) esF=ddGetObj(esC~>libName esC~>cellName esC~>viewName "sch.oa") '
                    'esX=dbGet(esC "lastSchematicExtraction") '
                    'esF && (!esX || fileTimeModified(esF~>readPath) > stringToTime(esX) + 1))) ')


def saved_views_first(code: str, skill: str) -> str:
    """Refuse a Maestro/ADE run while a schematic, symbol or config is unsaved,
    or a schematic was saved without a check after its last edit.

    With unsaved views ADE opens the modal "ADE XL Update and Run" dialog
    (adexl.test checkForUnsavedViewsUponRun), which holds the CIW until a
    person answers it. Turning that check off would simulate the stale saved
    version instead, so the run waits for a save.
    """
    if not _RUN_CALL.search(code):
        return skill
    return ('progn(' + _STALE_SCHEMATIC + 'let((esDirty) esDirty=setof(esC dbGetOpenCellViews() member(esC~>cellViewType list("schematic" "schematicSymbol" "config")) '
            '&& (esC~>modifiedButNotSaved || (esC~>cellViewType=="schematic" && _esStale(esC)))) '
            'if(esDirty then list("precondition_failed" sprintf(nil "Not run: schCheck and dbSave these views first, '
            'otherwise ADE opens the modal Update and Run dialog that blocks the CIW: %L" '
            'mapcar(lambda((esC) list(esC~>libName esC~>cellName esC~>viewName)) esDirty))) '
            'else ' + skill + ')))')


_CLOSE_CALL = re.compile(r"\b(hiCloseWindow|deClose|hiCloseAllWindows)\s*\(")


def unsaved_windows_kept(code: str, skill: str) -> str:
    """Refuse to close windows while a window shows unsaved edits.

    Closing such a window opens the modal "Save Changes" box, which holds the
    CIW until a person answers it (seen live while redrawing a schematic).
    """
    if not _CLOSE_CALL.search(code):
        return skill
    return ('let((esDirty) esDirty=setof(esW hiGetWindowList() esW~>cellView && esW~>cellView~>modifiedButNotSaved) '
            'if(esDirty then list("precondition_failed" sprintf(nil "Not run: these windows show unsaved edits and closing '
            'them opens the modal Save Changes box that blocks the CIW; close windows with virtuoso_close (unsaved save '
            'or discard) instead: %L" mapcar(lambda((esW) list(esW~>windowNum '
            'esW~>cellView~>libName esW~>cellView~>cellName esW~>cellView~>viewName)) esDirty))) '
            'else ' + skill + '))')


def query_skill(query: str, cell: dict | None = None, *, device_targets=()) -> str:
    """Fixed queries over DD metadata and read-only saved OA views."""
    if query == "version":
        return 'list("ok" getVersion(t))'
    if query == "libraries":
        # Same expression as bridge library.management.library_list_skill().
        return 'list("ok" mapcar(lambda((vbLib) vbLib~>name) ddGetLibList()))'
    if query == "open_cellviews":
        return ('list("ok" mapcar(lambda((cv) list(cv~>libName cv~>cellName cv~>viewName '
                'cv~>mode cv~>modifiedButNotSaved)) dbGetOpenCellViews()))')
    if query == "dbIsIdModified":
        target = _cell(cell)
        return (f'let((cv) cv=dbFindOpenCellViewByName({_quote(target["lib"])} '
                f'{_quote(target["cell"])} {_quote(target["view"])}) '
                'list("ok" when(cv dbIsIdModified(cv))))')
    from ..virtuoso_context import saved_cell_skill

    if query == "inspect_pdk_devices":
        rows = " ".join(saved_cell_skill(cell, cdf=True) for cell in device_targets)
        return f'list("ok" list({rows}))'
    body = saved_cell_skill(_cell(cell), cdf=query == "inspect_cell", current=query == "cell_summary")
    return f'list("ok" {body})'


def guarded_skill(script: str, cell: dict, require_current: bool = True) -> str:
    """Recheck the exact target inside the same CIW evaluation as the script.

    This is a precondition, not a sandbox: user SKILL can address other objects.
    Wrapping the source as a string prevents it from escaping the guard syntax.
    """
    names = " ".join(_quote(cell[k]) for k in ("lib", "cell", "view"))
    current = (
        f'esCv && esCv~>libName == {_quote(cell["lib"])} && esCv~>cellName == {_quote(cell["cell"])} && esCv~>viewName == {_quote(cell["view"])}'
        if require_current else "t"
    )
    quoted_program = _quote("(progn " + script + "\n)")
    return (
        f'let((esCv) esCv = geGetEditCellView() if(ddGetObj({names}) && ({current}) '
        f'then list("executed" evalstring({quoted_program})) '
        'else list("precondition_failed" "Exact cell is missing or the current GUI cell changed")))'
    )


def _parse_output(output: str) -> list:
    try:
        from virtuoso_bridge.virtuoso.skill_output import is_single_complete_skill_list, parse_sexpr
    except ModuleNotFoundError:
        from ..maestro_stage import (
            _fallback_is_single_complete_skill_list as is_single_complete_skill_list,
            _fallback_parse_sexpr as parse_sexpr,
        )
    if not is_single_complete_skill_list(output.strip()):
        raise ValueError("Bridge returned no single structured SKILL result")
    record = parse_sexpr(output.strip())
    if not isinstance(record, list) or not record:
        raise ValueError("Malformed structured SKILL result")
    return record


def parse_query(query: str, record: list, expected_cell: dict | None = None, *, device_targets=()) -> dict:
    if not record or record[0] != "ok":
        raise ValueError("Read-only query did not return an ok record")
    if query == "version":
        if len(record) != 2 or not isinstance(record[1], str) or not record[1]:
            raise ValueError("Malformed version result")
        return {"version": record[1]}
    if query == "libraries":
        if len(record) != 2 or (record[1] is not None and
                              (not isinstance(record[1], list) or any(not isinstance(x, str) for x in record[1]))):
            raise ValueError("Malformed library list")
        return {"libraries": record[1] or []}
    if query == "open_cellviews":
        rows = record[1] if len(record) == 2 else None
        if rows is None:
            return {"open_cellviews": []}
        if not isinstance(rows, list) or any(not isinstance(row, list) or len(row) != 5 for row in rows):
            raise ValueError("Malformed open cellview list")
        return {"open_cellviews": [dict(zip(("lib", "cell", "view", "mode", "modified"), row)) for row in rows]}
    if query == "dbIsIdModified":
        if len(record) != 2 or record[1] not in (True, None):
            raise ValueError("Malformed dbIsIdModified result")
        return {"cell": expected_cell, "modified": record[1] is True}
    from ..virtuoso_context import parse_saved_cell

    if query == "inspect_pdk_devices":
        if len(record) != 2 or not isinstance(record[1], list) or len(record[1]) != len(device_targets):
            raise ValueError("Malformed PDK device results")
        return {"devices": [parse_saved_cell(row, target) for row, target in zip(record[1], device_targets)]}
    if len(record) == 2:
        return parse_saved_cell(record[1], expected_cell)
    # Retain support for previously archived current-window summaries.
    if query != "cell_summary":
        raise ValueError("Malformed saved cell result")
    target = [expected_cell[k] for k in ("lib", "cell", "view")]
    if len(record) != 5 or record[1] != target or (record[2] is not None and record[2] is not True):
        raise ValueError("Malformed or mismatched exact cell identity")
    active = record[3]
    if active is not None and (not isinstance(active, list) or len(active) != 3 or any(not isinstance(x, str) for x in active)):
        raise ValueError("Malformed current cell identity")
    counts = record[4]
    # Bridge parse_sexpr preserves numeric atoms as strings.
    if isinstance(counts, list):
        counts = [int(x) if isinstance(x, str) and re.fullmatch(r"[0-9]+", x) else x for x in counts]
    if counts is not None and (active != target or not isinstance(counts, list) or len(counts) != 3 or any(type(x) is not int or x < 0 for x in counts)):
        raise ValueError("Malformed current cell counts")
    return {"cell": expected_cell, "exists": record[2] is True,
            "current_cell": dict(zip(("lib", "cell", "view"), active)) if active else None,
            "current_matches": active == target,
            "counts": dict(zip(("instances", "nets", "terminals"), counts)) if counts is not None else None,
            "scope": "dd identity; counts only when this exact cell is already current"}


class _PinnedTunnel:
    """Read-only view of an existing SSHClient, deliberately without discovery.

    VirtuosoClient's public constructor accepts a tunnel object. Its current
    duck-typed identity/GUI fields are isolated here so bridge upgrades have one
    small compatibility boundary. It cannot warm, replace or stop the tunnel.
    """
    _discover_instances = False

    def __init__(self, tunnel):
        self._source = tunnel
        self.instance_record = tunnel.instance_record
        self._legacy_fallback = not bool(self.instance_record)
        self._profile = getattr(tunnel, "_profile", None)
        self._ssh_runner = tunnel.ssh_runner
        self.gui_host = tunnel.gui_host
        self.daemon_host = tunnel.daemon_host
        self._remote_user = getattr(tunnel, "_remote_user", None)

    @property
    def gui_runner(self):
        return self._source.gui_runner

    # Screenshot and download only copy files back from the host (virtuoso_capture).
    @property
    def ssh_runner(self):
        return self._source.ssh_runner

    def download_file(self, remote_path, local_path, timeout=None, recursive=False):
        return self._source.download_file(remote_path, local_path, timeout=timeout, recursive=recursive)

    def close(self):
        self._source.close()  # closes only this worker's SSH runner, not saved tunnel


def runner_for_client(client, settings=None):
    """Return `client`/`tunnel` SSH runner when present, else a local runner."""
    from ..host_target import runner_for_client as _runner_for_client

    return _runner_for_client(client, settings=settings)


def _load_environment(profile: str | None) -> str | None:
    try:
        from virtuoso_bridge.env import load_vb_env
        from virtuoso_bridge.profile import resolve_profile
    except ModuleNotFoundError as exc:
        if is_missing_virtuoso_bridge(exc):
            raise NotConfigured(VIRTUOSO_BRIDGE_INSTALL_HINT) from exc
        raise
    load_vb_env()
    profile = resolve_profile(profile)
    # Only this child process is affected; the saved bridge configuration is unchanged.
    suffix = "_" + profile if profile else ""
    has_remote_host = bool(os.environ.get("VB_REMOTE_HOST" + suffix) or (not suffix and os.environ.get("VB_REMOTE_HOST")))
    local_mode = os.environ.get("EDASTACK_DEPLOYMENT_MODE", "").strip().lower() == "local"
    local_profile = local_mode or (bool(suffix) and bool(os.environ.get("VB_VIRTUOSO_MODE" + suffix)) and not has_remote_host)
    if not local_profile:
        os.environ["VB_SSH_CMD"] = "/usr/bin/ssh"
        os.environ["VB_SCP_CMD"] = "/usr/bin/scp"
        os.environ["VB_SSH_BACKEND" + suffix] = "openssh"
    os.environ["VB_ALLOW_UNAUTHENTICATED_DAEMON"] = "0"
    return profile

def _recoverable_unguarded(client, skill: str, timeout: float):
    """Relaxed policy: the guard could not decide, and no dialog was seen.

    Skip only the dialog preflight. The request still uses the daemon's
    recoverable request protocol (receipt-backed, never replayed) bound to the
    PID that enable_guard(protect_inflight=True) verified and kept as target.
    This is the one private bridge entry point used; keep it isolated here.
    """
    return client.requests._execute(skill, time.monotonic() + timeout)


# Mistakes a live model made repeatedly while drawing a schematic, with the fix.
SKILL_HINTS = (
    (re.compile(r"Variable is protected and cannot be assigned to - t\b"),
     "t is SKILL's true constant; rename the loop or let variable (for example tn)."),
    (re.compile(r"not a function - (if|when|unless|cond|let|foreach|list|car)\b"),
     "C-style SKILL needs name(args) with no space before '('. A Lisp form such as (if a b c) nested inside a C-style "
     "call is read as data; write if(a then b else c), when(a b), and so on."),
    (re.compile(r"not a function - \w+ \("),
     "A space or an extra '(' before the call made SKILL read the call as a list; write name(args)."),
    (re.compile(r"unbound variable - window\b"),
     "window:N is only the printed form of a window; use window(N) or hiGetCurrentWindow()."),
    (re.compile(r"unbound variable - (list|car|cdr|length|nth)\b"),
     "A function name was used as a variable, usually from '(name ...' or 'name (...)' spacing; write name(args)."),
    (re.compile(r"let: (too few arguments|illegal binding form)"),
     "let's first argument is one list of bindings, so a binding with a value needs its own parentheses: "
     "let(((a 1) (cv nil)) body) or let((a cv) a=1 body). let((a 1)) body) closes that list too early."),
)


# Calls that wait for someone to click or pick on the VM screen. Sent through the
# bridge they hold the SKILL channel, and every later request, until a person answers.
_ENTER_CALL = re.compile(r"(?<![\w?])\(?\s*(enter(?:Arc|Box|Circle|Donut|Ellipse|Line|MultiRep|Path|Point|Points|"
                         r"Polygon|ScreenBox|Segment)|sleep)\s*\(")


def _call_args(script: str, name: str):
    """Top-level arguments of each C-style call name(...), ignoring strings."""
    for match in re.finditer(r"(?<![\w?])" + name + r"\(", script):
        args, token, depth, quoted, i = [], "", 0, False, match.end()
        while i < len(script):
            ch = script[i]
            if quoted:
                token += ch
                if ch == "\\":
                    token += script[i + 1:i + 2]
                    i += 1
                elif ch == '"':
                    quoted = False
            elif ch == '"':
                quoted, token = True, token + ch
            elif ch == "(":
                depth, token = depth + 1, token + ch
            elif ch == ")":
                if depth == 0:
                    break
                depth, token = depth - 1, token + ch
            elif ch.isspace() and depth == 0:
                if token:
                    args.append(token)
                token = ""
            else:
                token += ch
            i += 1
        yield args + ([token] if token else [])


def interactive_call(script: str) -> str | None:
    """Why the script would wait for user input on the VM screen, or None."""
    match = _ENTER_CALL.search(script)
    if match:
        if match.group(1) == "sleep":
            return "sleep() blocks the CIW; wait between tool calls instead (virtuoso_animate has waitSeconds)."
        return f"{match.group(1)}() waits for a click on the VM screen; pass explicit coordinates to a non-interactive function."
    if any(len(args) < 2 for args in _call_args(script, "hiZoomIn")):
        return ("hiZoomIn without a box waits for the user to draw one; call hiZoomIn(window list(lowerLeft upperRight)), "
                "for example with the cellview bBox, or capture the window with virtuoso_capture, which fits it.")
    for args in _call_args(script, "hiWindowSaveImage"):
        target = args[args.index("?target") + 1] if "?target" in args[:-1] else None
        if target in (None, "nil"):
            return ("hiWindowSaveImage without ?target waits for the user to pick a window; "
                    "use virtuoso_capture, or pass ?target window(N).")
    return None


def skill_hint(errors) -> str | None:
    text = " ".join(map(str, errors))
    return next((hint for pattern, hint in SKILL_HINTS if pattern.search(text)), None)


