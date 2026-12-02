"""Publish a completed managed OA library on its SSH host, without opening Virtuoso."""
from contextlib import ExitStack, contextmanager
import ctypes
import fcntl
from fnmatch import fnmatchcase
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid


_DEFAULT_IC_DIR = (
    os.environ.get("ANALOG_COPILOT_SITE_IC_INSTALL_DIR")
    or os.environ.get("CDSHOME")
    or "/opt/eda/cadence/IC"
)
_ACTIVE_IC_DIR = _DEFAULT_IC_DIR
_ACTIVE_READONLY_PREFIXES: tuple[str, ...] = ("/opt/eda", "/opt/pdk")
_RECONCILE_EXIT = 75


def _readonly_bases() -> tuple[Path, ...]:
    prefixes = list(_ACTIVE_READONLY_PREFIXES)
    raw = os.environ.get("ANALOG_COPILOT_READONLY_PREFIXES") or os.environ.get("EDASTACK_READONLY_PREFIXES") or ""
    for item in raw.split(":"):
        cleaned = item.strip().rstrip("/")
        if cleaned.startswith("/") and cleaned not in prefixes:
            prefixes.append(cleaned)
    return tuple(Path(p) for p in prefixes)


class PublishUnconfirmed(RuntimeError):
    pass


def receipt(status, cds_lib, *, source_lib=None, source_path=None, reason=None):
    value = {"status": status, "source_lib": source_lib, "published_lib": None,
             "source_path": source_path, "target_path": None, "cds_lib_path": str(cds_lib),
             "cds_lib_entry": None, "cds_lib_updated": False, "locks_cleaned_count": 0,
             "active_locks_detected": False, "collision_reason": None, "refresh_hint": None}
    if reason is not None:
        value["reason"] = reason
    return value


def managed_source(settings):
    """Identify the private workspace that the controller admits for this plan."""
    profile = settings.virtuoso_bridge_profile
    config = settings.virtuoso_managed_profiles.get(profile)
    if (not settings.strict_managed_profile or not config or config.get("host_alias") != settings.ssh_alias
            or os.environ.get("EDASTACK_VIRTUOSO_MODE") == "attach"):
        return None
    base, uid = config.get("trusted_base"), config.get("uid")
    if not base or uid is None:
        return None
    bridge = base.rstrip("/") + "/bridge"
    if config.get("source_cds_lib") != bridge + "/work/cds.lib":
        return None
    return {"bridge": bridge, "host_alias": settings.ssh_alias, "uid": uid, "profile": profile}


