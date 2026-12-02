"""Standalone local document & structured knowledge-graph index engine.

Completely decoupled from vendor documentation dumps. Supports:
- Layered user (~/.analog-copilot/kb/user_kb.sqlite3 or ANALOG_COPILOT_KB_DIR)
  and project (<root>/.analog-copilot/kb/user_kb.sqlite3) SQLite FTS5 stores
  where project-level items override user-level items with the same ID.
- Multi-format user imports: PDF (pypdf via document_parser), Markdown/text/RST
  with parent/child FTS5 indexing, and JSON/YAML structured knowledge graphs
  (entities, relations, rules) with 1-2 hop neighborhood and rule expansion.
- Unified MCP/Engine search & read tools: ``eda_kb_search`` and ``eda_kb_read``,
  seamlessly spanning project KB, user KB, optional local vendor KnowledgeStore,
  optional AssetStore rules/assets, and built-in DocumentRegistry.
"""
from __future__ import annotations

from collections import Counter, defaultdict, deque
from contextlib import contextmanager
import hashlib
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import threading
import time
from typing import Any, Iterable, Sequence

import yaml

from .contracts import Observation, ToolContext, ToolDefinition
from .document_parser import chunk_document, parse_document, parse_pdf
from .knowledge import (
    KnowledgeError,
    KnowledgeStore,
    SearchRequest,
    TOKENIZER_VERSION,
    _source_lines,
    _tokens,
    contains_sensitive_material,
    is_protected_source_path,
)
from .skill_router import bm25_scores

KB_SCHEMA_VERSION = "1"
USER_KB_FILENAME = "user_kb.sqlite3"
DOC_TEXT_SUFFIXES = frozenset({".md", ".markdown", ".txt", ".rst"})
KG_SUFFIXES = frozenset({".json", ".yaml", ".yml"})
PDF_SUFFIXES = frozenset({".pdf"})
SUPPORTED_SUFFIXES = DOC_TEXT_SUFFIXES | KG_SUFFIXES | PDF_SUFFIXES
VALID_SCOPES = ("all", "user", "vendor", "graph", "rules", "pdk")
VALID_SEVERITIES = frozenset({"error", "warning", "info"})
MAX_FILE_BYTES = 50_000_000
MAX_READ_CHARS = 16_000


