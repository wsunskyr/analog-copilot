"""Attached Virtuoso GUI bridge, windows, Animate and reconciliation operations."""

from __future__ import annotations

from datetime import datetime, timezone
from collections.abc import Mapping, Sequence
import getpass
import tempfile

# Each split module receives the transport namespace as its compatibility base.
# The facade synchronises monkeypatched attributes across all split modules.
from . import transport as _transport

for _name in dir(_transport):
    if not _name.startswith("__"):
        globals()[_name] = getattr(_transport, _name)
del _name


# The attached adapter deliberately keeps the normal Virtuoso lane headless.
# These helpers are the small, opt-in seam used when a user asks to inspect or
# edit an OA view on the VM desktop.  They do not alter the existing saved
# bridge or start a GUI as a side effect of ordinary batch operations.
GUI_HANDOFF_CHOICES = (
    "save_and_continue",
    "create_side_by_side_draft",
    "abort",
)

_GUI_SESSION_NAME = "gui_session.json"


def _gui_session_candidates(data_dir=None, workspace=None):
    """Return the local durable GUI-session records in preference order."""
    candidates = []
    if data_dir:
        root = Path(data_dir)
        candidates.extend((root / _GUI_SESSION_NAME, root / "gui_session" / _GUI_SESSION_NAME))
    if workspace:
        root = Path(workspace)
        candidates.extend((root / _GUI_SESSION_NAME, root / "gui_session" / _GUI_SESSION_NAME))
    return tuple(dict.fromkeys(candidates))


def active_gui_session(data_dir=None, *, workspace=None, cell=None, profile=None):
    """Read a bound GUI endpoint without starting or discovering a process."""
    for path in _gui_session_candidates(data_dir, workspace):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(record, dict) or record.get("status") not in {"ready", "started", "existing"}:
            continue
        if profile and profile not in {"gui", "gui_attached"} and record.get("profile") not in {None, profile}:
            continue
        target = record.get("target") or {}
        if isinstance(cell, dict) and any(target.get(key) not in {None, cell.get(key)} for key in ("lib", "cell", "view")):
            continue
        if type(record.get("pid")) is not int or record["pid"] <= 0:
            continue
        endpoint = record.get("bridge") or {}
        port = endpoint.get("port") or record.get("bridge_port") or record.get("port")
        if type(port) is not int or not 1 <= port <= 65535:
            continue
        return {**record, "bridge": {**endpoint, "port": port}, "session_path": str(path)}
    return None


def _write_gui_session(record, data_dir=None, workspace=None):
    """Persist a session record locally and, when possible, beside the OA root."""
    paths = list(_gui_session_candidates(data_dir, workspace))
    for path in paths:
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            _write(path, record, durable=True)
        except OSError:
            continue
    return str(paths[0]) if paths else None


def discover_active_desktop(*, uid: int | str | None = None, runner=None,
                           environ: dict[str, str] | None = None) -> dict[str, Any]:
    """Discover the active GNOME/Xwayland session without guessing credentials.

    ``runner`` may be an SSH runner exposing ``run_command``.  Supplying an
    environment is useful for deterministic offline tests.  The returned
    paths are only observations and are never written or removed by this
    function.
    """
    env = dict(os.environ if environ is None else environ)
    if uid is None:
        uid = env.get("UID") or env.get("EUID") or os.getuid()
    uid_text = str(uid)
    runtime = Path(f"/run/user/{uid_text}")
    if runner is not None:
        result = runner.run_command(
            "printf 'uid=%s\\n' \"$(id -u)\"; "
            "printf 'display=%s\\n' \"${DISPLAY:-}\"; "
            "printf 'xauthority=%s\\n' \"${XAUTHORITY:-}\"; "
            "printf 'dbus=%s\\n' \"${DBUS_SESSION_BUS_ADDRESS:-}\"; "
            "find /run/user/$(id -u) -maxdepth 1 -name '.mutter-Xwaylandauth.*' -type f -print 2>/dev/null | sort",
            timeout=10,
        )
        text = str(getattr(result, "stdout", "") or "")
        fields: dict[str, str] = {}
        auth_candidates: list[str] = []
        for line in text.splitlines():
            if line.startswith(("uid=", "display=", "xauthority=", "dbus=")):
                key, _, value = line.partition("=")
                fields[key] = value
            elif line.startswith("/run/user/"):
                auth_candidates.append(line.strip())
        uid_text = fields.get("uid") or uid_text
        runtime = Path(f"/run/user/{uid_text}")
        env = {**env, "DISPLAY": fields.get("display", env.get("DISPLAY", "")),
               "XAUTHORITY": fields.get("xauthority", env.get("XAUTHORITY", "")),
               "DBUS_SESSION_BUS_ADDRESS": fields.get("dbus", env.get("DBUS_SESSION_BUS_ADDRESS", ""))}
    else:
        auth_candidates = sorted(str(path) for path in runtime.glob(".mutter-Xwaylandauth.*") if path.is_file())
    display = env.get("DISPLAY") or (":0" if Path("/tmp/.X11-unix/X0").exists() else "")
    xauthority = env.get("XAUTHORITY") or (auth_candidates[0] if auth_candidates else "")
    dbus = env.get("DBUS_SESSION_BUS_ADDRESS") or f"unix:path={runtime / 'bus'}"
    available = bool(display and xauthority and (Path(xauthority).exists() if runner is None else True))
    return {
        "uid": int(uid_text) if uid_text.isdigit() else uid_text,
        "display": display,
        "xauthority": xauthority,
        "dbus_session_bus_address": dbus,
        "auth_candidates": auth_candidates,
        "available": available,
        "session": "gnome-xwayland" if available else "unavailable",
    }


# Compatibility spelling used by callers that describe this as an X11 probe.
discover_gui_environment = discover_active_desktop


def _handoff_sha(snapshot: Mapping[str, Any]) -> str:
    from ..state_card import sha256_json

    return sha256_json(snapshot)


def _handoff_choices() -> list[dict[str, Any]]:
    return [
        {"id": "save_and_continue", "label": "Save and continue",
         "description": "Save the open cellview through the GUI bridge, then retry after a fresh probe."},
        {"id": "create_side_by_side_draft", "label": "Create side-by-side draft",
         "description": "Keep the live view untouched and work in an explicit isolated draft."},
        {"id": "abort", "label": "Abort",
         "description": "Leave the lock and unsaved edits untouched."},
    ]


_PRIMARY_CELLVIEW_FILES = ("sch.oa", "layout.oa", "master.tag")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_PLAIN_SHA_SIZE_PATH_RE = re.compile(r"^([0-9a-fA-F]{64})\s+(\d+)\s+(.+)$")
_PLAIN_SHA_PATH_RE = re.compile(r"^([0-9a-fA-F]{64})\s+(.+)$")


def _remote_cellview_probe_command(
    workspace: str | Path | None,
    *,
    lib: str | None = None,
    cell: str | None = None,
    view: str | None = None,
    include_cellview_files: bool = False,
) -> tuple[str, str | None]:
    raw_root = str(workspace) if workspace else "."
    norm_root = raw_root.rstrip("/") or "/" if raw_root != "." else "."
    root_q = shlex.quote(norm_root)
    command = (
        f"find {root_q} -type f \\( -name '*.cdslck*' -o -name '*.lck' \\) -print 2>/dev/null | sort "
        "| while IFS= read -r p; do [ -f \"$p\" ] || continue; "
        "h=$(sha256sum -- \"$p\" 2>/dev/null | awk '{print $1}'); "
        "s=$(wc -c < \"$p\" 2>/dev/null | tr -d '[:space:]'); "
        "printf 'LOCK\\t%s\\t%s\\t%s\\n' \"${h:-}\" \"${s:-}\" \"$p\"; done"
    )
    if include_cellview_files and workspace and lib and cell and view:
        prefix = "" if norm_root == "/" else norm_root
        candidates = [
            f"{prefix}/{lib}/{cell}/{view}",
            f"{prefix}/{cell}/{view}",
            f"{prefix}/{view}",
            norm_root,
        ]
        cand_expr = " ".join(shlex.quote(cand) for cand in candidates)
        path_clauses = " -o ".join(
            f"-path {shlex.quote(f'*/{lib}/{cell}/{view}/{fname}')}"
            for fname in _PRIMARY_CELLVIEW_FILES
        )
        command += (
            "; ( found=0; "
            f"for d in {cand_expr}; do "
            "for n in sch.oa layout.oa master.tag; do "
            "if [ -f \"$d/$n\" ]; then printf '%s\\n' \"$d/$n\"; found=1; fi; "
            "done; done; "
            f"if [ \"$found\" -eq 0 ]; then find {root_q} -type f \\( {path_clauses} \\) -print 2>/dev/null; fi "
            ") | sort -u | while IFS= read -r p; do [ -f \"$p\" ] || continue; "
            "h=$(sha256sum -- \"$p\" 2>/dev/null | awk '{print $1}'); "
            "s=$(wc -c < \"$p\" 2>/dev/null | tr -d '[:space:]'); "
            "printf 'CELLVIEW\\t%s\\t%s\\t%s\\n' \"${h:-}\" \"${s:-}\" \"$p\"; done"
        )
    return command, (norm_root if workspace else None)


