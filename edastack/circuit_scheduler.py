"""Offline, durable scheduler for independent circuit work items.

The scheduler deliberately owns only a small SQLite queue.  Native EDA work is
performed by the caller after :meth:`CircuitScheduler.claim_next` returns a
lease.  Keeping admission and execution separate makes the queue useful in a
local process today and leaves a narrow seam for a future dashboard or worker
service.

No network or VM operation is performed by this module.  License information
is supplied through the injectable ``lmstat_probe`` callback and the heavy
native lock is an ordinary, caller-selected file path.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import sqlite3
import threading
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Literal


SCHEMA_VERSION = 1
LIGHT_POOL = "light_pool"
HEAVY_POOL = "heavy_pool"
POOL_NAMES = (LIGHT_POOL, HEAVY_POOL)


def _lexical_absolute(path: str | os.PathLike[str] | Path) -> Path:
    """Return an absolute path without resolving symlink targets."""

    return Path(os.path.abspath(os.fspath(Path(path).expanduser())))


def _reject_symlink_path(path: str | os.PathLike[str] | Path) -> Path:
    """Reject a target or any existing ancestor that is a symlink."""

    target = _lexical_absolute(path)
    for candidate in (target, *target.parents):
        try:
            if candidate.is_symlink():
                raise ValueError(f"Symlink path segment is not allowed: {candidate}")
        except OSError as exc:
            raise ValueError(f"Could not inspect path segment: {candidate}") from exc
    return target

LIGHT_STAGES = frozenset(
    {
        "schematic",
        "symbol",
        "pre_sim",
        "sizing",
        "specs",
        "design_diff",
        "state_card",
    }
)
HEAVY_STAGES = frozenset(
    {"layout", "drc", "lvs", "pex", "post_sim", "characterize"}
)


class LeaseError(ValueError):
    """Raised when a worker tries to mutate a lease it does not own."""


@dataclass(frozen=True, slots=True)
class LicenseStatus(Mapping[str, Any]):
    """A normalized FlexLM feature status.

    ``available`` is always a non-negative number.  A server that cannot be
    reached is represented with ``server_up=False`` and zero availability so a
    queued job can wait and be retried without being marked failed.
    """

    feature: str
    issued: int | None = None
    in_use: int | None = None
    available: int = 0
    server_up: bool = True
    reachable: bool = True
    reason: str | None = None
    reservations: tuple[str, ...] = field(default_factory=tuple)
    raw_output: str = ""

    @property
    def free(self) -> int:
        return self.available

    @property
    def is_available(self) -> bool:
        return self.server_up and self.reachable and self.available > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "feature": self.feature,
            "issued": self.issued,
            "in_use": self.in_use,
            "available": self.available,
            "server_up": self.server_up,
            "reachable": self.reachable,
            "reason": self.reason,
            "reservations": list(self.reservations),
            "raw_output": self.raw_output,
        }

    def __getitem__(self, key: str) -> Any:
        aliases = {
            "feature": "feature",
            "issued": "issued",
            "issued_count": "issued",
            "in_use": "in_use",
            "in_use_count": "in_use",
            "available": "available",
            "free": "available",
            "server_up": "server_up",
            "reachable": "reachable",
            "reason": "reason",
            "reservations": "reservations",
            "raw_output": "raw_output",
        }
        if key == "is_available":
            return self.is_available
        try:
            return self.to_dict()[aliases[key]]
        except KeyError as exc:
            raise KeyError(key) from exc

    def __iter__(self) -> Iterator[str]:
        return iter(self.to_dict())

    def __len__(self) -> int:
        return len(self.to_dict())


_TOTALS_RE = re.compile(
    r"total\s+of\s+(?P<issued>\d+)\s+licenses?\s+issued\s*;\s*"
    r"total\s+of\s+(?P<in_use>\d+)\s+licenses?\s+in\s+use",
    re.IGNORECASE,
)
_USERS_RE = re.compile(r"users\s+of\s+(?P<feature>.+?)\s*:\s*\(", re.IGNORECASE)
_FEATURE_RE = re.compile(
    r"(?:feature|users\s+of)\s*[:=]\s*[\"']?(?P<feature>[A-Za-z0-9_.:/-]+)",
    re.IGNORECASE,
)
_SERVER_DOWN_MARKERS = (
    "cannot connect to license server",
    "license server machine is down",
    "license server system is down",
    "connection to license server failed",
    "no server lines",
    "flexnet licensing error (-15",
    "flexlm error (-15",
    "error getting status",
    "server does not support this feature",
    "unable to connect",
    "connection refused",
    "timed out",
)
_FEATURE_MISSING_MARKERS = (
    "no such feature",
    "feature not found",
    "license feature not found",
)


def _clean_feature(value: Any) -> str:
    return str(value).strip().strip("()[]{}\"'").strip()


def _lookup_feature(statuses: Mapping[str, LicenseStatus], feature: str) -> LicenseStatus | None:
    if feature in statuses:
        return statuses[feature]
    wanted = _clean_feature(feature).casefold()
    for name, status in statuses.items():
        if _clean_feature(name).casefold() == wanted:
            return status
    return None


def parse_lmstat_output(
    output: str | bytes | None,
    feature: str | None = None,
) -> dict[str, LicenseStatus] | LicenseStatus:
    """Parse ``lmstat -a`` or ``lmstat -f <feature>`` output.

    The parser accepts the common FlexLM totals line, preserves reservation
    lines for diagnostics, and turns server-down/unreachable messages into a
    non-available status.  With ``feature`` supplied a single status is
    returned, including a synthetic unavailable status when the feature is not
    present in the output.
    """

    if output is None:
        text = ""
    elif isinstance(output, bytes):
        text = output.decode("utf-8", errors="replace")
    else:
        text = str(output)

    statuses: dict[str, LicenseStatus] = {}
    pending_feature: str | None = _clean_feature(feature) if feature else None
    reservation_lines: dict[str, list[str]] = {}
    server_down = False
    missing_feature = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        lower = line.casefold()
        if any(marker in lower for marker in _SERVER_DOWN_MARKERS):
            server_down = True
        if any(marker in lower for marker in _FEATURE_MISSING_MARKERS):
            missing_feature = True

        heading = _USERS_RE.search(line)
        if heading:
            pending_feature = _clean_feature(heading.group("feature"))
        else:
            explicit = _FEATURE_RE.search(line)
            if explicit:
                pending_feature = _clean_feature(explicit.group("feature"))

        totals = _TOTALS_RE.search(line)
        if totals:
            issued = int(totals.group("issued"))
            in_use = int(totals.group("in_use"))
            current = pending_feature or (_clean_feature(feature) if feature else "unknown")
            available = max(0, issued - in_use)
            statuses[current] = LicenseStatus(
                feature=current,
                issued=issued,
                in_use=in_use,
                available=available,
                server_up=not server_down,
                reachable=not server_down,
                reason=("server_unreachable" if server_down else None),
                raw_output=text,
            )

        if pending_feature and ("reserv" in lower or "reserved" in lower):
            reservation_lines.setdefault(pending_feature, []).append(line)

    if server_down:
        for name, status in list(statuses.items()):
            statuses[name] = LicenseStatus(
                feature=status.feature,
                issued=status.issued,
                in_use=status.in_use,
                available=0,
                server_up=False,
                reachable=False,
                reason="server_unreachable",
                reservations=tuple(reservation_lines.get(name, status.reservations)),
                raw_output=text,
            )

    for name, status in list(statuses.items()):
        if name in reservation_lines and not status.reservations:
            statuses[name] = LicenseStatus(
                feature=status.feature,
                issued=status.issued,
                in_use=status.in_use,
                available=status.available,
                server_up=status.server_up,
                reachable=status.reachable,
                reason=status.reason,
                reservations=tuple(reservation_lines[name]),
                raw_output=status.raw_output,
            )

    if feature is not None:
        wanted = _clean_feature(feature)
        found = _lookup_feature(statuses, wanted)
        if found is not None:
            return found
        reason = "feature_not_found" if missing_feature else "no_status"
        return LicenseStatus(
            feature=wanted,
            available=0,
            server_up=not server_down,
            reachable=not server_down,
            reason=("server_unreachable" if server_down else reason),
            raw_output=text,
        )
    return statuses


# Short aliases are useful to callers that use the command name as the API
# name and keep the public seam stable for future adapters.
parse_lmstat = parse_lmstat_output
parse_flexlm = parse_lmstat_output


@dataclass(frozen=True, slots=True)
class CircuitJob(Mapping[str, Any]):
    """Immutable projection of one queue row.

    It behaves like a mapping as well as a dataclass, allowing dashboard-style
    callers to use ``job["status"]`` while worker code can use attributes.
    """

    id: str
    circuit_id: str
    run_id: str
    workspace_dir: str
    cds_lib_path: str
    pdk_id: str
    stage: str
    pool: str
    priority: int
    owner_id: str
    project_id: str
    tenant_quota: dict[str, Any] | None
    status: str
    blocking_reason: str | None
    queue_position: int | None
    submitted_at: str
    started_at: str | None
    finished_at: str | None
    heartbeat_at: str | None
    lease_id: str | None
    worker_id: str | None
    attempts: int
    license_feature: str | None
    estimated_seconds: float | None
    result: Any = None
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def job_id(self) -> str:
        return self.id

    @property
    def workspace(self) -> str:
        return self.workspace_dir

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "job_id": self.id,
            "circuit_id": self.circuit_id,
            "run_id": self.run_id,
            "workspace_dir": self.workspace_dir,
            "cds_lib_path": self.cds_lib_path,
            "pdk_id": self.pdk_id,
            "stage": self.stage,
            "pool": self.pool,
            "priority": self.priority,
            "owner_id": self.owner_id,
            "project_id": self.project_id,
            "tenant_quota": self.tenant_quota,
            "status": self.status,
            "blocking_reason": self.blocking_reason,
            "queue_position": self.queue_position,
            "submitted_at": self.submitted_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "heartbeat_at": self.heartbeat_at,
            "lease_id": self.lease_id,
            "worker_id": self.worker_id,
            "attempts": self.attempts,
            "license_feature": self.license_feature,
            "estimated_seconds": self.estimated_seconds,
            "result": self.result,
            "error": self.error,
            "metadata": self.metadata,
        }

    as_dict = to_dict

    def __getitem__(self, key: str) -> Any:
        try:
            return self.to_dict()[key]
        except KeyError as exc:
            raise KeyError(key) from exc

    def __iter__(self) -> Iterator[str]:
        return iter(self.to_dict())

    def __len__(self) -> int:
        return len(self.to_dict())


def _json_load(value: str | None, default: Any = None) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _json_dump(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _pool_for_stage(stage: str, explicit_pool: str | None = None) -> str:
    if explicit_pool is not None:
        value = str(explicit_pool).strip().casefold()
        aliases = {"light": LIGHT_POOL, "heavy": HEAVY_POOL}
        value = aliases.get(value, value)
        if value not in POOL_NAMES:
            raise ValueError(f"pool must be one of {POOL_NAMES}, got {explicit_pool!r}")
        return value
    normalized = str(stage).strip().casefold()
    return HEAVY_POOL if normalized in HEAVY_STAGES else LIGHT_POOL


def _as_utc_datetime(value: Any) -> datetime:
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, (int, float)):
        result = datetime.fromtimestamp(value, tz=timezone.utc)
    else:
        result = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if result.tzinfo is None:
        result = result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    return _as_utc_datetime(value).isoformat(timespec="milliseconds")


def _coerce_license_status(value: Any, feature: str) -> LicenseStatus:
    if isinstance(value, LicenseStatus):
        return value
    if isinstance(value, Mapping):
        nested = _lookup_feature(value, feature) if value else None
        if isinstance(nested, (LicenseStatus, Mapping)) and nested is not value:
            return _coerce_license_status(nested, feature)
        issued_raw = value.get("issued", value.get("total", value.get("licenses_issued")))
        in_use_raw = value.get("in_use", value.get("used", value.get("licenses_in_use")))
        available_raw = value.get("available", value.get("free"))
        issued = int(issued_raw) if issued_raw is not None else None
        in_use = int(in_use_raw) if in_use_raw is not None else None
        if available_raw is None:
            available = max(0, issued - in_use) if issued is not None and in_use is not None else 0
        else:
            available = max(0, int(available_raw))
        server_up = bool(value.get("server_up", value.get("server", value.get("reachable", True))))
        reachable = bool(value.get("reachable", server_up))
        return LicenseStatus(
            feature=str(value.get("feature", feature)),
            issued=issued,
            in_use=in_use,
            available=available if server_up and reachable else 0,
            server_up=server_up,
            reachable=reachable,
            reason=value.get("reason"),
            reservations=tuple(value.get("reservations", ())),
            raw_output=str(value.get("raw_output", "")),
        )
    if isinstance(value, (tuple, list)) and len(value) >= 2:
        issued, in_use = int(value[0]), int(value[1])
        return LicenseStatus(feature, issued, in_use, max(0, issued - in_use))
    if isinstance(value, bool):
        return LicenseStatus(feature, available=1 if value else 0)
    if hasattr(value, "stdout") or hasattr(value, "stderr"):
        text = "\n".join(
            part
            for part in (getattr(value, "stdout", ""), getattr(value, "stderr", ""))
            if part
        )
        return _coerce_license_status(parse_lmstat_output(text, feature), feature)
    if isinstance(value, (str, bytes)):
        return _coerce_license_status(parse_lmstat_output(value, feature), feature)
    return LicenseStatus(feature=feature, available=0, server_up=False, reachable=False, reason="invalid_probe_result")


class CircuitScheduler:
    """SQLite-backed dual-pool admission controller.

    ``heavy_lock_path`` is intentionally optional.  Production code can pass
    ``.runtime/v12-live/vm_heavy.lock`` while offline callers and tests pass a
    temporary file.  The scheduler never discovers or contacts a VM itself.
    """

    def __init__(
        self,
        db_path: str | os.PathLike[str] | None = None,
        *,
        database: str | os.PathLike[str] | None = None,
        db: str | os.PathLike[str] | None = None,
        sqlite_path: str | os.PathLike[str] | None = None,
        root_dir: str | os.PathLike[str] | None = None,
        workspace_root: str | os.PathLike[str] | None = None,
        light_pool_concurrency: int = 4,
        heavy_pool_concurrency: int = 1,
        light_pool: int | None = None,
        heavy_pool: int | None = None,
        light_concurrency: int | None = None,
        heavy_concurrency: int | None = None,
        light_pool_size: int | None = None,
        heavy_pool_size: int | None = None,
        heavy_lock_path: str | os.PathLike[str] | None = None,
        lock_path: str | os.PathLike[str] | None = None,
        lmstat_probe: Callable[[str], Any] | Callable[[], Any] | None = None,
        license_probe: Callable[[str], Any] | Callable[[], Any] | None = None,
        heavy_license_features: Mapping[str, str] | None = None,
        lease_timeout: float = 300.0,
        tenant_quota: Mapping[str, Any] | None = None,
        clock: Callable[[], datetime | float] | None = None,
    ) -> None:
        if database is not None:
            db_path = database
        if db is not None:
            db_path = db
        if sqlite_path is not None:
            db_path = sqlite_path
        if workspace_root is not None:
            root_dir = workspace_root
        if light_pool is not None:
            light_pool_concurrency = light_pool
        if heavy_pool is not None:
            heavy_pool_concurrency = heavy_pool
        if light_concurrency is not None:
            light_pool_concurrency = light_concurrency
        if heavy_concurrency is not None:
            heavy_pool_concurrency = heavy_concurrency
        if light_pool_size is not None:
            light_pool_concurrency = light_pool_size
        if heavy_pool_size is not None:
            heavy_pool_concurrency = heavy_pool_size
        if int(light_pool_concurrency) < 1:
            raise ValueError("light_pool_concurrency must be >= 1")
        if int(heavy_pool_concurrency) < 1:
            raise ValueError("heavy_pool_concurrency must be >= 1")
        if lease_timeout <= 0:
            raise ValueError("lease_timeout must be positive")

        self.light_pool_concurrency = int(light_pool_concurrency)
        self.heavy_pool_concurrency = int(heavy_pool_concurrency)
        self.pool_capacity = {
            LIGHT_POOL: self.light_pool_concurrency,
            HEAVY_POOL: self.heavy_pool_concurrency,
        }
        self.root_dir = _lexical_absolute(
            root_dir if root_dir is not None else Path.cwd() / ".runtime" / "circuit-sandboxes"
        )
        _reject_symlink_path(self.root_dir)
        self.root_dir.mkdir(parents=True, exist_ok=True)
        if db_path is None:
            db_path = Path.cwd() / ".runtime" / "circuit_scheduler.sqlite3"
        if str(db_path) == ":memory:":
            self.db_path: str | Path = ":memory:"
            connection_target = ":memory:"
        else:
            self.db_path = Path(db_path).expanduser()
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            connection_target = str(self.db_path)
        if lock_path is not None:
            heavy_lock_path = lock_path
        self.heavy_lock_path = Path(heavy_lock_path).expanduser() if heavy_lock_path is not None else None
        self.lmstat_probe = lmstat_probe or license_probe
        self.heavy_license_features = {
            str(key).strip().casefold(): str(value)
            for key, value in (heavy_license_features or {}).items()
        }
        self.lease_timeout = float(lease_timeout)
        self.tenant_quota = dict(tenant_quota) if tenant_quota is not None else None
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._db_lock = threading.RLock()
        self._lock_guard = threading.RLock()
        self._held_locks: dict[str, Any] = {}
        self._conn = sqlite3.connect(
            connection_target,
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout = 30000")
        self._conn.execute("PRAGMA foreign_keys = ON")
        if connection_target != ":memory:":
            self._conn.execute("PRAGMA journal_mode = WAL")
        self._create_schema()

    def _create_schema(self) -> None:
        with self._db_lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS scheduler_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                INSERT OR IGNORE INTO scheduler_meta(key, value)
                    VALUES ('schema_version', '1');
                CREATE TABLE IF NOT EXISTS circuit_jobs (
                    id TEXT PRIMARY KEY,
                    circuit_id TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    workspace_dir TEXT NOT NULL,
                    cds_lib_path TEXT NOT NULL,
                    pdk_id TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    pool TEXT NOT NULL CHECK (pool IN ('light_pool', 'heavy_pool')),
                    priority INTEGER NOT NULL DEFAULT 0,
                    owner_id TEXT NOT NULL DEFAULT 'local',
                    project_id TEXT NOT NULL DEFAULT 'default',
                    tenant_quota_json TEXT,
                    status TEXT NOT NULL DEFAULT 'queued',
                    blocking_reason TEXT,
                    submitted_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    heartbeat_at TEXT,
                    lease_id TEXT,
                    worker_id TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    license_feature TEXT,
                    estimated_seconds REAL,
                    result_json TEXT,
                    error TEXT,
                    metadata_json TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_circuit_jobs_queue
                    ON circuit_jobs(pool, status, priority DESC, submitted_at, id);
                CREATE INDEX IF NOT EXISTS idx_circuit_jobs_tenant
                    ON circuit_jobs(owner_id, project_id, status, pool);
                """
            )

    def _now(self) -> datetime:
        return _as_utc_datetime(self._clock())

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        with self._db_lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.rollback()
                raise
            else:
                self._conn.commit()

    @staticmethod
    def _id(value: Any) -> str:
        if isinstance(value, CircuitJob):
            return value.id
        if isinstance(value, Mapping):
            result = value.get("id", value.get("job_id"))
            if result is None:
                raise KeyError("job id")
            return str(result)
        return str(value)

    @staticmethod
    def _ref(value: Any) -> tuple[str, str | None, str | None]:
        if isinstance(value, CircuitJob):
            return value.id, value.worker_id, value.lease_id
        if isinstance(value, Mapping):
            return (
                str(value.get("id", value.get("job_id"))),
                value.get("worker_id"),
                value.get("lease_id"),
            )
        return str(value), None, None

    def _read_row(self, job_id: str) -> sqlite3.Row:
        with self._db_lock:
            row = self._conn.execute("SELECT * FROM circuit_jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(f"unknown circuit job {job_id}")
        return row

    def _queue_positions(self, rows: Iterable[sqlite3.Row] | None = None) -> dict[str, int]:
        if rows is None:
            with self._db_lock:
                rows = self._conn.execute(
                    "SELECT id, pool, priority, submitted_at FROM circuit_jobs WHERE status = 'queued'"
                ).fetchall()
        grouped: dict[str, list[sqlite3.Row]] = {LIGHT_POOL: [], HEAVY_POOL: []}
        for row in rows:
            if row["pool"] in grouped:
                grouped[row["pool"]].append(row)
        positions: dict[str, int] = {}
        for pool, pool_rows in grouped.items():
            pool_rows.sort(key=lambda item: (-int(item["priority"]), item["submitted_at"], item["id"]))
            positions.update({row["id"]: index for index, row in enumerate(pool_rows, start=1)})
        return positions

    def _job_from_row(self, row: sqlite3.Row, positions: Mapping[str, int] | None = None) -> CircuitJob:
        if positions is None:
            positions = self._queue_positions()
        return CircuitJob(
            id=row["id"],
            circuit_id=row["circuit_id"],
            run_id=row["run_id"],
            workspace_dir=row["workspace_dir"],
            cds_lib_path=row["cds_lib_path"],
            pdk_id=row["pdk_id"],
            stage=row["stage"],
            pool=row["pool"],
            priority=int(row["priority"]),
            owner_id=row["owner_id"],
            project_id=row["project_id"],
            tenant_quota=_json_load(row["tenant_quota_json"]),
            status=row["status"],
            blocking_reason=row["blocking_reason"],
            queue_position=positions.get(row["id"]) if row["status"] == "queued" else None,
            submitted_at=row["submitted_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            heartbeat_at=row["heartbeat_at"],
            lease_id=row["lease_id"],
            worker_id=row["worker_id"],
            attempts=int(row["attempts"]),
            license_feature=row["license_feature"],
            estimated_seconds=row["estimated_seconds"],
            result=_json_load(row["result_json"]),
            error=row["error"],
            metadata=_json_load(row["metadata_json"], {}) or {},
        )

    def get_job(self, job: Any) -> CircuitJob:
        row = self._read_row(self._id(job))
        return self._job_from_row(row)

    job = get_job

    def list_jobs(
        self,
        *,
        owner_id: str | None = None,
        project_id: str | None = None,
        circuit_id: str | None = None,
        statuses: Iterable[str] | None = None,
    ) -> list[CircuitJob]:
        clauses: list[str] = []
        values: list[Any] = []
        if owner_id is not None:
            clauses.append("owner_id = ?")
            values.append(owner_id)
        if project_id is not None:
            clauses.append("project_id = ?")
            values.append(project_id)
        if circuit_id is not None:
            clauses.append("circuit_id = ?")
            values.append(circuit_id)
        status_values = list(statuses) if statuses is not None else []
        if status_values:
            clauses.append("status IN (" + ",".join("?" for _ in status_values) + ")")
            values.extend(status_values)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT * FROM circuit_jobs" + where + " ORDER BY submitted_at, id", values
            ).fetchall()
            positions = self._queue_positions()
        return [self._job_from_row(row, positions) for row in rows]

    def submit(
        self,
        circuit_id: str | Mapping[str, Any],
        run_id: str | None = None,
        workspace_dir: str | os.PathLike[str] | None = None,
        cds_lib_path: str | os.PathLike[str] | None = None,
        pdk_id: str = "unknown",
        stage: str = "schematic",
        priority: int = 0,
        *,
        pool: str | None = None,
        owner_id: str = "local",
        project_id: str = "default",
        tenant_quota: Mapping[str, Any] | None = None,
        license_feature: str | None = None,
        estimated_seconds: float | None = None,
        metadata: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> CircuitJob:
        """Create a queued job and its isolated workspace/cds.lib paths."""

        if isinstance(circuit_id, Mapping):
            payload = dict(circuit_id)
            circuit_id = payload.pop("circuit_id", payload.pop("circuit", None))
            if circuit_id is None:
                raise ValueError("circuit_id is required")
            # Mapping payloads are convenient for HTTP/dashboard adapters and
            # use the same validation path as keyword arguments.
            if run_id is None:
                run_id = payload.pop("run_id", None)
            if workspace_dir is None:
                workspace_dir = payload.pop("workspace_dir", None)
            if cds_lib_path is None:
                cds_lib_path = payload.pop("cds_lib_path", None)
            pdk_id = payload.pop("pdk_id", pdk_id)
            stage = payload.pop("stage", stage)
            priority = payload.pop("priority", priority)
            pool = payload.pop("pool", pool)
            owner_id = payload.pop("owner_id", owner_id)
            project_id = payload.pop("project_id", project_id)
            tenant_quota = payload.pop("tenant_quota", tenant_quota)
            license_feature = payload.pop("license_feature", payload.pop("feature", license_feature))
            estimated_seconds = payload.pop("estimated_seconds", estimated_seconds)
            metadata = payload.pop("metadata", metadata)
            if payload:
                kwargs = {**payload, **kwargs}
        if kwargs:
            # Common spelling used by API clients.  It is harmless to accept
            # these aliases while still rejecting genuinely unknown inputs.
            if "feature" in kwargs and license_feature is None:
                license_feature = kwargs.pop("feature")
            if "eta_seconds" in kwargs and estimated_seconds is None:
                estimated_seconds = kwargs.pop("eta_seconds")
            if kwargs:
                unknown = ", ".join(sorted(kwargs))
                raise TypeError(f"unexpected submit arguments: {unknown}")
        circuit_id = str(circuit_id).strip()
        if not circuit_id:
            raise ValueError("circuit_id is required")
        run_id = str(run_id or f"run-{uuid.uuid4().hex}").strip()
        if not run_id:
            raise ValueError("run_id is required")
        if any(
            value in {".", ".."} or "\x00" in value or Path(value).name != value
            for value in (circuit_id, run_id)
        ):
            raise ValueError("circuit_id and run_id must be single path segments")
        stage = str(stage).strip().casefold()
        if not stage:
            raise ValueError("stage is required")
        pool_name = _pool_for_stage(stage, pool)
        owner_id = str(owner_id or "local")
        project_id = str(project_id or "default")
        if tenant_quota is not None and not isinstance(tenant_quota, Mapping):
            raise TypeError("tenant_quota must be a mapping or None")

        workspace = (
            _lexical_absolute(workspace_dir)
            if workspace_dir is not None
            else _lexical_absolute(self.root_dir / circuit_id / run_id)
        )
        if workspace == self.root_dir or not workspace.is_relative_to(self.root_dir):
            raise ValueError("job workspace must stay inside the scheduler root")
        _reject_symlink_path(workspace)
        workspace.mkdir(parents=True, exist_ok=True)
        if cds_lib_path is not None:
            candidate = Path(cds_lib_path).expanduser()
            cds_lib = _lexical_absolute(candidate if candidate.is_absolute() else workspace / candidate)
        else:
            cds_lib = _lexical_absolute(workspace / "cds.lib")
        if cds_lib == workspace or not cds_lib.is_relative_to(workspace):
            raise ValueError("cds.lib path must stay inside the job workspace")
        _reject_symlink_path(cds_lib)
        cds_lib.parent.mkdir(parents=True, exist_ok=True)
        cds_lib.touch(exist_ok=True)

        job_id = f"job_{uuid.uuid4().hex}"
        now = _iso(self._now())
        feature = str(license_feature).strip() if license_feature is not None else None
        with self._transaction() as conn:
            conn.execute(
                """
                INSERT INTO circuit_jobs(
                    id, circuit_id, run_id, workspace_dir, cds_lib_path, pdk_id,
                    stage, pool, priority, owner_id, project_id, tenant_quota_json,
                    status, blocking_reason, submitted_at, license_feature,
                    estimated_seconds, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', NULL, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    circuit_id,
                    run_id,
                    str(workspace),
                    str(cds_lib),
                    str(pdk_id),
                    stage,
                    pool_name,
                    int(priority),
                    owner_id,
                    project_id,
                    _json_dump(dict(tenant_quota) if tenant_quota is not None else None),
                    now,
                    feature,
                    float(estimated_seconds) if estimated_seconds is not None else None,
                    _json_dump(dict(metadata) if metadata is not None else {}),
                ),
            )
        return self.get_job(job_id)

    def _quota_limit(self, row: sqlite3.Row, pool: str) -> int | None:
        quota = _json_load(row["tenant_quota_json"])
        if quota is None:
            quota = self.tenant_quota
        if not isinstance(quota, Mapping):
            return None

        owner = row["owner_id"]
        project = row["project_id"]

        def direct(mapping: Mapping[str, Any]) -> int | None:
            aliases = (
                pool,
                "light" if pool == LIGHT_POOL else "heavy",
                f"max_active_{pool}",
                f"max_{pool}",
                f"max_active_{'light' if pool == LIGHT_POOL else 'heavy'}",
            )
            for key in aliases:
                if key in mapping and mapping[key] is not None:
                    return max(0, int(mapping[key]))
            active = mapping.get("max_active")
            if isinstance(active, Mapping):
                return direct(active)
            return None

        # Direct quotas are the common single-user shape.
        value = direct(quota)
        if value is not None:
            return value

        # Accept explicit owner/project namespaces without imposing an ORM.
        for namespace, key in (("tenants", f"{owner}:{project}"), ("owners", owner), ("projects", project)):
            scoped = quota.get(namespace)
            if isinstance(scoped, Mapping) and key in scoped:
                item = scoped[key]
                if isinstance(item, Mapping):
                    value = direct(item)
                    if value is not None:
                        return value
        scoped_owner = quota.get(owner)
        if isinstance(scoped_owner, Mapping):
            scoped_project = scoped_owner.get(project, scoped_owner)
            if isinstance(scoped_project, Mapping):
                value = direct(scoped_project)
                if value is not None:
                    return value
        default = quota.get("default")
        if isinstance(default, Mapping):
            return direct(default)
        return None

    def _active_counts(self, conn: sqlite3.Connection) -> dict[str, int]:
        counts = {LIGHT_POOL: 0, HEAVY_POOL: 0}
        rows = conn.execute(
            "SELECT pool, COUNT(*) AS count FROM circuit_jobs WHERE status = 'running' GROUP BY pool"
        ).fetchall()
        for row in rows:
            counts[row["pool"]] = int(row["count"])
        return counts

    def _tenant_active_count(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        pool: str,
    ) -> int:
        value = conn.execute(
            """
            SELECT COUNT(*) FROM circuit_jobs
            WHERE status = 'running' AND pool = ? AND owner_id = ? AND project_id = ?
            """,
            (pool, row["owner_id"], row["project_id"]),
        ).fetchone()[0]
        return int(value)

    def _feature_for(self, row: sqlite3.Row) -> str:
        if row["license_feature"]:
            return row["license_feature"]
        return self.heavy_license_features.get(row["stage"].casefold(), row["stage"])

    def _probe(self, feature: str) -> LicenseStatus:
        if self.lmstat_probe is None:
            return LicenseStatus(feature=feature, available=1)
        try:
            try:
                value = self.lmstat_probe(feature)  # type: ignore[misc]
            except TypeError:
                value = self.lmstat_probe()  # type: ignore[call-arg]
            return _coerce_license_status(value, feature)
        except Exception as exc:  # probe failure is a queue hold, never a job failure
            return LicenseStatus(
                feature=feature,
                available=0,
                server_up=False,
                reachable=False,
                reason=f"probe_error:{exc}",
            )

    def _acquire_heavy_lock(self, job_id: str) -> Any | None:
        if self.heavy_lock_path is None:
            return None
        self.heavy_lock_path.parent.mkdir(parents=True, exist_ok=True)
        paths = (self.heavy_lock_path,) if self.heavy_pool_concurrency == 1 else tuple(
            Path(f"{self.heavy_lock_path}.slot{slot}") for slot in range(self.heavy_pool_concurrency)
        )
        for path in paths:
            handle = path.open("a+")
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, OSError) as exc:
                handle.close()
                if isinstance(exc, OSError) and exc.errno not in (errno.EACCES, errno.EAGAIN):
                    # A transient lock error is handled as contention.  The
                    # caller still sees a deterministic waiting reason.
                    continue
                continue
            with self._lock_guard:
                self._held_locks[job_id] = handle
            return handle
        return None

    def _release_heavy_lock(self, job_id: str) -> None:
        with self._lock_guard:
            handle = self._held_locks.pop(job_id, None)
        if handle is not None:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()

    def claim_next(
        self,
        worker_id: str | None = None,
        *,
        pool: str | None = None,
        owner_id: str | None = None,
        project_id: str | None = None,
        lease_id: str | None = None,
    ) -> CircuitJob | None:
        """Claim the highest-priority eligible queued job.

        A license shortage, tenant quota, pool saturation, or external heavy
        lock leaves the row queued with an explanatory ``blocking_reason``.
        """

        if pool is not None:
            pool = _pool_for_stage("", pool)
        worker = str(worker_id or f"worker-{uuid.uuid4().hex}")
        held_for_candidate: tuple[str, Any] | None = None
        with self._transaction() as conn:
            clauses = ["status = 'queued'"]
            values: list[Any] = []
            if pool is not None:
                clauses.append("pool = ?")
                values.append(pool)
            if owner_id is not None:
                clauses.append("owner_id = ?")
                values.append(owner_id)
            if project_id is not None:
                clauses.append("project_id = ?")
                values.append(project_id)
            rows = conn.execute(
                "SELECT * FROM circuit_jobs WHERE "
                + " AND ".join(clauses)
                + " ORDER BY priority DESC, submitted_at ASC, id ASC",
                values,
            ).fetchall()
            active = self._active_counts(conn)
            claimed_id: str | None = None
            for row in rows:
                row_pool = row["pool"]
                if active[row_pool] >= self.pool_capacity[row_pool]:
                    conn.execute(
                        "UPDATE circuit_jobs SET blocking_reason = ? WHERE id = ? AND status = 'queued'",
                        (f"waiting_for_{row_pool}_capacity", row["id"]),
                    )
                    continue

                limit = self._quota_limit(row, row_pool)
                if limit is not None and self._tenant_active_count(conn, row, row_pool) >= limit:
                    conn.execute(
                        "UPDATE circuit_jobs SET blocking_reason = ? WHERE id = ? AND status = 'queued'",
                        (f"waiting_for_tenant_quota:{row_pool}", row["id"]),
                    )
                    continue

                if row_pool == HEAVY_POOL:
                    feature = self._feature_for(row)
                    status = self._probe(feature)
                    if not status.is_available:
                        conn.execute(
                            "UPDATE circuit_jobs SET blocking_reason = ? WHERE id = ? AND status = 'queued'",
                            (f"waiting_for_license:{feature}", row["id"]),
                        )
                        continue
                    handle = self._acquire_heavy_lock(row["id"])
                    if self.heavy_lock_path is not None and handle is None:
                        conn.execute(
                            "UPDATE circuit_jobs SET blocking_reason = ? WHERE id = ? AND status = 'queued'",
                            ("waiting_for_heavy_lock", row["id"]),
                        )
                        continue
                    if handle is not None:
                        held_for_candidate = (row["id"], handle)

                new_lease = lease_id or f"lease_{uuid.uuid4().hex}"
                now = _iso(self._now())
                updated = conn.execute(
                    """
                    UPDATE circuit_jobs SET
                        status = 'running', started_at = COALESCE(started_at, ?),
                        finished_at = NULL, heartbeat_at = ?, lease_id = ?, worker_id = ?,
                        attempts = attempts + 1, blocking_reason = NULL
                    WHERE id = ? AND status = 'queued'
                    """,
                    (now, now, new_lease, worker, row["id"]),
                )
                if updated.rowcount == 1:
                    claimed_id = row["id"]
                    active[row_pool] += 1
                    break
                self._release_heavy_lock(row["id"])
                held_for_candidate = None

            if claimed_id is None:
                if held_for_candidate is not None:
                    self._release_heavy_lock(held_for_candidate[0])
                return None
        return self.get_job(claimed_id)

    def _assert_lease(
        self,
        row: sqlite3.Row,
        worker_id: str | None,
        lease_id: str | None,
    ) -> None:
        if row["status"] != "running":
            raise LeaseError(f"job {row['id']} is not running (status={row['status']})")
        if not worker_id or not row["worker_id"] or row["worker_id"] != worker_id:
            raise LeaseError(f"job {row['id']} is leased by another worker")
        if not lease_id or not row["lease_id"] or row["lease_id"] != lease_id:
            raise LeaseError(f"job {row['id']} has a different lease")

    def heartbeat(
        self,
        job: Any,
        worker_id: str | None = None,
        *,
        lease_id: str | None = None,
    ) -> CircuitJob:
        job_id, ref_worker, ref_lease = self._ref(job)
        worker_id = ref_worker if worker_id is None else str(worker_id)
        lease_id = ref_lease if lease_id is None else str(lease_id)
        now = _iso(self._now())
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM circuit_jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown circuit job {job_id}")
            self._assert_lease(row, worker_id, lease_id)
            if row["status"] != "running":
                raise LeaseError(f"job {job_id} is not running")
            conn.execute(
                "UPDATE circuit_jobs SET heartbeat_at = ?, blocking_reason = NULL WHERE id = ?",
                (now, job_id),
            )
        return self.get_job(job_id)

    def complete(
        self,
        job: Any,
        worker_id: str | Mapping[str, Any] | None = None,
        result: Any = None,
        *,
        lease_id: str | None = None,
    ) -> CircuitJob:
        if result is None and isinstance(worker_id, (Mapping, list, tuple)):
            result, worker_id = worker_id, None
        job_id, ref_worker, ref_lease = self._ref(job)
        worker_id = str(worker_id) if worker_id is not None else ref_worker
        lease_id = lease_id or ref_lease
        now = _iso(self._now())
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM circuit_jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown circuit job {job_id}")
            self._assert_lease(row, worker_id, lease_id)
            conn.execute(
                """
                UPDATE circuit_jobs SET status = 'completed', finished_at = ?,
                    blocking_reason = NULL, lease_id = NULL, worker_id = NULL,
                    heartbeat_at = NULL, result_json = ?, error = NULL
                WHERE id = ?
                """,
                (now, _json_dump(result), job_id),
            )
        self._release_heavy_lock(job_id)
        return self.get_job(job_id)

    def fail(
        self,
        job: Any,
        worker_id: str | None = None,
        error: Any = None,
        *,
        lease_id: str | None = None,
    ) -> CircuitJob:
        job_id, ref_worker, ref_lease = self._ref(job)
        worker_id = ref_worker if worker_id is None else str(worker_id)
        lease_id = ref_lease if lease_id is None else str(lease_id)
        now = _iso(self._now())
        message = str(error) if error is not None else "job failed"
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM circuit_jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown circuit job {job_id}")
            self._assert_lease(row, worker_id, lease_id)
            conn.execute(
                """
                UPDATE circuit_jobs SET status = 'failed', finished_at = ?,
                    blocking_reason = NULL, lease_id = NULL, worker_id = NULL,
                    heartbeat_at = NULL, error = ?, result_json = NULL
                WHERE id = ?
                """,
                (now, message, job_id),
            )
        self._release_heavy_lock(job_id)
        return self.get_job(job_id)

    def pause(self, job: Any, reason: str = "paused") -> CircuitJob:
        job_id = self._id(job)
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM circuit_jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown circuit job {job_id}")
            if row["status"] in {"completed", "failed", "cancelled"}:
                return self._job_from_row(row)
            conn.execute(
                """
                UPDATE circuit_jobs SET status = 'paused', blocking_reason = ?,
                    lease_id = NULL, worker_id = NULL, heartbeat_at = NULL
                WHERE id = ?
                """,
                (str(reason), job_id),
            )
        self._release_heavy_lock(job_id)
        return self.get_job(job_id)

    def resume(self, job: Any) -> CircuitJob:
        job_id = self._id(job)
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM circuit_jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown circuit job {job_id}")
            if row["status"] == "paused":
                conn.execute(
                    "UPDATE circuit_jobs SET status = 'queued', blocking_reason = NULL WHERE id = ?",
                    (job_id,),
                )
        return self.get_job(job_id)

    def cancel(self, job: Any, reason: str = "cancelled") -> CircuitJob:
        job_id = self._id(job)
        now = _iso(self._now())
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM circuit_jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown circuit job {job_id}")
            if row["status"] not in {"completed", "failed", "cancelled"}:
                conn.execute(
                    """
                    UPDATE circuit_jobs SET status = 'cancelled', finished_at = ?,
                        blocking_reason = ?, lease_id = NULL, worker_id = NULL, heartbeat_at = NULL
                    WHERE id = ?
                    """,
                    (now, str(reason), job_id),
                )
        self._release_heavy_lock(job_id)
        return self.get_job(job_id)

    def reprioritize(self, job: Any, priority: int | None = None, *, new_priority: int | None = None) -> CircuitJob:
        if priority is None:
            priority = new_priority
        if priority is None:
            raise ValueError("priority is required")
        job_id = self._id(job)
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM circuit_jobs WHERE id = ?", (job_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown circuit job {job_id}")
            conn.execute("UPDATE circuit_jobs SET priority = ? WHERE id = ?", (int(priority), job_id))
        return self.get_job(job_id)

    def reap_stale_leases(
        self,
        stale_after: float | None = None,
        *,
        max_age_seconds: float | None = None,
        now: datetime | float | None = None,
    ) -> int:
        """Return running leases to the queue after a heartbeat timeout."""

        age = float(max_age_seconds if max_age_seconds is not None else stale_after or self.lease_timeout)
        if age <= 0:
            raise ValueError("stale_after must be positive")
        current = _as_utc_datetime(now) if now is not None else self._now()
        cutoff = current - timedelta(seconds=age)
        stale_ids: list[str] = []
        with self._transaction() as conn:
            rows = conn.execute(
                "SELECT id, heartbeat_at, started_at FROM circuit_jobs WHERE status = 'running'"
            ).fetchall()
            for row in rows:
                last = row["heartbeat_at"] or row["started_at"]
                if last is None or _as_utc_datetime(last) <= cutoff:
                    stale_ids.append(row["id"])
                    conn.execute(
                        """
                        UPDATE circuit_jobs SET status = 'queued', blocking_reason = 'stale_lease_requeued',
                            started_at = NULL, finished_at = NULL, heartbeat_at = NULL,
                            lease_id = NULL, worker_id = NULL, result_json = NULL, error = NULL
                        WHERE id = ? AND status = 'running'
                        """,
                        (row["id"],),
                    )
        for job_id in stale_ids:
            self._release_heavy_lock(job_id)
        return len(stale_ids)

    reap = reap_stale_leases

    def dashboard_snapshot(
        self,
        *,
        owner_id: str | None = None,
        project_id: str | None = None,
        circuit_id: str | None = None,
        include_finished: bool = True,
    ) -> dict[str, Any]:
        clauses: list[str] = []
        values: list[Any] = []
        if owner_id is not None:
            clauses.append("owner_id = ?")
            values.append(owner_id)
        if project_id is not None:
            clauses.append("project_id = ?")
            values.append(project_id)
        if circuit_id is not None:
            clauses.append("circuit_id = ?")
            values.append(circuit_id)
        if not include_finished:
            clauses.append("status IN ('queued', 'running', 'paused')")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._db_lock:
            rows = self._conn.execute(
                "SELECT * FROM circuit_jobs" + where + " ORDER BY priority DESC, submitted_at ASC, id ASC",
                values,
            ).fetchall()
            all_rows = self._conn.execute("SELECT * FROM circuit_jobs").fetchall()
            # Queue positions are a projection of the requested tenant view.
            # Computing them from all rows leaks unrelated tenants' position
            # into a filtered dashboard.
            positions = self._queue_positions(rows)

        jobs = [self._job_from_row(row, positions).to_dict() for row in rows]
        pools: dict[str, dict[str, Any]] = {}
        for pool_name in POOL_NAMES:
            global_pool_rows = [row for row in all_rows if row["pool"] == pool_name]
            pool_rows = [row for row in rows if row["pool"] == pool_name]
            global_active = sum(row["status"] == "running" for row in global_pool_rows)
            global_queued = sum(row["status"] == "queued" for row in global_pool_rows)
            global_paused = sum(row["status"] == "paused" for row in global_pool_rows)
            pools[pool_name] = {
                "capacity": self.pool_capacity[pool_name],
                "active": sum(row["status"] == "running" for row in pool_rows),
                "queued": sum(row["status"] == "queued" for row in pool_rows),
                "paused": sum(row["status"] == "paused" for row in pool_rows),
                "available_slots": max(
                    0,
                    self.pool_capacity[pool_name]
                    - sum(row["status"] == "running" for row in pool_rows),
                ),
                "global": {
                    "active": global_active,
                    "queued": global_queued,
                    "paused": global_paused,
                    "available_slots": max(0, self.pool_capacity[pool_name] - global_active),
                },
            }
        return {
            "schema_version": SCHEMA_VERSION,
            "generated_at": _iso(self._now()),
            "filters": {
                "owner_id": owner_id,
                "project_id": project_id,
                "circuit_id": circuit_id,
            },
            "pools": pools,
            "jobs": jobs,
            "queue": [job for job in jobs if job["status"] == "queued"],
        }

    snapshot = dashboard_snapshot

    def close(self) -> None:
        with self._lock_guard:
            ids = list(self._held_locks)
        for job_id in ids:
            self._release_heavy_lock(job_id)
        with self._db_lock:
            self._conn.close()

    def __enter__(self) -> "CircuitScheduler":
        return self

    def __exit__(self, *_args: Any) -> None:
        self.close()


# A concise alias helps integrations that call the component simply Scheduler.
Scheduler = CircuitScheduler


__all__ = [
    "CircuitJob",
    "CircuitScheduler",
    "HEAVY_POOL",
    "HEAVY_STAGES",
    "LIGHT_POOL",
    "LIGHT_STAGES",
    "LeaseError",
    "LicenseStatus",
    "POOL_NAMES",
    "SCHEMA_VERSION",
    "Scheduler",
    "parse_flexlm",
    "parse_lmstat",
    "parse_lmstat_output",
]