def publish(ctx, binding, source_lib, plan_sha256, revisions, *, reconcile=False, admit=None):
    from .eda import _NATIVE_ADMISSION, _ssh
    from .execution_backend import remote_root
    from .managed_workspace import library_name
    from .native_resources import minimum_available_mib
    from .settings import configured_readonly_prefixes
    from .virtuoso_adapter import _gui_lock, _managed_scope

    settings = ctx.settings
    cds_lib = settings.workspace_publish_cds_lib
    source_path = f"{binding['bridge']}/project/{source_lib}"
    uncertain = reconcile
    try:
        library_name(source_lib)
        request = {**binding, "source_lib": source_lib, "run_id": ctx.run_id, "plan_sha256": plan_sha256,
                   "project_dir": str(settings.workspace_publish_project_dir), "cds_lib": str(cds_lib),
                   "oa_revisions": revisions, "native_lock": remote_root(settings.remote_root) + "/native-heavy.lock",
                   "native_minimum_mib": minimum_available_mib(cold=True),
                   "site_ic_install_dir": settings.site_ic_install_dir or _DEFAULT_IC_DIR,
                   "readonly_prefixes": list(configured_readonly_prefixes(settings))}
        script = f"_NATIVE_ADMISSION = {_NATIVE_ADMISSION!r}\n" + Path(__file__).read_text(encoding="utf-8")
        command = ["/usr/bin/python3", "-c", script]
        if reconcile:
            command.append("--reconcile")
        command = shlex.join(command)
        config = settings.virtuoso_managed_profiles[binding["profile"]]
        lane = _managed_scope(ctx, binding["profile"], config) / "lane.lock"
        data = json.dumps(request).encode()
        with _gui_lock(lane, 60, ctx.cancelled):
            if admit and (reason := admit()):
                return receipt("skipped", cds_lib, source_lib=source_lib, source_path=source_path, reason=reason)
            # A dropped connection can follow a completed copy. Replay its exact
            # identity once so the remote journal returns or completes that copy.
            for attempt in range(2):
                if ctx.cancelled():
                    raise InterruptedError("Workspace publish request was cancelled before SSH dispatch")
                try:
                    result = _ssh(settings, command, data=data, timeout=300)
                except subprocess.TimeoutExpired:
                    uncertain = True
                    if attempt == 0:
                        continue
                    raise
                except OSError:
                    uncertain = True
                    raise
                if result.returncode == 0:
                    try:
                        value = json.loads(result.stdout)
                        if (not isinstance(value, dict) or value.get("status") not in {
                                "published", "published_renamed", "skipped", "failed"}
                                or (value.get("source_lib"), value.get("cds_lib_path")) != (source_lib, str(cds_lib))):
                            raise ValueError("Invalid receipt")
                        if uncertain and value["status"] == "failed" and value.get("confirmed_absent") is not True:
                            value.update(reconcile_required=True, project_dir=str(settings.workspace_publish_project_dir))
                        return value
                    except ValueError as exc:
                        uncertain = True
                        if attempt == 0:
                            continue
                        raise RuntimeError("SSH returned no valid workspace publication receipt") from exc
                ambiguous = result.returncode in (255, _RECONCILE_EXIT)
                uncertain = True
                if not ambiguous or attempt == 1:
                    lines = result.stderr.decode(errors="replace").strip().splitlines()
                    raise RuntimeError(lines[-1] if lines else f"Workspace publisher exited {result.returncode}")
    except (OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        reason = "Workspace publication did not return a receipt before the SSH timeout" if isinstance(
            exc, subprocess.TimeoutExpired) else str(exc)[:400]
        value = receipt("failed", cds_lib, source_lib=source_lib, source_path=source_path, reason=reason)
        if uncertain:
            value.update(reconcile_required=True, project_dir=str(settings.workspace_publish_project_dir))
        return value


def _canonical_path(value):
    path = Path(value)
    if (not path.is_absolute() or path == Path("/")
            or any(path == base or base in path.parents for base in _readonly_bases())
            or any(ord(char) < 32 for char in value) or path.resolve() != path):
        raise ValueError(f"Workspace publication requires a canonical absolute path: {value!r}")
    return path


@contextmanager
def _open_directory(path, *, create=False):
    """Keep writes in the originally opened directory even if its name is replaced."""
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open("/", flags)
    try:
        for component in path.parts[1:]:
            try:
                child = os.open(component, flags, dir_fd=descriptor)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(component, mode=0o700, dir_fd=descriptor)
                except FileExistsError:
                    pass
                child = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        # Native Cadence reads the same staged directory in a child process.
        yield Path(f"/proc/{os.getpid()}/fd/{descriptor}")
    finally:
        os.close(descriptor)


def _check_directory(path, opened):
    if path.resolve() != path or _identity(path.stat()) != _identity(opened.stat()):
        raise ValueError(f"Workspace directory changed during publication: {path}")


def _lock_name(name):
    return fnmatchcase(name, "*.cdslck*") or fnmatchcase(name, "*.lck")


def _raise_walk_error(error):
    raise error


def _cdslck_present(path):
    if path.is_symlink() or not path.is_dir():
        return False
    return any(fnmatchcase(name, "*.cdslck*") for _, _, files in os.walk(path, onerror=_raise_walk_error) for name in files)


def _identity(info):
    return [info.st_dev, info.st_ino]


def _path_identity(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return _identity(info) if stat.S_ISDIR(info.st_mode) else None


def _relative_link_target(source, path):
    if Path(os.readlink(path)).is_absolute():
        return None
    try:
        target = path.resolve()
    except RuntimeError:  # symlink loop on older Python versions
        return None
    return target if source.resolve() in target.parents else None


def _inspect_library(source):
    for root, dirs, files in os.walk(source, onerror=_raise_walk_error):
        dirs[:] = [name for name in dirs if not _lock_name(name)]
        for name in (*dirs, *files):
            if _lock_name(name):
                continue
            path = Path(root) / name
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode):
                target = _relative_link_target(source, path)
                if target is None or not target.exists() or _lock_name(target.name):
                    raise ValueError(f"OA library symlink does not resolve to a copied entry: {path}")
            elif not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                raise ValueError(f"Unsupported entry in OA library: {path}")


def _stage_library(source, staging, revisions):
    _inspect_library(source)
    excluded = 0

    def ignore_locks(_, names):
        # Cadence's CLS owner can hold a logical lock after closing the marker.
        # Exclude it from the copy without changing the source namespace.
        nonlocal excluded
        names = [name for name in names if _lock_name(name)]
        excluded += len(names)
        return names

    shutil.copytree(source, staging, dirs_exist_ok=True, symlinks=True, ignore=ignore_locks)
    _inspect_library(staging)
    for relative, expected in revisions.items():
        path = Path(relative)
        target = staging / path
        if (path.is_absolute() or ".." in path.parts or staging.resolve() not in target.resolve().parents
                or not target.is_file()):
            raise ValueError(f"Accepted OA revision file is absent from the staged library: {relative}")
        fingerprint = hashlib.sha256()
        with target.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                fingerprint.update(chunk)
        if fingerprint.hexdigest() != expected:
            raise ValueError(f"Staged OA revision differs from the accepted run: {relative}")
    return excluded


def _xattrs(fd):
    return {name: os.getxattr(fd, name) for name in os.listxattr(fd)}


def _registry_bytes(path, *, optional, attributes=False):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        if optional:
            return b"", None, {}
        raise
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Workspace cds.lib must be a regular file")
        raw = stream.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("Workspace cds.lib exceeds 8 MiB")
        metadata = _xattrs(fd) if attributes else {}
        if attributes and _registry_version(info) != _registry_version(os.fstat(fd)):
            raise ValueError("Workspace cds.lib changed while reading its contents or metadata")
    return raw, info, metadata


def _include_file(filename, parent):
    # The primary Cadence work file uses CDSHOME even when ssh starts without
    # the interactive Cadence environment.
    env = {"CDSHOME": _ACTIVE_IC_DIR, **os.environ}

    def expand(match):
        name = match[1] or match[2]
        if name not in env:
            raise ValueError(f"Unresolved cds.lib include variable: {name}")
        return env[name]

    expanded = re.sub(r"\$\{([A-Za-z_]\w*)\}|\$([A-Za-z_]\w*)", expand, filename)
    if "$" in expanded:
        raise ValueError(f"Unsupported dynamic cds.lib include: {filename}")
    path = Path(expanded).expanduser()
    resolved = (parent / path).resolve()
    ic_root = Path(_ACTIVE_IC_DIR)
    for base in _readonly_bases():
        if base in resolved.parents and ic_root not in resolved.parents and resolved != ic_root:
            raise ValueError(f"Workspace publication cannot inspect cds.lib includes inside {base}")
    return resolved


def _read_registry(path):
    raw, info, metadata = _registry_bytes(path, optional=True, attributes=True)
    entries = {}
    visited = set()

    def collect(included, contents):
        if included in visited:
            return
        if len(visited) >= 128:
            raise ValueError("Workspace cds.lib has too many included files")
        visited.add(included)
        for line in os.fsdecode(contents).splitlines():
            directive = line.lstrip().split(maxsplit=1)
            operation = directive[0].upper() if directive else ""
            if operation not in {"DEFINE", "INCLUDE", "SOFTINCLUDE"}:
                continue
            fields = shlex.split(line, comments=True)
            if operation == "DEFINE":
                if len(fields) < 3:
                    raise ValueError(f"Incomplete DEFINE in {included}")
                entries.setdefault(fields[1].casefold(), set()).add((fields[1], fields[2]))
            else:
                if len(fields) != 2:
                    raise ValueError(f"Invalid {operation} in {included}")
                child = _include_file(fields[1], included.parent)
                if child not in visited:
                    content, _, _ = _registry_bytes(child, optional=operation == "SOFTINCLUDE")
                    collect(child, content)

    collect(path, raw)
    return raw, info, entries, metadata


def _append_definition(raw, entry):
    if not raw:
        return os.fsencode(entry) + b"\n"
    last_break = max(raw.rfind(b"\n"), raw.rfind(b"\r"))
    if last_break > 0 and raw[last_break - 1:last_break + 1] == b"\r\n":
        ending = b"\r\n"
    else:
        ending = raw[last_break:last_break + 1] if last_break >= 0 else b"\n"
    if raw.endswith(ending):
        return raw + os.fsencode(entry) + ending
    return raw + ending + os.fsencode(entry)


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def _replacement(path, content, original=None, metadata=None):
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    pending = Path(name)
    preserve = False
    try:
        with os.fdopen(fd, "wb") as stream:
            if original is not None:
                info = os.fstat(stream.fileno())
                if (info.st_uid, info.st_gid) != (original.st_uid, original.st_gid):
                    os.fchown(stream.fileno(), original.st_uid, original.st_gid)
                os.fchmod(stream.fileno(), stat.S_IMODE(original.st_mode))
            stream.write(content)
            stream.flush()
            if original is not None:
                current = _xattrs(fd)
                for attribute in current.keys() - metadata.keys():
                    os.removexattr(fd, attribute)
                for attribute, value in metadata.items():
                    if current.get(attribute) != value:
                        os.setxattr(fd, attribute, value)
                if _xattrs(fd) != metadata or stat.S_IMODE(os.fstat(fd).st_mode) != stat.S_IMODE(original.st_mode):
                    raise ValueError("Could not preserve workspace cds.lib access metadata")
            os.fsync(stream.fileno())
        yield pending
    except PublishUnconfirmed:
        preserve = True
        raise
    finally:
        if not preserve:
            pending.unlink(missing_ok=True)


def _write_journal(path, transaction):
    with _replacement(path, json.dumps(transaction).encode()) as pending:
        os.replace(pending, path)
        _sync_dir(path.parent)


def _rename_path(source, target, operation):
    rename = ctypes.CDLL(None, use_errno=True).renameat2
    if rename(-100, os.fsencode(source), -100, os.fsencode(target), operation):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(target))


