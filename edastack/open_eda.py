"""Optional real open-source EDA adapters; no external bridge or Cadence service dependency."""
import hashlib
import math
import os
from pathlib import Path
import re
import resource
import shutil
import signal
import subprocess
import time

from .contracts import Observation, ToolDefinition


def command(settings, name):
    explicit = getattr(settings, "open_eda_bin_dir", None)
    path = Path(explicit) / name if explicit else settings.root / ".runtime/openeda/usr/bin" / name
    selected = str(path) if path.is_file() else shutil.which(name)
    if not selected:
        raise FileNotFoundError(f"Install {name} or configure open_eda_bin_dir")
    return [selected]


def execute(argv, ctx, filename, timeout=45):
    logfile = ctx.work_dir / filename
    env = {"PATH": "/usr/bin:/bin", "LANG": "C", "HOME": str(ctx.work_dir), "OMP_NUM_THREADS": "1"}
    # Python's preexec_fn is unsafe in the multithreaded service; prlimit is an
    # external wrapper and limits apply to its exec'ed program and descendants.
    limiter = shutil.which("prlimit")
    if limiter:
        argv = [limiter, "--cpu=45", "--as=1073741824", "--fsize=4000000", "--nofile=128", "--", *argv]
    with logfile.open("wb") as stream:
        process = subprocess.Popen(argv, cwd=ctx.work_dir, env=env, stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
        start = time.monotonic()
        reason = None
        while process.poll() is None:
            if ctx.cancelled() or time.monotonic() - start > timeout:
                reason = "cancelled" if ctx.cancelled() else "deadline"
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=2)
                break
            time.sleep(0.03)
    return process.returncode, logfile.read_text(errors="replace")[:4_000_000], reason


def artifact(path, ctx):
    return {"path": str(path.relative_to(ctx.settings.data_dir)), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def build_tools(settings):
    def analog(args, ctx):
        r, c = args["resistance_ohm"], args["capacitance_f"]
        expected = args["target_tau_s"]
        tau = r * c
        if not 1e-15 <= tau <= 1:
            raise ValueError("RC time constant outside adapter integration budget")
        netlist = ctx.work_dir / "rc.cir"
        netlist.write_text(f"RC independent validation\nV1 in 0 PULSE(0 1 0 {tau/10000:.16g} {tau/10000:.16g} {tau*30:.16g} {tau*60:.16g})\nR1 in out {r:.16g}\nC1 out 0 {c:.16g}\n.tran {tau/500:.16g} {tau*12:.16g} 0 {tau/500:.16g}\n.measure tran measured_tau WHEN v(out)=0.632120558828558 RISE=1\n.measure tran measured_final FIND v(out) AT={tau*12:.16g}\n.end\n")
        try:
            simulator = command(settings, "ngspice")
        except FileNotFoundError as exc:
            return Observation(execution_status="not_run", summary=str(exc), evidence_level="administrative")
        code, log, stopped = execute([*simulator, "-b", "rc.cir"], ctx, "ngspice.log")
        values = {}
        for name, raw in re.findall(r"(?m)^[ \t]*(measured_tau|measured_final)[ \t]*=[ \t]*(\S+)", log):
            try:
                value = float(raw)
            except ValueError:
                continue
            if math.isfinite(value):
                values[name] = value
        errors = [f"Missing finite ngspice measurement: {name}" for name in ("measured_tau", "measured_final") if name not in values]
        if "measured_tau" in values and abs(values["measured_tau"] - expected) > expected * args["relative_tolerance"]:
            errors.append(f"Spec failed: measured_tau={values['measured_tau']} outside tolerance of {expected} s")
        if "measured_final" in values and abs(values["measured_final"] - 1) >= 0.001:
            errors.append(f"Spec failed: measured_final={values['measured_final']} outside tolerance of 1 V")
        execution = "cancelled" if stopped == "cancelled" else "failed" if code or stopped else "succeeded"
        verification = "not_evaluated" if execution != "succeeded" else "failed" if errors else "passed"
        return Observation(execution_status=execution, verification_status=verification,
            summary="Native ngspice transient measurements compared with explicit RC contract",
            metrics=values, errors=errors, data={"target_tau_s": expected, "relative_tolerance": args["relative_tolerance"], "return_code": code,
                                 "simulator": "ngspice", "acceptance_scope": "ideal RC transient, no PDK or physical signoff"},
            artifacts=[artifact(netlist, ctx), artifact(ctx.work_dir / "ngspice.log", ctx)])
    return [ToolDefinition("open_analog_rc", "Run real ngspice RC transient without Cadence/PDK; compare measured tau with the requested target.",
        {"type": "object", "properties": {"resistance_ohm": {"type": "number", "minimum": 1, "maximum": 1e9},
         "capacitance_f": {"type": "number", "minimum": 1e-15, "maximum": 1}, "target_tau_s": {"type": "number", "exclusiveMinimum": 0},
         "relative_tolerance": {"type": "number", "minimum": 0.0001, "maximum": 0.5}},
         "required": ["resistance_ohm", "capacitance_f", "target_tau_s", "relative_tolerance"], "additionalProperties": False}, analog, "run", 60, public=False)]