class KBError(ValueError):
    """Structured error raised by LocalKBEngine operations."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def analog_copilot_home() -> Path:
    """Resolve the user-level Analog Copilot home directory."""
    env_home = os.environ.get("ANALOG_COPILOT_HOME")
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".analog-copilot").resolve()


def default_user_kb_dir() -> Path:
    """Resolve the default user KB directory (respects ANALOG_COPILOT_KB_DIR / ANALOG_COPILOT_HOME)."""
    env_kb = os.environ.get("ANALOG_COPILOT_KB_DIR")
    if env_kb:
        return Path(env_kb).expanduser().resolve()
    return analog_copilot_home() / "kb"


def project_kb_dir(root: str | Path) -> Path:
    """Resolve the project-level override KB directory for a project root."""
    return Path(root).expanduser().resolve() / ".analog-copilot" / "kb"


def _ensure_private_dir(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    return directory


def _fts_match_expression(query: str) -> str:
    tokens = list(dict.fromkeys(_tokens(query)))[:100]
    if not tokens:
        return ""
    return " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens)


def _normalize_tags(tags: Iterable[str] | str | None) -> list[str]:
    if tags is None:
        return []
    if isinstance(tags, str):
        items = [part.strip() for part in tags.split(",")]
    else:
        items = [str(part).strip() for part in tags]
    return list(dict.fromkeys(item for item in items if item))


def _slug_id(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._:/-]+", "_", value.strip()).strip("_/")
    return cleaned or hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _validate_page_args(offset: Any, max_chars: Any, *, total_len: int | None = None) -> tuple[int, int]:
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        bound = f"0 and {total_len}" if total_len is not None else ">= 0"
        raise KBError("invalid_offset", f"offset must be {bound}")
    if total_len is not None and offset > total_len:
        raise KBError("invalid_offset", f"offset must be between 0 and {total_len}")
    if not isinstance(max_chars, int) or isinstance(max_chars, bool) or not 1 <= max_chars <= MAX_READ_CHARS:
        raise KBError("invalid_max_chars", f"max_chars must be between 1 and {MAX_READ_CHARS}")
    return offset, max_chars


def _page_text(text: str, offset: int = 0, max_chars: int = 4000) -> dict[str, Any]:
    offset, max_chars = _validate_page_args(offset, max_chars, total_len=len(text))
    fragment = text[offset:offset + max_chars]
    end = offset + len(fragment)
    return {
        "text": fragment,
        "offset": offset,
        "total_characters": len(text),
        "next_offset": end if end < len(text) else None,
    }


def _relative_has_hidden_or_protected(path: Path, base: Path | None = None) -> str | None:
    if path.is_symlink():
        return "symlink"
    if base is not None:
        try:
            rel_parts = path.relative_to(base).parts
        except ValueError:
            rel_parts = path.parts
        for part in rel_parts:
            if part.startswith("."):
                return "hidden"
        if is_protected_source_path(PurePosixPath(*rel_parts).as_posix()):
            return "protected_path"
    else:
        if path.name.startswith("."):
            return "hidden"
    if is_protected_source_path(str(path)):
        return "protected_path"
    return None


def _extract_title(text: str, fallback: str) -> str:
    for line in text.splitlines()[:40]:
        stripped = line.strip()
        if stripped.startswith("#"):
            heading = stripped.lstrip("#").strip()
            if heading:
                return heading[:200]
    return fallback


class _ReadOnlyKnowledgeStore(KnowledgeStore):
    """Read-only KnowledgeStore adapter: reuses search/read_source with zero SQLite writes."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.embedding_backend = None
        self.reranker = None
        self.backend_warnings = ()
        self.embedding_unavailable = False
        self.reranker_unavailable = False

    @contextmanager
    def _connect(self):
        uri = f"file:{self.path.as_posix()}?mode=ro"
        db = sqlite3.connect(uri, uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            yield db
        finally:
            db.close()


class _UserKBStore:
    """SQLite FTS5 store backing one tier (user or project) of LocalKBEngine."""

    def __init__(self, db_path: Path, *, create: bool = True):
        self.path = Path(db_path)
        if create:
            _ensure_private_dir(self.path.parent)
            self._init_schema()

    def exists(self) -> bool:
        return self.path.is_file()

    @contextmanager
    def _connect(self, *, readonly: bool = False):
        if readonly:
            uri = f"file:{self.path.as_posix()}?mode=ro"
            db = sqlite3.connect(uri, uri=True, timeout=10)
        else:
            db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def _init_schema(self) -> None:
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            statements = (
                "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
                """CREATE TABLE IF NOT EXISTS kb_docs (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    category TEXT NOT NULL,
                    pdk TEXT,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    source_path TEXT NOT NULL,
                    source_format TEXT NOT NULL,
                    file_sha256 TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    raw_content TEXT NOT NULL,
                    offset_basis TEXT NOT NULL DEFAULT 'source_unicode_characters',
                    page_count INTEGER,
                    imported_at REAL NOT NULL
                )""",
                "CREATE INDEX IF NOT EXISTS kb_docs_cat_pdk ON kb_docs(category, pdk)",
                """CREATE TABLE IF NOT EXISTS kb_parents (
                    id TEXT PRIMARY KEY,
                    doc_id TEXT NOT NULL REFERENCES kb_docs(id) ON DELETE CASCADE,
                    content TEXT NOT NULL,
                    char_start INTEGER NOT NULL,
                    char_end INTEGER NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                )""",
                """CREATE TABLE IF NOT EXISTS kb_children (
                    id INTEGER PRIMARY KEY,
                    doc_id TEXT NOT NULL REFERENCES kb_docs(id) ON DELETE CASCADE,
                    parent_id TEXT NOT NULL REFERENCES kb_parents(id) ON DELETE CASCADE,
                    content TEXT NOT NULL,
                    retrieval_text TEXT NOT NULL,
                    char_start INTEGER NOT NULL,
                    char_end INTEGER NOT NULL,
                    line_start INTEGER NOT NULL,
                    line_end INTEGER NOT NULL,
                    page_start INTEGER,
                    page_end INTEGER,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                )""",
                "CREATE INDEX IF NOT EXISTS kb_children_doc ON kb_children(doc_id)",
                "CREATE VIRTUAL TABLE IF NOT EXISTS kb_chunks_fts USING fts5(tokens)",
                """CREATE TABLE IF NOT EXISTS kg_sources (
                    id TEXT PRIMARY KEY,
                    source_path TEXT NOT NULL,
                    category TEXT NOT NULL,
                    pdk TEXT,
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    file_sha256 TEXT NOT NULL,
                    imported_at REAL NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS kg_entities (
                    seq INTEGER PRIMARY KEY,
                    id TEXT UNIQUE NOT NULL,
                    source_id TEXT NOT NULL REFERENCES kg_sources(id) ON DELETE CASCADE,
                    entity_type TEXT NOT NULL,
                    name TEXT NOT NULL,
                    pdk TEXT,
                    category TEXT NOT NULL,
                    aliases_json TEXT NOT NULL DEFAULT '[]',
                    description TEXT NOT NULL DEFAULT '',
                    properties_json TEXT NOT NULL DEFAULT '{}',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    imported_at REAL NOT NULL
                )""",
                "CREATE INDEX IF NOT EXISTS kg_entities_cat_pdk ON kg_entities(category, pdk)",
                "CREATE VIRTUAL TABLE IF NOT EXISTS kg_entities_fts USING fts5(tokens)",
                """CREATE TABLE IF NOT EXISTS kg_relations (
                    id INTEGER PRIMARY KEY,
                    source_id TEXT NOT NULL REFERENCES kg_sources(id) ON DELETE CASCADE,
                    src_entity TEXT NOT NULL,
                    relation TEXT NOT NULL,
                    dst_entity TEXT NOT NULL,
                    weight REAL NOT NULL DEFAULT 1.0,
                    description TEXT NOT NULL DEFAULT '',
                    properties_json TEXT NOT NULL DEFAULT '{}',
                    pdk TEXT,
                    category TEXT NOT NULL
                )""",
                "CREATE INDEX IF NOT EXISTS kg_rel_src ON kg_relations(src_entity)",
                "CREATE INDEX IF NOT EXISTS kg_rel_dst ON kg_relations(dst_entity)",
                """CREATE TABLE IF NOT EXISTS kg_rules (
                    seq INTEGER PRIMARY KEY,
                    id TEXT UNIQUE NOT NULL,
                    source_id TEXT NOT NULL REFERENCES kg_sources(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    severity TEXT NOT NULL DEFAULT 'warning',
                    pdk TEXT,
                    category TEXT NOT NULL,
                    applies_to_json TEXT NOT NULL DEFAULT '[]',
                    condition TEXT NOT NULL DEFAULT '',
                    action TEXT NOT NULL DEFAULT '',
                    properties_json TEXT NOT NULL DEFAULT '{}',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    imported_at REAL NOT NULL
                )""",
                "CREATE INDEX IF NOT EXISTS kg_rules_cat_pdk ON kg_rules(category, pdk)",
                "CREATE VIRTUAL TABLE IF NOT EXISTS kg_rules_fts USING fts5(tokens)",
            )
            for stmt in statements:
                db.execute(stmt)
            for key, value in (("schema_version", KB_SCHEMA_VERSION), ("tokenizer_version", TOKENIZER_VERSION)):
                db.execute(
                    "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value),
                )

    @staticmethod
    def _delete_doc_rows(db: sqlite3.Connection, doc_id: str) -> bool:
        exists = db.execute("SELECT 1 FROM kb_docs WHERE id=?", (doc_id,)).fetchone()
        if not exists:
            return False
        db.execute("DELETE FROM kb_chunks_fts WHERE rowid IN (SELECT id FROM kb_children WHERE doc_id=?)", (doc_id,))
        db.execute("DELETE FROM kb_docs WHERE id=?", (doc_id,))
        return True

    @staticmethod
    def _delete_kg_source_rows(db: sqlite3.Connection, source_id: str) -> bool:
        exists = db.execute("SELECT 1 FROM kg_sources WHERE id=?", (source_id,)).fetchone()
        if not exists:
            return False
        db.execute("DELETE FROM kg_entities_fts WHERE rowid IN (SELECT seq FROM kg_entities WHERE source_id=?)", (source_id,))
        db.execute("DELETE FROM kg_rules_fts WHERE rowid IN (SELECT seq FROM kg_rules WHERE source_id=?)", (source_id,))
        db.execute("DELETE FROM kg_sources WHERE id=?", (source_id,))
        return True

    def upsert_document(
        self,
        *,
        doc_id: str,
        title: str,
        category: str,
        pdk: str | None,
        tags: list[str],
        source_path: str,
        parsed,
        file_sha256: str,
    ) -> dict[str, Any]:
        tags_json = json.dumps(tags, ensure_ascii=False)
        content_hash = hashlib.sha256(parsed.source_text.encode("utf-8")).hexdigest()
        parents, children = chunk_document(parsed)
        pages = [b.span.page for b in parsed.blocks if b.span.page is not None]
        page_count = max(pages) if pages else None

        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                "SELECT file_sha256, content_hash, category, pdk, tags_json, title FROM kb_docs WHERE id=?",
                (doc_id,),
            ).fetchone()
            if (
                current is not None
                and current["file_sha256"] == file_sha256
                and current["content_hash"] == content_hash
                and current["category"] == category
                and current["pdk"] == pdk
                and current["tags_json"] == tags_json
                and current["title"] == title
            ):
                return {
                    "id": doc_id,
                    "title": title,
                    "format": parsed.format,
                    "changed": False,
                    "file_sha256": file_sha256,
                    "parent_count": len(parents),
                    "child_count": len(children),
                }
            self._delete_doc_rows(db, doc_id)
            now = time.time()
            db.execute(
                """INSERT INTO kb_docs(
                    id, title, category, pdk, tags_json, source_path, source_format,
                    file_sha256, content_hash, raw_content, offset_basis, page_count, imported_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    doc_id, title, category, pdk, tags_json, source_path, parsed.format,
                    file_sha256, content_hash, parsed.source_text, parsed.offset_basis, page_count, now,
                ),
            )
            for idx, parent in enumerate(parents):
                db.execute(
                    "INSERT INTO kb_parents(id, doc_id, content, char_start, char_end, metadata_json) VALUES (?,?,?,?,?,?)",
                    (f"{doc_id}:p{idx}", doc_id, parent.content, parent.start, parent.end, json.dumps(parent.metadata(), ensure_ascii=False)),
                )
            for child in children:
                breadcrumb_prefix = (" > ".join(child.breadcrumb) + "\n") if child.breadcrumb else ""
                retrieval_text = f"{title}\n{breadcrumb_prefix}{child.content}"
                line_start, line_end = _source_lines(parsed.source_text, child.start, child.end)
                span_pages = [span.page for span in child.spans if span.page is not None]
                page_start = min(span_pages) if span_pages else None
                page_end = max(span_pages) if span_pages else None
                cur = db.execute(
                    """INSERT INTO kb_children(
                        doc_id, parent_id, content, retrieval_text, char_start, char_end,
                        line_start, line_end, page_start, page_end, metadata_json
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        doc_id, f"{doc_id}:p{child.parent_index}", child.content, retrieval_text,
                        child.start, child.end, line_start, line_end, page_start, page_end,
                        json.dumps(child.metadata(), ensure_ascii=False),
                    ),
                )
                extra_terms = " ".join([category, pdk or "", *tags])
                fts_tokens = " ".join(_tokens(retrieval_text + " " + extra_terms))
                db.execute("INSERT INTO kb_chunks_fts(rowid, tokens) VALUES (?, ?)", (cur.lastrowid, fts_tokens))
        return {
            "id": doc_id,
            "title": title,
            "format": parsed.format,
            "changed": True,
            "file_sha256": file_sha256,
            "parent_count": len(parents),
            "child_count": len(children),
            "page_count": page_count,
        }

    def upsert_kg(
        self,
        *,
        source_id: str,
        source_path: str,
        category: str,
        pdk: str | None,
        tags: list[str],
        file_sha256: str,
        entities: list[dict[str, Any]],
        relations: list[dict[str, Any]],
        rules: list[dict[str, Any]],
    ) -> dict[str, Any]:
        tags_json = json.dumps(tags, ensure_ascii=False)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(
                "SELECT file_sha256, category, pdk, tags_json FROM kg_sources WHERE id=?",
                (source_id,),
            ).fetchone()
            if (
                current is not None
                and current["file_sha256"] == file_sha256
                and current["category"] == category
                and current["pdk"] == pdk
                and current["tags_json"] == tags_json
            ):
                return {
                    "source_id": source_id,
                    "changed": False,
                    "file_sha256": file_sha256,
                    "entities": len(entities),
                    "relations": len(relations),
                    "rules": len(rules),
                }
            self._delete_kg_source_rows(db, source_id)
            now = time.time()
            db.execute(
                "INSERT INTO kg_sources(id, source_path, category, pdk, tags_json, file_sha256, imported_at) VALUES (?,?,?,?,?,?,?)",
                (source_id, source_path, category, pdk, tags_json, file_sha256, now),
            )
            for ent in entities:
                old = db.execute("SELECT seq FROM kg_entities WHERE id=?", (ent["id"],)).fetchone()
                if old is not None:
                    db.execute("DELETE FROM kg_entities_fts WHERE rowid=?", (old["seq"],))
                    db.execute("DELETE FROM kg_entities WHERE seq=?", (old["seq"],))
                ent_pdk = ent.get("pdk") if ent.get("pdk") is not None else pdk
                cur = db.execute(
                    """INSERT INTO kg_entities(
                        id, source_id, entity_type, name, pdk, category,
                        aliases_json, description, properties_json, tags_json, imported_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        ent["id"], source_id, ent["type"], ent["name"], ent_pdk, category,
                        json.dumps(ent["aliases"], ensure_ascii=False),
                        ent["description"],
                        json.dumps(ent["properties"], ensure_ascii=False),
                        tags_json, now,
                    ),
                )
                text_for_fts = " ".join([
                    ent["id"], ent["type"], ent["name"], ent_pdk or "", category,
                    " ".join(ent["aliases"]), ent["description"],
                    json.dumps(ent["properties"], ensure_ascii=False), " ".join(tags),
                ])
                db.execute("INSERT INTO kg_entities_fts(rowid, tokens) VALUES (?, ?)", (cur.lastrowid, " ".join(_tokens(text_for_fts))))
            for rel in relations:
                rel_pdk = rel.get("pdk") if rel.get("pdk") is not None else pdk
                db.execute(
                    """INSERT INTO kg_relations(
                        source_id, src_entity, relation, dst_entity, weight, description, properties_json, pdk, category
                    ) VALUES (?,?,?,?,?,?,?,?,?)""",
                    (
                        source_id, rel["source"], rel["relation"], rel["target"], float(rel["weight"]),
                        rel["description"], json.dumps(rel["properties"], ensure_ascii=False), rel_pdk, category,
                    ),
                )
            for rule in rules:
                old = db.execute("SELECT seq FROM kg_rules WHERE id=?", (rule["id"],)).fetchone()
                if old is not None:
                    db.execute("DELETE FROM kg_rules_fts WHERE rowid=?", (old["seq"],))
                    db.execute("DELETE FROM kg_rules WHERE seq=?", (old["seq"],))
                rule_pdk = rule.get("pdk") if rule.get("pdk") is not None else pdk
                cur = db.execute(
                    """INSERT INTO kg_rules(
                        id, source_id, name, severity, pdk, category,
                        applies_to_json, condition, action, properties_json, tags_json, imported_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        rule["id"], source_id, rule["name"], rule["severity"], rule_pdk, category,
                        json.dumps(rule["applies_to"], ensure_ascii=False),
                        rule["condition"], rule["action"],
                        json.dumps(rule["properties"], ensure_ascii=False),
                        tags_json, now,
                    ),
                )
                text_for_fts = " ".join([
                    rule["id"], rule["name"], rule["severity"], rule_pdk or "", category,
                    " ".join(rule["applies_to"]), rule["condition"], rule["action"], " ".join(tags),
                ])
                db.execute("INSERT INTO kg_rules_fts(rowid, tokens) VALUES (?, ?)", (cur.lastrowid, " ".join(_tokens(text_for_fts))))
        return {
            "source_id": source_id,
            "changed": True,
            "file_sha256": file_sha256,
            "entities": len(entities),
            "relations": len(relations),
            "rules": len(rules),
        }

    def stats(self) -> dict[str, Any]:
        if not self.exists():
            return {
                "path": str(self.path),
                "exists": False,
                "documents": 0,
                "chunks": 0,
                "entities": 0,
                "relations": 0,
                "rules": 0,
            }
        try:
            with self._connect(readonly=True) as db:
                return {
                    "path": str(self.path),
                    "exists": True,
                    "documents": db.execute("SELECT count(*) FROM kb_docs").fetchone()[0],
                    "chunks": db.execute("SELECT count(*) FROM kb_children").fetchone()[0],
                    "entities": db.execute("SELECT count(*) FROM kg_entities").fetchone()[0],
                    "relations": db.execute("SELECT count(*) FROM kg_relations").fetchone()[0],
                    "rules": db.execute("SELECT count(*) FROM kg_rules").fetchone()[0],
                }
        except sqlite3.DatabaseError as exc:
            return {
                "path": str(self.path),
                "exists": True,
                "corrupt": True,
                "error": str(exc),
                "documents": 0,
                "chunks": 0,
                "entities": 0,
                "relations": 0,
                "rules": 0,
            }

    def remove(self, item_id: str) -> dict[str, Any]:
        if not self.exists():
            return {"removed": False, "kind": None, "id": item_id}
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if item_id.startswith("kg:entity:"):
                raw_id = item_id[len("kg:entity:"):]
                row = db.execute("SELECT seq FROM kg_entities WHERE id=?", (raw_id,)).fetchone()
                if row:
                    db.execute("DELETE FROM kg_entities_fts WHERE rowid=?", (row["seq"],))
                    db.execute("DELETE FROM kg_entities WHERE seq=?", (row["seq"],))
                    db.execute("DELETE FROM kg_relations WHERE src_entity=? OR dst_entity=?", (raw_id, raw_id))
                    return {"removed": True, "kind": "entity", "id": item_id}
                return {"removed": False, "kind": "entity", "id": item_id}
            if item_id.startswith("kg:rule:"):
                raw_id = item_id[len("kg:rule:"):]
                row = db.execute("SELECT seq FROM kg_rules WHERE id=?", (raw_id,)).fetchone()
                if row:
                    db.execute("DELETE FROM kg_rules_fts WHERE rowid=?", (row["seq"],))
                    db.execute("DELETE FROM kg_rules WHERE seq=?", (row["seq"],))
                    return {"removed": True, "kind": "rule", "id": item_id}
                return {"removed": False, "kind": "rule", "id": item_id}
            if item_id.startswith("kgsrc:"):
                removed = self._delete_kg_source_rows(db, item_id)
                return {"removed": removed, "kind": "kg_source", "id": item_id}
            if self._delete_doc_rows(db, item_id):
                return {"removed": True, "kind": "document", "id": item_id}
            if not item_id.startswith("doc:") and self._delete_doc_rows(db, f"doc:{item_id}"):
                return {"removed": True, "kind": "document", "id": f"doc:{item_id}"}
            row = db.execute("SELECT seq FROM kg_entities WHERE id=?", (item_id,)).fetchone()
            if row:
                db.execute("DELETE FROM kg_entities_fts WHERE rowid=?", (row["seq"],))
                db.execute("DELETE FROM kg_entities WHERE seq=?", (row["seq"],))
                db.execute("DELETE FROM kg_relations WHERE src_entity=? OR dst_entity=?", (item_id, item_id))
                return {"removed": True, "kind": "entity", "id": f"kg:entity:{item_id}"}
            row = db.execute("SELECT seq FROM kg_rules WHERE id=?", (item_id,)).fetchone()
            if row:
                db.execute("DELETE FROM kg_rules_fts WHERE rowid=?", (row["seq"],))
                db.execute("DELETE FROM kg_rules WHERE seq=?", (row["seq"],))
                return {"removed": True, "kind": "rule", "id": f"kg:rule:{item_id}"}
        return {"removed": False, "kind": None, "id": item_id}

    @staticmethod
    def _is_fts_query_error(exc: sqlite3.OperationalError) -> bool:
        msg = str(exc).casefold()
        if any(tok in msg for tok in ("not a database", "malformed", "corrupt", "no such table", "unable to open")):
            return False
        return any(tok in msg for tok in ("fts5", "syntax error", "no such column", "unterminated"))

    def search_docs(
        self,
        query: str,
        *,
        tier: str,
        category: str | None = None,
        pdk: str | None = None,
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        if not self.exists():
            return []
        match = _fts_match_expression(query)
        if not match:
            return []
        where, params = ["kb_chunks_fts MATCH ?"], [match]
        if category:
            where.append("d.category = ?")
            params.append(category)
        if pdk:
            where.append("lower(coalesce(d.pdk, '')) = lower(?)")
            params.append(pdk)
        sql = (
            "SELECT c.id AS chunk_id, c.doc_id, c.content AS snippet, c.char_start, c.char_end, "
            "c.line_start, c.line_end, c.page_start, c.page_end, c.metadata_json, "
            "d.title, d.category, d.pdk, d.tags_json, d.source_path, d.source_format, d.file_sha256, d.imported_at, "
            "bm25(kb_chunks_fts) AS raw_bm25 "
            "FROM kb_chunks_fts "
            "JOIN kb_children c ON c.id = kb_chunks_fts.rowid "
            "JOIN kb_docs d ON d.id = c.doc_id "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY raw_bm25 ASC, c.id ASC LIMIT ?"
        )
        params.append(max(limit * 3, 24))
        try:
            with self._connect(readonly=True) as db:
                rows = db.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            if self._is_fts_query_error(exc):
                return []
            raise
        seen_docs: set[str] = set()
        results: list[dict[str, Any]] = []
        for row in rows:
            doc_id = row["doc_id"]
            if doc_id in seen_docs:
                continue
            seen_docs.add(doc_id)
            score = round(max(0.01, -float(row["raw_bm25"]) + 1.0), 6)
            provenance: dict[str, Any] = {
                "source_path": row["source_path"],
                "source_format": row["source_format"],
                "file_sha256": row["file_sha256"],
                "char_start": row["char_start"],
                "char_end": row["char_end"],
                "line_start": row["line_start"],
                "line_end": row["line_end"],
                "pdk": row["pdk"],
                "tags": json.loads(row["tags_json"]),
                "imported_at": row["imported_at"],
            }
            if row["page_start"] is not None:
                provenance["page_start"] = row["page_start"]
                provenance["page_end"] = row["page_end"]
            results.append({
                "id": doc_id,
                "tier": tier,
                "kind": f"document:{row['source_format']}",
                "title": row["title"],
                "category": row["category"],
                "score": score,
                "snippet": row["snippet"][:600],
                "provenance": provenance,
            })
            if len(results) >= limit:
                break
        return results

    def read_doc(self, doc_id: str, *, tier: str, offset: int = 0, max_chars: int = 4000) -> dict[str, Any] | None:
        if not self.exists():
            return None
        with self._connect(readonly=True) as db:
            row = db.execute("SELECT * FROM kb_docs WHERE id=?", (doc_id,)).fetchone()
            if row is None and not doc_id.startswith("doc:"):
                row = db.execute("SELECT * FROM kb_docs WHERE id=?", (f"doc:{doc_id}",)).fetchone()
        if row is None:
            return None
        paged = _page_text(row["raw_content"], offset=offset, max_chars=max_chars)
        return {
            "id": row["id"],
            "tier": tier,
            "kind": f"document:{row['source_format']}",
            "title": row["title"],
            "category": row["category"],
            "pdk": row["pdk"],
            "tags": json.loads(row["tags_json"]),
            "source_path": row["source_path"],
            "source_format": row["source_format"],
            "file_sha256": row["file_sha256"],
            "content_hash": row["content_hash"],
            "offset_basis": row["offset_basis"],
            "page_count": row["page_count"],
            "imported_at": row["imported_at"],
            **paged,
        }

    def list_doc_ids(self) -> set[str]:
        if not self.exists():
            return set()
        with self._connect(readonly=True) as db:
            return {row[0] for row in db.execute("SELECT id FROM kb_docs")}

    def search_kg_entities(
        self,
        query: str,
        *,
        tier: str,
        category: str | None = None,
        pdk: str | None = None,
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        if not self.exists():
            return []
        match = _fts_match_expression(query)
        if not match:
            return []
        where, params = ["kg_entities_fts MATCH ?"], [match]
        if category:
            where.append("e.category = ?")
            params.append(category)
        if pdk:
            where.append("(e.pdk IS NULL OR lower(e.pdk) = lower(?))")
            params.append(pdk)
        sql = (
            "SELECT e.*, bm25(kg_entities_fts) AS raw_bm25 "
            "FROM kg_entities_fts "
            "JOIN kg_entities e ON e.seq = kg_entities_fts.rowid "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY raw_bm25 ASC, e.id ASC LIMIT ?"
        )
        params.append(limit)
        try:
            with self._connect(readonly=True) as db:
                rows = db.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            if self._is_fts_query_error(exc):
                return []
            raise
        return [self._row_to_entity(row, tier=tier, score=round(max(0.01, -float(row["raw_bm25"]) + 1.0), 6)) for row in rows]

    def search_kg_rules(
        self,
        query: str,
        *,
        tier: str,
        category: str | None = None,
        pdk: str | None = None,
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        if not self.exists():
            return []
        match = _fts_match_expression(query)
        if not match:
            return []
        where, params = ["kg_rules_fts MATCH ?"], [match]
        if category:
            where.append("r.category = ?")
            params.append(category)
        if pdk:
            where.append("(r.pdk IS NULL OR lower(r.pdk) = lower(?))")
            params.append(pdk)
        sql = (
            "SELECT r.*, bm25(kg_rules_fts) AS raw_bm25 "
            "FROM kg_rules_fts "
            "JOIN kg_rules r ON r.seq = kg_rules_fts.rowid "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY raw_bm25 ASC, r.id ASC LIMIT ?"
        )
        params.append(limit)
        try:
            with self._connect(readonly=True) as db:
                rows = db.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            if self._is_fts_query_error(exc):
                return []
            raise
        return [self._row_to_rule(row, tier=tier, score=round(max(0.01, -float(row["raw_bm25"]) + 1.0), 6)) for row in rows]

    def load_all_kg(self, *, tier: str) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any]]]:
        if not self.exists():
            return {}, [], {}
        with self._connect(readonly=True) as db:
            entities = {
                row["id"]: self._row_to_entity(row, tier=tier)
                for row in db.execute("SELECT * FROM kg_entities ORDER BY id").fetchall()
            }
            relations = [
                {
                    "source": row["src_entity"],
                    "relation": row["relation"],
                    "target": row["dst_entity"],
                    "weight": float(row["weight"]),
                    "description": row["description"],
                    "properties": json.loads(row["properties_json"]),
                    "pdk": row["pdk"],
                    "category": row["category"],
                    "tier": tier,
                }
                for row in db.execute("SELECT * FROM kg_relations ORDER BY id").fetchall()
            ]
            rules = {
                row["id"]: self._row_to_rule(row, tier=tier)
                for row in db.execute("SELECT * FROM kg_rules ORDER BY id").fetchall()
            }
        return entities, relations, rules

    @staticmethod
    def _row_to_entity(row: sqlite3.Row, *, tier: str, score: float | None = None) -> dict[str, Any]:
        payload = {
            "id": f"kg:entity:{row['id']}",
            "entity_id": row["id"],
            "type": row["entity_type"],
            "name": row["name"],
            "pdk": row["pdk"],
            "category": row["category"],
            "aliases": json.loads(row["aliases_json"]),
            "description": row["description"],
            "properties": json.loads(row["properties_json"]),
            "tags": json.loads(row["tags_json"]),
            "tier": tier,
            "imported_at": row["imported_at"],
        }
        if score is not None:
            payload["score"] = score
        return payload

    @staticmethod
    def _row_to_rule(row: sqlite3.Row, *, tier: str, score: float | None = None) -> dict[str, Any]:
        payload = {
            "id": f"kg:rule:{row['id']}",
            "rule_id": row["id"],
            "name": row["name"],
            "severity": row["severity"],
            "pdk": row["pdk"],
            "category": row["category"],
            "applies_to": json.loads(row["applies_to_json"]),
            "condition": row["condition"],
            "action": row["action"],
            "properties": json.loads(row["properties_json"]),
            "tags": json.loads(row["tags_json"]),
            "tier": tier,
            "imported_at": row["imported_at"],
        }
        if score is not None:
            payload["score"] = score
        return payload