def _rename_new(source, target):
    # POSIX rename alone can replace an empty directory created after the
    # collision check. RENAME_NOREPLACE protects that race.
    _rename_path(source, target, 1)


def _registry_snapshot(raw, info, metadata):
    attributes = [[name, hashlib.sha256(value).hexdigest()] for name, value in sorted(metadata.items())]
    return [_identity(info), hashlib.sha256(raw).hexdigest(), info.st_mode, info.st_gid, info.st_uid, attributes]


def _verify_exchange(pending, cds_lib, swap, value):
    try:
        displaced, info, metadata = _registry_bytes(pending, optional=False, attributes=True)
        _, current, entries, _ = _read_registry(cds_lib)
        definition = {(value["published_lib"], value["target_path"])}
        before = swap["before"]
        if (len(before) in (5, 6) and _registry_snapshot(displaced, info, metadata)[:len(before)] == before
                and current is not None
                and _identity(current) == swap["prepared"] and entries.get(value["published_lib"].casefold()) == definition):
            return True
    except (OSError, ValueError):
        pass
    saved = cds_lib.with_name(f".{cds_lib.name}.edastack-conflict-{uuid.uuid4().hex}")
    # Keep a link to the displaced user's save across rollback. If a further
    # writer wins during rollback, preserve that version too for recovery.
    try:
        os.link(pending, saved, follow_symlinks=False)
        _sync_dir(cds_lib.parent)
        if _identity(cds_lib.lstat()) == swap["prepared"]:
            _rename_path(pending, cds_lib, 2)
            if _identity(pending.lstat()) == swap["prepared"]:
                saved.unlink()
                _sync_dir(cds_lib.parent)
                return False
            os.link(pending, saved.with_name(saved.name + "-newer"), follow_symlinks=False)
            _sync_dir(cds_lib.parent)
    except OSError as exc:
        raise PublishUnconfirmed(f"Could not reconcile the cds.lib exchange; review {pending.resolve()} and {saved.resolve()}") from exc
    raise PublishUnconfirmed(f"Concurrent workspace saves require reconciliation; displaced bytes are at {saved.resolve()}")


