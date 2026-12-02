"""Versioned, drainable plugin generations. This is our replacement API, not Cadence's."""
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import selectors
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, replace
from typing import Any, Literal, Protocol

from packaging.specifiers import SpecifierSet
from packaging.version import Version
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .contracts import Observation, ToolDefinition
from .state import canonical, digest

PLUGIN_API_VERSION = "1"


class ProcessTool(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,79}$")
    description: str
    input_schema: dict[str, Any]
    mutability: Literal["read", "run", "write", "control"] = "run"
    timeout_seconds: float = Field(default=60, gt=0, le=86400)
    permissions: list[str] = Field(default_factory=list)
    destructive_hint: bool | None = None


class PluginManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    version: str
    api_version: str = PLUGIN_API_VERSION
    description: str = ""
    dependencies: dict[str, str] = Field(default_factory=dict)
    mode: Literal["python", "process"] = "python"
    entrypoint: str | None = None
    command: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)
    cwd: str = "."
    env_allowlist: list[str] = Field(default_factory=lambda: ["PATH", "LANG", "LC_ALL"])
    env: dict[str, str] = Field(default_factory=dict)
    max_output_bytes: int = Field(default=1048576, ge=128, le=16777216)
    tools: list[ProcessTool] = Field(default_factory=list)

    @field_validator("version")
    @classmethod
    def valid_version(cls, value):
        Version(value)
        return value

    @field_validator("api_version")
    @classmethod
    def compatible_api(cls, value):
        if value != PLUGIN_API_VERSION:
            raise ValueError(f"Unsupported plugin api_version: {value}; expected {PLUGIN_API_VERSION}")
        return value

    @model_validator(mode="after")
    def valid_contract(self):
        for name, constraint in self.dependencies.items():
            if not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name) or name == self.id:
                raise ValueError("Invalid plugin dependency: " + name)
            SpecifierSet(constraint)
        if self.mode == "python" and (not self.entrypoint or self.command or self.tools):
            raise ValueError("Python plugin requires entrypoint; command/tools belong to process mode")
        if self.mode == "process" and (not self.command or not self.tools or self.entrypoint):
            raise ValueError("Process plugin requires command and tools, without entrypoint")
        for key in [*self.env_allowlist, *self.env]:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
                raise ValueError("Invalid environment variable name")
        return self


@dataclass(frozen=True)
class PluginRuntime:
    id: str
    generation: str
    root: Path
    config: dict[str, Any]
    settings: Any


class Plugin(Protocol):
    """A manifest entrypoint is a factory(runtime) returning this interface."""
    def build_tools(self) -> list[ToolDefinition]: ...
    def start(self) -> None: ...
    def stop(self) -> None: ...
    def unload(self) -> None: ...


def _inside(root, relative):
    value = (root / relative).resolve()
    if not value.is_relative_to(root):
        raise ValueError("Plugin path escaped its root")
    return value


def _kill_owned_process(process):
    # start_new_session gives this task its own process group. Never signal a
    # shared EDA process or a process whose PID merely appears in a text file.
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        process.wait(timeout=.2)
    except subprocess.TimeoutExpired:
        pass
    # Also terminate descendants left alive after the direct child exits.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


