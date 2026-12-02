"""Official MCP SDK clients with namespaces, capability filters and no automatic replay."""
import asyncio
from concurrent.futures import Future, wait
from contextlib import AsyncExitStack
from contextvars import ContextVar
from datetime import timedelta
from fnmatch import fnmatchcase
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Literal
import uuid

import httpx
from jsonschema import Draft202012Validator, ValidationError
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .contracts import Observation, ToolDefinition
from .state import digest


class MCPConnectionConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    transport: Literal["stdio", "streamable_http"]
    command: list[str] = Field(default_factory=list)
    cwd: str | None = None
    env_allowlist: list[str] = Field(default_factory=lambda: ["PATH", "LANG", "LC_ALL"])
    env: dict[str, str] = Field(default_factory=dict)
    url: str | None = None
    header_env: dict[str, str] = Field(default_factory=dict)
    allowed_tools: list[str] = Field(default_factory=lambda: ["*"])
    denied_tools: list[str] = Field(default_factory=list)
    required_permissions: list[str] = Field(default_factory=list)
    read_only: bool = False
    # Route CIW-using tools through the Virtuoso adapter's lock, pending check and SKILL guards.
    virtuoso_gate: bool = False
    connect_timeout_seconds: float = Field(default=15, gt=0, le=120)
    call_timeout_seconds: float = Field(default=60, gt=0, le=86400)
    max_result_bytes: int = Field(default=1048576, ge=128, le=16777216)

    @model_validator(mode="after")
    def valid_transport(self):
        if self.transport == "stdio" and (not self.command or self.url):
            raise ValueError("stdio requires command and no URL")
        if self.transport == "streamable_http" and (not self.url or self.command):
            raise ValueError("streamable_http requires URL and no command")
        if self.url and not self.url.startswith(("http://", "https://")):
            raise ValueError("MCP URL must be http:// or https://")
        for key in [*self.env_allowlist, *self.env, *self.header_env.values()]:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                raise ValueError("Invalid environment variable reference")
        return self


_request_tracking = ContextVar("edastack_mcp_request", default=None)
_LOCAL_WAVEFORM_META = "virtuoso-bridge/localWaveformOnly"


class _CancellableSession(ClientSession):
    """A narrow MCP 1.x compatibility seam for request-ID cancellation.

    The SDK exposes send_notification but not the ID allocated by call_tool.
    Tracking its monotonic ID immediately before super().send_request has no
    intervening await. Transport/serialization remain the official SDK's job.
    Tests cover this seam; recheck it when upgrading to MCP SDK 2.x.
    """
    async def send_request(self, request, *args, **kwargs):
        tracking = _request_tracking.get()
        if tracking is not None and isinstance(request.root, types.CallToolRequest):
            with tracking["lock"]:
                if tracking.get("cancelled_before_send"):
                    raise asyncio.CancelledError
                tracking["request_id"] = self._request_id
                tracking["submitted"] = True
        return await super().send_request(request, *args, **kwargs)


