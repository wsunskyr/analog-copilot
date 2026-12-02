"""Thin, read-only probe for external Cadence design-management tools.

Analog Copilot delegates design version control to external systems (Cliosoft
SOS, external OA_git / ``oagit``, or an external Git repository).  This module
only inspects executables, environment variables, ``.cdsinit`` hooks, and
workspace markers without mutating any design files.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import shutil
import uuid
from typing import Any, Iterable, Mapping, Sequence

from .state_card import canonical


SCHEMA_VERSION = 1
_VALID_BACKENDS = {"", "cliosoft_sos", "oagit", "external_git", "none"}


def _sha256(value: Any) -> str:
    payload = value if isinstance(value, bytes) else canonical(value).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class ActionRequired(dict):
    """Dictionary-shaped non-blocking confirmation payload."""

    def __init__(self, *, kind: str, title: str, summary: str, context_snapshot: Mapping[str, Any],
                 resume_tool: str, resume_args_template: Mapping[str, Any] | None = None,
                 options: Sequence[Mapping[str, Any]] = (), drift_detected: bool = False) -> None:
        prompt_id = "prm_" + uuid.uuid4().hex[:24]
        snapshot = dict(context_snapshot)
        snapshot_sha256 = _sha256(snapshot)
        normalized_options = [dict(option) for option in options]
        if not normalized_options or any(not item.get("id") or not item.get("label") for item in normalized_options):
            raise ValueError("ActionRequired options must be a non-empty list with id and label")
        template = dict(resume_args_template or {})
        template["prompt_id"] = prompt_id
        template.setdefault("decision", "<option_id>")
        template["context_snapshot_sha256"] = snapshot_sha256
        action = {
            "schema_version": SCHEMA_VERSION, "prompt_id": prompt_id, "kind": kind,
            "title": title, "summary": summary, "options": normalized_options,
            "context_snapshot": snapshot, "context_snapshot_sha256": snapshot_sha256,
            "resume_tool": resume_tool, "resume_args_template": template,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        if drift_detected:
            action["drift_detected"] = True
        super().__init__({"status": "action_required", "action_required": action})

    @property
    def action_required(self) -> dict:
        return self["action_required"]


class DesignDMProbe(dict):
    """Mapping probe result with attribute access for lightweight hosts."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc


def _normalise_workspace(workspace: str | os.PathLike[str] | None) -> Path:
    path = Path(workspace or Path.cwd()).expanduser()
    if path.exists() and path.is_file():
        raise ValueError("Design workspace must be a directory")
    return path.resolve()


def _ancestor_dirs(workspaces: Iterable[Path]) -> list[Path]:
    ordered: list[Path] = []
    for base in workspaces:
        for candidate in (base, *base.parents):
            if candidate not in ordered:
                ordered.append(candidate)
    return ordered


def _resolve_executable(names: Sequence[str], *, explicit: str | os.PathLike[str] | None = None,
                        env: Mapping[str, str] | None = None, tool_paths: Mapping[str, str] | None = None,
                        env_homes: Sequence[str] = ()) -> tuple[str | None, list[str]]:
    """Resolve a local executable without invoking it."""
    environment = os.environ if env is None else env
    path_env = environment.get("PATH", "")
    candidates: list[str] = [str(explicit)] if explicit else []
    if tool_paths:
        candidates.extend(str(tool_paths[key]) for key in names if tool_paths.get(key))
    for name in names:
        if found := shutil.which(name, path=path_env):
            candidates.append(found)
    for variable in env_homes:
        if base := environment.get(variable, "").strip():
            candidates.extend(str(Path(base).expanduser() / "bin" / name) for name in names)
    seen: list[str] = []
    for raw in candidates:
        path = Path(raw).expanduser()
        text = str(path)
        if text not in seen:
            seen.append(text)
        try:
            if not path.is_absolute() and "/" not in text:
                if resolved := shutil.which(text, path=path_env):
                    return str(Path(resolved).resolve()), seen
            if path.is_file() and os.access(path, os.X_OK):
                return str(path.resolve()), seen
        except OSError:
            continue
    return None, seen


def _resolve_soscmd(*, explicit: str | os.PathLike[str] | None = None,
                    env: Mapping[str, str] | None = None,
                    tool_paths: Mapping[str, str] | None = None) -> tuple[str | None, list[str]]:
    """Resolve a local ``soscmd`` executable without executing it."""
    return _resolve_executable(("soscmd",), explicit=explicit, env=env, tool_paths=tool_paths,
                               env_homes=("SOS_HOME", "CLIOSOFT_DIR"))


def _cdsinit_hooks(workspaces: Iterable[Path]) -> list[str]:
    hooks: list[str] = []
    for directory in workspaces:
        path = directory / ".cdsinit"
        try:
            if not path.is_file() or path.is_symlink():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")[:256 * 1024]
        except OSError:
            continue
        if "cds_sosviadfII.il" in text or re.search(r"\bsosInit\b", text):
            hooks.append(str(path))
    return sorted(set(hooks))


def _is_git_repo(directory: Path) -> bool:
    marker = directory / ".git"
    try:
        return marker.is_file() or (marker.is_dir() and (marker / "HEAD").is_file())
    except OSError:
        return False


