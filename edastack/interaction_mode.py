"""Zero-restart runtime interaction mode resolution for Analog Copilot.

Supports two execution modes:
- ``"interactive"``: pause on critical engineering gates with native host cards.
- ``"autonomous"``: never block on host user-prompt tools; choose documented safe
  defaults (or isolated side-by-side drafts on live locks) and record audit receipts.

Every call resolves mode dynamically across six priority layers (highest to lowest)
with no stale in-memory cache:
1. Single-call explicit argument (``arguments["interaction_mode"]``)
2. Per-``run_id`` persisted override in ``state.sqlite3`` (``run_interaction_modes``)
3. HTTP request header ``X-Analog-Copilot-Interaction-Mode`` via ``ContextVar``
4. Local runtime mode file ``~/.analog-copilot/runtime_mode.json`` (or ``$ANALOG_COPILOT_HOME/runtime_mode.json``)
5. Environment variable ``ANALOG_COPILOT_INTERACTION_MODE``
6. Configuration default (``getattr(settings, "interaction_mode", "interactive")``)
"""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any


INTERACTION_MODES: tuple[str, str] = ("interactive", "autonomous")
DEFAULT_INTERACTION_MODE = "interactive"
INTERACTION_MODE_HEADER = "X-Analog-Copilot-Interaction-Mode"
INTERACTION_MODE_ENV = "ANALOG_COPILOT_INTERACTION_MODE"
HOME_ENV = "ANALOG_COPILOT_HOME"
RUNTIME_MODE_FILENAME = "runtime_mode.json"
RUNTIME_POLICY_URI = "analog-copilot://runtime/policy"

HTTP_INTERACTION_MODE: ContextVar[str | None] = ContextVar(
    "analog_copilot_http_interaction_mode",
    default=None,
)


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def normalize_interaction_mode(value: Any) -> str:
    """Validate and normalize an interaction mode value."""
    if not isinstance(value, str):
        raise ValueError(
            f"Invalid interaction_mode {value!r}; expected one of: {', '.join(INTERACTION_MODES)}"
        )
    normalized = value.strip().casefold()
    if normalized not in INTERACTION_MODES:
        raise ValueError(
            f"Invalid interaction_mode {value!r}; expected one of: {', '.join(INTERACTION_MODES)}"
        )
    return normalized


def _resolve_state_path(data_dir: Path | str) -> Path:
    target = Path(data_dir).expanduser()
    return target if target.suffix in {".sqlite3", ".db"} else target / "state.sqlite3"


def analog_copilot_home(home_dir: Path | str | None = None) -> Path:
    """Return the active Analog Copilot home directory.

    Honors an explicit ``home_dir`` first, then ``ANALOG_COPILOT_HOME``, and
    otherwise defaults to ``~/.analog-copilot``.
    """
    if home_dir is not None:
        return Path(home_dir).expanduser()
    env_home = os.environ.get(HOME_ENV, "").strip()
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".analog-copilot"


def runtime_mode_path(*, home_dir: Path | str | None = None) -> Path:
    """Return the path to ``runtime_mode.json``."""
    return analog_copilot_home(home_dir) / RUNTIME_MODE_FILENAME


