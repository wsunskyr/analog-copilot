"""Native EDA adapters with owned remote jobs and separate engineering verdicts.

Only the configured native launchers execute EDA. Local bridge code is reused for
PSF parsing; no PDK payload is copied. Each invocation snapshots its inputs and
uses a fresh directory, even when two tools share a conversation or job id.
"""
from __future__ import annotations

import hashlib
from dataclasses import replace
from functools import partial
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import subprocess
import sys
import tarfile
import time
import threading
from typing import Any
import uuid

from .contracts import Observation, ToolContext, ToolDefinition
from .native_resources import CADENCE_DAEMON_STARTER, GUEST_MEMORY_SOURCE, minimum_available_mib
from .execution_backend import (
    BackendUnavailable, ExecutionRef, PreparedRun, StatePending, SubmissionUncertain,
    execution_backend, pin_scheduler_id, remote_root,
)
from .virtuoso_lineage import virtuoso_process_lineage


_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$")
_NATIVE_ERROR = re.compile(r"(?im)^\s*(?:\*\*(?:ERROR|FATAL)\b|(?:Error|Fatal)\s*:|(?:[\w-]+:\s*)?\*[EF],|ERROR\s*\(|FATAL\s*\(|PHYSICAL_GATE_FAIL\b)")
_TEMPLATE = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}")
_PHYSICAL_LOCK = threading.Lock()

# The supervisor owns only its child process tree. Tracking start ticks and UID
# prevents PID reuse or shared GUI processes from becoming cancellation targets.
# run_impl.py creates new sessions for individual EDA stages, so killing only
# the outer SSH connection or the first process group would leak those stages.
_SUPERVISOR = r'''
import json, os, pathlib, signal, subprocess, time, traceback
root = pathlib.Path(__file__).resolve().parent
request = json.loads((root / "request.json").read_text())
uid = os.getuid()
owned = {}
def identity(pid):
    try:
        p = pathlib.Path("/proc") / str(pid)
        if p.stat().st_uid != uid: return None
        parts = (p / "stat").read_text().rsplit(")", 1)[1].split()
        return {"pid": pid, "start": parts[19], "ppid": int(parts[1]),
                "pgid": int(parts[2]), "sid": int(parts[3]), "state": parts[0]}
    except (OSError, IndexError, ValueError): return None
def same(item):
    now = identity(item["pid"])
    return bool(now and now["start"] == item["start"] and now["state"] != "Z")
def scan(root_pid):
    procs = {}
    for p in pathlib.Path("/proc").iterdir():
        if p.name.isdigit():
            i = identity(int(p.name))
            if i: procs[i["pid"]] = i
    roots = {p for p, old in owned.items() if same(old)}
    if root_pid in procs and (root_pid not in owned or same(owned[root_pid])): roots.add(root_pid)
    while True:
        more = {p for p, v in procs.items() if v["ppid"] in roots} - roots
        if not more: break
        roots.update(more)
    for p in roots:
        if p in procs: owned[p] = procs[p]
def write(state):
    state["updated_at"] = time.time()
    temp = root / "state.tmp"
    temp.write_text(json.dumps(state))
    temp.replace(root / "state.json")
def signal_owned(sig):
    # Signal children before parents, retaining all known identities afterwards.
    for item in reversed(list(owned.values())):
        if not same(item): continue
        try:
            if item["pgid"] == item["pid"] == item["sid"]:
                os.killpg(item["pid"], sig)
            else: os.kill(item["pid"], sig)
        except ProcessLookupError: pass
def stop_tree(proc):
    scan(proc.pid)
    signal_owned(signal.SIGTERM)
    until = time.monotonic() + 5
    while time.monotonic() < until and any(same(v) for v in owned.values()):
        time.sleep(0.1)
    signal_owned(signal.SIGKILL)
    try: proc.wait(timeout=5)
    except subprocess.TimeoutExpired: pass
    until = time.monotonic() + 3
    while time.monotonic() < until and any(same(v) for v in owned.values()): time.sleep(0.1)
    return [p for p, v in owned.items() if same(v)]
state = {"state": "preparing", "remote_dir": str(root), "supervisor_pid": os.getpid(),
         "started_at": time.time(), "command": request["command"]}
write(state)
proc = None
try:
    if (root / "cancel.request").exists():
        state.update(state="cancelled", returncode=None, termination_verified=True)
    else:
        with (root / "stdout.log").open("wb") as log:
            env = dict(os.environ, **request.get("env", {}))
            proc = subprocess.Popen(request["command"], cwd=root / "run", env=env,
                                    stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            scan(proc.pid)
            state.update(state="running", pid=proc.pid, process_identity=owned.get(proc.pid))
            write(state)
            begin = time.monotonic()
            reason = None
            while proc.poll() is None:
                scan(proc.pid)
                if (root / "cancel.request").exists(): reason = "cancelled"
                elif time.monotonic() - begin >= request["timeout_seconds"]: reason = "timed_out"
                if reason: break
                time.sleep(0.2)
            if reason:
                survivors = stop_tree(proc)
                state.update(state=reason if not survivors else "unknown", returncode=proc.poll(),
                             termination_verified=not survivors, surviving_pids=survivors)
            else:
                code = proc.wait()
                survivors = [p for p, v in owned.items() if same(v)]
                if survivors: survivors = stop_tree(proc)
                state.update(state="completed" if code == 0 and not survivors else "failed",
                             returncode=code, termination_verified=not survivors, surviving_pids=survivors)
except BaseException:
    survivors = stop_tree(proc) if proc is not None else []
    state.update(state="failed" if not survivors else "unknown", error=traceback.format_exc(),
                 termination_verified=not survivors, surviving_pids=survivors)
state["finished_at"] = time.time()
write(state)
'''

_COLLECT = r'''
import io,json,os,pathlib,stat,sys,tarfile
root=pathlib.Path(sys.argv[1]); names=json.loads(sys.argv[2]); limit=int(sys.argv[3])
files=[]; total=0
for name in names:
    p=root/name
    if not p.exists(): continue
    candidates=sorted(p.rglob("*")) if p.is_dir() else [p]
    for f in candidates:
        if f.is_symlink(): raise RuntimeError("refusing symlink artifact: "+str(f))
        if not f.is_file(): continue
        rel=f.relative_to(root).as_posix()
        if rel in {x[0] for x in files}: continue
        total+=f.stat().st_size
        if total>limit: raise RuntimeError("artifact collection exceeds byte budget; retained remotely")
        files.append((rel,f))
with tarfile.open(fileobj=sys.stdout.buffer,mode="w|") as tar:
    for rel,f in files: tar.add(f,arcname=rel,recursive=False)
'''


def _json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n")
    temp.replace(path)


def _artifact(path: Path, kind: str = "evidence") -> dict:
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(block)
    return {"path": str(path.resolve()), "kind": kind, "bytes": path.stat().st_size,
            "sha256": sha.hexdigest()}