def _kg_scalar_str(value: Any, *, field: str, code: str) -> str:
    if value is None:
        return ""
    if isinstance(value, (dict, list, tuple, set)):
        raise KBError(code, f"Knowledge graph field '{field}' must be a scalar string")
    return str(value).strip()


def _parse_kg_payload(data: Any, *, default_pdk: str | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]] | None:
    if not isinstance(data, dict):
        return None
    present_kg_keys = [key for key in ("entities", "relations", "rules") if key in data and data.get(key) is not None]
    if not present_kg_keys:
        return None
    for key in present_kg_keys:
        if not isinstance(data.get(key), list):
            raise KBError("invalid_kg_file", f"Knowledge graph '{key}' must be a list")
    file_pdk = data.get("pdk") if isinstance(data.get("pdk"), str) and data.get("pdk").strip() else default_pdk
    entities_by_id: dict[str, dict[str, Any]] = {}
    for raw in data.get("entities") or []:
        if not isinstance(raw, dict):
            raise KBError("invalid_kg_entity", "Each entity in a knowledge graph must be an object")
        eid = _kg_scalar_str(raw.get("id"), field="id", code="invalid_kg_entity")
        name = _kg_scalar_str(raw.get("name"), field="name", code="invalid_kg_entity") or eid
        if not eid and name:
            eid = _slug_id(name)
        if not eid:
            raise KBError("invalid_kg_entity", "Knowledge graph entity requires a non-empty id or name")
        aliases = raw.get("aliases") or []
        if not isinstance(aliases, list):
            aliases = [str(aliases)]
        props = raw.get("properties") if isinstance(raw.get("properties"), dict) else {}
        entities_by_id[eid] = {
            "id": eid,
            "type": _kg_scalar_str(raw.get("type"), field="type", code="invalid_kg_entity") or "concept",
            "name": name or eid,
            "pdk": str(raw["pdk"]).strip() if isinstance(raw.get("pdk"), str) and raw["pdk"].strip() else file_pdk,
            "aliases": [str(a).strip() for a in aliases if not isinstance(a, (dict, list)) and str(a).strip()],
            "description": _kg_scalar_str(raw.get("description"), field="description", code="invalid_kg_entity"),
            "properties": props,
        }
    relations_by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    for raw in data.get("relations") or []:
        if not isinstance(raw, dict):
            raise KBError("invalid_kg_relation", "Each relation in a knowledge graph must be an object")
        src = _kg_scalar_str(raw.get("source") if "source" in raw else raw.get("from"), field="source", code="invalid_kg_relation")
        rel = _kg_scalar_str(
            raw.get("relation") if "relation" in raw else (raw.get("type") if "type" in raw else raw.get("predicate")),
            field="relation",
            code="invalid_kg_relation",
        )
        dst = _kg_scalar_str(raw.get("target") if "target" in raw else raw.get("to"), field="target", code="invalid_kg_relation")
        if not (src and rel and dst):
            raise KBError("invalid_kg_relation", "Knowledge graph relation requires source/from, relation/type/predicate, and target/to")
        weight_raw = raw.get("weight", 1.0)
        if isinstance(weight_raw, bool):
            raise KBError("invalid_kg_relation", "Relation weight must be numeric")
        try:
            weight = float(weight_raw)
        except (TypeError, ValueError) as exc:
            raise KBError("invalid_kg_relation", "Relation weight must be numeric") from exc
        if not math.isfinite(weight):
            raise KBError("invalid_kg_relation", "Relation weight must be a finite number")
        props = raw.get("properties") if isinstance(raw.get("properties"), dict) else {}
        relations_by_key[(src, rel, dst)] = {
            "source": src,
            "relation": rel,
            "target": dst,
            "weight": weight,
            "description": _kg_scalar_str(raw.get("description"), field="description", code="invalid_kg_relation"),
            "properties": props,
            "pdk": str(raw["pdk"]).strip() if isinstance(raw.get("pdk"), str) and raw["pdk"].strip() else file_pdk,
        }
    rules_by_id: dict[str, dict[str, Any]] = {}
    for idx, raw in enumerate(data.get("rules") or []):
        if not isinstance(raw, dict):
            raise KBError("invalid_kg_rule", "Each rule in a knowledge graph must be an object")
        name = _kg_scalar_str(raw.get("name") if "name" in raw else raw.get("title"), field="name", code="invalid_kg_rule")
        rid = _kg_scalar_str(raw.get("id"), field="id", code="invalid_kg_rule") or (_slug_id(name) if name else f"rule_{idx + 1}")
        severity = _kg_scalar_str(raw.get("severity") or "warning", field="severity", code="invalid_kg_rule").lower()
        if severity not in VALID_SEVERITIES:
            severity = "warning"
        applies_raw = raw.get("applies_to") if "applies_to" in raw else raw.get("entities", [])
        if isinstance(applies_raw, str):
            applies_to = [applies_raw.strip()] if applies_raw.strip() else []
        elif isinstance(applies_raw, list):
            applies_to = [str(item).strip() for item in applies_raw if not isinstance(item, (dict, list)) and str(item).strip()]
        else:
            applies_to = []
        props = raw.get("properties") if isinstance(raw.get("properties"), dict) else {}
        rules_by_id[rid] = {
            "id": rid,
            "name": name or rid,
            "severity": severity,
            "pdk": str(raw["pdk"]).strip() if isinstance(raw.get("pdk"), str) and raw["pdk"].strip() else file_pdk,
            "applies_to": applies_to,
            "condition": _kg_scalar_str(raw.get("condition"), field="condition", code="invalid_kg_rule"),
            "action": _kg_scalar_str(raw.get("action") if "action" in raw else raw.get("description"), field="action", code="invalid_kg_rule"),
            "properties": props,
        }
    return list(entities_by_id.values()), list(relations_by_key.values()), list(rules_by_id.values())


