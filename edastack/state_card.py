"""Durable v1.4 engineering state cards and non-blocking action prompts.

The state card is deliberately independent from the workflow implementation.  It
reads the two service ledgers as data, so a compacted DSH conversation cannot
silently become the source of engineering truth.  The action prompt store lives
in ``state.sqlite3`` as well and uses the same small transaction boundary for
creation, stale-state detection, and resolution.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import uuid
from typing import Any, Callable, Iterator


SCHEMA_VERSION = 1
PDK_SETUP_HINT = (
    "No PDK profiles loaded. Place your PDK profile JSON in ~/.analog-copilot/pdk/ "
    "or run 'analog-copilot bootstrap'."
)
TRUTH_HIERARCHY = (
    "1. Live EDA receipts & SQLite EngineeringStateCard > "
    "2. Local PDK configs, imported official docs, verified TopologyLibrary seeds "
    "& verified local memory.sqlite3 > "
    "3. Public web search (theory/formulas only; never overrides local PDK/measured facts)."
)
PROMPT_ID_RE = re.compile(r"^prm_[0-9a-f]{24}$")


def canonical(value: Any) -> str:
    """Return the stable JSON representation used for all state hashes."""

    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_json(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _decode_json(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray)):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            return value.hex()
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value
    return value


def _resolve_state_path(path: Path | str | None) -> Path:
    if path is None:
        raise ValueError("A data directory or state.sqlite3 path is required")
    target = Path(path)
    return target if target.suffix in {".sqlite3", ".db"} else target / "state.sqlite3"


def _prompt_path(path: Path | str | None) -> Path:
    target = _resolve_state_path(path)
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    return target


def _normalize_snapshot(value: Any) -> tuple[Any, str]:
    """Normalize callback results to ``(snapshot, sha256)``.

    A live probe may return a snapshot object, a precomputed hash, or the
    convenient ``(snapshot, hash)`` pair.  Supporting all three keeps the HTTP
    adapter and direct Python callers equally useful without weakening the
    mandatory comparison.
    """

    if hasattr(value, "to_dict") and callable(value.to_dict):
        value = value.to_dict()
    if isinstance(value, tuple) and len(value) == 2:
        snapshot, supplied = value
        if isinstance(supplied, str) and re.fullmatch(r"[0-9a-f]{64}", supplied):
            return snapshot, supplied
        return snapshot, sha256_json(snapshot)
    if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value):
        return {"state_sha256": value}, value
    return value, sha256_json(value)


def _call_live_snapshot(fn: Callable[..., Any], prompt: dict[str, Any]) -> tuple[Any, str]:
    try:
        result = fn(prompt)
    except TypeError:
        # Existing integrations commonly expose a zero-argument probe.
        result = fn()
    return _normalize_snapshot(result)


class ActionRequiredStore:
    """SQLite-backed non-blocking ``ActionRequired`` prompt protocol."""

    def __init__(self, path: Path | str):
        self.path = _prompt_path(path)
        with self.connect() as db:
            mode = db.execute("PRAGMA journal_mode").fetchone()
            if not mode or str(mode[0]).lower() != "wal":
                db.execute("PRAGMA journal_mode=WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS action_prompts (
                    prompt_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    options TEXT NOT NULL,
                    context_snapshot TEXT NOT NULL,
                    context_snapshot_sha256 TEXT NOT NULL,
                    resume_tool TEXT,
                    resume_args_template TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    decision TEXT,
                    drift_detected INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    resolved_at TEXT
                );
                CREATE INDEX IF NOT EXISTS action_prompts_pending
                    ON action_prompts(status, created_at);
                """
            )

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=30000")
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _validate_options(options: Any) -> list[dict[str, Any]]:
        if not isinstance(options, list) or not options:
            raise ValueError("ActionRequired options must be a non-empty list")
        normalized: list[dict[str, Any]] = []
        for item in options:
            if not isinstance(item, dict) or not item.get("id") or not item.get("label"):
                raise ValueError("Each ActionRequired option needs id and label")
            normalized.append(dict(item))
        return normalized

    @staticmethod
    def _prompt_from_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        get = row.get if isinstance(row, dict) else row.__getitem__
        prompt_id = get("prompt_id")
        action: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "prompt_id": prompt_id,
            "kind": get("kind"),
            "title": get("title"),
            "summary": get("summary"),
            "options": _decode_json(get("options")),
            "context_snapshot": _decode_json(get("context_snapshot")),
            "context_snapshot_sha256": get("context_snapshot_sha256"),
            "resume_tool": get("resume_tool"),
            "resume_args_template": _decode_json(get("resume_args_template")),
            "created_at": get("created_at"),
        }
        if get("drift_detected"):
            action["drift_detected"] = True
        status = get("status")
        if status and status != "pending":
            action["status"] = status
            action["decision"] = get("decision")
            action["resolved_at"] = get("resolved_at")
        return action

    @staticmethod
    def _result(action: dict[str, Any], **extra: Any) -> dict[str, Any]:
        result = {"status": "action_required", "action_required": action}
        result.update(extra)
        return result

    def _insert(
        self,
        *,
        kind: str,
        title: str,
        summary: str,
        options: list[dict[str, Any]],
        context_snapshot: Any,
        resume_tool: str | None = None,
        resume_args_template: dict[str, Any] | None = None,
        prompt_id: str | None = None,
        drift_detected: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError("ActionRequired kind must be a non-empty string")
        if not isinstance(title, str) or not title.strip():
            raise ValueError("ActionRequired title must be a non-empty string")
        if not isinstance(summary, str):
            raise ValueError("ActionRequired summary must be text")
        options = self._validate_options(options)
        if context_snapshot is None:
            context_snapshot = {}
        prompt_id = prompt_id or "prm_" + uuid.uuid4().hex[:24]
        if not PROMPT_ID_RE.fullmatch(prompt_id):
            raise ValueError("prompt_id must match prm_<24 lowercase hex characters>")
        snapshot_sha256 = sha256_json(context_snapshot)
        template = dict(resume_args_template or {})
        template["prompt_id"] = prompt_id
        template.setdefault("decision", "<option_id>")
        # Keep the resume envelope bound to this prompt's exact snapshot.
        # Drift replacements call _insert again, so this value is refreshed.
        template["context_snapshot_sha256"] = snapshot_sha256
        action = {
            "schema_version": SCHEMA_VERSION,
            "prompt_id": prompt_id,
            "kind": kind,
            "title": title,
            "summary": summary,
            "options": options,
            "context_snapshot": context_snapshot,
            "context_snapshot_sha256": snapshot_sha256,
            "resume_tool": resume_tool,
            "resume_args_template": template,
            "created_at": _now(),
        }
        if drift_detected:
            action["drift_detected"] = True
        with self.connect() as db:
            db.execute(
                """INSERT INTO action_prompts(
                    prompt_id, kind, title, summary, options, context_snapshot,
                    context_snapshot_sha256, resume_tool, resume_args_template,
                    status, decision, drift_detected, created_at, resolved_at
                ) VALUES(?,?,?,?,?,?,?,?,?,'pending',NULL,?,?,NULL)""",
                (
                    prompt_id,
                    kind,
                    title,
                    summary,
                    canonical(options),
                    canonical(context_snapshot),
                    action["context_snapshot_sha256"],
                    resume_tool,
                    canonical(template),
                    int(drift_detected),
                    action["created_at"],
                ),
            )
        return action

    def create_action_prompt(self, **kwargs: Any) -> dict[str, Any]:
        action = self._insert(**kwargs)
        return self._result(action)

    def get(self, prompt_id: str) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute("SELECT * FROM action_prompts WHERE prompt_id=?", (prompt_id,)).fetchone()
        if row is None:
            raise KeyError(f"Unknown prompt {prompt_id}")
        return self._prompt_from_row(row)

    def pending(self, *, limit: int = 100) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM action_prompts WHERE status='pending' ORDER BY created_at, prompt_id LIMIT ?",
                (max(1, min(limit, 1000)),),
            ).fetchall()
        return [self._prompt_from_row(row) for row in rows]

    def resolve_action_prompt(
        self,
        prompt_id: str,
        decision: str,
        *,
        live_snapshot_fn: Callable[..., Any] | None = None,
        expected_snapshot_sha256: str | None = None,
    ) -> dict[str, Any]:
        prompt = self.get(prompt_id)
        if expected_snapshot_sha256 is not None:
            recorded_sha = prompt.get("context_snapshot_sha256")
            provided_sha = str(expected_snapshot_sha256).strip()
            if not recorded_sha or provided_sha != recorded_sha:
                return {
                    "status": "drift_detected",
                    "drift_detected": True,
                    "reason": "context_snapshot_sha256_mismatch",
                    "prompt_id": prompt_id,
                    "expected_context_snapshot_sha256": recorded_sha,
                    "provided_context_snapshot_sha256": str(expected_snapshot_sha256),
                }
        if prompt.get("status") == "resolved":
            if decision == prompt.get("decision"):
                return {
                    "status": "resolved",
                    "prompt_id": prompt_id,
                    "decision": prompt.get("decision"),
                    "resolved_at": prompt.get("resolved_at"),
                    "idempotent": True,
                }
            return {
                "status": "conflict",
                "reason": "prompt_already_resolved_with_different_decision",
                "prompt_id": prompt_id,
                "committed_decision": prompt.get("decision"),
                "attempted_decision": decision,
                "resolved_at": prompt.get("resolved_at"),
            }
        if live_snapshot_fn is None:
            raise ValueError("live_snapshot_fn is required to resolve an action prompt")
        if prompt.get("status") in {"superseded", "expired"}:
            return {
                "status": prompt["status"],
                "prompt_id": prompt_id,
                "decision": prompt.get("decision"),
                "resolved_at": prompt.get("resolved_at"),
            }
        choices = {item["id"] for item in prompt["options"]}
        if decision not in choices:
            raise ValueError(f"Unknown decision {decision!r} for prompt {prompt_id}")
        live_snapshot, live_sha = _call_live_snapshot(live_snapshot_fn, prompt)
        if live_sha != prompt["context_snapshot_sha256"]:
            superseded_at = _now()
            with self.connect() as db:
                changed = db.execute(
                    """UPDATE action_prompts SET status='superseded', resolved_at=?
                       WHERE prompt_id=? AND status='pending'""",
                    (superseded_at, prompt_id),
                ).rowcount
            if not changed:
                return self.resolve_action_prompt(prompt_id, decision, live_snapshot_fn=live_snapshot_fn)
            fresh = self._insert(
                kind=prompt["kind"],
                title=prompt["title"],
                summary=(prompt["summary"].rstrip() + " Live state drift detected; choose again."),
                options=prompt["options"],
                context_snapshot=live_snapshot,
                resume_tool=prompt.get("resume_tool"),
                resume_args_template=prompt.get("resume_args_template"),
                drift_detected=True,
            )
            return self._result(fresh, stale_prompt_id=prompt_id, drift_detected=True)
        resolved_at = _now()
        with self.connect() as db:
            changed = db.execute(
                """UPDATE action_prompts SET status='resolved', decision=?, resolved_at=?
                   WHERE prompt_id=? AND status='pending'""",
                (decision, resolved_at, prompt_id),
            ).rowcount
        if not changed:
            return self.resolve_action_prompt(prompt_id, decision, live_snapshot_fn=live_snapshot_fn)
        return {"status": "resolved", "prompt_id": prompt_id, "decision": decision, "resolved_at": resolved_at}


