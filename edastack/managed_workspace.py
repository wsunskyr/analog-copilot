"""Private managed workspace operations, also run by the remote system Python."""
from __future__ import annotations
import fcntl
import hashlib
import os
import re
import shlex
import stat
import sys
import tempfile
from pathlib import Path

try:
    from .pdk_profile import load_pdk_profile, load_pdk_profiles, render_cds_lib_bootstrap
except ImportError:  # The remote operation executes this file as a standalone script.
    load_pdk_profile = None
    load_pdk_profiles = None
    render_cds_lib_bootstrap = None

DEFAULT_PDK = os.environ.get("ANALOG_COPILOT_DEFAULT_PDK") or os.environ.get("EDASTACK_MANAGED_PDK") or ""
try:
    _DEFAULT_PROFILE = load_pdk_profile(DEFAULT_PDK) if (load_pdk_profile and DEFAULT_PDK) else None
except (FileNotFoundError, ValueError):
    _DEFAULT_PROFILE = None
TECH_LIBRARY = (_DEFAULT_PROFILE.oa_library if _DEFAULT_PROFILE is not None else "techlib")
SITE_VIRTUOSO = (
    os.environ.get("ANALOG_COPILOT_SITE_VIRTUOSO_BIN")
    or os.environ.get("EDASTACK_SITE_VIRTUOSO_BIN")
    or "virtuoso"
)
_IC_INSTALL_DIR = (
    os.environ.get("ANALOG_COPILOT_SITE_IC_INSTALL_DIR")
    or os.environ.get("CDSHOME")
    or "/opt/eda/cadence/IC"
)
LIB_IDENTIFIER = r"[A-Za-z_][A-Za-z0-9_]{0,79}"
_RESERVED_LIBS = {TECH_LIBRARY.casefold(), "analoglib", "basic", "us_8ths", "cdsdeftechlib", "animate_cache"}
if load_pdk_profiles is not None:
    try:
        for _prof in load_pdk_profiles().values():
            if _prof.oa_library:
                _RESERVED_LIBS.add(_prof.oa_library.casefold())
    except (OSError, ValueError):
        pass
_BASE_SITE_CDS_LIB = (
    f"SOFTINCLUDE {_IC_INSTALL_DIR}/share/cdssetup/dfII/cds.lib\n"
    "UNDEFINE Animate_Cache\n"
)


def _bootstrap_defined_libs(bootstrap: str | None) -> set[str]:
    defined: set[str] = set()
    if not bootstrap:
        return defined
    for line in bootstrap.splitlines():
        try:
            entry = shlex.split(line, comments=True)
        except ValueError:
            continue
        if len(entry) == 3 and entry[0] == "DEFINE":
            defined.add(entry[1].casefold())
    return defined


def _reserved_libs(*, pdk: str | None = None, bootstrap: str | None = None) -> set[str]:
    reserved = set(_RESERVED_LIBS)
    reserved.update(_bootstrap_defined_libs(bootstrap))
    if load_pdk_profile is not None and pdk:
        try:
            prof = load_pdk_profile(pdk)
            if prof.oa_library:
                reserved.add(prof.oa_library.casefold())
        except (FileNotFoundError, ValueError):
            pass
    return reserved


def _profile_bootstrap(pdk: str | None = None) -> str:
    if load_pdk_profile is None or render_cds_lib_bootstrap is None:
        return globals().get("_BASE_CDS_LIB", _BASE_SITE_CDS_LIB) if pdk is None else _BASE_SITE_CDS_LIB
    profile = _DEFAULT_PROFILE if pdk is None else load_pdk_profile(pdk)
    if profile is None:
        return _BASE_SITE_CDS_LIB
    rendered = render_cds_lib_bootstrap(profile)
    # Managed workspaces pin the read-only OA mapping explicitly.  This keeps
    # them independent from optional site cds.lib registrations while leaving
    # the shared PDK declaration and its digest unchanged.
    if f"DEFINE {profile.oa_library} " not in rendered:
        rendered += f'DEFINE {profile.oa_library} "{profile.oa_library_path}"\n'
    return _BASE_SITE_CDS_LIB + rendered


_BASE_CDS_LIB = _profile_bootstrap()


def library_name(name, *, pdk: str | None = None, bootstrap: str | None = None):
    if not isinstance(name, str) or not re.fullmatch(LIB_IDENTIFIER, name):
        raise ValueError("Use a plain OA library identifier (letters, digits and underscores)")
    if name.casefold() in _reserved_libs(pdk=pdk, bootstrap=bootstrap):
        raise ValueError(f"{name} is a reserved OA library")
    return name


