"""Execution and recovery of one prepared native EDA run."""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Protocol

from .state import atomic_json, digest

BackendName = Literal["local", "local_ssh", "lsf"]
Emitter = Callable[[str, dict[str, Any]], None]
_ACTIVE = {"preparing", "running"}
_LSF_QUEUED = {"PEND", "PSUSP", "USUSP", "WAIT"}
_LSF_ACTIVE = _LSF_QUEUED | {"RUN", "SSUSP"}
_LSF_EXIT = {"failed", "cancelled", "timed_out"}
_LSF_FIELDS = "jobid stat user job_name queue command start_time exit_code exit_reason"
_LSF_UNSET = {"BSUB_STDERR", "BSUB_CHK_RESREQ", "BSUB_BLOCK", "root_key",
              "EDASTACK_API_TOKEN", "DEEPSEEK_API_KEY", "OPENAI_API_KEY"}
_JOB_ID = r"[1-9][0-9]{0,19}"
_BSUB_ACK = re.compile(rf"Job <({_JOB_ID})> is submitted(?: to (?:default )?queue <[^<>\r\n]+>)?\.?")
_BSUB_REJECTED = re.compile(r"(?:[^\r\n]+\. )?Job not submitted\.?")
_LSF_EXEC_ERROR = "edastack: LSF command could not be invoked"
_QUERY_ERRORS = (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired)
_SSH = ("/usr/bin/ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10")


@dataclass(frozen=True)
class PreparedRun:
    local_dir: Path
    run_id: str
    job_id: str
    remote_dir: str
    request_sha256: str
    command: tuple[str, ...]
    env: dict[str, str]
    timeout_seconds: int


@dataclass(frozen=True)
class ExecutionRef:
    local_dir: Path
    backend: BackendName
    target: dict[str, str | None]
    run_id: str
    job_id: str
    remote_dir: str
    request_sha256: str
    job_name: str | None = None
    submit_user: str | None = None
    scheduler_id: int | None = None
    submitted_at: float | None = None
    queue_timeout_seconds: int | None = None


class ExecutionBackend(Protocol):
    def submit(self, prepared: PreparedRun) -> ExecutionRef: ...
    def poll(self, ref: ExecutionRef) -> dict[str, Any]: ...
    def cancel(self, ref: ExecutionRef) -> None: ...
    def collect(self, ref: ExecutionRef, names: tuple[str, ...], byte_limit: int) -> None: ...
    def reconcile(self, ref: ExecutionRef, *, cancel_remote: bool = False) -> dict[str, Any]: ...


class StatePending(RuntimeError):
    """The supervisor state could not yet be read."""


class BackendUnavailable(RuntimeError):
    """The configured backend could not invoke a submission command."""


class SubmissionUncertain(RuntimeError):
    """A submission may have started but its local receipt could not be saved."""


def remote_root(value: str) -> str:
    root = str(value).rstrip("/")
    if len(root) < 5 or not re.fullmatch(r"/[A-Za-z0-9_./-]+", root) or ".." in PurePosixPath(root).parts:
        raise ValueError("remote_root must be a dedicated absolute POSIX directory")
    return root


def _unknown(remote: str, error: str | None = None, **data) -> dict:
    result = {"remote_dir": remote, "state": "unknown", "termination_verified": False, **data}
    if error:
        result["error"] = error
    return result


def _object(data: bytes) -> dict:
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