def create_action_prompt(
    data_dir: Path | str | ActionRequiredStore,
    *,
    kind: str,
    title: str,
    summary: str,
    options: list[dict[str, Any]],
    context_snapshot: Any,
    resume_tool: str | None = None,
    resume_args_template: dict[str, Any] | None = None,
    prompt_id: str | None = None,
    drift_detected: bool = False,
) -> dict[str, Any]:
    """Create and persist an ``action_required`` payload."""

    store = data_dir if isinstance(data_dir, ActionRequiredStore) else ActionRequiredStore(data_dir)
    return store.create_action_prompt(
        kind=kind,
        title=title,
        summary=summary,
        options=options,
        context_snapshot=context_snapshot,
        resume_tool=resume_tool,
        resume_args_template=resume_args_template,
        prompt_id=prompt_id,
        drift_detected=drift_detected,
    )


def resolve_action_prompt(
    data_dir: Path | str | ActionRequiredStore,
    prompt_id: str,
    decision: str,
    *,
    live_snapshot_fn: Callable[..., Any] | None = None,
    expected_snapshot_sha256: str | None = None,
) -> dict[str, Any]:
    """Resolve a prompt only after a mandatory live-state comparison."""

    store = data_dir if isinstance(data_dir, ActionRequiredStore) else ActionRequiredStore(data_dir)
    return store.resolve_action_prompt(
        prompt_id,
        decision,
        live_snapshot_fn=live_snapshot_fn,
        expected_snapshot_sha256=expected_snapshot_sha256,
    )


