"""Layered, git-clean local override path resolution for Analog Copilot.

Resolution precedence (highest to lowest):
1. Project override layer: ``<project_root>/.analog-copilot/<kind>/``
2. User override layer: ``Path($ANALOG_COPILOT_HOME)/<kind>/`` when
   ``ANALOG_COPILOT_HOME`` is set, otherwise ``~/.analog-copilot/<kind>/``
3. Repository default directory (when applicable for ``<kind>``)

Higher-priority layers override lower-priority entries of the same name
without modifying tracked repository files.
"""
from __future__ import annotations

from collections.abc import Sequence
import json
import os
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent
OVERRIDE_DIR_NAME = ".analog-copilot"
USER_HOME_ENV = "ANALOG_COPILOT_HOME"
PROJECT_ROOT_ENV = "ANALOG_COPILOT_PROJECT_ROOT"
KB_DIR_ENV = "ANALOG_COPILOT_KB_DIR"


def user_override_home() -> Path:
    """Return the user-level override root directory.

    Honors ``ANALOG_COPILOT_HOME`` when set so tests and site deployments can
    isolate user overrides completely from ``~/.analog-copilot``.
    """
    raw = os.environ.get(USER_HOME_ENV, "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return (Path.home() / OVERRIDE_DIR_NAME).resolve()


def project_root(root: str | Path | None = None) -> Path:
    """Resolve the active project root directory."""
    if root is not None:
        return Path(root).expanduser().resolve()
    raw = os.environ.get(PROJECT_ROOT_ENV, "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return Path.cwd().resolve()


def project_override_root(root: str | Path | None = None) -> Path:
    """Return ``<project_root>/.analog-copilot``."""
    return project_root(root) / OVERRIDE_DIR_NAME


def _unique_paths(paths: Sequence[Path], *, existing_only: bool = False) -> list[Path]:
    ordered: list[Path] = []
    seen: set[Path] = set()
    for raw in paths:
        resolved = raw.expanduser().resolve()
        if resolved in seen:
            continue
        if existing_only and not resolved.is_dir():
            continue
        seen.add(resolved)
        ordered.append(resolved)
    return ordered


def _validate_entry_name(name: str) -> str | None:
    if not isinstance(name, str):
        return None
    cleaned = name.strip()
    if not cleaned or cleaned in {".", ".."}:
        return None
    if "/" in cleaned or "\\" in cleaned or "\x00" in cleaned or ".." in cleaned:
        return None
    return cleaned


def _is_safe_file(
    path: Path,
    *,
    allowed_root: Path | None = None,
    reject_external_symlinks: bool = False,
) -> bool:
    """Return whether ``path`` is a readable regular file (never a dangling symlink)."""
    try:
        if path.is_symlink():
            target = path.resolve(strict=True)
            if reject_external_symlinks and allowed_root is not None:
                if not target.is_relative_to(allowed_root.resolve()):
                    return False
            return target.is_file()
        return path.is_file()
    except (OSError, RuntimeError):
        return False


def _repo_layer_paths(root: str | Path | None, rel_dirs: Sequence[Path]) -> list[Path]:
    """Return repository-default directories for ``rel_dirs``.

    When an explicit ``root`` already provides one of ``rel_dirs`` (e.g. a
    standalone checkout or an isolated test fixture), keep defaults scoped to
    that ``root``.  When ``root`` is a user project directory without its own
    repository defaults (or ``root`` is omitted), fall back to ``REPO_ROOT``.
    """
    if root is None:
        return [REPO_ROOT / rel for rel in rel_dirs]
    base = Path(root).expanduser().resolve()
    local_defaults = [base / rel for rel in rel_dirs]
    if base == REPO_ROOT or any(candidate.is_dir() for candidate in local_defaults):
        return local_defaults
    return [*local_defaults, *(REPO_ROOT / rel for rel in rel_dirs)]


def _is_pdk_schema_doc(path: Path) -> bool:
    if path.name.startswith("schema_"):
        return True
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and "$schema" in data and "pdk_id" not in data


# ---------------------------------------------------------------------------
# PDK overrides
# ---------------------------------------------------------------------------


def pdk_dirs(
    root: str | Path | None = None,
    *,
    explicit_dir: str | Path | None = None,
    existing_only: bool = False,
) -> list[Path]:
    """Return ordered PDK config directories (highest priority first)."""
    if explicit_dir is not None:
        return _unique_paths([Path(explicit_dir)], existing_only=existing_only)
    proj = project_override_root(root) / "pdk"
    user = user_override_home() / "pdk"
    repo_defaults = _repo_layer_paths(root, (Path("configs") / "pdk",))
    return _unique_paths([proj, user, *repo_defaults], existing_only=existing_only)


def list_pdk_files(
    root: str | Path | None = None,
    *,
    explicit_dir: str | Path | None = None,
) -> dict[str, Path]:
    """Return a merged mapping of ``pdk_id -> Path`` with higher layers winning."""
    merged: dict[str, Path] = {}
    for directory in pdk_dirs(root, explicit_dir=explicit_dir, existing_only=True):
        for path in sorted(directory.glob("*.json")):
            if not _is_safe_file(path) or _is_pdk_schema_doc(path):
                continue
            key = path.stem
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("pdk_id"), str) and raw["pdk_id"].strip():
                    key = raw["pdk_id"].strip()
            except (OSError, ValueError):
                pass
            merged.setdefault(key, path)
    return dict(sorted(merged.items()))


def list_pdk_ids(
    root: str | Path | None = None,
    *,
    explicit_dir: str | Path | None = None,
) -> list[str]:
    """Return sorted PDK identifiers merged across all active layers."""
    return sorted(list_pdk_files(root, explicit_dir=explicit_dir))


def resolve_pdk_file(
    pdk_id: str,
    *,
    root: str | Path | None = None,
    explicit_dir: str | Path | None = None,
) -> Path | None:
    """Resolve the highest-priority PDK JSON file for ``pdk_id``."""
    safe = _validate_entry_name(pdk_id)
    if safe is None:
        return None
    filename = safe if safe.endswith(".json") else f"{safe}.json"
    stem = safe[:-5] if safe.endswith(".json") else safe
    directories = pdk_dirs(root, explicit_dir=explicit_dir, existing_only=True)
    for directory in directories:
        candidate = directory / filename
        if _is_safe_file(candidate) and not _is_pdk_schema_doc(candidate):
            return candidate
    # Fallback scan for files whose JSON ``pdk_id`` differs from the filename stem.
    for directory in directories:
        for candidate in sorted(directory.glob("*.json")):
            if not _is_safe_file(candidate) or _is_pdk_schema_doc(candidate):
                continue
            try:
                raw = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(raw, dict) and raw.get("pdk_id") == stem:
                return candidate
    return None


# ---------------------------------------------------------------------------
# Workflow overrides
# ---------------------------------------------------------------------------


def workflow_dirs(
    root: str | Path | None = None,
    *,
    existing_only: bool = False,
) -> list[Path]:
    """Return ordered workflow directories (project -> user -> skill -> repo)."""
    proj = project_override_root(root) / "workflows"
    user = user_override_home() / "workflows"
    repo_defaults = _repo_layer_paths(
        root,
        (Path("skills") / "analog-copilot" / "workflows", Path("workflows")),
    )
    return _unique_paths([proj, user, *repo_defaults], existing_only=existing_only)


def resolve_workflow_file(
    name: str,
    *,
    root: str | Path | None = None,
    suffixes: Sequence[str] = (".json", ".md"),
) -> Path | None:
    """Resolve the highest-priority workflow file (``.json`` or ``.md``) by name."""
    safe = _validate_entry_name(name)
    if safe is None:
        return None
    normalized_suffixes = tuple(ext if ext.startswith(".") else f".{ext}" for ext in suffixes)
    has_suffix = any(safe.endswith(ext) for ext in normalized_suffixes)
    candidates = (safe,) if has_suffix else tuple(f"{safe}{ext}" for ext in normalized_suffixes)
    for directory in workflow_dirs(root, existing_only=True):
        for filename in candidates:
            candidate = directory / filename
            if _is_safe_file(candidate):
                return candidate
    return None


def iter_workflow_files(
    root: str | Path | None = None,
    *,
    suffixes: Sequence[str] = (".json", ".md"),
) -> list[Path]:
    """Return merged workflow files across all layers (highest priority wins on collision)."""
    normalized_suffixes = tuple(ext if ext.startswith(".") else f".{ext}" for ext in suffixes)
    merged: dict[str, Path] = {}
    single_suffix = len(normalized_suffixes) == 1
    for directory in workflow_dirs(root, existing_only=True):
        for path in sorted(directory.iterdir()):
            if path.suffix not in normalized_suffixes or not _is_safe_file(path):
                continue
            key = path.stem if single_suffix else path.name
            merged.setdefault(key, path)
    return [merged[key] for key in sorted(merged)]


# ---------------------------------------------------------------------------
# Rule overrides
# ---------------------------------------------------------------------------


def rule_dirs(
    root: str | Path | None = None,
    *,
    existing_only: bool = False,
) -> list[Path]:
    """Return ordered rule Markdown directories (project -> user -> repo)."""
    proj = project_override_root(root) / "rules"
    user = user_override_home() / "rules"
    repo_defaults = _repo_layer_paths(root, (Path("rules"),))
    return _unique_paths([proj, user, *repo_defaults], existing_only=existing_only)


def iter_rule_files(root: str | Path | None = None) -> list[Path]:
    """Merge rule ``*.md`` files across layers, overriding same relative path."""
    merged: dict[str, Path] = {}
    for directory in rule_dirs(root, existing_only=True):
        for path in sorted(directory.rglob("*.md")):
            if not _is_safe_file(path):
                continue
            rel = path.relative_to(directory).as_posix()
            merged.setdefault(rel, path)
    return [merged[key] for key in sorted(merged)]


def resolve_rule_file(
    name: str,
    *,
    root: str | Path | None = None,
) -> Path | None:
    """Resolve the highest-priority rule Markdown file (``.md``) by name."""
    safe = _validate_entry_name(name)
    if safe is None:
        return None
    filename = safe if safe.endswith(".md") else f"{safe}.md"
    for directory in rule_dirs(root, existing_only=True):
        candidate = directory / filename
        if _is_safe_file(candidate):
            return candidate
    return None


# ---------------------------------------------------------------------------
# Custom sizing optimizer plugins
# ---------------------------------------------------------------------------


def optimizer_dirs(
    root: str | Path | None = None,
    *,
    existing_only: bool = False,
) -> list[Path]:
    """Return ordered custom optimizer script directories (project -> user)."""
    proj = project_override_root(root) / "optimizers"
    user = user_override_home() / "optimizers"
    return _unique_paths([proj, user], existing_only=existing_only)


def optimizer_files(root: str | Path | None = None) -> list[Path]:
    """Return sorted custom optimizer ``*.py`` scripts (project overrides user).

    Rejects dangling symlinks and symlinks pointing outside their override
    directory so untrusted external targets cannot be silently executed.
    """
    selected: list[Path] = []
    seen_names: set[str] = set()
    for directory in optimizer_dirs(root, existing_only=True):
        for path in sorted(directory.glob("*.py")):
            if path.name.startswith(".") or path.name == "__init__.py":
                continue
            if not _is_safe_file(path, allowed_root=directory, reject_external_symlinks=True):
                continue
            if path.name in seen_names:
                continue
            seen_names.add(path.name)
            selected.append(path)
    return selected


# ---------------------------------------------------------------------------
# Skills & Knowledge Base helpers
# ---------------------------------------------------------------------------


def skill_dirs(
    root: str | Path | None = None,
    *,
    existing_only: bool = False,
) -> list[Path]:
    """Return ordered skill directories (project -> user -> repo)."""
    proj = project_override_root(root) / "skills"
    user = user_override_home() / "skills"
    repo_defaults = _repo_layer_paths(root, (Path("skills"),))
    return _unique_paths([proj, user, *repo_defaults], existing_only=existing_only)


def kb_dirs(
    root: str | Path | None = None,
    *,
    existing_only: bool = False,
) -> list[Path]:
    """Return ordered local knowledge-base directories (project -> user)."""
    proj = project_override_root(root) / "kb"
    kb_env = os.environ.get(KB_DIR_ENV, "").strip()
    user = Path(kb_env).expanduser().resolve() if kb_env else user_override_home() / "kb"
    return _unique_paths([proj, user], existing_only=existing_only)


__all__ = [
    "KB_DIR_ENV",
    "OVERRIDE_DIR_NAME",
    "PROJECT_ROOT_ENV",
    "REPO_ROOT",
    "USER_HOME_ENV",
    "iter_rule_files",
    "iter_workflow_files",
    "kb_dirs",
    "list_pdk_files",
    "list_pdk_ids",
    "optimizer_dirs",
    "optimizer_files",
    "pdk_dirs",
    "project_override_root",
    "project_root",
    "resolve_pdk_file",
    "resolve_rule_file",
    "resolve_workflow_file",
    "rule_dirs",
    "skill_dirs",
    "user_override_home",
    "workflow_dirs",
]
