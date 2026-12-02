"""Unified local and SSH host execution target primitive.

Provides a thin transport abstraction (`HostTarget`) with two concrete
implementations:

- `LocalHostTarget`: executes commands, stages files, reads bounded files, and
  discovers desktop sessions directly on the local host with zero `/usr/bin/ssh`
  or tar-over-SSH overhead.
- `SshHostTarget`: wraps `/usr/bin/ssh` (honoring `~/.ssh/config` and optional
  ControlMaster reuse) with strict SSH alias validation.

Both implementations provide `.as_runner()`, exposing `.run_command(cmd, timeout=...)`
compatible with the external Virtuoso bridge's `ssh_runner` protocol.
"""
from __future__ import annotations

from dataclasses import dataclass
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import stat
import subprocess
import tarfile
import tempfile
from typing import Any, Literal, Mapping, Protocol, Sequence, runtime_checkable


SSH_ALIAS_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*$")
LOCAL_HOST_TOKENS = frozenset({"local", "localhost", "127.0.0.1", "::1"})
SSH_BASE_ARGV: tuple[str, ...] = ("/usr/bin/ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10")
_DEFAULT_LEGACY_SSH_HOST = ""


def is_local_host_token(host: str | None) -> bool:
    """Return True when a host identifier denotes the local machine."""
    if host is None:
        return True
    token = str(host).strip().lower()
    return token == "" or token in LOCAL_HOST_TOKENS


def validate_ssh_alias(alias: str) -> str:
    """Validate an SSH host alias against strict safe characters."""
    if not isinstance(alias, str) or not SSH_ALIAS_RE.fullmatch(alias):
        raise ValueError(f"Expected a valid SSH host alias, got {alias!r}")
    return alias


def resolve_default_spectre_host(ssh_host: str | None = None) -> str:
    """Resolve the default execution host for live Spectre verification bridges."""
    if ssh_host is not None and str(ssh_host).strip():
        return str(ssh_host).strip()
    mode = (
        os.environ.get("ANALOG_COPILOT_DEPLOYMENT_MODE")
        or os.environ.get("EDASTACK_DEPLOYMENT_MODE")
        or ""
    ).strip().lower()
    if mode == "local":
        return "local"
    env_alias = (
        os.environ.get("ANALOG_COPILOT_SSH_ALIAS")
        or os.environ.get("EDASTACK_SSH_ALIAS")
        or ""
    ).strip()
    if env_alias:
        return env_alias
    return _DEFAULT_LEGACY_SSH_HOST or "local"


@dataclass(frozen=True)
class RunnerResult:
    """Subprocess result compatible with `virtuoso_bridge` `ssh_runner.run_command`."""

    returncode: int
    stdout: str
    stderr: str

    @property
    def exit_code(self) -> int:
        return self.returncode

    @property
    def ok(self) -> bool:
        return self.returncode == 0


class _HostTargetRunner:
    """Adapter exposing `.run_command(cmd, timeout=...)` over any `HostTarget`."""

    def __init__(self, target: HostTarget):
        self._target = target

    @property
    def target(self) -> HostTarget:
        return self._target

    @property
    def is_local(self) -> bool:
        return self._target.is_local

    def run_command(self, cmd: str, timeout: float = 30.0) -> RunnerResult:
        completed = self._target.run_cmd(cmd, timeout=float(timeout), text=True)
        stdout = completed.stdout.decode("utf-8", errors="replace") if isinstance(completed.stdout, bytes) else (completed.stdout or "")
        stderr = completed.stderr.decode("utf-8", errors="replace") if isinstance(completed.stderr, bytes) else (completed.stderr or "")
        return RunnerResult(returncode=int(completed.returncode), stdout=stdout, stderr=stderr)