def source_cds_lib(root, pdk: str | None = None, *, bootstrap: str | None = None):
    """Render the sealed workspace cds.lib with the selected PDK mapping."""
    return (bootstrap if bootstrap is not None else _profile_bootstrap(pdk)) + f'SOFTINCLUDE "{root}/project_libs.cds.lib"\n'


def launcher_script(root, resource_command):
    from .native_resources import CADENCE_DAEMON_STARTER

    template = r'''#!/bin/bash
set -euo pipefail
umask 077
root=@ROOT@
[[ "$PWD" == "$root/work" && "${CDS_WORKAREA:-$PWD}" == "$PWD" ]]
[[ "$CDS_LOG_PATH" == "$root/generations/"* && "$TMPDIR" == "$CDS_LOG_PATH/tmp" && "$HOME" == "$CDS_LOG_PATH/home" ]]
@RESOURCE_CHECK@
cgroup=/sys/fs/cgroup$(sed -n 's/^0:://p' /proc/self/cgroup)
limit=$(cat "$cgroup/memory.max" 2>/dev/null || true)
swap_limit=$(cat "$cgroup/memory.swap.max" 2>/dev/null || true)
if [[ ! "$limit" =~ ^[0-9]+$ || "$swap_limit" != 0 ]] || (( limit <= 0 || limit > 4294967296 )); then
    if [[ ${EDASTACK_PRIVATE_SCOPE:-0} == 1 ]]; then
        echo "Private Virtuoso scope has no effective memory limit" >&2
        exit 1
    fi
    export EDASTACK_PRIVATE_SCOPE=1
    exec /usr/bin/systemd-run --user --scope -p MemoryMax=4G -p MemorySwapMax=0 -- "$0" "$@"
fi
starter="$HOME/cdssetup/daemon/starter"
/usr/bin/mkdir -p -- "${starter%/*}"
pending=$(/usr/bin/mktemp -- "$starter.XXXXXXXX")
/usr/bin/cat > "$pending" <<'EDASTACK_DAEMON_STARTER'
@DAEMON_STARTER@
EDASTACK_DAEMON_STARTER
/usr/bin/chmod 700 -- "$pending"
/usr/bin/mv -T -- "$pending" "$starter"
"$starter" --ensure-name-server
exec /usr/bin/xvfb-run -a -f "$TMPDIR/xauth" -e "$CDS_LOG_PATH/xvfb.log" \
    -s '-screen 0 1280x800x24 -nolisten tcp' \
    /bin/bash -c 'export CDS_NOGRAPH_DISPLAY="$DISPLAY"; exec "$@"' edastack-virtuoso @VIRTUOSO@ "$@"
'''
    return (template.replace("@ROOT@", shlex.quote(str(root)))
            .replace("@RESOURCE_CHECK@", shlex.join(resource_command))
            .replace("@DAEMON_STARTER@", CADENCE_DAEMON_STARTER.rstrip())
            .replace("@VIRTUOSO@", shlex.quote(SITE_VIRTUOSO)))


def private_dir(path, *, create=False):
    if path.resolve() != path:
        raise ValueError(f"Managed directory is not a canonical private path: {path}")
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.stat()
    if info.st_uid == os.geteuid() and info.st_mode & 0o077:
        os.chmod(path, 0o700)
        info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError(f"Managed directory must be private and owned by the service user: {path}")


def _read_private(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o022 or info.st_size > 1024 * 1024):
            raise ValueError(f"Invalid private managed file: {path}")
        return stream.read(1024 * 1024)


def write_private(path, text, mode=0o600):
    fd, pending = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(pending, path)
        parent = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
    finally:
        Path(pending).unlink(missing_ok=True)


def _library_definitions(text, root, *, source=False, pdk: str | None = None,
                         bootstrap: str | None = None):
    fixed = [shlex.split(line) for line in (bootstrap if bootstrap is not None else _profile_bootstrap(pdk)).splitlines()]
    include = ["SOFTINCLUDE", str(root / "project_libs.cds.lib")]
    found = []
    libraries = set()
    for line in text.splitlines():
        entry = shlex.split(line, comments=True)
        if not entry:
            continue
        if source and entry in [*fixed, include]:
            found.append(entry)
            continue
        if len(entry) != 3 or entry[0] != "DEFINE":
            raise ValueError("Unexpected directive in private managed cds.lib")
        name = library_name(entry[1], pdk=pdk, bootstrap=bootstrap)
        if entry[2] != str(root / "project" / name):
            raise ValueError(f"{name} is registered outside its private OA path")
        libraries.add(name)
    if source:
        expected = [*fixed, include]
        # A profile can gain an explicit PDK DEFINE after a generation was
        # provisioned.  Permit the old sealed directives as an ordered
        # subsequence while still rejecting unknown directives or reordering.
        if not all(entry in expected for entry in found):
            raise ValueError("Private managed cds.lib does not match the pinned site directives")
        positions = [expected.index(entry) for entry in found]
        if positions != sorted(positions) or include not in found:
            raise ValueError("Private managed cds.lib does not match the pinned site directives")
    return libraries