def _find_marker(ancestors: Sequence[Path], names: Sequence[str]) -> Path | None:
    for directory in ancestors:
        for name in names:
            try:
                if (candidate := directory / name).exists():
                    return candidate
            except OSError:
                continue
    return None


def detect_design_dm(workspace: str | os.PathLike[str] | None = None, *, backend: str | None = None,
                     soscmd: str | os.PathLike[str] | None = None, oagit: str | os.PathLike[str] | None = None,
                     env: Mapping[str, str] | None = None, tool_paths: Mapping[str, str] | None = None,
                     extra_workspaces: Iterable[str | os.PathLike[str]] = (), **aliases: Any) -> DesignDMProbe:
    """Probe a workspace for external Cliosoft SOS, OA_git (oagit), or Git."""
    workspace = workspace if workspace is not None else aliases.pop("root", aliases.pop("workspace_root", None))
    soscmd = soscmd if soscmd is not None else aliases.pop("soscmd_path", aliases.pop("explicit_soscmd", None))
    oagit = oagit if oagit is not None else aliases.pop("oagit_path", aliases.pop("explicit_oagit", None))
    if aliases:
        raise TypeError(f"Unexpected discovery arguments: {', '.join(sorted(aliases))}")
    requested = (backend or "").strip().lower()
    if requested not in _VALID_BACKENDS:
        raise ValueError("backend must be cliosoft_sos, oagit, external_git, or none")

    root = _normalise_workspace(workspace)
    roots = [root]
    for raw in extra_workspaces:
        try:
            if (extra := Path(raw).expanduser()).is_absolute():
                roots.append(extra.resolve())
        except (OSError, TypeError, ValueError):
            continue
    environment = os.environ if env is None else env
    ancestors = _ancestor_dirs(roots)

    sos_workarea = next((d for d in ancestors if (d / ".SOS").is_dir()), None)
    soscmd_exe, soscmd_candidates = _resolve_soscmd(explicit=soscmd, env=environment, tool_paths=tool_paths)
    hooks = _cdsinit_hooks(ancestors)
    sos_detected = sos_workarea is not None and soscmd_exe is not None

    oagit_exe, oagit_candidates = _resolve_executable(
        ("oagit", "oa_git"), explicit=oagit, env=environment, tool_paths=tool_paths,
        env_homes=("OAGIT_HOME", "OA_GIT_HOME"),
    )
    oagit_marker = _find_marker(ancestors, (".oagit", ".oa_git"))
    oagit_detected = bool(oagit_exe is not None or oagit_marker is not None)

    git_root = next((d for d in ancestors if _is_git_repo(d)), None)
    git_exe, _ = _resolve_executable(("git",), env=environment, tool_paths=tool_paths)
    git_detected = git_root is not None

    available = [name for name, ok in (("cliosoft_sos", sos_detected), ("oagit", oagit_detected),
                                       ("external_git", git_detected)) if ok]
    selected = requested or (available[0] if available else "none")
    guidance = {
        "cliosoft_sos": "Cliosoft SOS workarea detected. Use external soscmd status/checkout/checkin directly without modifying .SOS.",
        "oagit": "External OA_git (oagit) detected. Manage OA design revisions directly with your external oagit workflow.",
        "external_git": "External Git repository detected. Manage design revisions directly with Git or configure external oagit / Cliosoft SOS.",
        "none": "No external design DM detected. Configure external OA_git (oagit) or Cliosoft SOS (SOS_HOME/CLIOSOFT_DIR with bin/soscmd and a .SOS workarea) if needed.",
    }[selected]
    sos_info = {"detected": sos_detected, "executable": soscmd_exe, "candidates": soscmd_candidates,
                "workarea": str(sos_workarea) if sos_workarea else None, "sos_home": environment.get("SOS_HOME"),
                "cliosoft_dir": environment.get("CLIOSOFT_DIR"), "cdsinit_hooks": hooks,
                "cdsinit_sos_hook": bool(hooks)}
    oagit_info = {"detected": oagit_detected, "executable": oagit_exe, "candidates": oagit_candidates,
                  "marker": str(oagit_marker) if oagit_marker else None,
                  "workarea": str(oagit_marker.parent) if oagit_marker else None}
    git_info = {"detected": git_detected, "executable": git_exe, "repo_root": str(git_root) if git_root else None}
    return DesignDMProbe({
        "schema_version": SCHEMA_VERSION, "backend": selected, "selected_backend": selected,
        "available_backends": available, "sos_detected": sos_detected, "soscmd": soscmd_exe,
        "soscmd_candidates": soscmd_candidates, "sos_home": environment.get("SOS_HOME"),
        "cliosoft_dir": environment.get("CLIOSOFT_DIR"), "sos_workarea": sos_info["workarea"],
        "cdsinit_hooks": hooks, "cdsinit_sos_hook": bool(hooks), "oagit_detected": oagit_detected,
        "oagit_executable": oagit_exe, "oagit_marker": oagit_info["marker"],
        "git_detected": git_detected, "git_root": git_info["repo_root"],
        "sos": sos_info, "oagit": oagit_info, "git": git_info, "workspace": str(root), "guidance": guidance,
    })


__all__ = ["ActionRequired", "DesignDMProbe", "SCHEMA_VERSION", "_cdsinit_hooks", "_resolve_soscmd", "detect_design_dm"]