_EXCLUDED_ASSET_KINDS = frozenset({"skill", "flat_skill_copy", "eval", "flat_eval_copy"})
_EXCLUDED_ASSET_FILENAMES = frozenset({"skill.txt", "skill.md"})
_EXCLUDED_ASSET_SEGMENTS = ("/skills/", "/skills_structured/", "/all_skills_flat_txt/", "/eval_sets_flat_txt/")
_VENDOR_THREAD_LOCAL = threading.local()
_INDEX_CACHE_LOCK = threading.RLock()
_ASSET_INDEX_CACHE: dict[str, tuple[tuple[Any, ...], "_CachedBM25Index"]] = {}
_DOC_REG_INDEX_CACHE: dict[tuple[Any, ...], "_CachedBM25Index"] = {}


def _is_excluded_vendor_skill_asset(path: str, kind: str | None = None) -> bool:
    """Exclude raw vendor skill/eval text dumps from eda_kb_search (skills belong to skill_search)."""
    if kind and str(kind).casefold() in _EXCLUDED_ASSET_KINDS:
        return True
    normalized = str(path or "").replace("\\", "/").strip()
    if not normalized:
        return False
    folded = normalized.casefold()
    basename = PurePosixPath(folded).name
    if basename in _EXCLUDED_ASSET_FILENAMES:
        return True
    padded = "/" + folded.lstrip("/")
    return any(segment in padded for segment in _EXCLUDED_ASSET_SEGMENTS)


class _CachedBM25Index:
    """Lightweight in-memory inverted BM25 index for sub-millisecond lexical search."""

    __slots__ = ("records", "postings", "doc_lens", "avgdl", "idf")

    def __init__(self, records: list[dict[str, Any]], texts: list[str]):
        self.records = records
        self.postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
        self.doc_lens: list[int] = []
        df: dict[str, int] = defaultdict(int)
        for idx, text in enumerate(texts):
            toks = _tokens(text)
            self.doc_lens.append(len(toks))
            counts = Counter(toks)
            for term, tf in counts.items():
                self.postings[term].append((idx, tf))
                df[term] += 1
        n_docs = len(records)
        self.avgdl = (sum(self.doc_lens) / n_docs) if n_docs else 1.0
        self.idf = {
            term: math.log(1.0 + (n_docs - freq + 0.5) / (freq + 0.5))
            for term, freq in df.items()
        }

    def search(self, query: str, *, limit: int = 8, predicate=None) -> list[tuple[float, dict[str, Any]]]:
        q_tokens = list(dict.fromkeys(_tokens(query)))
        if not q_tokens or not self.records:
            return []
        k1, b = 1.5, 0.75
        avgdl = self.avgdl or 1.0
        scores: dict[int, float] = defaultdict(float)
        for term in q_tokens:
            plist = self.postings.get(term)
            if not plist:
                continue
            idf = self.idf[term]
            for doc_idx, tf in plist:
                dl = self.doc_lens[doc_idx]
                scores[doc_idx] += idf * (tf * (k1 + 1.0)) / (tf + k1 * (1.0 - b + b * dl / avgdl))
        if not scores:
            return []
        ranked: list[tuple[float, str, dict[str, Any]]] = []
        for doc_idx, sc in scores.items():
            if sc <= 0:
                continue
            rec = self.records[doc_idx]
            if predicate is not None and not predicate(rec):
                continue
            ranked.append((sc, str(rec.get("sort_key", "")), rec))
        ranked.sort(key=lambda item: (-item[0], item[1]))
        return [(round(sc, 6), rec) for sc, _, rec in ranked[:limit]]


def _get_vendor_ro_connection(vendor_db: Path) -> sqlite3.Connection:
    """Return a thread-local cached read-only SQLite connection refreshed on file stat changes."""
    resolved = vendor_db.resolve()
    key = resolved.as_posix()
    st = resolved.stat()
    sig = (st.st_mtime_ns, st.st_size)
    cache: dict[str, tuple[tuple[int, int], sqlite3.Connection]] = getattr(_VENDOR_THREAD_LOCAL, "conns", None)
    if cache is None:
        cache = {}
        _VENDOR_THREAD_LOCAL.conns = cache
    cached = cache.get(key)
    if cached is not None and cached[0] == sig:
        return cached[1]
    if cached is not None:
        try:
            cached[1].close()
        except sqlite3.Error:
            pass
    uri = f"file:{key}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    cache[key] = (sig, conn)
    return conn


def _overrides_fingerprint(asset_store: Any) -> tuple[tuple[str, int, int], ...]:
    directory = getattr(asset_store, "directory", None)
    if directory is None:
        return ()
    overrides_dir = Path(directory) / "overrides"
    if not overrides_dir.is_dir():
        return ()
    entries: list[tuple[str, int, int]] = []
    for root_dir, _, filenames in os.walk(overrides_dir, followlinks=False):
        for fname in sorted(filenames):
            fpath = Path(root_dir) / fname
            try:
                st = fpath.stat()
            except OSError:
                continue
            entries.append((fpath.relative_to(overrides_dir).as_posix(), st.st_mtime_ns, st.st_size))
    return tuple(entries)


def _get_asset_bm25_index(asset_store: Any) -> _CachedBM25Index | None:
    if not (hasattr(asset_store, "files") and hasattr(asset_store, "text") and hasattr(asset_store, "refresh")):
        return None
    asset_store.refresh()
    cache_key = str(getattr(asset_store, "directory", id(asset_store)))
    fingerprint = (getattr(asset_store, "fingerprint", None), _overrides_fingerprint(asset_store))
    with _INDEX_CACHE_LOCK:
        cached = _ASSET_INDEX_CACHE.get(cache_key)
        if cached is not None and cached[0] == fingerprint:
            return cached[1]
    records: list[dict[str, Any]] = []
    texts: list[str] = []
    for name, item in sorted(asset_store.files.items()):
        kind = item.get("kind") if isinstance(item, dict) else None
        if _is_excluded_vendor_skill_asset(name, kind):
            continue
        if kind == "rule":
            continue
        try:
            text, info = asset_store.text(name, refresh=False)
        except (ValueError, OSError):
            continue
        records.append({
            "path": name,
            "kind": info.get("kind", "reference"),
            "product": info.get("product"),
            "sha256": info.get("sha256"),
            "snippet": text[:500],
            "sort_key": name,
        })
        texts.append(name.replace("/", " ").replace("-", " ") + "\n" + text[:16000])
    index = _CachedBM25Index(records, texts)
    with _INDEX_CACHE_LOCK:
        _ASSET_INDEX_CACHE[cache_key] = (fingerprint, index)
    return index


def _get_doc_registry_bm25_index(doc_registry: Any, entries: list[Any], cat_filter: str | None) -> _CachedBM25Index:
    entries_sig = tuple((e.uri, getattr(e, "sha256", None)) for e in entries)
    cache_key = (id(doc_registry), cat_filter, entries_sig)
    with _INDEX_CACHE_LOCK:
        cached = _DOC_REG_INDEX_CACHE.get(cache_key)
        if cached is not None:
            return cached
    records: list[dict[str, Any]] = []
    texts: list[str] = []
    for entry in entries:
        try:
            body = doc_registry.read(entry.uri)
        except (KeyError, OSError, ValueError):
            continue
        records.append({
            "uri": entry.uri,
            "name": entry.name,
            "category": entry.category,
            "sha256": getattr(entry, "sha256", None),
            "mime_type": getattr(entry, "mime_type", "text/plain"),
            "snippet": body[:600],
            "sort_key": entry.uri,
        })
        texts.append(f"{entry.name} {entry.description} {entry.category}\n{body[:8000]}")
    index = _CachedBM25Index(records, texts)
    with _INDEX_CACHE_LOCK:
        if len(_DOC_REG_INDEX_CACHE) > 32:
            _DOC_REG_INDEX_CACHE.clear()
        _DOC_REG_INDEX_CACHE[cache_key] = index
    return index