def _request_hash(path: Path) -> str:
    if path.is_symlink():
        raise ValueError("Execution request is a symbolic link")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_intent(ref: ExecutionRef, *, exclusive: bool) -> None:
    """Publish complete metadata before submission, even across processes."""
    record = asdict(ref)
    del record["local_dir"]
    target = ref.local_dir / "execution.json"
    with tempfile.NamedTemporaryFile("w", dir=ref.local_dir, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump({key: value for key, value in record.items() if value is not None}, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            if exclusive:
                try:
                    os.link(temporary, target)
                except FileExistsError as exc:
                    raise ValueError("Execution intent already exists; reconcile before retrying") from exc
            else:
                temporary.replace(target)
            directory = os.open(ref.local_dir, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


def _check_ref(ref: ExecutionRef, backend: BackendName, target: dict[str, str | None]) -> None:
    if ref.backend != backend or ref.target != target:
        raise ValueError("Execution backend or target differs from the original receipt")
    for part in (ref.run_id, ref.job_id, ref.local_dir.name):
        if not isinstance(part, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", part):
            raise ValueError("Invalid execution directory identity")
    expected = f"{target['remote_root']}/{ref.run_id}/{ref.job_id}/{ref.local_dir.name}"
    if ref.remote_dir != expected or _request_hash(ref.local_dir / "request.json") != ref.request_sha256:
        raise ValueError("Execution directory or request hash differs from the original receipt")


def _local_target(settings) -> dict:
    return {"remote_root": remote_root(settings.remote_root), "ssh_alias": settings.ssh_alias}


def _native_local_root(settings) -> str:
    raw = getattr(settings, "effective_execution_root", None) or settings.remote_root
    return remote_root(raw)


def _native_local_target(settings) -> dict:
    return {"remote_root": _native_local_root(settings), "host_id": "local"}


def ref_from_request(local_dir: Path, settings, run_id: str, job_id: str) -> ExecutionRef | None:
    """Load a recorded backend, with fallback for a matching legacy SSH request."""
    request_path = local_dir / "request.json"
    record_path = local_dir / "execution.json"
    has_record = record_path.exists() or record_path.is_symlink()
    if request_path.is_symlink() or record_path.is_symlink():
        raise ValueError("Execution metadata is a symbolic link")
    raw = request_path.read_bytes()
    request = _object(raw)
    remote = request.get("remote_dir")
    if not remote and not has_record:
        return None
    if request.get("run_id") != run_id or request.get("job_id") != job_id:
        raise ValueError("Request belongs to a different run or job")
    request_sha256 = hashlib.sha256(raw).hexdigest()
    if not has_record:
        if request.get("execution_backend", "local_ssh") != "local_ssh":
            raise ValueError("Scheduler execution receipt is missing")
        return ExecutionRef(local_dir, "local_ssh", _local_target(settings), run_id, job_id, remote, request_sha256)
    ref = ExecutionRef(local_dir=local_dir, **_object(record_path.read_bytes()))
    if (ref.run_id, ref.job_id, ref.remote_dir, ref.request_sha256) != (run_id, job_id, remote, request_sha256):
        raise ValueError("Execution receipt disagrees with the original request")
    if request.get("execution_backend", ref.backend) != ref.backend:
        raise ValueError("Execution backend disagrees with the original request")
    return ref


def _new_ref(prepared: PreparedRun, backend: BackendName, target: dict, **kwargs) -> ExecutionRef:
    ref = ExecutionRef(prepared.local_dir, backend, dict(target), prepared.run_id, prepared.job_id,
                       prepared.remote_dir, prepared.request_sha256, **kwargs)
    _check_ref(ref, backend, target)
    with (ref.local_dir / "request.json").open("rb") as stream:
        os.fsync(stream.fileno())
    _write_intent(ref, exclusive=True)
    return ref


def pin_scheduler_id(ref: ExecutionRef, scheduler_id: int) -> ExecutionRef:
    """Persist an ID learned during the original execution, before its manifest."""
    bound = replace(ref, scheduler_id=scheduler_id)
    try:
        _write_intent(bound, exclusive=False)
    except OSError as exc:
        raise SubmissionUncertain("Could not save LSF scheduler ID; reconcile the original execution") from exc
    return bound


def _upload(ref: ExecutionRef, path: str, call, *, wrapper: bool = False) -> None:
    names = ["run", "request.json", "supervisor.py"]
    if wrapper:
        names.append("lsf_wrapper.py")
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as tar:
        for name in names:
            tar.add(ref.local_dir / name, arcname=name)
    parent = shlex.quote(str(PurePosixPath(path).parent))
    destination = shlex.quote(path)
    command = f"umask 077; mkdir -p {parent} && mkdir {destination} && tar -xf - -C {destination}"
    if wrapper:
        guard = shlex.join(["/usr/bin/python3", "-c", _LSF_PATH, path])
        command = f"{guard} && {{ {command}; }}"
    upload = call(command, data=archive.getvalue(), timeout=90)
    log = ref.local_dir / "upload.log"
    log.write_bytes(upload.stdout + upload.stderr)
    if upload.returncode:
        raise RuntimeError(f"Remote upload failed; see {log}")


def _collect(ref: ExecutionRef, path: str, call, script: str, names: tuple[str, ...], limit: int) -> None:
    from .eda import _relative

    allowed = tuple(PurePosixPath(_relative(name)) for name in names)
    command = ["/usr/bin/python3", "-c", script, path, json.dumps(names), str(limit)]
    if ref.backend == "lsf":
        command.append(ref.request_sha256)
    result = call(shlex.join(command), timeout=90)
    if result.returncode:
        raise RuntimeError("Evidence collection failed: " + result.stderr.decode(errors="replace")[-1000:])

    target = ref.local_dir / "evidence"
    with tarfile.open(fileobj=io.BytesIO(result.stdout), mode="r:") as tar:
        members = {}
        remaining = limit
        for member in tar:
            name = PurePosixPath(_relative(member.name))
            if not member.isfile() or name in members or not any(name.is_relative_to(p) for p in allowed):
                raise ValueError("Unexpected member in evidence archive")
            path = target / name
            if path.resolve() != path.absolute():
                raise ValueError("Evidence path crosses a symbolic link")
            remaining -= member.size
            if remaining < 0:
                raise ValueError("Artifact collection exceeds byte budget")
            members[name] = member
        if any(parent in members for name in members for parent in name.parents):
            raise ValueError("Conflicting paths in evidence archive")
        target.mkdir(exist_ok=True)
        for name, member in members.items():
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            with tar.extractfile(member) as stream:
                path.write_bytes(stream.read())


class LocalNativeBackend:
    """Direct local-host execution reusing the exact supervisor and receipt protocol.

    Executes inside `<local_root>/<run_id>/<job_id>/<dir_name>` via detached
    local `subprocess.Popen([sys.executable, "-B", "supervisor.py"])` with zero
    `/usr/bin/ssh` and zero tar-over-SSH overhead.
    """

    def __init__(self, settings, *, emit: Emitter | None = None):
        self.settings = settings
        self.emit = emit

    def _target(self) -> dict:
        return _native_local_target(self.settings)

    def _stage_local(self, ref: ExecutionRef) -> Path:
        exec_dir = Path(ref.remote_dir)
        exec_dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            exec_dir.mkdir(mode=0o700, parents=False, exist_ok=False)
        except FileExistsError as exc:
            raise RuntimeError(f"Local execution directory already exists: {exec_dir}") from exc
        shutil.copytree(ref.local_dir / "run", exec_dir / "run")
        shutil.copyfile(ref.local_dir / "request.json", exec_dir / "request.json")
        shutil.copyfile(ref.local_dir / "supervisor.py", exec_dir / "supervisor.py")
        (ref.local_dir / "upload.log").write_bytes(b"local direct stage complete\n")
        return exec_dir

    def submit(self, prepared: PreparedRun) -> ExecutionRef:
        ref = _new_ref(prepared, "local", self._target())
        exec_dir = self._stage_local(ref)
        if self.emit is not None:
            self.emit("eda_submitted", {"remote_dir": ref.remote_dir, "local_dir": str(ref.local_dir),
                                        "command": list(prepared.command)})
        log = ref.local_dir / "launch.log"
        try:
            with (exec_dir / "supervisor.log").open("wb") as sup_log:
                proc = subprocess.Popen(
                    [sys.executable, "-B", "supervisor.py"],
                    cwd=str(exec_dir),
                    stdin=subprocess.DEVNULL,
                    stdout=sup_log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                    close_fds=True,
                )
            receipt = f"local supervisor pid={proc.pid}\n".encode()
        except OSError as exc:
            receipt = f"Local supervisor launch failed: {exc}\n".encode()
            _launch_log(log, receipt)
            raise BackendUnavailable(f"Local supervisor could not be started: {exc}") from exc
        _launch_log(log, receipt)
        return ref

    def _read_state(self, ref: ExecutionRef) -> dict:
        state_path = Path(ref.remote_dir) / "state.json"
        if state_path.is_symlink() or not state_path.is_file():
            raise StatePending("Local supervisor state is unavailable")
        try:
            return _object(state_path.read_bytes())
        except (OSError, ValueError) as exc:
            raise StatePending("Local supervisor state is unavailable") from exc

    def poll(self, ref: ExecutionRef) -> dict:
        _check_ref(ref, "local", self._target())
        return self._read_state(ref)

    def cancel(self, ref: ExecutionRef) -> None:
        _check_ref(ref, "local", self._target())
        cancel_path = Path(ref.remote_dir) / "cancel.request"
        if cancel_path.is_symlink():
            raise RuntimeError("Cancellation marker is a symbolic link")
        try:
            fd = os.open(cancel_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(b"cancel\n")
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as exc:
            raise RuntimeError("Could not deliver local cancellation; execution outcome remains unknown") from exc

    def collect(self, ref: ExecutionRef, names: tuple[str, ...], byte_limit: int) -> None:
        from .eda import _relative

        _check_ref(ref, "local", self._target())
        root = Path(ref.remote_dir)
        allowed = tuple(PurePosixPath(_relative(name)) for name in names)
        files: dict[PurePosixPath, Path] = {}
        total = 0
        for name in names:
            rel_root = PurePosixPath(_relative(name))
            source = root.joinpath(*rel_root.parts)
            if not source.exists():
                continue
            candidates = sorted(source.rglob("*")) if source.is_dir() else [source]
            for item in candidates:
                if item.is_symlink():
                    raise RuntimeError("refusing symlink artifact: " + str(item))
                if not item.is_file():
                    continue
                rel = PurePosixPath(_relative(item.relative_to(root).as_posix()))
                if rel in files or not any(rel.is_relative_to(p) for p in allowed):
                    continue
                total += item.stat().st_size
                if total > byte_limit:
                    raise ValueError("Artifact collection exceeds byte budget")
                files[rel] = item
        if any(parent in files for rel in files for parent in rel.parents):
            raise ValueError("Conflicting paths in collected evidence")
        target = ref.local_dir / "evidence"
        target.mkdir(exist_ok=True)
        for rel, item in sorted(files.items()):
            dest = target.joinpath(*rel.parts)
            if dest.resolve() != dest.absolute():
                raise ValueError("Evidence path crosses a symbolic link")
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(item, dest)

    def reconcile(self, ref: ExecutionRef, *, cancel_remote: bool = False) -> dict:
        try:
            _check_ref(ref, "local", self._target())
            exec_dir = Path(ref.remote_dir)
            req_path = exec_dir / "request.json"
            if req_path.is_symlink() or not req_path.is_file():
                return _unknown(ref.remote_dir)
            raw = req_path.read_bytes()
            request = _object(raw)
            if (request.get("job_id"), request.get("run_id"), hashlib.sha256(raw).hexdigest()) != (
                ref.job_id, ref.run_id, ref.request_sha256
            ):
                raise ValueError("Execution request identity mismatch")
            if cancel_remote:
                self.cancel(ref)
            try:
                state = self._read_state(ref)
            except StatePending:
                return _unknown(ref.remote_dir)
            if cancel_remote and state.get("state") in _ACTIVE:
                time.sleep(1)
                try:
                    state = self._read_state(ref)
                except StatePending:
                    pass
            return {**state, "remote_dir": ref.remote_dir}
        except _QUERY_ERRORS as exc:
            return _unknown(ref.remote_dir, str(exc))


class LocalSshBackend:
    """The existing SSH, detached supervisor and artifact tar transport."""

    def __init__(self, settings, *, emit: Emitter | None = None):
        self.settings = settings
        self.emit = emit

    def _ssh(self, command, **kwargs):
        from .eda import _ssh

        return _ssh(self.settings, command, **kwargs)

    def submit(self, prepared: PreparedRun) -> ExecutionRef:
        ref = _new_ref(prepared, "local_ssh", _local_target(self.settings))
        _upload(ref, ref.remote_dir, self._ssh)
        if self.emit is not None:
            self.emit("eda_submitted", {"remote_dir": ref.remote_dir, "local_dir": str(ref.local_dir),
                                        "command": list(prepared.command)})
        launch = (f"cd {shlex.quote(ref.remote_dir)} || exit 1; "
                  "nohup /usr/bin/python3 -B supervisor.py </dev/null >supervisor.log 2>&1 &")
        log = ref.local_dir / "launch.log"
        try:
            started = self._ssh("sh -c " + shlex.quote(launch), timeout=30)
            receipt = started.stdout + started.stderr
        except (subprocess.TimeoutExpired, OSError):
            receipt = b"Launch acknowledgement lost; reconciling state, not resubmitting.\n"
        _launch_log(log, receipt)
        return ref

    def poll(self, ref: ExecutionRef) -> dict:
        _check_ref(ref, "local_ssh", _local_target(self.settings))
        return self._read_state(ref, timeout=20)

    def _read_state(self, ref: ExecutionRef, *, timeout: int) -> dict:
        result = self._ssh("cat " + shlex.quote(ref.remote_dir + "/state.json"), timeout=timeout)
        if result.returncode:
            raise StatePending("Remote supervisor state is unavailable")
        return _object(result.stdout)

    def cancel(self, ref: ExecutionRef) -> None:
        _check_ref(ref, "local_ssh", _local_target(self.settings))
        result = self._ssh(f"umask 077; printf '%s\\n' cancel > {shlex.quote(ref.remote_dir + '/cancel.request')}")
        if result.returncode:
            raise RuntimeError("Could not deliver cancellation; remote outcome remains unknown")

    def collect(self, ref: ExecutionRef, names: tuple[str, ...], byte_limit: int) -> None:
        from .eda import _COLLECT

        _check_ref(ref, "local_ssh", _local_target(self.settings))
        _collect(ref, ref.remote_dir, self._ssh, _COLLECT, names, byte_limit)

    def reconcile(self, ref: ExecutionRef, *, cancel_remote: bool = False) -> dict:
        try:
            _check_ref(ref, "local_ssh", _local_target(self.settings))
            script = r'''
import hashlib, json, pathlib, sys
p = pathlib.Path(sys.argv[1])
raw = (p / "request.json").read_bytes()
request = json.loads(raw)
if (request.get("job_id"), request.get("run_id"), hashlib.sha256(raw).hexdigest()) != tuple(sys.argv[2:5]):
    raise ValueError("Execution request identity mismatch")
'''
            if cancel_remote:
                script += "(p/'cancel.request').write_text('cancel\\n')\n"
            script += "print((p/'state.json').read_text())"
            command = shlex.join(["/usr/bin/python3", "-c", script, ref.remote_dir,
                                  ref.job_id, ref.run_id, ref.request_sha256])
            result = self._ssh(command, timeout=30)
            if result.returncode:
                return _unknown(ref.remote_dir)
            state = _object(result.stdout)
            if cancel_remote and state.get("state") in _ACTIVE:
                time.sleep(1)
                try:
                    state = self._read_state(ref, timeout=30)
                except StatePending:
                    pass
            return {**state, "remote_dir": ref.remote_dir}
        except _QUERY_ERRORS as exc:
            return _unknown(ref.remote_dir, str(exc))


# Kept as a standalone program for the submission host's and execution node's
# system Python. The original supervisor remains the process-tree authority.
_LSF_WRAPPER = r'''
import hashlib, json, os, pathlib, re, subprocess, sys

root = pathlib.Path(__file__).resolve().parent
if pathlib.Path.cwd() != root or str(root) != sys.argv[1]:
    sys.exit(125)
jobid = os.environ.get("LSB_JOBID", "")
if not re.fullmatch(r"[1-9][0-9]*", jobid):
    sys.exit(125)

def digest(path):
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
    return sha.hexdigest()

os.umask(0o077)
request_path = root / "request.json"
if request_path.is_symlink() or digest(request_path) != sys.argv[2]:
    sys.exit(125)
request = json.loads(request_path.read_bytes())
for name, expected in request["source_hashes"].items():
    source = root / "run" / name
    if not source.is_relative_to(root / "run") or ".." in source.parts or source.resolve() != source:
        sys.exit(125)
    if digest(source) != expected:
        sys.exit(125)

try:
    started = (root / "lsf.started.json").open("x")
except FileExistsError:
    sys.exit(125)
with started:
    json.dump({"scheduler_id": int(jobid), "request_sha256": sys.argv[2]}, started)
    started.flush()
    os.fsync(started.fileno())

with (root / "supervisor.log").open("wb") as log:
    result = subprocess.run(["/usr/bin/python3", "-B", str(root / "supervisor.py")],
                            stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
if result.returncode:
    sys.exit(125)
state_path = root / "state.json"
state = json.loads(state_path.read_bytes())
# The native supervisor does not list PIDs when it sees cancellation before spawn.
if state.get("state") == "cancelled" and state.get("termination_verified") is True and "pid" not in state:
    state.setdefault("surviving_pids", [])
    temporary = root / "state.tmp"
    temporary.write_text(json.dumps(state))
    temporary.replace(state_path)
if state.get("termination_verified") is not True or state.get("surviving_pids") != []:
    sys.exit(125)
if state.get("state") == "completed" and state.get("returncode") == 0:
    sys.exit(0)
if state.get("state") == "cancelled":
    sys.exit(130)
if state.get("state") == "timed_out":
    sys.exit(124)
code = state.get("returncode")
sys.exit(code if type(code) is int and 1 <= code <= 255 else 125)
'''

_LSF_PATH = r'''
import pathlib, sys
root = pathlib.Path(sys.argv[1])
if root.resolve() != root:
    raise ValueError("Execution directory crosses a symbolic link")
'''

_LSF_REQUEST = r'''
import hashlib, json, stat
def checked(path):
    if path.resolve() != path:
        raise ValueError("Execution path crosses a symbolic link")
    return path
request = checked(root / "request.json")
if not request.is_file() or hashlib.sha256(request.read_bytes()).hexdigest() != sys.argv[-1]:
    raise ValueError("Execution request hash mismatch")
'''

_LSF_RECEIPT = _LSF_PATH + _LSF_REQUEST + r'''
import os
def read(name):
    path = checked(root / name)
    if path.exists():
        if not path.is_file() or path.stat().st_size > 1024 * 1024:
            raise ValueError("Invalid execution receipt")
        return path.read_text()
    return None
os.umask(0o077)
reason = sys.argv[2]
marker = checked(root / "cancel.request")
if reason:
    try:
        with marker.open("x") as stream:
            stream.write(reason + "\n")
    except FileExistsError:
        pass
    print("{}")
    sys.exit(0)
state = read("state.json")
started = read("lsf.started.json")
print(json.dumps({"state": json.loads(state) if state else None,
                  "started": json.loads(started) if started else None,
                  "cancel_reason": (read("cancel.request") or "").strip()}))
'''

_LSF_COLLECT = _LSF_PATH + _LSF_REQUEST + r'''
import tarfile
names=json.loads(sys.argv[2]); limit=int(sys.argv[3])
files={}; total=0
for name in names:
    path=checked(root/name)
    if not path.exists(): continue
    candidates = path.rglob("*") if path.is_dir() else (path,)
    for item in candidates:
        mode=checked(item).lstat().st_mode
        if stat.S_ISDIR(mode): continue
        if not stat.S_ISREG(mode): raise ValueError("Unexpected artifact type")
        rel=item.relative_to(root).as_posix()
        if rel in files: continue
        total+=item.stat().st_size
        if total>limit: raise ValueError("Artifact collection exceeds byte budget; retained remotely")
        files[rel]=item
with tarfile.open(fileobj=sys.stdout.buffer,mode="w|") as tar:
    for rel,item in sorted(files.items()): tar.add(item,arcname=rel,recursive=False)
'''


def _lsf_env(unset: set[str]) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("BSUB_QUIET") and key not in unset}
    return {**env, "LC_ALL": "C", "LSB_EXIT_IF_CWD_NOTEXIST": "Y"}


# Apply the same environment policy on the submission host after SSH login.
_LSF_EXEC = f'''
import json, os, sys
unset = set(json.loads(sys.argv[1]))
for key in tuple(os.environ):
    if key.startswith("BSUB_QUIET") or key in unset:
        del os.environ[key]
os.environ.update(LC_ALL="C", LSB_EXIT_IF_CWD_NOTEXIST="Y")
try:
    os.execvp(sys.argv[2], sys.argv[2:])
except (FileNotFoundError, PermissionError):
    sys.stderr.write({_LSF_EXEC_ERROR!r} + "\\n")
    sys.exit(127)
'''


def _run(argv, *, input, timeout, env):
    return subprocess.run(argv, input=input, timeout=timeout, env=env, capture_output=True)


def _launch_log(path: Path, receipt: bytes) -> None:
    try:
        path.write_bytes(receipt)
    except OSError as exc:
        raise SubmissionUncertain("Could not save launch acknowledgement; reconcile the original execution") from exc


def _job_name(remote: str) -> str:
    return "edastack_" + uuid.uuid5(uuid.NAMESPACE_URL, remote).hex


def _wrapper_argv(ref: ExecutionRef) -> list[str]:
    return ["/usr/bin/python3", "-B", ref.remote_dir + "/lsf_wrapper.py", ref.remote_dir, ref.request_sha256]


def _scheduler_id(value: Any) -> int | None:
    if re.fullmatch(_JOB_ID, str(value)):
        return int(value)
    return None


def _verified_lsf_terminal(ref: ExecutionRef, state: dict) -> bool:
    scheduler_id = state.get("scheduler_id")
    return (type(scheduler_id) is int and scheduler_id > 0 and ref.scheduler_id in (None, scheduler_id)
            and state.get("request_sha256") == ref.request_sha256 and state.get("remote_dir") == ref.remote_dir
            and state.get("termination_verified") is True and state.get("surviving_pids") == []
            and ((state.get("scheduler_status") == "DONE" and state.get("state") == "completed"
                  and type(state.get("returncode")) is int and state["returncode"] == 0)
                 or (state.get("scheduler_status") == "EXIT"
                     and state.get("state") in ("failed", "cancelled", "timed_out"))))


def _reconciliation_index(data_dir: Path, ref: ExecutionRef) -> Path:
    identity = (ref.backend, ref.target, ref.run_id, ref.job_id, ref.remote_dir,
                ref.request_sha256, ref.job_name, ref.submit_user)
    return data_dir / "reconciliation-index" / (digest(identity) + ".json")


def index_reconciliation(data_dir: Path, ref: ExecutionRef, state: dict, receipt_path: Path) -> None:
    """Index a verified control receipt without editing the original execution."""
    if ref.backend != "lsf" or not _verified_lsf_terminal(ref, state):
        return
    if not receipt_path.is_relative_to(data_dir / "runs"):
        return
    atomic_json(_reconciliation_index(data_dir, ref), {
        "path": str(receipt_path.relative_to(data_dir)),
        "sha256": hashlib.sha256(receipt_path.read_bytes()).hexdigest(),
    })


class LsfBackend:
    """LSF command contract with independently selected artifact transport."""

    def __init__(self, settings, *, runner=None, clock=None, sleep=None, emit: Emitter | None = None):
        self.config = settings.lsf
        if self.config is None:
            raise BackendUnavailable("LSF execution settings are unavailable")
        root = remote_root(settings.remote_root)
        if root.startswith("//") or str(PurePosixPath(root)) != root:
            raise ValueError("LSF remote_root must be a canonical POSIX directory")
        self.target = {"remote_root": root,
                       "submit_ssh_alias": self.config.submit_ssh_alias,
                       "shared_root": str(self.config.shared_root) if self.config.shared_root else None,
                       "artifact_ssh_alias": self.config.artifact_ssh_alias}
        self.data_dir = getattr(settings, "data_dir", None)
        self.runner = runner or _run
        self.clock = clock or time.time
        self.sleep = sleep or time.sleep
        self.emit = emit
        self.unset = _LSF_UNSET | {getattr(settings, "upstream_key_env", "DEEPSEEK_API_KEY")}

    def _check(self, ref: ExecutionRef) -> None:
        _check_ref(ref, "lsf", self.target)
        if (ref.job_name != _job_name(ref.remote_dir) or ref.submit_user != self.config.submit_user
                or (ref.scheduler_id is not None and _scheduler_id(ref.scheduler_id) != ref.scheduler_id)
                or type(ref.queue_timeout_seconds) is not int or ref.queue_timeout_seconds < 1
                or type(ref.submitted_at) not in (int, float) or not math.isfinite(ref.submitted_at)):
            raise ValueError("Invalid or mismatched LSF execution identity")

    def _scheduler(self, argv: list[str], *, timeout: int = 30):
        alias = self.config.submit_ssh_alias
        if alias:
            command = shlex.join(["/usr/bin/python3", "-c", _LSF_EXEC, json.dumps(sorted(self.unset)), *argv])
            argv = [*_SSH, alias, command]
        return self.runner(argv, input=None, timeout=timeout, env=_lsf_env(self.unset))

    def _artifact(self, command: str, *, data=None, timeout: int = 30):
        alias = self.config.artifact_ssh_alias
        if alias:
            return self.runner([*_SSH, alias, command], input=data, timeout=timeout, env=None)
        return _run(["/bin/sh", "-c", command], input=data, timeout=timeout, env=None)

    def _artifact_path(self, ref: ExecutionRef) -> str:
        if self.config.shared_root is None:
            return ref.remote_dir
        relative = PurePosixPath(ref.remote_dir).relative_to(self.target["remote_root"])
        return str(self.config.shared_root / relative)

    def submit(self, prepared: PreparedRun) -> ExecutionRef:
        ref = _new_ref(prepared, "lsf", self.target, job_name=_job_name(prepared.remote_dir),
                       submit_user=self.config.submit_user,
                       queue_timeout_seconds=self.config.queue_timeout_seconds)
        (ref.local_dir / "lsf_wrapper.py").write_text(_LSF_WRAPPER)
        _upload(ref, self._artifact_path(ref), self._artifact, wrapper=True)
        argv = ["bsub", "-J", ref.job_name, "-rn", "-cwd", ref.remote_dir,
                "-oo", ref.remote_dir + "/lsf.stdout.log", "-eo", ref.remote_dir + "/lsf.stderr.log",
                "-W", str(math.ceil((prepared.timeout_seconds + 70) / 60))]
        if self.config.queue:
            argv += ["-q", self.config.queue]
        # Artifact staging takes place before the queue budget starts.
        ref = replace(ref, submitted_at=self.clock())
        _write_intent(ref, exclusive=False)
        log = ref.local_dir / "launch.log"
        scheduler_id = None
        try:
            result = self._scheduler([*argv, *_wrapper_argv(ref)])
        except (FileNotFoundError, PermissionError) as exc:
            log.write_text(f"LSF bsub could not be invoked: {exc}\n")
            raise BackendUnavailable("LSF bsub is unavailable") from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            _launch_log(log, f"LSF submission acknowledgement lost: {exc}\n".encode())
        else:
            _launch_log(log, result.stdout + result.stderr)
            if (self.config.submit_ssh_alias and result.returncode == 127 and not result.stdout
                    and result.stderr.strip() == _LSF_EXEC_ERROR.encode()):
                raise BackendUnavailable("LSF bsub is unavailable on the configured submission host")
            stdout = result.stdout.decode(errors="replace").strip()
            stderr = result.stderr.decode(errors="replace").strip()
            match = _BSUB_ACK.fullmatch(stdout)
            if result.returncode == 0 and match:
                scheduler_id = int(match[1])
            elif result.returncode and " is submitted" not in stdout + stderr and _BSUB_REJECTED.fullmatch(
                    (stdout + "\n" + stderr).strip()):
                raise RuntimeError(f"LSF rejected submission; see {log}")

        if scheduler_id is None:
            try:
                record, _ = self._lookup(ref)
                if record is not None:
                    self._files(ref)
                    scheduler_id = record["id"]
            except _QUERY_ERRORS:
                pass
        if scheduler_id is not None:
            ref = pin_scheduler_id(ref, scheduler_id)
        if self.emit is not None:
            try:
                self.emit("eda_submitted", {"remote_dir": ref.remote_dir, "local_dir": str(ref.local_dir),
                                            "command": list(prepared.command), "scheduler_id": scheduler_id})
            except (OSError, RuntimeError) as exc:
                raise SubmissionUncertain("Could not record LSF submission event; reconcile the original execution") from exc
        return ref

    def _lookup(self, ref: ExecutionRef) -> tuple[dict | None, bool]:
        """Return a unique verified job, and distinguish empty results from mismatches."""
        self._check(ref)
        selector = [str(ref.scheduler_id)] if ref.scheduler_id is not None else ["-J", ref.job_name]
        result = self._scheduler(["bjobs", "-a", "-o", _LSF_FIELDS, "-json", *selector], timeout=20)
        if result.returncode:
            message = f"Job <{ref.scheduler_id}> is not found"
            if ref.scheduler_id is not None and message.encode() in (result.stdout.strip(), result.stderr.strip()):
                return None, True
            raise StatePending("LSF scheduler query failed")
        rows = _object(result.stdout).get("RECORDS")
        if not isinstance(rows, list):
            raise ValueError("LSF scheduler response lacks a record list")
        matches = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            scheduler_id = _scheduler_id(row.get("JOBID"))
            if (scheduler_id is None or ref.scheduler_id not in (None, scheduler_id)
                    or row.get("USER") != ref.submit_user or row.get("JOB_NAME") != ref.job_name):
                continue
            command = row.get("COMMAND")
            if not isinstance(command, str) or shlex.split(command) != _wrapper_argv(ref):
                continue
            matches.append({**row, "id": scheduler_id})
        return (matches[0] if len(matches) == 1 else None), not rows

    def _files(self, ref: ExecutionRef, reason: str = "") -> dict:
        command = shlex.join(["/usr/bin/python3", "-c", _LSF_RECEIPT, self._artifact_path(ref),
                              reason, ref.request_sha256])
        result = self._artifact(command, timeout=20)
        if result.returncode:
            raise StatePending("LSF artifact directory could not be verified")
        return _object(result.stdout)

    def _queue_timeout(self, ref: ExecutionRef, row: dict) -> bool:
        return (row["STAT"] in _LSF_QUEUED and row.get("START_TIME") in (None, "", "-")
                and self.clock() - ref.submitted_at >= ref.queue_timeout_seconds)

    def _state(self, ref: ExecutionRef, row: dict) -> dict:
        status = row.get("STAT")
        exit_code = row.get("EXIT_CODE")
        reported_code = int(exit_code) if re.fullmatch(r"-?[0-9]{1,10}", str(exit_code)) else None
        data = {"scheduler_id": row["id"], "scheduler_status": status, "scheduler_exit_code": reported_code,
                "scheduler_exit_reason": row.get("EXIT_REASON"), "scheduler_start_time": row.get("START_TIME"),
                "request_sha256": ref.request_sha256}
        if not isinstance(status, str) or status not in _LSF_ACTIVE | {"DONE", "EXIT"}:
            if ref.scheduler_id is None:
                self._files(ref)
            return _unknown(ref.remote_dir, "LSF scheduler state is unconfirmed", **data)
        files = self._files(ref)
        if status in _LSF_QUEUED:
            return {**data, "state": "preparing", "queued": True, "remote_dir": ref.remote_dir,
                    "termination_verified": False, "queue_timeout": self._queue_timeout(ref, row)}
        if status in {"RUN", "SSUSP"}:
            return {**data, "state": "running", "remote_dir": ref.remote_dir, "termination_verified": False}

        native = files.get("state")
        started = files.get("started")
        if files.get("cancel_reason") == "queue_timeout":
            data["reason"] = "queue_timeout"
        if (not isinstance(native, dict) or native.get("remote_dir") != ref.remote_dir
                or native.get("termination_verified") is not True or native.get("surviving_pids") != []
                or started != {"scheduler_id": row["id"], "request_sha256": ref.request_sha256}):
            return _unknown(ref.remote_dir, "LSF terminal state lacks matching supervisor termination evidence", **data)
        state = native.get("state")
        native_code = native.get("returncode")
        if (status == "DONE" and state == "completed" and type(native_code) is int and native_code == 0
                and (reported_code == 0 or exit_code in (None, "", "-"))):
            return {**native, **data}
        if status == "EXIT" and isinstance(state, str) and state in _LSF_EXIT:
            if state == "cancelled" and data.get("reason") == "queue_timeout":
                native = {**native, "state": "timed_out", "error": "LSF queue timeout"}
            return {**native, **data}
        return _unknown(ref.remote_dir, "LSF scheduler and supervisor disagree on the terminal state", **data)

    def poll(self, ref: ExecutionRef) -> dict:
        try:
            row, _ = self._lookup(ref)
            if row is None:
                return _unknown(ref.remote_dir, "No unique LSF job matches the original submission")
            return self._state(ref, row)
        except (StatePending, OSError, subprocess.TimeoutExpired) as exc:
            return _unknown(ref.remote_dir, str(exc), retryable=True)
        except (ValueError, RuntimeError) as exc:
            return _unknown(ref.remote_dir, str(exc))

    def _cancel(self, ref: ExecutionRef, row: dict) -> None:
        status = row.get("STAT")
        if not isinstance(status, str) or status not in _LSF_ACTIVE:
            return
        reason = "queue_timeout" if self._queue_timeout(ref, row) else "cancel"
        self._files(ref, reason)
        if status in {"RUN", "SSUSP"} or row.get("START_TIME") not in (None, "", "-"):
            # Give the supervisor a chance to stop its owned process tree cooperatively.
            self.sleep(15)
            row, _ = self._lookup(replace(ref, scheduler_id=row["id"]))
            if row is None or not isinstance(row.get("STAT"), str) or row["STAT"] not in _LSF_ACTIVE:
                return
        try:
            self._scheduler(["bkill", str(row["id"])], timeout=20)
        except (OSError, subprocess.TimeoutExpired):
            # A missing acknowledgement says nothing about termination.
            pass

    def cancel(self, ref: ExecutionRef) -> None:
        row, _ = self._lookup(ref)
        if row is None:
            raise StatePending("No unique LSF job matches the cancellation request")
        self._cancel(ref, row)

    def _terminal_snapshot(self, ref: ExecutionRef) -> dict | None:
        path = ref.local_dir / "state.json"
        if path.is_symlink() or not path.is_file():
            return None
        try:
            state = _object(path.read_bytes())
        except (OSError, ValueError):
            return None
        return state if _verified_lsf_terminal(ref, state) else None

    def _reconciled_snapshot(self, ref: ExecutionRef) -> dict | None:
        if self.data_dir is None:
            return None
        try:
            index_path = _reconciliation_index(self.data_dir, ref)
            if index_path.is_symlink():
                return None
            index = _object(index_path.read_bytes())
            path = self.data_dir / index["path"]
            if (path.name != "reconciliation.json" or not path.is_relative_to(self.data_dir / "runs")
                    or path.resolve() != path):
                return None
            raw = path.read_bytes()
            if hashlib.sha256(raw).hexdigest() != index["sha256"]:
                return None
            receipt = _object(raw)
            if receipt["job_id"] == ref.job_id:
                for state in receipt["receipts"]:
                    if isinstance(state, dict) and _verified_lsf_terminal(ref, state):
                        return state
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            pass
        return None

    def reconcile(self, ref: ExecutionRef, *, cancel_remote: bool = False) -> dict:
        try:
            cached = self._reconciled_snapshot(ref) if ref.scheduler_id is None else None
            if cached is not None:
                ref = replace(ref, scheduler_id=cached["scheduler_id"])
            row, empty = self._lookup(ref)
            if row is None:
                snapshot = None
                if empty:
                    snapshot = self._terminal_snapshot(ref) or cached or self._reconciled_snapshot(ref)
                return snapshot or _unknown(ref.remote_dir, "No unique LSF job matches the original submission")
            if cancel_remote and isinstance(row.get("STAT"), str) and row["STAT"] in _LSF_ACTIVE:
                self._cancel(ref, row)
                self.sleep(1)
                return self.poll(replace(ref, scheduler_id=row["id"]))
            return self._state(ref, row)
        except _QUERY_ERRORS as exc:
            return _unknown(ref.remote_dir, str(exc))

    def collect(self, ref: ExecutionRef, names: tuple[str, ...], byte_limit: int) -> None:
        self._check(ref)
        _collect(ref, self._artifact_path(ref), self._artifact, _LSF_COLLECT,
                 (*names, "lsf.stdout.log", "lsf.stderr.log", "lsf.started.json"), byte_limit)


def execution_backend(settings, backend: BackendName | None = None, *, emit: Emitter | None = None) -> ExecutionBackend:
    selected = getattr(settings, "execution_backend", "local_ssh") if backend is None else backend
    if selected == "local":
        return LocalNativeBackend(settings, emit=emit)
    if selected == "local_ssh":
        return LocalSshBackend(settings, emit=emit)
    if selected == "lsf":
        return LsfBackend(settings, emit=emit)
    raise ValueError("Unknown execution backend")