def _rebind_library(staging, source_lib, published_lib, bridge, request, native_admission):
    """Update and read back references in the staged copy in private batch Virtuoso."""
    with tempfile.TemporaryDirectory(prefix=".edastack-rebind-", dir=bridge) as directory:
        root = Path(directory) / "run"
        root.mkdir(mode=0o700)
        stage_path = json.dumps(str(staging), ensure_ascii=False)
        stage_real = json.dumps(str(staging.resolve(strict=True)), ensure_ascii=False)
        ic_dir = request.get("site_ic_install_dir") or _ACTIVE_IC_DIR
        libmap = root / "cds.lib"
        libmap.write_text(f"SOFTINCLUDE {ic_dir}/share/cdssetup/dfII/cds.lib\n"
                          f"DEFINE {published_lib} {stage_path}\n", encoding="utf-8")
        names = []
        for relative in request["oa_revisions"]:
            parts = Path(relative).parts
            if len(parts) != 3:
                raise ValueError("Native rename requires a cell/view/file OA revision path")
            if not (parts[2].endswith(".oa") or parts[2] == "maestro.sdb"):
                continue
            names.append("list(" + " ".join(json.dumps(part, ensure_ascii=False) for part in parts) + ")")
        native_views = "list(" + " ".join(names) + ")"
        script = root / "rebind.il"
        script.write_text(f'''unless(errset(let((oldLib newLib target fromSpec toSpec scope cell view cellName viewName cv
      cfg libs setup test accepted diskFile expanded spec ref stagePaths rootPath)
  oldLib = "{source_lib}"
  newLib = "{published_lib}"
  stagePaths = list({stage_path} {stage_real})
  target = ddGetObj(newLib)
  unless(target && member(target~>readPath stagePaths) && !ddGetObj(oldLib)
    error("Publishing mapping did not bind only the staged OA library, readPath=%L" when(target target~>readPath)))
  fromSpec = gdmCreateSpec(oldLib nil nil nil "LibraryUNIX")
  toSpec = gdmCreateSpec(newLib nil nil nil "LibraryUNIX")
  scope = gdmCreateSpecList()
  gdmAddSpecToSpecList(toSpec scope)
  unless(ccpRenameReferenceLib(fromSpec toSpec scope)
    error("Cadence could not update references in the staged library"))
  foreach(accepted {native_views}
    diskFile = ddGetObj(newLib car(accepted) cadr(accepted) caddr(accepted))
    unless(diskFile && exists(rootPath stagePaths diskFile~>readPath ==
        strcat(rootPath "/" car(accepted) "/" cadr(accepted) "/" caddr(accepted)))
      error("An accepted OA view did not resolve inside the staged library")))
  foreach(cell target~>cells
    foreach(view cell~>views
      cellName = cell~>name
      viewName = view~>name
      cond(
        (hdbIsConfig(newLib cellName viewName)
          cfg = hdbOpen(newLib cellName viewName "r")
          unless(cfg error("Cannot read back a copied configuration"))
          libs = hdbGetDefaultLibListString(cfg)
          unless(hdbGetTopLibName(cfg) != oldLib && !(libs && member(oldLib parseString(libs)))
            error("A copied config still references the original library"))
          hdbClose(cfg)
          expanded = ccpExpandConfig(gdmCreateSpecFromDDID(view) 'CCP_EXPAND_COMANAGED)
          unless(expanded error("Cannot expand the bindings of the copied configuration"))
          gdmResetSpecList(expanded)
          while(spec = gdmNextFromSpecList(expanded)
            ref = gdmInspectSpec(spec "LibraryUnix")
            when(ref && car(ref) == oldLib error("A copied configuration binding references the original library"))))
        (ddGetObj(newLib cellName viewName "maestro.sdb")
          setup = maeOpenSetup(newLib cellName viewName ?mode "r")
          unless(setup error("Cannot read back a copied Maestro setup"))
          foreach(testName append(maeGetSetup(?typeName "tests" ?enabled t ?session setup)
                                  maeGetSetup(?typeName "tests" ?enabled nil ?session setup))
            test = maeGetTestSession(testName ?session setup)
            unless(test && asiGetDesignLibName(test) && asiGetDesignLibName(test) != oldLib
              error("A copied Maestro test still references the original library"))))
        (exists(filename list("sch.oa" "layout.oa" "symbol.oa")
            ddGetObj(newLib cellName viewName filename))
          cv = dbOpenCellViewByType(newLib cellName viewName "" "r")
          unless(cv && !exists(header cv~>instHeaders header~>libName == oldLib)
            error("A copied cellview still references the original library"))
          dbClose(cv)))))
  printf("EDASTACK_COPY_REFERENCES_VERIFIED\\n")
  ) t)
  exit(1))
exit(0)
''', encoding="utf-8")
        log = root / "virtuoso.log"
        env = {key: value for key, value in os.environ.items() if key not in {"DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY"}}
        for key in ("HOME", "TMPDIR", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "CDS_LOG_PATH", "CDS_WORKAREA"):
            env[key] = str(root)
        admission = root / "native_admission.py"
        if not native_admission:
            raise ValueError("Renamed OA publication requires native resource admission")
        admission.write_text(native_admission, encoding="utf-8")
        (root.parent / "request.json").write_text(json.dumps({
            "source_hashes": {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                              for path in (admission, libmap, script)},
        }), encoding="utf-8")
        lane = _canonical_path(request["native_lock"])
        unit = "edastack-native-publish-" + uuid.uuid4().hex[:16]
        command = ["/usr/bin/python3", admission.name, "outer", str(lane), unit, "115",
                   str(request["native_minimum_mib"]), "--cadence-mps", f"{ic_dir}/bin/virtuoso", "-nograph", "-nocdsinit",
                   "-cdslib", str(libmap), "-log", str(log), "-restore", str(script)]
        with (root / "stdout.log").open("w+b") as output:
            process = subprocess.run(command, cwd=root, env=env, stdout=output, stderr=subprocess.STDOUT, timeout=140)
            output.seek(0)
            if process.returncode == 78:
                detail = next((line.decode(errors="replace").strip()[:200] for line in output
                               if line.startswith(b"Native resource")), "")
                reason = "Native resource admission did not permit the renamed OA library rebind"
                raise ValueError(f"{reason}: {detail}" if detail else reason)
            verified = any(line.strip() == b"EDASTACK_COPY_REFERENCES_VERIFIED" for line in output)
        if not verified and log.is_file():
            with log.open("rb") as output:
                errors = []
                for line in output:
                    if line.strip() == b"EDASTACK_COPY_REFERENCES_VERIFIED":
                        verified = True
                        break
                    if len(errors) < 3 and line.lstrip().startswith(b"*Error*"):
                        errors.append(line.decode(errors="replace").strip()[:120])
                if errors and not verified:
                    raise ValueError(f"Cadence did not verify the renamed library '{published_lib}': {' '.join(errors)}")
        locks = any(_lock_name(name) for _, dirs, files in os.walk(staging) for name in (*dirs, *files))
        if process.returncode or not verified or locks:
            raise ValueError(f"Cadence did not confirm a lock-free reference update for '{published_lib}'")