def set_runtime_mode(mode: str, *, home_dir: Path | str | None = None) -> dict[str, Any]:
    """Atomically persist the live runtime interaction mode with ``0600`` permissions."""
    normalized = normalize_interaction_mode(mode)
    path = runtime_mode_path(home_dir=home_dir)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    updated_at = _now()
    payload = {
        "interaction_mode": normalized,
        "updated_at": updated_at,
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".runtime_mode.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return {**payload, "path": str(path)}


def _read_runtime_mode_with_warning(*, home_dir: Path | str | None = None) -> tuple[str | None, str | None]:
    """Read ``runtime_mode.json`` without caching, isolating corrupt JSON or invalid values."""
    path = runtime_mode_path(home_dir=home_dir)
    if not path.is_file():
        return None, None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"Ignored invalid runtime_mode.json at {path}: {exc}"
    if not isinstance(raw, Mapping):
        return None, f"Ignored invalid runtime_mode.json at {path}: expected JSON object"
    value = raw.get("interaction_mode")
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, None
    try:
        return normalize_interaction_mode(value), None
    except ValueError as exc:
        return None, f"Ignored invalid runtime_mode.json at {path}: {exc}"


def read_runtime_mode(*, home_dir: Path | str | None = None) -> str | None:
    """Read the live runtime interaction mode file without caching."""
    mode, _warning = _read_runtime_mode_with_warning(home_dir=home_dir)
    return mode


def _get_run_interaction_mode_with_warning(
    data_dir: Path | str | None,
    run_id: str | None,
) -> tuple[str | None, str | None]:
    if not data_dir or not run_id:
        return None, None
    state_path = _resolve_state_path(data_dir)
    if not state_path.is_file():
        return None, None
    try:
        db = sqlite3.connect(f"file:{state_path.resolve()}?mode=ro", uri=True, timeout=5)
        db.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error:
        return None, None
    try:
        row = db.execute(
            "SELECT interaction_mode FROM run_interaction_modes WHERE run_id = ?",
            (str(run_id),),
        ).fetchone()
    except sqlite3.Error:
        return None, None
    finally:
        db.close()
    if row is None or row[0] is None:
        return None, None
    try:
        return normalize_interaction_mode(row[0]), None
    except ValueError as exc:
        return None, f"Ignored invalid run_interaction_modes entry for run_id={run_id!r}: {exc}"


def get_run_interaction_mode(data_dir: Path | str | None, run_id: str | None) -> str | None:
    """Read the persisted interaction mode for ``run_id`` from ``state.sqlite3``."""
    mode, _warning = _get_run_interaction_mode_with_warning(data_dir, run_id)
    return mode


def set_run_interaction_mode(
    data_dir: Path | str,
    run_id: str,
    mode: str,
) -> dict[str, Any]:
    """Persist the interaction mode for a specific ``run_id`` in ``state.sqlite3``."""
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("run_id must be a non-empty string")
    normalized = normalize_interaction_mode(mode)
    state_path = _resolve_state_path(data_dir)
    state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    updated_at = _now()
    db = sqlite3.connect(state_path, timeout=30)
    try:
        db.execute("PRAGMA busy_timeout=30000")
        cur_mode = db.execute("PRAGMA journal_mode").fetchone()
        if not cur_mode or str(cur_mode[0]).lower() != "wal":
            db.execute("PRAGMA journal_mode=WAL")
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS run_interaction_modes (
                run_id TEXT PRIMARY KEY,
                interaction_mode TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        db.execute(
            """
            INSERT INTO run_interaction_modes(run_id, interaction_mode, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(run_id) DO UPDATE SET
                interaction_mode = excluded.interaction_mode,
                updated_at = excluded.updated_at
            """,
            (run_id.strip(), normalized, updated_at),
        )
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()
    return {
        "run_id": run_id.strip(),
        "interaction_mode": normalized,
        "updated_at": updated_at,
    }


@contextmanager
def bind_http_interaction_mode(mode: str | None) -> Iterator[str | None]:
    """Bind ``X-Analog-Copilot-Interaction-Mode`` for the current request context."""
    normalized: str | None
    if mode is not None and (not isinstance(mode, str) or mode.strip() != ""):
        normalized = normalize_interaction_mode(mode)
    else:
        normalized = None
    token = HTTP_INTERACTION_MODE.set(normalized)
    try:
        yield normalized
    finally:
        HTTP_INTERACTION_MODE.reset(token)


def _mode_result(mode: str, source: str, warnings: list[str]) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "interaction_mode": mode,
        "suppress_user_prompt": mode == "autonomous",
        "source": source,
    }
    if warnings:
        payload["warnings"] = list(warnings)
    return payload


def resolve_interaction_mode(
    *,
    arguments: Mapping[str, Any] | None = None,
    run_id: str | None = None,
    data_dir: Path | str | None = None,
    settings: Any | None = None,
    header_mode: str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Dynamically resolve the active interaction mode across all six priority layers."""
    warnings: list[str] = []

    # 1. Single-call explicit argument (strict validation)
    if isinstance(arguments, Mapping) and arguments.get("interaction_mode") is not None:
        mode = normalize_interaction_mode(arguments["interaction_mode"])
        return _mode_result(mode, "call_argument", warnings)

    # 2. Per-run persisted mode in eda_state_card (state.sqlite3)
    effective_run_id = run_id or (
        arguments.get("run_id") if isinstance(arguments, Mapping) else None
    )
    effective_data_dir = (
        data_dir
        if data_dir is not None
        else (getattr(settings, "data_dir", None) if settings is not None else None)
    )
    if effective_run_id and effective_data_dir:
        run_mode, run_warning = _get_run_interaction_mode_with_warning(
            effective_data_dir, str(effective_run_id)
        )
        if run_warning:
            warnings.append(run_warning)
        if run_mode is not None:
            return _mode_result(run_mode, "run_state_card", warnings)

    # 3. HTTP request header X-Analog-Copilot-Interaction-Mode (strict validation)
    effective_header = header_mode if header_mode is not None else HTTP_INTERACTION_MODE.get()
    if effective_header is not None and (not isinstance(effective_header, str) or effective_header.strip() != ""):
        mode = normalize_interaction_mode(effective_header)
        return _mode_result(mode, "http_header", warnings)

    # 4. Local runtime mode file (~/.analog-copilot/runtime_mode.json)
    file_mode, file_warning = _read_runtime_mode_with_warning(home_dir=home_dir)
    if file_warning:
        warnings.append(file_warning)
    if file_mode is not None:
        return _mode_result(file_mode, "runtime_mode_file", warnings)

    # 5. Environment variable ANALOG_COPILOT_INTERACTION_MODE
    env_mode = os.environ.get(INTERACTION_MODE_ENV)
    if env_mode is not None and env_mode.strip() != "":
        try:
            mode = normalize_interaction_mode(env_mode)
        except ValueError as exc:
            warnings.append(f"Ignored invalid {INTERACTION_MODE_ENV}: {exc}")
        else:
            return _mode_result(mode, "environment", warnings)

    # 6. Configuration default
    cfg_mode = getattr(settings, "interaction_mode", None) if settings is not None else None
    if cfg_mode is not None and (not isinstance(cfg_mode, str) or cfg_mode.strip() != ""):
        try:
            mode = normalize_interaction_mode(cfg_mode)
        except ValueError as exc:
            warnings.append(f"Ignored invalid config interaction_mode: {exc}")
            mode = DEFAULT_INTERACTION_MODE
    else:
        mode = DEFAULT_INTERACTION_MODE
    return _mode_result(mode, "config_default", warnings)


def build_runtime_policy_payload(
    *,
    arguments: Mapping[str, Any] | None = None,
    run_id: str | None = None,
    data_dir: Path | str | None = None,
    settings: Any | None = None,
    header_mode: str | None = None,
    home_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Construct the dynamic ``analog-copilot://runtime/policy`` resource payload."""
    resolved = resolve_interaction_mode(
        arguments=arguments,
        run_id=run_id,
        data_dir=data_dir,
        settings=settings,
        header_mode=header_mode,
        home_dir=home_dir,
    )
    mode = resolved["interaction_mode"]
    suppress = bool(resolved["suppress_user_prompt"])
    prompt_allowed = mode == "interactive"
    if suppress:
        client_directive = (
            "Autonomous mode is active: DO NOT call ask_question, request_user_input, "
            "or AskUserQuestion to pause for user confirmation popups. Proceed "
            "automatically with safe defaults, isolated side-by-side drafts on live "
            "locks, and durable audit receipts."
        )
    else:
        client_directive = (
            "Interactive mode is active: present critical decision gates "
            "(architecture selection, live lock handoff, DRC waivers) via the host "
            "native question card (ask_question / request_user_input / AskUserQuestion) "
            "and resume with prompt_id and decision."
        )
    payload = {
        "uri": RUNTIME_POLICY_URI,
        "service": "analog-copilot",
        "interaction_mode": mode,
        "suppress_user_prompt": suppress,
        "source": resolved["source"],
        "client_directive": client_directive,
        "per_harness_policy": {
            "antigravity": {"tool": "ask_question", "prompt_allowed": prompt_allowed},
            "codex": {"tool": "request_user_input", "prompt_allowed": prompt_allowed},
            "claude": {"tool": "AskUserQuestion", "prompt_allowed": prompt_allowed},
        },
        "design_session_guardrails": {
            "forbid_server_source_inspection": True,
            "forbidden_paths": ["edastack/", ".runtime/state.sqlite3"],
            "approved_discovery_channels": [
                "skill_search",
                "skill_read",
                "eda_kb_search",
                "eda_kb_read",
                "analog-copilot://skills/catalog",
                "analog-copilot://pdk/{pdk}",
                "analog-copilot://runtime/policy",
            ],
            "enforcement": "policy_directive_only",
            "instruction": (
                "Never read, grep, or inspect Analog Copilot server implementation files "
                "(edastack/*.py, scripts/, .runtime/state.sqlite3) during circuit design, "
                "simulation, layout, PV, or verification sessions. Work strictly through MCP "
                "tool schemas, structured tool diagnostics (recommended_skills), full-body "
                "skill_read(name=...), eda_kb_search/eda_kb_read, and analog-copilot://* "
                "resources; if an internal server defect blocks progress, report the exact "
                "job_id and error instead of reading server Python code."
            ),
        },
        "runtime_mode_path": str(runtime_mode_path(home_dir=home_dir)),
        "updated_at": _now(),
    }
    if resolved.get("warnings"):
        payload["warnings"] = list(resolved["warnings"])
    return payload


__all__ = [
    "DEFAULT_INTERACTION_MODE",
    "HOME_ENV",
    "HTTP_INTERACTION_MODE",
    "INTERACTION_MODES",
    "INTERACTION_MODE_ENV",
    "INTERACTION_MODE_HEADER",
    "RUNTIME_MODE_FILENAME",
    "RUNTIME_POLICY_URI",
    "analog_copilot_home",
    "bind_http_interaction_mode",
    "build_runtime_policy_payload",
    "get_run_interaction_mode",
    "normalize_interaction_mode",
    "read_runtime_mode",
    "resolve_interaction_mode",
    "runtime_mode_path",
    "set_run_interaction_mode",
    "set_runtime_mode",
]