class ProcessPlugin:
    """One fresh subprocess per tool call, with bounded pipes and an explicit env.

    Separate process/address space is useful fault containment. It does not block
    filesystem/network access by hostile code; use a container/OS policy for that.
    """
    def __init__(self, manifest, runtime):
        self.manifest, self.runtime = manifest, runtime
        source_cwd = _inside(runtime.root, manifest.cwd)
        if not source_cwd.is_dir():
            raise ValueError("Plugin cwd is not a directory")
        source_command = [arg.replace("{python}", sys.executable).replace("{plugin_dir}", str(runtime.root))
                          for arg in manifest.command]
        # Pin the files executed by this generation, including queued calls.
        # External interpreters/binaries remain host dependencies. Import/data
        # files not present in argv must be declared explicitly in manifest.files.
        payloads = {_inside(runtime.root, name) for name in manifest.files}
        command_files = {}
        for index, arg in enumerate(source_command):
            candidate = (source_cwd / arg).resolve()
            if candidate.is_relative_to(runtime.root) and candidate.is_file():
                payloads.add(candidate)
                command_files[index] = candidate
        if len(payloads) > 128:
            raise ValueError("Process plugin exceeds 128 declared payload files")
        captured, total = {}, 0
        for path in sorted(payloads):
            if not path.is_file() or path.stat().st_size > 16 * 1024 * 1024:
                raise ValueError("Invalid or oversized process plugin payload")
            content = path.read_bytes()
            total += len(content)
            if total > 16 * 1024 * 1024:
                raise ValueError("Process plugin payload exceeds 16 MiB")
            captured[path.relative_to(runtime.root)] = (content, bool(path.stat().st_mode & 0o111))
        self.execution_root = runtime.settings.data_dir / "plugin-generations" / runtime.generation
        self.execution_root.mkdir(parents=True, exist_ok=False, mode=0o700)
        self.payload_hashes = {}
        self.payload_sizes = {}
        for relative, (content, executable) in captured.items():
            target = self.execution_root / relative
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            target.write_bytes(content)
            target.chmod(0o500 if executable else 0o400)
            self.payload_hashes[str(relative)] = hashlib.sha256(content).hexdigest()
            self.payload_sizes[str(relative)] = len(content)
        self.cwd = self.execution_root / source_cwd.relative_to(runtime.root)
        self.cwd.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.command = []
        for index, arg in enumerate(source_command):
            if index in command_files:
                arg = str(self.execution_root / command_files[index].relative_to(runtime.root))
            elif index != 0:
                arg = (str(self.execution_root) if arg == str(runtime.root) else
                       arg.replace(str(runtime.root) + "/", str(self.execution_root) + "/"))
            self.command.append(arg)
        self.env = {key: os.environ[key] for key in manifest.env_allowlist if key in os.environ}
        self.env.update(manifest.env)

    def build_tools(self):
        return [ToolDefinition(tool.name, tool.description, tool.input_schema,
                               lambda args, ctx, tool=tool: self.call(tool, args, ctx),
                               tool.mutability, tool.timeout_seconds, permissions=tuple(tool.permissions), replay_safe=False,
                               destructive_hint=tool.destructive_hint if tool.destructive_hint is not None else tool.mutability != "read",
                               open_world_hint=True)
                for tool in self.manifest.tools]

    def call(self, tool, arguments, context):
        for relative, expected in self.payload_hashes.items():
            path = self.execution_root / relative
            valid = path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(self.execution_root)
            if valid:
                with path.open("rb") as stream:
                    content = stream.read(self.payload_sizes[relative] + 1)
                valid = len(content) == self.payload_sizes[relative] and hashlib.sha256(content).hexdigest() == expected
            if not valid:
                return Observation(execution_status="not_run", summary="Plugin generation payload changed; explicit reload required",
                                   evidence_level="administrative", data={"payload": relative})
        payload = canonical({"tool": tool.name, "arguments": arguments, "config": self.runtime.config,
                             "context": {"run_id": context.run_id, "job_id": context.job_id,
                                         "work_dir": str(context.work_dir)}}).encode() + b"\n"
        if len(payload) > self.manifest.max_output_bytes:
            return Observation(execution_status="not_run", summary="Plugin request exceeds configured byte limit")
        if context.cancelled():
            return Observation(execution_status="cancelled", summary="Cancelled before plugin spawn")
        process = subprocess.Popen(self.command, cwd=self.cwd, env=self.env, stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        context.emit("plugin_process", {"pid": process.pid, "generation": self.runtime.generation,
                                        "environment_names": sorted(self.env)})
        outputs = {"stdout": bytearray(), "stderr": bytearray()}
        reason, sent = None, 0
        deadline = time.monotonic() + tool.timeout_seconds
        selector = selectors.DefaultSelector()
        for stream, kind, event in ((process.stdout, "stdout", selectors.EVENT_READ),
                                    (process.stderr, "stderr", selectors.EVENT_READ),
                                    (process.stdin, "stdin", selectors.EVENT_WRITE)):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, event, kind)
        try:
            while selector.get_map():
                if context.cancelled():
                    reason = "cancelled"
                    break
                if time.monotonic() >= deadline:
                    reason = "timeout"
                    break
                for key, _ in selector.select(timeout=.03):
                    if key.data == "stdin":
                        try:
                            sent += os.write(key.fileobj.fileno(), payload[sent:sent + 65536])
                        except BrokenPipeError:
                            sent = len(payload)
                        if sent >= len(payload):
                            selector.unregister(key.fileobj)
                            key.fileobj.close()
                        continue
                    chunk = os.read(key.fileobj.fileno(), 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    if sum(len(value) for value in outputs.values()) + len(chunk) > self.manifest.max_output_bytes:
                        reason = "output_limit"
                        break
                    outputs[key.data].extend(chunk)
                if reason:
                    break
            if reason:
                _kill_owned_process(process)
            remaining = max(.01, deadline - time.monotonic())
            try:
                process.wait(timeout=min(remaining, .5 if reason else remaining))
            except subprocess.TimeoutExpired:
                reason = reason or "timeout"
                _kill_owned_process(process)
                process.wait(timeout=2)
        finally:
            selector.close()
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
            if process.poll() is None:
                _kill_owned_process(process)
                process.wait(timeout=2)
        details = {"generation": self.runtime.generation, "exit_code": process.returncode,
                   "stdout_bytes": len(outputs["stdout"]), "stderr_bytes": len(outputs["stderr"]),
                   "owned_process_exited": process.returncode is not None, "replay_safe": False}
        if reason:
            # Stopping a process does not undo design files or remote requests.
            details.update({"termination_reason": reason, "side_effects_may_have_occurred": True,
                            "process_group_stop_sent": True})
            return Observation(execution_status="cancelled" if reason == "cancelled" else "unknown",
                               summary="Plugin process stopped: " + reason, data=details,
                               evidence_level="administrative")
        if process.returncode:
            return Observation(execution_status="failed", summary=f"Plugin exited with code {process.returncode}",
                               data=details, errors=[outputs["stderr"].decode(errors="replace")], evidence_level="administrative")
        try:
            observation = Observation.model_validate_json(outputs["stdout"])
        except (ValueError, TypeError) as exc:
            return Observation(execution_status="unknown", summary="Plugin result did not satisfy Observation",
                               data=details, errors=[str(exc)], evidence_level="administrative")
        observation.data["plugin_process"] = details
        return observation


class Generation:
    def __init__(self, manifest, path, runtime, implementation, module_name=None, captured_source=b""):
        self.manifest, self.path, self.runtime = manifest, path, runtime
        self.implementation, self.module_name = implementation, module_name
        self.state = "loaded"
        self.active_calls = 0
        self.errors = []
        self.activation_error = None
        self.config_hash = digest(runtime.config)
        if isinstance(implementation, ProcessPlugin):
            captured_source += canonical(implementation.payload_hashes).encode()
        self.source_hash = hashlib.sha256(captured_source).hexdigest()
        self._condition = threading.Condition()
        self._retired = False
        self._dispose = False
        self._cleaning = False
        self._needs_stop = False
        self.tools = []

    def acquire(self):
        with self._condition:
            if self._retired or self.state != "started":
                raise RuntimeError("Plugin generation is not accepting calls")
            self.active_calls += 1
        released = False
        def release():
            nonlocal released
            with self._condition:
                if released:
                    return
                released = True
                self.active_calls -= 1
            self._maybe_cleanup()
        return release

    def start(self):
        if self.state not in ("loaded", "stopped"):
            raise ValueError("Plugin cannot start from " + self.state)
        self._retired = False
        self._dispose = False
        self._cleaning = False
        callback = getattr(self.implementation, "start", None)
        self._needs_stop = True
        if callback:
            callback()
        self.state = "started"

    def retire(self, dispose=True):
        with self._condition:
            self._retired = True
            self._dispose = self._dispose or dispose
            if self.state != "unloaded":
                self.state = "draining"
        self._maybe_cleanup()

    def _maybe_cleanup(self):
        with self._condition:
            if not self._retired or self.active_calls or self._cleaning or self.state == "unloaded":
                return
            if self.state == "stopped" and not self._dispose:
                return
            self._cleaning = True
            dispose = self._dispose
        try:
            hooks = (["stop"] if self._needs_stop else []) + (["unload"] if dispose else [])
            for hook in hooks:
                callback = getattr(self.implementation, hook, None)
                if callback:
                    try:
                        callback()
                    except Exception as exc:
                        self.errors.append(f"{hook}: {type(exc).__name__}: {exc}")
            self._needs_stop = False
            if dispose and self.module_name:
                sys.modules.pop(self.module_name, None)
        finally:
            with self._condition:
                unload_pending = self._dispose and not dispose
                self.state = "draining" if unload_pending else "unloaded" if dispose else "stopped"
                self._cleaning = False
                self._condition.notify_all()
        if unload_pending:
            self._maybe_cleanup()

    def wait_drained(self, timeout=10):
        with self._condition:
            return self._condition.wait_for(lambda: self.state in ("stopped", "unloaded"), timeout)

    def info(self):
        with self._condition:
            return {"id": self.manifest.id, "version": self.manifest.version,
                    "api_version": self.manifest.api_version, "generation": self.runtime.generation,
                    "mode": self.manifest.mode, "state": self.state, "active_calls": self.active_calls,
                    "manifest_path": str(self.path), "config_hash": self.config_hash, "source_hash": self.source_hash,
                    "config_keys": sorted(self.runtime.config), "dependencies": self.manifest.dependencies,
                    "tools": [tool.name for tool in self.tools], "cleanup_errors": list(self.errors),
                    "activation_error": self.activation_error}


class PluginManager:
    def __init__(self, settings, engine):
        self.settings, self.engine = settings, engine
        self._current = {}
        self._history = []
        self._lock = threading.RLock()

    @staticmethod
    def discover(roots):
        entries = []
        for root in roots:
            root = Path(root).expanduser().resolve()
            paths = [root] if root.is_file() else sorted(root.glob("*/plugin.json")) + sorted(root.glob("plugin.json"))
            for path in paths:
                try:
                    manifest = PluginManifest.model_validate_json(path.read_bytes())
                    entries.append({"path": str(path), "valid": True, "manifest": {
                        "id": manifest.id, "version": manifest.version, "api_version": manifest.api_version,
                        "mode": manifest.mode, "dependencies": manifest.dependencies}})
                except (ValueError, OSError) as exc:
                    entries.append({"path": str(path), "valid": False, "error": str(exc)})
        return entries

    def _check_dependencies(self, manifest):
        for name, constraint in manifest.dependencies.items():
            other = self._current.get(name)
            if not other or other.state != "started":
                raise ValueError("Dependency must be started: " + name)
            if Version(other.manifest.version) not in SpecifierSet(constraint):
                raise ValueError(f"Dependency version mismatch: {name} {constraint}")
        retained = list(self._current.values()) + [item for item in self._history if item.state == "draining"]
        for other in retained:
            constraint = other.manifest.dependencies.get(manifest.id)
            if other.manifest.id != manifest.id and constraint and Version(manifest.version) not in SpecifierSet(constraint):
                raise ValueError("New version is incompatible with dependent: " + other.manifest.id)
        graph = {name: set(item.manifest.dependencies) for name, item in self._current.items()}
        graph[manifest.id] = set(manifest.dependencies)
        visiting, visited = set(), set()
        def visit(name):
            if name in visiting:
                raise ValueError("Plugin dependency cycle")
            if name not in visited:
                visiting.add(name)
                for dependency in graph.get(name, ()):
                    visit(dependency)
                visiting.remove(name)
                visited.add(name)
        visit(manifest.id)

    def _prepare(self, path, config):
        path = Path(path).expanduser().resolve()
        captured_source = path.read_bytes()
        manifest = PluginManifest.model_validate_json(captured_source)
        self._check_dependencies(manifest)
        # JSON copy rejects nonserializable values and prevents mutation by caller.
        runtime = PluginRuntime(manifest.id, uuid.uuid4().hex, path.parent,
                                json.loads(canonical(config or {})), self.settings)
        module_name = None
        try:
            if manifest.mode == "process":
                implementation = ProcessPlugin(manifest, runtime)
            else:
                filename, sep, symbol = manifest.entrypoint.partition(":")
                if not sep or not symbol.isidentifier() or not filename.endswith(".py"):
                    raise ValueError("entrypoint must be a relative Python file and factory: plugin.py:create")
                module_path = _inside(path.parent, filename)
                module_name = "_edastack_plugin_" + runtime.generation
                spec = importlib.util.spec_from_file_location(module_name, module_path)
                module = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = module
                # Avoid stale .pyc when a developer reloads same-sized edits within
                # a filesystem timestamp tick. No source is imported from vendors.
                python_source = module_path.read_bytes()
                captured_source += python_source
                exec(compile(python_source, str(module_path), "exec"), module.__dict__)
                implementation = getattr(module, symbol)(runtime)
            generation = Generation(manifest, path, runtime, implementation, module_name, captured_source)
            definitions = list(implementation.build_tools())
            names = set()
            from jsonschema import Draft202012Validator
            for tool in definitions:
                if not isinstance(tool, ToolDefinition) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,79}", tool.name):
                    raise ValueError("Plugin returned an invalid ToolDefinition or local tool name")
                if tool.name in names:
                    raise ValueError("Duplicate plugin tool: " + tool.name)
                names.add(tool.name)
                Draft202012Validator.check_schema(tool.input_schema)
                generation.tools.append(replace(tool, name=manifest.id + "__" + tool.name, owner="plugin:" + manifest.id,
                    version=manifest.version, generation=runtime.generation, config_hash=generation.config_hash,
                    source_hash=generation.source_hash, acquire=generation.acquire))
            return generation
        except BaseException as exc:
            if "generation" in locals():
                generation.activation_error = f"{type(exc).__name__}: {exc}"
                generation.retire()
                self._history.append(generation)
            elif module_name:
                sys.modules.pop(module_name, None)
            raise

    def load(self, path, config=None, start=True):
        with self._lock:
            manifest = PluginManifest.model_validate_json(Path(path).expanduser().read_bytes())
            if manifest.id in self._current:
                raise ValueError("Plugin already loaded; use reload")
            generation = self._prepare(path, config)
            try:
                if start:
                    generation.start()
                    self.engine.install_tools("plugin:" + generation.manifest.id, generation.tools)
                self._current[generation.manifest.id] = generation
                return generation.info()
            except BaseException as exc:
                generation.activation_error = f"{type(exc).__name__}: {exc}"
                generation.retire()
                self._history.append(generation)
                raise

    def start(self, plugin_id):
        with self._lock:
            generation = self._current[plugin_id]
            self._check_dependencies(generation.manifest)
            if generation.state == "started":
                return generation.info()
            try:
                generation.start()
                self.engine.install_tools("plugin:" + plugin_id, generation.tools)
            except BaseException as exc:
                generation.activation_error = f"{type(exc).__name__}: {exc}"
                generation.retire(dispose=False)
                raise
            return generation.info()

    def _assert_no_dependents(self, plugin_id):
        retained = list(self._current.values()) + [item for item in self._history if item.state == "draining"]
        dependents = [item.manifest.id for item in retained
                      if item.manifest.id != plugin_id and plugin_id in item.manifest.dependencies]
        if dependents:
            raise ValueError("Plugin has dependents: " + ", ".join(sorted(dependents)))

    def stop(self, plugin_id):
        with self._lock:
            self._assert_no_dependents(plugin_id)
            generation = self._current[plugin_id]
            self.engine.unregister_owner("plugin:" + plugin_id)
            generation.retire(dispose=False)
            return generation.info()

    def unload(self, plugin_id):
        with self._lock:
            self._assert_no_dependents(plugin_id)
            generation = self._current.pop(plugin_id)
            self.engine.unregister_owner("plugin:" + plugin_id)
            generation.retire()
            self._history.append(generation)
            return generation.info()

    def reload(self, plugin_id, config=None, path=None):
        with self._lock:
            previous = self._current[plugin_id]
            generation = self._prepare(path or previous.path, previous.runtime.config if config is None else config)
            if generation.manifest.id != plugin_id:
                generation.activation_error = "Reload cannot change plugin id"
                generation.retire()
                self._history.append(generation)
                raise ValueError("Reload cannot change plugin id")
            try:
                generation.start()
                self.engine.install_tools("plugin:" + plugin_id, generation.tools, replace_owner=True)
            except BaseException as exc:
                generation.activation_error = f"{type(exc).__name__}: {exc}"
                generation.retire()
                self._history.append(generation)
                raise
            self._current[plugin_id] = generation
            self._history.append(previous)
            previous.retire()
            return generation.info()

    def inventory(self):
        with self._lock:
            return {"api_version": PLUGIN_API_VERSION, "plugins": [item.info() for item in self._current.values()],
                    "retired": [item.info() for item in self._history]}

    def close(self, timeout=10):
        deadline = time.monotonic() + timeout
        with self._lock:
            # Reject new admissions immediately, then drain dependents before
            # cleaning their dependencies. Existing Engine leases remain valid.
            for name in self._current:
                self.engine.unregister_owner("plugin:" + name)
            while self._current:
                draining = [item for item in self._history if item.state == "draining"]
                retained = list(self._current.values()) + draining
                depended_on = {dep for item in retained for dep in item.manifest.dependencies}
                leaves = [name for name in self._current if name not in depended_on]
                if not leaves:
                    if not draining:
                        raise RuntimeError("Plugin dependency cycle during shutdown")
                    for item in draining:
                        if not item.wait_drained(max(0, deadline - time.monotonic())):
                            return False
                    continue
                for name in leaves:
                    self.unload(name)
            generations = list(self._history)
        return all(item.wait_drained(max(0, deadline - time.monotonic())) for item in generations)


def setup(settings, engine, configurations=None):
    if getattr(engine, "plugin_manager", None) is not None:
        return engine.plugin_manager
    manager = PluginManager(settings, engine)
    try:
        for entry in configurations if configurations is not None else getattr(settings, "plugins", []):
            manager.load(entry["manifest"], entry.get("config"), entry.get("start", True))
    except BaseException:
        manager.close()
        raise
    engine.plugin_manager = manager
    return manager