def _parse_remote_cellview_probe(
    stdout: str,
    root: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    locks: list[dict[str, Any]] = []
    cellview_files: dict[str, str] = {}
    root_prefix = None
    if root:
        root_prefix = "/" if root == "/" else root.rstrip("/") + "/"
    for raw_line in str(stdout or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if raw_line.startswith("LOCK\t"):
            parts = raw_line.split("\t", 3)
            if len(parts) == 4:
                _, sha_text, size_text, path_text = parts
                path_text = path_text.strip()
                if not path_text:
                    continue
                entry: dict[str, Any] = {"path": path_text, "live": True}
                if _HEX64_RE.fullmatch(sha_text.strip()):
                    entry["sha256"] = sha_text.strip().lower()
                if size_text.strip().isdigit():
                    entry["size"] = int(size_text.strip())
                locks.append(entry)
                continue
        if raw_line.startswith("CELLVIEW\t"):
            parts = raw_line.split("\t", 3)
            if len(parts) == 4:
                _, sha_text, _size_text, path_text = parts
                sha_clean = sha_text.strip().lower()
                path_clean = path_text.strip()
                if path_clean and _HEX64_RE.fullmatch(sha_clean):
                    key = path_clean[len(root_prefix):] if root_prefix and path_clean.startswith(root_prefix) else path_clean
                    cellview_files[key] = sha_clean
                continue
        match = _PLAIN_SHA_SIZE_PATH_RE.fullmatch(line)
        if match:
            locks.append({
                "path": match.group(3).strip(),
                "live": True,
                "sha256": match.group(1).lower(),
                "size": int(match.group(2)),
            })
            continue
        match = _PLAIN_SHA_PATH_RE.fullmatch(line)
        if match:
            locks.append({
                "path": match.group(2).strip(),
                "live": True,
                "sha256": match.group(1).lower(),
            })
            continue
        locks.append({"path": line, "live": True})
    locks.sort(key=lambda item: item["path"])
    return locks, dict(sorted(cellview_files.items()))


def _local_cellview_files_sha256(
    workspace: str | Path | None,
    *,
    lib: str,
    cell: str,
    view: str,
) -> dict[str, str]:
    if not workspace:
        return {}
    root = Path(workspace).expanduser()
    if not root.exists():
        return {}
    candidates = [root / lib / cell / view, root / cell / view, root / view, root]
    found: list[Path] = []
    seen: set[Path] = set()
    for cand in candidates:
        if not cand.is_dir():
            continue
        for fname in _PRIMARY_CELLVIEW_FILES:
            fp = cand / fname
            if fp.is_file():
                try:
                    resolved = fp.resolve()
                except OSError:
                    resolved = fp
                if resolved not in seen:
                    seen.add(resolved)
                    found.append(fp)
    if not found:
        for fname in _PRIMARY_CELLVIEW_FILES:
            for fp in root.rglob(fname):
                if not fp.is_file():
                    continue
                if fp.parent.name == view and cell in fp.parts and lib in fp.parts:
                    try:
                        resolved = fp.resolve()
                    except OSError:
                        resolved = fp
                    if resolved not in seen:
                        seen.add(resolved)
                        found.append(fp)
    digests: dict[str, str] = {}
    for fp in sorted(found, key=lambda item: str(item)):
        try:
            digest = hashlib.sha256(fp.read_bytes()).hexdigest()
        except OSError:
            continue
        try:
            key = fp.relative_to(root).as_posix()
        except ValueError:
            key = str(fp)
        digests[key] = digest
    return dict(sorted(digests.items()))


def _cellview_lock_paths(workspace: str | Path | None, *, runner=None) -> list[dict[str, Any]]:
    if runner is not None:
        command, norm_root = _remote_cellview_probe_command(workspace, include_cellview_files=False)
        result = runner.run_command(command, timeout=10)
        locks, _ = _parse_remote_cellview_probe(str(getattr(result, "stdout", "") or ""), norm_root)
        return locks
    root = Path(workspace).expanduser() if workspace else None
    entries: list[dict[str, Any]] = []
    if root and root.exists():
        for directory, _, filenames in os.walk(root):
            for name in filenames:
                if ".cdslck" not in name.casefold() and not name.casefold().endswith(".lck"):
                    continue
                path = Path(directory) / name
                try:
                    raw = path.read_bytes()
                    sha256: str | None = hashlib.sha256(raw).hexdigest()
                    size: int | None = len(raw)
                except OSError:
                    raw = b""
                    sha256 = None
                    size = None
                text = raw[:8192].decode("utf-8", errors="replace")
                pids = [int(item) for item in re.findall(r"\bpid\s*[=: ]\s*(\d+)\b", text, flags=re.I)]
                owner_match = re.search(r"\b(?:owner|user)\s*[=: ]\s*([^\s]+)", text, flags=re.I)
                owner = owner_match.group(1) if owner_match else ""
                entry: dict[str, Any] = {"path": str(path), "live": True}
                if sha256 is not None:
                    entry["sha256"] = sha256
                if size is not None:
                    entry["size"] = size
                if owner and owner.casefold() != (os.environ.get("USER") or getpass.getuser()).casefold():
                    entries.append(entry)
                    continue
                if pids:
                    live = False
                    for pid in pids:
                        try:
                            os.kill(pid, 0)
                        except ProcessLookupError:
                            continue
                        except PermissionError:
                            live = True
                            break
                        else:
                            live = True
                            break
                    if not live:
                        continue
                entries.append(entry)
        entries.sort(key=lambda item: item["path"])
    return entries


def _cellview_skill_snapshot(client, lib: str, cell: str, view: str, *, timeout: float = 20,
                             probe_dir: str | Path | None = None) -> dict[str, Any]:
    """Read the open OA view using ``dbFindOpenCellViewByName`` when attached."""
    script = (
        f'let((cv) cv=dbFindOpenCellViewByName({_quote(lib)} {_quote(cell)} {_quote(view)}) '
        'if(cv then list("open" cv~>libName cv~>cellName cv~>viewName '
        'cv~>mode cv~>modifiedButNotSaved) else list("closed")))'
    )
    target_dir = Path(probe_dir) if probe_dir else Path(tempfile.gettempdir()) / "edastack-gui-probes"
    try:
        target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        record = _skill_record(client, script, lambda: timeout, target_dir, "gui-handoff-cellview")
    except Exception:
        record = []
    opened = bool(record and record[0] == "open")
    modified = bool(record[-1]) if opened and len(record) >= 6 else False
    return {"open": opened, "modified": modified, "lib": lib, "cell": cell, "view": view,
            "record": record}


def _merge_lock_entries(
    primary: Sequence[dict[str, Any]],
    secondary: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for entry in (*primary, *secondary):
        path = str(entry.get("path") or "")
        if not path:
            continue
        if path not in merged:
            merged[path] = dict(entry)
    return sorted(merged.values(), key=lambda item: item["path"])


def live_cellview_snapshot(*, lib: str, cell: str, view: str = "schematic",
                           workspace: str | Path | None = None, client=None, runner=None,
                           probe_dir: str | Path | None = None,
                           allow_local_fallback: bool = True,
                           force_local: bool = False) -> dict[str, Any]:
    """Return a hashable live lock/modified snapshot for a mutation gate."""
    local_root = Path(workspace).expanduser() if workspace else None
    local_exists = bool(local_root and local_root.exists())
    probe_source = "local"
    if runner is not None and not force_local:
        probe_source = "remote"
        command, norm_root = _remote_cellview_probe_command(
            workspace, lib=lib, cell=cell, view=view, include_cellview_files=bool(workspace),
        )
        remote_failed = False
        try:
            result = runner.run_command(command, timeout=10)
            locks, cellview_files_sha256 = _parse_remote_cellview_probe(
                str(getattr(result, "stdout", "") or ""), norm_root,
            )
        except Exception:
            if not (allow_local_fallback and local_exists):
                raise
            remote_failed = True
            locks, cellview_files_sha256 = [], {}
        # In SSH deployment mode, callers may still pass a local host workspace
        # (e.g. /tmp/.../oa_lock_sim) that does not exist on the remote VM.
        # Fall back to the local filesystem when the remote probe found nothing or timed out.
        if allow_local_fallback and local_exists and not locks and not cellview_files_sha256:
            local_locks = _cellview_lock_paths(local_root, runner=None)
            local_files = _local_cellview_files_sha256(local_root, lib=lib, cell=cell, view=view)
            if local_locks or local_files or remote_failed:
                locks = local_locks
                cellview_files_sha256 = local_files
                probe_source = "local"
    else:
        locks = _cellview_lock_paths(workspace, runner=None)
        cellview_files_sha256 = _local_cellview_files_sha256(workspace, lib=lib, cell=cell, view=view)
    open_state = _cellview_skill_snapshot(client, lib, cell, view, probe_dir=probe_dir) if client is not None else {
        "open": False, "modified": False, "lib": lib, "cell": cell, "view": view,
    }
    snapshot = {
        "lib": lib,
        "cell": cell,
        "view": view,
        "locks": locks,
        "cellview_files_sha256": cellview_files_sha256,
        "open_cellview": open_state,
        "modified": bool(open_state.get("modified")),
        "probe_source": probe_source,
    }
    snapshot["state_sha256"] = _handoff_sha(snapshot)
    return snapshot


def preflight_cellview_mutation(*, lib: str, cell: str, view: str = "schematic",
                                workspace: str | Path | None = None, client=None, runner=None,
                                data_dir: str | Path | None = None,
                                interaction_mode: str | None = None,
                                run_id: str | None = None,
                                settings: Any | None = None,
                                side_by_side_path: str | Path | None = None) -> dict[str, Any]:
    """Inspect locks and unsaved edits and either issue a card or auto-draft in autonomous mode."""
    from ..interaction_mode import resolve_interaction_mode
    from ..state_card import ActionRequiredStore

    effective_data_dir = data_dir if data_dir is not None else (
        getattr(settings, "data_dir", None) if settings is not None else None
    )
    mode_info = resolve_interaction_mode(
        arguments=({"interaction_mode": interaction_mode} if interaction_mode is not None else None),
        run_id=run_id,
        data_dir=effective_data_dir,
        settings=settings,
    )
    mode = mode_info["interaction_mode"]
    suppress = bool(mode_info["suppress_user_prompt"])
    probe_dir = (Path(effective_data_dir) / "gui_handoff_probes") if effective_data_dir else None
    snapshot = live_cellview_snapshot(lib=lib, cell=cell, view=view, workspace=workspace,
                                      client=client, runner=runner, probe_dir=probe_dir)
    snap_sha = _handoff_sha(snapshot)
    if not snapshot["locks"] and not snapshot["modified"]:
        return {
            "status": "ready",
            "context_snapshot": snapshot,
            "context_snapshot_sha256": snap_sha,
            "interaction_mode": mode,
            "interaction_mode_source": mode_info["source"],
            "suppress_user_prompt": suppress,
        }
    store = ActionRequiredStore(effective_data_dir or (Path(workspace) if workspace else Path.cwd()))
    if mode == "autonomous":
        source = Path(workspace).expanduser().resolve() if workspace is not None else None
        if side_by_side_path is None:
            base_root = (
                Path(effective_data_dir).expanduser()
                if effective_data_dir is not None
                else (source.parent if source is not None else Path.cwd())
            )
            target = (
                base_root / "side_by_side_drafts" / f"{lib}__{cell}__{view}_{snap_sha[:10]}"
            ).resolve()
        else:
            target = Path(side_by_side_path).expanduser().resolve()
        if source is not None and (
            target == source or target.is_relative_to(source) or source.is_relative_to(target)
        ):
            return {
                "status": "blocked",
                "reason": "side_by_side_path_must_be_separate",
                "interaction_mode": "autonomous",
                "interaction_mode_source": mode_info["source"],
                "suppress_user_prompt": True,
            }
        if runner is None and target.exists() and _cellview_lock_paths(target):
            return {
                "status": "blocked",
                "reason": "side_by_side_path_contains_lock",
                "interaction_mode": "autonomous",
                "interaction_mode_source": mode_info["source"],
                "suppress_user_prompt": True,
            }
        draft_dir = target / lib / cell / view
        if runner is not None:
            try:
                copy_receipt = _copy_side_by_side_cellview(
                    source=source, target=target, lib=lib, cell=cell, view=view, runner=runner,
                )
                copy_receipt["receipt_persisted"] = False
            except RuntimeError:
                if source is not None and source.exists():
                    copy_receipt = _copy_side_by_side_cellview(
                        source=source, target=target, lib=lib, cell=cell, view=view, runner=None,
                    )
                    draft_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                    try:
                        _write(target / "side_by_side_receipt.json", copy_receipt, durable=True)
                    except OSError:
                        copy_receipt["receipt_persisted"] = False
                    else:
                        copy_receipt["receipt_persisted"] = True
                else:
                    runner.run_command(f"mkdir -p {shlex.quote(str(draft_dir))}", timeout=15)
                    copy_receipt = {
                        "source": str(source) if source is not None else None,
                        "target": str(target),
                        "draft_dir": str(draft_dir),
                        "sch_oa_path": None,
                        "sch_oa_sha256": None,
                        "copied": False,
                        "locks_removed": True,
                        "reason": f"Saved OA cellview {lib}/{cell}/{view} was not found; created clean isolated draft directory",
                        "receipt_persisted": False,
                    }
            copy_receipt.setdefault("draft_dir", str(draft_dir))
        else:
            if source is not None and source.exists():
                copy_receipt = _copy_side_by_side_cellview(
                    source=source, target=target, lib=lib, cell=cell, view=view, runner=None,
                )
                draft_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                copy_receipt.setdefault("draft_dir", str(draft_dir))
            else:
                draft_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                copy_receipt = {
                    "source": str(source) if source is not None else None,
                    "target": str(target),
                    "draft_dir": str(draft_dir),
                    "sch_oa_path": None,
                    "sch_oa_sha256": None,
                    "copied": False,
                    "locks_removed": True,
                    "reason": f"Saved OA cellview {lib}/{cell}/{view} was not found; created clean isolated draft directory",
                }
            try:
                _write(target / "side_by_side_receipt.json", copy_receipt, durable=True)
            except OSError:
                copy_receipt["receipt_persisted"] = False
            else:
                copy_receipt["receipt_persisted"] = True
        prompt = store.create_action_prompt(
            kind="virtuoso_live_lock_or_unsaved",
            title="Review live Virtuoso cellview state",
            summary=(
                "[autonomous] A live .cdslck lock or unsaved OA cellview was detected; "
                "automatically created an isolated side-by-side draft."
            ),
            options=_handoff_choices(),
            context_snapshot=snapshot,
            resume_tool="virtuoso_gui_handoff",
            resume_args_template={"lib": lib, "cell": cell, "view": view},
        )
        auto_prompt_id = prompt["action_required"]["prompt_id"]
        resolved = store.resolve_action_prompt(
            auto_prompt_id,
            "create_side_by_side_draft",
            live_snapshot_fn=lambda _p=None: snapshot,
        )
        side_by_side = {
            "path": str(target),
            "draft_dir": str(draft_dir),
            **copy_receipt,
        }
        return {
            **resolved,
            "status": "resolved",
            "prompt_id": auto_prompt_id,
            "decision": "create_side_by_side_draft",
            "handoff": "side_by_side",
            "autonomous_decision": True,
            "autonomous_rationale": (
                "Autonomous mode detected a live .cdslck lock or unsaved OA cellview and "
                "isolated work into a clean side-by-side draft without modifying live edits."
            ),
            "side_by_side": side_by_side,
            "side_by_side_path": str(target),
            "copy_receipt": copy_receipt,
            "sch_oa_sha256": copy_receipt.get("sch_oa_sha256"),
            "context_snapshot": snapshot,
            "context_snapshot_sha256": snap_sha,
            "interaction_mode": "autonomous",
            "interaction_mode_source": mode_info["source"],
            "suppress_user_prompt": True,
        }
    card = store.create_action_prompt(
        kind="virtuoso_live_lock_or_unsaved",
        title="Review live Virtuoso cellview state",
        summary=("A live .cdslck lock or unsaved OA cellview was detected. "
                 "Choose how the handoff should proceed."),
        options=_handoff_choices(), context_snapshot=snapshot,
        resume_tool="virtuoso_gui_handoff",
        resume_args_template={"lib": lib, "cell": cell, "view": view},
    )
    card["action_required"]["interaction_mode"] = "interactive"
    card["action_required"]["interaction_mode_source"] = mode_info["source"]
    card["action_required"]["suppress_user_prompt"] = False
    card["interaction_mode"] = "interactive"
    card["interaction_mode_source"] = mode_info["source"]
    card["suppress_user_prompt"] = False
    return card


def _copy_side_by_side_cellview(*, source: Path | None, target: Path, lib: str,
                                cell: str, view: str, runner=None) -> dict[str, Any]:
    """Copy one saved OA cellview into a clean, independent draft directory."""
    if runner is not None:
        source_q, target_q = shlex.quote(str(source or ".")), shlex.quote(str(target))
        pattern = shlex.quote(f"*/{lib}/{cell}/{view}/sch.oa")
        command = (
            f"set -eu; src=$(find {source_q} -type f -path {pattern} "
            "-print -quit 2>/dev/null); test -n \"$src\"; srcdir=$(dirname \"$src\"); "
            f"mkdir -p {target_q}/{shlex.quote(lib)}/{shlex.quote(cell)}/{shlex.quote(view)}; "
            f"cp -a \"$srcdir\"/. {target_q}/{shlex.quote(lib)}/{shlex.quote(cell)}/{shlex.quote(view)}/; "
            f"find {target_q} -type f \\( -name '*.cdslck*' -o -name '*.lck' \\) -delete; "
            f"sha256sum {target_q}/{shlex.quote(lib)}/{shlex.quote(cell)}/{shlex.quote(view)}/sch.oa"
        )
        result = runner.run_command(command, timeout=30)
        stdout = str(getattr(result, "stdout", "") or "")
        digest = None
        match = re.search(r"\b([0-9a-fA-F]{64})\b", stdout)
        if match:
            digest = match.group(1).lower()
        if getattr(result, "returncode", 1) != 0 or digest is None:
            raise RuntimeError("Could not copy and hash the saved OA cellview")
        return {"source": str(source) if source is not None else None, "target": str(target),
                "sch_oa_path": f"{target}/{lib}/{cell}/{view}/sch.oa", "sch_oa_sha256": digest,
                "copied": True, "locks_removed": True}

    if source is None or not source.exists():
        raise FileNotFoundError("The live OA workspace is unavailable for side-by-side copy")
    target.mkdir(parents=True, exist_ok=True, mode=0o700)
    candidates = [source / lib / cell / view, source / cell / view, source / lib / cell]
    source_view = next((path for path in candidates if (path / "sch.oa").is_file()), None)
    if source_view is None:
        for path in source.rglob("sch.oa"):
            if path.parent.name == view and cell in path.parts and lib in path.parts:
                source_view = path.parent
                break
    if source_view is None:
        return {"source": str(source) if source is not None else None, "target": str(target),
                "sch_oa_path": None, "sch_oa_sha256": None, "copied": False,
                "locks_removed": True, "reason": f"Saved OA cellview {lib}/{cell}/{view} was not found"}
    destination = target / lib / cell / view
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    for item in source_view.iterdir():
        if ".cdslck" in item.name.casefold() or item.name.casefold().endswith(".lck"):
            continue
        target_item = destination / item.name
        if item.is_dir():
            shutil.copytree(item, target_item, dirs_exist_ok=True)
        elif item.is_file():
            shutil.copy2(item, target_item)
    oa = destination / "sch.oa"
    if not oa.is_file():
        raise RuntimeError("Side-by-side OA copy did not produce sch.oa")
    digest = hashlib.sha256(oa.read_bytes()).hexdigest()
    return {"source": str(source_view), "target": str(target), "sch_oa_path": str(oa),
            "sch_oa_sha256": digest, "copied": True, "locks_removed": True}


def _attach_interaction_mode_metadata(payload: dict[str, Any], mode_info: dict[str, Any]) -> dict[str, Any]:
    """Attach resolved interaction mode metadata to a handoff/drift response dict."""
    mode = mode_info["interaction_mode"]
    source = mode_info["source"]
    suppress = bool(mode_info["suppress_user_prompt"])
    out = {
        **payload,
        "interaction_mode": mode,
        "interaction_mode_source": source,
        "suppress_user_prompt": suppress,
    }
    if isinstance(out.get("action_required"), dict):
        out["action_required"] = {
            **out["action_required"],
            "interaction_mode": mode,
            "interaction_mode_source": source,
            "suppress_user_prompt": suppress,
        }
    return out


def resolve_cellview_preflight(*, prompt_id: str, decision: str, lib: str, cell: str,
                               view: str = "schematic", workspace: str | Path | None = None,
                               client=None, runner=None, data_dir: str | Path | None = None,
                               side_by_side_path: str | Path | None = None,
                               expected_snapshot_sha256: str | None = None,
                               interaction_mode: str | None = None,
                               run_id: str | None = None,
                               settings: Any | None = None) -> dict[str, Any]:
    """Resolve a handoff card only after probing the current lock/dirty state."""
    from ..interaction_mode import resolve_interaction_mode
    from ..state_card import ActionRequiredStore

    if decision not in GUI_HANDOFF_CHOICES:
        raise ValueError(f"Unknown GUI handoff decision {decision!r}")
    effective_data_dir = data_dir if data_dir is not None else (
        getattr(settings, "data_dir", None) if settings is not None else None
    )
    mode_info = resolve_interaction_mode(
        arguments=({"interaction_mode": interaction_mode} if interaction_mode is not None else None),
        run_id=run_id,
        data_dir=effective_data_dir,
        settings=settings,
    )
    store = ActionRequiredStore(effective_data_dir or (Path(workspace) if workspace else Path.cwd()))
    probe_dir = (
        (Path(effective_data_dir) / "gui_handoff_probes")
        if effective_data_dir
        else Path(tempfile.gettempdir()) / "edastack-gui-probes"
    )
    # Fail closed if the caller pinned a context snapshot hash that no longer matches the pending prompt.
    stored_prompt = None
    try:
        stored_prompt = store.get(prompt_id)
    except Exception:
        stored_prompt = None
    stored_probe_source = (
        (stored_prompt.get("context_snapshot") or {}).get("probe_source")
        if isinstance(stored_prompt, dict)
        else None
    )
    probe_force_local = stored_probe_source == "local"
    probe_allow_local_fallback = stored_probe_source != "remote"
    probe = lambda _prompt=None: live_cellview_snapshot(
        lib=lib, cell=cell, view=view, workspace=workspace, client=client, runner=runner,
        probe_dir=probe_dir, allow_local_fallback=probe_allow_local_fallback,
        force_local=probe_force_local,
    )
    if expected_snapshot_sha256 and isinstance(stored_prompt, dict):
        expected_recorded = stored_prompt.get("context_snapshot_sha256")
        if expected_recorded and expected_snapshot_sha256 != expected_recorded:
            return _attach_interaction_mode_metadata({
                "status": "drift_detected",
                "drift_detected": True,
                "reason": "context_snapshot_sha256_mismatch",
                "prompt_id": prompt_id,
                "expected_context_snapshot_sha256": expected_recorded,
                "provided_context_snapshot_sha256": expected_snapshot_sha256,
            }, mode_info)
    # A save-and-continue decision is allowed to observe the expected clean
    # post-save state.  The generic state-card resolver treats that transition
    # as drift, which used to issue a second lock card after the GUI released
    # its lock.  Verify no unexpected pre-save drift before saving and
    # downgrading the attached cellview, then settle the original card directly.
    saved_record = None
    if decision == "save_and_continue" and client is not None:
        pre_save = probe()
        pre_save_sha = _handoff_sha(pre_save)
        recorded_sha = stored_prompt.get("context_snapshot_sha256") if isinstance(stored_prompt, dict) else None
        if recorded_sha and pre_save_sha != recorded_sha and (pre_save["locks"] or pre_save["modified"]):
            reissued = store.resolve_action_prompt(prompt_id, decision, live_snapshot_fn=lambda _p=None: pre_save)
            return _attach_interaction_mode_metadata(reissued, mode_info)
        script = (
            f'let((cv saved win) cv=dbFindOpenCellViewByName({_quote(lib)} {_quote(cell)} {_quote(view)}) '
            'if(cv then saved=dbSave(cv)) '
            "win=when(isCallable('hiGetCurrentWindow) hiGetCurrentWindow()) "
            "when(cv && saved && win && isCallable('geGetEditCellView) && geGetEditCellView(win) == cv "
            "&& isCallable('geChangeEditMode) errset(geChangeEditMode(\"r\") t)) "
            'when(cv && saved && cv~>mode != "r" dbReopen(cv "r")) '
            'list("saved_and_released" saved when(cv cv~>mode)))'
        )
        try:
            probe_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            saved_record = _skill_record(client, script, lambda: 20, probe_dir, "gui-handoff-save")
            if not (saved_record and saved_record[0] == "saved_and_released" and saved_record[1] is True):
                return {"status": "failed", "summary": "GUI save did not confirm lock release",
                        "save_record": saved_record or []}
        except Exception as exc:
            return {"status": "failed", "summary": f"GUI save failed: {exc}"}
    fresh_after_save = probe() if decision == "save_and_continue" else None
    if decision == "save_and_continue" and fresh_after_save and not fresh_after_save["locks"] and not fresh_after_save["modified"]:
        resolved_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        try:
            with store.connect() as db:
                changed = db.execute(
                    "UPDATE action_prompts SET status='resolved', decision=?, resolved_at=? "
                    "WHERE prompt_id=? AND status='pending'",
                    (decision, resolved_at, prompt_id),
                ).rowcount
            if changed:
                resolved = {"status": "resolved", "prompt_id": prompt_id, "decision": decision,
                            "resolved_at": resolved_at, "post_save_clean": True,
                            **({"save_record": saved_record} if saved_record is not None else {})}
            else:
                resolved = store.resolve_action_prompt(prompt_id, decision, live_snapshot_fn=probe)
        except (OSError, ValueError):
            resolved = store.resolve_action_prompt(prompt_id, decision, live_snapshot_fn=probe)
    else:
        resolved = store.resolve_action_prompt(
            prompt_id,
            decision,
            live_snapshot_fn=(lambda _p=None: fresh_after_save) if fresh_after_save is not None else probe,
        )
    if resolved.get("status") != "resolved":
        return _attach_interaction_mode_metadata(resolved, mode_info)
    if decision == "abort":
        return {**resolved, "handoff": "aborted"}
    if decision == "create_side_by_side_draft":
        source = Path(workspace).expanduser().resolve() if workspace is not None else None
        if side_by_side_path is None:
            # Keep the generated draft outside the live workspace so it cannot
            # inherit its lock or be mistaken for an in-place replacement.
            remote_state = source.parent if source is not None else Path(data_dir or Path.cwd())
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "_" + uuid.uuid4().hex[:6]
            target = (remote_state / "side_by_side" / f"{lib}__{cell}__{stamp}").resolve()
        else:
            target = Path(side_by_side_path).expanduser().resolve()
        if source is not None:
            if target == source or target.is_relative_to(source) or source.is_relative_to(target):
                return {"status": "blocked", "reason": "side_by_side_path_must_be_separate"}
        if target.exists() and _cellview_lock_paths(target):
            return {"status": "blocked", "reason": "side_by_side_path_contains_lock"}
        used_local_copy = runner is None
        if runner is not None:
            try:
                copy_receipt = _copy_side_by_side_cellview(
                    source=source, target=target, lib=lib, cell=cell, view=view, runner=runner,
                )
            except RuntimeError:
                if source is not None and source.exists():
                    copy_receipt = _copy_side_by_side_cellview(
                        source=source, target=target, lib=lib, cell=cell, view=view, runner=None,
                    )
                    used_local_copy = True
                else:
                    raise
        else:
            copy_receipt = _copy_side_by_side_cellview(
                source=source, target=target, lib=lib, cell=cell, view=view, runner=None,
            )
        try:
            if used_local_copy:
                _write(target / "side_by_side_receipt.json", copy_receipt, durable=True)
        except OSError:
            copy_receipt["receipt_persisted"] = False
        else:
            copy_receipt["receipt_persisted"] = used_local_copy
        return {**resolved, "handoff": "side_by_side", "side_by_side_path": str(target),
                "copy_receipt": copy_receipt, "sch_oa_sha256": copy_receipt.get("sch_oa_sha256")}
    if client is not None and saved_record is None:
        # A non-save decision does not need a second SKILL call.  This branch is
        # retained for callers that resolve a clean prompt through an attached
        # client and expect a durable save receipt in the response.
        saved_record = []
    fresh = live_cellview_snapshot(lib=lib, cell=cell, view=view, workspace=workspace,
                                   client=client, runner=runner, probe_dir=probe_dir,
                                   allow_local_fallback=probe_allow_local_fallback,
                                   force_local=probe_force_local)
    if fresh["locks"] or fresh["modified"]:
        return preflight_cellview_mutation(
            lib=lib, cell=cell, view=view, workspace=workspace,
            client=client, runner=runner, data_dir=data_dir,
            interaction_mode=interaction_mode, run_id=run_id, settings=settings,
            side_by_side_path=side_by_side_path,
        )
    return {**resolved, "handoff": "saved_and_continue", "context_snapshot": fresh,
            "context_snapshot_sha256": _handoff_sha(fresh)}


def launch_gui_virtuoso(*, runner, executable: str = "virtuoso", cds_lib: str | None = None,
                        desktop: dict[str, Any] | None = None, log_path: str | None = None,
                        extra_args: Sequence[str] = (), session_dir: str | Path | None = None,
                        workspace: str | Path | None = None, bridge_setup: str | None = None,
                        bridge_port: int | None = None, profile: str | None = None,
                        target: dict[str, str] | None = None) -> dict[str, Any]:
    """Start GUI Virtuoso with an isolated bridge listener and return its receipt."""
    desktop = desktop or discover_active_desktop(runner=runner)
    if not desktop.get("available"):
        return {"status": "unavailable", "reason": "active GNOME/Xwayland desktop not found", "desktop": desktop}
    log_path = log_path or "/tmp/edastack-gui-virtuoso.log"
    session_dir = Path(session_dir or (Path(workspace).expanduser() / "gui_session"
                                       if workspace else Path("/tmp") / ("edastack-gui-session-" + uuid.uuid4().hex[:10])))
    session_dir_text = str(session_dir)
    init_path = session_dir / "gui_bridge_init.il"
    session_path = session_dir / _GUI_SESSION_NAME
    # The bridge daemon is loaded by the GUI's own CIW through -replay.  Port
    # zero is replaced by a free loopback port before the replay starts, so the
    # GUI and managed headless generations never share a listener or token.
    setup = bridge_setup or os.environ.get("VB_DAEMON_SETUP") or "ramic_bridge.il"
    setup_path = Path(setup)
    bridge_il = (setup_path.with_name("ramic_bridge.il") if setup_path.is_absolute() else setup_path)
    daemon_path = bridge_il.with_name("ramic_bridge_daemon_3.py")
    init = ("; EDA AgentStack dedicated GUI bridge\n"
            'setShellEnvVar("RB_DAEMON_PATH" "__GUI_BRIDGE_DAEMON__")\n'
            'setShellEnvVar("RB_PYTHON_PATH" "python3")\n'
            'setShellEnvVar("RB_PORT" "__GUI_BRIDGE_PORT__")\n'
            'setShellEnvVar("RB_AUTO_PORT" "0")\n'
            'setShellEnvVar("RB_LISTEN_ALL" "0")\n'
            f'setShellEnvVar("RB_SCRATCH_ROOT" "{str(session_dir).replace(chr(92), "/")}")\n'
            "if(isCallable('RBSetPort) then RBSetPort(atoi(\"__GUI_BRIDGE_PORT__\")) else load(\"__GUI_BRIDGE_IL__\"))\n")
    encoded = base64.b64encode(init.encode("ascii")).decode("ascii")
    requested_port = bridge_port if type(bridge_port) is int and 1 <= bridge_port <= 65535 else 0
    args = [executable, *extra_args, "-replay", str(init_path)]
    if cds_lib:
        args.extend(["-cdslib", cds_lib])
    session_values = [shlex.quote(json.dumps(value)) for value in (
        "started", desktop.get("display"), str(workspace) if workspace is not None else None,
        cds_lib, profile, str(session_dir / "gui_bridge.sock"), str(session_dir / "gui_bridge.pipe"),
    )]
    session_printf = (
        "printf '{\\\"status\\\":%s,\\\"pid\\\":%s,\\\"display\\\":%s,"
        "\\\"workspace\\\":%s,\\\"cds_lib\\\":%s,\\\"profile\\\":%s,"
        "\\\"bridge\\\":{\\\"transport\\\":\\\"tcp\\\",\\\"host\\\":\\\"127.0.0.1\\\","
        "\\\"port\\\":%s,\\\"socket\\\":%s,\\\"pipe\\\":%s}}\\n' "
        + f"{session_values[0]} \"$pid\" " + " ".join(session_values[1:5])
        + " \"$port\" " + " ".join(session_values[5:])
        + f" > {shlex.quote(str(session_path))}; "
    )
    bridge_il_default = str(bridge_il).replace("\\", "/")
    daemon_default = str(daemon_path).replace("\\", "/")
    resolve_bridge_cmd = (
        f"bridge_il={shlex.quote(bridge_il_default)}; daemon_py={shlex.quote(daemon_default)}; "
        "if [ ! -f \"$bridge_il\" ]; then "
        "found=$(find /tmp/virtuoso_bridge_* \"$HOME/.virtuoso-bridge\" -maxdepth 3 -name ramic_bridge.il -type f 2>/dev/null | head -n 1); "
        "if [ -n \"$found\" ]; then bridge_il=\"$found\"; daemon_py=\"$(dirname \"$found\")/ramic_bridge_daemon_3.py\"; fi; "
        "fi; "
    )
    command = (
        f"umask 077; mkdir -p {shlex.quote(session_dir_text)}; "
        f"printf %s {shlex.quote(encoded)} | base64 -d > {shlex.quote(str(init_path))}; "
        + resolve_bridge_cmd
        + f"port={requested_port}; if [ \"$port\" -eq 0 ]; then port=$(python3 -c 'import socket; s=socket.socket(); s.bind((\"127.0.0.1\",0)); print(s.getsockname()[1]); s.close()'); fi; export RB_PORT=\"$port\"; "
        f"sed -i -e \"s/__GUI_BRIDGE_PORT__/$port/g\" -e \"s|__GUI_BRIDGE_IL__|$bridge_il|g\" -e \"s|__GUI_BRIDGE_DAEMON__|$daemon_py|g\" {shlex.quote(str(init_path))}; "
        f"export DISPLAY={shlex.quote(str(desktop['display']))} "
        f"XAUTHORITY={shlex.quote(str(desktop['xauthority']))} "
        f"DBUS_SESSION_BUS_ADDRESS={shlex.quote(str(desktop['dbus_session_bus_address']))}; "
        f"cd {shlex.quote(str(workspace or session_dir))}; "
        f"nohup {shlex.join(args)} > {shlex.quote(log_path)} 2>&1 </dev/null & pid=$!; "
        + session_printf
        + f"printf 'started=%s\\nbridge_port=%s\\nsession_dir=%s\\n' \"$pid\" \"$port\" {shlex.quote(session_dir_text)}"
    )
    result = runner.run_command(command, timeout=15)
    text = str(getattr(result, "stdout", "") or "")
    match = re.search(r"(?:started|existing|gui_pid)=(\d+)", text)
    pid = int(match.group(1)) if match else None
    port_match = re.search(r"bridge_port=(\d+)", text)
    port = int(port_match.group(1)) if port_match else requested_port or None
    status = "started" if "started=" in text and pid else "existing" if "existing=" in text and pid else "unknown"
    receipt = {"status": status, "pid": pid, "desktop": desktop, "display": desktop.get("display"),
            "workspace": str(workspace) if workspace is not None else None, "cds_lib": cds_lib,
            "command": command, "log_path": log_path, "session_dir": session_dir_text,
            "bridge": {"transport": "tcp", "host": "127.0.0.1", "port": port,
                        "socket": str(session_dir / "gui_bridge.sock"),
                        "pipe": str(session_dir / "gui_bridge.pipe"),
                        "init": str(init_path)},
            "stdout": text, "stderr": str(getattr(result, "stderr", "") or ""),
            "returncode": getattr(result, "returncode", None), "profile": profile,
            "target": target or {}}
    receipt["bridge_port"] = port
    receipt["bridge_socket"] = str(session_dir / "gui_bridge.sock")
    receipt["bridge_pipe"] = str(session_dir / "gui_bridge.pipe")
    receipt["socket"] = receipt["bridge_socket"]
    receipt["pipe"] = receipt["bridge_pipe"]
    if pid and port:
        session = {**receipt, "bridge_port": port, "session_path": str(session_path)}
        try:
            session_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            _write(session_path, session, durable=True)
        except OSError:
            pass
        receipt["session"] = session
    return receipt


def gui_handoff(*, runner=None, lib: str, cell: str, view: str = "schematic", workspace: str | Path | None = None,
                action: str = "handoff", profile: str | None = None, client=None,
                data_dir: str | Path | None = None, decision: str | None = None,
                prompt_id: str | None = None, side_by_side_path: str | Path | None = None,
                cds_lib: str | None = None, bridge_setup: str | None = None,
                context_snapshot_sha256: str | None = None,
                interaction_mode: str | None = None, run_id: str | None = None,
                settings: Any | None = None) -> dict[str, Any]:
    """Perform a lazy GUI handoff while preserving the headless default."""
    if workspace is None and cds_lib:
        cds_path = Path(cds_lib).expanduser()
        if cds_path.exists():
            workspace = cds_path.parent if cds_path.is_file() else cds_path
    tunnel = None
    local_gate_workspace = (
        action in {"preflight", "resolve", "resume"}
        and workspace is not None
        and Path(workspace).expanduser().exists()
    )
    if runner is None and not local_gate_workspace:
        _load_environment(profile)
        from virtuoso_bridge.transport.tunnel import SSHClient

        tunnel = SSHClient.from_env(keep_remote_files=True, profile=profile, read_selection=False)
        runner = runner_for_client(tunnel)
    try:
        if action in {"resolve", "resume"}:
            if not prompt_id or not decision:
                raise ValueError("resolve requires prompt_id and decision")
            return resolve_cellview_preflight(
                prompt_id=prompt_id, decision=decision, lib=lib, cell=cell,
                view=view, workspace=workspace, client=client, runner=runner,
                data_dir=data_dir, side_by_side_path=side_by_side_path,
                expected_snapshot_sha256=context_snapshot_sha256,
                interaction_mode=interaction_mode, run_id=run_id, settings=settings,
            )
        gate = preflight_cellview_mutation(
            lib=lib, cell=cell, view=view, workspace=workspace, client=client,
            runner=runner, data_dir=data_dir, interaction_mode=interaction_mode,
            run_id=run_id, settings=settings, side_by_side_path=side_by_side_path,
        )
        if gate.get("status") in {"action_required", "resolved", "blocked"} or action == "preflight":
            return gate
        session_root = (Path(workspace).expanduser() / "gui_session" if workspace else
                        Path("/tmp") / ("edastack-gui-session-" + uuid.uuid4().hex[:10]))
        receipt = launch_gui_virtuoso(
            runner=runner, cds_lib=cds_lib, workspace=workspace, session_dir=session_root,
            bridge_setup=bridge_setup,
            profile=profile, target={"lib": lib, "cell": cell, "view": view},
            desktop=discover_active_desktop(runner=runner),
        )
        if receipt.get("session"):
            record = receipt["session"]
            local_path = _write_gui_session(record, data_dir=data_dir, workspace=workspace)
            record = {**record, "session_path": local_path or record.get("session_path")}
            receipt["session"] = record
        return {"status": "ready" if receipt.get("status") in {"started", "existing"} else receipt.get("status"),
                "handoff": receipt, "context_snapshot": gate.get("context_snapshot"),
                "profile": profile, "mode": "gui", "gui_session": receipt.get("session"),
                "interaction_mode": gate.get("interaction_mode"),
                "interaction_mode_source": gate.get("interaction_mode_source"),
                "suppress_user_prompt": gate.get("suppress_user_prompt")}
    finally:
        if tunnel is not None:
            tunnel.close()

def _existing_client(profile: str | None, timeout: float, *, instance: dict | None = None,
                     gui_session: dict | None = None):
    profile = _load_environment((gui_session or {}).get("profile") or profile)
    from virtuoso_bridge.transport.tunnel import SSHClient
    from virtuoso_bridge.virtuoso.basic.bridge import VirtuosoClient
    if gui_session is not None:
        endpoint = gui_session.get("bridge") or {}
        remote_port = endpoint.get("port") or gui_session.get("bridge_port") or gui_session.get("port")
        if type(remote_port) is not int or not 1 <= remote_port <= 65535:
            raise NotConfigured("The bound GUI session has no valid bridge port")
        from virtuoso_bridge.virtuoso.basic.bridge import VirtuosoClient
        from virtuoso_bridge.transport.tunnel import SSHClient

        # Construct from the profile's host roles, then pin only this private
        # forward to the GUI listener.  Managed profiles reject a configured
        # selected port during headless admission, even though this endpoint
        # is explicitly a GUI bridge and has its own port.
        tunnel = SSHClient.from_env(keep_remote_files=True, profile=profile, read_selection=False)
        tunnel._port = remote_port
        tunnel._local_port = remote_port
        tunnel._headless = None
        from .managed_lifecycle import _cleanup_failed_tunnel, _install_tunnel_readiness_guard
        try:
            # A local desktop uses the bridge port directly.  A remote desktop
            # gets one private forward owned by this read-only client.
            if tunnel.ssh_runner is not None:
                _install_tunnel_readiness_guard(tunnel, lambda: timeout)
                tunnel.ensure_tunnel()
            token = gui_session.get("daemon_token") or tunnel.read_daemon_token()
            if not token:
                raise NotConfigured("The bound GUI session has no authenticated bridge credential")
            client = VirtuosoClient(host="127.0.0.1", port=tunnel.port,
                                    timeout=math.ceil(timeout), tunnel=_PinnedTunnel(tunnel),
                                    daemon_token=token, log_to_ciw=False)
            return client, {"profile": profile, "mode": "gui", "gui_session": gui_session,
                            "port": tunnel.port, "target": gui_session.get("target")}
        except BaseException:
            _cleanup_failed_tunnel(tunnel)
            raise
    if instance is not None:
        from virtuoso_bridge.managed_virtuoso import InstanceRecord, ManagedVirtuoso
        from .managed_lifecycle import (
            _TUNNEL_READY_TIMEOUT_SECONDS,
            _cleanup_failed_tunnel,
            _install_tunnel_readiness_guard,
            _is_connection_refused,
            _terminate_owned_tunnel_proc,
            _tunnel_proc,
        )
        binding = InstanceRecord.from_dict(instance)
        tunnel = SSHClient.from_env(keep_remote_files=True, profile=profile, read_selection=False)
        deadline = time.monotonic() + timeout
        _install_tunnel_readiness_guard(tunnel, lambda: max(0.1, deadline - time.monotonic()))
        retry_until = min(deadline, time.monotonic() + _TUNNEL_READY_TIMEOUT_SECONDS)
        delay = 0.1
        try:
            while True:
                try:
                    client = ManagedVirtuoso(tunnel).connect(binding, deadline=deadline)
                    break
                except Exception as exc:
                    if not _is_connection_refused(exc):
                        raise
                    left = min(retry_until - time.monotonic(), deadline - time.monotonic())
                    if left <= 0:
                        raise
                    proc = _tunnel_proc(tunnel)
                    if proc is not None and proc.poll() is not None:
                        _terminate_owned_tunnel_proc(tunnel)
                    time.sleep(min(delay, left))
                    delay = min(delay * 1.5, 0.5)
            endpoint_info = {"profile": profile, "mode": "headless", "instance": instance}
            bound_port = getattr(tunnel, "port", None)
            if type(bound_port) is int and 1 <= bound_port <= 65535:
                endpoint_info["local_port"] = bound_port
            return client, endpoint_info
        except BaseException:
            _cleanup_failed_tunnel(tunnel)
            raise
    from virtuoso_bridge.env import virtuoso_lifecycle_from_env
    mode, lifecycle = virtuoso_lifecycle_from_env(profile)
    if mode == "headless" or lifecycle == "managed":
        raise NotConfigured("Managed profile requires a sealed generation binding")
    state = SSHClient.read_state(profile)
    if not state or not SSHClient.is_running(profile):
        raise NotConfigured("No live saved bridge connection for this profile; no startup or recovery was attempted")
    tunnel = SSHClient.from_env(keep_remote_files=True, profile=profile)
    try:
        # This API reads existing credentials, never provisions or refreshes them.
        token = tunnel.read_daemon_token()
        if not token:
            raise NotConfigured("Saved endpoint has no existing authenticated bridge credential")
        client = VirtuosoClient(host="127.0.0.1", port=state["port"], timeout=math.ceil(timeout),
                                tunnel=_PinnedTunnel(tunnel), daemon_token=token, log_to_ciw=False)
        return client, {"profile": profile, "local_port": state["port"], "mode": state.get("mode"),
                        "target": state.get("target"), "selected_instance": tunnel.instance_record}
    except BaseException:
        tunnel.close()
        raise


def _verify_stage_oa(client, endpoint, request, directory, *, before=None, completed_read_only_session=None):
    probe = request.get("_stage_probe")
    if probe is None:
        return None
    from ..stages import _maestro_binding_valid, _native_evidence_worker

    directory.mkdir()
    proof = _native_evidence_worker(probe, directory, client=client, endpoint=endpoint)
    revisions = {role: item["sha256"] for role, item in proof["revisions"].items()}
    if revisions != probe["revisions"]:
        raise ValueError("Saved OA revisions differ from the frozen stage inputs")
    if before and any(item.get("path") != before["revisions"][role].get("path")
                      for role, item in proof["revisions"].items()):
        raise ValueError("The saved OA file paths changed during the Maestro run")
    if probe.get("maestro"):
        binding = proof["maestro"]
        if (before and binding and completed_read_only_session
                and before["maestro"]["session"] == binding["session"] == completed_read_only_session
                and proof["revisions"]["maestro_setup"].get("format") == "ic26.1-binary"):
            # The completed history can mark a verified read-only IC26.1 session dirty.
            # Keep the observed flag in the proof and require the other binding fields to match.
            binding = {**binding, "dirty": False}
        if not _maestro_binding_valid(binding, probe["maestro"]["tb"]):
            raise ValueError("The open Maestro setup does not identify the frozen testbench and DUT")
        if before and before["maestro"] != binding:
            raise ValueError("Maestro history was not bound to the frozen setup and revisions")
    _write(directory / "stage-oa.json", proof)
    return proof


def _gds_structure(path, top, ports, *, structure_names=False):
    """Check the streamed top, hierarchy, drawing layers and pin texts."""
    from graphlib import CycleError, TopologicalSorter

    structures, geometry, labels = {}, set(), {}
    name = element = layer = purpose = text = reference = None
    array_size = None
    structure = False
    coordinates = 0
    with path.open("rb") as stream:
        seen_header = seen_library = seen_library_name = seen_units = False
        while header := stream.read(4):
            if len(header) != 4:
                raise ValueError("Truncated GDS record header")
            length, record, data_type = struct.unpack(">HBB", header)
            if length < 4 or length % 2:
                raise ValueError("Invalid GDS record length")
            payload = stream.read(length - 4)
            if len(payload) != length - 4:
                raise ValueError("Truncated GDS record")
            if not seen_header:
                if (record, data_type, length) != (0, 2, 6):
                    raise ValueError("GDS header is missing")
                seen_header = True
            elif record == 1:
                if seen_library or data_type != 2 or length != 28:
                    raise ValueError("Invalid GDS library header")
                seen_library = True
            elif record == 2:
                if not seen_library or seen_library_name or data_type != 6 or not payload.strip(b"\0"):
                    raise ValueError("Invalid GDS library name")
                seen_library_name = True
            elif record == 3:
                if not seen_library_name or seen_units or data_type != 5 or length != 20:
                    raise ValueError("Invalid GDS units")
                seen_units = True
            elif record == 5:
                if not seen_units or structure or data_type != 2 or length != 28:
                    raise ValueError("Invalid GDS structure header")
                structure = True
            elif record == 6:
                cell = payload.rstrip(b"\0").decode("ascii")
                if not structure or data_type != 6 or name is not None or not cell or cell in structures:
                    raise ValueError("GDS contains an invalid or duplicate structure name")
                name = cell
                structures[name] = set()
            elif record == 7:
                if not structure or name is None or element is not None or length != 4:
                    raise ValueError("GDS structure is incomplete")
                name = None
                structure = False
            elif record in (8, 9, 10, 11, 12, 20, 21, 45):
                if name is None or element is not None:
                    raise ValueError("GDS element is outside a structure")
                element, layer, purpose, text, reference = record, None, None, None, None
                coordinates = 0
                array_size = None
            elif record in (13, 14, 22, 46):
                if len(payload) != 2 or data_type != 2:
                    raise ValueError("Invalid GDS layer or purpose")
                number = struct.unpack(">H", payload)[0]
                if record == 13:
                    layer = number
                else:
                    purpose = number
            elif record == 18:
                reference = payload.rstrip(b"\0").decode("ascii")
            elif record == 19:
                if element != 11 or data_type != 2 or len(payload) != 4 or array_size is not None:
                    raise ValueError("Invalid GDS COLROW record")
                array_size = struct.unpack(">hh", payload)
                if min(array_size) < 1:
                    raise ValueError("GDS array dimensions must be positive")
            elif record == 25:
                text = payload.rstrip(b"\0").decode("ascii")
            elif record == 16:
                if data_type != 3 or len(payload) % 8 or element is None:
                    raise ValueError("Invalid GDS coordinates")
                coordinates += len(payload) // 8
            elif record == 17:
                if data_type != 0 or length != 4:
                    raise ValueError("Invalid GDS element terminator")
                minimum = {8: 4, 9: 2, 11: 3, 45: 5}.get(element, 1)
                if element is None or coordinates < minimum:
                    raise ValueError("GDS element is missing coordinates")
                if element in (10, 11):
                    if not reference or coordinates != (1 if element == 10 else 3):
                        raise ValueError("GDS instance is missing its structure reference or placement coordinates")
                    if element == 11 and array_size is None:
                        raise ValueError("GDS array is missing COLROW dimensions")
                    structures[name].add(reference)
                if element in (8, 9, 12, 45):
                    if layer is None or purpose is None:
                        raise ValueError("GDS geometry or pin text has no layer mapping")
                    if element == 12 and coordinates != 1:
                        raise ValueError("GDS pin text must have exactly one coordinate")
                    if element != 12:
                        geometry.add((layer, purpose))
                    elif name == top and text:
                        labels.setdefault(text, set()).add((layer, purpose))
                element = None
            elif record == 4:
                padding = stream.read(2049)
                if payload or structure or element is not None or len(padding) > 2048 or any(padding):
                    raise ValueError("GDS has an invalid library ending")
                break
        else:
            raise ValueError("GDS is missing ENDLIB")
    references = set().union(*structures.values())
    if not seen_library or not geometry or structures.keys() - references != {top} or references - structures.keys():
        raise ValueError("GDS hierarchy or drawing layers do not prove the requested top cell")
    try:
        TopologicalSorter(structures).prepare()
    except CycleError as exc:
        raise ValueError("GDS structure hierarchy contains a cycle") from exc
    if any(not (labels.get(pin, set()) & mapped_layers) for pin, mapped_layers in ports.items()):
        raise ValueError("GDS top is missing pin texts on their registered stream layers")
    return {"top": top, "structures": tuple(sorted(structures)) if structure_names else len(structures),
            "geometry_layers": sorted(geometry),
            "pin_layers": {pin: sorted(labels[pin] & layers) for pin, layers in ports.items()}}


def _export_stage_layout(client, endpoint, request, directory, remaining, binding):
    from ..pdk_registry import get_pdk_config
    from ..stages import _native_evidence_worker
    from ..virtuoso_vxl_pv import _layout_revision

    design = request["_stage_design"]
    pdk = get_pdk_config(design["pdk"])
    if design["stack"] not in pdk["supported_stacks"]:
        raise ValueError("Frozen layout stage has an unregistered PDK stack")
    lib = _quote(request["lib"])
    tech = _skill_record(client, f"list(techGetTechLibName(ddGetObj({lib})))",
                         remaining, directory, "streamout-technology")
    if tech != [pdk["oa_tech_lib"]]:
        raise ValueError("Saved layout library uses a different OA technology")
    ordered_ports = request["_stage_layout_ports"]
    if (set(ordered_ports) != set(binding["sch_terminals"]) or not binding["conn_ref_ok"]
            or not binding.get("layout_revision") or binding["missing_nets"]):
        raise ValueError("Saved layout binding differs from the stage schematic and port contract")
    layout = {**design, "view": request["layout_view"], "revision_sha256": binding["layout_revision"]}
    port_layers = {
        item["name"]: {tuple(pdk["pin_layers"][lpp]) for label in item["labels"]
                       if (lpp := "/".join(label["lpp"])) in pdk["pin_layers"]}
        for item in binding["terminal_access"] if item["name"] in ordered_ports
    }
    if set(port_layers) != set(ordered_ports) or not all(port_layers.values()):
        raise ValueError("Saved OA ports must have labels on registered pin layers")

    probe = request["_stage_probe"]
    expected = {**probe["revisions"], "layout_rev": binding["layout_revision"]}
    proof_dir = directory / "vxl-stage"
    proof_dir.mkdir()

    def snapshot(folder):
        folder.mkdir()
        proof = _native_evidence_worker(probe, folder, client=client, endpoint=endpoint)
        if {role: item["sha256"] for role, item in proof["revisions"].items()} != expected:
            raise ValueError("Saved OA changed between binding readback and GDS export")
        return proof

    before = snapshot(proof_dir / "before")
    stream_map = pdk["layermap"]
    map_hash = _layout_revision(client, stream_map, remaining)
    if not map_hash:
        raise ValueError("Cannot verify the registered GDS layer map")
    output, log = proof_dir / "layout.gds", proof_dir / "xstream.log"
    before_submit = client.requests.before_submit

    def mark_streamout(handle, skill):
        if before_submit is not None:
            before_submit(handle, skill)
        if "xstOutDoTranslate(" in skill:
            _write(directory / "streamout-start.json", {"request_handle": handle.model_dump(mode="json")}, durable=True)

    with TemporaryDirectory(prefix="xstream-map-") as staging:
        local_map = Path(staging) / "stream.map"
        if client.ssh_runner is None:
            shutil.copyfile(stream_map, local_map)
        else:
            transfer = client.download_file(stream_map, local_map, timeout=math.ceil(remaining()))
            if not transfer.ok:
                raise RuntimeError("Could not collect the registered GDS layer map")
        with local_map.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != map_hash:
                raise ValueError("GDS layer map changed during collection")
        budget = remaining()
        client.requests.before_submit = mark_streamout
        try:
            exported = client.layout.export_gds(
                request["lib"], request["cell"], output, view=request["layout_view"], log_path=log,
                stream_map=local_map, timeout=budget, skill_timeout=min(60, budget / 2),
                finalization_reserve=min(20, budget / 4),
            )
        finally:
            client.requests.before_submit = before_submit
    _write(proof_dir / "streamout.json", {"reason": exported.reason.value, "timed_out": exported.timed_out,
                                         "errors": list(exported.errors), "warnings": list(exported.warnings),
                                         "map_sha256": map_hash})
    if not exported.ok:
        if (directory / "streamout-start.json").is_file() and (
                exported.timed_out or exported.reason.value in {"launch_indeterminate", "incomplete_log", "transport_error"}):
            raise TimeoutError("The original XStream export has no confirmed completion")
        raise ValueError("XStream did not complete successfully: " + exported.reason.value)
    _write(directory / "streamout-completed.json", {"state": "completed"}, durable=True)
    if not log.is_file() or not output.is_file() or output.stat().st_size > 72 * 1024 * 1024:
        raise ValueError("GDS or the XStream log is missing or exceeds the native input budget")

    gds = _gds_structure(output, request["cell"], port_layers)
    if not {tuple(layer) for layer in pdk["routing_layers"].values()}.intersection(gds["geometry_layers"]):
        raise ValueError("GDS lacks geometry on any registered routing layer")
    after = snapshot(proof_dir / "after")
    if after["revisions"] != before["revisions"]:
        raise ValueError("Native source paths or revisions changed during streamout")
    _write(proof_dir / "stage-oa.json", {"before": before, "after": after, "gds": gds, "map_sha256": map_hash})
    return layout


def _schematic_stage_readback(client, endpoint, request, directory, remaining):
    from ..stages import _native_evidence_worker

    lib = request["lib"]
    saved = {"lib": lib, "cell": request["cell"], "view": "schematic"}
    working, tech = _skill_record(client, f'list(getWorkingDir() techGetTechLibName(ddGetObj({_quote(lib)})))',
                                  remaining, directory, "schematic-stage-library")
    evidence = _native_evidence_worker({"targets": {"schematic_rev": saved}}, directory,
                                       client=client, endpoint=endpoint)
    proof = {**evidence["revisions"]["schematic_rev"], "workdir": working, "technology": tech}
    from ..virtuoso_capture_xvfb import geometry_skill
    from ..virtuoso_vxl_pv import _layout_revision

    try:
        drawing = _skill_record(client, geometry_skill(lib, request["cell"], "schematic"), remaining, directory,
                                "schematic-geometry-readback")
        if (len(drawing) == 2 and drawing[0] == "geometry" and drawing[1]
                and _layout_revision(client, proof["path"], remaining) == proof["sha256"]):
            _write(directory / "saved-geometry.json", {**saved, "oa_sha256": proof["sha256"], "shapes": drawing[1]})
    except (_SkillRecordError, ValueError, OSError, TimeoutError) as exc:
        _write(directory / "schematic-geometry-error.json", {"error": str(exc)[:500]})
    _write(directory / "schematic-oa.json", proof)
    return proof


def _record_saved_query_evidence(client, result, remaining):
    from ..virtuoso_vxl_pv import _layout_revision

    endpoint_identity = getattr(client.requests, "endpoint_identity", None)
    if endpoint_identity is not None:
        result["endpoint_identity"] = endpoint_identity(timeout=min(5, remaining()), refresh=False)
    for view in result.get("devices", [result]):
        if path := view.get("saved_oa_path"):
            view["revision_sha256"] = _layout_revision(client, path, remaining)


def _animate_endpoint(client, endpoint, remaining):
    try:
        identity = client.requests.endpoint_identity(timeout=min(5, remaining()))
    except Exception:  # Some attached runtimes cannot attest an authenticated CIW.
        return None
    daemon, pid = identity.get("daemon_instance"), identity.get("virtuoso_pid")
    if not isinstance(daemon, str) or not re.fullmatch(r"[0-9a-f]{32}", daemon) or type(pid) is not int or pid <= 0:
        return None
    profile = endpoint.get("profile")
    binding = {"profile": profile, "target": endpoint.get("target"), "identity": identity}
    sha256 = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
    return {"sha256": sha256, "profile": profile, "pid": pid}


def _saved_layout_proof(client, endpoint, cellview, directory, remaining):
    from ..stages import _native_evidence_worker

    proof = _native_evidence_worker({"targets": {"layout_rev": cellview}}, directory, client=client,
                                    endpoint=endpoint, timeout=min(40, remaining()))
    return proof["revisions"]["layout_rev"]


def _seal_animate_source(result, request, cellview, client, endpoint, directory, remaining):
    data = result.get("data", {})
    if result["execution_status"] != "succeeded" or not data.get("saved_view") or not request.get("expected_endpoint"):
        return result
    try:
        actual = _animate_endpoint(client, endpoint, remaining)
        if not actual or actual["sha256"] != request["expected_endpoint"]:
            raise ValueError("Virtuoso endpoint changed during the Animate save")
        source = {**cellview, "view": data["saved_view"]}
        proof = _saved_layout_proof(client, endpoint, source, directory, remaining)
        pending = request.get("_animate_save_pending") or data.get("animate_save_pending")
        if (not pending or _layout_placement_sha256(client, source, directory, remaining, revision=proof)
                != pending["placement_sha256"]):
            raise ValueError("Cannot seal the same approved placement and saved OA revision")
        data["animate_source"] = {"endpoint": actual["sha256"], "profile": actual["profile"], "revision": proof["sha256"]}
        data.pop("animate_save_pending", None)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        data["animate_revision_error"] = str(exc)
    return result


def _perform(request: dict, directory: Path, client_factory=None, parser=None) -> dict:
    """Worker body; dependency injection keeps all contract tests offline."""
    deadline = time.monotonic() + request["timeout_seconds"]
    def remaining():
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise TimeoutError("Worker request budget exhausted")
        return budget
    client = None
    submitted = False
    submission_data = {}
    journal_path = Path(request["_request_journal"]) if request.get("_request_journal") else None
    first_effect = None

    def mark_submitted(**identity):
        nonlocal submitted, first_effect
        if not submitted and journal_path is not None:
            first_effect = len(json.loads(journal_path.read_text())["requests"])
        submitted = True
        submission_data.update(identity)

    def earlier_write_may_have_run():
        if first_effect is not None:
            entries = json.loads(journal_path.read_text())["requests"][first_effect:]
            return any(entry.get("receipt", {}).get("request_sent") is not False for entry in entries)
        if submitted and request["operation"] == "vxl" and (native := directory / "vxl.json").is_file():
            return classify_bridge(json.loads(native.read_text())) == "succeeded"
        return False

    raw = None
    relaxed = False
    try:
        if request["operation"] == "request_process_probe":
            return {"execution_status": "succeeded", "summary": "Original Virtuoso process lineage inspected",
                    "data": {"processes": _request_process_probe(request, remaining)}}
        if request["operation"] == "mcp_maestro_completion":
            original = request["maestro"]
            done = _mcp_maestro_completed(request.get("profile"), original["completion_marker"],
                                          request.get("_mcp_endpoint"), remaining)
            return {"execution_status": "succeeded", "summary": "Original Maestro callback marker inspected",
                    "data": {"maestro": original, "state": "completed" if done else "unknown"}}
        if request["operation"] in {"managed_describe", "managed_start_reconcile", "managed_status", "managed_stop"}:
            try:
                descriptor = _describe_managed(request, directory, remaining)
            except Exception as exc:
                if (directory / "startup-submitted.json").is_file() and not _startup_rejected(directory, request.get("start_token")):
                    return {"execution_status": "unknown", "summary": f"Managed startup outcome unconfirmed: {exc}"}
                raise
            return {"execution_status": "succeeded", "summary": "Managed generation authenticated",
                    "data": {"descriptor": descriptor}}
        if request.get("maestro_run_id"):
            from virtuoso_bridge.virtuoso.maestro.jobs import MaestroJobManager
            profile = _load_environment(request.get("profile"))
            root = Path(request["local_root"]).resolve()
            manifest = root / request["maestro_run_id"] / "manifest.json"
            if not manifest.is_file():
                raise NotConfigured("Exact existing Maestro manifest was not found")
            manifest_hash = hashlib.sha256(manifest.read_bytes()).hexdigest()
            manager = MaestroJobManager.from_env(local_root=root, remote_root=request.get("remote_root"),
                                                profile=profile, timeout=math.ceil(remaining()))
            try:
                job = manager.load(request["maestro_run_id"], migrate_legacy=False)
                status = asdict(manager.status(job))
            finally:
                manager.close()
            return {"execution_status": "succeeded", "summary": "Existing Maestro job status read; no simulation submitted",
                    "data": {"maestro": status, "manifest_sha256": manifest_hash,
                             "engineering_result": "not_evaluated"}}
        instance = request.get("_instance")
        client_kwargs = {"instance": instance} if instance else {}
        if request.get("_gui_session") is not None:
            client_kwargs["gui_session"] = request["_gui_session"]
        client, endpoint = (client_factory or _existing_client)(
            request.get("profile"), remaining(), **client_kwargs)
        if expected := request.get("expected_endpoint"):
            proof = _animate_endpoint(client, endpoint, remaining)
            if not proof or proof["sha256"] != expected:
                raise NotConfigured("The approved Animate capture belongs to a different or unavailable Virtuoso instance")
        if original_endpoint := request.get("_mcp_endpoint"):
            current = _mcp_client_endpoint(client, endpoint["profile"],
                                           instance="daemon_instance" in original_endpoint or "virtuoso_pid" in original_endpoint)
            identity_is_known = all(key in original_endpoint for key in ("daemon_instance", "virtuoso_pid"))
            if any(current.get(key) != value for key, value in original_endpoint.items()
                   if key != "port" or not identity_is_known):
                raise NotConfigured("The original MCP request endpoint could not be verified")
        if original := request.get("_resume_identity"):
            active = client.requests.endpoint_identity(timeout=min(5, remaining()))
            if any(active[key] != original[key] for key in ("daemon_instance", "virtuoso_pid")):
                raise NotConfigured("The original Maestro history belongs to a different Virtuoso instance")
        if instance:
            if request.get("_pending_path"):
                from ..native_contracts import validate
                lease = validate("lifecycle", "Lease", request["_lease"])
                _attach_request_journal(client, Path(request["_pending_path"]), lease)
        if request.get("_request_journal"):
            _attach_operation_journal(client, endpoint, request, directory, remaining)
        operation = request["operation"]
        if instance:
            if operation == "session_ensure":
                tech = request["_managed_tech_library"]
                values = _skill_record(client, f"list(when(ddGetObj({_quote(tech)}) {_quote(tech)}))",
                                       remaining, directory, "managed_pdk_libraries")
                if values != [tech]:
                    raise NotConfigured(f"Managed PDK library {tech} is unavailable")
                library = (_ensure_managed_library(client, request, directory, remaining, mark_submitted)
                           if "lib" in request else {"ensured_library": None})
                return {"execution_status": "succeeded", "summary": "Managed Virtuoso generation is ready",
                        "data": {"mode": "headless", "lifecycle": "managed", "profile": instance["profile"],
                                 "generation": instance["ref"]["generation"], "available_pdk_libs": values, **library}}
            if operation in {"draw", "symbol_generate"} and request.get("_library_workspace"):
                _ensure_managed_library(client, request, directory, remaining, mark_submitted)
            elif (operation in {"draw", "schematic_patch", "vxl", "maestro", "symbol_generate"}
                    and (request.get("action") != "check_binding" or "_stage_layout_ports" in request)):
                _managed_oa_target(client, instance, request["lib"], directory, remaining)
            if operation == "checked_cdf_patch":
                from ..virtuoso_vxl_pv import perform_checked_cdf_patch
                _managed_oa_target(client, instance, request["plan"]["target"]["lib"], directory, remaining)
                plan = {**request["plan"], "private_project": str(Path(instance["root"]) / "project")}
                receipt = perform_checked_cdf_patch(client, plan, directory, deadline)
                return {"execution_status": "unknown" if receipt["state"] == "unknown" else "succeeded",
                        "summary": "Checked CDF draft patch", "data": {"receipt": receipt}}
        _write(directory / "endpoint.json", endpoint)
        if operation in ("skill", "interpret"):
            # Recoverable transport is mandatory for writes; no legacy fallback.
            guard = client.dialogs.enable_guard(pid=request.get("expected_virtuoso_pid"),
                                                timeout=min(15, remaining()), protect_inflight=True,
                                                local_gui=endpoint.get("mode") == "local")
            if hasattr(guard, "model_dump"):
                _write(directory / "guard_inspection.json", guard.model_dump(mode="json"))
            relaxed = (not request.get("_request_journal") and request.get("dialog_guard") == "relaxed"
                       and getattr(guard, "status", None) == "indeterminate")
            skill = (guarded_skill(request["script"], request["expected_cell"], request["require_current"])
                     if operation == "skill" else session_skill(request["code"]))
            skill = saved_views_first(request["script" if operation == "skill" else "code"], skill)
            skill = unsaved_windows_kept(request["script" if operation == "skill" else "code"], skill)
        elif operation == "query":
            skill = query_skill(request["query"], request.get("expected_cell"),
                                device_targets=request.get("device_targets", ()))
        elif operation == "context":
            from .. import virtuoso_context
            path, params = virtuoso_context.validate(request["path"], request["additionalContext"])
            if instance:
                virtuoso_context.require_headless_context(path, params)
            skill = virtuoso_context.build_skill(path, params)
        elif operation in ("read_file", "grep_file"):
            from .. import virtuoso_context
            skill = virtuoso_context.file_skill(operation[:-5], request)
        elif operation == "capture":
            proof = _animate_endpoint(client, endpoint, remaining) if request.get("animate") == "prototypes" else None
            result = _capture(client, request, directory, remaining)
            if proof and result["execution_status"] == "succeeded" and proof == _animate_endpoint(client, endpoint, remaining):
                result.setdefault("data", {})["animate_endpoint"] = proof
            return result
        elif operation == "animate":
            result = _animate(client, request, directory, remaining, mark_submitted)
            return _seal_animate_source(result, request, request["cellview"], client, endpoint, directory, remaining)
        elif operation == "dialog":
            result = _dialog(client, request, directory, remaining)
            pending = request.get("_animate_save_pending", {})
            return _seal_animate_source(result, request, pending.get("cellview"), client, endpoint, directory, remaining)
        elif operation == "close":
            return _close(client, request, directory, remaining)
        elif operation == "symbol_generate":
            tool = _optional_module(operation)
            if request.get("_managed_stage"):
                request = {**request, "_reuse_existing": True}
            result = tool.perform_symbol_generate(client, request, directory, remaining())
            return result.model_dump(mode="json")
        elif operation == "waveform_plot":
            tool = _optional_module(operation)
            identity = request["_waveform_context"]
            ctx = ToolContext(
                identity["run_id"],
                identity["job_id"],
                Path(identity["work_dir"]),
                SimpleNamespace(
                    bridge_root=Path(identity["bridge_root"]) if identity.get("bridge_root") else None,
                    bridge_src=Path(identity["bridge_src"]) if identity.get("bridge_src") else None,
                    bridge_python=Path(identity["bridge_python"]) if identity.get("bridge_python") else None,
                    data_dir=Path(identity["data_dir"]),
                ),
            )
            result = tool.perform_waveform_plot(client, request, ctx, directory, remaining())
            return result.model_dump(mode="json")
        elif operation == "draw":
            result = _draw(client, request, directory, remaining, mark_submitted=mark_submitted)
            if request.get("_stage_schematic") and result["execution_status"] == "succeeded":
                try:
                    proof = _schematic_stage_readback(client, endpoint, request, directory, remaining)
                    if instance and proof["workdir"] != str(Path(instance["root"]) / "work"):
                        raise RuntimeError("Managed schematic readback returned the wrong work directory")
                    result["data"]["stage_schematic"] = proof
                except (RuntimeError, TimeoutError) as exc:
                    result["execution_status"] = "unknown"
                    result["data"]["stage_export_error"] = str(exc)[:300]
                except (KeyError, OSError, ValueError, TypeError, _SkillRecordError) as exc:
                    result["data"]["stage_export_error"] = str(exc)[:300]
            return result
        elif operation == "maestro":
            read_only = bool(instance and request.get("action") in {"run", "results"})
            opened = _maestro_session(client, request, directory, remaining) if read_only else None
            if read_only and not opened:
                raise NotConfigured("The saved private Maestro setup or original history session is unavailable")
            admission = request.get("_managed_maestro", {}).get("stage_admission")
            if admission is not None and request.get("_stage_probe"):
                frozen = request["_stage_probe"]["revisions"]
                if {role: item["sha256"] for role, item in admission["revisions"].items()} != frozen:
                    raise ValueError("Recovered Maestro history has different admitted setup or OA inputs")
                if opened != admission["maestro"]["session"]:
                    raise ValueError("Recovered Maestro history has a different session")
                # IC26.1 can flag the in-memory session as dirty during a
                # running history. Compare the frozen setup after its callback.
                (directory / "before").mkdir()
                _write(directory / "before/stage-oa.json", admission)
                before = admission
            else:
                before = _verify_stage_oa(client, endpoint, request, directory / "before")
            if instance and before is not None:
                request["_maestro_stage_admission"] = before
            if before is not None and request["action"] == "run" and not instance and not request.get("_request_journal"):
                guard = client.dialogs.enable_guard(timeout=min(15, remaining()), protect_inflight=True,
                                                    local_gui=endpoint.get("mode") == "local")
                _write(directory / "guard_inspection.json", guard.model_dump(mode="json"))
            result = _maestro(client, request, directory, remaining, mark_submitted, session=opened)
            if request.get("ignored_redundant_args"):
                result.setdefault("data", {})["ignored_redundant_args"] = request["ignored_redundant_args"]
            if before is not None and result["execution_status"] == "succeeded":
                try:
                    completed_session = opened if result["data"].get("state") == "completed" else None
                    after = _verify_stage_oa(client, endpoint, request, directory / "after", before=before,
                                             completed_read_only_session=completed_session)
                    if after["maestro"]["session"] != result["data"]["session"]:
                        raise ValueError("Maestro history was not bound to the frozen setup and revisions")
                    result["data"]["stage_oa_verified"] = True
                except (OSError, ValueError, RuntimeError, _SkillRecordError) as exc:
                    result.update(execution_status="failed", verification_status="failed", summary=str(exc),
                                  errors=[str(exc)])
            return result
        elif operation == "write_file":
            from .. import virtuoso_vxl_pv
            return virtuoso_vxl_pv.perform_write_file(client, request, directory, remaining)
        elif operation == "shortcut":
            from .. import virtuoso_vxl_pv
            return virtuoso_vxl_pv.perform_shortcut(client, request, directory, remaining, endpoint)
        elif operation == "schematic_patch":
            from .. import virtuoso_vxl_pv
            return virtuoso_vxl_pv.perform_schematic_patch(client, request, directory, remaining)
        elif operation == "vxl":
            from .. import virtuoso_vxl_pv
            if source_revision := request.get("source_revision"):
                source = {"lib": request["lib"], "cell": request["cell"], "view": request["source_view"]}
                proof = _saved_layout_proof(client, endpoint, source, directory, remaining)
                if proof["sha256"] != source_revision:
                    raise NotConfigured("The approved Animate source layout revision changed before promotion")
                request = {**request, "_animate_source_revision": proof}
            edits_saved_layout = request["action"] in {"route", "place_pins"}
            if edits_saved_layout:
                before = _verify_stage_oa(client, endpoint, request, directory / "before")
                if request["action"] == "place_pins" and before is not None:
                    request = {**request, "_stage_pin_revisions": before["revisions"]}
            native_export = callable(getattr(virtuoso_vxl_pv, "publish_stage_layout", None))
            checked = ({**request, "action": "check_binding"}
                       if request["action"] == "export_gds" and not native_export else request)
            result = virtuoso_vxl_pv.perform_vxl(client, checked, directory, remaining, mark_submitted=mark_submitted)
            if result.get("verification_status") == "passed" and not edits_saved_layout:
                data = result["data"]
                layout_proof = data.get("stage_layout")
                if expected := request.get("_stage_expected_layout_rev"):
                    observed = layout_proof["sha256"] if layout_proof is not None else data.get("layout_revision")
                    if observed != expected:
                        raise ValueError("Saved layout differs from the preceding VXL readback")
                if layout_proof is not None and native_export:
                    if layout_proof["source_sha256"] != request["_stage_design"]["revision_sha256"]:
                        raise ValueError("Saved layout binding is for a different source revision")
                elif "_stage_layout_ports" in request and not native_export:
                    try:
                        data["layout"] = _export_stage_layout(client, endpoint, request, directory, remaining, data)
                    except _SkillRecordError:
                        raise
                    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
                        result.update(execution_status="unknown" if isinstance(exc, TimeoutError) else "failed",
                                      verification_status="not_evaluated", summary=str(exc), errors=[str(exc)])
                    else:
                        data["stage_oa_verified"] = True
                else:
                    proof = _verify_stage_oa(client, endpoint, request, directory / "vxl-stage")
                    if proof is not None:
                        data["stage_oa_verified"] = True
            return result
        elif operation == "pv":
            from .. import virtuoso_vxl_pv
            return virtuoso_vxl_pv.perform_pv(client, request, directory, remaining)
        else:
            skill = None
        if skill is not None:
            (directory / "submitted.il").write_text(skill, encoding="ascii")
        _write(directory / "progress.json", {"phase": "request_sending", "operation": operation})
        mark_submitted()
        if operation == "receipt":
            result = client.requests.receipt(request["request_handle"], timeout=remaining())
        elif operation in ("skill", "interpret") and relaxed:
            result = _recoverable_unguarded(client, skill, remaining())
        else:
            result = client.execute_skill(skill, timeout=remaining(), retry_connect=False)
            if operation in {"query", "context"}:
                # The local lane lock serializes adapter jobs. The remote lane
                # can still be briefly occupied by a health or out-of-band call.
                # Retry only receipts proving the read was never submitted.
                busy = []
                while ((result.metadata or {}).get("request_sent") is False
                       and (result.metadata or {}).get("request_state") == "busy"):
                    left = deadline - time.monotonic()
                    if left <= 1:
                        break
                    busy.append(result.model_dump(mode="json"))
                    time.sleep(0.25)
                    result = client.execute_skill(skill, timeout=remaining(), retry_connect=False)
                if busy:
                    _write(directory / "busy-receipts.json", busy)
        raw = result.model_dump(mode="json")
        if operation in ("skill", "interpret") and relaxed:
            raw.setdefault("metadata", {})["dialog_guard_relaxed"] = guard.model_dump(mode="json")
        _write(directory / "bridge_result.json", raw)
        _write(directory / "progress.json", {"phase": "request_returned", "operation": operation})
        execution = classify_bridge(raw)
        data = {"endpoint": endpoint, "bridge_result": raw}
        metadata = raw.get("metadata") or {}
        if metadata.get("request_sent") is False:
            data.update({key: metadata[key] for key in ("request_sent", "lane_state", "virtuoso_pid", "boot_id")
                         if key in metadata})
        if execution == "succeeded" and operation in ("context", "read_file", "grep_file"):
            from .. import virtuoso_context
            data["context"] = virtuoso_context.bound_file_result(virtuoso_context.parse(raw.get("output", "")))
            # The printed record duplicates "context"; bridge_result.json keeps it as evidence.
            data["bridge_result"] = {**raw, "output": f"[{len(raw.get('output', ''))} characters; see bridge_result.json]"}
            if isinstance(data["context"], dict) and "error" in data["context"]:
                # The read ran; the requested object does not exist. Not a transport fault.
                execution = "failed"
                raw.setdefault("errors", []).append(data["context"]["error"])
        elif execution == "succeeded" and operation != "receipt":
            record = (parser or _parse_output)(raw.get("output", ""))
            if operation == "query":
                data["query_result"] = parse_query(request["query"], record, request.get("expected_cell"),
                                                   device_targets=request.get("device_targets", ()))
                if request["query"] in _CELL_QUERIES or request["query"] == "inspect_pdk_devices":
                    _record_saved_query_evidence(client, data["query_result"], remaining)
            elif len(record) == 2 and record[0] == "precondition_failed":
                execution = "not_run"
                data["precondition"] = {"passed": False, "reason": record[1]}
            elif len(record) == 2 and record[0] == "executed":
                data.update(precondition={"passed": True}, return_value=record[1])
            else:
                # The source may have run, but we could not confirm its wrapper result.
                execution = "unknown"
        label = f"context {request['path']}" if operation == "context" else operation.replace("_", " ")
        hint = skill_hint(raw.get("errors", [])) if execution == "failed" and operation in ("skill", "interpret") else None
        if hint:
            data["hint"] = hint
        if data.get("precondition", {}).get("passed") is False:
            hint = data["precondition"]["reason"]
        return {"execution_status": execution, "summary": f"Virtuoso {label}: {execution}; engineering result not evaluated" + (f". Hint: {hint}" if hint else ""),
                "data": data, "errors": raw.get("errors", [])}
    except _SkillRecordError as exc:
        metadata = exc.result.get("metadata") or {}
        rejected = metadata.get("request_sent") is False
        partial = rejected and earlier_write_may_have_run()
        unsettled = submitted and exc.execution_status == "not_run" and (not rejected or partial)
        execution = "unknown" if unsettled else exc.execution_status
        data = {"bridge_result": exc.result, **submission_data}
        if rejected:
            data.update({key: metadata[key] for key in ("lane_state", "virtuoso_pid", "boot_id")
                         if key in metadata})
            data["last_request_sent" if partial else "request_sent"] = False
        if partial:
            data["earlier_write_may_have_run"] = True
        if execution == "unknown" and submitted:
            data["request_may_have_been_sent"] = True
        return {"execution_status": execution, "summary": str(exc), "errors": exc.errors,
                "data": data}
    except NotConfigured as exc:
        return {"execution_status": "not_run", "summary": str(exc), "errors": [str(exc)], "data": {"request_sent": False}}
    except ModuleNotFoundError as exc:
        if not submitted and is_missing_virtuoso_bridge(exc):
            return {
                "execution_status": "not_run",
                "summary": VIRTUOSO_BRIDGE_INSTALL_HINT,
                "errors": [VIRTUOSO_BRIDGE_INSTALL_HINT],
                "data": {"request_sent": False, "missing_dependency": "virtuoso-bridge"},
            }
        data = {"request_may_have_been_sent": submitted, "exception_type": type(exc).__name__, **submission_data}
        if raw is not None:
            data["bridge_result"] = raw
        return {"execution_status": "unknown" if submitted else "not_run",
                "summary": f"Bridge operation could not be confirmed: {exc}", "errors": [str(exc)],
                "data": data}
    except Exception as exc:
        # A failed guard precedes submission. Unknown after submission must never
        # be converted into a safe-to-repeat operation, even if parsing failed.
        data = {"request_may_have_been_sent": submitted, "exception_type": type(exc).__name__, **submission_data}
        if raw is not None:
            data["bridge_result"] = raw
        return {"execution_status": "unknown" if submitted else "not_run",
                "summary": f"Bridge operation could not be confirmed: {exc}", "errors": [str(exc)],
                "data": data}
    finally:
        if client is not None:
            client.close()


def _find_window_skill(request: dict) -> str:
    """SKILL that sets w to the open window by number or by the cellview it shows."""
    if "window" in request and "cellview" not in request:
        return f'foreach(x hiGetWindowList() when(x~>windowNum=={int(request["window"])} w=x))'
    cell = request["cellview"]
    number = f' && x~>windowNum=={int(request["_animate_window"])}' if "_animate_window" in request else ""
    # Several windows may show the cellview; a Schematics XL one wins (Animate lives there).
    return ("foreach(x hiGetWindowList() when(x~>cellView && x~>cellView~>libName==" + _quote(cell["lib"])
            + " && x~>cellView~>cellName==" + _quote(cell["cell"]) + " && x~>cellView~>viewName==" + _quote(cell["view"])
            + number + " && (!w || hiGetAppType(x)==\"Schematics XL\") w=x))")


def enlarge_window_skill(request: dict) -> str:
    """Make the window of a schematic or symbol about 1760 x 1100 pixels and fit it, before it is captured.

    A window opened just before keeps its unrealized size for the first fit; this fit is redone by the capture.
    """
    return ("let((w b) " + _find_window_skill(request) + " when(w && w~>cellView && member(w~>cellView~>cellViewType "
            "list(\"schematic\" \"schematicSymbol\")) hiResizeWindow(w list(20:40 1780:1140)) b=w~>cellView~>bBox "
            "hiZoomIn(w list(list(xCoord(car(b))-0.5 yCoord(car(b))-0.5) list(xCoord(cadr(b))+0.5 yCoord(cadr(b))+0.5))) "
            "hiRedraw(w)) t)")


def capture_window_skill(request: dict, remote_path: str) -> str:
    """Save the drawing area of one open window as PNG; never opens a view.

    Layout windows are fitted to their instances and drawn with hierarchy
    expanded (display stop level 20) for the image only; the user's stop level
    is restored afterwards. Other windows are fitted to the design bBox.
    Returns (windowNum path) or nil.
    """
    find = _find_window_skill(request)
    if request.get("assistant"):
        # Docked assistant panel (e.g. Layout Prototypes) of the window's session window.
        return ("let((w d saved) " + find + " when(w d=deFindAssistant(" + _quote(request["assistant"])
                + " hiGetSessionWindow(w) ?in_active_tab nil) when(d "
                "saved=hiWindowSaveImage(?target d ?path " + _quote(remote_path) + " ?format \"png\" ?toplevel nil) "
                "list(w~>windowNum saved))))")
    return ("let((w cv b old saved) " + find + " when(w cv=w~>cellView "
            "when(cv && cv~>cellViewType==\"maskLayout\" "
            "old=envGetVal(\"graphic\" \"stopLevel\") envSetVal(\"graphic\" \"stopLevel\" 'int 20) "
            "foreach(i cv~>instances b=if(b then list(list(min(xCoord(car(b)) xCoord(car(i~>bBox))) min(yCoord(car(b)) yCoord(car(i~>bBox)))) "
            "list(max(xCoord(cadr(b)) xCoord(cadr(i~>bBox))) max(yCoord(cadr(b)) yCoord(cadr(i~>bBox))))) else i~>bBox)) "
            "unless(b b=cv~>bBox)) "
            # Schematic and symbol windows are fitted to the whole design.
            "when(cv && !b b=cv~>bBox) "
            "when(b hiZoomIn(w list(list(xCoord(car(b))-0.5 yCoord(car(b))-0.5) list(xCoord(cadr(b))+0.5 yCoord(cadr(b))+0.5)))) "
            "hiRedraw(w) "
            "saved=hiWindowSaveImage(?target w ?path " + _quote(remote_path) + " ?format \"png\" ?toplevel nil) "
            "when(old envSetVal(\"graphic\" \"stopLevel\" 'int old)) "
            "list(w~>windowNum saved)))")


# Layout Explorer draws its prototype wall and results table in X windows of the
# separate animatepreview process, embedded in the assistants; hiWindowSaveImage
# sees only the empty frame. The Animate process names their X window ids.
ANIMATE_WIDGETS = {"prototypes": ("previewWallWidget", "Layout Prototypes"),
                   "results": ("previewResultsWidget", "Layout Results")}


def capture_animate_skill(request: dict) -> str:
    """Float and enlarge the assistant; return (windowNum xid DISPLAY XAUTHORITY) or nil.

    Only reads the Animate process of the window's schematic; nothing is generated or saved.
    """
    slot, title = ANIMATE_WIDGETS[request["animate"]]
    return ("let((w p d xid) " + _find_window_skill(request) + " when(w hiSetCurrentWindow(w) p=_aniGetCurrentProcess() "
            "xid=when(p get(p '" + slot + ")) d=car(errset(deFindAssistant(" + _quote(title)
            + " hiGetSessionWindow(w) ?in_active_tab nil))) "
            "when(xid && d hiUndockWindow(d) hiResizeWindow(d list(100:100 1500:900)) "
            "list(w~>windowNum xid getShellEnvVar(\"DISPLAY\") getShellEnvVar(\"XAUTHORITY\")))))")


def prototype_views_skill(cell: dict) -> str:
    """Read-only: each Animate_Cache prototype of a schematic with its file time,
    boundary box and device origins: ((view mtime ((x0 y0) (x1 y1)) ((inst orient (x y)) ...)) ...)."""
    cache = _quote(cell["lib"] + "__" + cell["cell"])
    return ("let((out) foreach(v ddGetObj(\"Animate_Cache\" " + cache + ")~>views~>name "
            "let((cv f) f=ddGetObj(\"Animate_Cache\" " + cache + " v \"layout.oa\") "
            "cv=when(f dbOpenCellViewByType(\"Animate_Cache\" " + cache + " v nil \"r\")) "
            "when(cv out=cons(list(v fileTimeModified(f~>readPath) if(cv~>prBoundary cv~>prBoundary~>bBox cv~>bBox) "
            "mapcar(lambda((i) list(i~>name i~>orient i~>xy)) cv~>instances)) out) dbClose(cv)))) out)")


def one_placement_sizes(views: list) -> list[list[float]]:
    """Sizes (width, height) shown by two or more cache prototypes that all place every device
    alike; prototypes of one size placed differently (mirrored floorplans) are not listed."""
    groups: dict[tuple, list] = {}
    for _name, _mtime, box, instances in views:
        (x0, y0), (x1, y1) = [[float(v) for v in point] for point in box]
        placement = sorted((i, o, round(float(xy[0]), 3), round(float(xy[1]), 3)) for i, o, xy in instances or [])
        groups.setdefault((round(x1 - x0, 3), round(y1 - y0, 3)), []).append(placement)
    return [list(size) for size, placements in groups.items()
            if len(placements) > 1 and all(p == placements[0] for p in placements)]


def _cache_views(client, cell: dict, remaining) -> list:
    listed = client.execute_skill(prototype_views_skill(cell), timeout=min(30, remaining()), retry_connect=False).model_dump(mode="json")
    try:
        return (_parse_output(listed.get("output") or "") if classify_bridge(listed) == "succeeded" else []) or []
    except ValueError:
        return []


def match_prototypes(images: list[tuple[Path, float]], views: list, used: list[tuple[float, float]] | None = None) -> list[dict]:
    """Pair wall images with cache views.

    used gives the (width, height) of the Layout Results rows on the wall, in wall order: each
    image takes the oldest unpaired view of that size. Without it, the newest views are paired
    by aspect-ratio rank (width/height).
    """
    rows = []
    for name, mtime, box, instances in views:
        # The bridge parser returns SKILL numbers as strings.
        (x0, y0), (x1, y1) = [[float(v) for v in point] for point in box]
        width, height = round(x1 - x0, 3), round(y1 - y0, 3)
        if width > 0 and height > 0:
            rows.append({"view": name, "mtime": int(mtime), "width_um": width, "height_um": height,
                         "area_um2": round(width * height, 2), "ratio": round(width / height, 4),
                         "devices": [{"name": i, "orient": o, "x": round(float(xy[0]), 3), "y": round(float(xy[1]), 3)}
                                     for i, o, xy in instances or []]})
    if used and len(used) == len(images):
        pool, paired = sorted(rows, key=lambda r: r["mtime"]), []
        for (width, height), (path, _) in zip(used, images):
            # The results table rounds sizes to three significant digits.
            hit = next((r for r in pool if abs(r["width_um"] - width) <= 0.06 and abs(r["height_um"] - height) <= 0.06), None)
            if hit is None:
                break
            pool.remove(hit)
            tied = sum(row["mtime"] == hit["mtime"] and abs(row["width_um"] - width) <= 0.06
                       and abs(row["height_um"] - height) <= 0.06 for row in rows) > 1
            paired.append({"label": f"P{len(paired) + 1}", "image_path": str(path),
                           **({"cache_ambiguous": True} if tied else {}),
                           **{key: value for key, value in hit.items() if key != "mtime"}})
        else:
            return paired
    newest = sorted(rows, key=lambda r: r["mtime"], reverse=True)[:len(images)]
    if len(newest) != len(images):
        return [{"image_path": str(path)} for path, _ in images]
    by_ratio = sorted(range(len(images)), key=lambda k: images[k][1])
    pairs = dict(zip(by_ratio, sorted(newest, key=lambda r: r["ratio"])))
    return [{"label": f"P{k + 1}", "image_path": str(images[k][0]),
             "cache_ambiguous": True,  # Ratio sorting is advisory when the result table could not establish a match.
             **{key: value for key, value in pairs[k].items() if key != "mtime"}} for k in range(len(images))]


def split_prototypes(wall: Path, directory: Path) -> list[tuple[Path, float]]:
    """Cut each prototype (a black frame on the grey wall) into its own image, left to right,
    with the frame's width/height ratio."""
    from PIL import Image
    image = Image.open(wall).convert("RGB")
    step = 4
    width, height = image.size[0] // step, image.size[1] // step
    small = image.resize((width, height), Image.NEAREST).load()
    black = {(x, y) for y in range(height) for x in range(width) if max(small[x, y]) < 16}
    boxes = []
    while black:
        stack = [black.pop()]
        x0 = x1 = stack[0][0]
        y0 = y1 = stack[0][1]
        while stack:
            x, y = stack.pop()
            x0, x1, y0, y1 = min(x0, x), max(x1, x), min(y0, y), max(y1, y)
            for n in ((x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)):
                if n in black:
                    black.remove(n)
                    stack.append(n)
        if x1 - x0 >= 10 and y1 - y0 >= 10:
            boxes.append((x0 * step, y0 * step, (x1 + 1) * step, (y1 + 1) * step))
    # Group outlines inside a prototype cut its black area into pieces; keep the outer frames.
    boxes = [b for b in boxes if not any(o != b and o[0] <= b[0] and o[1] <= b[1] and o[2] >= b[2] and o[3] >= b[3]
                                         for o in boxes)]
    paths = []
    for index, (x0, y0, x1, y1) in enumerate(sorted(boxes, key=lambda b: (b[1] // 200, b[0])), 1):
        path = directory / f"prototype_{index}.png"
        image.crop((max(0, x0 - 8), max(0, y0 - 8), min(image.size[0], x1 + 12), min(image.size[1], y1 + 12))).save(path)
        paths.append((path, (x1 - x0) / (y1 - y0)))
    return paths


def _capture_animate(client, request: dict, directory: Path, remaining) -> dict:
    status = _read_animate_status(client, request, directory, remaining)
    if failure := _animate_readiness(status):
        return failure
    request = {**request, "cellview": status["cellview"], "_animate_window": status["window"]}
    record = _skill_record(client, capture_animate_skill(request), remaining, directory, "window_result")
    if not (len(record) == 4 and str(record[0]).isdigit() and str(record[1]).isdigit()):
        return _animate_unavailable("assistant_unavailable", status)
    xid, display, xauthority = str(record[1]), str(record[2]), str(record[3] or "")
    remote = f"/tmp/edastack-capture-{directory.name}.png"
    env = f"export DISPLAY={shlex.quote(display)} XAUTHORITY={shlex.quote(xauthority)}; "
    # Zoom Fit ('F') reaches the Qt canvas only as real input, so focus the floated assistant first.
    fit = ("" if request["animate"] != "prototypes" else
           f"eval $(xdotool getwindowgeometry --shell {xid}); t=$(xdotool search --name '^Layout Prototypes' | head -1); "
           f"[ -n \"$t\" ] && xdotool windowactivate --sync $t; xdotool mousemove $((X+WIDTH/2)) $((Y+HEIGHT/2)) key f; sleep 1; ")
    runner = runner_for_client(client)
    shot = runner.run_command(env + "sleep 1; " + fit + f"import -window {xid} {shlex.quote(remote)}", timeout=min(60, remaining()))
    _write(directory / "x11_capture.json", {"returncode": shot.returncode, "stderr": shot.stderr[-2000:]})
    image = directory / (request.get("name", "animate_" + request["animate"]) + ".png")
    if client.ssh_runner is None and Path(remote).is_file():
        shutil.copyfile(remote, image)
        raw = {"status": "ok", "local": True, "path": str(image)}
    else:
        raw = client.download_file(remote, image, timeout=math.ceil(remaining())).model_dump(mode="json")
    _write(directory / "bridge_result.json", raw)
    if classify_bridge(raw) != "succeeded" or not image.is_file() or image.read_bytes()[:8] != b"\x89PNG\r\n\x1a\n":
        return {"execution_status": "failed", "summary": "Virtuoso capture: no PNG was produced",
                "errors": [shot.stderr[-500:]] if shot.returncode else (raw.get("errors") or ["No PNG was produced"]),
                "data": {"bridge_result": raw}}
    data = {"image_path": str(image), "bytes": image.stat().st_size, "window": int(record[0]), "animate": request["animate"],
            "x11": {"window_id": xid, "display": display, "xauthority": xauthority}}
    summary = f"Virtuoso capture saved {image}."
    if request["animate"] == "prototypes":
        data["banner_cropped"] = crop_banner(image)
        images = split_prototypes(image, directory)
        if not images:
            # Seen once: the wall had not taken the fit and showed nothing. Make Qt re-read the
            # window position (1 px resize and back), fit again and capture once more.
            again = runner.run_command(
                env + f"eval $(xdotool getwindowgeometry --shell {xid}); xdotool windowsize {xid} $((WIDTH-1)) $HEIGHT; "
                f"sleep 0.3; xdotool windowsize {xid} $WIDTH $HEIGHT; sleep 0.5; " + fit
                + f"import -window {xid} {shlex.quote(remote)}", timeout=min(60, remaining()))
            if client.ssh_runner is None and Path(remote).is_file():
                shutil.copyfile(remote, image)
            else:
                client.download_file(remote, image, timeout=math.ceil(remaining()))
            images = split_prototypes(image, directory) if not again.returncode else []
            data["refit"] = True
        if not images:
            return _animate_unavailable("no_prototypes", {**status, **data})
        data["prototype_images"] = [str(path) for path, _ in images]
        views = []
        if "cellview" in request:
            listed = client.execute_skill(prototype_views_skill(request["cellview"]), timeout=remaining(),
                                          retry_connect=False).model_dump(mode="json")
            _write(directory / "prototype_views.json", listed)
            try:
                views = _parse_output(listed.get("output") or "") if classify_bridge(listed) == "succeeded" else []
            except ValueError:
                views = []
            views = [row for row in views if row[0] in status["prototype_views"]]
            if not views:
                return _animate_unavailable("no_prototypes", {**status, **data, "prototype_views": []})
            table = _layout_explorer(client, env + _raise("Layout Results"), {"cell": request["cellview"]["cell"]}, remaining)
            _write(directory / "layout_explorer.json", table)
            used = [(float(r["width"]), float(r["height"])) for r in table.get("results", []) if r.get("used")]
        data["prototypes"] = match_prototypes(images, views, used if "cellview" in request else None)
        summary += (f" {len(images)} prototypes, P1..P{len(images)} from left to right on this one wall image; data.prototypes gives "
                    "each one's cache view, width/height/area/ratio from its boundary and device origins (x, y in um) for "
                    f"describing rows and matching. In a message before (not in the same step as) ask_user_question, show the "
                    f"whole wall once as ![prototypes]({image}), then below it one short text entry per prototype (P1, P2, ...: "
                    "size, area, ratio, arrangement and matching). Do not show the per-prototype crops (data.prototype_images). "
                    "When saving the user's choice, pass its cache view from data.prototypes as view with the prototype "
                    "number: the wall can change before the save.")
    else:
        summary += " The prototype descriptions already carry these numbers; show this image only if the user asks for the table"
    return {"execution_status": "succeeded", "summary": summary, "data": data}


def crop_banner(image: Path) -> bool:
    """Cut Layout Explorer's blue notification bar (e.g. "Smart Grouping mode has been automatically
    enabled") off the top of a prototype wall capture, so the user sees only the prototypes."""
    from PIL import Image
    with Image.open(image) as opened:
        rgb = opened.convert("RGB")
    width, height = rgb.size
    step = max(1, width // 60)

    def blue(y):
        row = [rgb.getpixel((x, y)) for x in range(0, width, step)]
        return sum(1 for r, g, b in row if b > r + 40 and g > r and b > 120) > 0.6 * len(row)

    top = 0
    while top < min(height // 4, 200) and blue(top):
        top += 1
    if top < 8:
        return False
    rgb.crop((0, top, width, height)).save(image)
    return True


def _raise(*titles: str) -> str:
    """Shell: bring floated Virtuoso assistants to the front so their cells take real clicks."""
    return "".join(f"t=$(xdotool search --name {shlex.quote('^' + title)} | head -1); "
                   "[ -n \"$t\" ] && xdotool windowactivate --sync $t; " for title in titles)


def _layout_explorer(client, env: str, request: dict, remaining) -> dict:
    """Run layout_explorer_driver on the Virtuoso host: vary with request["variants"], else read the results."""
    source = base64.b64encode((Path(__file__).resolve().parents[1] / "layout_explorer_driver.py").read_bytes()).decode()
    command = (env + "export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR:-/run/user/$(id -u)}; "
               "export DBUS_SESSION_BUS_ADDRESS=${DBUS_SESSION_BUS_ADDRESS:-unix:path=$XDG_RUNTIME_DIR/bus}; "
               f"f=$(mktemp /tmp/edastack-le-XXXXXX.py) && echo {source} | base64 -d > \"$f\" && "
               f"/usr/bin/python3 -W ignore \"$f\" {shlex.quote(json.dumps(request))}; rm -f \"$f\"")
    try:
        shell = runner_for_client(client).run_command(command, timeout=max(10, remaining() - 5))
    except Exception as exc:  # e.g. the SSH command timed out; the caller keeps what it already has
        return {"error": f"Layout Explorer driver: {type(exc).__name__}: {str(exc)[:200]}"}
    lines = (shell.stdout or "").strip().splitlines()
    try:
        record = json.loads(lines[-1])
        if isinstance(record, dict):
            return record
    except (IndexError, ValueError):
        pass
    return {"error": ((shell.stderr or "") + (shell.stdout or ""))[-800:] or "the driver printed nothing"}


def vary_skill(request: dict) -> str:
    """Float the Constraints and Results assistants side by side; return (windowNum DISPLAY XAUTHORITY) or nil."""
    return ("let((w p s c r) " + _find_window_skill(request) + " when(w hiSetCurrentWindow(w) p=_aniGetCurrentProcess() "
            "s=hiGetSessionWindow(w) c=when(s car(errset(deFindAssistant(\"Layout Explorer Constraints\" s ?in_active_tab nil)))) "
            "r=when(s car(errset(deFindAssistant(\"Layout Results\" s ?in_active_tab nil)))) "
            "when(p && p->previewWallWidget && c && r hiUndockWindow(c) hiResizeWindow(c list(1550:100 2450:900)) "
            "hiUndockWindow(r) hiResizeWindow(r list(100:100 1500:900)) "
            "list(w~>windowNum getShellEnvVar(\"DISPLAY\") getShellEnvVar(\"XAUTHORITY\")))))")


def _animate_vary(client, request: dict, directory: Path, remaining, mark_submitted) -> dict:
    """Change Match constraints in Layout Explorer, keeping every new prototype size on the wall.

    Each change goes through the Constraints context menu and regenerates the unlocked
    results; results already on the wall are locked first, so the prototypes accumulate
    as when a user explores. Repeated sizes are taken off the wall (Use unchecked).
    """
    status = _read_animate_status(client, request, directory, remaining)
    if failure := _animate_readiness(status):
        return failure
    request = {**request, "_animate_window": status["window"]}
    skill, timeout = vary_skill(request), min(30, remaining())
    mark_submitted()
    found = client.execute_skill(skill, timeout=timeout, retry_connect=False).model_dump(mode="json")
    _write(directory / "window_result.json", found)
    execution = classify_bridge(found)
    if execution == "unknown":
        raise _SkillRecordError("Layout Explorer vary", execution, found)
    try:
        record = _parse_output(found.get("output") or "") if execution == "succeeded" else []
    except ValueError:
        record = []
    if not (isinstance(record, list) and len(record) == 3 and str(record[0]).isdigit()):
        return _animate_unavailable("assistant_unavailable", {**status, "bridge_result": found})
    env = f"export DISPLAY={shlex.quote(str(record[1]))} XAUTHORITY={shlex.quote(str(record[2] or ''))}; "
    _write(directory / "progress.json", {"phase": "request_sending", "operation": "animate_vary"})
    cell, front = request["cellview"]["cell"], env + _raise("Layout Results", "Layout Explorer Constraints")
    same = one_placement_sizes(_cache_views(client, request["cellview"], remaining))
    result = _layout_explorer(client, front, {"cell": cell, "variants": request["variants"], "same": same,
                                              "auto": not request["variants"], "seconds": max(0, remaining() - 100)}, remaining)
    # New prototypes can repeat a placement only the cache shows; take those repeats off the wall.
    later = one_placement_sizes(_cache_views(client, request["cellview"], remaining))
    if "error" not in result and any(size not in same for size in later):
        hidden = _layout_explorer(client, front, {"cell": cell, "hide": True, "same": later}, remaining)
        if "results" in hidden:
            result["results"] = hidden["results"]
        else:
            result["hide_error"] = hidden.get("error")
    _write(directory / "layout_explorer.json", result)
    _write(directory / "progress.json", {"phase": "request_returned", "operation": "animate_vary"})
    if "error" in result:
        if result.get("reason") in {"no_prototypes", "assistant_unavailable"}:
            return _animate_unavailable(result["reason"], {**status, **result})
        return {"execution_status": "failed", "summary": f"Layout Explorer vary: {result['error']}",
                "errors": [result["error"]], "data": result}
    variants = result.get("variants", [])
    shown = [r for r in result.get("results", []) if r.get("used")]
    new = sum(len(v.get("new", [])) for v in variants)
    shown_sizes = {(r.get("width"), r.get("height")) for r in shown}
    notes = "; ".join(f"{v['match']} {v['constraint']}={v['value']}: " + (v.get("error") or v["status"])
                      + (f" (matches removed: {v['matches_removed']})" if v.get("matches_removed") else "")
                      for v in variants if v.get("status") != "generated" or v.get("matches_removed"))
    summary = (f"Layout Explorer vary: {new} new results; the wall shows {len(shown)} prototypes ({len(shown_sizes)} sizes), "
               "all locked; repeats of one placement were taken off the wall, while one size placed differently "
               "(e.g. mirrored) stays. Constraint changes accumulate. "
               + (f"Check: {notes}. " if notes else "")
               + "Capture them with virtuoso_capture animate 'prototypes' and 'results' before asking which to keep.")
    return {"execution_status": "succeeded" if new or any(v.get("status") == "generated" for v in variants) else "failed",
            "summary": summary, "data": result}


def animate_skill(request: dict, *, compact: bool = False) -> str:
    """Bind the GUI generation to a window, source revision and start job."""
    find = _find_window_skill(request)
    action = request.get("action", "status")
    open_window = start = advance = ""
    if action == "start":
        cell = request["cellview"]
        lib, name, view = (_quote(cell[key]) for key in ("lib", "cell", "view"))
        token = _quote(request.get("_animate_start_job", "managed-session"))
        open_window = (
            f'unless(w w=deOpen(list(nil \'libName {lib} \'cellName {name} \'viewName {view}) '
            'nil "r" "Schematics XL"))'
        )
        start = f"""
          when(source && session && p && !run && !cv~>modifiedButNotSaved
            unless(boundp('esAnimateRuns) esAnimateRuns=makeTable('esAnimateRuns nil))
            run=list(source p {token} nil nil now)
            esAnimateRuns[w]=run
          )
          when(source && session && isCallable('_aniRunAnimatePreview)
               && !cv~>modifiedButNotSaved && !p &&
               (!run || !equal(source car(run)) || cadr(run) ||
                (now-nth(5 run)>={ANIMATE_EMPTY_STALL_SECONDS} && caddr(run)!={token}))
            unless(boundp('esAnimateRuns) esAnimateRuns=makeTable('esAnimateRuns nil))
            setShellEnvVar("PULSIC_ANIMATE_MAX_LAYOUTS={request["maxLayouts"]}")
            setShellEnvVar("QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1")
            when(getShellEnvVar("PULSIC_ANIMATE_AUTOMATIC_RUN_MAX_INSTANCE_COUNT")=="0"
              setShellEnvVar("PULSIC_ANIMATE_AUTOMATIC_RUN_MAX_INSTANCE_COUNT=100"))
            run=list(source nil {token} cache nil now)
            esAnimateRuns[w]=run
            hiEnqueueCmd(sprintf(nil strcat(
              "let((target active) target=window(%d) active=when(target esAnimateRuns[target]) "
              "when(active && caddr(active)==%L _aniRunAnimatePreview(target ?customize t)))")
              w~>windowNum {token}))
          )
        """
    elif action == "advance":
        identity = ""
        if "_animate_window" in request:
            job = _quote(request["_animate_start_job"])
            identity = f" && w~>windowNum=={request['_animate_window']} && caddr(run)=={job}"
        advance = f"""
          when(state=="customizing" && !p->previewWallWidget && run && !nth(4 run){identity}
            esAnimateRuns[w]=list(source p caddr(run) nth(3 run) t nth(5 run))
            hiEnqueueCmd(sprintf(nil strcat(
              "let((target old active) target=window(%d) old=hiGetCurrentWindow() "
              "when(target unwindProtect(progn(hiSetCurrentWindow(target) active=esAnimateRuns[target] "
              "when(active && caddr(active)==%L && _aniGetCurrentProcess()==cadr(active) _aniCustomizeCallBack())) "
              "when(old && old!=target hiSetCurrentWindow(old)))))")
              w~>windowNum caddr(run)))
          )
        """
    extra = "" if compact else " source when(run caddr(run)) lcv canAdvance"
    return f"""
      let((w old p session cv lcv f source cache name stamp views run state canAdvance now)
        {find}
        when(w && hiGetAppType(w)!="Schematics XL" w=nil)
        {open_window}
        when(w && w~>cellView
          old=hiGetCurrentWindow()
          unwindProtect(progn(
            hiSetCurrentWindow(w)
            cv=w~>cellView
            lcv=list(cv~>libName cv~>cellName cv~>viewName)
            f=ddGetObj(cv~>libName cv~>cellName cv~>viewName "sch.oa")
            source=when(f list(f~>readPath fileTimeModified(f~>readPath)))
            session=car(errset(hiGetSessionWindow(w)))
            p=when(session && isCallable('_aniGetCurrentProcess) car(errset(_aniGetCurrentProcess())))
            name=strcat(cv~>libName "__" cv~>cellName)
            foreach(v ddGetObj("Animate_Cache" name)~>views~>name
              when(rexMatchp("^layout_pulsic[0-9]+$" v)
                f=ddGetObj("Animate_Cache" name v "layout.oa")
                when(f
                  stamp=fileTimeModified(f~>readPath)
                  when(stamp cache=cons(list(v stamp) cache))
                )
              )
            )
            run=when(boundp('esAnimateRuns) esAnimateRuns[w])
            now=stringToTime(getCurrentTime())
            {start}
            state=cond(
              ((!source || !session || (run && !equal(source car(run)))) "assistant_unavailable")
              ((!p) if(run && !cadr(run) && now-nth(5 run)<{ANIMATE_EMPTY_STALL_SECONDS}
                     then "starting" else "assistant_unavailable"))
              ((run && cadr(run) && p!=cadr(run)) "assistant_unavailable")
              ((p->previewWallWidget)
                if(car(errset(deFindAssistant("Layout Prototypes" session ?in_active_tab nil)))
                  then
                    foreach(row cache
                      unless(run && member(row nth(3 run)) views=cons(car(row) views))
                    )
                    if(views then "ready" else "customizing")
                  else "assistant_unavailable"))
              ((rexMatchp("Generating" p->currentState || "")) "generating")
              (t "customizing")
            )
            canAdvance=state=="customizing" && !p->previewWallWidget && run && !nth(4 run)
            {advance}
            list(w~>windowNum state sort(views 'alphalessp){extra})
          ) when(old && old!=w hiSetCurrentWindow(old)))
        )
      )
    """


def used_result_rows(results: Path) -> list[int]:
    """Row centres (y, px) of results-table rows whose Use cell shows the green tick.

    The table's last three columns are Use, Lock and Save, 40 px wide each; the
    Prototypes wall shows the used rows in table order.
    """
    from PIL import Image
    image = Image.open(results).convert("RGB")
    pixels, width = image.load(), image.size[0]
    green = [y for y in range(24, image.size[1])
             if any(g > 170 and g - b > 60 and g - r > 15 for r, g, b in
                    (pixels[x, y] for x in range(width - 118, width - 96)))]
    rows = []
    for y in green:
        if rows and y - rows[-1][-1] <= 2:
            rows[-1].append(y)
        else:
            rows.append([y])
    return [(row[0] + row[-1]) // 2 for row in rows if len(row) >= 6]


def layout_views_skill(cell: dict, *, receipt=False) -> str:
    """Read-only: ((view (w h) mtime) ...) for the saved layout views of the design cell."""
    lib, name = _quote(cell["lib"]), _quote(cell["cell"])
    completeness = ('when(f && (!cv || cv~>modifiedButNotSaved) '
                    'when(cv dbClose(cv)) error("Cannot verify an existing layout view: %s" v~>name)) ' if receipt else "")
    return ("let((out) foreach(v ddGetObj(" + lib + " " + name + ")~>views "
            "let((f cv b) f=ddGetObj(" + lib + " " + name + " v~>name \"layout.oa\") "
            "cv=when(f dbOpenCellViewByType(" + lib + " " + name + " v~>name \"maskLayout\" \"r\")) " + completeness +
            "when(cv b=if(cv~>prBoundary cv~>prBoundary~>bBox cv~>bBox) "
            "out=cons(list(v~>name list(xCoord(cadr(b))-xCoord(car(b)) yCoord(cadr(b))-yCoord(car(b))) "
            "fileTimeModified(f~>readPath)) out)))) " + ('list("ok" out)' if receipt else "out") + ")")


def _layout_views(client, cell: dict, remaining, *, strict=False) -> dict[str, tuple]:
    found = client.execute_skill(layout_views_skill(cell, receipt=strict),
                                 timeout=min(30, remaining()), retry_connect=False).model_dump(mode="json")
    try:
        if classify_bridge(found) != "succeeded" or not isinstance(found.get("output"), str) or not found["output"].strip():
            raise ValueError("No readable layout inventory receipt")
        record = _parse_output(found["output"])
        if strict:
            if len(record) != 2 or record[0] != "ok" or (record[1] is not None and not isinstance(record[1], list)):
                raise ValueError("Invalid pre-save layout inventory receipt")
            record = record[1]
    except ValueError:
        if strict:
            raise
        record = []
    return {name: ((float(w), float(h)), int(mtime)) for name, (w, h), mtime in record or []}


def _layout_placement_sha256(client, cellview, directory, remaining, *, revision=None):
    names = " ".join(_quote(cellview[key]) for key in ("lib", "cell", "view"))
    mode = "r"
    refresh = f'''
      unless(isCallable('dbRefreshCellView) && dbRefreshCellView(srcCV)
        error("Cannot refresh saved placement"))
      srcCV=dbFindOpenCellViewByName({names})
      unless(srcCV && !srcCV~>modifiedButNotSaved error("Refreshed placement is unavailable"))
    '''
    check = ""
    if revision is not None:
        from ..virtuoso_vxl_pv import _locked_layout_checks

        mode = "a"
        refresh, check = _locked_layout_checks(names, revision)
    skill = f'''let((openSrc srcCV restoreSourceMode rows)
      openSrc=dbFindOpenCellViewByName({names})
      srcCV=or(openSrc dbOpenCellViewByType({names} "maskLayout" "{mode}"))
      unwindProtect(progn(
        unless(srcCV && !srcCV~>modifiedButNotSaved error("Saved placement is unavailable"))
        {refresh}
        {check}
        rows=mapcar(lambda((i) list(i~>name i~>orient i~>xy)) srcCV~>instances)
        {check}
        rows)
        progn(
          when(srcCV && openSrc && restoreSourceMode dbReopen(srcCV restoreSourceMode))
          when(srcCV && !openSrc dbClose(srcCV)))))
    '''
    rows = _skill_record(client, skill, remaining, directory, "animate-placement")
    placement = sorted((name, orient, round(float(x), 6), round(float(y), 6))
                       for name, orient, (x, y) in rows or [])
    if not placement:
        raise ValueError("Cannot verify an empty Animate layout placement")
    return hashlib.sha256(json.dumps(placement, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _blocking_dialogs(client, directory: Path, remaining) -> dict | None:
    """Dialogs of the connected Virtuoso with their text and buttons, or None; X11 only, so it works while the CIW is held."""
    from .. import virtuoso_dialog
    try:
        pid = client.dialogs.connected_pid(timeout=min(15, remaining()))
        if not client.dialogs.inspect(pid=pid, timeout=min(15, remaining())).dialogs:
            return None
        found = virtuoso_dialog.inspect(client, directory, remaining)
    except Exception:  # inspection is advisory; the save checks the library either way
        return None
    _write(directory / "dialogs.json", found)
    return found if found["dialogs"] else None


def _animate_save(client, request: dict, directory: Path, remaining, mark_submitted) -> dict:
    """Select prototype N's row in Layout Results, press the preview Save button, verify the saved view.

    The Save cells of the results table did not save on this site (clicks only
    select the row); the preview Save button (_aniSaveButtonCallBack, what a
    user clicks) saves the selected prototype as <cell>/layout_pulsic and opens
    it in Layout XL. The licensed metrics/save API is not used.
    """
    design = {"lib": request["cellview"]["lib"], "cell": request["cellview"]["cell"]}
    blocking = _blocking_dialogs(client, directory, remaining)
    if blocking:
        return {"execution_status": "not_run", "data": {"dialogs": blocking},
                "summary": "Layout Explorer save: nothing pressed, a Virtuoso dialog holds the CIW: " + _dialog_lines(blocking)
                           + ". Answer it with virtuoso_dialog press, then call save again."}
    for sub in ("prototypes", "results"):
        (directory / sub).mkdir(exist_ok=True)
    wall = _capture_animate(client, {**request, "animate": "prototypes"}, directory / "prototypes", remaining)
    if wall["execution_status"] != "succeeded" or wall.get("verification_status") == "failed":
        return wall
    table = _capture_animate(client, {**request, "animate": "results"}, directory / "results", remaining)
    if table["execution_status"] != "succeeded" or table.get("verification_status") == "failed":
        return table
    prototypes, index = wall["data"]["prototypes"], request["prototype"]
    moved = None
    if request.get("view"):
        # The wall can change after the user saw it (a late result is added, the order shifts):
        # find the chosen prototype by its cache view, not by its old position.
        found = [k for k, proto in enumerate(prototypes, 1) if proto.get("view") == request["view"]]
        if not found:
            return {"execution_status": "not_run", "data": {"prototypes": prototypes},
                    "summary": f"Layout Explorer save: {request['view']} (the user's P{index}) is no longer on the wall; nothing "
                               "saved. The wall now shows " + ", ".join(f"{q['label']} {q.get('view')} {q.get('width_um')} x "
                               f"{q.get('height_um')} um" for q in prototypes) + ". Show the new wall and ask again."}
        if found[0] != index:
            moved, index = (index, found[0]), found[0]
    rows = used_result_rows(Path(table["data"]["image_path"]))
    chosen = prototypes[index - 1] if index <= len(prototypes) else None
    if not chosen or "width_um" not in chosen or len(rows) != len(prototypes):
        reason = (f"P{index} does not exist" if not chosen else
                  f"{len(rows)} used result rows for {len(prototypes)} prototypes; cannot locate its Save button")
        return {"execution_status": "failed", "summary": f"Layout Explorer save: {reason}; nothing saved",
                "errors": [reason], "data": {"prototypes": prototypes, "used_rows_y": rows}}
    if request.get("expected_endpoint") and chosen.get("cache_ambiguous"):
        return {"execution_status": "not_run", "summary": "Selected Animate row and cache view could not be matched uniquely",
                "data": {"prototypes": prototypes, "request_sent": False}}
    try:
        checked = {"strict": True} if request.get("expected_endpoint") else {}
        before = _layout_views(client, design, remaining, **checked)
    except (OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        return {"execution_status": "not_run", "summary": f"Cannot verify the pre-save layout inventory: {exc}",
                "data": {"request_sent": False}}
    expected = (chosen["width_um"], chosen["height_um"])
    pending = None
    if request.get("expected_endpoint"):
        cache_view = {"lib": "Animate_Cache", "cell": f"{design['lib']}__{design['cell']}", "view": chosen["view"]}
        placement = _layout_placement_sha256(client, cache_view, directory, remaining)
        pending = {"cellview": request["cellview"], "before": before, "expected_um": expected, "placement_sha256": placement}
    pending_evidence = {"animate_save_pending": pending, "animate_save_readback": True} if pending else {}
    x11 = table["data"]["x11"]
    env = f"export DISPLAY={shlex.quote(x11['display'])} XAUTHORITY={shlex.quote(x11['xauthority'])}; "
    click = (f"eval $(xdotool getwindowgeometry --shell {x11['window_id']}); t=$(xdotool search --name '^Layout Results' | head -1); "
             f"[ -n \"$t\" ] && xdotool windowactivate --sync $t; "
             f"xdotool mousemove $((X+WIDTH/2)) $((Y+{rows[index - 1]})) click 1; sleep 1")
    window = int(table["data"]["window"])
    shell = runner_for_client(client).run_command(env + click, timeout=min(30, remaining()))
    _write(directory / "select_click1.json", {"row_y": rows[index - 1], "returncode": shell.returncode,
                                              "stderr": shell.stderr[-2000:]})
    timeout = min(30, remaining())
    save = {"prototype": chosen["label"], "presses": 1}
    try:
        mark_submitted(**save, **pending_evidence)
        pressed = client.execute_skill(f'hiSetCurrentWindow(window({window})) hiEnqueueCmd("_aniSaveButtonCallBack()")',
                                       timeout=timeout, retry_connect=False).model_dump(mode="json")
    except (OSError, subprocess.TimeoutExpired) as exc:
        pressed = {"status": "error", "metadata": {"outcome": "unknown"}, "errors": [str(exc)]}
    _write(directory / "save_button1.json", pressed)
    execution = classify_bridge(pressed)
    if execution == "not_run":
        return {"execution_status": "not_run", "summary": "Layout Explorer Save was not sent",
                "data": {**save, "bridge_result": pressed, "request_sent": False}}
    if execution == "unknown":
        return {"execution_status": "unknown", "verification_status": "not_evaluated",
                "summary": f"Layout Explorer save for {chosen['label']} is unconfirmed. Check the existing receipt or saved view.",
                "errors": pressed.get("errors", []),
                "data": {**save, "bridge_result": pressed, "request_may_have_been_sent": True, **pending_evidence}}

    # Enqueue acknowledgement only proves that the callback was queued.
    new, blocking = {}, None
    deadline = time.monotonic() + min(60, remaining() - 10)

    def poll_remaining():
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise TimeoutError("Layout Explorer save confirmation budget exhausted")
        return budget

    while deadline - time.monotonic() > 3:
        time.sleep(3)
        blocking = _blocking_dialogs(client, directory, poll_remaining)
        if blocking or time.monotonic() >= deadline:
            break
        new = {k: v for k, v in _layout_views(client, design, poll_remaining).items() if before.get(k) != v}
        if new:
            break
    _write(directory / "progress.json", {"phase": "request_returned", "operation": "animate_save"})
    if blocking and not new:
        existing = {name: time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime)) for name, (_, mtime) in before.items()}
        recovery_window = next((dialog["window"] for dialog in blocking.get("dialogs", [])
                                if dialog["title"] == "geValidateWindow"
                                and any(button["label"] == "Close" for button in dialog.get("buttons", []))), None)
        return {"execution_status": "unknown",
                "data": {**save, "request_may_have_been_sent": True, "dialogs": blocking, "views_before": existing,
                         **pending_evidence, **({"animate_save_dialog": recovery_window} if recovery_window and pending else {})},
                "summary": f"Layout Explorer save: Save for {chosen['label']} was pressed but a Virtuoso dialog holds the CIW: "
                           + _dialog_lines(blocking) + ". The press stays queued and runs once the dialog closes: answer it "
                           "with virtuoso_dialog press, then list the layout views instead of pressing save again. The save "
                           f"is a view of {expected[0]} x {expected[1]} um that is not one of these, which existed before "
                           "the press (an equal placement there is an older save, not a copy made now): "
                           + (", ".join(f"{name} ({stamp})" for name, stamp in sorted(existing.items())) or "none") + "."}
    data = {**save, "cache_view": chosen.get("view"), "expected_um": expected,
            "new_views": {name: size for name, (size, _) in new.items()}}
    if moved:
        data["moved_on_wall"] = {"from": f"P{moved[0]}", "to": f"P{moved[1]}"}
    match = [name for name, (size, _) in new.items() if all(abs(a - b) < 0.05 for a, b in zip(size, expected))]
    if pending and match:
        match = _check_animate_placements(client, pending, match, directory, remaining)
        if match is None:
            return {"execution_status": "unknown", "summary": "Animate save needs deferred placement readback",
                    "data": {**data, **pending_evidence, "request_may_have_been_sent": True}}
        if len(match) != 1:
            match = []
    if match:
        data["saved_view"] = match[0]
        if pending:
            data["animate_save_pending"] = {**pending, "saved_view": match[0], "saved_mtime": new[match[0]][1]}
        return {"execution_status": "succeeded",
                "summary": (f"The wall changed since the capture: the chosen prototype ({request['view']}) moved from "
                            f"P{moved[0]} to P{moved[1]}. " if moved else "")
                           + f"Saved {chosen['label']} as {design['lib']}/{design['cell']}/{match[0]} "
                           f"({expected[0]} x {expected[1]} um, matches the prototype); Layout XL opened it in a new window "
                           "READ-ONLY, so edits there are never saved (dbSave warns 'read-only design'). Before editing, "
                           f"dbSave the cellview as a new view (e.g. {design['cell']}/layout) and open that view with mode \"a\". "
                           "Placement only: add pins, route and check connectivity/DRC/LVS before treating the layout as done. "
                           "Leave Layout Explorer open: its Exit needs the licensed API, and nothing requires closing it.",
                "data": data}
    status = "unknown" if not new else "failed"
    if not new:
        data.update(request_may_have_been_sent=True, **pending_evidence)
    return {"execution_status": status,
            "summary": "Layout Explorer save: the click was sent but " +
                       ("no new layout view appeared; check existing dialogs and layout views before sending another save" if not new else
                        f"the new view {sorted(new)} does not match {chosen['label']}'s "
                        + ("verified placement" if pending else f"size {expected}")),
            "data": data}


def animate_session(ctx: ToolContext, plan: dict, *, profile: str | None = None) -> Observation:
    """Run one explicitly authorized Animate plan in a supervised private display."""
    from ..eda import RemoteJob, run_with_native_limits
    from ..native_contracts import artifact_ref, publish_json, read_json_artifact, validate
    from ..pdk_registry import get_pdk_config

    try:
        validate("lifecycle", "AnimatePlan", plan)
        design = plan["source"]
        selected, config = _managed_profile(ctx, profile)
        site = getattr(ctx.settings, "native_animate_admissions", {}).get(selected)
        if not config or not site or not config["window_manager"] or design["pdk"] != config["pdk"]:
            raise ValueError("No matching Animate profile with verified window manager and driver")
        if config["host_alias"] != getattr(ctx.settings, "effective_host_id", ctx.settings.ssh_alias):
            raise ValueError("Animate profile is on a different configured host")
        if site["profile_sha256"] != get_pdk_config(design["pdk"])["config_sha256"]:
            raise ValueError("Animate admission has a different PDK fingerprint")
        for key in ("source_cds_lib_sha256", "driver_sha256"):
            validate("common", "Sha", site[key])
        for command in (site["driver"], config["source_cds_lib"], config["launcher"], config["window_manager"]):
            if not isinstance(command, str) or not re.fullmatch(r"/[A-Za-z0-9_./+-]+", command) or ".." in Path(command).parts:
                raise ValueError("Animate site paths must be absolute and normalized")
        constraints = read_json_artifact(ctx, plan["constraints"])
        variants = _variants(constraints.get("variants", [])) if constraints.get("variants") else []
        count = constraints.get("maxLayouts", 4)
        if type(count) is not int or not 1 <= count <= 8 or plan["prototype_index"] >= count:
            raise ValueError("Requested prototype is outside the declared Animate search")
        source = {key: design[key] for key in ("lib", "cell", "view")}
        if source["view"] != "schematic":
            raise ValueError("Animate needs a saved schematic source")
        if plan["output_view"] == source["view"] or plan["output_view"] in ("layout", "symbol"):
            raise ValueError("Animate output must use a dedicated draft view")
        draft_lib = "eda_animate_" + uuid.uuid4().hex[:12]
        cell = {**source, "lib": draft_lib}
        settings = {
            "window_manager": config["window_manager"], "source_cds_lib": config["source_cds_lib"],
            "source_cds_lib_sha256": site["source_cds_lib_sha256"], "driver": site["driver"],
            "driver_sha256": site["driver_sha256"], "wall_seconds": config.get("animate_wall_s", 900),
        }
        driver_request = {
            "source": design, "draft": {**cell, "view": plan["output_view"]}, "cwd": "work",
            "cds_lib": "work/cds.lib", "launcher": config["launcher"], "constraints": variants,
            "prototype_index": plan["prototype_index"], "capture": plan["capture"],
            "maxLayouts": count, "expected_build": site["build"], "root": "project",
            "start_skill": animate_skill({"cellview": cell, "action": "start", "maxLayouts": count,
                                          "_animate_start_job": ctx.job_id}, compact=True),
            "status_skill": animate_skill({"cellview": cell, "action": "advance"}, compact=True),
            "results_capture_skill": capture_animate_skill({"cellview": cell, "animate": "results"}),
            "explorer_driver": "layout_explorer_driver.py", "output": "animate-out",
        }
        bridge_src = (
            ctx.settings.resolved_bridge_src()
            if hasattr(ctx.settings, "resolved_bridge_src")
            else (Path(ctx.settings.bridge_src) if getattr(ctx.settings, "bridge_src", None) else None)
        )
        if bridge_src is None or not Path(bridge_src).is_dir():
            raise ValueError("External Virtuoso bridge source (bridge_src) is not configured for Animate supervision")
        resource = Path(bridge_src) / "virtuoso_bridge/virtuoso/basic/resources/ramic_supervisor.py"
        sources = {"ramic_supervisor.py": resource.read_bytes(), "animate-spec.json": json.dumps(settings),
                   "animate_request.json": json.dumps(driver_request),
                   "layout_explorer_driver.py": (Path(__file__).resolve().parents[1] / "layout_explorer_driver.py").read_bytes()}
        job = RemoteJob(ctx, "animate-private")
    except (ValueError, KeyError, TypeError, OSError) as exc:
        return Observation(execution_status="not_run", summary="Animate admission rejected",
                           evidence_level="administrative", errors=[str(exc)])
    state = run_with_native_limits(job, sources, ["/usr/bin/python3", "ramic_supervisor.py", "animate-spec.json"],
                                   timeout=settings["wall_seconds"], collect=("run/animate-out",), cadence_mps=True)
    if state.get("state") == "not_run":
        return job.observation("Animate runtime was not admitted").model_copy(update={"evidence_level": "behavioral"})
    root = job.local / "evidence/run/animate-out"

    def collect(name):
        path = root / name
        return read_json_artifact(ctx, artifact_ref(ctx, path, "animate_evidence")) if path.is_file() else {}

    try:
        display, bus = collect("display.json"), collect("bus.json")
        clean = (state.get("termination_verified") is True and not state.get("surviving_pids")
                 and display.get("display") == 95 and display.get("released") is True
                 and display.get("xvfb_exited") is True and bus == {"private": True, "exited": True})
        if not clean:
            unclaimed = (state.get("termination_verified") is True and state.get("state") == "failed"
                         and display.get("claimed") is False and display.get("xvfb_exited") is True and not bus)
            return Observation(execution_status="not_run" if unclaimed else "unknown", evidence_level="behavioral",
                               summary="Private display unavailable" if unclaimed else "Animate teardown could not be established",
                               data={"cleanup": {"display": display, "bus": bus, "disposition": "unavailable" if unclaimed else "unknown"}})
        if state.get("state") != "completed" or state.get("returncode") != 0 or state.get("collection_error"):
            return job.observation("Animate operation ended with its private session stopped").model_copy(
                update={"evidence_level": "behavioral"})
        result = collect("receipt.json")
        steps = ["start", "ready"] + (["capture"] if plan["capture"] else []) + (["vary"] if variants else []) + ["save", "readback"]
        if (result.get("steps") != steps or result.get("build") != site["build"]
                or result.get("source") != design or result.get("draft") != driver_request["draft"]
                or result.get("display") != 95 or result.get("prototype_index") != plan["prototype_index"]
                or result.get("saved") is not True or result.get("oa_readback") is not True):
            raise ValueError("Animate did not produce matched draft save and OA readback evidence")
        validate("common", "Sha", result["layout_sha256"])
        receipt = publish_json(ctx, f"{job.id}/animate-result.json", "animate_result",
                               {"result": result, "cleanup": {"display": display, "bus": bus, "disposition": "clean"}})
        images = []
        if plan["capture"]:
            image = root / "prototypes.png"
            images.append(artifact_ref(ctx, image, "animate_prototypes"))
        return job.observation("Private Animate session saved and reopened its selected draft layout", "passed",
                               data={"receipt": receipt, "captures": images, "cleanup": "clean"}).model_copy(
                                   update={"evidence_level": "behavioral"})
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return Observation(execution_status="succeeded", verification_status="failed", evidence_level="behavioral",
                           summary="Animate evidence rejected", errors=[str(exc)])


def _read_animate_status(client, request, directory, remaining, *, action="status", artifact="animate_status"):
    record = _skill_record(client, animate_skill({**request, "action": action}),
                           lambda: min(8, remaining()), directory, artifact)
    if not record:
        return {"state": "assistant_unavailable", "prototype_views": []}
    window, state, views, revision, start_job, lcv, can_advance = record
    cellview = _cell(dict(zip(("lib", "cell", "view"), lcv, strict=True)))
    if (request.get("cellview", cellview) != cellview
            or state not in {"starting", "generating", "customizing", "ready", "assistant_unavailable"}
            or start_job is not None and (not isinstance(start_job, str) or not start_job.isprintable())
            or state != "assistant_unavailable" and
            (not isinstance(revision, list) or len(revision) != 2 or not revision[0] or not revision[1])
            or views is not None and (not isinstance(views, list) or
                                      any(not isinstance(v, str) or not re.fullmatch(r"layout_pulsic\d+", v) for v in views))):
        raise ValueError("Layout Explorer returned an invalid source or state")
    return {"window": int(window), "cellview": cellview, "state": state, "prototype_views": views or [],
            "source_revision": revision, "start_job_id": start_job, "can_advance": can_advance is True}


def _animate_unavailable(reason, data):
    error = ("Layout Explorer assistant or matching session is unavailable."
             if reason == "assistant_unavailable" else "Layout Explorer has no ready prototypes.")
    return {"execution_status": "succeeded", "verification_status": "failed", "summary": f"{error} {ANIMATE_FALLBACK}",
            "errors": [error], "data": {**data, "reason": reason, "fallback_tool": "virtuoso_vxl"}}


def _animate_readiness(status):
    if status["state"] == "assistant_unavailable":
        return _animate_unavailable("assistant_unavailable", status)
    if status["state"] != "ready" or not status["prototype_views"]:
        return _animate_unavailable("no_prototypes", status)
    return None


def _animate(client, request: dict, directory: Path, remaining, mark_submitted) -> dict:
    action = request["action"]
    if action == "save":
        return _animate_save(client, request, directory, remaining, mark_submitted)
    if action == "vary":
        return _animate_vary(client, request, directory, remaining, mark_submitted)
    if action == "start":
        mark_submitted()
    status = _read_animate_status(client, request, directory, remaining, action=action, artifact="animate_initial")
    identity_keys = ("cellview", "source_revision", "window", "start_job_id")
    identity = [status.get(key) for key in identity_keys]
    end = time.monotonic() + min(request["waitSeconds"], ANIMATE_EMPTY_STALL_SECONDS)
    advanced = False
    poll = 0
    while status["state"] != "assistant_unavailable":
        if identity != [status.get(key) for key in identity_keys]:
            return _animate_unavailable("assistant_unavailable", status)
        if status["state"] == "ready" and status["prototype_views"]:
            return {"execution_status": "succeeded", "data": status,
                    "summary": "Layout Explorer prototypes are ready. Use virtuoso_capture or action vary."}
        if status["can_advance"] and not advanced:
            advance = {**request, "_animate_start_job": status["start_job_id"], "_animate_window": status["window"]}
            mark_submitted()
            status = _read_animate_status(client, advance, directory, remaining, action="advance", artifact="animate_advance")
            advanced = True
            continue
        delay = min(ANIMATE_POLL_SECONDS, end - time.monotonic(), remaining() - 1)
        if delay <= 0:
            break
        time.sleep(delay)
        if time.monotonic() >= end:
            break
        poll += 1
        status = _read_animate_status(client, request, directory, lambda: min(remaining(), end - time.monotonic()),
                                      artifact=f"animate_poll_{poll}")
    if status["state"] == "assistant_unavailable":
        return _animate_unavailable("assistant_unavailable", status)
    if status["state"] in {"customizing", "ready"}:
        return _animate_unavailable("no_prototypes", status)
    return {"execution_status": "succeeded", "summary": f"Layout Explorer is {status['state']}. Check status before capture.",
            "data": status}


def _dialog_lines(found: dict) -> str:
    return "; ".join(f"[{d['window']}] {d['title']!r}: {d.get('text') or d.get('error', '')} -- buttons: "
                     + ", ".join(b["label"] for b in d.get("buttons", [])) for d in found.get("dialogs", []))


def _matches_animate_placement(client, pending, name, directory, remaining):
    if not pending.get("placement_sha256"):
        return False
    try:
        target = {**pending["cellview"], "view": name}
        return _layout_placement_sha256(client, target, directory, remaining) == pending["placement_sha256"]
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return None


def _check_animate_placements(client, pending, views, directory, remaining):
    matches = []
    for name in views:
        verified = _matches_animate_placement(client, pending, name, directory, remaining)
        if verified is None:
            return None
        if verified:
            matches.append(name)
    return matches


def _read_animate_save_after_dialog(client, pending, directory, remaining):
    before = {name: (tuple(size), mtime) for name, (size, mtime) in pending["before"].items()}
    deadline = time.monotonic() + min(20, remaining())

    def budget():
        return max(0.1, deadline - time.monotonic())

    while time.monotonic() < deadline:
        views = _layout_views(client, pending["cellview"], budget)
        candidates = [name for name, view in views.items() if before.get(name) != view
                   and re.fullmatch(r"layout_pulsic\d*", name)
                   and (not pending.get("saved_view")
                        or (name == pending["saved_view"] and view[1] == pending["saved_mtime"]))
                   and all(abs(a - b) < 0.05 for a, b in zip(view[0], pending["expected_um"]))]
        matches = _check_animate_placements(client, pending, candidates, directory, budget)
        if matches:
            return matches[0] if len(matches) == 1 else None
        time.sleep(min(1, max(0, deadline - time.monotonic())))
    return None


def _dialog(client, request: dict, directory: Path, remaining) -> dict:
    from .. import virtuoso_dialog

    expected = request.get("_stage_dialog")
    handle = (expected or {}).get("request_handle")

    def still_pending():
        receipt = client.requests.receipt(handle, timeout=min(10, remaining())).model_dump(mode="json")
        _write(directory / "dialog_request_receipt.json", receipt)
        metadata = receipt.get("metadata", {})
        return metadata.get("request_handle") == handle and metadata.get("request_state") == "running"

    if handle and not still_pending():
        return {"execution_status": "not_run", "summary": "The original Virtuoso request is no longer confirmed pending"}
    pending = request.get("_animate_save_pending")
    if request["action"] == "inspect":
        if pending:
            saved_view = _read_animate_save_after_dialog(client, pending, directory, remaining)
            if not saved_view:
                return {"execution_status": "not_run", "summary": "Original Animate save has no uniquely verified new view yet"}
            return {"execution_status": "succeeded", "summary": f"Verified original Animate save as {saved_view}",
                    "data": {"saved_view": saved_view, "animate_save_job_id": request["save_job_id"]}}
        kwargs = {"expected_pid": handle["virtuoso_pid"]} if handle else {}
        found = virtuoso_dialog.inspect(client, directory, remaining, **kwargs)
        if handle and found["status"] == "blocked" and still_pending():
            found["stage_request"] = {key: expected[key] for key in ("source_job_id", "request_handle")}
        _write(directory / "dialogs.json", found)
        if found["status"] == "indeterminate":
            return {"execution_status": "succeeded", "data": found,
                    "summary": "Virtuoso dialog inspection was inconclusive"}
        if not found["dialogs"]:
            return {"execution_status": "succeeded", "data": found,
                    "summary": "Virtuoso dialog inspection found a clear CIW"}
        return {"execution_status": "succeeded", "data": found,
                "summary": "Open Virtuoso dialogs: " + _dialog_lines(found) + ". Decide from the text and from what your "
                           "last request was doing, then call virtuoso_dialog press with that window and one button label."}
    kwargs = {"expected": {key: expected[key] for key in ("pid", "display", "window", "title")}} if expected else {}
    if handle:
        kwargs["before_click"] = still_pending
    if request.get("expected_endpoint"):
        kwargs["expected_title"] = "geValidateWindow"
    done = virtuoso_dialog.press(client, request["window"], request["button"], directory, remaining, **kwargs)
    _write(directory / "press.json", done)
    if not done.get("pressed"):
        return {"execution_status": "failed", "summary": "Virtuoso dialog: " + done["reason"], "data": done}
    state = "closed" if done["closed"] else "still open"
    if done["closed"] and pending:
        try:
            if saved_view := _read_animate_save_after_dialog(client, pending, directory, remaining):
                done.update(saved_view=saved_view, animate_save_job_id=request["save_job_id"])
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            done["save_readback_error"] = str(exc)
    return {"execution_status": "succeeded" if done["closed"] else "unknown", "data": done,
            "summary": f"Pressed {done['button']!r} in {done['dialog']!r}; the dialog is {state}"
                       + (f"; still open: {done['remaining_dialogs']}" if done["remaining_dialogs"] else "")}


def _draw(client, request: dict, directory: Path, remaining, *, mark_submitted=lambda **_: None) -> dict:
    """Plan and write a compact schematic (and a functional symbol), check, save and verify its connectivity."""
    from .. import schematic_draw as sd
    lib, cell = request["lib"], request["cell"]
    views = ["schematic"] + (["symbol"] if "symbol" in request else [])
    existing = _skill_record(client, "list(" + " ".join(f'when(ddGetObj({_quote(lib)} {_quote(cell)} {_quote(v)}) {_quote(v)})'
                                                         for v in views) + ")", remaining, directory, "existing")
    existing = [v for v in existing if v]
    if existing and not request["replace"]:
        return {"execution_status": "not_run", "summary": f"{lib}/{cell} already has {', '.join(existing)}; nothing written. "
                "Pass replace true only when the user asked to redraw it (the view is rewritten from your device list)."}
    masters = sorted({d["master"] for d in request["devices"]})
    geometry = sd.parse_masters(_skill_record(client, sd.masters_skill(masters), remaining, directory, "masters"))
    missing = [m for m in masters if m not in geometry]
    if missing:
        hints = [hint for m in missing if (hint := sd.analoglib_master_hint(m))]
        summary = "No symbol view for " + ", ".join(missing)
        if hints:
            summary += ". Hint: " + " ".join(dict.fromkeys(hints))
        return {
            "execution_status": "failed",
            "summary": summary,
            "errors": [summary],
            **({"data": {"missing_masters": missing, "diagnostic_hints": list(dict.fromkeys(hints))}} if hints else {}),
        }
    try:
        if request.get("_stage_schematic"):
            from ..analog_layout_planner import cap_array, schematic_array_devices

            devices = schematic_array_devices(request["devices"])
            if arrays := [d for d in devices if cap_array(d)]:
                _write(directory / "schematic-mim-units.json", arrays)
            request = {**request, "devices": devices}
        plan = sd.plan_schematic(request, geometry)
    except ValueError as exc:
        return {"execution_status": "failed", "summary": f"Schematic plan: {exc}", "errors": [str(exc)]}
    _write(directory / "plan.json", {"instances": plan.instances, "wires": plan.wires, "labels": plan.labels,
                                     "pins": plan.pins, "notes": plan.notes})
    mark_submitted()
    checked = _skill_record(client, sd.schematic_skill(lib, cell, plan, replace=request["replace"]),
                            remaining, directory, "schematic")
    if len(checked) == 3 and checked[0] in {"draft_rejected", "publication_unverified"}:
        phase, view, diagnostic = checked
        diag_text = str(diagnostic)
        cdf_hints: list[str] = []
        match = re.search(r'No editable CDF field for \\?"([^"\\]+)\\?"\.\\?"([^"\\]+)\\?"', diag_text)
        if match:
            inst_name, bad_param = match.group(1), match.group(2)
            master = next((d["master"] for d in request.get("devices", []) if d.get("name") == inst_name), "")
            if master:
                cdf_hints.append(sd.cdf_parameter_hint(master, bad_param, profile=request.get("pdk_profile")))
        summary = f"Schematic {phase.replace('_', ' ')}: {diag_text[:400]}"
        if cdf_hints:
            summary += ". Hint: " + " ".join(cdf_hints)
        err_data = {"phase": phase, "draft_view": view}
        if cdf_hints:
            err_data["diagnostic_hints"] = cdf_hints
        return {"execution_status": "failed" if phase == "draft_rejected" else "unknown",
                "summary": summary,
                "errors": [diag_text[:500], *cdf_hints], "data": err_data}
    if len(checked) != 4 or checked[0] != "saved":
        return {"execution_status": "unknown", "summary": "Schematic write returned no verified save or draft rejection",
                "data": {"request_may_have_been_sent": True}}
    _, errors, warnings, saved = checked
    wrong = sd.mismatches(plan.expected, _skill_record(client, sd.verify_skill(lib, cell), remaining, directory, "verify"))
    data = {"check_errors": int(errors), "check_warnings": int(warnings), "saved": saved is True, "mismatches": wrong,
            "wires": len(plan.wires), "labels": len(plan.labels), "notes": plan.notes}
    diagnostic = sd.ground_reference_diagnostic(request)
    data.update(diagnostic)
    if "symbol" in request:
        directions = {p["name"]: p["direction"] for p in request["pins"]}
        symbol_saved, terms = _skill_record(client, sd.symbol_skill(lib, cell, request["symbol"], directions),
                                            remaining, directory, "symbol")
        data["symbol"] = {"saved": symbol_saved is True, "pins": int(terms), "shape": request["symbol"]["shape"]}
    if request.get("open_window") and not request.get("_instance"):
        if "symbol" in request:
            client.execute_skill(f'deOpen(list(nil \'libName {_quote(lib)} \'cellName {_quote(cell)} \'viewName "symbol") nil "r")',
                                 timeout=min(30, remaining()), retry_connect=False)
        client.execute_skill(f'deOpen(list(nil \'libName {_quote(lib)} \'cellName {_quote(cell)} \'viewName "schematic") '
                             'nil "r" "Schematics XL")', timeout=min(30, remaining()), retry_connect=False)
    ok = data["saved"] and not wrong and data["check_errors"] == 0 and data.get("symbol", {}).get("saved", True)
    return {"execution_status": "succeeded" if ok else "failed", "data": data,
            "summary": f"Drew {lib}/{cell}/schematic: {len(plan.instances)} devices, {len(plan.wires)} wires, "
                       f"{len(plan.labels)} net labels, {len(plan.pins)} pins; schCheck {errors} errors {warnings} warnings, "
                       f"saved {data['saved']}; connectivity " + ("matches the device list" if not wrong else
                       "DIFFERS: " + "; ".join(wrong[:8]))
                       + (f"; symbol {request['symbol']['shape']} saved with {data['symbol']['pins']} pins" if "symbol" in data else "")
                       + (". Notes: " + "; ".join(plan.notes) if plan.notes else "")
                       + (". The views were requested for display." if request.get("open_window") else ".")
                       + (" " + " ".join(diagnostic["warnings"]) if diagnostic["warnings"] else "")}


# Every window but the CIW: (windowNum appType lib cell view mode modified), and the open Maestro sessions.
WINDOWS_SKILL = ('list(car(errset(maeGetSessions())) mapcar(lambda((esW) let((esCv) esCv=esW~>cellView '
                 'list(esW~>windowNum hiGetAppType(esW) when(esCv esCv~>libName) when(esCv esCv~>cellName) '
                 'when(esCv esCv~>viewName) when(esCv esCv~>mode) when(esCv dbIsCellViewModified(esCv) t)))) '
                 'setof(esW hiGetWindowList() hiGetAppType(esW) != "Command Interpreter")))')
# Dialogs that closing windows opens and that the request itself decides: Save Changes per the unsaved
# policy, and the error notice Layout Explorer raises for a Layout XL window it had opened.
_CLOSE_ANSWERS = {"savechanges": {"discard": "No", "save": "Yes"}, "gevalidatewindow": {"discard": "Close", "save": "Close"}}


def _windows(client, remaining) -> tuple[list, list]:
    found = client.execute_skill(WINDOWS_SKILL, timeout=min(30, remaining()), retry_connect=False).model_dump(mode="json")
    record = _parse_output(found.get("output") or "") if classify_bridge(found) == "succeeded" else None
    if not isinstance(record, list) or len(record) != 2:
        raise RuntimeError("could not list the Virtuoso windows: " + str(found.get("errors") or found.get("output"))[:300])
    return record[0] or [], [[int(w[0]), *w[1:6], bool(w[6])] for w in record[1] or []]


def _close(client, request: dict, directory: Path, remaining) -> dict:
    """Close the design windows (all, or those of lib/cell), Maestro sessions and waveform windows; keep the CIW.

    Unsaved edits follow request["unsaved"]: refuse (report them, close nothing), save (dbSave first) or
    discard (answer Save Changes with No). Closing the schematic that runs Layout Explorer ends Animate.
    """
    from .. import virtuoso_dialog
    sessions, windows = _windows(client, remaining)
    scoped = "lib" in request or "cell" in request
    match = lambda w: w[2] is not None and all(request.get(k) in (None, w[i]) for k, i in (("lib", 2), ("cell", 3)))
    # Maestro windows close with their session; waveform and other tool windows only on a full close.
    targets = [w for w in windows if match(w) and w[4] != "maestro"] if scoped else [w for w in windows if w[4] != "maestro"]
    dirty = sorted({(w[2], w[3], w[4], w[5]) for w in targets if w[6]})
    data = {"windows_before": windows, "maestro_sessions": sessions, "unsaved": [list(d) for d in dirty]}
    _write(directory / "windows_before.json", data)
    if dirty and request["unsaved"] == "refuse":
        return {"execution_status": "not_run", "data": data,
                "summary": "Nothing closed: these cellviews have unsaved edits: " + ", ".join(f"{l}/{c}/{v} ({m})" for l, c, v, m in dirty)
                           + ". Call again with unsaved save to keep the edits or discard to drop them (e.g. constraints "
                           "Layout Explorer left in a schematic, or edits to a read-only view)."}
    if dirty and request["unsaved"] == "save":
        nums = " ".join(str(w[0]) for w in targets if w[6] and w[5] != "r")
        client.execute_skill(f'foreach(esN list({nums}) let((esCv) esCv=window(esN)~>cellView '
                             'when(esCv && dbIsCellViewModified(esCv) dbSave(esCv))))', timeout=min(60, remaining()), retry_connect=False)
    closed_sessions = []
    if not scoped:
        for session in sessions:
            q = _quote(session)
            client.execute_skill(f'errset(maeSaveSetup(?session {q})) errset(maeCloseSession(?session {q} ?forceClose t))',
                                 timeout=min(60, remaining()), retry_connect=False)
            closed_sessions.append(session)
    numbers = [w[0] for w in targets]
    if numbers:
        # Queued, so a Save Changes box does not hold this request; the loop below answers it.
        client.execute_skill("progn(" + " ".join(f'hiEnqueueCmd("when(member(window({n}) hiGetWindowList()) '
                                                 f'hiCloseWindow(window({n})))")' for n in numbers) + " t)",
                             timeout=min(30, remaining()), retry_connect=False)
    answered, left = [], numbers
    deadline = time.monotonic() + max(10, remaining() - 20)
    while time.monotonic() < deadline:
        time.sleep(2)
        found = _blocking_dialogs(client, directory, remaining)
        if found:
            for dialog in found["dialogs"]:
                answer = _CLOSE_ANSWERS.get(virtuoso_dialog.normalize(dialog.get("title", "")), {}).get(request["unsaved"])
                if answer is None or answer not in [b["label"] for b in dialog.get("buttons", [])]:
                    data.update(answered=answered, dialogs=found)
                    return {"execution_status": "unknown", "data": data,
                            "summary": "Closing windows stopped at a dialog it does not decide: " + _dialog_lines(found)
                                       + ". Answer it with virtuoso_dialog press, then call virtuoso_close again."}
                done = virtuoso_dialog.press(client, dialog["window"], answer, directory, remaining)
                answered.append({"dialog": dialog.get("title"), "text": dialog.get("text", "")[:200], "button": answer,
                                 "closed": done.get("closed")})
            continue
        _, now = _windows(client, remaining)
        left = [n for n in numbers if n in {w[0] for w in now}]
        if not left:
            break
    _, after = _windows(client, remaining)
    data.update(answered=answered, closed_sessions=closed_sessions, windows_after=after)
    _write(directory / "windows_after.json", data)
    status = "succeeded" if not left else "unknown"
    return {"execution_status": status, "data": data,
            "summary": f"Closed {len(numbers) - len(left)} of {len(numbers)} windows"
                       + (f" and Maestro sessions {closed_sessions}" if closed_sessions else "")
                       + ("; answered " + ", ".join(f"{a['dialog']}: {a['button']}" for a in answered) if answered else "")
                       + (f"; still open: windows {left}" if left else "")
                       + f". Open now: {len(after)} windows besides the CIW."}


def _capture(client, request: dict, directory: Path, remaining) -> dict:
    """Window drawing area or an existing host PNG, copied into the evidence directory."""
    image = directory / (request.get("name", "capture") + ".png")
    _write(directory / "progress.json", {"phase": "request_sending", "operation": "capture"})
    if "animate" in request:
        return _capture_animate(client, request, directory, remaining)
    status = None
    if request.get("assistant") in {"Layout Prototypes", "Layout Results", "Layout Explorer Constraints"}:
        status = _read_animate_status(client, request, directory, remaining)
        if failure := _animate_readiness(status):
            return failure
        request = {**request, "cellview": status["cellview"], "_animate_window": status["window"]}
    if "imagePath" in request:
        remote, source = request["imagePath"], {"imagePath": request["imagePath"]}
    else:
        remote = f"/tmp/edastack-capture-{directory.name}.png"
        if not request.get("assistant"):
            # A schematic or symbol in a small window comes out unreadable; enlarge it in its own request,
            # since a fit in the same request still uses the old size.
            client.execute_skill(enlarge_window_skill(request), timeout=min(30, remaining()), retry_connect=False)
            time.sleep(1.5)  # the window manager applies the new size asynchronously
        found = client.execute_skill(capture_window_skill(request, remote), timeout=remaining(), retry_connect=False).model_dump(mode="json")
        _write(directory / "window_result.json", found)
        try:
            record = _parse_output(found.get("output") or "") if classify_bridge(found) == "succeeded" else []
        except ValueError:
            record = []  # nil: no matching window
        if not (len(record) == 2 and str(record[0]).isdigit() and record[1] is True):
            if status is not None and classify_bridge(found) == "succeeded":
                return _animate_unavailable("assistant_unavailable", status)
            missing = ("No such assistant in that window" if request.get("assistant") else
                       "No open window shows that cellview" if "cellview" in request else "No such window")
            return {"execution_status": "failed", "summary": f"Virtuoso capture: {missing}",
                    "errors": found.get("errors") or [missing], "data": {"bridge_result": found}}
        source = {"window": int(record[0])}
    raw = client.download_file(remote, image, timeout=math.ceil(remaining())).model_dump(mode="json")
    _write(directory / "bridge_result.json", raw)
    _write(directory / "progress.json", {"phase": "request_returned", "operation": "capture"})
    if classify_bridge(raw) != "succeeded" or not image.is_file() or image.read_bytes()[:8] != b"\x89PNG\r\n\x1a\n":
        return {"execution_status": "failed", "summary": "Virtuoso capture: no PNG was produced",
                "errors": raw.get("errors") or ["No PNG was produced"], "data": {"bridge_result": raw, **source}}
    return {"execution_status": "succeeded",
            "summary": f"Virtuoso capture saved {image}. To let the user choose by picture, write it as a Markdown image "
                       f"![label]({image}) in a message before (not in the same step as) ask_user_question; also present it",
            "data": {"image_path": str(image), "bytes": image.stat().st_size, **source}}


@contextmanager
def _gui_lock(path: Path, timeout: float, cancelled):
    """Acquire the cross-process lane once, before launching any worker or receipt probe."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as stream:
        deadline = time.monotonic() + timeout
        while True:
            if cancelled():
                raise InterruptedError("Cancelled while waiting for local GUI lock; no request sent")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("GUI lock is held by another adapter request; no request sent")
            try:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(min(0.05, remaining))
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def _launch(request: dict, directory: Path, ctx: ToolContext) -> dict:
    from ..managed_bootstrap import worker_environment

    python = (
        ctx.settings.resolved_bridge_python()
        if hasattr(ctx.settings, "resolved_bridge_python")
        else Path(getattr(ctx.settings, "bridge_python", None) or sys.executable)
    )
    source = (
        ctx.settings.resolved_bridge_src()
        if hasattr(ctx.settings, "resolved_bridge_src")
        else (Path(ctx.settings.bridge_src) if getattr(ctx.settings, "bridge_src", None) else None)
    )
    if source is None or not python.is_file() or not Path(source).is_dir():
        return {"execution_status": "not_run", "summary": "Configured external Virtuoso bridge runtime is unavailable"}
    cwd = getattr(ctx.settings, "managed_bridge_dir", None) or getattr(ctx.settings, "bridge_root", None) or Path(source).parent
    env = worker_environment(ctx.settings)
    env["PYTHONPATH"] = os.pathsep.join([str(Path(__file__).resolve().parents[2]), str(source)])
    venv_dir = python.parent.parent
    if (venv_dir / "pyvenv.cfg").is_file():
        env["VIRTUAL_ENV"] = str(venv_dir)
    deadline = time.monotonic() + request["timeout_seconds"] + 10
    with ExitStack() as resources:
        stdout = resources.enter_context((directory / "worker.stdout.log").open("wb"))
        stderr = resources.enter_context((directory / "worker.stderr.log").open("wb"))
        fds = ()
        if request.get("_request_journal"):
            path = Path(request["_request_journal"])
            fds = (resources.enter_context(_journal_lock(path.with_name("request_observer"))),)
            if path.with_name(_REQUEST_SUBMISSION_FENCE).is_file():
                return {"execution_status": "not_run", "summary": "Reconciliation cancelled this Virtuoso request before launch",
                        "data": {"request_sent": False}}
        if ctx.cancelled():
            return {"execution_status": "not_run", "summary": "Cancelled before local observer launch; no request sent",
                    "data": {"request_sent": False}}
        process = subprocess.Popen([str(python), "-m", "edastack.virtuoso_adapter", "--worker", str(directory)],
                                   cwd=cwd, env=env, stdout=stdout, stderr=stderr, pass_fds=fds)
        while process.poll() is None:
            reason = "Local wait cancelled" if ctx.cancelled() else ("Local wait timed out" if time.monotonic() >= deadline else None)
            if reason:
                if request["operation"] == "managed_describe" and request.get("start_token"):
                    _write(directory / "startup-abandoned.json", {"reason": reason})
                    Thread(target=process.wait, daemon=True).start()
                    return {"execution_status": "unknown", "summary": reason + "; the original managed startup must settle"}
                process.terminate()  # only the local Python observer; never a remote kill
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=2)
                result = {"execution_status": "unknown", "summary": reason + "; remote execution was not cancelled or proven stopped",
                          "data": {"remote_cancel_acknowledged": False, "local_worker_stopped": True}}
                raw_path = directory / "bridge_result.json"
                if raw_path.is_file():
                    result["data"]["bridge_result"] = json.loads(raw_path.read_text())
                return result
            time.sleep(0.05)
    response = directory / "worker_result.json"
    if not response.is_file():
        return {"execution_status": "unknown", "summary": "Worker ended without a durable result; remote execution is unknown",
                "data": {"worker_returncode": process.returncode, "remote_cancel_acknowledged": False}}
    return json.loads(response.read_text())


def _side_launch(request: dict, directory: Path, ctx: ToolContext) -> dict:
    """A follow-up worker (receipt or dialog read) with its own evidence directory."""
    if request.get("managed_profile") and getattr(ctx.settings, "managed_bridge_dir", None) is not None:
        from ..managed_bootstrap import service_identity

        request = {**request, "workspace_owner": service_identity(ctx.settings)}
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    _write(directory / "request.json", request)
    return _launch(request, directory, ctx)


def _mcp_receipt_path(ctx, job_id):
    return ctx.settings.data_dir / "virtuoso-mcp-receipts" / (identifier(job_id) + ".json")


def _mcp_observer_path(state_dir, submission):
    return _mcp_snapshot_path(state_dir, submission).with_suffix(".observer")


def _clear_mcp_snapshot(state_dir, submission):
    snapshot = _mcp_snapshot_path(state_dir, submission)
    snapshot.unlink(missing_ok=True)
    snapshot.with_name(snapshot.name + ".lock").unlink(missing_ok=True)
    path = _mcp_observer_path(state_dir, submission)
    path.with_name(path.name + ".lock").unlink(missing_ok=True)


def _seal_mcp_resolution(pending, evidence, directory, ctx):
    archive = _mcp_receipt_path(ctx, evidence["job_id"])
    archive.parent.mkdir(mode=0o700, exist_ok=True)
    if not archive.is_file():
        _write(archive, evidence, durable=True)
    if directory is not None:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        _write(directory / "resolved_pending.json", evidence, durable=True)
    pending.unlink()
    _clear_mcp_snapshot(ctx.settings.data_dir, evidence["mcp_submission"])


def _attached_request_receipt(previous, handle, directory, ctx):
    request = _validate("receipt", {"request_handle": handle, "profile": previous.get("profile")})
    if endpoint := previous.get("endpoint"):
        request["_mcp_endpoint"] = endpoint
    return _side_launch(request, directory, ctx).get("data", {}).get("bridge_result", {})


def _reconcile_mcp_maestro(pending, previous, directory, ctx):
    maestro = previous["maestro"]
    if (handle := maestro.get("start_handle")) and not maestro.get("history"):
        raw = _attached_request_receipt(previous, handle, directory / "start-receipt", ctx)
        metadata = raw.get("metadata", {})
        if metadata.get("request_handle") == handle:
            if metadata.get("request_sent") is False:
                return {**previous, "state": "completed", "execution_status": "not_run", "start_receipt": metadata}
            if metadata.get("request_state") == "completed" and classify_bridge(raw) == "succeeded":
                history = (raw.get("output") or "").strip().strip('"')
                if re.fullmatch(r"[A-Za-z0-9_.-]{1,200}", history) and history != "nil":
                    maestro = {**maestro, "history": history}
                    previous = {**previous, "maestro": maestro}
                    _write(pending, previous, durable=True)
    observed = _side_launch({"operation": "mcp_maestro_completion", "maestro": maestro,
                             "profile": previous.get("profile"), "_mcp_endpoint": previous.get("endpoint"),
                             "timeout_seconds": 10}, directory, ctx)
    proof = observed.get("data", {})
    if (observed.get("execution_status") == "succeeded" and proof.get("state") == "completed"
            and proof.get("maestro") == maestro):
        return {**previous, "state": "completed", "completion": proof}
    return None


def _resolve_pending(pending: Path, directory: Path, ctx: ToolContext) -> None:
    """Clear the attached fence only after reconciliation of the original request."""
    previous = json.loads(pending.read_text())
    if previous.get("mcp_submission"):
        if previous.get("state") in {"unknown", "reconcile_required"}:
            snapshot_path = _mcp_snapshot_path(ctx.settings.data_dir, previous["mcp_submission"])
            if snapshot_path.is_file():
                try:
                    with (_journal_lock(_mcp_observer_path(ctx.settings.data_dir, previous["mcp_submission"]), blocking=False),
                          _journal_lock(snapshot_path, blocking=False)):
                        current = json.loads(pending.read_text())
                        if current.get("mcp_submission") != previous["mcp_submission"]:
                            return
                        snapshot = _read_mcp_snapshot(ctx.settings.data_dir, current["mcp_submission"])
                        previous = current
                        bridge = _mcp_bridge_evidence({"_meta": {_MCP_BRIDGE_EVIDENCE: snapshot}})
                        if current.get("tool") not in BRIDGE_RUNS_MAESTRO and (endpoint := bridge.get("endpoint")):
                            peer = {key: endpoint.get(key) for key in ("daemon_instance", "virtuoso_pid")}
                            previous = {**current, "endpoint": endpoint, "profile": endpoint["profile"]}
                            handle = _mcp_handle(snapshot.get("request_handle"))
                            if handle and all(handle[key] == value for key, value in peer.items()):
                                previous["request_handle"] = handle
                            origin = snapshot.get("original_process")
                            owner = {**peer, "profile": endpoint["profile"], "host": endpoint["daemon_host"],
                                     "local": endpoint["local"]}
                            if (isinstance(origin, dict) and all(peer.values()) and
                                    all(origin.get(key) == value for key, value in owner.items())):
                                previous["original_process"] = origin
                            _write(pending, previous, durable=True)
                        if current.get("state") == "completed":
                            snapshot_path.unlink(missing_ok=True)
                        elif reply := snapshot.get("reply"):
                            result = Observation(execution_status="failed" if reply["isError"] else "succeeded",
                                                 summary="Original bridge reply recorded", data={"mcp_reply_evidence": reply})
                            previous = _mcp_completion_record(previous, result)
                            _write(pending, previous, durable=True)
                            snapshot_path.unlink(missing_ok=True)
                        elif current.get("tool") in BRIDGE_RUNS_MAESTRO and not current.get("maestro"):
                            if "maestro" in bridge and "endpoint" in bridge:
                                previous = {**current, **bridge, "profile": bridge["endpoint"]["profile"]}
                                _write(pending, previous, durable=True)
                except BlockingIOError:
                    return
        if previous.get("state") == "completed":
            _seal_mcp_resolution(pending, previous, directory, ctx)
            return
        if previous.get("maestro"):
            evidence = _reconcile_mcp_maestro(pending, previous, directory, ctx)
            if evidence:
                _seal_mcp_resolution(pending, evidence, directory, ctx)
            return
    if previous.get("journal") and not previous.get("request_handle"):
        path = Path(previous["journal"])
        receipt = reconcile_virtuoso_requests(ctx, {"id": previous["job_id"], "run_id": previous["run_id"]},
                                             path.parent, attached_lane_held=True)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        _write(directory / "request_reconciliation.json", receipt)
        if receipt is not None and receipt["termination_verified"]:
            pending.unlink()
        return
    if handle := previous.get("request_handle"):
        metadata = _attached_request_receipt(previous, handle, directory, ctx).get("metadata", {})
        state = metadata.get("request_state")
        _write(directory / "receipt_state.json", {"request_state": state})
        if previous.get("mcp_submission") and metadata.get("request_handle") == handle and (
                state == "completed" or metadata.get("request_sent") is False):
            evidence = {**previous, "state": "completed", "receipt": metadata}
            if metadata.get("request_sent") is False:
                evidence["execution_status"] = "not_run"
            _seal_mcp_resolution(pending, evidence, directory, ctx)
            return
        if not previous.get("mcp_submission") and state == "completed" and pending.exists():
            _write(directory / "resolved_pending.json", previous)
            pending.unlink()
            return
    origin = previous.get("original_process")
    endpoint = previous.get("endpoint") or {}
    if (previous.get("mcp_submission") and origin
            and all(origin[key] == endpoint.get(key) for key in ("daemon_instance", "virtuoso_pid"))):
        result = _side_launch({"operation": "request_process_probe", "profile": origin["profile"],
                               "original": origin, "timeout_seconds": 12}, directory / "process", ctx)
        proof = result.get("data", {}).get("processes")
        if _request_termination(origin, proof):
            _seal_mcp_resolution(pending, {**previous, "state": "completed", "execution_status": "failed",
                                          "generation_replaced": True, "processes": proof}, directory, ctx)


def reconcile_attached_mcp(ctx, job):
    original = ((job.get("observation") or {}).get("data") or {}).get("pending_evidence") or {}
    owner = job["id"], job["run_id"]
    submission = (original.get("mcp_submission")
                  if (original.get("job_id"), original.get("run_id")) == owner else None)
    unknown = {"state": "unknown", "termination_verified": False}
    if job["status"] in {"queued", "running", "cancel_requested"}:
        return unknown if submission else None
    archive = _mcp_receipt_path(ctx, job["id"])
    if not archive.is_file():
        pending = ctx.settings.data_dir / "virtuoso.pending.json"
        try:
            owner_record = json.loads(pending.read_text())
        except FileNotFoundError:
            owner_record = {}
        belongs_to_job = (owner_record.get("mcp_submission")
                          and (owner_record.get("job_id"), owner_record.get("run_id")) == owner)
        if not belongs_to_job and not archive.is_file():
            return unknown if submission else None
        if belongs_to_job:
            try:
                with _gui_lock(ctx.settings.data_dir / "virtuoso.gui.lock", 1, ctx.cancelled):
                    current = json.loads(pending.read_text()) if pending.is_file() else {}
                    current_submission = current.get("mcp_submission")
                    if (current_submission and (submission is None or current_submission == submission)
                            and (current.get("job_id"), current.get("run_id")) == owner):
                        _resolve_pending(pending, ctx.work_dir / ("mcp-reconcile-" + uuid.uuid4().hex[:8]), ctx)
            except (InterruptedError, TimeoutError):
                return unknown
    if not archive.is_file():
        return unknown
    evidence = json.loads(archive.read_text())
    saved = evidence.get("mcp_submission")
    if (not saved or (submission is not None and submission != saved)
            or (evidence.get("job_id"), evidence.get("run_id")) != owner or evidence.get("state") != "completed"):
        return unknown
    if evidence.get("generation_replaced") is True:
        return {"state": "failed", "termination_verified": True, "generation_replaced": True,
                "reason": "virtuoso_instance_replaced_or_exited", "mcp_submission": saved, "evidence": evidence}
    state = "not_run" if evidence.get("execution_status") == "not_run" else "completed"
    return {"state": state, "termination_verified": True, "reason": "original_attached_mcp_receipt",
            "mcp_submission": saved, "evidence": evidence}


def _matches_attached_history(pending, request, directory, ctx):
    if request["operation"] != "maestro" or request["action"] != "results":
        return False
    pointer = json.loads(pending.read_text())
    if not pointer.get("journal"):
        return False
    path = Path(pointer["journal"])
    journal = json.loads(path.read_text())
    target = journal["target"]
    if (journal["operation"] != "maestro" or journal["action"] != "run"
            or any(request[key] != target[key] for key in ("lib", "cell"))
            or request.get("profile") != journal["profile"]):
        return False
    evidence = path.parent / journal["evidence_dir"]
    started = evidence / "maestro-started.json"
    want = {"history": request["history"], "marker": request.get("marker")}
    start = evidence / "maestro_start.json"
    if not start.is_file():
        return False
    original = json.loads(start.read_text())["data"]
    if original["marker"] != want["marker"]:
        return False
    handle = original["request_handle"]
    if started.is_file():
        return handle if json.loads(started.read_text()) == want else False
    response = _side_launch({"operation": "receipt", "request_handle": handle, "profile": request.get("profile"),
                             "timeout_seconds": 10}, directory / "maestro-start-reconcile", ctx)
    raw = response.get("data", {}).get("bridge_result", {})
    metadata = raw.get("metadata", {})
    if (metadata.get("request_handle") == handle and metadata.get("request_state") == "completed"
            and classify_bridge(raw) == "succeeded"):
        try:
            if _parse_output(raw.get("output") or "") == [want["history"]]:
                return handle
        except ValueError:
            pass
    return False


def _retain_attached_fence(request, result, pending, directory, ctx):
    """Expose the active handle and preserve the lane fence across a lost observer."""
    path = Path(request["_request_journal"])
    journal = json.loads(path.read_text())
    entries = journal["requests"]
    data = result.setdefault("data", {})
    raw = data.get("bridge_result", {})
    metadata = raw.get("metadata", {})
    if entries:
        entry = entries[-1]
        data["request_handle"] = entry["handle"]
        if entry["state"] in {"sending", "unknown"}:
            result["execution_status"] = "unknown"
            result["verification_status"] = "not_evaluated"
            diagnostic = entry.get("receipt", {}).get("dialog_guard")
            if diagnostic:
                data["dialog_guard"] = diagnostic
                if diagnostic["status"] == "blocked":
                    data["waiting_for_user"] = True
        if result["execution_status"] == "unknown":
            return
    elif result["execution_status"] == "unknown" and metadata.get("request_handle"):
        # Compatibility for existing observers that reported a handle only in the response.
        _write(pending, {**json.loads(pending.read_text()), "request_handle": metadata["request_handle"]}, durable=True)
        seen = _side_launch(_validate("dialog", {"profile": request.get("profile")}), directory / "dialogs", ctx)
        if seen.get("data", {}).get("dialogs"):
            data["dialogs"] = seen["data"]["dialogs"]
            result["summary"] += ". A Virtuoso dialog is open " + _dialog_lines(data) + ". Check its text before using virtuoso_dialog press."
        return
    elif result["execution_status"] == "unknown":
        result["execution_status"] = "not_run"
        data.update(request_sent=False, request_may_have_been_sent=False)
        result["summary"] = "The local observer stopped before submitting a Virtuoso request"
    pending.unlink()


# virtuoso-bridge MCP tools that never use the CIW: they skip the CIW gate.
BRIDGE_CIW_FREE = {"status", "search_docs", "lookup_skill", "describe_skill", "check_netlist",
                   "simulate", "simulate_many"}
# Bridge tools that start a Maestro run: same unsaved/stale-view precondition as maeRunSimulation in SKILL.
BRIDGE_RUNS_MAESTRO = {"run_test"}
DIALOG_POLL_SECONDS = 30


def _mcp_completion_record(submission, result):
    """An MCP reply or local timeout can precede the native operation's end."""
    raw = result.data.get("mcp_reply_evidence") or result.data.get("mcp_result", {})
    payload = _mcp_payload(raw) or {}
    metadata, native_unknown = _mcp_request_evidence(payload)
    bridge = _mcp_bridge_evidence(raw)
    if endpoint := bridge.get("endpoint"):
        submission = {**submission, "endpoint": endpoint, "profile": endpoint["profile"]}
    if bridge.get("request_sent") is False:
        return {**submission, "state": "completed", "execution_status": "not_run"}
    unresolved = result.data.get("remote_completion_unknown", result.execution_status == "unknown") or native_unknown
    original_start = bridge.get("maestro") or {}
    simulation_completed = _mcp_maestro_history_completed(payload, bridge)
    # A native start receipt can settle while the Maestro history is still running.
    maestro_background = (submission["tool"] in BRIDGE_RUNS_MAESTRO and result.execution_status != "succeeded"
                          and not simulation_completed
                          and (metadata.get("phase") == "completion_wait"
                               or (metadata.get("maestro_phase") == "simulation_start"
                                   and metadata.get("simulation_start_sent") is not False)
                               or (unresolved and original_start)))
    if not maestro_background and raw.get("isError") is True and metadata.get("request_sent") is False:
        return {**submission, "state": "completed", "execution_status": "failed" if simulation_completed else "not_run"}
    unresolved = unresolved or maestro_background
    record = {**submission, "state": "unknown" if unresolved else "completed",
              "execution_status": result.execution_status}
    if unresolved:
        if maestro_background:
            identity = {key: metadata.get(key) or original_start.get(key) for key in ("session", "completion_marker")}
            if (all(isinstance(value, str) and 0 < len(value) <= 200 and value.isprintable()
                    for value in identity.values()) and _MCP_MAESTRO_MARKER.fullmatch(identity["completion_marker"])):
                history = metadata.get("history")
                if isinstance(history, str) and 0 < len(history) <= 200 and history.isprintable():
                    identity["history"] = history
                if metadata.get("maestro_phase") == "simulation_start" and metadata.get("request_handle"):
                    identity["start_handle"] = metadata["request_handle"]
                elif handle := original_start.get("start_handle"):
                    identity["start_handle"] = handle
                record["maestro"] = identity
        elif handle := metadata.get("request_handle"):
            record["request_handle"] = handle
    elif submission["tool"] in BRIDGE_RUNS_MAESTRO:
        identity = {key: payload.get(key) for key in ("session", "history")}
        if all(isinstance(value, str) and 0 < len(value) <= 200 and value.isprintable() for value in identity.values()):
            record["maestro"] = identity
    return record


def _record_detached_mcp_completion(pending, submission, future):
    """Publish the original completion for the next lane holder to reconcile."""
    record = ({**submission, "state": "unknown"} if future.cancelled() or future.exception() is not None
              else _mcp_completion_record(submission, future.result()))
    # A detached call is the sole writer of this marker until it publishes a terminal result or handle.
    _write(pending, record, durable=True)


def _read_mcp_snapshot(state_dir, submission):
    try:
        return json.loads(_mcp_snapshot_path(state_dir, submission).read_text())
    except FileNotFoundError:
        return {}


def _call_watching_dialogs(call, args, directory: Path, ctx: ToolContext, pending: Path, name: str, packaged_bridge):
    """Fence the CIW before dispatch, including when the dialog watcher returns early."""
    from concurrent.futures import ThreadPoolExecutor, wait

    submission = {"mcp_submission": uuid.uuid4().hex, "tool": name, "state": "reconcile_required",
                  "evidence_dir": str(directory),
                  "job_id": ctx.job_id, "run_id": ctx.run_id}
    submission_id = submission["mcp_submission"]

    def invoke():
        token = _mcp_submission.set(submission_id)
        try:
            return call(args)
        finally:
            _mcp_submission.reset(token)

    observer_path = _mcp_observer_path(ctx.settings.data_dir, submission_id)
    observer_path.parent.mkdir(mode=0o700, exist_ok=True)
    observer = ExitStack()
    future = None
    foreground = False
    data = {"reconcile_required": True, "pending_evidence": submission}
    try:
        observer.enter_context(_journal_lock(observer_path))
        _write(pending, submission, durable=True)
        pool = ThreadPoolExecutor(max_workers=1)
        try:
            future = pool.submit(invoke)
        except RuntimeError as exc:
            pending.unlink()
            _clear_mcp_snapshot(ctx.settings.data_dir, submission_id)
            return Observation(execution_status="not_run", summary="Could not start the MCP call",
                               errors=[str(exc)], data={"request_sent": False}, evidence_level="administrative")
        finally:
            pool.shutdown(wait=False)
        polls = 0
        # The native waveform read holds the lane through its reply without inspecting the GUI.
        poll_interval = None if name == "read_waveform" else DIALOG_POLL_SECONDS
        while not wait((future,), timeout=poll_interval).done:
            endpoint = None
            if packaged_bridge:
                endpoint = _read_mcp_snapshot(ctx.settings.data_dir, submission_id).get("endpoint")
                if endpoint is None:
                    continue
            polls += 1
            try:
                probe = _validate("dialog", {"profile": endpoint["profile"]} if endpoint else {})
                if endpoint:
                    probe["_mcp_endpoint"] = endpoint
                seen = _side_launch(probe, directory / f"dialogs-{polls}", ctx)
            except (InterruptedError, TimeoutError) as exc:
                return Observation(execution_status="unknown", summary=str(exc), errors=[str(exc)],
                                   data=data, evidence_level="administrative")
            if seen.get("data", {}).get("dialogs") and not future.done():
                return Observation(
                    execution_status="unknown", evidence_level="administrative", data={**data, "dialogs": seen["data"]["dialogs"]},
                    summary=f"{name} is waiting on a dialog: " + _dialog_lines(seen["data"]) + ". Answer it with "
                            "virtuoso_dialog press; the request then continues by itself. Read its outcome "
                            "afterwards (e.g. test_results); do not resend it.")
        foreground = True
        try:
            result = future.result()
        except Exception as exc:
            if packaged_bridge:
                return Observation(execution_status="unknown", summary="MCP reply unavailable. Reconcile the original request.",
                                   data=data, errors=[str(exc)], evidence_level="administrative")
            pending.unlink()
            _clear_mcp_snapshot(ctx.settings.data_dir, submission_id)
            raise
        record = _mcp_completion_record(submission, result)
        if record["state"] == "completed":
            _seal_mcp_resolution(pending, record, None, ctx)
            return result
        _write(pending, record, durable=True)
        return result.model_copy(update={"execution_status": "unknown", "verification_status": "not_evaluated",
                                         "data": {**result.data, **data, "pending_evidence": record}})
    finally:
        if future is not None and not foreground:
            def settled(completed):
                try:
                    _record_detached_mcp_completion(pending, submission, completed)
                finally:
                    observer.close()
            future.add_done_callback(settled)
        else:
            observer.close()


def bridge_mcp_call(ctx: ToolContext, name: str, args: dict, call, *, managed_call=None, local_waveform=None,
                    packaged_bridge=False) -> Observation:
    """Run a virtuoso-bridge MCP tool under the same CIW rules as the adapter's own tools.

    One request at a time on the CIW (GUI lock), none while an earlier request is
    unresolved, and evaluate gets the interactive-call refusal and the precondition
    wrappers. A result that may have been held by a dialog names that dialog.
    """
    if name in BRIDGE_CIW_FREE:
        return call(args)
    # The server can classify and parse a local file without accidentally falling back to SKILL.
    # Reenter under the lane gate only after an explicit response that native work never ran.
    if name == "read_waveform" and "path" in args and "maestro" not in args and local_waveform is not None:
        result = local_waveform(args)
        response = result.data.get("mcp_result", {})
        if not (response.get("isError") is True and
                response.get("structuredContent") == {"reason": "native_waveform_required"}):
            return result
    if _managed_profile(ctx, None)[1] is not None:
        if name not in _MANAGED_MCP_TOOLS or managed_call is None:
            return Observation(execution_status="not_run", summary="Tool is unavailable in managed headless mode",
                               evidence_level="administrative", data={"reason": "gui_or_unbound_operation"})
        return _managed_call(ctx, {"operation": name, "timeout_seconds": 120},
                             lambda binding: managed_call(args, binding))
    if name == "evaluate":
        reason = interactive_call(args["expr"])
        if reason:
            return Observation(execution_status="not_run", summary="Not sent: " + reason, errors=[reason],
                               evidence_level="administrative")
        expr = unsaved_windows_kept(args["expr"], saved_views_first(args["expr"], args["expr"]))
        args = {**args, "expr": expr}
    directory = ctx.work_dir / ("bridge-" + name + "-" + uuid.uuid4().hex[:8])
    directory.mkdir(parents=True, mode=0o700)
    pending = ctx.settings.data_dir / "virtuoso.pending.json"
    dispatched = False
    try:
        with _gui_lock(ctx.settings.data_dir / "virtuoso.gui.lock", 600, ctx.cancelled):
            if pending.exists():
                _resolve_pending(pending, directory / "pending_receipt", ctx)
            if pending.exists():
                return Observation(execution_status="not_run", evidence_level="administrative",
                                   summary="The earlier Virtuoso request requires reconciliation. Check its job or run "
                                           "virtuoso_dialog inspect.",
                                   data={"request_sent": False, "reconcile_required": True,
                                         "pending_evidence": json.loads(pending.read_text())})
            if name in BRIDGE_RUNS_MAESTRO and not packaged_bridge:
                check = _side_launch(_validate("interpret", {"code": saved_views_first("maeRunSimulation(", 'list("ok")')}),
                                     directory / "precheck", ctx)
                output = str(check.get("data", {}).get("bridge_result", {}).get("output", ""))
                if "precondition_failed" in output:
                    return Observation(execution_status="not_run", evidence_level="administrative",
                                       summary="Not run: " + output.split("precondition_failed", 1)[1].strip(' "()'),
                                       data={"precheck": output[:2000]})
            dispatched = True
            result = _call_watching_dialogs(call, args, directory, ctx, pending, name, packaged_bridge)
            if name == "read_waveform" or result.data.get("pending_evidence", {}).get("state") == "reconcile_required":
                return result
            if name == "evaluate" and result.execution_status == "failed":
                hint = skill_hint([json.dumps(result.data.get("mcp_result", {})), *result.errors])
                if hint:
                    result = result.model_copy(update={"summary": result.summary + ". Hint: " + hint})
            if result.execution_status in ("unknown", "failed") and re.search(r"timeout|timed out|unknown|dialog",
                                                                                result.summary + " ".join(result.errors), re.I):
                endpoint = _mcp_bridge_evidence(result.data.get("mcp_result") or result.data.get("mcp_reply_evidence", {})).get("endpoint")
                if packaged_bridge and endpoint is None:
                    return result
                try:
                    probe = _validate("dialog", {"profile": endpoint["profile"]} if endpoint else {})
                    if endpoint:
                        probe["_mcp_endpoint"] = endpoint
                    seen = _side_launch(probe, directory / "dialogs", ctx)
                except (InterruptedError, TimeoutError):
                    return result
                if seen.get("data", {}).get("dialogs"):
                    result = result.model_copy(update={
                        "summary": result.summary + ". A dialog holds the CIW: " + _dialog_lines(seen["data"])
                                   + ". Answer it with virtuoso_dialog press; do not resend this request.",
                        "data": {**result.data, "dialogs": seen["data"]["dialogs"]}})
            return result
    except (InterruptedError, TimeoutError) as exc:
        return Observation(execution_status="unknown" if dispatched else "not_run", summary=str(exc),
                           errors=[str(exc)], evidence_level="administrative")


def bridge_mcp_config(settings) -> dict | None:
    """The optional external virtuoso-bridge MCP server, behind the CIW gate."""
    from ..managed_bootstrap import bridge_environment

    server = (
        settings.resolved_bridge_mcp_server()
        if hasattr(settings, "resolved_bridge_mcp_server")
        else (Path(settings.bridge_mcp_server) if getattr(settings, "bridge_mcp_server", None) else None)
    )
    source = (
        settings.resolved_bridge_src()
        if hasattr(settings, "resolved_bridge_src")
        else (Path(settings.bridge_src) if getattr(settings, "bridge_src", None) else None)
    )
    python = (
        settings.resolved_bridge_python()
        if hasattr(settings, "resolved_bridge_python")
        else Path(getattr(settings, "bridge_python", None) or sys.executable)
    )
    if not (
        getattr(settings, "virtuoso_bridge_mcp", True)
        and server is not None
        and Path(server).is_file()
        and python.is_file()
    ):
        return None
    cwd = getattr(settings, "managed_bridge_dir", None) or getattr(settings, "bridge_root", None) or Path(server).parent
    env = {
        **({"PYTHONPATH": str(source)} if source is not None and Path(source).is_dir() else {}),
        "VB_SSH_CMD": "/usr/bin/ssh",
        "VB_SCP_CMD": "/usr/bin/scp",
        "VB_SSH_BACKEND": "openssh",
        **bridge_environment(settings),
    }
    if state_dir := getattr(settings, "data_dir", None):
        env[_MCP_STATE_ENV] = str(state_dir)
    env[_MCP_PREFLIGHT_ENV] = saved_views_first("maeRunSimulation(", 'list("ok")')
    if profile := getattr(settings, "virtuoso_bridge_profile", None):
        env["VB_PROFILE"] = profile
    # Startup would add a second bridge owner. The PDK tools read this host.
    denied = ["startup", "list_pdk", "search_pdk", "describe_pdk"]
    if getattr(settings, "strict_managed_profile", False) and getattr(settings, "virtuoso_managed_profiles", {}):
        env.update({"VB_ALLOW_UNAUTHENTICATED_DAEMON": "0", f"VB_VIRTUOSO_MODE_{profile}": "headless",
                    f"VB_VIRTUOSO_LIFECYCLE_{profile}": "managed"})
        denied.append("status")
    command = [str(python), str(Path(__file__).resolve().parents[1] / "virtuoso_adapter.py"), "--mcp-server", str(server)]
    return {"id": "vb", "transport": "stdio", "command": command, "cwd": str(cwd),
            "env_allowlist": ["PATH", "LANG", "LC_ALL", "HOME", "USER", "SSH_AUTH_SOCK"],
            "env": env,
            "denied_tools": denied,
            "virtuoso_gate": True, "connect_timeout_seconds": 60, "call_timeout_seconds": 3600}


def _prior_job_lineage(job_id: str, ctx: ToolContext) -> dict:
    try:
        prior = State(ctx.settings.data_dir).job(job_id)
    except KeyError as exc:
        raise ValueError(f"Prior job {job_id!r} was not found") from exc
    observation = prior["observation"] or {}
    if prior["status"] == "interrupted" or observation.get("execution_status") == "unknown":
        raise ValueError(f"Prior job {job_id!r} has an unresolved outcome. Reconcile via job_reconcile or "
                         "maestro_receipt before continuing, then reference the confirmed receipt job.")
    return {"prior_job_id": prior["id"], "prior_tool": prior["tool"], "prior_status": prior["status"],
            "prior_execution_status": observation.get("execution_status"),
            "prior_verification_status": observation.get("verification_status")}


