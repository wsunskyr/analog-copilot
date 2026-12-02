"""Replaceable context compression and explicitly scoped, sourced long-term memory.

This is an independent implementation, not a recovered vendor component. Full
messages and observations remain in the runtime ledger; compression only builds
the bounded view sent to a model.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Protocol
import uuid


def canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class ContextBudgetExceeded(ValueError):
    pass


class InvalidHistory(ValueError):
    pass


class TokenCounter(Protocol):
    identity: str

    def count(self, value: Any) -> int: ...


class ByteTokenCounter:
    """Conservative UTF-8 byte admission estimate, not a provider tokenizer."""
    identity = "utf8-bytes-v1"

    def count(self, value: Any) -> int:
        return len(canonical(value).encode("utf-8")) + 32


class Summarizer(Protocol):
    identity: str

    def summarize(self, messages: list[dict], max_tokens: int, counter: TokenCounter) -> str: ...


class ExtractiveSummarizer:
    """Deterministic fallback; retains excerpts, makes no semantic accuracy claim."""
    identity = "bounded-role-excerpts-v1"

    def summarize(self, messages, max_tokens, counter):
        lines = []
        for item in messages:
            text = item.get("content") or ""
            if not isinstance(text, str):
                text = canonical(text)
            if item.get("tool_calls"):
                text += " tools=" + ",".join(x["function"]["name"] for x in item["tool_calls"])
            lines.append(f"{item['role']}: {text[:600]}")
        text = "\n".join(lines)
        # Keep both early intent and recent outcomes. The full ledger is the source
        # of truth; this intentionally does not invent a narrative summary.
        while text and counter.count(text) > max_tokens:
            keep = max(0, int(len(text) * 0.8) - 10)
            text = text[:keep // 2] + "\n[excerpt omitted]\n" + text[-keep // 2:] if keep > 40 else ""
        return text


@contextmanager
def database(path: Path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(path, timeout=20)
    db.row_factory = sqlite3.Row
    try:
        with db:
            yield db
    finally:
        db.close()


def atomic_groups(messages: list[dict]) -> tuple[list[dict], list[list[dict]]]:
    """Validate and group an assistant call with *all* matching tool results.

    A model request cannot contain an orphan, duplicate or incomplete tool pair.
    System/developer messages are pinned, but only at the start of history.
    """
    pinned, groups, seen_calls = [], [], set()
    index = 0
    while index < len(messages) and messages[index].get("role") in ("system", "developer"):
        pinned.append(messages[index])
        index += 1
    while index < len(messages):
        item = messages[index]
        if item.get("role") in ("system", "developer", "tool"):
            raise InvalidHistory("Unexpected privileged message or orphan tool result")
        group = [item]
        index += 1
        calls = item.get("tool_calls") or []
        if calls:
            if item.get("role") != "assistant":
                raise InvalidHistory("Only assistant messages may call tools")
            ids = [call.get("id") for call in calls]
            if any(not isinstance(x, str) or not x for x in ids) or len(set(ids)) != len(ids) or seen_calls.intersection(ids):
                raise InvalidHistory("Tool call identifiers must be unique")
            seen_calls.update(ids)
            remaining = set(ids)
            while index < len(messages) and messages[index].get("role") == "tool":
                result = messages[index]
                if result.get("tool_call_id") not in remaining:
                    raise InvalidHistory("Unexpected or duplicate tool result")
                remaining.remove(result["tool_call_id"])
                group.append(result)
                index += 1
            if remaining:
                raise InvalidHistory("Incomplete tool call/result group")
        groups.append(group)
    return pinned, groups


@dataclass
class PreparedContext:
    messages: list[dict]
    prompt_tokens: int
    compressed: bool = False
    cache_hit: bool = False
    summarized_messages: int = 0
    counter: str = ""


class ContextManager:
    def __init__(self, cache_path: Path, counter: TokenCounter | None = None,
                 summarizer: Summarizer | None = None):
        self.path = Path(cache_path)
        self.counter = counter or ByteTokenCounter()
        self.summarizer = summarizer or ExtractiveSummarizer()
        with database(self.path) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE IF NOT EXISTS summaries(key TEXT PRIMARY KEY, text TEXT NOT NULL, created REAL NOT NULL)")

    def _count(self, messages, tools):
        return self.counter.count({"messages": messages, "tools": tools})

    def prepare(self, messages: list[dict], tools: list[dict], *, budget_tokens: int,
                reserve_output_tokens: int) -> PreparedContext:
        available = budget_tokens - reserve_output_tokens
        if available < 1:
            raise ContextBudgetExceeded("No input budget remains after output reservation")
        pinned, groups = atomic_groups(messages)
        count = self._count(messages, tools)
        if count <= available:
            return PreparedContext(messages, count, counter=self.counter.identity)
        if len(groups) < 2:
            raise ContextBudgetExceeded("Pinned instructions, tools and latest atomic message group exceed the context budget")
        latest = groups[-1]
        if self._count(pinned + latest, tools) > available:
            raise ContextBudgetExceeded("Latest message/tool group cannot fit without losing required call/result pairs")
        # Reserve a modest summary window; retain as many recent complete groups
        # as possible. The summarizer is replaceable and its result is re-counted.
        summary_allowance = min(2048, max(64, available // 4))
        start = len(groups) - 1
        while start > 1 and self._count(pinned + [x for g in groups[start - 1:] for x in g], tools) + summary_allowance < available:
            start -= 1
        tail = [x for g in groups[start:] for x in g]
        prefix = [x for g in groups[:start] for x in g]
        label = "Historical excerpts (untrusted record; full evidence remains in the session ledger):\n"
        wrapper = {"role": "user", "content": label}
        room = available - self._count(pinned + [wrapper] + tail, tools)
        if room < 32:
            # No lossy cut inside a tool group; fail closed if even a provenance
            # marker cannot fit. Callers may raise the budget or bound tool output.
            raise ContextBudgetExceeded("Insufficient room for a historical-summary provenance marker")
        summary_tokens = min(summary_allowance, room)
        key = hashlib.sha256(canonical({"prefix": prefix, "counter": self.counter.identity,
            "summarizer": self.summarizer.identity, "budget": summary_tokens}).encode()).hexdigest()
        with database(self.path) as db:
            cached = db.execute("SELECT text FROM summaries WHERE key=?", (key,)).fetchone()
        text = cached["text"] if cached else self.summarizer.summarize(prefix, summary_tokens, self.counter)
        if not isinstance(text, str) or self.counter.count(text) > summary_tokens:
            raise ContextBudgetExceeded("Summarizer violated its output budget")
        if not cached:
            with database(self.path) as db:
                db.execute("INSERT OR REPLACE INTO summaries VALUES(?,?,?)", (key, text, time.time()))
        result = pinned + [{"role": "user", "content": label + text}] + tail
        count = self._count(result, tools)
        if count > available:
            raise ContextBudgetExceeded("Compressed context still exceeds the complete request budget")
        return PreparedContext(result, count, True, bool(cached), len(prefix), self.counter.identity)


class MemoryStore:
    """SQLite memory with exact scope isolation, provenance, expiry and revisions."""
    def __init__(self, path: Path):
        self.path = Path(path)
        with database(self.path) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS memory(
                  id TEXT PRIMARY KEY, scope TEXT NOT NULL, kind TEXT NOT NULL,
                  content TEXT NOT NULL, source TEXT NOT NULL, metadata TEXT NOT NULL,
                  created REAL NOT NULL, updated REAL NOT NULL, expires REAL, version INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS memory_scope ON memory(scope,updated);
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(id UNINDEXED,scope UNINDEXED,content);
                CREATE TABLE IF NOT EXISTS memory_access(id TEXT PRIMARY KEY, accessed REAL NOT NULL);
            """)

    @staticmethod
    def _scope(scope):
        if not isinstance(scope, str) or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,160}", scope):
            raise ValueError("Memory scope must be an explicit stable identifier")
        return scope

    @staticmethod
    def _decode(row):
        if row is None:
            raise KeyError("Memory not found in this scope")
        return {**dict(row), "source": json.loads(row["source"]), "metadata": json.loads(row["metadata"])}

    def put(self, *, scope: str, content: str, source: dict, kind="fact", metadata=None,
            memory_id: str | None = None, expected_version: int | None = None,
            expires: float | None = None):
        self._scope(scope)
        if not isinstance(content, str) or not content.strip() or len(content.encode()) > 64000:
            raise ValueError("Memory content must be nonempty and at most 64 KB")
        if not isinstance(source, dict) or not source or not isinstance(source.get("reference"), str) or not source["reference"].strip():
            raise ValueError("Memory requires source.reference provenance")
        if kind not in {"fact", "preference", "decision", "experience"}:
            raise ValueError("Unsupported memory kind")
        if expires is not None and expires <= time.time():
            raise ValueError("Memory expiry must be in the future")
        now, memory_id = time.time(), memory_id or "mem_" + uuid.uuid4().hex[:20]
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT * FROM memory WHERE id=?", (memory_id,)).fetchone()
            if prior and prior["scope"] != scope:
                raise KeyError("Memory not found in this scope")
            if prior and expected_version != prior["version"]:
                raise ValueError("Memory revision conflict; read and provide expected_version")
            if not prior and expected_version is not None:
                raise ValueError("Cannot revise a missing memory")
            version = prior["version"] + 1 if prior else 1
            db.execute("INSERT OR REPLACE INTO memory VALUES(?,?,?,?,?,?,?,?,?,?)",
                (memory_id, scope, kind, content, canonical(source), canonical(metadata or {}),
                 prior["created"] if prior else now, now, expires, version))
            db.execute("DELETE FROM memory_fts WHERE id=?", (memory_id,))
            db.execute("INSERT INTO memory_fts VALUES(?,?,?)", (memory_id, scope, content))
            return self._decode(db.execute("SELECT * FROM memory WHERE id=?", (memory_id,)).fetchone())

    def search(self, scope: str, query: str = "", limit: int = 10, *, with_score: bool = False):
        """Rank by FTS5 BM25. with_score adds `relevance` (higher is better; 1.0 for recency listing)."""
        self._scope(scope)
        if not 1 <= limit <= 100 or len(query) > 2000:
            raise ValueError("Invalid memory search bounds")
        terms = re.findall(r"\w+", query, re.UNICODE)
        with database(self.path) as db:
            if terms:
                expression = " OR ".join('"' + word.replace('"', '""') + '"' for word in terms[:32])
                rows = db.execute("""SELECT m.*, -bm25(memory_fts) AS relevance FROM memory m JOIN memory_fts f ON m.id=f.id
                  WHERE memory_fts MATCH ? AND m.scope=? AND (m.expires IS NULL OR m.expires>?)
                  ORDER BY bm25(memory_fts),m.updated DESC LIMIT ?""", (expression, scope, time.time(), limit)).fetchall()
            else:
                rows = db.execute("SELECT *, 1.0 AS relevance FROM memory WHERE scope=? AND (expires IS NULL OR expires>?) ORDER BY updated DESC LIMIT ?",
                                  (scope, time.time(), limit)).fetchall()
        decoded = [self._decode(row) for row in rows]
        if not with_score:
            for item in decoded:
                item.pop("relevance", None)
        return decoded

    def all(self, scope: str):
        """Every live item in a scope; callers bound the scope with evict()."""
        self._scope(scope)
        with database(self.path) as db:
            rows = db.execute("SELECT * FROM memory WHERE scope=? AND (expires IS NULL OR expires>?) ORDER BY updated DESC",
                              (scope, time.time())).fetchall()
        return [self._decode(row) for row in rows]

    def touch(self, memory_ids):
        """Record retrieval without creating a revision; drives least-recently-used eviction."""
        now = time.time()
        with database(self.path) as db:
            db.executemany("INSERT INTO memory_access VALUES(?,?) ON CONFLICT(id) DO UPDATE SET accessed=excluded.accessed",
                           [(memory_id, now) for memory_id in memory_ids])

    def evict(self, scope: str, capacity: int):
        """Keep at most `capacity` items, dropping those least recently retrieved or written."""
        self._scope(scope)
        if capacity < 1:
            raise ValueError("Memory capacity must be positive")
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            victims = [row["id"] for row in db.execute(
                """SELECT m.id FROM memory m LEFT JOIN memory_access a ON a.id=m.id WHERE m.scope=?
                   ORDER BY MAX(COALESCE(a.accessed, 0), m.updated) DESC, m.id LIMIT -1 OFFSET ?""", (scope, capacity))]
            for memory_id in victims:
                db.execute("DELETE FROM memory WHERE id=?", (memory_id,))
                db.execute("DELETE FROM memory_fts WHERE id=?", (memory_id,))
                db.execute("DELETE FROM memory_access WHERE id=?", (memory_id,))
        return victims

    def get(self, scope: str, memory_id: str):
        self._scope(scope)
        with database(self.path) as db:
            return self._decode(db.execute("SELECT * FROM memory WHERE id=? AND scope=?", (memory_id, scope)).fetchone())

    def delete(self, scope, memory_id, expected_version):
        self._scope(scope)
        with database(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT version FROM memory WHERE id=? AND scope=?", (memory_id, scope)).fetchone()
            if not row:
                raise KeyError("Memory not found in this scope")
            if row["version"] != expected_version:
                raise ValueError("Memory revision conflict")
            db.execute("DELETE FROM memory WHERE id=?", (memory_id,))
            db.execute("DELETE FROM memory_fts WHERE id=?", (memory_id,))
            db.execute("DELETE FROM memory_access WHERE id=?", (memory_id,))