@runtime_checkable
class HostTarget(Protocol):
    """Minimal uniform interface for local and SSH host operations."""

    kind: Literal["local", "ssh"]
    host_id: str
    is_local: bool

    def run_cmd(
        self,
        command: str | Sequence[str],
        *,
        input_bytes: bytes | None = None,
        timeout: float = 30.0,
        env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
        text: bool = False,
    ) -> subprocess.CompletedProcess: ...

    def stage_files(self, files: Mapping[str, bytes | str | Path], dest_dir: str | Path) -> None: ...

    def read_file(self, path: str | Path, *, max_bytes: int = 16 * 1024 * 1024) -> bytes: ...

    def discover_desktop_env(self, *, timeout: float = 10.0) -> dict[str, Any] | None: ...

    def as_runner(self) -> _HostTargetRunner: ...


def _safe_relpath(name: str) -> PurePosixPath:
    rel = PurePosixPath(str(name))
    if not str(name) or rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"Unsafe relative staged filename: {name!r}")
    return rel


def _payload_bytes(payload: bytes | str | Path) -> bytes:
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, Path):
        return payload.read_bytes()
    if isinstance(payload, str):
        return payload.encode("utf-8")
    raise TypeError(f"Unsupported staged file payload type: {type(payload).__name__}")


def _parse_x11_displays() -> list[str]:
    unix_dir = Path("/tmp/.X11-unix")
    if not unix_dir.is_dir():
        return []
    displays: list[str] = []
    try:
        for entry in sorted(unix_dir.iterdir(), key=lambda p: p.name):
            if entry.name.startswith("X") and entry.name[1:].isdigit():
                displays.append(f":{entry.name[1:]}")
    except OSError:
        return []
    return displays


def _discover_local_desktop() -> dict[str, Any] | None:
    uid = os.getuid()
    runtime_dir = Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}")
    display = os.environ.get("DISPLAY", "").strip()
    if not display:
        candidates = _parse_x11_displays()
        if candidates:
            display = candidates[0]
    if not display:
        return None
    xauthority = os.environ.get("XAUTHORITY", "").strip()
    if not xauthority:
        for candidate in (
            runtime_dir / "gdm" / "Xauthority",
            Path.home() / ".Xauthority",
            runtime_dir / ".Xauthority",
        ):
            if candidate.is_file():
                xauthority = str(candidate)
                break
        if not xauthority and runtime_dir.is_dir():
            try:
                for entry in sorted(runtime_dir.glob(".mutter-Xwaylandauth.*")):
                    if entry.is_file():
                        xauthority = str(entry)
                        break
            except OSError:
                pass
    dbus = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "").strip()
    if not dbus and (runtime_dir / "bus").exists():
        dbus = f"unix:path={runtime_dir / 'bus'}"
    return {
        "available": True,
        "display": display,
        "xauthority": xauthority,
        "dbus_session_bus_address": dbus,
        "host_id": "local",
    }


_REMOTE_DESKTOP_PROBE = r"""
import glob, json, os
uid = os.getuid()
runtime_dir = os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{uid}"
display = os.environ.get("DISPLAY", "").strip()
if not display:
    socks = sorted(glob.glob("/tmp/.X11-unix/X*"))
    for sock in socks:
        tail = os.path.basename(sock)[1:]
        if tail.isdigit():
            display = ":" + tail
            break
if not display:
    print("null")
    raise SystemExit(0)
xauth = os.environ.get("XAUTHORITY", "").strip()
if not xauth:
    for cand in (
        os.path.join(runtime_dir, "gdm", "Xauthority"),
        os.path.expanduser("~/.Xauthority"),
        *sorted(glob.glob(os.path.join(runtime_dir, ".mutter-Xwaylandauth.*"))),
    ):
        if os.path.isfile(cand):
            xauth = cand
            break
dbus = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "").strip()
if not dbus and os.path.exists(os.path.join(runtime_dir, "bus")):
    dbus = f"unix:path={runtime_dir}/bus"
print(json.dumps({
    "available": True,
    "display": display,
    "xauthority": xauth,
    "dbus_session_bus_address": dbus,
}))
"""