def _verify_library_path(path, *, required):
    if path.resolve() != path:
        raise ValueError(f"OA library is not at its canonical private path: {path}")
    try:
        info = path.stat()
    except FileNotFoundError:
        if required:
            raise
        return
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError(f"OA library path is not an owned directory: {path}")


def apply_workspace(action, base, uid, source_sha256, *, lib=None, launcher_contents=None,
                    owner=None, require_owner=False, pdk: str | None = None,
                    cds_lib_bootstrap: str | None = None):
    if os.geteuid() != uid:
        raise ValueError("Managed workspace remote UID does not match the site profile")
    root = base / "bridge"
    owner_path = root / ".edastack-owner"
    if owner is not None and not re.fullmatch(r"[a-f0-9]{64}", owner):
        raise ValueError("Invalid managed workspace owner")
    if action == "verify_owner":
        if owner is None:
            raise ValueError("Managed workspace owner is required")
        if root.exists() or require_owner:
            private_dir(root)
            recorded = _read_private(owner_path)
            if recorded != owner + "\n" and (recorded is not None or require_owner):
                raise ValueError("Managed workspace belongs to a different service data directory")
        return
    source = root / "work" / "cds.lib"
    registry = root / "project_libs.cds.lib"
    cds_lib = source_cds_lib(root, pdk, bootstrap=cds_lib_bootstrap)
    if hashlib.sha256(cds_lib.encode()).hexdigest() != source_sha256:
        raise ValueError("Managed cds.lib bootstrap differs from the profile fingerprint")
    if action not in {"provision", "check_library", "register_library"}:
        raise ValueError("Unknown private managed workspace operation")
    if action == "provision" and not launcher_contents:
        raise ValueError("Private launch requires a resource admission script")
    target = (root / "project" / library_name(lib, pdk=pdk, bootstrap=cds_lib_bootstrap)
              if action != "provision" else None)
    for directory in (base, root, root / "work", root / "project"):
        private_dir(directory, create=action == "provision")
    fd = os.open(root / ".edastack-workspace.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if action == "provision" and owner is not None:
            recorded = _read_private(owner_path)
            if recorded is None:
                write_private(owner_path, owner + "\n")
            elif recorded != owner + "\n":
                raise ValueError("Managed workspace belongs to a different service data directory")
        if target is not None:
            _verify_library_path(target, required=action == "register_library")
        old_source = _read_private(source)
        old_registry = _read_private(registry)
        libraries = _library_definitions(old_registry or "", root, pdk=pdk, bootstrap=cds_lib_bootstrap)
        if old_source is not None and old_source != cds_lib:
            # Cadence or an earlier bootstrap can put private DEFINE rows in
            # the main cds.lib. Move them before restoring the sealed source.
            libraries.update(_library_definitions(old_source, root, source=True, pdk=pdk, bootstrap=cds_lib_bootstrap))
        if action == "check_library":
            return
        if action == "register_library":
            libraries.add(lib)
        registry_text = "".join(f"DEFINE {name} {root}/project/{name}\n" for name in sorted(libraries))
        if old_registry != registry_text:
            write_private(registry, registry_text)
        if old_source != cds_lib:
            write_private(source, cds_lib)
        if action == "provision":
            launcher = root / "private-launch"
            if _read_private(launcher) != launcher_contents or stat.S_IMODE(launcher.stat().st_mode) != 0o700:
                write_private(launcher, launcher_contents, mode=0o700)


if __name__ == "__main__":
    os.umask(0o077)
    values = sys.argv[1:]
    if len(values) == 6:
        action, base, uid, source_sha256, owner, payload = values
        pdk, bootstrap = None, None
    else:
        action, base, uid, source_sha256, owner, pdk, bootstrap, payload = values
    if action == "provision":
        arguments = {"launcher_contents": payload}
    elif action == "verify_owner":
        arguments = {"require_owner": payload == "required"}
    else:
        arguments = {"lib": payload}
    apply_workspace(action, Path(base), int(uid), source_sha256, owner=owner or None, pdk=pdk or None,
                    cds_lib_bootstrap=bootstrap or None, **arguments)
