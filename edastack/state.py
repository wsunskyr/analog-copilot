"""Transactional job/event ledger; interruption is explicit, never an automatic replay."""
import hashlib
import json
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

TERMINAL = {"succeeded", "failed", "cancelled", "interrupted"}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def identifier(value):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value):
        raise ValueError("Identifier must contain only letters, digits, underscore or hyphen")
    return value


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(path)


class State:
    def __init__(self, data_dir):
        self.root = Path(data_dir)
        self.path = self.root / "state.sqlite3"
        self.root.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, created REAL, intent TEXT);
                CREATE TABLE IF NOT EXISTS jobs(
                  id TEXT PRIMARY KEY, run_id TEXT, parent_id TEXT, tool TEXT, args TEXT,
                  input_hash TEXT, status TEXT, created REAL, updated REAL, observation TEXT,
                  idempotency_key TEXT UNIQUE);
                CREATE TABLE IF NOT EXISTS events(
                  seq INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, time REAL, kind TEXT, payload TEXT);
                CREATE INDEX IF NOT EXISTS runs_dashboard_order ON runs(created DESC, id DESC);
                CREATE INDEX IF NOT EXISTS jobs_dashboard_terminal ON jobs(updated DESC, id DESC)
                  WHERE status IN ('succeeded','failed','cancelled','interrupted');
                CREATE INDEX IF NOT EXISTS jobs_dashboard_run ON jobs(run_id, updated DESC, id DESC);
                CREATE INDEX IF NOT EXISTS events_job_status ON events(job_id, time) WHERE kind='status';
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def recover(self):
        with self.connect() as db:
            jobs = db.execute("SELECT id FROM jobs WHERE status IN ('queued','running','cancel_requested')").fetchall()
            for row in jobs:
                obs = {"execution_status": "failed", "verification_status": "not_evaluated", "evidence_level": "administrative",
                       "summary": "Service restarted; inspect remote receipt before an explicit resume.",
                       "errors": ["Interrupted execution; remote effects may have occurred"]}
                db.execute("UPDATE jobs SET status='interrupted', updated=?, observation=? WHERE id=?",
                           (time.time(), canonical(obs), row["id"]))
        return len(jobs)

    def create_job(self, tool, arguments, run_id=None, parent_id=None, idempotency_key=None):
        requested_run_id = run_id
        run_id = identifier(run_id) if run_id else "run_" + uuid.uuid4().hex[:16]
        input_hash = digest({"tool": tool, "arguments": arguments})
        now = time.time()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if idempotency_key:
                prior = db.execute("SELECT * FROM jobs WHERE idempotency_key=?", (idempotency_key,)).fetchone()
                if prior:
                    if prior["input_hash"] != input_hash or (requested_run_id and prior["run_id"] != requested_run_id):
                        raise ValueError("Idempotency key already belongs to a different request")
                    return self._decode(prior), False
            db.execute("INSERT OR IGNORE INTO runs VALUES(?,?,?)", (run_id, now, tool))
            job_id = "job_" + uuid.uuid4().hex[:16]
            db.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (job_id, run_id, parent_id, tool, canonical(arguments), input_hash,
                        "queued", now, now, None, idempotency_key))
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return self._decode(row), True

    def claim(self, job_id):
        with self.connect() as db:
            changed = db.execute("UPDATE jobs SET status='running',updated=? WHERE id=? AND status='queued'",
                                 (time.time(), job_id)).rowcount
        return changed == 1

    @staticmethod
    def _decode(row):
        if row is None:
            raise KeyError("Unknown job")
        result = dict(row)
        result["arguments"] = json.loads(result.pop("args"))
        result["observation"] = json.loads(result["observation"]) if result["observation"] else None
        return result

    def job(self, job_id):
        with self.connect() as db:
            return self._decode(db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())

    def jobs(self, run_id=None, limit=100):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM jobs " + ("WHERE run_id=? " if run_id else "") +
                              "ORDER BY created DESC LIMIT ?", (run_id, limit) if run_id else (limit,)).fetchall()
            return [self._decode(r) for r in rows]

    def run_page(self, *, before=None, limit=30):
        """Keyset pagination keeps an older page stable as new runs arrive."""
        with self.connect() as db:
            where = "WHERE (created, id) < (?, ?)" if before else ""
            return [dict(row) for row in db.execute(
                f"SELECT id, created, intent FROM runs {where} ORDER BY created DESC, id DESC LIMIT ?",
                (*before, limit) if before else (limit,),
            )]

    def run_summary(self, run_id):
        with self.connect() as db:
            row = db.execute("SELECT id, created, intent FROM runs WHERE id=?", (run_id,)).fetchone()
            return dict(row) if row else None

    def run_job_status(self, run_id, job_id):
        with self.connect() as db:
            row = db.execute("SELECT status FROM jobs WHERE run_id=? AND id=?", (run_id, job_id)).fetchone()
            return row["status"] if row else None

    def run_plot_jobs(self, run_id, *, job_id=None, limit=50):
        """Project only plot declarations from settled jobs in the requested run."""
        with self.connect() as db:
            by_id = "AND id=?" if job_id is not None else ""
            rows = db.execute(f"""
                SELECT id, run_id, input_hash, status, (
                    SELECT json_group_array(json(a.value)) FROM json_each(
                        CASE WHEN json_valid(observation) THEN observation END, '$.artifacts') a
                    WHERE a.type='object' AND (
                        json_extract(a.value, '$.path') LIKE '%waveforms.png'
                        OR json_extract(a.value, '$.path') LIKE '%progress_plot.png'
                    )
                ) AS artifacts
                FROM jobs
                WHERE run_id=? {by_id} AND status IN ('succeeded','failed','cancelled','interrupted')
                  AND json_array_length(artifacts) > 0
                ORDER BY updated DESC, id DESC LIMIT ?
            """, (run_id, job_id, limit) if by_id else (run_id, limit))
            return [dict(row, artifacts=json.loads(row["artifacts"])) for row in rows]

    def audit_jobs(self, since, until, *, limit=10_001):
        """Read one row per terminal job and the first running event from a single DB snapshot."""
        with self.connect() as db:
            rows = db.execute("""
                WITH recent AS (
                    SELECT id, tool, status, updated,
                           CASE WHEN json_valid(args) THEN args END AS args,
                           CASE WHEN json_valid(observation) THEN observation END AS observation
                    FROM jobs
                    WHERE status IN ('succeeded','failed','cancelled','interrupted')
                      AND updated BETWEEN ? AND ?
                    ORDER BY updated DESC, id DESC LIMIT ?
                )
                SELECT id, tool, status, updated AS finished_at, (
                    SELECT time FROM events
                    WHERE job_id=recent.id AND kind='status' AND json_valid(payload)
                      AND json_extract(payload, '$.status')='running'
                    ORDER BY time LIMIT 1
                ) AS started_at,
                json_extract(observation, '$.execution_status') AS execution_status,
                json_extract(observation, '$.verification_status') AS verification_status,
                CASE WHEN tool IN ('skill_read','virtuoso_ai_skills')
                    THEN json_extract(observation, '$.data.name') END AS resolved_skill,
                CASE tool
                    WHEN 'skill_read' THEN json_extract(args, '$.name')
                    WHEN 'virtuoso_ai_skills' THEN json_extract(args, '$.skillName')
                    WHEN 'workflow_run' THEN json_extract(args, '$.workflow')
                END AS operation
                FROM recent ORDER BY updated DESC, id DESC
            """, (since, until, limit))
            return [dict(row) for row in rows]

    def jobs_with_arguments(self, tool, arguments, *, run_id=None):
        """Read exact argument matches newest first, optionally in one run."""
        filters = ["tool=?"]
        parameters = [tool]
        if run_id is not None:
            filters.append("run_id=?")
            parameters.append(run_id)
        for key, value in arguments.items():
            filters.append("json_extract(args, ?) IS ?")
            parameters.extend((f"$.{key}", value))
        with self.connect() as db:
            rows = db.execute("SELECT * FROM jobs WHERE " + " AND ".join(filters)
                              + " ORDER BY created DESC, rowid DESC", parameters)
            for row in rows:
                yield self._decode(row)

    def update(self, job_id, status, observation=None):
        with self.connect() as db:
            db.execute("UPDATE jobs SET status=?, updated=?, observation=COALESCE(?,observation) WHERE id=?",
                       (status, time.time(), canonical(observation) if observation is not None else None, job_id))
        self.event(job_id, "status", {"status": status})

    def cancel(self, job_id):
        with self.connect() as db:
            row = db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                raise KeyError("Unknown job")
            if row["status"] not in TERMINAL:
                db.execute("UPDATE jobs SET status='cancel_requested',updated=? WHERE id=? AND status IN ('queued','running','cancel_requested')", (time.time(), job_id))
        return self.job(job_id)

    def event(self, job_id, kind, payload):
        with self.connect() as db:
            db.execute("INSERT INTO events(job_id,time,kind,payload) VALUES(?,?,?,?)",
                       (job_id, time.time(), kind, canonical(payload)))

    def events(self, job_id, after=0):
        with self.connect() as db:
            rows = db.execute("SELECT * FROM events WHERE job_id=? AND seq>? ORDER BY seq LIMIT 500",
                              (job_id, after)).fetchall()
            return [dict(r, payload=json.loads(r["payload"])) for r in rows]

    def work_dir(self, job):
        path = self.root / "runs" / identifier(job["run_id"]) / identifier(job["id"])
        path.mkdir(parents=True, exist_ok=True)
        return path