class LocalKBEngine:
    """Layered user/project document + structured knowledge-graph engine."""

    def __init__(self, *, root: str | Path | None = None, user_kb_dir: str | Path | None = None):
        self.project_root = Path(root).expanduser().resolve() if root is not None else None
        self._explicit_user_kb_dir = Path(user_kb_dir).expanduser().resolve() if user_kb_dir is not None else None

    @property
    def user_kb_dir(self) -> Path:
        return self._explicit_user_kb_dir if self._explicit_user_kb_dir is not None else default_user_kb_dir()

    def user_db_path(self) -> Path:
        return self.user_kb_dir / USER_KB_FILENAME

    def project_db_path(self, root: str | Path | None = None) -> Path | None:
        effective = Path(root).expanduser().resolve() if root is not None else self.project_root
        if effective is None:
            return None
        return project_kb_dir(effective) / USER_KB_FILENAME

    def _stores(self, *, root: str | Path | None = None) -> list[tuple[str, _UserKBStore]]:
        stores: list[tuple[str, _UserKBStore]] = []
        proj_path = self.project_db_path(root)
        user_path = self.user_db_path()
        if proj_path is not None and proj_path.is_file() and proj_path.resolve() != user_path.resolve():
            stores.append(("project", _UserKBStore(proj_path, create=False)))
        if user_path.is_file():
            stores.append(("user", _UserKBStore(user_path, create=False)))
        return stores

    def _target_store(self, *, scope: str = "user", root: str | Path | None = None, create: bool = True) -> tuple[str, _UserKBStore]:
        if scope not in ("user", "project"):
            raise KBError("invalid_scope", "scope must be 'user' or 'project'")
        if scope == "project":
            proj_path = self.project_db_path(root)
            if proj_path is None:
                raise KBError("missing_project_root", "scope='project' requires a project root")
            return "project", _UserKBStore(proj_path, create=create)
        return "user", _UserKBStore(self.user_db_path(), create=create)

    def _import_single_file(
        self,
        store: _UserKBStore,
        file_path: Path,
        *,
        logical_rel: str,
        category: str,
        pdk: str | None,
        tags: list[str],
        doc_id: str | None,
        strict: bool,
    ) -> tuple[str, dict[str, Any]]:
        suffix = file_path.suffix.lower()
        if suffix not in SUPPORTED_SUFFIXES:
            if strict:
                raise KBError("unsupported_format", f"Unsupported file format: {suffix}")
            return "skipped", {"path": logical_rel, "reason": "unsupported_format"}
        try:
            stat_info = file_path.stat()
        except OSError as exc:
            if strict:
                raise KBError("file_unreadable", str(exc)) from exc
            return "skipped", {"path": logical_rel, "reason": "unreadable"}
        if stat_info.st_size > MAX_FILE_BYTES:
            if strict:
                raise KBError("file_too_large", "File exceeds the 50 MB local KB import limit")
            return "skipped", {"path": logical_rel, "reason": "file_too_large"}
        try:
            raw_bytes = file_path.read_bytes()
        except OSError as exc:
            if strict:
                raise KBError("file_unreadable", str(exc)) from exc
            return "skipped", {"path": logical_rel, "reason": "unreadable", "code": "file_unreadable"}
        file_sha256 = hashlib.sha256(raw_bytes).hexdigest()

        if suffix in PDF_SUFFIXES:
            if not raw_bytes:
                if strict:
                    raise KBError("empty_pdf", "PDF file is empty (0 bytes)")
                return "skipped", {"path": logical_rel, "reason": "empty_pdf", "code": "empty_pdf"}
            try:
                parsed = parse_pdf(raw_bytes)
            except Exception as exc:
                msg = str(exc) or type(exc).__name__
                if b"/Encrypt" in raw_bytes and "encrypt" not in msg.lower():
                    msg = f"Encrypted or malformed PDF cannot be indexed without decryption ({msg})"
                if strict:
                    raise KBError("document_parse_failed", msg) from exc
                return "skipped", {"path": logical_rel, "reason": f"parse_error: {msg}", "code": "document_parse_failed"}
            if contains_sensitive_material(parsed.source_text):
                if strict:
                    raise KBError("source_not_approved", "Document contains restricted credential or license material")
                return "skipped", {"path": logical_rel, "reason": "sensitive_material"}
            resolved_id = doc_id if doc_id else f"doc:{category}/{logical_rel}"
            if not resolved_id.startswith("doc:"):
                resolved_id = f"doc:{resolved_id}"
            title = _extract_title(parsed.source_text, file_path.stem)
            result = store.upsert_document(
                doc_id=resolved_id, title=title, category=category, pdk=pdk,
                tags=tags, source_path=logical_rel, parsed=parsed, file_sha256=file_sha256,
            )
            return ("doc", result)

        if b"\x00" in raw_bytes:
            if strict:
                raise KBError("invalid_binary_content", "Binary/NUL bytes are not valid UTF-8 text or knowledge graph input")
            return "skipped", {"path": logical_rel, "reason": "binary_content", "code": "invalid_binary_content"}
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            if strict:
                raise KBError("invalid_encoding", "Text/KG file must be valid UTF-8") from exc
            return "skipped", {"path": logical_rel, "reason": "invalid_utf8", "code": "invalid_encoding"}
        if contains_sensitive_material(text):
            if strict:
                raise KBError("source_not_approved", "Source contains restricted credential or license material")
            return "skipped", {"path": logical_rel, "reason": "sensitive_material"}

        if suffix in KG_SUFFIXES:
            try:
                loaded = json.loads(text) if suffix == ".json" else yaml.safe_load(text)
            except (json.JSONDecodeError, yaml.YAMLError, ValueError, RecursionError) as exc:
                if strict:
                    raise KBError("invalid_kg_syntax", f"Failed to parse {suffix} knowledge graph: {exc}") from exc
                return "skipped", {"path": logical_rel, "reason": "invalid_kg_syntax", "code": "invalid_kg_syntax"}
            try:
                parsed_kg = _parse_kg_payload(loaded, default_pdk=pdk)
            except KBError as exc:
                if strict:
                    raise
                return "skipped", {"path": logical_rel, "reason": f"{exc.code}: {exc}", "code": exc.code}
            if parsed_kg is None:
                if strict:
                    raise KBError("invalid_kg_file", "JSON/YAML file must contain at least one of: entities, relations, rules")
                return "skipped", {"path": logical_rel, "reason": "not_a_knowledge_graph", "code": "invalid_kg_file"}
            entities, relations, rules = parsed_kg
            source_id = f"kgsrc:{category}/{logical_rel}"
            result = store.upsert_kg(
                source_id=source_id, source_path=logical_rel, category=category,
                pdk=pdk, tags=tags, file_sha256=file_sha256,
                entities=entities, relations=relations, rules=rules,
            )
            return ("kg", result)

        fmt = "markdown" if suffix in {".md", ".markdown"} else "text"
        try:
            parsed = parse_document(text, format=fmt, source=logical_rel)
        except (ValueError, RuntimeError) as exc:
            if strict:
                raise KBError("document_parse_failed", str(exc)) from exc
            return "skipped", {"path": logical_rel, "reason": f"parse_error: {exc}", "code": "document_parse_failed"}
        resolved_id = doc_id if doc_id else f"doc:{category}/{logical_rel}"
        if not resolved_id.startswith("doc:"):
            resolved_id = f"doc:{resolved_id}"
        title = _extract_title(text, file_path.stem)
        result = store.upsert_document(
            doc_id=resolved_id, title=title, category=category, pdk=pdk,
            tags=tags, source_path=logical_rel, parsed=parsed, file_sha256=file_sha256,
        )
        return ("doc", result)

    def import_path(
        self,
        path: str | Path,
        *,
        category: str = "user",
        pdk: str | None = None,
        tags: Sequence[str] | str = (),
        scope: str = "user",
        root: str | Path | None = None,
        doc_id: str | None = None,
    ) -> dict[str, Any]:
        """Import a single file or directory recursively into user or project KB."""
        raw_path = Path(path).expanduser()
        if raw_path.is_symlink():
            raise KBError("source_not_approved", "Symlinks are not admitted for KB import")
        target = raw_path.resolve()
        if not target.exists():
            raise KBError("path_not_found", f"Import path does not exist: {raw_path}")
        if is_protected_source_path(str(target)):
            raise KBError("source_not_approved", "Protected path is excluded from KB import")

        clean_category = str(category or "user").strip() or "user"
        clean_pdk = str(pdk).strip() if isinstance(pdk, str) and pdk.strip() else None
        clean_tags = _normalize_tags(tags)
        tier, store = self._target_store(scope=scope, root=root, create=True)

        imported_docs: list[dict[str, Any]] = []
        imported_kg_files: list[dict[str, Any]] = []
        unchanged: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []

        if target.is_file():
            reason = _relative_has_hidden_or_protected(target)
            if reason:
                raise KBError("source_not_approved", f"File excluded from KB import ({reason})")
            kind, info = self._import_single_file(
                store, target, logical_rel=target.name,
                category=clean_category, pdk=clean_pdk, tags=clean_tags, doc_id=doc_id, strict=True,
            )
            if kind == "doc":
                (imported_docs if info["changed"] else unchanged).append(info)
            elif kind == "kg":
                (imported_kg_files if info["changed"] else unchanged).append(info)
        elif target.is_dir():
            for directory, folders, filenames in os.walk(target, followlinks=False):
                current_dir = Path(directory)
                kept_folders = []
                for folder in sorted(folders):
                    sub = current_dir / folder
                    rel_sub = sub.relative_to(target).as_posix()
                    reason = _relative_has_hidden_or_protected(sub, target)
                    if reason:
                        skipped.append({"path": rel_sub, "reason": reason})
                    else:
                        kept_folders.append(folder)
                folders[:] = kept_folders
                for filename in sorted(filenames):
                    file_path = current_dir / filename
                    rel_name = file_path.relative_to(target).as_posix()
                    reason = _relative_has_hidden_or_protected(file_path, target)
                    if reason:
                        skipped.append({"path": rel_name, "reason": reason})
                        continue
                    kind, info = self._import_single_file(
                        store, file_path, logical_rel=rel_name,
                        category=clean_category, pdk=clean_pdk, tags=clean_tags, doc_id=None, strict=False,
                    )
                    if kind == "doc":
                        (imported_docs if info["changed"] else unchanged).append(info)
                    elif kind == "kg":
                        (imported_kg_files if info["changed"] else unchanged).append(info)
                    else:
                        skipped.append(info)
        else:
            raise KBError("invalid_path", f"Import path must be a regular file or directory: {raw_path}")

        totals = store.stats()
        return {
            "scope": tier,
            "db_path": str(store.path),
            "imported_docs": imported_docs,
            "imported_kg_files": imported_kg_files,
            "unchanged": unchanged,
            "skipped": skipped,
            "counts": {
                "docs_changed": len(imported_docs),
                "kg_changed": len(imported_kg_files),
                "unchanged": len(unchanged),
                "skipped": len(skipped),
                "total_documents": totals["documents"],
                "total_chunks": totals["chunks"],
                "total_entities": totals["entities"],
                "total_relations": totals["relations"],
                "total_rules": totals["rules"],
            },
        }

    def status(self, *, root: str | Path | None = None) -> dict[str, Any]:
        user_stats = _UserKBStore(self.user_db_path(), create=False).stats()
        proj_path = self.project_db_path(root)
        if proj_path is not None and proj_path.resolve() != self.user_db_path().resolve():
            project_stats = _UserKBStore(proj_path, create=False).stats()
        else:
            project_stats = {
                "path": str(proj_path) if proj_path else None,
                "exists": False,
                "documents": 0,
                "chunks": 0,
                "entities": 0,
                "relations": 0,
                "rules": 0,
            }
        warnings: list[str] = []
        for tier_stats in (project_stats, user_stats):
            if tier_stats.get("corrupt"):
                warnings.append(
                    f"Corrupt KB database skipped: {tier_stats.get('path')} ({tier_stats.get('error', 'database error')})"
                )
        totals = {
            key: user_stats[key] + project_stats[key]
            for key in ("documents", "chunks", "entities", "relations", "rules")
        }
        return {"user": user_stats, "project": project_stats, "totals": totals, "warnings": warnings}

    def remove(self, item_id: str, *, scope: str = "user", root: str | Path | None = None) -> dict[str, Any]:
        tier, store = self._target_store(scope=scope, root=root, create=False)
        result = store.remove(item_id)
        return {**result, "scope": tier}

    def _merged_kg(
        self,
        *,
        root: str | Path | None = None,
        pdk: str | None = None,
        category: str | None = None,
        warnings: list[str] | None = None,
        corrupt_paths: set[Path] | None = None,
    ) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any]]]:
        """Merge project and user KG tables (project overrides user by ID)."""
        entities: dict[str, dict[str, Any]] = {}
        rules: dict[str, dict[str, Any]] = {}
        rel_map: dict[tuple[str, str, str], dict[str, Any]] = {}
        skipped = corrupt_paths if corrupt_paths is not None else set()
        # Load lower-priority first so higher-priority overrides.
        for tier, store in reversed(self._stores(root=root)):
            if store.path in skipped:
                continue
            try:
                e_map, rels, r_map = store.load_all_kg(tier=tier)
            except sqlite3.DatabaseError as exc:
                skipped.add(store.path)
                if warnings is not None:
                    warnings.append(f"Corrupt KB database skipped: {store.path} ({exc})")
                continue
            entities.update(e_map)
            rules.update(r_map)
            for rel in rels:
                rel_map[(rel["source"], rel["relation"], rel["target"])] = rel

        def _pdk_ok(item_pdk: str | None) -> bool:
            if not pdk:
                return True
            return item_pdk is None or item_pdk.casefold() == pdk.casefold()

        def _cat_ok(item_cat: str | None) -> bool:
            if not category:
                return True
            return (item_cat or "").casefold() == category.casefold()

        filtered_entities = {eid: ent for eid, ent in entities.items() if _pdk_ok(ent.get("pdk")) and _cat_ok(ent.get("category"))}
        filtered_rules = {rid: rule for rid, rule in rules.items() if _pdk_ok(rule.get("pdk")) and _cat_ok(rule.get("category"))}
        filtered_rels = [rel for rel in rel_map.values() if _pdk_ok(rel.get("pdk")) and _cat_ok(rel.get("category"))]
        return filtered_entities, filtered_rels, filtered_rules

    @staticmethod
    def _match_entity_ids(selector: str, entities: dict[str, dict[str, Any]]) -> list[str]:
        needle = selector.strip().removeprefix("kg:entity:").casefold()
        if not needle:
            return []
        exact: list[str] = []
        partial: list[str] = []
        for eid, ent in entities.items():
            names = [eid, ent["name"], *ent.get("aliases", ())]
            folded = [n.casefold() for n in names if n]
            if needle in folded:
                exact.append(eid)
            elif any(needle in candidate for candidate in folded):
                partial.append(eid)
        return exact or partial

    @staticmethod
    def _expand_subgraph(
        seed_entity_ids: Iterable[str],
        entities: dict[str, dict[str, Any]],
        relations: list[dict[str, Any]],
        rules: dict[str, dict[str, Any]],
        *,
        depth: int = 1,
        seed_rule_ids: Iterable[str] = (),
    ) -> dict[str, list[dict[str, Any]]]:
        if isinstance(depth, bool) or not isinstance(depth, int):
            raise KBError("invalid_neighbors_depth", "neighbors_depth must be an integer between 0 and 2")
        clamped_depth = max(0, min(2, depth))
        visited: set[str] = set()
        queue: deque[tuple[str, int]] = deque()

        for eid in seed_entity_ids:
            if eid and eid not in visited:
                visited.add(eid)
                queue.append((eid, 0))
        for rid in seed_rule_ids:
            rule = rules.get(rid)
            if rule:
                for target_ref in rule.get("applies_to", ()):
                    if target_ref in entities and target_ref not in visited:
                        visited.add(target_ref)
                        queue.append((target_ref, 0))

        collected_rels: list[dict[str, Any]] = []
        seen_rel_keys: set[tuple[str, str, str]] = set()

        while queue:
            current, dist = queue.popleft()
            if dist >= clamped_depth:
                continue
            for rel in relations:
                if rel["source"] == current or rel["target"] == current:
                    key = (rel["source"], rel["relation"], rel["target"])
                    if key not in seen_rel_keys:
                        seen_rel_keys.add(key)
                        collected_rels.append(rel)
                    neighbor = rel["target"] if rel["source"] == current else rel["source"]
                    if neighbor not in visited:
                        visited.add(neighbor)
                        queue.append((neighbor, dist + 1))

        # Also include edges connecting two already-visited nodes.
        for rel in relations:
            key = (rel["source"], rel["relation"], rel["target"])
            if key not in seen_rel_keys and rel["source"] in visited and rel["target"] in visited:
                seen_rel_keys.add(key)
                collected_rels.append(rel)

        collected_rels.sort(key=lambda r: (r["source"], r["relation"], r["target"]))
        matched_entities = [entities[eid] for eid in sorted(visited) if eid in entities]
        visited_folded = {eid.casefold() for eid in visited}
        visited_types = {ent["type"].casefold() for ent in matched_entities}
        visited_names = {ent["name"].casefold() for ent in matched_entities}
        match_keys = visited_folded | visited_types | visited_names

        matched_rules: dict[str, dict[str, Any]] = {}
        for rid in seed_rule_ids:
            if rid in rules:
                matched_rules[rid] = rules[rid]
        for rid, rule in rules.items():
            applies = {item.casefold() for item in rule.get("applies_to", ())}
            if applies & match_keys:
                matched_rules[rid] = rule

        return {
            "entities": matched_entities,
            "relations": collected_rels,
            "rules": [matched_rules[rid] for rid in sorted(matched_rules)],
        }

    def search(
        self,
        query: str,
        *,
        scope: str = "all",
        category: str | None = None,
        pdk: str | None = None,
        entity: str | None = None,
        limit: int = 8,
        neighbors_depth: int = 1,
        settings: Any = None,
        doc_registry: Any = None,
        asset_store: Any = None,
        root: str | Path | None = None,
    ) -> dict[str, Any]:
        if scope not in VALID_SCOPES:
            raise KBError("invalid_scope", f"scope must be one of {VALID_SCOPES}")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 50:
            raise KBError("invalid_limit", "limit must be between 1 and 50")
        query = str(query or "").replace("\x00", " ")

        effective_root = root if root is not None else (getattr(settings, "root", None) or self.project_root)
        warnings: list[str] = []
        tiers_searched: list[str] = []
        results: list[dict[str, Any]] = []
        seen_ids: set[str] = set()

        def add_result(item: dict[str, Any], boost: float = 0.0) -> None:
            if item["id"] in seen_ids:
                return
            seen_ids.add(item["id"])
            entry = dict(item)
            entry["score"] = round(float(entry.get("score", 0.0)) + boost, 6)
            results.append(entry)

        # 1 & 2. Project KB -> User KB (documents + knowledge graph)
        stores = self._stores(root=effective_root)
        corrupt_paths: set[Path] = set()

        def _warn_corrupt(store: _UserKBStore, exc: sqlite3.DatabaseError) -> None:
            if store.path not in corrupt_paths:
                corrupt_paths.add(store.path)
                warnings.append(f"Corrupt KB database skipped: {store.path} ({exc})")

        project_doc_ids: set[str] = set()
        if stores and stores[0][0] == "project":
            try:
                project_doc_ids = stores[0][1].list_doc_ids()
            except sqlite3.DatabaseError as exc:
                _warn_corrupt(stores[0][1], exc)

        if scope in ("all", "user", "pdk"):
            for tier, store in stores:
                if store.path in corrupt_paths:
                    continue
                tiers_searched.append(f"{tier}_docs")
                tier_boost = 4.0 if tier == "project" else 3.0
                try:
                    hits = store.search_docs(query, tier=tier, category=category, pdk=pdk, limit=limit * 2)
                except sqlite3.DatabaseError as exc:
                    _warn_corrupt(store, exc)
                    continue
                for hit in hits:
                    if tier == "user" and hit["id"] in project_doc_ids:
                        continue
                    add_result(hit, boost=tier_boost)

        kg_subgraph: dict[str, list[dict[str, Any]]] = {"entities": [], "relations": [], "rules": []}
        if scope in ("all", "user", "graph", "rules", "pdk") and stores:
            tiers_searched.append("knowledge_graph")
            all_entities, all_relations, all_rules = self._merged_kg(
                root=effective_root,
                pdk=pdk,
                category=category,
                warnings=warnings,
                corrupt_paths=corrupt_paths,
            )
            seed_entities: list[str] = []
            seed_rules: list[str] = []

            if entity:
                for eid in self._match_entity_ids(entity, all_entities):
                    if eid not in seed_entities:
                        seed_entities.append(eid)
                        ent = all_entities[eid]
                        add_result({
                            "id": ent["id"],
                            "tier": ent["tier"],
                            "kind": f"kg_entity:{ent['type']}",
                            "title": ent["name"],
                            "category": ent["category"],
                            "score": 10.0,
                            "snippet": ent["description"] or json.dumps(ent["properties"], ensure_ascii=False)[:400],
                            "provenance": {"entity_id": ent["entity_id"], "type": ent["type"], "pdk": ent["pdk"], "aliases": ent["aliases"]},
                        }, boost=4.0 if ent["tier"] == "project" else 3.0)

            if scope != "rules":
                # Also match entity names/ids directly from query tokens.
                for eid in self._match_entity_ids(query, all_entities):
                    if eid not in seed_entities:
                        seed_entities.append(eid)
                        ent = all_entities[eid]
                        add_result({
                            "id": ent["id"],
                            "tier": ent["tier"],
                            "kind": f"kg_entity:{ent['type']}",
                            "title": ent["name"],
                            "category": ent["category"],
                            "score": 8.0,
                            "snippet": ent["description"] or json.dumps(ent["properties"], ensure_ascii=False)[:400],
                            "provenance": {"entity_id": ent["entity_id"], "type": ent["type"], "pdk": ent["pdk"], "aliases": ent["aliases"]},
                        }, boost=4.0 if ent["tier"] == "project" else 3.0)

                seen_entity_ids: set[str] = set()
                project_entity_ids = {eid for eid, ent in all_entities.items() if ent["tier"] == "project"}
                for tier, store in stores:
                    if store.path in corrupt_paths:
                        continue
                    try:
                        kg_ent_hits = store.search_kg_entities(query, tier=tier, category=category, pdk=pdk, limit=limit * 2)
                    except sqlite3.DatabaseError as exc:
                        _warn_corrupt(store, exc)
                        continue
                    for ent in kg_ent_hits:
                        eid = ent["entity_id"]
                        if tier == "user" and eid in project_entity_ids:
                            continue
                        if eid in seen_entity_ids or eid not in all_entities:
                            continue
                        seen_entity_ids.add(eid)
                        resolved = all_entities[eid]
                        if eid not in seed_entities:
                            seed_entities.append(eid)
                        add_result({
                            "id": resolved["id"],
                            "tier": resolved["tier"],
                            "kind": f"kg_entity:{resolved['type']}",
                            "title": resolved["name"],
                            "category": resolved["category"],
                            "score": ent["score"],
                            "snippet": resolved["description"] or json.dumps(resolved["properties"], ensure_ascii=False)[:400],
                            "provenance": {"entity_id": eid, "type": resolved["type"], "pdk": resolved["pdk"], "aliases": resolved["aliases"]},
                        }, boost=4.0 if resolved["tier"] == "project" else 3.0)

            seen_rule_ids: set[str] = set()
            project_rule_ids = {rid for rid, rule in all_rules.items() if rule["tier"] == "project"}
            for tier, store in stores:
                if store.path in corrupt_paths:
                    continue
                try:
                    kg_rule_hits = store.search_kg_rules(query, tier=tier, category=category, pdk=pdk, limit=limit * 2)
                except sqlite3.DatabaseError as exc:
                    _warn_corrupt(store, exc)
                    continue
                for rule in kg_rule_hits:
                    rid = rule["rule_id"]
                    if tier == "user" and rid in project_rule_ids:
                        continue
                    if rid in seen_rule_ids or rid not in all_rules:
                        continue
                    seen_rule_ids.add(rid)
                    resolved = all_rules[rid]
                    if rid not in seed_rules:
                        seed_rules.append(rid)
                    add_result({
                        "id": resolved["id"],
                        "tier": resolved["tier"],
                        "kind": f"kg_rule:{resolved['severity']}",
                        "title": resolved["name"],
                        "category": resolved["category"],
                        "score": rule["score"],
                        "snippet": f"[{resolved['severity']}] {resolved['condition']} -> {resolved['action']}".strip(" ->"),
                        "provenance": {"rule_id": rid, "severity": resolved["severity"], "pdk": resolved["pdk"], "applies_to": resolved["applies_to"]},
                    }, boost=3.5 if resolved["tier"] == "project" else 2.5)

            if seed_entities or seed_rules:
                kg_subgraph = self._expand_subgraph(
                    seed_entities, all_entities, all_relations, all_rules,
                    depth=neighbors_depth, seed_rule_ids=seed_rules,
                )
                # Surface associated KG rules discovered via entity expansion.
                for rule in kg_subgraph["rules"]:
                    add_result({
                        "id": rule["id"],
                        "tier": rule["tier"],
                        "kind": f"kg_rule:{rule['severity']}",
                        "title": rule["name"],
                        "category": rule["category"],
                        "score": 2.0,
                        "snippet": f"[{rule['severity']}] {rule['condition']} -> {rule['action']}".strip(" ->"),
                        "provenance": {"rule_id": rule["rule_id"], "severity": rule["severity"], "pdk": rule["pdk"], "applies_to": rule["applies_to"]},
                    }, boost=2.0 if rule["tier"] == "project" else 1.5)

        # 3. Optional local vendor KnowledgeStore (read-only if knowledge.sqlite3 exists)
        if scope in ("all", "vendor", "rules", "pdk") and settings is not None and getattr(settings, "data_dir", None):
            vendor_db = Path(settings.data_dir) / "knowledge.sqlite3"
            if vendor_db.is_file():
                tiers_searched.append("vendor_kb")
                self._search_vendor_kb(
                    vendor_db, query, category=category, pdk=pdk, limit=limit,
                    add_result=add_result, warnings=warnings,
                )

        # 4. Optional AssetStore (rules + vendor plaintext assets)
        if asset_store is not None and scope in ("all", "vendor", "rules"):
            self._search_asset_store(
                asset_store, query, scope=scope, category=category, limit=limit,
                add_result=add_result, tiers_searched=tiers_searched, warnings=warnings,
            )

        # 5. Built-in DocumentRegistry (guides / rules / pdk)
        if doc_registry is not None and scope in ("all", "rules", "pdk"):
            tiers_searched.append("builtin_docs")
            self._search_doc_registry(
                doc_registry, query, scope=scope, category=category, pdk=pdk, limit=limit,
                add_result=add_result,
            )

        results.sort(key=lambda item: (-float(item["score"]), item["id"]))
        return {
            "query": query,
            "scope": scope,
            "results": results[:limit],
            "kg_subgraph": kg_subgraph,
            "tiers_searched": tiers_searched,
            "warnings": warnings,
        }

    @staticmethod
    def _search_vendor_kb(
        vendor_db: Path,
        query: str,
        *,
        category: str | None,
        pdk: str | None,
        limit: int,
        add_result,
        warnings: list[str],
    ) -> None:
        match = _fts_match_expression(query)
        if not match:
            return
        try:
            db = _get_vendor_ro_connection(vendor_db)
            filters: list[str] = []
            filter_params: list[Any] = []
            if category:
                filters.append("d.category = ?")
                filter_params.append(category)
            if pdk:
                filters.append("lower(coalesce(d.process, '')) = lower(?)")
                filter_params.append(pdk)
            filter_sql = (" WHERE " + " AND ".join(filters)) if filters else ""
            # Fast FTS5 native top-K (`ORDER BY rank`) avoids scanning and sorting the entire 680MB index.
            fts_limit = max(limit * (32 if filters else 8), 256 if filters else 64)
            sql = (
                "WITH fts_hits AS ("
                "  SELECT rowid AS chunk_id, rank AS raw_bm25 "
                "  FROM chunks_fts WHERE chunks_fts MATCH ? "
                "  ORDER BY rank LIMIT ?"
                ") "
                "SELECT h.chunk_id, h.raw_bm25, "
                "  c.content AS snippet, c.char_start, c.char_end, c.metadata AS child_metadata, "
                "  d.id AS document_id, d.project_id, d.title, d.category, d.process, "
                "  d.source, d.source_format, d.content_hash AS document_hash "
                "FROM fts_hits h "
                "JOIN children c ON c.id = h.chunk_id "
                "JOIN parents p ON p.id = c.parent_id "
                "JOIN documents d ON d.id = p.document_id"
                f"{filter_sql} "
                "ORDER BY h.raw_bm25 ASC, h.chunk_id ASC"
            )
            rows = db.execute(sql, [match, fts_limit, *filter_params]).fetchall()
            if filters and len(rows) < limit:
                # Fallback scoped query only when selective category/pdk filters missed the top-K global FTS slice.
                fallback_sql = (
                    "SELECT c.id AS chunk_id, bm25(chunks_fts) AS raw_bm25, "
                    "  c.content AS snippet, c.char_start, c.char_end, c.metadata AS child_metadata, "
                    "  d.id AS document_id, d.project_id, d.title, d.category, d.process, "
                    "  d.source, d.source_format, d.content_hash AS document_hash "
                    "FROM chunks_fts "
                    "JOIN children c ON c.id = chunks_fts.rowid "
                    "JOIN parents p ON p.id = c.parent_id "
                    "JOIN documents d ON d.id = p.document_id "
                    f"WHERE chunks_fts MATCH ? AND {' AND '.join(filters)} "
                    "ORDER BY raw_bm25 ASC, c.id ASC LIMIT ?"
                )
                rows = db.execute(fallback_sql, [match, *filter_params, max(limit * 4, 32)]).fetchall()
            seen_docs: set[tuple[str, str]] = set()
            added = 0
            for row in rows:
                pid = str(row["project_id"])
                doc_id = str(row["document_id"])
                if (pid, doc_id) in seen_docs:
                    continue
                source = str(row["source"] or "")
                title = str(row["title"] or source or doc_id)
                snippet = str(row["snippet"] or "")
                if is_protected_source_path(source):
                    continue
                if contains_sensitive_material(snippet) or contains_sensitive_material(title) or contains_sensitive_material(source):
                    continue
                seen_docs.add((pid, doc_id))
                raw_bm25 = float(row["raw_bm25"] or 0.0)
                score = round(max(0.01, -raw_bm25 + 1.0), 6)
                line_start = None
                line_end = None
                raw_meta = row["child_metadata"]
                if isinstance(raw_meta, str) and raw_meta:
                    try:
                        meta_obj = json.loads(raw_meta)
                        if isinstance(meta_obj, dict):
                            line_start = meta_obj.get("line_start")
                            line_end = meta_obj.get("line_end")
                    except ValueError:
                        pass
                add_result({
                    "id": f"vendor:{pid}:{doc_id}",
                    "tier": "vendor",
                    "kind": f"vendor_doc:{row['source_format'] or 'text'}",
                    "title": title,
                    "category": row["category"] or "vendor",
                    "score": score,
                    "snippet": snippet[:600],
                    "provenance": {
                        "project_id": pid,
                        "document_id": doc_id,
                        "source": source,
                        "document_hash": row["document_hash"],
                        "char_start": row["char_start"],
                        "char_end": row["char_end"],
                        "line_start": line_start,
                        "line_end": line_end,
                    },
                }, boost=1.0)
                added += 1
                if added >= limit:
                    break
        except (KnowledgeError, sqlite3.Error, ValueError, OSError) as exc:
            warnings.append(f"Vendor KB skipped: {exc}")

    @staticmethod
    def _search_asset_store(
        asset_store: Any,
        query: str,
        *,
        scope: str,
        category: str | None,
        limit: int,
        add_result,
        tiers_searched: list[str],
        warnings: list[str],
    ) -> None:
        try:
            if scope in ("all", "rules") and (category is None or category == "rules"):
                tiers_searched.append("asset_rules")
                rules = asset_store.rules(query=query)
                if rules:
                    docs = [f"{r['name']} {r.get('path', '')}\n{r.get('text', '')}" for r in rules]
                    scores = bm25_scores(query, docs)
                    for rule, sc in zip(rules, scores):
                        q_low = query.casefold()
                        bonus = 2.0 if rule["name"].casefold() in q_low else 0.0
                        if sc + bonus <= 0:
                            continue
                        tier = "project" if rule.get("kind") == "project_override_rule" else (
                            "user" if rule.get("kind") == "user_override_rule" else "vendor_asset"
                        )
                        boost = 3.5 if tier == "project" else (2.5 if tier == "user" else 1.2)
                        add_result({
                            "id": f"asset:{rule['path']}",
                            "tier": tier,
                            "kind": "rule",
                            "title": rule["name"],
                            "category": "rules",
                            "score": round(float(sc) + bonus, 6),
                            "snippet": str(rule.get("text", ""))[:600],
                            "provenance": {"path": rule["path"], "sha256": rule.get("sha256"), "kind": rule.get("kind")},
                        }, boost=boost)
            if scope in ("all", "vendor") and getattr(asset_store, "files", None):
                tiers_searched.append("vendor_assets")
                want_kind = category if category and category != "rules" else None
                index = _get_asset_bm25_index(asset_store)
                if index is not None:
                    predicate = (lambda rec: rec.get("kind") == want_kind) if want_kind else None
                    for sc, row in index.search(query, limit=limit, predicate=predicate):
                        add_result({
                            "id": f"asset:{row['path']}",
                            "tier": "vendor_asset",
                            "kind": f"asset:{row.get('kind', 'reference')}",
                            "title": row["path"],
                            "category": row.get("kind", "vendor"),
                            "score": float(sc),
                            "snippet": row.get("snippet", ""),
                            "provenance": {"path": row["path"], "product": row.get("product"), "sha256": row.get("sha256")},
                        }, boost=0.8)
                else:
                    found = asset_store.search(query, kind=want_kind, limit=limit * 3)
                    added = 0
                    for row in found.get("results", ()):
                        if _is_excluded_vendor_skill_asset(row.get("path", ""), row.get("kind")):
                            continue
                        try:
                            text, _ = asset_store.text(row["path"], refresh=False)
                            snippet = text[:500]
                        except (ValueError, OSError):
                            snippet = ""
                        add_result({
                            "id": f"asset:{row['path']}",
                            "tier": "vendor_asset",
                            "kind": f"asset:{row.get('kind', 'reference')}",
                            "title": row["path"],
                            "category": row.get("kind", "vendor"),
                            "score": float(row.get("score", 0.0)),
                            "snippet": snippet,
                            "provenance": {"path": row["path"], "product": row.get("product"), "sha256": row.get("sha256")},
                        }, boost=0.8)
                        added += 1
                        if added >= limit:
                            break
        except (ValueError, OSError) as exc:
            warnings.append(f"AssetStore search skipped: {exc}")

    @staticmethod
    def _search_doc_registry(
        doc_registry: Any,
        query: str,
        *,
        scope: str,
        category: str | None,
        pdk: str | None,
        limit: int,
        add_result,
    ) -> None:
        cat_filter = "pdk" if scope == "pdk" else ("rules" if scope == "rules" else category)
        try:
            entries = doc_registry.entries(cat_filter) if cat_filter in getattr(doc_registry, "CATEGORIES", ("guides", "rules", "pdk", "runtime", "workflows")) else doc_registry.entries()
        except ValueError:
            entries = []
        if cat_filter is not None:
            entries = [e for e in entries if e.category == cat_filter]
        if pdk and scope == "pdk":
            entries = [e for e in entries if e.name.casefold() == pdk.casefold()]
        if not entries:
            return
        index = _get_doc_registry_bm25_index(doc_registry, list(entries), cat_filter)
        if not index.records:
            return
        q_low = query.casefold()
        bm25_by_uri = {rec["uri"]: sc for sc, rec in index.search(query, limit=len(index.records))}
        for rec in index.records:
            sc = bm25_by_uri.get(rec["uri"], 0.0)
            bonus = 2.0 if rec["name"].casefold() in q_low or (pdk and rec["category"] == "pdk" and rec["name"].casefold() == pdk.casefold()) else 0.0
            if sc + bonus <= 0:
                continue
            add_result({
                "id": rec["uri"],
                "tier": "builtin",
                "kind": f"builtin:{rec['category']}",
                "title": rec["name"],
                "category": rec["category"],
                "score": round(float(sc) + bonus, 6),
                "snippet": rec["snippet"],
                "provenance": {"uri": rec["uri"], "sha256": rec["sha256"], "mime_type": rec["mime_type"]},
            }, boost=0.5)

    def read(
        self,
        item_id: str,
        *,
        offset: int = 0,
        max_chars: int = 4000,
        neighbors_depth: int = 1,
        settings: Any = None,
        doc_registry: Any = None,
        asset_store: Any = None,
        root: str | Path | None = None,
    ) -> dict[str, Any]:
        target = str(item_id or "").strip()
        if not target:
            raise KBError("missing_id", "Provide id, source_id, or uri")
        effective_root = root if root is not None else (getattr(settings, "root", None) or self.project_root)

        # 1. Built-in URI (analog-copilot:// or edastack://)
        if target.startswith(("analog-copilot://", "edastack://")):
            if doc_registry is None:
                raise KBError("doc_registry_unavailable", "Built-in document registry is not configured")
            candidates = [target]
            if target.startswith("analog-copilot://"):
                candidates.append("edastack://" + target[len("analog-copilot://"):])
            else:
                candidates.append("analog-copilot://" + target[len("edastack://"):])
            for candidate in candidates:
                try:
                    record = doc_registry.get(candidate)
                    paged = _page_text(record["text"], offset=offset, max_chars=max_chars)
                    return {
                        "id": record["uri"],
                        "tier": "builtin",
                        "kind": f"builtin:{record.get('category', 'doc')}",
                        "title": record.get("title") or record.get("name"),
                        "category": record.get("category"),
                        "mime_type": record.get("mimeType"),
                        "sha256": record.get("sha256"),
                        **paged,
                    }
                except KeyError:
                    continue
            raise KBError("not_found", f"Document URI not found: {target}")

        # 2. Knowledge Graph entity
        if target.startswith("kg:entity:"):
            raw_eid = target[len("kg:entity:"):]
            return self._read_kg_entity(raw_eid, root=effective_root, neighbors_depth=neighbors_depth)

        # 3. Knowledge Graph rule
        if target.startswith("kg:rule:"):
            raw_rid = target[len("kg:rule:"):]
            return self._read_kg_rule(raw_rid, root=effective_root, neighbors_depth=neighbors_depth)

        # 4. Vendor KnowledgeStore document
        if target.startswith("vendor:"):
            if settings is None or not getattr(settings, "data_dir", None):
                raise KBError("vendor_kb_unavailable", "Vendor KB is not configured")
            vendor_db = Path(settings.data_dir) / "knowledge.sqlite3"
            if not vendor_db.is_file():
                raise KBError("vendor_kb_unavailable", "Local vendor knowledge database is not present")
            rest = target[len("vendor:"):]
            if ":" in rest:
                project_id, document_id = rest.split(":", 1)
            else:
                project_id, document_id = "cadence", rest
            try:
                with sqlite3.connect(f"file:{vendor_db.as_posix()}?mode=ro", uri=True, timeout=5) as ro:
                    row = ro.execute("SELECT length(raw_content) FROM documents WHERE project_id=? AND id=?", (project_id, document_id)).fetchone()
            except sqlite3.DatabaseError as exc:
                raise KBError("vendor_kb_corrupt", f"Corrupt KB database skipped: {vendor_db} ({exc})") from exc
            if row is None:
                raise KBError("not_found", f"Vendor document not found: {target}")
            total_len = int(row[0] or 0)
            offset, max_chars = _validate_page_args(offset, max_chars, total_len=total_len)
            char_end = min(total_len, offset + max_chars)
            data = _ReadOnlyKnowledgeStore(vendor_db).read_source(
                project_id=project_id, document_id=document_id, char_start=offset, char_end=char_end,
            )
            return {
                "id": target,
                "tier": "vendor",
                "kind": "vendor_doc",
                "title": data.get("title") or data.get("source") or document_id,
                "category": data.get("category"),
                "text": data["content"],
                "offset": offset,
                "total_characters": total_len,
                "next_offset": char_end if char_end < total_len else None,
                "provenance": {
                    "project_id": project_id,
                    "document_id": document_id,
                    "source": data.get("source"),
                    "line_start": data.get("line_start"),
                    "line_end": data.get("line_end"),
                    "document_hash": data.get("document_hash"),
                    "hash_verified": data.get("hash_verified"),
                },
            }

        # 5. AssetStore file or rule
        if target.startswith("asset:"):
            if asset_store is None:
                raise KBError("asset_store_unavailable", "AssetStore is not configured")
            offset, max_chars = _validate_page_args(offset, max_chars)
            rel = target[len("asset:"):]
            if rel in getattr(asset_store, "files", {}):
                bounded = min(max_chars, 8000)
                data = asset_store.read(rel, offset=offset, max_chars=bounded)
                return {
                    "id": target,
                    "tier": "vendor_asset",
                    "kind": f"asset:{data.get('kind', 'reference')}",
                    "title": rel,
                    "category": data.get("kind", "vendor"),
                    **data,
                }
            # Support reading layered project/user rules returned by asset_store.rules()
            for rule in asset_store.rules(query=""):
                if rule.get("path") == rel or rule.get("name") == rel:
                    paged = _page_text(rule["text"], offset=offset, max_chars=max_chars)
                    return {
                        "id": target,
                        "tier": "project" if rule.get("kind") == "project_override_rule" else (
                            "user" if rule.get("kind") == "user_override_rule" else "vendor_asset"
                        ),
                        "kind": "rule",
                        "title": rule["name"],
                        "category": "rules",
                        "sha256": rule.get("sha256"),
                        **paged,
                    }
            raise KBError("not_found", f"Asset not found: {target}")

        # 6. User/Project document (explicit doc: prefix or fallback lookup)
        warnings: list[str] = []
        corrupt_paths: set[Path] = set()
        for tier, store in self._stores(root=effective_root):
            try:
                doc = store.read_doc(target, tier=tier, offset=offset, max_chars=max_chars)
            except sqlite3.DatabaseError as exc:
                if store.path not in corrupt_paths:
                    corrupt_paths.add(store.path)
                    warnings.append(f"Corrupt KB database skipped: {store.path} ({exc})")
                continue
            if doc is not None:
                if warnings:
                    doc["warnings"] = warnings
                return doc

        # Fallback: bare entity or rule ID without prefix
        all_entities, _, all_rules = self._merged_kg(
            root=effective_root, warnings=warnings, corrupt_paths=corrupt_paths
        )
        if target in all_entities:
            out = self._read_kg_entity(target, root=effective_root, neighbors_depth=neighbors_depth)
            if warnings:
                out["warnings"] = list(dict.fromkeys([*warnings, *out.get("warnings", ())]))
            return out
        if target in all_rules:
            out = self._read_kg_rule(target, root=effective_root, neighbors_depth=neighbors_depth)
            if warnings:
                out["warnings"] = list(dict.fromkeys([*warnings, *out.get("warnings", ())]))
            return out
        raise KBError("not_found", f"Knowledge item not found: {target}")

    def _read_kg_entity(self, raw_eid: str, *, root: str | Path | None, neighbors_depth: int) -> dict[str, Any]:
        warnings: list[str] = []
        entities, relations, rules = self._merged_kg(root=root, warnings=warnings)
        entity = entities.get(raw_eid)
        if entity is None:
            matches = self._match_entity_ids(raw_eid, entities)
            if len(matches) == 1:
                entity = entities[matches[0]]
                raw_eid = matches[0]
            else:
                raise KBError("not_found", f"Knowledge graph entity not found: {raw_eid}")
        subgraph = self._expand_subgraph([raw_eid], entities, relations, rules, depth=neighbors_depth)
        incoming = [rel for rel in subgraph["relations"] if rel["target"] == raw_eid]
        outgoing = [rel for rel in subgraph["relations"] if rel["source"] == raw_eid]
        payload = {
            "id": entity["id"],
            "tier": entity["tier"],
            "kind": f"kg_entity:{entity['type']}",
            "title": entity["name"],
            "category": entity["category"],
            "entity": entity,
            "incoming_relations": incoming,
            "outgoing_relations": outgoing,
            "kg_subgraph": subgraph,
        }
        if warnings:
            payload["warnings"] = warnings
        return payload

    def _read_kg_rule(self, raw_rid: str, *, root: str | Path | None, neighbors_depth: int) -> dict[str, Any]:
        warnings: list[str] = []
        entities, relations, rules = self._merged_kg(root=root, warnings=warnings)
        rule = rules.get(raw_rid)
        if rule is None:
            raise KBError("not_found", f"Knowledge graph rule not found: {raw_rid}")
        subgraph = self._expand_subgraph([], entities, relations, rules, depth=neighbors_depth, seed_rule_ids=[raw_rid])
        payload = {
            "id": rule["id"],
            "tier": rule["tier"],
            "kind": f"kg_rule:{rule['severity']}",
            "title": rule["name"],
            "category": rule["category"],
            "rule": rule,
            "kg_subgraph": subgraph,
        }
        if warnings:
            payload["warnings"] = warnings
        return payload