def _choose_destination(value, project, project_path, entries, run_id):
    lib = value["source_lib"]
    published = lib
    if lib.casefold() in entries or os.path.lexists(project / lib):
        has_locks = _cdslck_present(project / lib)
        token = run_id[:8].replace("-", "_")
        index = 1
        while True:
            suffix = f"_{token}" + (f"_{index}" if index > 1 else "")
            published = lib[:80 - len(suffix)] + suffix
            if published.casefold() not in entries and not os.path.lexists(project / published):
                break
            index += 1
        value.update(status="published_renamed", active_locks_detected=has_locks,
                     collision_reason="target_has_cdslck" if has_locks else "target_library_exists",
                     warning=f"Existing library '{lib}' was preserved. This copy uses '{published}'.")
    target = str(project_path / published)
    define_path = json.dumps(target, ensure_ascii=False) if re.search(r"[\s#'\"\\]", target) else target
    value.update(published_lib=published, target_path=target, cds_lib_entry=f"DEFINE {published} {define_path}",
                 refresh_hint=f"In Virtuoso Library Manager, click File -> Refresh (or View -> Refresh) to open library '{published}'.")


def _forget_exchange(journal, transaction, pending, *, exchanged):
    try:
        if exchanged:
            # Editors may still hold a descriptor to the old inode after our
            # readback. Keep that inode linked so a late in-place save survives.
            backup = pending.with_name(f"{journal.stem}.cds-lib.previous")
            if not os.path.lexists(backup):
                os.link(pending, backup, follow_symlinks=False)
            elif _identity(backup.lstat()) != _identity(pending.lstat()):
                raise ValueError("Workspace registration backup is occupied by another file")
            transaction["receipt"]["cds_lib_backup_path"] = str(backup.resolve())
        _sync_dir(pending.parent)
        transaction.pop("registry_exchange")
        _write_journal(journal, transaction)
        pending.unlink(missing_ok=True)
    except (OSError, ValueError) as exc:
        raise PublishUnconfirmed(f"Workspace registration was not fully recorded: {exc}") from exc