def _number(value: Any, name: str, minimum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be at least {minimum}")
    return float(value)


def _segment(value: str) -> str:
    if not isinstance(value, str) or not _SEGMENT.fullmatch(value) or value in (".", ".."):
        raise ValueError("Expected a safe run identifier")
    return value


def _relative(value: str) -> str:
    p = PurePosixPath(value)
    if not value or p.is_absolute() or ".." in p.parts or not re.fullmatch(r"[A-Za-z0-9_./-]+", value):
        raise ValueError(f"Unsafe relative source path: {value!r}")
    return str(p)


def _top(value: str) -> str:
    if not isinstance(value, str) or not _IDENT.fullmatch(value):
        raise ValueError("Expected a plain HDL identifier")
    return value


def _profile(settings) -> dict:
    explicit = os.environ.get("ANALOG_COPILOT_PROCESS_PROFILE")
    if explicit:
        path = Path(explicit).expanduser().resolve()
    else:
        bridge_root = getattr(settings, "bridge_root", None)
        if not bridge_root:
            raise ValueError(
                "Process profile path is not configured; set ANALOG_COPILOT_PROCESS_PROFILE "
                "or bridge_root in settings."
            )
        profile_name = (
            os.environ.get("ANALOG_COPILOT_DIGITAL_PROFILE")
            or os.environ.get("EDASTACK_DIGITAL_PROFILE")
            or "default.json"
        )
        path = Path(bridge_root) / "profiles" / "processes" / profile_name
    profile = json.loads(path.read_text())
    # The adapter uses one admitted technology profile at a time. A different
    # profile requires re-admitting its physical contracts.
    if profile.get("ssh_alias") != settings.ssh_alias:
        raise ValueError("EDA profile SSH alias differs from configured target")
    return profile


def _ssh(settings, command: str, *, data: bytes | None = None, timeout: int = 30) -> subprocess.CompletedProcess:
    if hasattr(settings, "host_target"):
        return settings.host_target().run_cmd(command, input_bytes=data, timeout=timeout)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", settings.ssh_alias):
        raise ValueError("Expected configured SSH alias")
    return subprocess.run(["/usr/bin/ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                           settings.ssh_alias, command], input=data, capture_output=True, timeout=timeout)


class RemoteJob:
    """One owned execution, immutable source snapshot, and collected evidence."""

    def __init__(self, ctx: ToolContext, label: str):
        self.ctx, self.settings = ctx, ctx.settings
        self.backend_name = getattr(self.settings, "execution_backend", "local_ssh")
        raw_root = (
            getattr(self.settings, "effective_execution_root", self.settings.remote_root)
            if self.backend_name == "local"
            else self.settings.remote_root
        )
        base = remote_root(raw_root)
        self.backend = execution_backend(self.settings, self.backend_name, emit=ctx.emit)
        self.ref: ExecutionRef | None = None
        self.id = _segment(label) + "-" + uuid.uuid4().hex[:12]
        self.local = Path(ctx.work_dir) / self.id
        self.local.mkdir(parents=True, exist_ok=False)
        self.remote = f"{base}/{_segment(ctx.run_id)}/{_segment(ctx.job_id)}/{self.id}"
        self.state: dict = {}

    def _request_cancel(self) -> None:
        if self.ref is None:
            raise RuntimeError("No execution reference to cancel")
        self.backend.cancel(self.ref)

    def run(self, sources: dict[str, str | bytes], command: list[str], *, timeout: int,
            env: dict[str, str] | None = None, collect: tuple[str, ...] = ()) -> dict:
        timeout = int(_number(timeout, "timeout_seconds", 1))
        if timeout > 21600:
            raise ValueError("timeout_seconds exceeds 21600")
        run = self.local / "run"
        run.mkdir()
        snapshots = []
        for name, value in sources.items():
            path = run / _relative(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(value.encode() if isinstance(value, str) else value)
            snapshots.append(_artifact(path, "input"))
        request = {"command": command, "env": env or {}, "timeout_seconds": timeout,
                   "run_id": self.ctx.run_id, "job_id": self.ctx.job_id, "remote_dir": self.remote,
                   "source_hashes": {str(Path(v['path']).relative_to(run)): v['sha256'] for v in snapshots}}
        if self.backend_name in ("lsf", "local"):
            request["execution_backend"] = self.backend_name
        _json(self.local / "request.json", request)
        (self.local / "supervisor.py").write_text(_SUPERVISOR)
        if self.ctx.cancelled():
            self.state = {"state": "cancelled", "termination_verified": True, "started": False}
            _json(self.local / "state.json", self.state)
            return self.state
        digest = hashlib.sha256((self.local / "request.json").read_bytes()).hexdigest()
        prepared = PreparedRun(self.local, self.ctx.run_id, self.ctx.job_id, self.remote, digest,
                               tuple(command), request["env"], timeout)
        try:
            self.ref = self.backend.submit(prepared)
        except BackendUnavailable as exc:
            self.state = {"state": "not_run", "started": False, "termination_verified": True, "error": str(exc)}
            _json(self.local / "state.json", self.state)
            return self.state
        except SubmissionUncertain as exc:
            self.state = {"state": "unknown", "remote_dir": self.remote, "termination_verified": False, "error": str(exc)}
            return self.state

        queue_budget = self.ref.queue_timeout_seconds or 0
        observed_at = time.monotonic()
        confirmation_until = math.inf
        cancel_sent = False
        errors = 0
        while time.monotonic() - observed_at < timeout + 70 + queue_budget and time.monotonic() < confirmation_until:
            try:
                if self.ctx.cancelled() and not cancel_sent:
                    self._request_cancel()
                    cancel_sent = True
                    if queue_budget:
                        confirmation_until = time.monotonic() + 30
                state = self.backend.poll(self.ref)
                retryable = state.pop("retryable", False)
                if self.ref.backend == "lsf" and self.ref.scheduler_id is None and state.get("scheduler_id") is not None:
                    try:
                        self.ref = pin_scheduler_id(self.ref, state["scheduler_id"])
                    except SubmissionUncertain as exc:
                        self.ref = replace(self.ref, scheduler_id=state["scheduler_id"])
                        state["submission_warning"] = str(exc)
                if state.get("state") != self.state.get("state"):
                    self.ctx.emit("eda_state", state)
                self.state = state
                _json(self.local / "state.json", state)
                if retryable:
                    errors += 1
                    if errors >= 3:
                        break
                elif state.get("state") not in ("preparing", "running"):
                    break
                else:
                    errors = 0
                    if state.get("queue_timeout") and not cancel_sent:
                        self._request_cancel()
                        cancel_sent = True
                        confirmation_until = time.monotonic() + 30
            except StatePending:
                errors += 1
                if errors >= 10:
                    break
            except (subprocess.TimeoutExpired, OSError, ValueError, RuntimeError):
                errors += 1
                if errors >= 3:
                    break
            time.sleep(0.5)
        else:
            if not queue_budget or not cancel_sent:
                try:
                    self._request_cancel()
                except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired):
                    pass
        if self.state.get("state") in (None, "preparing", "running"):
            self.state = {**self.state, "state": "unknown", "remote_dir": self.remote,
                          "error": "Remote completion could not be confirmed. Reconcile this directory before retrying.",
                          "termination_verified": False}
        _json(self.local / "state.json", self.state)
        try:
            self.collect(("stdout.log", "supervisor.log", "state.json", *collect))
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired, tarfile.TarError) as exc:
            self.state["collection_error"] = str(exc)
            _json(self.local / "state.json", self.state)
        return self.state

    def collect(self, names: tuple[str, ...], byte_limit: int = 128 * 1024 * 1024) -> None:
        if self.ref is None:
            raise RuntimeError("No execution reference to collect")
        self.backend.collect(self.ref, names, byte_limit)

    def observation(self, summary: str, verification: str = "not_evaluated", **kwargs) -> Observation:
        state = self.state.get("state")
        execution = ("succeeded" if state == "completed" else state if state in ("unknown", "not_run") else
                     "cancelled" if state == "cancelled" and self.state.get("termination_verified") else "failed")
        errors = list(kwargs.pop("errors", []))
        if state not in ("completed", "cancelled"):
            errors.append(self.state.get("error", f"EDA execution {state}"))
        if self.state.get("collection_error"):
            errors.append(self.state["collection_error"])
            verification = "not_evaluated"
        if execution in ("unknown", "cancelled", "not_run"):
            verification = "not_evaluated"
        artifacts = [_artifact(p, "input_manifest" if p.name == "request.json" else "evidence")
                     for p in (self.local / "request.json", self.local / "state.json", self.local / "execution.json") if p.is_file()]
        artifacts += [_artifact(p) for p in sorted((self.local / "evidence").rglob("*")) if p.is_file()]
        data = {"remote_dir": self.remote, "local_dir": str(self.local), "state": self.state,
                **kwargs.pop("data", {})}
        return Observation(execution_status=execution, verification_status=verification, summary=summary,
                           artifacts=artifacts, errors=errors, data=data, **kwargs)


def parse_xcelium(log: str, returncode: int | None, expected_tests: list[str] | None = None) -> dict:
    return parse_digital_log(log, returncode, expected_tests, test_name_pattern=r"[A-Za-z0-9_.-]+")


def parse_digital_log(log: str, returncode: int | None, expected_tests: list[str] | None, *, test_name_pattern: str) -> dict:
    tests: dict[str, str] = {}
    for test, verdict in re.findall(rf"(?m)^[ \t]*TEST[ \t]+({test_name_pattern})[ \t]+(PASS|FAIL)[ \t]*\r?$", log):
        if tests.get(test) != "FAIL":
            tests[test] = verdict
    overall = re.findall(r"(?m)^[ \t]*TEST_RESULT:[ \t]*(PASS|FAIL)[ \t]*\r?$", log)
    errors = [line for line in log.splitlines() if _NATIVE_ERROR.search(line)]
    missing = sorted(set(expected_tests or []) - set(tests))
    failed = sorted(k for k, v in tests.items() if v != "PASS")
    passed = returncode == 0 and bool(overall) and all(v == "PASS" for v in overall) and not errors and not missing and not failed and "TC_FAIL" not in log
    return {"passed": passed, "tests": tests, "overall_markers": overall, "missing_tests": missing,
            "failed_tests": failed, "native_errors": errors,
            "test_protocol": "Print TEST <test_id> PASS or TEST <test_id> FAIL on its own line, then TEST_RESULT: PASS or TEST_RESULT: FAIL. Never remove expected tests to pass."}


def digital_result_errors(verdict: dict) -> list[str]:
    errors = list(verdict["native_errors"])
    for field, label in (("failed_tests", "Failed tests"), ("missing_tests", "Missing tests")):
        if verdict[field]:
            errors.append(f"{label}: {', '.join(verdict[field])}")
    if "FAIL" in verdict["overall_markers"]:
        errors.append("TEST_RESULT: FAIL")
    elif not verdict["overall_markers"]:
        errors.append("Missing TEST_RESULT marker")
    return errors


def _digital_sources(args: dict, settings, *, rtl_only: bool = False) -> tuple[dict[str, str], str, list[str]]:
    sources = args.get("sources")
    if args.get("source_ref"):
        from .state import digest, identifier
        if sources is not None:
            raise ValueError("Choose sources or source_ref, not both")
        ref = args["source_ref"]
        design, revision = identifier(ref["design"]), identifier(ref["sha256"])
        path = settings.data_dir / "designs" / design / "files" / (revision + ".json")
        bundle = json.loads(path.read_text())
        if bundle.get("sha256") != revision or digest(bundle["content"]) != revision:
            raise ValueError("Saved source revision hash mismatch")
        sources = bundle["content"]
    if sources is None:
        raise ValueError("Caller-provided HDL sources (or source_ref) and explicit top are required")
    if not args.get("top"):
        raise ValueError("Custom sources require explicit top")
    top = args["top"]
    expected = args.get("expected_tests", [])
    if not isinstance(sources, dict) or not sources or len(sources) > 50:
        raise ValueError("sources must contain 1–50 text files")
    checked = {}
    for name, content in sources.items():
        name = _relative(name)
        if Path(name).suffix not in (".v", ".sv", ".vh", ".svh") or not isinstance(content, str):
            raise ValueError("HDL sources must be textual .v/.sv/.vh/.svh files")
        checked[name] = content
    if sum(len(v.encode()) for v in checked.values()) > 2_000_000:
        raise ValueError("HDL source bundle exceeds 2 MB")
    return checked, _top(top), expected


def digital(args: dict, ctx: ToolContext, *, compile_only: bool) -> Observation:
    profile = _profile(ctx.settings)
    sources, top, expected = _digital_sources(args, ctx.settings)
    job = RemoteJob(ctx, "digital-compile" if compile_only else "digital-simulate")
    home = profile["remote_home"]
    command = [home + "/bin/cadence-shell", profile["launchers"]["xrun"], "-64bit", "-sv", "-timescale", "1ns/1ps"]
    if compile_only:
        command.append("-elaborate")
    command += ["-top", top, *[n for n in sources if Path(n).suffix in (".v", ".sv")]]
    state = job.run(sources, command, timeout=args.get("timeout_seconds", 300))
    log_path = job.local / "evidence/stdout.log"
    log = log_path.read_text(errors="replace") if log_path.exists() else ""
    if compile_only:
        errors = [line for line in log.splitlines() if _NATIVE_ERROR.search(line)]
        verdict = {"passed": state.get("state") == "completed" and not errors,
                   "scope": "Xcelium compile/elaboration only"}
    else:
        verdict = parse_xcelium(log, state.get("returncode"), expected)
        errors = digital_result_errors(verdict)
    verification = "passed" if verdict["passed"] else "failed"
    if not compile_only and state.get("state") != "completed":
        verification = "not_evaluated"
    return job.observation("Xcelium elaboration completed" if compile_only else "Xcelium simulation evaluated", verification,
                           metrics=verdict, errors=errors, data={"top": top, "expected_tests": expected})


def synthesize(args: dict, ctx: ToolContext) -> Observation:
    profile = _profile(ctx.settings)
    sources, top, _ = _digital_sources(args, ctx.settings, rtl_only=True)
    period = _number(args.get("period_ns", 10.0), "period_ns", 0.01)
    cores = int(_number(args.get("cores", 1), "cores", 1))
    if cores > 2:
        raise ValueError("This admitted backend supports at most two workers")
    clock_port = _top(args.get("clock_port", "clk"))
    tcl = args.get("tcl") or args.get("synthesis_tcl")
    if not isinstance(tcl, str) or not tcl.strip():
        raise ValueError("Synthesis requires a caller-provided tcl script")
    sources["synthesis.tcl"] = tcl
    sources["profile.json"] = json.dumps(profile)
    job = RemoteJob(ctx, "digital-synthesize")
    env = {"FLOW_ROOT": job.remote + "/run", "TOP": top, "PERIOD_NS": str(period), "CLOCK_PORT": clock_port,
           "FLOW_CORES": str(cores), "GENUS_TIMING_LIB": profile["paths"]["LIB_DEFAULT"],
           "RTL_FILES": " ".join(n for n in sources if Path(n).suffix in (".v", ".sv"))}
    command = [profile["remote_home"] + "/bin/cadence-shell", profile["launchers"]["genus"], "-no_gui", "-batch", "-files", "synthesis.tcl"]
    state = job.run(sources, command, timeout=args.get("timeout_seconds", 900), env=env,
                    collect=("run/reports", "run/outputs/genus"))
    log_file = job.local / "evidence/stdout.log"
    log = log_file.read_text(errors="replace") if log_file.exists() else ""
    output = job.local / "evidence/run/outputs/genus"
    complete = all((output / (top + ext)).is_file() and (output / (top + ext)).stat().st_size for ext in (".mapped.v", ".sdc"))
    passed = state.get("state") == "completed" and "FLOW_RESULT: GENUS_PASS" in log and not _NATIVE_ERROR.search(log) and complete
    return job.observation("Genus mapped synthesis evaluated", "passed" if passed else "failed",
                           metrics={"mapped_artifacts_present": bool(complete), "period_ns": period},
                           data={"scope": "Mapped synthesis with explicit single-clock demo constraints; not timing signoff"})


def implement(args: dict, ctx: ToolContext) -> Observation:
    profile = _profile(ctx.settings)
    sources, tb_top, expected = _digital_sources(args, ctx.settings)
    if not args.get("design_top"):
        raise ValueError("design_top is required for physical implementation")
    top = _top(args["design_top"])
    rtl_files = args.get("rtl_files", [n for n in sources if not Path(n).name.startswith("tb_") and Path(n).suffix in (".v", ".sv")])
    if not args.get("tb_file"):
        raise ValueError("tb_file is required for physical implementation")
    tb_file = _relative(args["tb_file"])
    if not rtl_files or tb_file not in sources or any(n not in sources for n in rtl_files):
        raise ValueError("rtl_files/tb_file must name supplied HDL files")
    cores = int(_number(args.get("cores", 1), "cores", 1))
    if cores > 2:
        raise ValueError("This admitted physical flow supports at most two workers")
    utilization = _number(args.get("utilization", 0.5), "utilization", 0.2)
    if utilization > 0.7:
        raise ValueError("utilization exceeds admitted small-block range")
    design = {"top": top, "rtl": rtl_files, "tb": tb_file, "tb_top": tb_top,
              "clock_port": _top(args.get("clock_port", "clk")), "period_ns": _number(args.get("period_ns", 10), "period_ns", 0.01),
              "utilization": utilization, "cores": cores, "run_lvs": args.get("run_lvs", True), "variant": "edastack"}
    flow_scripts = args.get("flow_scripts")
    if not isinstance(flow_scripts, dict) or not flow_scripts:
        raise ValueError("Physical implementation requires caller-provided flow_scripts (e.g. tcl and runner scripts)")
    for rel_name, content in flow_scripts.items():
        name = _relative(rel_name)
        if not isinstance(content, str):
            raise ValueError("flow_scripts entries must be textual files")
        if name in sources:
            raise ValueError("Source path conflicts with physical flow package")
        sources[name] = content
    sources.update({"profile.json": json.dumps(profile), "design.json": json.dumps(design)})
    job = RemoteJob(ctx, "digital-implement")
    job.run(sources, ["/usr/bin/python3", "-B", "run_impl.py", "--run", job.remote + "/run"],
            timeout=args.get("timeout_seconds", 14400), collect=("run/logs", "run/results.json"))
    result_file = job.local / "evidence/run/results.json"
    result = json.loads(result_file.read_text()) if result_file.exists() else {}
    findings = result.get("findings", [])
    test_checks = []
    for path in (job.local / "evidence/run/logs").glob("*.log"):
        if path.stem in ("rtl_sim", "gls_mapped", "gls_post", "sim_rtl", "sim_mapped", "sim_post"):
            stage = result.get("stages", {}).get(path.stem, {})
            test_checks.append(parse_xcelium(path.read_text(errors="replace"), stage.get("returncode"), expected))
    bad_tests = any(not v["passed"] for v in test_checks)
    verdict = "failed" if findings or bad_tests or result.get("status") != "COMPLETE" else "partial"
    return job.observation("Small-block physical flow collected; inspect engineering findings", verdict,
                           metrics=result.get("metrics", {}), data={"result": result, "test_checks": test_checks,
                           "scope": "Small standard-cell block physical flow, not full-chip signoff; raw findings retained"})


def _render_netlist(template: str, parameters: dict) -> str:
    values = {k: _number(v, f"parameter {k}") for k, v in parameters.items()}
    missing = sorted(set(_TEMPLATE.findall(template)) - set(values))
    if missing:
        raise ValueError("Missing netlist template parameters: " + ", ".join(missing))
    return _TEMPLATE.sub(lambda m: format(values[m.group(1)], ".12g"), template)


def _crossing(time_values: list[float], signal: list[float], level: float, *, after: float = -math.inf) -> float:
    for i in range(1, len(time_values)):
        if time_values[i] < after:
            continue
        left, right = signal[i - 1], signal[i]
        if left <= level < right or left < level <= right:
            value = time_values[i - 1] + (time_values[i] - time_values[i - 1]) * (level - left) / (right - left)
            if value >= after:
                return value
    raise ValueError(f"No rising crossing at {level} after {after}")


def measure_transient(data: dict, measurements: list[dict]) -> dict[str, float]:
    t = data.get("time", data.get("TIME"))
    if not isinstance(t, list) or len(t) < 2:
        raise ValueError("Missing transient time vector")
    t = [_number(v, "time") for v in t]
    if any(b <= a for a, b in zip(t, t[1:])):
        raise ValueError("Transient time vector must increase strictly")
    output = {}
    for request in measurements:
        name = _top(request["name"])
        raw = data.get(request["signal"])
        if not isinstance(raw, list) or len(raw) != len(t):
            raise ValueError(f"Missing or incomplete signal {request['signal']}")
        values = [_number(v, request["signal"]) for v in raw]
        kind = request.get("kind", "final")
        if kind == "final": value = values[-1]
        elif kind == "min": value = min(values)
        elif kind == "max": value = max(values)
        elif kind == "mean": value = sum(values) / len(values)
        elif kind == "peak_to_peak": value = max(values) - min(values)
        elif kind == "crossing_time":
            value = _crossing(t, values, _number(request["level"], "level"), after=request.get("after", -math.inf))
        elif kind == "delay":
            reference = data.get(request["reference_signal"])
            if not isinstance(reference, list) or len(reference) != len(t):
                raise ValueError("Missing reference signal")
            reference = [_number(v, "reference signal") for v in reference]
            start = _crossing(t, reference, _number(request.get("reference_level", 0.5), "reference_level"))
            value = _crossing(t, values, _number(request["level"], "level"), after=start) - start
        else:
            raise ValueError(f"Unsupported measurement kind: {kind}")
        if name in output:
            raise ValueError("Duplicate measurement name")
        output[name] = value
    return output


def judge_metrics(metrics: dict, specs: dict) -> tuple[bool, dict, float]:
    checks, loss = {}, 0.0
    for name, spec in specs.items():
        if name not in metrics:
            raise ValueError(f"Required metric missing: {name}")
        value = _number(metrics[name], name)
        if not isinstance(spec, dict) or not any(k in spec for k in ("min", "max", "target")):
            raise ValueError(f"Metric {name} requires min/max/target")
        low = _number(spec["min"], "min") if "min" in spec else -math.inf
        high = _number(spec["max"], "max") if "max" in spec else math.inf
        if "target" in spec:
            target = _number(spec["target"], "target")
            tol = max(_number(spec.get("atol", 0), "atol", 0), abs(target) * _number(spec.get("rtol", 0.05), "rtol", 0))
            low, high = max(low, target - tol), min(high, target + tol)
            loss += abs(value - target) / max(abs(target), tol, 1e-30)
        else:
            scale = max(abs(x) for x in (low, high) if math.isfinite(x)) or 1.0
            loss += max(0.0, low - value, value - high) / scale
        if low > high:
            raise ValueError(f"Inconsistent bounds for {name}")
        passed = low <= value <= high
        checks[name] = {"value": value, "min": low if math.isfinite(low) else None,
                        "max": high if math.isfinite(high) else None, "unit": spec.get("unit"), "passed": passed}
    return bool(checks) and all(v["passed"] for v in checks.values()), checks, loss


def _analog_config(args: dict, settings) -> tuple[str, dict, list, dict]:
    del settings
    template = args.get("netlist")
    if not isinstance(template, str) or not template.strip():
        raise ValueError("Caller-provided Spectre netlist is required")
    if len(template.encode()) > 1_000_000:
        raise ValueError("Netlist exceeds 1 MB")
    params = args.get("parameters") or {}
    measurements = args.get("measurements") or []
    specs = args.get("specs") or {}
    if not measurements:
        raise ValueError("Custom netlists require explicit measurements")
    return template, params, measurements, specs


def _parse_psf(settings, raw_dir: Path, output: Path) -> dict:
    python = (
        settings.resolved_bridge_python()
        if hasattr(settings, "resolved_bridge_python")
        else Path(getattr(settings, "bridge_python", None) or sys.executable)
    )
    source = (
        settings.resolved_bridge_src()
        if hasattr(settings, "resolved_bridge_src")
        else (Path(settings.bridge_src) if getattr(settings, "bridge_src", None) else None)
    )
    if source is None or not Path(source).is_dir():
        raise ValueError("External Virtuoso bridge source (bridge_src) is not configured for PSF parsing")
    script = ("import json,sys; from pathlib import Path; "
              "from virtuoso_bridge.spectre.parsers import parse_psf_ascii_directory; "
              "d=parse_psf_ascii_directory(Path(sys.argv[1])); "
              "Path(sys.argv[2]).write_text(json.dumps(d,allow_nan=False,default=lambda v: {'real':v.real,'imag':v.imag}))")
    result = subprocess.run([str(python), "-B", "-c", script, str(raw_dir), str(output)],
                            env=dict(os.environ, PYTHONPATH=str(source), PYTHONDONTWRITEBYTECODE="1"),
                            capture_output=True, timeout=60)
    if result.returncode:
        raise ValueError("PSF parser failed: " + result.stderr.decode(errors="replace")[-1000:])
    data = json.loads(output.read_text())
    if not data:
        raise ValueError("PSF parser returned no signals")
    return data


def analog(args: dict, ctx: ToolContext) -> Observation:
    profile = _profile(ctx.settings)
    template, params, measurements, specs = _analog_config(args, ctx.settings)
    netlist = _render_netlist(template, params)
    includes = args.get("include_files", {})
    if not isinstance(includes, dict) or any(not isinstance(v, str) for v in includes.values()):
        raise ValueError("include_files must map relative paths to text")
    sources = {_relative(k): v for k, v in includes.items()}
    if "tb.scs" in sources:
        raise ValueError("include file conflicts with tb.scs")
    sources["tb.scs"] = netlist
    sources["measurement_contract.json"] = json.dumps({"parameters": params, "measurements": measurements, "specs": specs})
    job = RemoteJob(ctx, "analog-simulate")
    threads = int(_number(args.get("threads", 1), "threads", 1))
    if threads > 2:
        raise ValueError("This initial plugin allows at most two Spectre threads")
    mode = args.get("mode", "spectre")
    mode_flags = {"spectre": [], "aps": ["+aps"], "ax": ["+preset=ax"], "cx": ["+preset=cx"]}
    if mode not in mode_flags:
        raise ValueError("Unsupported Spectre mode")
    command = [profile["remote_home"] + "/bin/cadence-shell", profile["launchers"]["spectre"],
               *mode_flags[mode], f"+mt={threads}", "+lqtimeout", "60", "-format", "psfascii", "-raw", "tb.raw", "+log", "spectre.log", "tb.scs"]
    state = job.run(sources, command, timeout=args.get("timeout_seconds", 180), collect=("run/spectre.log", "run/tb.raw"))
    if state.get("state") != "completed" or state.get("collection_error"):
        return job.observation("Spectre did not complete with collectable evidence")
    log_paths = [job.local / "evidence/stdout.log", job.local / "evidence/run/spectre.log"]
    logs = "\n".join(p.read_text(errors="replace") for p in log_paths if p.exists())
    if _NATIVE_ERROR.search(logs) or re.search(r"(?i)fatal error|failed to converge|convergence failed", logs):
        job.state.update(state="failed", error="Spectre reported a native fatal/convergence error")
        return job.observation("Spectre native error detected")
    raw = job.local / "evidence/run/tb.raw"
    parsed_file = job.local / "waveforms.json"
    metrics = {}
    try:
        data = _parse_psf(ctx.settings, raw, parsed_file)
        metrics = measure_transient(data, measurements)
        passed, checks, loss = judge_metrics(metrics, specs)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        obs = job.observation("Spectre completed with invalid measurement or specification evidence", "failed",
                              metrics=metrics, errors=[str(exc)])
        if parsed_file.is_file():
            obs.artifacts.append(_artifact(parsed_file, "waveform"))
        return obs
    _json(job.local / "measurements.json", {"metrics": metrics, "checks": checks, "objective_loss": loss, "parameters": params})
    failed_specs = {name: check for name, check in checks.items() if not check["passed"]}
    obs = job.observation("Spectre native waveforms measured", "passed" if passed else "failed" if specs else "not_evaluated",
                          metrics=metrics, errors=[f"Spec failed: {name}={check['value']} outside its limits"
                                                   for name, check in failed_specs.items()],
                          data={"checks": checks, "failed_specs": failed_specs, "objective_loss": loss, "parameters": params,
                          "scope": "Standalone Spectre transient; supplied circuit fidelity only"})
    obs.artifacts += [_artifact(parsed_file, "waveform"), _artifact(job.local / "measurements.json", "measurement")]
    return obs


def _validate_specs(specs: Any) -> None:
    if not isinstance(specs, dict) or not specs:
        raise ValueError("Optimization requires non-empty metric specs")
    for name, spec in specs.items():
        if not isinstance(spec, dict) or not any(k in spec for k in ("min", "max", "target")):
            raise ValueError(f"Metric {name} requires min/max/target")
        low = _number(spec["min"], f"{name}.min") if "min" in spec else -math.inf
        high = _number(spec["max"], f"{name}.max") if "max" in spec else math.inf
        if "target" in spec:
            target = _number(spec["target"], f"{name}.target")
            tol = max(_number(spec.get("atol", 0), f"{name}.atol", 0), abs(target) * _number(spec.get("rtol", 0.05), f"{name}.rtol", 0))
            low, high = max(low, target - tol), min(high, target + tol)
        if low > high:
            raise ValueError(f"Inconsistent bounds for {name}")


def optimize(args: dict, ctx: ToolContext) -> Observation:
    template, initial, measurements, specs = _analog_config(args, ctx.settings)
    bounds = args.get("bounds", {"R_OHM": [500, 2000], "C_F": [0.5e-12, 2e-12]})
    if not specs or not isinstance(bounds, dict) or not bounds or len(bounds) > 6:
        raise ValueError("Optimization requires metric specs and 1–6 bounded parameters")
    _validate_specs(specs)
    ranges = {}
    for key, pair in bounds.items():
        _top(key)
        if key not in set(_TEMPLATE.findall(template)):
            raise ValueError(f"Bounded parameter {key} is not used by the netlist template")
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError("Each parameter bound needs [low, high]")
        low, high = (_number(pair[0], f"{key} lower bound"), _number(pair[1], f"{key} upper bound"))
        if low >= high:
            raise ValueError(f"Parameter {key} lower bound ({low}) must be strictly below upper bound ({high})")
        if not math.isfinite(high - low):
            raise ValueError(f"Parameter {key} bound span overflows finite arithmetic")
        ranges[key] = (low, high)
    raw_budget = _number(args.get("max_evaluations", 9), "max_evaluations", 1)
    if raw_budget != int(raw_budget):
        raise ValueError("max_evaluations must be an integer")
    budget = int(raw_budget)
    if budget > 50:
        raise ValueError("max_evaluations exceeds 50")
    current = dict(initial)
    for key, (low, high) in ranges.items():
        current[key] = _number(current.get(key, (low + high) / 2), key)
        if not low <= current[key] <= high:
            raise ValueError(f"Initial {key} is outside its bounds")
    history, artifacts, seen = [], [], set()
    best = None
    radius = 0.25
    candidates = [dict(current)]
    searched_neighborhood = False
    surrogate_rejected = False
    while len(history) < budget and not ctx.cancelled():
        if not candidates:
            if searched_neighborhood:
                radius *= 0.5
            if radius < 1e-6:
                break
            center = best["parameters"] if best else current
            for key, (low, high) in ranges.items():
                for direction in (-1, 1):
                    candidate = dict(center)
                    candidate[key] = min(high, max(low, center[key] + direction * radius * (high - low)))
                    candidates.append(candidate)
            searched_neighborhood = True
        point = candidates.pop(0)
        identity = json.dumps(point, sort_keys=True)
        if identity in seen:
            continue
        seen.add(identity)
        eval_args = {k: v for k, v in args.items() if k in ("timeout_seconds", "threads", "mode", "include_files")}
        eval_args.update(netlist=template, parameters=point, measurements=measurements, specs=specs)
        ctx.emit("optimization_evaluate", {"iteration": len(history) + 1, "parameters": point})
        obs = analog(eval_args, ctx)
        artifacts.extend(obs.artifacts)
        obs_data = obs.data if isinstance(obs.data, dict) else {}
        is_surrogate = bool(
            obs_data.get("surrogate")
            or obs_data.get("is_surrogate")
            or obs_data.get("proxy")
            or obs_data.get("predicted")
            or obs.evidence_level == "surrogate"
        )
        raw_loss = obs_data.get("objective_loss") if (obs.execution_status == "succeeded" and obs.metrics and not is_surrogate) else None
        loss = (
            float(raw_loss)
            if isinstance(raw_loss, (int, float)) and not isinstance(raw_loss, bool) and math.isfinite(float(raw_loss))
            else None
        )
        row_errors = list(obs.errors)
        row_verif = obs.verification_status
        if is_surrogate:
            surrogate_rejected = True
            row_verif = "failed"
            row_errors.append("Surrogate/proxy prediction cannot be promoted as a verified measurement")
        row = {
            "iteration": len(history) + 1,
            "parameters": point,
            "execution_status": obs.execution_status,
            "verification_status": row_verif,
            "evidence_level": obs.evidence_level,
            "metrics": {} if is_surrogate else obs.metrics,
            "checks": {} if is_surrogate else obs_data.get("checks", {}),
            "loss": loss,
            "remote_dir": obs_data.get("remote_dir"),
            "errors": row_errors,
            **({"rejected_surrogate": True} if is_surrogate else {}),
        }
        history.append(row)
        if loss is not None and (best is None or loss < best["loss"]):
            best = row
            # First-improvement coordinate search: keep step size while making
            # progress, shrink only after a complete unsuccessful neighborhood.
            candidates = []
            searched_neighborhood = False
        _json(Path(ctx.work_dir) / "optimization.json", {"algorithm": "bounded coordinate search", "history": history, "best": best,
                                                        "budget": budget, "source_template_sha256": hashlib.sha256(template.encode()).hexdigest()})
        if (not is_surrogate and obs.verification_status == "passed") or obs.execution_status in ("cancelled", "unknown", "not_run"):
            break
    path = Path(ctx.work_dir) / "optimization.json"
    if not path.exists():
        _json(path, {"algorithm": "bounded coordinate search", "history": history, "best": None, "budget": budget})
    requested = ctx.cancelled()
    cancelled = (requested and not history) or bool(history and history[-1]["execution_status"] == "cancelled")
    cancelled = cancelled or bool(requested and history and history[-1]["execution_status"] == "succeeded")
    unknown = bool(history and history[-1]["execution_status"] == "unknown")
    not_run = not best and bool(history and history[-1]["execution_status"] == "not_run")
    if best:
        verification = best["verification_status"]
        if verification != "passed" and (unknown or cancelled):
            verification = "partial"
    elif unknown or cancelled or not_run:
        verification = "not_evaluated"
    elif history:
        verification = "failed"
    else:
        verification = "not_evaluated"
    errors = list(best["errors"]) if best else []
    if unknown:
        errors = history[-1]["errors"] or ["Spectre execution could not be confirmed"]
    elif not_run:
        errors = history[-1]["errors"]
    elif not best and not cancelled:
        errors = ["Surrogate/proxy prediction cannot be promoted as a verified measurement"] if surrogate_rejected else (
            history[-1]["errors"] if history and history[-1]["errors"] else ["No valid native evaluation"]
        )
    evidence_level = best["evidence_level"] if best else "administrative"
    opt_artifact = _artifact(path, "optimization")
    all_artifacts = [*artifacts, opt_artifact]
    if len(all_artifacts) > 12:
        # Keep the full optimization ledger on disk (optimization.json) and expose a bounded
        # MCP artifact list so multi-evaluation runs do not exceed tool-output truncation limits.
        kept_artifacts = [*all_artifacts[:4], *all_artifacts[-7:], opt_artifact]
        seen_paths: set[str] = set()
        compact_artifacts = []
        for art in kept_artifacts:
            key = str(art.get("path") or art.get("sha256") or id(art))
            if key not in seen_paths:
                seen_paths.add(key)
                compact_artifacts.append(art)
    else:
        compact_artifacts = all_artifacts
    data_payload = {
        "best": best,
        "history": history,
        "algorithm": "bounded coordinate search",
        "budget": budget,
        "evaluations_count": len(history),
        "total_artifact_count": len(all_artifacts),
        "optimization_ledger_path": str(path),
        "cancel_requested": requested,
        "cancel_confirmed": cancelled,
        "surrogate_rejected": surrogate_rejected,
    }
    if len(history) > 8:
        from .sizing import compact_optimize_payload

        data_payload = compact_optimize_payload(data_payload)
    return Observation(execution_status=("unknown" if unknown else "cancelled" if cancelled else
                                         "succeeded" if best else "not_run" if not_run else "failed"),
                       verification_status=verification,
                       evidence_level=evidence_level,
                       summary=f"Native Spectre optimization evaluated {len(history)} points",
                       metrics=best["metrics"] if best else {}, artifacts=compact_artifacts,
                       data=data_payload,
                       errors=errors)


def _call_managed_status(managed_status_fn, ctx: ToolContext, *, profile: str | None = None, pdk: str | None = None):
    """Invoke managed_status with optional profile/pdk while staying compatible with 1-arg test stubs."""
    import inspect

    if profile is None and pdk is None:
        return managed_status_fn(ctx)
    try:
        sig = inspect.signature(managed_status_fn)
    except (TypeError, ValueError):
        return managed_status_fn(ctx)
    kwargs = {}
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    if profile is not None and (has_var_kw or "profile" in sig.parameters):
        kwargs["profile"] = profile
    if pdk is not None and (has_var_kw or "pdk" in sig.parameters):
        kwargs["pdk"] = pdk
    return managed_status_fn(ctx, **kwargs)


def _normalize_preflight_pdk(pdk: str | None) -> str | None:
    if not isinstance(pdk, str) or not pdk.strip():
        return None
    key = pdk.strip().casefold()
    try:
        from .pdk_profile import list_pdk_profiles
        for pdk_id in list_pdk_profiles():
            if pdk_id.casefold() == key:
                return pdk_id.casefold()
    except Exception:
        pass
    return key


def preflight(args: dict, ctx: ToolContext, *, digital: bool = False) -> Observation:
    from .bootstrap_probe import capability_profile, query_attached_virtuoso

    digital = digital or args.get("domain") == "digital"
    spectre_only = not digital and args.get("domain") == "spectre"
    settings = ctx.settings
    all_managed_profiles = {} if (digital or spectre_only) else dict(getattr(settings, "virtuoso_managed_profiles", {}) or {})
    default_profile_name = getattr(settings, "virtuoso_bridge_profile", None)
    requested_profile = args.get("profile") if isinstance(args.get("profile"), str) and args.get("profile").strip() else None
    requested_pdk = _normalize_preflight_pdk(args.get("pdk"))

    selected_profile_name = None
    managed = None
    if all_managed_profiles:
        if requested_profile and requested_profile in all_managed_profiles:
            selected_profile_name = requested_profile
            managed = all_managed_profiles[requested_profile]
        elif requested_pdk:
            for prof_name, cfg in all_managed_profiles.items():
                if _normalize_preflight_pdk(cfg.get("pdk")) == requested_pdk:
                    selected_profile_name = prof_name
                    managed = cfg
                    break
        if managed is None and default_profile_name in all_managed_profiles:
            selected_profile_name = default_profile_name
            managed = all_managed_profiles[default_profile_name]

    bootstrapped = managed and getattr(settings, "managed_bridge_dir", None) is not None
    generation = None
    physical = args.get("scope", "smoke") == "physical"
    if managed:
        from .managed_workspace import SITE_VIRTUOSO
        from .pdk_registry import get_pdk_config
        from .virtuoso_adapter import managed_status

        if requested_profile or requested_pdk or len(all_managed_profiles) <= 1:
            if requested_profile or requested_pdk:
                generation = _call_managed_status(managed_status, ctx, profile=selected_profile_name, pdk=requested_pdk)
            else:
                generation = _call_managed_status(managed_status, ctx)
            if generation is not None:
                status_val = generation.data.get("generation_status")
                prof_label = generation.data.get("profile") or selected_profile_name
                active_profiles = [prof_label] if prof_label and status_val in {"active", "unbound", "starting"} else []
                generation.data.setdefault("active_managed_profiles", active_profiles)
        else:
            # Probe all configured managed profiles so an active non-default PDK
            # session (e.g. local_managed_pdk) is reported instead of falsely
            # claiming "idle" when only the default profile is idle.
            ordered_profiles = []
            if selected_profile_name in all_managed_profiles:
                ordered_profiles.append(selected_profile_name)
            for prof_name in sorted(all_managed_profiles):
                if prof_name not in ordered_profiles:
                    ordered_profiles.append(prof_name)

            profile_observations: dict[str, Observation] = {}
            managed_profiles_summary: dict[str, dict] = {}
            for prof_name in ordered_profiles:
                cfg = all_managed_profiles[prof_name]
                try:
                    obs = _call_managed_status(managed_status, ctx, profile=prof_name)
                except Exception as exc:
                    managed_profiles_summary[prof_name] = {
                        "profile": prof_name,
                        "pdk": cfg.get("pdk"),
                        "generation_status": "unavailable",
                        "generation": None,
                        "error": str(exc),
                    }
                    continue
                if obs is None:
                    continue
                profile_observations[prof_name] = obs
                managed_profiles_summary[prof_name] = {
                    "profile": prof_name,
                    "pdk": obs.data.get("pdk") or cfg.get("pdk"),
                    "generation_status": obs.data.get("generation_status"),
                    "generation": obs.data.get("generation"),
                    **({"launch_id": obs.data["launch_id"]} if obs.data.get("launch_id") else {}),
                }

            active_priority = {"active": 0, "starting": 1, "unbound": 2}
            active_managed_profiles = sorted(
                [
                    name for name, info in managed_profiles_summary.items()
                    if info.get("generation_status") in active_priority
                ],
                key=lambda name: (
                    active_priority[managed_profiles_summary[name]["generation_status"]],
                    0 if name == selected_profile_name else 1,
                    name,
                ),
            )

            default_obs = profile_observations.get(selected_profile_name)
            default_status = default_obs.data.get("generation_status") if default_obs else "unavailable"
            if default_status not in active_priority and active_managed_profiles:
                active_name = active_managed_profiles[0]
                active_obs = profile_observations[active_name]
                managed = all_managed_profiles[active_name]
                selected_profile_name = active_name
                merged_data = dict(active_obs.data)
                merged_data.pop("recommended_call", None)
                merged_data.update({
                    "profile": active_name,
                    "pdk": merged_data.get("pdk") or managed.get("pdk"),
                    "default_profile": default_profile_name,
                    "default_profile_status": default_status,
                    "active_managed_profiles": active_managed_profiles,
                    "managed_profiles": managed_profiles_summary,
                })
                gen_num = merged_data.get("generation")
                gen_desc = f", generation={gen_num}" if gen_num is not None else ""
                summary_text = (
                    f"Managed headless Virtuoso is {merged_data['generation_status']} on profile "
                    f"'{active_name}' (pdk={merged_data['pdk']}{gen_desc}); "
                    f"active_managed_profiles={active_managed_profiles}."
                )
                generation = Observation(
                    execution_status=active_obs.execution_status,
                    summary=summary_text,
                    data=merged_data,
                    evidence_level=active_obs.evidence_level,
                )
            else:
                base_obs = default_obs or next(iter(profile_observations.values()), None)
                if base_obs is not None:
                    merged_data = dict(base_obs.data)
                    merged_data["active_managed_profiles"] = active_managed_profiles
                    merged_data["managed_profiles"] = managed_profiles_summary
                    generation = Observation(
                        execution_status=base_obs.execution_status,
                        summary=base_obs.summary,
                        data=merged_data,
                        evidence_level=base_obs.evidence_level,
                    )

        pdk = get_pdk_config(managed["pdk"])
        admission = (getattr(settings, "native_spectre_admissions", None) or {}).get(
            f"{managed['pdk']}/{pdk['default_metal_stack']}", {}
        )
        paths = {"virtuoso": managed["launcher"], "cds_lib": managed["source_cds_lib"],
                 "spectre_model": pdk["spectre"]["model_file"]}
        if "launcher" in admission:
            paths["spectre"] = admission["launcher"]
        if bootstrapped:
            paths.update(virtuoso_executable=SITE_VIRTUOSO, xvfb_run="/usr/bin/xvfb-run",
                         systemd_run="/usr/bin/systemd-run")
        if physical:
            paths.update({f"calibre_{name}": rule["deck"] for name, rule in pdk["pv"].items()
                          if isinstance(rule, dict) and "deck" in rule})
    elif spectre_only:
        paths = {"spectre": _profile(settings)["launchers"]["spectre"]}
    else:
        profile = _profile(settings)
        paths = profile["launchers"]
        if physical:
            paths = {**paths, **{k: v for k, v in profile["paths"].items()
                                if k.startswith(("LIB_", "QRC_", "STD_CELL_", "TECH_LEF"))
                                and isinstance(v, str) and PurePosixPath(v).is_absolute()}}
    script = GUEST_MEMORY_SOURCE + """
import json, os, sys
paths = json.loads(sys.argv[2])
stats = guest_memory(int(sys.argv[1]))
print(json.dumps({**stats, 'cpus': os.cpu_count(), 'load': os.getloadavg(),
                  'paths': {k: {'exists': os.path.exists(v), 'path': v} for k, v in paths.items()}}))
"""
    evaluate = partial(query_attached_virtuoso, ctx) if args.get("probe_virtuoso") and not managed else None
    capabilities = {}
    if not digital and not spectre_only:
        capabilities = capability_profile(evaluate, root=settings.root)
        # DSH preserves bounded Markdown reports in this field.
        capabilities.update(
            path_check_host=getattr(settings, "effective_host_id", settings.ssh_alias),
            summary_markdown=capabilities["startup_card"],
        )
        if generation:
            capabilities.update(generation.data)
    try:
        cold = generation is not None and generation.data.get("generation_status") == "idle"
        minimum = minimum_available_mib(cold=cold) if managed or spectre_only else 1024
        r = _ssh(settings, shlex.join(["/usr/bin/python3", "-c", script, str(minimum), json.dumps(paths)]))
        if r.returncode:
            raise RuntimeError(r.stderr.decode(errors="replace"))
        data = json.loads(r.stdout)
    except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as exc:
        return Observation(execution_status="failed", summary="EDA target could not be inspected",
                           errors=[str(exc)], evidence_level="administrative", data=capabilities)
    host = {l.split(":")[0]: int(l.split()[1]) for l in Path("/proc/meminfo").read_text().splitlines()}
    data["host_mem_available_mib"] = host["MemAvailable"] // 1024
    if bootstrapped:
        for name in ("virtuoso", "cds_lib"):
            entry = data["paths"][name]
            if not entry["exists"] and generation.data["generation_status"] == "idle":
                entry["state"] = "pending_provisioning"
    passed = (all(v["exists"] or v.get("state") == "pending_provisioning" for v in data["paths"].values())
              and data["host_mem_available_mib"] >= 1024
              and data["mem_available_mib"] >= minimum
              and (not (managed or spectre_only) or data.get("admission_reasons") == [])
              and (generation is None or generation.execution_status == "succeeded"))
    path = Path(ctx.work_dir) / "eda_preflight.json"
    _json(path, {**data, **capabilities})
    summary = (generation.summary if generation else
               "Paths and memory inspected; no license checkout or CIW readiness claim")
    return Observation(summary=summary, verification_status="passed" if passed else "failed",
                       metrics=data, artifacts=[_artifact(path)], data=capabilities, evidence_level="administrative")


def virtuoso_status(args: dict, ctx: ToolContext) -> Observation:
    from .virtuoso_adapter import managed_status

    if (status := managed_status(ctx)) is not None:
        return status
    script = r'''import json,pathlib
rows=[]
for p in pathlib.Path('/proc').iterdir():
 if not p.name.isdigit(): continue
 try:
  name=(p/'comm').read_text().strip()
  if name in ('virtuoso','virtuoso.exe'): rows.append({'pid':int(p.name),'name':name})
 except OSError: pass
print(json.dumps({'processes':rows,'ciw_readiness':'not_tested'}))'''
    result = _ssh(ctx.settings, shlex.join(["/usr/bin/python3", "-c", script]))
    data = json.loads(result.stdout) if result.returncode == 0 else {}
    return Observation(execution_status="succeeded" if result.returncode == 0 else "failed", summary="Read-only Virtuoso process inventory; CIW/SKILL readiness remains untested",
                       data=data, errors=[] if result.returncode == 0 else [result.stderr.decode(errors="replace")], evidence_level="administrative")


def _schema(properties: dict, required: tuple = ()) -> dict:
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def build_tools(settings) -> list[ToolDefinition]:
    from .native_contracts import published_schema
    from .pex_dspf import PEX_DEFS, run_pex
    from .post_sim import run_post_sim
    source = {"sources": {"type": "object", "additionalProperties": {"type": "string"}}, "top": {"type": "string"},
              "source_ref": {"type": "object", "description": "Exact files revision from design_save; avoids resending HDL in each tool call",
                             "properties": {"design": {"type": "string"}, "sha256": {"type": "string"}}, "required": ["design", "sha256"], "additionalProperties": False},
              "expected_tests": {"type": "array", "items": {"type": "string"}},
              "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 21600}}
    synthesis = {**source, "period_ns": {"type": "number", "minimum": 0.01}, "clock_port": {"type": "string"},
                 "cores": {"type": "integer", "minimum": 1, "maximum": 2}}
    physical = {**synthesis, "design_top": {"type": "string"}, "rtl_files": {"type": "array", "items": {"type": "string"}},
                "tb_file": {"type": "string"}, "run_lvs": {"type": "boolean"}, "utilization": {"type": "number", "minimum": 0.2, "maximum": 0.7}}
    measurement = _schema({"name": {"type": "string"}, "signal": {"type": "string"},
        "kind": {"enum": ["final", "min", "max", "mean", "peak_to_peak", "crossing_time", "delay"]},
        "level": {"type": "number"}, "after": {"type": "number"},
        "reference_signal": {"type": "string"}, "reference_level": {"type": "number"}}, ("name", "signal", "kind"))
    metric_spec = _schema({"min": {"type": "number"}, "max": {"type": "number"}, "target": {"type": "number"},
        "rtol": {"type": "number", "minimum": 0}, "atol": {"type": "number", "minimum": 0}, "unit": {"type": "string"}})
    analog_fields = {"netlist": {"type": "string", "description": "Spectre syntax; parameters use {{NAME}} placeholders; custom netlists require explicit measurements/specs"}, "parameters": {"type": "object", "additionalProperties": {"type": "number"}},
                     "include_files": {"type": "object", "additionalProperties": {"type": "string"}},
                     "measurements": {"type": "array", "items": measurement},
                     "specs": {"type": "object", "additionalProperties": metric_spec},
                     "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 7200},
                     "threads": {"type": "integer", "minimum": 1, "maximum": 2},
                     "mode": {"type": "string", "enum": ["spectre", "aps", "ax", "cx"]}}
    optimization = {**analog_fields, "bounds": {"type": "object", "additionalProperties": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2}},
                    "max_evaluations": {"type": "integer", "minimum": 1, "maximum": 50}}
    def guarded(name, handler):
        def call(args, ctx):
            owns_physical = False
            try:
                if name.startswith("digital_") and getattr(ctx.settings, "execution_backend", "local_ssh") == "lsf":
                    return Observation(execution_status="not_run", summary="Digital EDA stages require the admitted local SSH backend",
                                       evidence_level="administrative")
                if name == "digital_implement":
                    while not _PHYSICAL_LOCK.acquire(timeout=0.2):
                        if ctx.cancelled():
                            return Observation(execution_status="cancelled", summary="Cancelled while waiting for the physical-flow slot",
                                               evidence_level="administrative")
                    owns_physical = True
                if name in ("digital_implement", "digital_synthesize"):
                    admission = preflight({"scope": "physical"}, ctx, digital=True)
                    expected_peak_mib = 6144 if name == "digital_implement" else 2048
                    reserve_mib = 2560
                    metrics = admission.metrics
                    ctx.emit("resource_admission", {"expected_peak_mib": expected_peak_mib, "guest_reserve_mib": reserve_mib, **metrics})
                    if (admission.verification_status != "passed" or metrics.get("mem_available_mib", 0) < expected_peak_mib + reserve_mib
                            or metrics.get("host_mem_available_mib", 0) < 4096):
                        return Observation(execution_status="not_run", summary="Heavy EDA stage not admitted by current resource/path checks",
                            metrics=metrics, errors=["Insufficient measured headroom or unresolved profile paths"], evidence_level="administrative")
                return handler(args, ctx)
            except (ValueError, OSError, RuntimeError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
                evidence = []
                for p in Path(ctx.work_dir).glob("*/request.json"):
                    evidence.append(_artifact(p, "input_manifest"))
                return Observation(execution_status="failed", summary="EDA adapter rejected or could not complete the operation",
                                   errors=[str(exc)], artifacts=evidence, evidence_level="administrative")
            finally:
                if owns_physical:
                    _PHYSICAL_LOCK.release()
        return call
    definitions = [
        ("eda_preflight", "Read target paths/resources without EDA or license checkout", _schema({
            "scope": {"type": "string", "enum": ["smoke", "physical"]},
            "domain": {"type": "string", "enum": ["analog", "spectre"], "default": "analog"},
            "probe_virtuoso": {"type": "boolean", "default": False,
                               "description": "Inspect symbols in an authenticated attached session. Managed profiles report generation status."},
        }), preflight, "read", 60, True),
        ("analog_simulate", "Native standalone Spectre transient plus finite waveform measurements and explicit spec checks", _schema(analog_fields), analog, "run", 7400, False),
        ("analog_optimize", "Bounded coordinate search using a new real Spectre run at every evaluated point. Specify measurements targeting the exact output node name in your netlist (e.g. 'VOUT', 'OUT', or 'v(out)'); full evaluation ledger is persisted to optimization.json.", _schema(optimization), optimize, "run", 21600, True),
        ("virtuoso_status", "Inspect the managed headless generation, or list Virtuoso processes in attach mode", _schema({}), virtuoso_status, "read", 60, False),
    ]
    tools = [ToolDefinition(n, d, schema, guarded(n, fn), mutability=m, timeout_seconds=t, public=pub)
             for n, d, schema, fn, m, t, pub in definitions]
    tools.extend([
        ToolDefinition("eda_pex_dspf", "Run Calibre xRC and validate an LVS-bound, source-named DSPF",
                       published_schema("pex", "PexRequest", pex=PEX_DEFS), guarded("eda_pex_dspf", run_pex),
                       mutability="run", timeout_seconds=1450, stage_outputs=("pex_manifest",), public=False),
        ToolDefinition("eda_post_simulate", "Bind an extracted DSPF to a frozen Maestro Spectre point and compare measurements",
                       published_schema("pex", "PostSimRequest", pex=PEX_DEFS), guarded("eda_post_simulate", run_post_sim),
                       mutability="run", timeout_seconds=7200, stage_outputs=("post_report",), public=False),
    ])
    return tools


_NATIVE_ADMISSION = GUEST_MEMORY_SOURCE + f"\nCADENCE_DAEMON_STARTER = {CADENCE_DAEMON_STARTER!r}\n" + r'''
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

mode, lock, unit, timeout, minimum, *argv = sys.argv[1:]
if mode == "outer":
    command = ["/usr/bin/systemd-run", "--user", "--scope", "--unit=" + unit,
               "-p", "MemoryMax=4G", "-p", "MemorySwapMax=0", "-p", "CPUQuota=200%",
               "-p", "RuntimeMaxSec=" + timeout, "--",
               "/usr/bin/timeout", "--foreground", "-k", "5", timeout,
               "/usr/bin/python3", "native_admission.py", "inner", lock, unit, timeout, minimum, *argv]
    os.execv(command[0], command)
else:
    # Keep the last scope identity in the locked file. Kernel flock releases
    # when its owner dies, but a surviving native child keeps the scope busy.
    handle = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    info = os.fstat(handle)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
        raise ValueError("Invalid native resource lane")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("Native resource lane occupied", file=sys.stderr)
        sys.exit(78)
    try:
        raw = os.read(handle, 8193)
        if raw:
            old = json.loads(raw)
            group = old["cgroup"]
            if (not re.fullmatch(r"/[A-Za-z0-9_@./-]+", group) or ".." in Path(group).parts
                    or not re.fullmatch(r"edastack-native-[A-Za-z0-9_.-]+\.scope", Path(group).name)):
                raise ValueError("Invalid prior resource identity")
            prior = Path("/sys/fs/cgroup") / group.lstrip("/")
            if prior.exists():
                if prior.stat().st_ino != old["inode"] or "populated 0" not in (prior / "cgroup.events").read_text().splitlines():
                    raise ValueError("Prior native scope is still occupied")
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print("Native resource lane cannot admit work: " + str(exc), file=sys.stderr)
        sys.exit(78)
    os.set_inheritable(handle, True)
    memory = guest_memory(int(minimum))
    if memory["admission_reasons"]:
        print("Native resource admission failed: " + ", ".join(memory["admission_reasons"]), file=sys.stderr)
        sys.exit(78)
    record = Path("/proc/self/cgroup").read_text().splitlines()
    group = next(row.split("::", 1)[1] for row in record if row.startswith("0::"))
    cgroup = Path("/sys/fs/cgroup") / group.lstrip("/")
    if cgroup.name != unit + ".scope":
        sys.exit(78)
    limits = {name: (cgroup / name).read_text().strip() for name in ("memory.max", "memory.swap.max")}
    if (limits["memory.max"], limits["memory.swap.max"]) != ("4294967296", "0"):
        sys.exit(78)
    cpu_max = cgroup / "cpu.max"
    if cpu_max.exists():
        limits["cpu.max"] = cpu_max.read_text().strip()
        quota, period = limits["cpu.max"].split()
        if quota == "max" or int(quota) != 2 * int(period):
            sys.exit(78)
    else:
        # Some user scope managers delegate memory but not the CPU controller.
        cpus = set(sorted(os.sched_getaffinity(0))[:2])
        os.sched_setaffinity(0, cpus)
        if os.sched_getaffinity(0) != cpus:
            sys.exit(78)
        limits["cpu_affinity"] = sorted(cpus)
    root = Path.cwd()
    request = json.loads((root.parent / "request.json").read_text())
    for name, expected in request["source_hashes"].items():
        path = root / name
        if path.resolve() != path or not path.is_relative_to(root) or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError("Staged native source escaped its private root")
        checksum = hashlib.sha256()
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                checksum.update(block)
        if checksum.hexdigest() != expected:
            raise ValueError("Staged native source fingerprint changed")
    metadata = {"limits": limits, "cgroup": group, "inode": cgroup.stat().st_ino,
                "available_mib": memory["mem_available_mib"], **memory}
    os.lseek(handle, 0, os.SEEK_SET)
    os.ftruncate(handle, 0)
    os.write(handle, json.dumps(metadata).encode())
    os.fsync(handle)
    with Path("native-resource.json").open("x") as stream:
        json.dump(metadata, stream)
    for key in ("DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "AT_SPI_BUS_ADDRESS"):
        os.environ.pop(key, None)
    home = root.parent / "home"
    logs = root.parent / "logs"
    home.mkdir(mode=0o700)
    logs.mkdir(mode=0o700)
    starter = home / "cdssetup/daemon/starter"
    starter.parent.mkdir(parents=True, mode=0o700)
    starter.write_text(CADENCE_DAEMON_STARTER)
    starter.chmod(0o700)
    os.environ.update(HOME=str(home), CDS_LOG_PATH=str(logs), ENABLE_SOS705="0",
                      XDG_CONFIG_HOME=str(home / ".config"), XDG_CACHE_HOME=str(home / ".cache"),
                      XDG_DATA_HOME=str(home / ".local/share"))
    if argv[0] == "--cadence-mps":
        subprocess.run([str(starter), "--ensure-name-server"], check=True, timeout=10)
        argv = argv[1:]
    os.execv(argv[0], argv)
'''


_NATIVE_SCOPE_EMPTY = r"""
import json
from pathlib import Path
import sys
import time

path, inode = sys.argv[1:]
group = Path("/sys/fs/cgroup") / path.lstrip("/")
for _ in range(5):
    try:
        if group.stat().st_ino != int(inode):
            raise ValueError("Native resource group identity changed")
        events = (group / "cgroup.events").read_text().splitlines()
    except FileNotFoundError:
        events = ["populated 0"]
    if "populated 0" in events:
        print(json.dumps({"released": True, "group": path}))
        sys.exit(0)
    time.sleep(0.2)
sys.exit(1)
"""


def _confirm_native_scope(job: RemoteJob, unit: str) -> bool:
    evidence = job.local / "evidence/run/native-resource.json"
    if not evidence.is_file():
        return False
    try:
        metadata = json.loads(evidence.read_text())
        group = metadata["cgroup"]
        inode = metadata["inode"]
        if (not re.fullmatch(r"/[A-Za-z0-9_@./-]+", group)
                or ".." in PurePosixPath(group).parts or PurePosixPath(group).name != unit + ".scope"
                or type(inode) is not int or inode < 1):
            return False
        command = ["/usr/bin/python3", "-c", _NATIVE_SCOPE_EMPTY, group, str(inode)]
        observed = _ssh(job.settings, shlex.join(command), timeout=6)
        if observed.returncode or json.loads(observed.stdout) != {"released": True, "group": group}:
            return False
        _json(job.local / "native-cleanup.json", {"released": True, "group": group, "inode": inode})
        return True
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return False


def run_with_native_limits(job: RemoteJob, sources: dict, argv: list[str], *, timeout: int, collect: tuple[str, ...],
                           cadence_mps: bool = False) -> dict:
    if job.backend_name not in ("local", "local_ssh") or not argv or not Path(argv[0]).is_absolute():
        raise ValueError("M2 native jobs require a configured local or local SSH executor and absolute argv")
    unit = "edastack-native-" + job.id
    exec_root = remote_root(
        getattr(job.settings, "effective_execution_root", job.settings.remote_root)
        if job.backend_name == "local"
        else job.settings.remote_root
    )
    if job.backend_name == "local":
        Path(exec_root).mkdir(mode=0o700, parents=True, exist_ok=True)
    command = ["/usr/bin/python3", "native_admission.py", "outer",
               exec_root + "/native-heavy.lock", unit, str(timeout + 20),
               str(minimum_available_mib()), *(["--cadence-mps"] if cadence_mps else []), *argv]
    state = job.run({**sources, "native_admission.py": _NATIVE_ADMISSION}, command,
                    timeout=timeout, collect=(*collect, "run/native-resource.json"))
    if (state.get("state") == "failed" and state.get("termination_verified") and state.get("returncode") == 78
            and not (job.local / "evidence/run/native-resource.json").exists()
            and not state.get("collection_error")):
        state.update(state="not_run", error="Target rejected native resource admission")
    elif state.get("termination_verified") and not state.get("collection_error"):
        evidence = job.local / "evidence/run/native-resource.json"
        if evidence.is_file() and not _confirm_native_scope(job, unit):
            state.update(state="unknown", termination_verified=False, error="Native scope teardown could not be verified")
        elif state.get("state") == "completed" and not evidence.is_file():
            state.update(state="unknown", termination_verified=False, error="Native resource receipt is missing")
    _json(job.local / "state.json", state)
    return state