class LocalHostTarget:
    """Direct local-host execution target with zero SSH invocations."""

    kind: Literal["local"] = "local"
    host_id: str = "local"
    is_local: bool = True

    def run_cmd(
        self,
        command: str | Sequence[str],
        *,
        input_bytes: bytes | None = None,
        timeout: float = 30.0,
        env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
        text: bool = False,
    ) -> subprocess.CompletedProcess:
        argv: list[str]
        if isinstance(command, str):
            argv = ["/bin/sh", "-c", command]
        else:
            argv = [str(part) for part in command]
        merged_env = None
        if env is not None:
            merged_env = dict(os.environ)
            merged_env.update({str(k): str(v) for k, v in env.items()})
        payload: Any = input_bytes
        if text and isinstance(payload, bytes):
            payload = payload.decode("utf-8", errors="replace")
        elif not text and isinstance(payload, str):
            payload = payload.encode("utf-8")
        return subprocess.run(
            argv,
            input=payload,
            capture_output=True,
            timeout=float(timeout),
            env=merged_env,
            cwd=str(cwd) if cwd is not None else None,
            text=text,
            check=False,
        )

    def stage_files(self, files: Mapping[str, bytes | str | Path], dest_dir: str | Path) -> None:
        root = Path(dest_dir)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        for rel_name, payload in files.items():
            rel = _safe_relpath(rel_name)
            target = root.joinpath(*rel.parts)
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            data = _payload_bytes(payload)
            tmp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile("wb", dir=target.parent, prefix=".stage-", delete=False) as stream:
                    tmp_path = Path(stream.name)
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(tmp_path, target)
                tmp_path = None
            finally:
                if tmp_path is not None:
                    tmp_path.unlink(missing_ok=True)

    def read_file(self, path: str | Path, *, max_bytes: int = 16 * 1024 * 1024) -> bytes:
        target = Path(path)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(target, flags)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Expected a regular file: {target}")
            if info.st_size > max_bytes:
                raise ValueError(f"File exceeds max_bytes ({max_bytes}): {target}")
            with os.fdopen(fd, "rb") as stream:
                fd = -1
                data = stream.read(max_bytes + 1)
        finally:
            if fd >= 0:
                os.close(fd)
        if len(data) > max_bytes:
            raise ValueError(f"File exceeds max_bytes ({max_bytes}): {target}")
        return data

    def discover_desktop_env(self, *, timeout: float = 10.0) -> dict[str, Any] | None:
        del timeout
        return _discover_local_desktop()

    def as_runner(self) -> _HostTargetRunner:
        return _HostTargetRunner(self)