def _library_stamp(library):
    stamp = hashlib.sha256()
    stamp.update(str(library.stat().st_mode).encode())
    for root, dirs, files in os.walk(library, onerror=_raise_walk_error):
        dirs.sort()
        for name in sorted((*dirs, *files)):
            path = Path(root) / name
            info = path.lstat()
            row = [str(path.relative_to(library)), _identity(info), info.st_mode, info.st_size,
                   info.st_mtime_ns, info.st_ctime_ns]
            stamp.update(json.dumps(row).encode() + b"\n")
    return stamp.hexdigest()


def _register(journal, transaction, project, cds_lib, value):
    staging = project / transaction["staging"]
    target = project / value["published_lib"]
    project_path = Path(transaction["request"]["project_dir"])
    registry_parent = Path(value["cds_lib_path"]).parent
    identity = transaction["identity"]
    already_moved = _path_identity(target) == identity
    if not already_moved and _path_identity(staging) != identity:
        raise ValueError("Workspace publish journal lost its staged library")
    _check_directory(project_path, project)
    _check_directory(registry_parent, cds_lib.parent)
    if swap := transaction.get("registry_exchange"):
        pending = cds_lib.parent / swap["pending"]
        if not os.path.lexists(pending):
            raise PublishUnconfirmed("Workspace journal lost the file involved in the cds.lib exchange")
        exchanged = _identity(pending.lstat()) != swap["prepared"]
        if exchanged and not _verify_exchange(pending, cds_lib, swap, value):
            exchanged = False
        _forget_exchange(journal, transaction, pending, exchanged=exchanged)
    raw, original, entries, metadata = _read_registry(cds_lib)
    if "library_stamp" not in transaction and not already_moved:
        transaction["library_stamp"] = _library_stamp(staging)
        _write_journal(journal, transaction)
    if _library_stamp(target if already_moved else staging) != transaction.get("library_stamp"):
        raise PublishUnconfirmed("Workspace OA copy changed or lacks its pre-publication identity; preserve it for review")
    existing = entries.get(value["published_lib"].casefold(), set())
    if existing:
        if already_moved and existing == {(value["published_lib"], value["target_path"])}:
            return
        raise ValueError("Workspace cds.lib now defines the allocated library name")
    with _replacement(cds_lib, _append_definition(raw, value["cds_lib_entry"]), original, metadata) as pending:
        _check_directory(project_path, project)
        _check_directory(registry_parent, cds_lib.parent)
        if not already_moved:
            _rename_new(staging, target)
        _sync_dir(project)
        # Existing editors need not share our lock. Recheck the original
        # destinations without following a replacement directory or symlink.
        _check_directory(project_path, project)
        _check_directory(registry_parent, cds_lib.parent)
        current, info, current_entries, current_metadata = _read_registry(cds_lib)
        if (current != raw or _registry_version(info) != _registry_version(original)
                or current_entries != entries or current_metadata != metadata):
            raise ValueError("Workspace cds.lib changed while registering the library")
        if _library_stamp(target) != transaction["library_stamp"]:
            raise PublishUnconfirmed("Workspace OA copy was edited before registration; its changes were preserved")
        if original is None:
            _rename_new(pending, cds_lib)
        else:
            swap = {"pending": pending.name, "before": _registry_snapshot(raw, original, metadata),
                    "prepared": _identity(pending.stat())}
            transaction["registry_exchange"] = swap
            try:
                _sync_dir(cds_lib.parent)
                _write_journal(journal, transaction)
                # Preserve whichever file the atomic exchange really displaces.
                _rename_path(pending, cds_lib, 2)
                exchanged = _verify_exchange(pending, cds_lib, swap, value)
            except (OSError, ValueError) as exc:
                raise PublishUnconfirmed(str(exc)) from exc
            _forget_exchange(journal, transaction, pending, exchanged=exchanged)
            if not exchanged:
                raise ValueError("Workspace cds.lib changed during atomic registration; the concurrent save was restored")
        _sync_dir(cds_lib.parent)