def _database_rows(path: Path, *, exclude_tables: set[str] | frozenset[str] = frozenset()) -> list[dict[str, Any]]:
    """Read bounded, JSON-decoded rows without taking a write lock."""

    if not path.exists() or not path.is_file():
        return []
    uri = f"file:{path.resolve()}?mode=ro"
    rows: list[dict[str, Any]] = []
    try:
        db = sqlite3.connect(uri, uri=True, timeout=2)
    except sqlite3.Error:
        return []
    db.row_factory = sqlite3.Row
    try:
        tables = [
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        ]
        for table in tables:
            if table in exclude_tables:
                continue
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
                continue
            try:
                for row in db.execute(f'SELECT * FROM "{table}" LIMIT 5000'):
                    item = {key: _decode_json(row[key]) for key in row.keys()}
                    item["_table"] = table
                    rows.append(item)
            except sqlite3.Error:
                continue
    finally:
        db.close()
    return rows


def _norm(value: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value).lower())


def _dicts(value: Any, *, label: str | None = None) -> Iterator[tuple[str | None, dict[str, Any]]]:
    if isinstance(value, dict):
        yield label, value
        for key, child in value.items():
            if isinstance(child, (dict, list)):
                yield from _dicts(child, label=str(key))
    elif isinstance(value, list):
        for child in value:
            if isinstance(child, (dict, list)):
                yield from _dicts(child, label=label)