class SshHostTarget:
    """Remote SSH host target wrapping `/usr/bin/ssh` with strict alias validation."""

    kind: Literal["ssh"] = "ssh"
    is_local: bool = False

    def __init__(
        self,
        ssh_alias: str,
        *,
        ssh_options: Sequence[str] = ("-o", "BatchMode=yes", "-o", "ConnectTimeout=10"),
        runner=None,
    ):
        self.host_id: str = validate_ssh_alias(ssh_alias)
        self.ssh_options: tuple[str, ...] = tuple(str(opt) for opt in ssh_options)
        self._runner = runner

    def _remote_shell_command(
        self,
        command: str | Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
    ) -> str:
        body = command if isinstance(command, str) else shlex.join(str(part) for part in command)
        if env:
            assignments = " ".join(f"{shlex.quote(str(k))}={shlex.quote(str(v))}" for k, v in env.items())
            body = f"env {assignments} sh -c {shlex.quote(body)}"
        if cwd is not None:
            body = f"cd {shlex.quote(str(cwd))} && {body}"
        return body

    def run_cmd(
        self,
        command: str | Sequence[str],
        *,
        input_bytes: bytes | None = None,
        timeout: float = 30.0,
        env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
        text: bool = False,
    ) -> subprocess.CompletedProcess:
        remote_cmd = self._remote_shell_command(command, env=env, cwd=cwd)
        argv = ["/usr/bin/ssh", *self.ssh_options, self.host_id, remote_cmd]
        payload: Any = input_bytes
        if text and isinstance(payload, bytes):
            payload = payload.decode("utf-8", errors="replace")
        elif not text and isinstance(payload, str):
            payload = payload.encode("utf-8")
        run_fn = self._runner or subprocess.run
        return run_fn(
            argv,
            input=payload,
            capture_output=True,
            timeout=float(timeout),
            text=text,
            check=False,
        )

    def stage_files(self, files: Mapping[str, bytes | str | Path], dest_dir: str | Path) -> None:
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            for rel_name, payload in files.items():
                rel = _safe_relpath(rel_name)
                data = _payload_bytes(payload)
                info = tarfile.TarInfo(name=rel.as_posix())
                info.size = len(data)
                info.mode = 0o600
                tar.addfile(info, io.BytesIO(data))
        dest_q = shlex.quote(str(dest_dir))
        command = f"umask 077; mkdir -p {dest_q} && tar -xf - -C {dest_q}"
        result = self.run_cmd(command, input_bytes=archive.getvalue(), timeout=90.0)
        if result.returncode != 0:
            err = result.stderr.decode("utf-8", errors="replace") if isinstance(result.stderr, bytes) else str(result.stderr)
            raise RuntimeError(f"Remote staging to {self.host_id}:{dest_dir} failed: {err.strip()}")

    def read_file(self, path: str | Path, *, max_bytes: int = 16 * 1024 * 1024) -> bytes:
        quoted = shlex.quote(str(path))
        command = f"test -f {quoted} && test ! -L {quoted} && /usr/bin/head -c {int(max_bytes) + 1} -- {quoted}"
        result = self.run_cmd(command, timeout=30.0)
        if result.returncode != 0:
            err = result.stderr.decode("utf-8", errors="replace") if isinstance(result.stderr, bytes) else str(result.stderr)
            raise OSError(f"Remote read failed for {self.host_id}:{path}: {err.strip()}")
        data = result.stdout if isinstance(result.stdout, bytes) else str(result.stdout).encode("utf-8")
        if len(data) > max_bytes:
            raise ValueError(f"Remote file exceeds max_bytes ({max_bytes}): {path}")
        return data

    def discover_desktop_env(self, *, timeout: float = 10.0) -> dict[str, Any] | None:
        result = self.run_cmd(["/usr/bin/python3", "-c", _REMOTE_DESKTOP_PROBE], timeout=timeout, text=True)
        if result.returncode != 0:
            return None
        try:
            parsed = json.loads((result.stdout or "").strip() or "null")
        except ValueError:
            return None
        if not isinstance(parsed, dict):
            return None
        return {**parsed, "host_id": self.host_id}

    def as_runner(self) -> _HostTargetRunner:
        return _HostTargetRunner(self)


def runner_for_client(client: Any = None, settings: Any = None):
    """Return an active SSH runner when present, else fall back to a local runner.

    Callers in `pv_calibre.py`, `managed_lifecycle.py`, and `gui_attached.py`
    previously required `tunnel.ssh_runner` to be non-None. When running in local
    mode (`tunnel.ssh_runner is None`), this seamlessly returns a local
    subprocess runner with the exact `.run_command(cmd, timeout=...)` contract.
    """
    if client is not None:
        direct = getattr(client, "ssh_runner", None)
        if direct is not None:
            return direct
        for attr in ("tunnel", "_tunnel"):
            tunnel = getattr(client, attr, None)
            if tunnel is not None:
                runner = getattr(tunnel, "ssh_runner", None)
                if runner is not None:
                    return runner
                return LocalHostTarget().as_runner()
        if getattr(client, "local", False) or getattr(client, "is_local", False):
            return LocalHostTarget().as_runner()
    if settings is not None and hasattr(settings, "host_target"):
        return settings.host_target().as_runner()
    return LocalHostTarget().as_runner()


def host_target_for(client: Any = None, settings: Any = None) -> HostTarget:
    """Resolve the appropriate `HostTarget` for a client/settings pair."""
    if client is not None:
        direct = getattr(client, "ssh_runner", None)
        if direct is None:
            for attr in ("tunnel", "_tunnel"):
                tunnel = getattr(client, attr, None)
                if tunnel is not None and getattr(tunnel, "ssh_runner", None) is None:
                    return LocalHostTarget()
    if settings is not None and hasattr(settings, "host_target"):
        return settings.host_target()
    return LocalHostTarget()
