"""Read-only process identity evidence shared by both bridge runtimes."""

import json
import shlex
import subprocess

_VIRTUOSO_PROCESS_PROBE = r'''
import hashlib, json, os, pathlib, sys

target = json.loads(sys.argv[1])
pid = target["virtuoso_pid"]
boot = pathlib.Path("/proc/sys/kernel/random/boot_id").read_text().strip()
capture_ticks = int(float(pathlib.Path("/proc/uptime").read_text().split()[0]) * os.sysconf("SC_CLK_TCK")) - 1
machine = pathlib.Path("/etc/machine-id")
machine_id_sha256 = hashlib.sha256(machine.read_bytes().strip()).hexdigest() if machine.is_file() else None
uid = os.geteuid()
namespace = pathlib.Path("/proc/self/ns/pid").stat().st_ino
processes, generation_members = {}, set()
current = None
incomplete = False
generation = target.get("generation")
marker = b"RB_MANAGED_GENERATION=" + generation.encode("ascii") if generation else None
for path in pathlib.Path("/proc").iterdir():
    if not path.name.isdecimal():
        continue
    number = int(path.name)
    try:
        process_uid = path.stat().st_uid
        owned = process_uid == uid
        if not owned and number != pid:
            continue
        fields = (path / "stat").read_text(errors="replace").rsplit(")", 1)[1].split()
        if fields[0] in ("Z", "X"):
            continue
        row = {"pid": number, "startticks": int(fields[19]), "ppid": int(fields[1]),
               "group": int(fields[2]), "session": int(fields[3]), "uid": process_uid}
        if number == pid:
            current = row
        if owned:
            processes[number] = row
        if owned and marker and marker in (path / "environ").read_bytes().split(b"\0"):
            generation_members.add(number)
    except (FileNotFoundError, ProcessLookupError):
        continue
    except PermissionError:
        if int(path.name) == pid:
            raise
        incomplete = True

start = target.get("startticks")
original = current if current and (start is None or current["startticks"] == start) else None
known = target.get("processes") or {}
same_boot = not target.get("boot_id") or target["boot_id"] == boot
scope = known.get("scope")
scope_populated = None
if generation and same_boot:
    unit = "vb-headless-" + generation + ".scope"
    if not scope and original:
        try:
            groups = pathlib.Path("/proc/{}/cgroup".format(pid)).read_text().splitlines()
            scope = next((group[3:] for group in groups
                          if group.startswith("0::/") and group.endswith("/" + unit)), None)
        except (FileNotFoundError, ProcessLookupError):
            pass
    if scope:
        location = pathlib.PurePosixPath(scope)
        if not location.is_absolute() or ".." in location.parts or location.name != unit:
            raise ValueError("Invalid managed Virtuoso scope identity")
        cgroup = pathlib.Path("/sys/fs/cgroup")
        events = cgroup / scope.lstrip("/") / "cgroup.events"
        try:
            fields = events.read_text().splitlines()
            scope_populated = "populated 1" in fields if any(row.startswith("populated ") for row in fields) else None
        except FileNotFoundError:
            if (cgroup / "cgroup.controllers").is_file():
                scope_populated = False
roots = set()
if same_boot:
    if original:
        roots.add(pid)
    roots.update(row["pid"] for row in known.get("children", [])
                 if processes.get(row["pid"], {}).get("startticks") == row["startticks"])
    roots.update(generation_members)
    owner = known.get("original") or {}
    if owner.get("group") == pid:
        roots.update(n for n, row in processes.items() if row["group"] == pid and row["startticks"] >= start)
    if owner.get("session") == pid:
        roots.update(n for n, row in processes.items() if row["session"] == pid and row["startticks"] >= start)
    while True:
        more = {n for n, row in processes.items() if row["ppid"] in roots} - roots
        if not more:
            break
        roots.update(more)
ancestors = []
ancestor = current
while ancestor and (ancestor["pid"], ancestor["startticks"]) not in ancestors:
    ancestors.append((ancestor["pid"], ancestor["startticks"]))
    ancestor = processes.get(ancestor["ppid"])

# A child born after capture can leave the owner's process group and be
# reparented. An older, unrelated parent anchors an independent process
# tree. The original ancestors and init are possible adoption points.
unattributed = None
unattributed_pids = []
if same_boot and not incomplete and known.get("capture_ticks") is not None:
    original_ancestors = {tuple(row) for row in known["ancestors"]}
    inspector = processes.get(os.getpid())
    observers = set()
    while inspector and inspector["startticks"] >= known["capture_ticks"] and inspector["pid"] not in observers:
        observers.add(inspector["pid"])
        inspector = processes.get(inspector["ppid"])
    unattributed = 0
    for row in processes.values():
        candidate_pid = row["pid"]
        if candidate_pid in roots or candidate_pid in observers or row["startticks"] < known["capture_ticks"]:
            continue
        parent = processes.get(row["ppid"])
        while parent and known["capture_ticks"] <= parent["startticks"] <= row["startticks"]:
            row, parent = parent, processes.get(parent["ppid"])
        if (not parent or parent["pid"] == 1 or parent["startticks"] >= known["capture_ticks"]
                or (parent["pid"], parent["startticks"]) in original_ancestors):
            unattributed += 1
            if len(unattributed_pids) < 32:
                unattributed_pids.append(candidate_pid)
print(json.dumps({"boot_id": boot, "machine_id_sha256": machine_id_sha256, "uid": uid,
                  "pid_namespace": namespace, "scope": scope, "scope_populated": scope_populated,
                  "capture_ticks": capture_ticks, "ancestors": ancestors, "unattributed_processes": unattributed,
                  "unattributed_pids": unattributed_pids,
                  "original": original, "current": current,
                  "children": [processes[n] for n in sorted(roots - {pid}) if n in processes]}))
'''


def virtuoso_process_lineage(target, runner, timeout: float) -> dict:
    """Inspect process birth identities on the selected daemon host without sending SKILL."""
    identity = {key: target[key] for key in ("virtuoso_pid", "boot_id", "startticks", "processes", "generation")
                if key in target}
    command = ["/usr/bin/python3", "-c", _VIRTUOSO_PROCESS_PROBE, json.dumps(identity, separators=(",", ":"))]
    if runner is None:
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    else:
        result = runner.run_command(shlex.join(command), timeout=timeout)
    if result.returncode:
        raise RuntimeError("Could not inspect Virtuoso process lineage on the selected host")
    proof = json.loads(result.stdout)
    if not isinstance(proof, dict) or not isinstance(proof.get("children"), list) or not proof.get("boot_id"):
        raise ValueError("Invalid Virtuoso process lineage response")
    return proof