def _objects(rows: list[dict[str, Any]]) -> list[tuple[str | None, dict[str, Any]]]:
    result: list[tuple[str | None, dict[str, Any]]] = []
    for row in rows:
        result.extend(_dicts(row, label=row.get("_table")))
        for key, value in row.items():
            if isinstance(value, (dict, list)):
                result.extend(_dicts(value, label=str(key)))
        # Blackboard rows name their semantic payload in ``key`` while the
        # decoded JSON lives in ``data``.  Preserve that relationship so an
        # active_design row wins over generic scope/status columns.
        if isinstance(row.get("data"), (dict, list)) and row.get("key"):
            result.extend(_dicts(row["data"], label=str(row["key"])))
    return result


def _pick(mapping_objects: list[tuple[str | None, dict[str, Any]]], aliases: dict[str, tuple[str, ...]], *, preferred: tuple[str, ...] = ()) -> dict[str, Any]:
    result: dict[str, Any] = {}
    # Named objects first avoid accidentally treating a generic job status as
    # the design's stage status.
    ordered = sorted(mapping_objects, key=lambda pair: 0 if _norm(pair[0]) in {_norm(x) for x in preferred} else 1)
    for field, names in aliases.items():
        wanted = {_norm(name) for name in names}
        for label, mapping in ordered:
            for key, value in mapping.items():
                if _norm(key) in wanted and value not in (None, "", [], {}):
                    result[field] = value
                    break
            if field in result:
                break
    return result


def _named_objects(objects: list[tuple[str | None, dict[str, Any]]], names: tuple[str, ...]) -> list[tuple[str | None, dict[str, Any]]]:
    wanted = {_norm(name) for name in names}
    return [(label, mapping) for label, mapping in objects if _norm(label) in wanted]