def _registry_version(info):
    if info is not None:
        return _identity(info), info.st_mtime_ns, info.st_ctime_ns, info.st_mode, info.st_uid, info.st_gid
    return None


@contextmanager
def _exclusive_lock(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "rb") as lock:
        if not stat.S_ISREG(os.fstat(lock.fileno()).st_mode):
            raise ValueError(f"Workspace lock must be a regular file: {path}")
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def apply_publish(request, *, reconcile=False, native_admission=None):
    """Run on the managed guest under its primary workspace registration lock."""
    global _ACTIVE_IC_DIR, _ACTIVE_READONLY_PREFIXES
    if request.get("site_ic_install_dir"):
        _ACTIVE_IC_DIR = str(request["site_ic_install_dir"])
    if isinstance(request.get("readonly_prefixes"), (list, tuple)) and request["readonly_prefixes"]:
        _ACTIVE_READONLY_PREFIXES = tuple(str(p).rstrip("/") for p in request["readonly_prefixes"] if str(p).startswith("/"))
    lib, run_id, plan_sha = (request[key] for key in ("source_lib", "run_id", "plan_sha256"))
    if (not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,79}", lib)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", run_id)
            or not re.fullmatch(r"[0-9a-f]{64}", plan_sha) or request["uid"] != os.geteuid()):
        raise ValueError("Invalid managed workspace publication identity")
    if not request.get("oa_revisions"):
        raise ValueError("Publication requires at least one accepted OA revision")
    bridge = _canonical_path(request["bridge"])
    sandbox = _canonical_path(str(bridge / "project"))
    project = _canonical_path(request["project_dir"])
    cds_lib = _canonical_path(request["cds_lib"])
    if (project == bridge or bridge in project.parents or project in bridge.parents
            or project == cds_lib or bridge in cds_lib.parents or (project / lib) in cds_lib.parents):
        raise ValueError("Primary workspace publication paths must be outside the managed library and its workspace")
    if cds_lib.name == ".edastack_cds_lib.lock":
        raise ValueError("Workspace cds.lib cannot be the registration lock")
    with ExitStack() as stack:
        bridge_dir = stack.enter_context(_open_directory(bridge))
        source_dir = stack.enter_context(_open_directory(sandbox))
        for private, opened in ((bridge, bridge_dir), (sandbox, source_dir)):
            _check_directory(private, opened)
            info = opened.stat()
            if info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise ValueError(f"Expected a private managed workspace directory: {private}")
        stack.enter_context(_exclusive_lock(bridge_dir / ".edastack-workspace.lock"))
        key = hashlib.sha256(f"{run_id}\n{plan_sha}".encode()).hexdigest()
        journal = bridge_dir / f".edastack-publish-{key}.json"
        raw, info, _ = _registry_bytes(journal, optional=True)
        transaction = json.loads(raw) if info is not None else None
        if info is not None and (not isinstance(transaction, dict)
                                 or transaction.get("phase") not in {"staging", "ready", "published"}):
            raise PublishUnconfirmed("Workspace publish journal could not confirm the original transaction phase")
        if reconcile and transaction is None:
            return _absent_publication(request)
        registry_dir = stack.enter_context(_open_directory(cds_lib.parent, create=not reconcile))
        project_dir = stack.enter_context(_open_directory(project, create=not reconcile))
        _check_directory(cds_lib.parent, registry_dir)
        _check_directory(project, project_dir)
        stack.enter_context(_exclusive_lock(registry_dir / ".edastack_cds_lib.lock"))
        return _publish_locked(request, journal, transaction, source_dir / lib, project_dir, registry_dir / cds_lib.name,
                               reconcile, native_admission)


