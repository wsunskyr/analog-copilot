"""Shared Linux memory admission policy for native jobs and headless Virtuoso."""
import inspect
import os
import re


# Cadence invokes this Site File hook only to start daemonizing support
# processes. Keep the host-wide locking and IPC daemons outside any job's
# lifetime without moving the Virtuoso/Calibre/Spectre command out of its scope.
CADENCE_DAEMON_STARTER = r'''#!/usr/bin/python3
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid


def daemon_scope(executable, arguments):
    runtime = f"/run/user/{os.geteuid()}"
    env = {**os.environ, "XDG_RUNTIME_DIR": runtime,
           "DBUS_SESSION_BUS_ADDRESS": f"unix:path={runtime}/bus"}
    unit = f"edastack-cadence-daemon-{executable.name}-{uuid.uuid4().hex[:16]}"
    command = ["/usr/bin/systemd-run", "--user", "--scope", "--quiet", f"--unit={unit}",
               "-p", "MemoryMax=128M", "-p", "MemorySwapMax=0", "--", str(executable), *arguments]
    return command, env


def nameserver_listening():
    result = subprocess.run(["/usr/sbin/ss", "-H", "-ltn", "( sport = :7325 )"],
                            capture_output=True, check=True, timeout=3)
    return bool(result.stdout.strip())


installation = Path(
    os.environ.get("ANALOG_COPILOT_SITE_IC_INSTALL_DIR")
    or os.environ.get("CDSHOME")
    or "/opt/eda/cadence/IC"
).resolve()
program, *arguments = sys.argv[1:]
if program == "--ensure-name-server":
    # Some Cadence batch entry points start MPS directly, before consulting
    # the Site File hook. Use its documented port to reuse an existing server.
    nameserver = (installation / "tools/bin/64bit/cdsNameServer").resolve()
    if installation not in nameserver.parents or not nameserver.is_file() or nameserver_listening():
        sys.exit(0)
    command, env = daemon_scope(nameserver, [])
    with open(Path.home() / "cdsNameServer-startup.log", "ab") as output:
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=output, env=env,
                         start_new_session=True)
    for _ in range(30):
        if nameserver_listening():
            sys.exit(0)
        time.sleep(0.1)
    sys.exit("Cadence cdsNameServer did not become ready")

executable = Path(shutil.which(program) or program).resolve()
if executable.name not in {"clsbd", "oaFSLockD", "cdsNameServer"} or installation not in executable.parents:
    os.execvp(program, [program, *arguments])
command, env = daemon_scope(executable, arguments)
os.execve(command[0], command, env)
'''


def minimum_available_mib(*, cold=False):
    override = os.environ.get("EDASTACK_NATIVE_MIN_AVAILABLE_MIB")
    if override:
        if not re.fullmatch(r"[1-9][0-9]*", override):
            raise ValueError("EDASTACK_NATIVE_MIN_AVAILABLE_MIB must be a positive integer")
        return int(override)
    return 3584 if cold else 3072


def guest_memory(minimum_mib, *, meminfo=None, pressure=None):
    """Run with the guest's system Python, including before the first launch."""
    from pathlib import Path

    if meminfo is None:
        meminfo = Path("/proc/meminfo").read_text()
    if pressure is None:
        try:
            pressure = Path("/proc/pressure/memory").read_text()
        except FileNotFoundError:
            pressure = ""
    info = {row.split(":", 1)[0]: row.split()[1] for row in meminfo.splitlines() if ":" in row}
    available = int(info["MemAvailable"])
    swap_total = int(info["SwapTotal"])
    swap_free = int(info["SwapFree"])
    full = next((float(value.removeprefix("avg10="))
                 for line in pressure.splitlines() if line.startswith("full ")
                 for value in line.split()[1:] if value.startswith("avg10=")), None)
    reasons = []
    if available < minimum_mib * 1024:
        reasons.append(f"MemAvailable {available // 1024} MiB is below {minimum_mib} MiB")
    # Some supported Linux guests do not expose PSI. Retain the memory and
    # swap checks and report the unavailable PSI sample without inventing one.
    if full is not None and not 0 <= full < 1.0:
        reasons.append(f"memory PSI full avg10 {full} must be below 1.0")
    if swap_total and swap_free < 512 * 1024:
        reasons.append(f"SwapFree {swap_free // 1024} MiB is below 512 MiB")
    return {"mem_available_mib": available // 1024, "min_available_mib": minimum_mib,
            "swap_total_mib": swap_total // 1024, "swap_free_mib": swap_free // 1024,
            "memory_pressure_full_avg10": full,
            "admission_reasons": reasons}


GUEST_MEMORY_SOURCE = inspect.getsource(guest_memory)
GUEST_MEMORY_PROBE = GUEST_MEMORY_SOURCE + """
import json
import sys
print(json.dumps(guest_memory(int(sys.argv[1]))))
"""
GUEST_MEMORY_GUARD = GUEST_MEMORY_SOURCE + """
import sys
reasons = guest_memory(int(sys.argv[1]))["admission_reasons"]
if reasons:
    sys.exit("Native resource admission failed: " + ", ".join(reasons))
"""