ACTIVE_ALIASES = {
    "scope_id": ("scope_id", "scope", "design_scope"),
    "lib": ("lib", "library", "library_name", "design_lib"),
    "cell": ("cell", "cell_name", "design_cell"),
    "view": ("view", "view_name", "design_view"),
    "pdk": ("pdk", "technology", "technology_node", "tech"),
    "stage": ("stage", "current_stage"),
    "stage_status": ("stage_status", "stage_state", "workflow_status"),
}
REVISION_ALIASES = {
    "schematic_sha256": ("schematic_sha256", "schematic_sha", "schematic_hash"),
    "symbol_sha256": ("symbol_sha256", "symbol_sha", "symbol_hash"),
    "layout_sha256": ("layout_sha256", "layout_sha", "layout_hash"),
    "tb_cell": ("tb_cell", "testbench_cell", "testbench"),
}
WORKSPACE_ALIASES = {
    "project_dir": ("project_dir", "workspace_dir", "target_dir"),
    "cds_lib": ("cds_lib", "cds_lib_path", "cdslib"),
    "published_lib": ("published_lib", "published_library", "published_library_name"),
}


def _discover_pdk_profiles(root: Path | str | None = None) -> list[str]:
    explicit_dir = os.environ.get("EDASTACK_PDK_CONFIG_DIR") or None
    try:
        from .local_overrides import list_pdk_ids

        return list_pdk_ids(root, explicit_dir=explicit_dir)
    except Exception:
        return []