def _absent_publication(request):
    source = Path(request["bridge"]) / "project" / request["source_lib"]
    return {**receipt("failed", request["cds_lib"], source_lib=request["source_lib"], source_path=str(source),
                      reason="The remote journal has no prepared or committed publication for this run"),
            "confirmed_absent": True}


def _request_identity(request):
    return {key: value for key, value in request.items() if key != "native_minimum_mib"}


def _publish_locked(request, journal, transaction, source, project, cds_lib, reconcile, native_admission):
    bridge = journal.parent
    lib, run_id = request["source_lib"], request["run_id"]
    project_path, cds_lib_path = Path(request["project_dir"]), Path(request["cds_lib"])
    source_path = Path(request["bridge"]) / "project" / lib
    directories = [_identity(path.stat()) for path in (project, cds_lib.parent)]
    identity = _request_identity(request)
    if transaction is not None:
        if _request_identity(transaction["request"]) != identity or transaction.get("directories", directories) != directories:
            raise PublishUnconfirmed("Workspace publish journal belongs to a different source or destination")
        if transaction["phase"] == "published":
            return transaction["receipt"]
        if not re.fullmatch(r"\.edastack_tmp_[a-f0-9]{32}", transaction["staging"]):
            raise PublishUnconfirmed("Workspace journal has an invalid staged library name")
        if transaction["phase"] == "staging":
            abandoned = project / transaction["staging"]
            if _path_identity(abandoned) == transaction["identity"]:
                shutil.rmtree(abandoned)
            journal.unlink()
            transaction = None
    if reconcile and transaction is None:
        return _absent_publication(request)
    if transaction is None:
        info = source.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise ValueError("Source OA library must be an owned managed project directory")
        _, _, entries, _ = _read_registry(cds_lib)
        value = receipt("published", cds_lib_path, source_lib=lib, source_path=str(source_path))
        _choose_destination(value, project, project_path, entries, run_id)
        staging = project / (".edastack_tmp_" + uuid.uuid4().hex)
        staging.mkdir(mode=0o700)
        transaction = {"phase": "staging", "request": identity, "receipt": value, "directories": directories,
                       "staging": staging.name, "identity": _path_identity(staging)}
        try:
            _write_journal(journal, transaction)
            value["locks_cleaned_count"] = _stage_library(source, staging, request["oa_revisions"])
            value["accepted_oa_revisions"] = request["oa_revisions"]
            if value["status"] == "published_renamed":
                _check_directory(project_path, project)
                _check_directory(cds_lib_path.parent, cds_lib.parent)
                _rebind_library(staging, lib, value["published_lib"], bridge, request, native_admission)
                value["reference_update_verified"] = True
            transaction.update(phase="ready", library_stamp=_library_stamp(staging))
            _write_journal(journal, transaction)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            shutil.rmtree(staging)
            journal.unlink(missing_ok=True)
            raise
    value = transaction["receipt"]
    try:
        _register(journal, transaction, project, cds_lib, value)
        _check_directory(project_path, project)
        _check_directory(cds_lib_path.parent, cds_lib.parent)
        value["cds_lib_updated"] = True
        transaction["phase"] = "published"
        _write_journal(journal, transaction)
    except (OSError, ValueError) as exc:
        # A library exposed in the project can now contain an editor's work.
        # Preserve the copy and its journal for an explicit recovery.
        raise PublishUnconfirmed(str(exc)) from exc
    return value


if __name__ == "__main__":
    os.umask(0o077)
    request = json.load(sys.stdin)
    reconcile = "--reconcile" in sys.argv[1:]
    try:
        result = apply_publish(request, reconcile=reconcile,
                               native_admission=globals().get("_NATIVE_ADMISSION"))
    except PublishUnconfirmed as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(_RECONCILE_EXIT) from None
    except (AttributeError, OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        if reconcile:
            print(str(exc), file=sys.stderr)
            raise SystemExit(_RECONCILE_EXIT) from None
        result = receipt("failed", request["cds_lib"], source_lib=request["source_lib"], reason=str(exc)[:400])
    print(json.dumps(result))