class MCPConnection:
    """A dedicated event-loop thread owns each session's async context managers."""
    def __init__(self, config):
        self.config = MCPConnectionConfig.model_validate(config)
        self.generation = uuid.uuid4().hex
        self.config_hash = digest(self.config.model_dump())
        self.ready = Future()
        self._loop = asyncio.new_event_loop()
        self._stop_event = None
        self._session = None
        self._thread = threading.Thread(target=self._thread_main, name="mcp-" + self.config.id, daemon=True)
        self._condition = threading.Condition()
        self._active_calls = 0
        self._retired = False
        self.state = "connecting"
        self.error = None
        self.server_info = {}
        self.remote_tools = []
        self._thread.start()
        try:
            self.ready.result(timeout=self.config.connect_timeout_seconds + 2)
        except BaseException:
            self.close(wait=True)
            raise

    def _thread_main(self):
        try:
            self._loop.run_until_complete(self._serve())
        except BaseException as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            if not self.ready.done():
                self.ready.set_exception(RuntimeError("MCP connection failed: " + self.error))
        finally:
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()
            if pending:
                self._loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            self._loop.close()
            with self._condition:
                self.state = "closed"
                self._condition.notify_all()

    async def _serve(self):
        self._stop_event = asyncio.Event()
        async with AsyncExitStack() as stack:
            async with asyncio.timeout(self.config.connect_timeout_seconds):
                if self.config.transport == "stdio":
                    cwd = str(Path(self.config.cwd).expanduser().resolve()) if self.config.cwd else None
                    env = {key: os.environ[key] for key in self.config.env_allowlist if key in os.environ}
                    env.update(self.config.env)
                    command = [part.replace("{python}", sys.executable) for part in self.config.command]
                    # SDK stdio adds a small inherited default environment. A
                    # trusted isolated wrapper filters it before exec. Values go
                    # through env, never through argv (which may be observable).
                    wrapper = ("import json,os,sys; keys=json.loads(sys.argv[1]); "
                               "os.execvpe(sys.argv[2],sys.argv[2:],"
                               "{key:os.environ[key] for key in keys if key in os.environ})")
                    parameters = StdioServerParameters(command=sys.executable,
                        args=["-I", "-S", "-c", wrapper, json.dumps(list(env)), *command], env=env, cwd=cwd)
                    errlog = stack.enter_context(open(os.devnull, "w"))
                    read, write = await stack.enter_async_context(stdio_client(parameters, errlog=errlog))
                else:
                    headers = {}
                    for header, variable in self.config.header_env.items():
                        value = os.environ.get(variable)
                        if not value:
                            raise ValueError("Missing HTTP credential environment reference: " + variable)
                        headers[header] = value
                    http = await stack.enter_async_context(httpx.AsyncClient(headers=headers,
                        timeout=httpx.Timeout(self.config.call_timeout_seconds + 2, connect=self.config.connect_timeout_seconds)))
                    read, write, _ = await stack.enter_async_context(streamable_http_client(self.config.url, http_client=http))
                self._session = await stack.enter_async_context(_CancellableSession(read, write,
                    read_timeout_seconds=timedelta(seconds=self.config.call_timeout_seconds + 1)))
                initialized = await self._session.initialize()
                self.server_info = initialized.serverInfo.model_dump(mode="json")
                self.remote_tools = await self._list_tools()
            self.state = "connected"
            self.ready.set_result(True)
            await self._stop_event.wait()

    async def _list_tools(self):
        tools, cursor, seen = [], None, set()
        for _ in range(100):
            response = await self._session.list_tools(cursor=cursor)
            for tool in response.tools:
                if tool.name in seen:
                    raise ValueError("MCP server listed duplicate tool: " + tool.name)
                seen.add(tool.name)
                Draft202012Validator.check_schema(tool.inputSchema)
                tools.append(tool)
                if len(tools) > 5000:
                    raise ValueError("MCP discovery exceeded tool-count bound")
            cursor = response.nextCursor
            if not cursor:
                return tools
        raise ValueError("MCP discovery exceeded pagination bound")

    def acquire(self):
        with self._condition:
            if self._retired or self.state != "connected":
                raise RuntimeError("MCP connection is not accepting calls")
            self._active_calls += 1
        released = False
        def release():
            nonlocal released
            with self._condition:
                if released:
                    return
                released = True
                self._active_calls -= 1
                should_close = self._retired and not self._active_calls
            if should_close:
                self._signal_stop()
        return release

    def _signal_stop(self):
        try:
            if self._stop_event and not self._loop.is_closed():
                self._loop.call_soon_threadsafe(self._stop_event.set)
        except RuntimeError:
            pass

    def close(self, wait=False, timeout=10):
        with self._condition:
            self._retired = True
            if self.state != "closed":
                self.state = "draining"
            should_close = not self._active_calls
        if should_close:
            self._signal_stop()
        if wait and threading.current_thread() is not self._thread:
            self._thread.join(timeout=timeout)
        return not self._thread.is_alive()

    def visible(self, tool):
        return (any(fnmatchcase(tool.name, mask) for mask in self.config.allowed_tools)
            and not any(fnmatchcase(tool.name, mask) for mask in self.config.denied_tools)
            and (not self.config.read_only or (tool.annotations and tool.annotations.readOnlyHint)))

    def _gated(self, remote):
        if not self.config.virtuoso_gate:
            return lambda args, ctx: self.call(remote, args, ctx)
        from . import virtuoso_adapter
        supports_local_waveform = (remote.meta or {}).get(_LOCAL_WAVEFORM_META) is True
        packaged_bridge = virtuoso_adapter._MCP_PREFLIGHT_ENV in self.config.env

        def gated(args, ctx):
            def read_local(checked):
                return self.call(remote, checked, ctx, meta={_LOCAL_WAVEFORM_META: True})

            def attached(checked):
                submission = virtuoso_adapter._mcp_submission.get() if packaged_bridge else None
                meta = {virtuoso_adapter._MCP_SUBMISSION_META: submission} if submission else None
                return self.call(remote, checked, ctx, meta=meta)

            return virtuoso_adapter.bridge_mcp_call(
                ctx, remote.name, args, attached,
                managed_call=lambda checked, binding: self._call_managed(remote, checked, ctx, binding),
                local_waveform=read_local if supports_local_waveform else None, packaged_bridge=packaged_bridge)

        return gated

    def _call_managed(self, remote, args, ctx, binding):
        from .virtuoso_adapter import _write
        if self.config.transport != "stdio":
            return Observation(execution_status="not_run", evidence_level="administrative",
                               summary="Managed Virtuoso requires a dedicated stdio bridge")
        ref = binding["_instance"]["ref"]
        path = ctx.work_dir / ("mcp-binding-" + uuid.uuid4().hex[:8] + ".json")
        _write(path, binding["_instance"])
        config = self.config.model_dump()
        config["env"] = {**config["env"], "VB_BOUND_INSTANCE": str(path),
                         "VB_BOUND_PENDING_PATH": binding["_pending_path"],
                         "VB_BOUND_LEASE": json.dumps(binding["_lease"])}
        config["call_timeout_seconds"] = min(config["call_timeout_seconds"], binding["timeout_seconds"])
        config["virtuoso_gate"] = False
        try:
            connection = MCPConnection(config)
        except RuntimeError as exc:
            return Observation(execution_status="not_run", evidence_level="administrative",
                               summary="Bound stdio connection could not be initialized", errors=[str(exc)])
        try:
            selected = next((tool for tool in connection.remote_tools if tool.name == remote.name), None)
            if selected is None or selected.inputSchema != remote.inputSchema:
                return Observation(execution_status="not_run", evidence_level="administrative",
                                   summary="Bound bridge tool schema changed")
            result = connection.call(selected, args, ctx)
            return result.model_copy(update={"data": {**result.data, "instance": ref,
                                             "daemon_uuid": binding["_instance"]["daemon_uuid"]}})
        finally:
            connection.close(wait=True)

    def definitions(self):
        definitions = []
        for remote in self.remote_tools:
            if not self.visible(remote):
                continue
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", remote.name):
                raise ValueError("MCP tool name cannot be safely namespaced: " + remote.name)
            read_only = bool(remote.annotations and remote.annotations.readOnlyHint)
            destructive = remote.annotations.destructiveHint if remote.annotations else None
            open_world = remote.annotations.openWorldHint if remote.annotations else None
            definitions.append(ToolDefinition("mcp_" + self.config.id + "__" + remote.name,
                remote.description or remote.name, remote.inputSchema,
                self._gated(remote),
                "read" if read_only else "run", self.config.call_timeout_seconds,
                owner="mcp:" + self.config.id, version=self.server_info.get("version"),
                generation=self.generation, config_hash=self.config_hash,
                permissions=tuple(self.config.required_permissions), replay_safe=False, acquire=self.acquire,
                destructive_hint=destructive if destructive is not None else not read_only,
                open_world_hint=open_world if open_world is not None else True))
        return definitions

    async def _call(self, remote, arguments, context, tracking, meta=None):
        token = _request_tracking.set(tracking)
        try:
            async def progress(progress, total, message):
                context.emit("mcp_progress", {"progress": progress, "total": total, "message": message})
            return await self._session.call_tool(remote.name, arguments, progress_callback=progress, meta=meta)
        finally:
            _request_tracking.reset(token)

    async def _cancel(self, tracking, reason):
        if "request_id" in tracking:
            notification = types.CancelledNotification(params=types.CancelledNotificationParams(
                requestId=tracking["request_id"], reason=reason))
            await self._session.send_notification(types.ClientNotification(notification))

    def call(self, remote, arguments, context, *, meta=None):
        if not self.visible(remote):
            raise PermissionError("MCP tool denied by connection policy")
        try:
            Draft202012Validator(remote.inputSchema).validate(arguments)
        except ValidationError as exc:
            return Observation(execution_status="not_run", summary="MCP arguments rejected before dispatch",
                               errors=[exc.message[:400]], data={"request_sent": False, "request_submitted": False},
                               evidence_level="administrative")
        if context.cancelled():
            return Observation(execution_status="cancelled", summary="Cancelled before MCP request")
        tracking = {"submitted": False, "lock": threading.Lock()}
        future = asyncio.run_coroutine_threadsafe(self._call(remote, arguments, context, tracking, meta), self._loop)
        deadline = time.monotonic() + self.config.call_timeout_seconds
        try:
            while True:
                if future.done():
                    return self._observation(future.result())
                if context.cancelled():
                    reason = "cancelled"
                    break
                if time.monotonic() >= deadline:
                    reason = "timeout"
                    break
                wait((future,), timeout=min(.05, max(.001, deadline - time.monotonic())))
            if future.done() and not future.cancelled():
                return self._observation(future.result())
            with tracking["lock"]:
                submitted = tracking["submitted"]
                if not submitted:
                    tracking["cancelled_before_send"] = True
            sent_cancel = False
            if submitted:
                try:
                    cancel = asyncio.run_coroutine_threadsafe(self._cancel(tracking, reason), self._loop)
                    cancel.result(timeout=.5)
                    sent_cancel = "request_id" in tracking
                except Exception:
                    pass
            if not future.cancel():
                return self._observation(future.result())
            summary = (f"External MCP {reason}; remote effects require reconciliation" if submitted
                       else f"External MCP {reason} before the request was sent")
            return Observation(execution_status="unknown" if submitted else "cancelled", summary=summary,
                data={"mcp_connection": self.config.id, "request_submitted": submitted,
                      "cancel_notification_sent": sent_cancel, "cancellation_requested": reason == "cancelled",
                      "remote_completion_unknown": submitted, "replay_safe": False}, evidence_level="administrative")
        except Exception as exc:
            return Observation(execution_status="unknown" if tracking["submitted"] else "failed",
                summary="External MCP call failed; no automatic retry", errors=[f"{type(exc).__name__}: {exc}"],
                data={"mcp_connection": self.config.id, "request_submitted": tracking["submitted"],
                      "remote_completion_unknown": tracking["submitted"], "replay_safe": False}, evidence_level="administrative")

    def _observation(self, response):
        raw = response.model_dump(mode="json", by_alias=True, exclude_none=True)
        encoded = json.dumps(raw, ensure_ascii=False).encode()
        if len(encoded) > self.config.max_result_bytes:
            completion_unknown = True
            data = {"result_bytes": len(encoded), "result_sha256": hashlib.sha256(encoded).hexdigest(), "replay_safe": False}
            rejected = False
            if self.config.virtuoso_gate:
                from .virtuoso_adapter import (_bounded_mcp_reply, _mcp_bridge_evidence,
                                               _mcp_maestro_history_completed, _mcp_request_evidence)
                proof = _bounded_mcp_reply(raw)
                data["mcp_reply_evidence"] = proof
                payload = proof.get("structuredContent") or {}
                metadata, unresolved = _mcp_request_evidence(payload)
                bridge = _mcp_bridge_evidence(proof)
                rejected = response.isError and (metadata.get("request_sent") is False
                                                  or bridge.get("request_sent") is False)
                completion_unknown = not rejected and (
                    "structuredContent" not in proof or unresolved
                    or (response.isError and metadata.get("request_state") != "completed"))
                rejected = rejected and not _mcp_maestro_history_completed(payload, bridge)
            summary = ("MCP result exceeds retention limit; reconcile remote state" if completion_unknown
                       else "MCP call finished; result exceeds retention limit")
            if rejected:
                data["request_sent"] = False
            return Observation(execution_status="not_run" if rejected else "unknown", summary=summary,
                data={**data, "remote_completion_unknown": completion_unknown}, evidence_level="administrative")
        payload = response.structuredContent
        if self.config.virtuoso_gate:
            from .virtuoso_adapter import _mcp_payload
            payload = _mcp_payload(raw)
        elif payload is None:
            for content in response.content:
                if content.type == "text":
                    try:
                        candidate = json.loads(content.text)
                        if isinstance(candidate, dict):
                            payload = candidate
                            break
                    except ValueError:
                        pass
        domain = payload if isinstance(payload, dict) else {}
        if isinstance(domain.get("observation"), dict):
            domain = domain["observation"]
        errors = domain.get("errors", [])
        errors = [str(value) for value in errors] if isinstance(errors, list) else [str(errors)] if errors else []
        verification = domain.get("verification_status", "failed" if errors else "not_evaluated")
        if verification not in {"passed", "failed", "not_evaluated", "partial"}:
            verification = "not_evaluated"
        execution = "failed" if response.isError else domain.get("execution_status", "succeeded")
        bridge_connection = self.config.virtuoso_gate or "VB_BOUND_INSTANCE" in self.config.env
        metadata = domain.get("request_metadata") or domain.get("metadata")
        bridge = {}
        reply_evidence = {}
        simulation_completed = False
        if self.config.virtuoso_gate:
            from .virtuoso_adapter import _bounded_mcp_reply, _mcp_bridge_evidence, _mcp_maestro_history_completed
            bridge = _mcp_bridge_evidence(raw)
            simulation_completed = _mcp_maestro_history_completed(payload or {}, bridge)
            if response.structuredContent is None and isinstance(payload, dict):
                reply_evidence = {"mcp_reply_evidence": _bounded_mcp_reply({**raw, "structuredContent": payload})}
        if (response.isError and bridge_connection and not simulation_completed and isinstance(metadata, dict)
                and metadata.get("request_sent") is False):
            execution = "not_run"
            verification = "not_evaluated"
        if bridge.get("request_sent") is False:
            execution, verification = "not_run", "not_evaluated"
        if execution not in {"succeeded", "failed", "cancelled", "not_run", "unknown"}:
            execution = "unknown"
        return Observation(execution_status=execution, verification_status=verification,
            summary=str(domain.get("summary", "External MCP response; inspect domain acceptance separately")),
            errors=errors, metrics=domain.get("metrics", {}) if isinstance(domain.get("metrics"), dict) else {},
            data={"mcp_result": raw, "mcp_connection": self.config.id, "generation": self.generation,
                  "protocol_is_error": bool(response.isError), "replay_safe": False, **reply_evidence,
                  **({"request_sent": False} if bridge.get("request_sent") is False else {}),
                  **({key: metadata[key] for key in ("request_sent", "lane_state", "virtuoso_pid", "boot_id")
                      if key in metadata} if execution == "not_run" and bridge_connection and isinstance(metadata, dict) else {})},
            evidence_level="administrative")

    def info(self):
        with self._condition:
            return {"id": self.config.id, "transport": self.config.transport, "state": self.state,
                    "generation": self.generation, "config_hash": self.config_hash,
                    "server_info": self.server_info, "active_calls": self._active_calls,
                    "tools": [tool.name for tool in self.remote_tools if self.visible(tool)],
                    "error": self.error, "replay_safe": False}