def build_kb_tools(settings, *, doc_registry=None, asset_store=None) -> list[ToolDefinition]:
    """Build the 2 unified public KB tools: ``eda_kb_search`` and ``eda_kb_read``."""
    root = getattr(settings, "root", None)
    engine = LocalKBEngine(root=root)
    if doc_registry is None and root is not None:
        from .doc_registry import DocumentRegistry
        doc_registry = DocumentRegistry(root)
    if asset_store is None and root is not None:
        from .cadence_assets import AssetStore
        asset_store = AssetStore(root)

    def kb_search(arguments: dict[str, Any], context: ToolContext | None) -> Observation:
        if context is not None and context.cancelled():
            return Observation(execution_status="cancelled", summary="KB search cancelled", evidence_level="administrative")
        try:
            data = engine.search(
                arguments["query"],
                scope=arguments.get("scope", "all"),
                category=arguments.get("category"),
                pdk=arguments.get("pdk"),
                entity=arguments.get("entity"),
                limit=arguments.get("limit", 8),
                neighbors_depth=arguments.get("neighbors_depth", 1),
                settings=settings,
                doc_registry=doc_registry,
                asset_store=asset_store,
                root=root,
            )
            return Observation(
                summary=f"Retrieved {len(data['results'])} KB result(s) across {', '.join(data['tiers_searched']) or 'none'}",
                data=data,
                evidence_level="administrative",
            )
        except (KBError, ValueError) as exc:
            code = getattr(exc, "code", "kb_search_failed")
            return Observation(execution_status="failed", summary=str(exc), errors=[code], evidence_level="administrative")

    def kb_read(arguments: dict[str, Any], context: ToolContext | None) -> Observation:
        if context is not None and context.cancelled():
            return Observation(execution_status="cancelled", summary="KB read cancelled", evidence_level="administrative")
        target = arguments.get("id") or arguments.get("source_id") or arguments.get("uri")
        if not target:
            return Observation(
                execution_status="failed",
                summary="Provide id, source_id, or uri",
                errors=["missing_id"],
                evidence_level="administrative",
            )
        try:
            data = engine.read(
                target,
                offset=arguments.get("offset", 0),
                max_chars=arguments.get("max_chars", 4000),
                neighbors_depth=arguments.get("neighbors_depth", 1),
                settings=settings,
                doc_registry=doc_registry,
                asset_store=asset_store,
                root=root,
            )
            return Observation(
                summary=f"Read KB item {data['id']} ({data['kind']})",
                data=data,
                evidence_level="administrative",
            )
        except (KBError, KnowledgeError, ValueError) as exc:
            code = getattr(exc, "code", "kb_read_failed")
            return Observation(execution_status="failed", summary=str(exc), errors=[code], evidence_level="administrative")

    search_schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["query"],
        "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": 4000},
            "scope": {"type": "string", "enum": list(VALID_SCOPES), "default": "all"},
            "category": {"type": "string", "minLength": 1, "maxLength": 160},
            "pdk": {"type": "string", "minLength": 1, "maxLength": 120},
            "entity": {"type": "string", "minLength": 1, "maxLength": 240},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 8},
            "neighbors_depth": {"type": "integer", "minimum": 0, "maximum": 2, "default": 1},
        },
    }

    read_schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "id": {"type": "string", "minLength": 1, "maxLength": 2048},
            "source_id": {"type": "string", "minLength": 1, "maxLength": 2048},
            "uri": {"type": "string", "minLength": 1, "maxLength": 2048},
            "offset": {"type": "integer", "minimum": 0, "default": 0},
            "max_chars": {"type": "integer", "minimum": 1, "maximum": MAX_READ_CHARS, "default": 4000},
            "neighbors_depth": {"type": "integer", "minimum": 0, "maximum": 2, "default": 1},
        },
    }

    return [
        ToolDefinition(
            name="eda_kb_search",
            description=(
                "Unified search across project/user local KB (PDF/Markdown/text docs and structured "
                "knowledge-graph entities/relations/rules), optional local vendor KB/assets, and built-in guides/rules/PDK docs."
            ),
            input_schema=search_schema,
            handler=kb_search,
            mutability="read",
            timeout_seconds=60,
            public=True,
        ),
        ToolDefinition(
            name="eda_kb_read",
            description=(
                "Read bounded text or structured knowledge-graph subgraph (with 1-2 hop relations and design rules) "
                "for any KB item by id/source_id/uri (doc:..., kg:entity:..., kg:rule:..., vendor:..., asset:..., analog-copilot://...)."
            ),
            input_schema=read_schema,
            handler=kb_read,
            mutability="read",
            timeout_seconds=60,
            public=True,
        ),
    ]