class EngineeringStateCard:
    """A deterministic, dictionary-like projection of both SQLite ledgers."""

    def __init__(
        self,
        data_dir: Path | str | None = None,
        blackboard_path: Path | str | None = None,
        *,
        state_path: Path | str | None = None,
        security_profile: str = "personal",
        workspace_target: dict[str, Any] | None = None,
        root: Path | str | None = None,
        pdk_profiles: list[str] | None = None,
    ):
        if security_profile not in {"personal", "enterprise"}:
            raise ValueError("security_profile must be personal or enterprise")
        if state_path is None and data_dir is not None and Path(data_dir).suffix in {".sqlite3", ".db"}:
            state_path, data_dir = data_dir, None
        if state_path is None:
            if data_dir is None:
                raise ValueError("data_dir or state_path is required")
            state_path = Path(data_dir) / "state.sqlite3"
        self.state_path = Path(state_path)
        self.blackboard_path = Path(blackboard_path or self.state_path.with_name("blackboard.sqlite3"))
        self.data_dir = self.state_path.parent
        self.security_profile = security_profile
        self.root = root
        self._pdk_profiles = list(pdk_profiles) if pdk_profiles is not None else None
        self.action_store = ActionRequiredStore(self.state_path)
        self._payload = self._assemble(workspace_target=workspace_target)

    @classmethod
    def from_data_dir(cls, data_dir: Path | str, *, security_profile: str = "personal", **kwargs: Any) -> "EngineeringStateCard":
        return cls(data_dir, security_profile=security_profile, **kwargs)

    @classmethod
    def build(cls, data_dir: Path | str, *, security_profile: str = "personal", **kwargs: Any) -> "EngineeringStateCard":
        return cls.from_data_dir(data_dir, security_profile=security_profile, **kwargs)

    assemble = build

    @classmethod
    def from_databases(
        cls,
        state_path: Path | str,
        blackboard_path: Path | str | None = None,
        *,
        security_profile: str = "personal",
        **kwargs: Any,
    ) -> "EngineeringStateCard":
        return cls(state_path=state_path, blackboard_path=blackboard_path, security_profile=security_profile, **kwargs)

    def _assemble(self, *, workspace_target: dict[str, Any] | None) -> dict[str, Any]:
        # Action prompt snapshots are decision context, not engineering state.
        # Keeping their table rows out of the object walk prevents an older or
        # unrelated prompt from winning alias selection for the live card.
        state_rows = _database_rows(self.state_path, exclude_tables={"action_prompts"})
        blackboard_rows = _database_rows(self.blackboard_path)

        # Ledger tables (jobs/events/runs/run_interaction_modes) store historical
        # execution receipts—including past eda_state_card / eda_architecture_select
        # observations that themselves embed an "active_design" object. Never promote
        # historical ledger rows into the unscoped live active_design!
        ledger_tables = frozenset({"jobs", "events", "runs", "run_interaction_modes"})
        meta_tools = frozenset({
            "eda_state_card", "state_card", "eda_prompt_status", "eda_architecture_select",
            "job_status", "artifact_read", "skill_read", "skill_search",
            "longterm_memory", "eda_kb_search", "topology_search", "topology_resolve",
        })
        ledger_rows = [row for row in state_rows if row.get("_table") in ledger_tables]
        explicit_state_rows = [row for row in state_rows if row.get("_table") not in ledger_tables]
        non_meta_state_rows = [
            row for row in state_rows
            if not (row.get("_table") == "jobs" and str(row.get("tool") or "") in meta_tools)
        ]

        explicit_objects = _objects(explicit_state_rows + blackboard_rows)
        objects = _objects(non_meta_state_rows + blackboard_rows)

        # Only explicit named design records from blackboard / non-ledger state
        # populate active_design. Never promote arbitrary historical rows from
        # state.sqlite3 jobs/events/runs (including past eda_state_card receipts)
        # as an active design; expose the most recent historical design separately.
        named_active_sources = _named_objects(explicit_objects, ("active_design", "active_designs", "design_context"))
        active = {
            "scope_id": None, "lib": None, "cell": None, "view": None,
            "pdk": None, "stage": None, "stage_status": None,
        }
        if named_active_sources:
            active.update(_pick(named_active_sources, ACTIVE_ALIASES, preferred=("active_design", "design_context")))
        # A row-level status is useful only when a named active-design object
        # exists.  This prevents the jobs table's status from becoming a fake
        # stage status in an otherwise empty card.
        if active.get("stage_status") in (None, ""):
            for label, mapping in _named_objects(explicit_objects, ("active_design", "design_context")):
                if mapping.get("status") not in (None, ""):
                    active["stage_status"] = mapping["status"]
                    break

        recent_historical_design: dict[str, Any] | None = None
        if not named_active_sources and ledger_rows:
            def _row_sort_key(row: dict[str, Any]) -> tuple[float, str, str]:
                ts = row.get("updated") if row.get("updated") not in (None, "") else row.get("created")
                if isinstance(ts, (int, float)):
                    return (float(ts), "", str(row.get("id") or ""))
                try:
                    return (float(ts), "", str(row.get("id") or ""))
                except (TypeError, ValueError):
                    return (0.0, str(ts or ""), str(row.get("id") or ""))

            job_rows = [row for row in ledger_rows if row.get("_table") == "jobs"] or list(ledger_rows)
            sorted_job_rows = sorted(job_rows, key=_row_sort_key, reverse=True)
            primary_rows = [row for row in sorted_job_rows if str(row.get("tool") or "") not in meta_tools]
            fallback_rows = [row for row in sorted_job_rows if str(row.get("tool") or "") in meta_tools]
            for row in primary_rows + fallback_rows:
                row_objs = _objects([row])
                picked = _pick(row_objs, ACTIVE_ALIASES)
                if any(picked.get(k) not in (None, "") for k in ("lib", "cell", "pdk")):
                    recent_historical_design = {
                        "scope_id": row.get("run_id") or picked.get("scope_id"),
                        "lib": picked.get("lib"),
                        "cell": picked.get("cell"),
                        "view": picked.get("view"),
                        "pdk": picked.get("pdk"),
                        "stage": picked.get("stage"),
                        "stage_status": picked.get("stage_status"),
                    }
                    break

        revision_sources = _named_objects(objects, ("revisions", "revision", "design_revisions")) or objects
        revisions = {
            "schematic_sha256": None, "symbol_sha256": None,
            "layout_sha256": None, "tb_cell": None,
        }
        revisions.update(_pick(revision_sources, REVISION_ALIASES, preferred=("revisions", "revision")))
        metrics: dict[str, Any] = {"pre_sim": {}, "post_sim": {}}
        for phase in ("pre_sim", "post_sim"):
            sources = _named_objects(objects, (phase, phase.replace("_", "-"), phase + "_metrics"))
            if sources:
                metrics[phase] = _merge_named(sources)
            else:
                for _, mapping in objects:
                    for key, value in mapping.items():
                        if _norm(key) in {_norm(phase), _norm(phase + "_metrics")} and isinstance(value, dict):
                            metrics[phase] = dict(value)
                            break
                    if metrics[phase]:
                        break
        pv_sources = _named_objects(objects, ("pv_summary", "pv", "physical_verification", "verification"))
        pv = {
            "drc_violations": None, "lvs_status": None, "pex_status": None,
        }
        pv.update(_pick(pv_sources or objects, {
            "drc_violations": ("drc_violations", "drc_count", "drc", "violations"),
            "lvs_status": ("lvs_status", "lvs", "lvs_verdict"),
            "pex_status": ("pex_status", "pex", "pex_verdict"),
        }, preferred=("pv_summary", "physical_verification")))
        target_sources = _named_objects(objects, ("workspace_target", "workspace", "target"))
        target = {
            "project_dir": None, "cds_lib": None, "published_lib": None,
        }
        target.update(_pick(target_sources or objects, WORKSPACE_ALIASES, preferred=("workspace_target", "workspace")))
        if workspace_target:
            for key, value in workspace_target.items():
                if value not in (None, ""):
                    target.setdefault(key, value)

        pending = self.action_store.pending()
        pending_prompts = [
            {
                key: action.get(key)
                for key in ("prompt_id", "kind", "title", "summary", "created_at", "drift_detected")
                if action.get(key) not in (None, "")
            }
            for action in pending
        ]
        pending.extend(_blackboard_actions(blackboard_rows))
        unique: dict[str, dict[str, Any]] = {}
        for action in pending:
            key = str(action.get("prompt_id") or action.get("key") or sha256_json(action))
            unique.setdefault(key, {
                "prompt_id": action.get("prompt_id") or action.get("key"),
                "kind": action.get("kind", "action_required"),
                "title": action.get("title") or action.get("summary") or "Pending action",
            })
        pending = list(unique.values())
        pdk_profiles = (
            list(self._pdk_profiles)
            if self._pdk_profiles is not None
            else _discover_pdk_profiles(self.root)
        )
        card: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "security_profile": self.security_profile,
            "active_design": active,
            "recent_historical_design": recent_historical_design,
            "revisions": revisions,
            "metrics": metrics,
            "pv_summary": pv,
            "workspace_target": target,
            "pending_prompts": pending_prompts,
            "pending_actions": pending,
            "pdk_profiles": pdk_profiles,
            "truth_hierarchy": TRUTH_HIERARCHY,
        }
        if not pdk_profiles:
            card["pdk_setup_hint"] = PDK_SETUP_HINT
        card["compact_header"] = _compact_header(card)
        return card

    def refresh(self) -> dict[str, Any]:
        self._payload = self._assemble(workspace_target=self._payload.get("workspace_target"))
        return self.to_dict()

    def context_snapshot(self) -> dict[str, Any]:
        return {
            "active_design": self._payload["active_design"],
            "revisions": self._payload["revisions"],
            "metrics": self._payload["metrics"],
            "pv_summary": self._payload["pv_summary"],
            "workspace_target": self._payload["workspace_target"],
        }

    def live_snapshot_for_prompt(self, prompt: dict[str, Any] | None = None) -> dict[str, Any]:
        """Return a current state probe suitable for prompt re-verification."""

        self.refresh()
        snapshot = self.context_snapshot()
        if prompt and isinstance(prompt.get("context_snapshot"), dict):
            target = prompt["context_snapshot"].get("target")
            if target and snapshot.get("active_design"):
                snapshot["target"] = target
        return snapshot

    def to_dict(self) -> dict[str, Any]:
        return json.loads(json.dumps(self._payload, ensure_ascii=False))

    as_dict = to_dict

    @property
    def compact_header(self) -> str:
        return self._payload["compact_header"]

    def __getitem__(self, key: str) -> Any:
        return self._payload[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self._payload.get(key, default)

    def __iter__(self):
        return iter(self._payload)

    def __len__(self) -> int:
        return len(self._payload)

    def create_action_prompt(self, **kwargs: Any) -> dict[str, Any]:
        return self.action_store.create_action_prompt(**kwargs)

    def resolve_action_prompt(
        self,
        prompt_id: str,
        decision: str,
        *,
        live_snapshot_fn: Callable[..., Any] | None = None,
        expected_snapshot_sha256: str | None = None,
    ) -> dict[str, Any]:
        return self.action_store.resolve_action_prompt(
            prompt_id,
            decision,
            live_snapshot_fn=live_snapshot_fn,
            expected_snapshot_sha256=expected_snapshot_sha256,
        )


def _merge_named(sources: list[tuple[str | None, dict[str, Any]]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for _, mapping in sources:
        result.update({key: value for key, value in mapping.items() if not str(key).startswith("_")})
    return result


def _blackboard_actions(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    for row in rows:
        data = row.get("data") if isinstance(row.get("data"), dict) else {}
        action = data.get("action_required") if isinstance(data, dict) else None
        if action is None and isinstance(data, dict) and data.get("prompt_id"):
            action = data
        if isinstance(action, dict):
            actions.append(action)
        status = str(row.get("status") or "")
        key = str(row.get("key") or "")
        if action is None and (status in {"pending", "help_requested", "blocked"} or key.startswith("help/")) and key:
            actions.append({"key": key, "kind": data.get("kind", "action_required"),
                            "title": data.get("title") or row.get("summary") or key})
    return actions


def _compact_header(card: dict[str, Any]) -> str:
    body = {key: card[key] for key in (
        "schema_version", "security_profile", "active_design", "revisions", "metrics",
        "pv_summary", "workspace_target", "pending_prompts", "pending_actions", "truth_hierarchy",
    )}
    text = "EngineeringStateCard " + canonical(body)
    # A compact JSON line is intentionally easy to inject after context
    # compaction.  The fallback keeps all identity and gate values while the
    # full lossless card remains available from /api/state-card.
    if len(text) <= 960:
        return text
    compact = {
        "schema_version": card["schema_version"],
        "security_profile": card["security_profile"],
        "active_design": card["active_design"],
        "revisions": card["revisions"],
        "metrics": {
            phase: dict(list(values.items())[:12]) if isinstance(values, dict) else values
            for phase, values in card["metrics"].items()
        },
        "pv_summary": card["pv_summary"],
        "workspace_target": card["workspace_target"],
        "pending_prompts": [
            {key: item.get(key) for key in ("prompt_id", "kind", "title")}
            for item in card["pending_prompts"]
        ],
        "pending_actions": [
            {key: item.get(key) for key in ("prompt_id", "kind", "title")}
            for item in card["pending_actions"]
        ],
        "truth_hierarchy": card["truth_hierarchy"],
        "full_card_sha256": sha256_json(body),
    }
    result = "EngineeringStateCard " + canonical(compact)
    if len(result) <= 960:
        return result
    # Extremely large scalar receipts stay lossless in the API payload.  The
    # injection header retains identity, gate status and a reproducible digest.
    compact["metrics"] = {"pre_sim": {}, "post_sim": {}}
    compact["pending_actions"] = [
        {"prompt_id": item.get("prompt_id"), "kind": item.get("kind")}
        for item in card["pending_actions"]
    ]
    result = "EngineeringStateCard " + canonical(compact)
    if len(result) <= 960:
        return result
    compact["truth_hierarchy"] = "1>2>3"
    result = "EngineeringStateCard " + canonical(compact)
    if len(result) <= 960:
        return result
    active_dict = card["active_design"] if isinstance(card.get("active_design"), dict) else {}
    return "EngineeringStateCard " + canonical({
        "schema_version": card["schema_version"],
        "security_profile": card["security_profile"],
        "active_design": {
            key: str(active_dict.get(key, ""))[:96]
            for key in ("scope_id", "lib", "cell", "view", "pdk", "stage", "stage_status")
            if active_dict.get(key) not in (None, "")
        },
        "revisions": card["revisions"],
        "pv_summary": card["pv_summary"],
        "pending_actions": [{"prompt_id": item.get("prompt_id"), "kind": item.get("kind")}
                            for item in card["pending_actions"]],
        "full_card_sha256": sha256_json(body),
        "truth_hierarchy": "1>2>3",
    })


def build_state_card(data_dir: Path | str, *, security_profile: str = "personal", **kwargs: Any) -> dict[str, Any]:
    return EngineeringStateCard(data_dir, security_profile=security_profile, **kwargs).to_dict()


__all__ = [
    "ActionRequiredStore",
    "EngineeringStateCard",
    "SCHEMA_VERSION",
    "TRUTH_HIERARCHY",
    "build_state_card",
    "canonical",
    "create_action_prompt",
    "resolve_action_prompt",
    "sha256_json",
]