class ExternalMCPManager:
    def __init__(self, settings, engine):
        self.settings, self.engine = settings, engine
        self._connections = {}
        self._retired = []
        self._lock = threading.RLock()

    def connect(self, config, replace=False):
        config = MCPConnectionConfig.model_validate(config)
        with self._lock:
            previous = self._connections.get(config.id)
            if previous and not replace:
                raise ValueError("MCP connection exists; use replace=True")
            connection = MCPConnection(config)
            try:
                definitions = connection.definitions()
                self.engine.install_tools("mcp:" + config.id, definitions, replace_owner=replace)
            except BaseException:
                connection.close(wait=True)
                raise
            self._connections[config.id] = connection
            if previous:
                self._retired.append(previous)
                previous.close()
            return connection.info()

    def disconnect(self, connection_id):
        with self._lock:
            connection = self._connections.pop(connection_id)
            self.engine.unregister_owner("mcp:" + connection_id)
            self._retired.append(connection)
            connection.close()
            return connection.info()

    def inventory(self):
        with self._lock:
            return {"connections": [item.info() for item in self._connections.values()],
                    "failed": getattr(self, "failed", {}),
                    "retired": [item.info() for item in self._retired]}

    def close(self, timeout=10):
        with self._lock:
            for name in list(self._connections):
                self.disconnect(name)
            retired = list(self._retired)
        deadline = time.monotonic() + timeout
        completed = [item.close(wait=True, timeout=max(0, deadline - time.monotonic())) for item in retired]
        return all(completed)


def setup(settings, engine, configurations=None):
    if getattr(engine, "external_mcp_manager", None) is not None:
        return engine.external_mcp_manager
    manager = ExternalMCPManager(settings, engine)
    try:
        if configurations is None:
            from .virtuoso_adapter import bridge_mcp_config
            configurations = list(getattr(settings, "external_mcp", []))
            bridge = bridge_mcp_config(settings)
            if bridge and all(item.get("id") != "vb" for item in configurations):
                configurations.append(bridge)
        for config in configurations:
            try:
                manager.connect(config)
            except Exception as exc:
                if config.get("id") != "vb":
                    raise
                # The bridge server is optional; the service starts without its tools.
                manager.failed = {"vb": f"{type(exc).__name__}: {exc}"}
    except BaseException:
        manager.close()
        raise
    engine.external_mcp_manager = manager
    return manager
