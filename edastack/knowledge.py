"""Versioned project knowledge: parent context, child retrieval and explicit identity.

The default index is SQLite FTS5/BM25. No embedding or network call is implicit.
An injected backend enables an exact-cosine vector index.
"""
from __future__ import annotations

from contextlib import contextmanager
from copy import copy
from dataclasses import asdict, dataclass
import hashlib
from html import unescape
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
from threading import Lock
import time
from typing import Any, Literal, Mapping, Protocol, Sequence
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter, HTTPException, Request, Query
from fastapi.concurrency import run_in_threadpool
from jsonschema import Draft202012Validator
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .contracts import Observation, ToolContext, ToolDefinition
from .document_parser import (CHUNKER_VERSION, PARSER_VERSION, DocumentFormat, DocumentIR,
                              chunk_document, parse_document, parse_pdf)
from .reranking import Reranker, RerankDocument, build_reranker, validated_scores
from .settings import DEFAULT_REMOTE_ROOT, configured_readonly_prefixes


SCHEMA_VERSION = 2
LEGACY_CHUNKER_VERSION = "char-parent4000-child1000-overlap120-v1"
TOKENIZER_VERSION = "latin-cjk-bigram-v1"
MAX_SOURCE_READ_CHARS = 16_000
# The DSH complete-read check measures the UTF-8 JSON observation data.
MAX_SOURCE_READ_BYTES = 32_000
_VECTOR_CACHE_BYTES = 200 * 1024**2
_VECTOR_BATCH_ROWS = 512
_vector_cache_lock = Lock()
_vector_cache = None  # One shared (key, chunk IDs, unit vectors) snapshot per process.
_LINE_BREAK = re.compile(r"\r\n|[\n\r]")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_STATIC_PROTECTED_ROOTS = (
    "/opt/eda", "/opt/jedai", "/opt/pdk", DEFAULT_REMOTE_ROOT.lower(),
)


def _protected_roots() -> tuple[Path, ...]:
    roots = list(_STATIC_PROTECTED_ROOTS)
    for prefix in configured_readonly_prefixes():
        norm = prefix.lower()
        if norm not in roots:
            roots.append(norm)
    return tuple(Path(path) for path in roots)


_PROTECTED_ROOTS = _protected_roots()
_PROTECTED_PARTS = frozenset({
    ".cadence", ".git", ".runtime", ".ssh", "chipstack_artifacts", "virastack261", "jedai2613",
    "license", "licenses", "lic_bak", "license.dat", "cadence261_license_candidate",
    "config.backup-20261107", "installscape", "installscape261", "_internal", "cds.log",
    "prompts", "credentials", "secrets", "api-token",
})
_PROTECTED_SUFFIXES = frozenset({
    ".enc", ".vault", ".vlt", ".kb", ".lic", ".sdp", ".env", ".key", ".pem", ".p12", ".pfx",
})
_SENSITIVE_MATERIAL = re.compile(
    r"<encrypted_body\b|-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----"
    r"|^[ \t]*(?:INCREMENT|FEATURE|UPGRADE)[ \t]+\S+[ \t]+\S+[ \t]+[0-9][\w.]*[ \t]+"
    r"\S+[ \t]+(?:\d+|uncounted)\b"
    r"|^[ \t]*SERVER[ \t]+\S+[ \t]+(?:ANY|[a-f0-9]{8,}|(?:HOSTNAME|HOSTID|INTERNET|VM_UUID)=\S+)"
    r"(?:[ \t]+\d+)?[ \t]*$"
    r"|\bauthorization[ \t]*:[ \t]*(?:bearer|basic)[ \t]+\S+"
    r"|(?<![\w-])(?:sk-(?:proj-)?[A-Za-z0-9_-]{24,}+|gh[pousr]_[A-Za-z0-9]{30,}+|AKIA[A-Z0-9]{16})(?![\w-])"
    r"|://[^/:\s@]+:[^/\s@]+@",
    re.IGNORECASE | re.MULTILINE,
)
# Scan each identifier once, including hyphenated keys and long non-key text.
_ASSIGNMENT = re.compile(r"""(?<![\w-])([\w-]++)["']?[ \t]*[:=](?=[ \t]*["']?[^\s"'\x60<>{}$,;])""")
_SENSITIVE_KEYS = (
    "license_file", "lic_file", "license_server", "aws_access_key_id", "aws_secret_access_key",
    "x_amz_signature", "x_amz_credential", "api_key", "apikey", "token", "secret", "password",
)


def is_protected_source_path(path: str) -> bool:
    """Reject protected roots and path components without opening the source."""
    candidate = Path(unquote(path).lower().replace("\\", "/"))
    return (".." in candidate.parts or not _PROTECTED_PARTS.isdisjoint(candidate.parts)
            or any(part.startswith((".env.", "license.dat.", "lic_bak.", "cds.log.")) for part in candidate.parts)
            or candidate.suffix in _PROTECTED_SUFFIXES
            or any(candidate.is_relative_to(root) for root in _protected_roots()))


def contains_sensitive_material(text: str) -> bool:
    text = unescape(text) if "&" in text else text
    return (_SENSITIVE_MATERIAL.search(text) is not None or any(
        match[1].casefold().replace("-", "_").endswith(_SENSITIVE_KEYS) for match in _ASSIGNMENT.finditer(text)
    ))


def _source_locator(source: str) -> str | None:
    # Keep stable logical source URIs and remove origin-only query/fragment data.
    try:
        uri = urlsplit(source)
    except ValueError:
        return None
    if (uri.username is not None or any(ord(char) < 32 for char in source)
            or is_protected_source_path(unquote(uri.path))
            or is_protected_source_path(uri.netloc)):
        return None
    if uri.scheme == "file" or (not uri.scheme and uri.path.startswith("/")):
        return Path(uri.path).name or None
    return uri._replace(query="", fragment="").geturl() or None


def _source_allowed(source: str, text: str, *metadata: str | None) -> bool:
    return (_source_locator(source) is not None and not contains_sensitive_material(unquote(source))
            and not any(value and contains_sensitive_material(unquote(value)) for value in metadata)
            and not contains_sensitive_material(text))


def _stored_source_allowed(record, text: str) -> bool:
    return _source_allowed(record["source"], text, record["title"], record["category"], record["project_id"],
                           record["product"], record["version"], record["process"])


def _restricted_source():
    return KnowledgeError("source_not_approved", "Source content or metadata is excluded from the knowledge index")


def _source_provenance(record, line_start: int, line_end: int) -> dict:
    return {"source_id": record["id"], "path": _source_locator(record["source"]),
            "category": record["category"], "title": record["title"], "version": record["version"],
            "start_line": line_start, "end_line": line_end, "sha256": record["content_hash"]}


def _valid_source_file_hash(value):
    return value if isinstance(value, str) and _SHA256.fullmatch(value) else None


class KnowledgeError(ValueError):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code, self.status = code, status


RerankFailure = Literal["auto", "error", "fusion"]


@dataclass(frozen=True)
class EmbeddingIdentity:
    provider: str
    model: str
    dimensions: int
    revision: str

    def __post_init__(self):
        if not self.provider or not self.model or not self.revision or self.dimensions < 1:
            raise ValueError("Embedding identity needs provider/model/revision and positive dimensions")

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(json.dumps(asdict(self), sort_keys=True).encode()).hexdigest()


class EmbeddingBackend(Protocol):
    identity: EmbeddingIdentity

    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...

    def embed_query(self, text: str) -> list[float]: ...


class IngestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(min_length=1, max_length=128)
    category: str = Field(min_length=1, max_length=160)
    source: str = Field(min_length=1, max_length=2048)
    text: str = Field(min_length=1, max_length=2_000_000)
    product: str | None = Field(default=None, min_length=1, max_length=120)
    version: str | None = Field(default=None, min_length=1, max_length=120)
    process: str | None = Field(default=None, min_length=1, max_length=120)
    title: str = Field(default="", max_length=512)
    format: DocumentFormat = "auto"
    expected_index_version: int | None = Field(default=None, ge=0)

    @field_validator("project_id", "category", "source", "product", "version", "process")
    @classmethod
    def validate_scope(cls, value):
        if value is not None and not value.strip():
            raise ValueError("Scope and source fields cannot be blank")
        return value.strip() if value is not None else None

    @field_validator("text")
    @classmethod
    def validate_text(cls, value):
        if not value.strip():
            raise ValueError("Document text cannot be blank")
        return value  # citation offsets and hashes address the exact supplied text


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    project_id: str = Field(min_length=1, max_length=128)
    query: str = Field(min_length=1, max_length=4000)
    product: str | None = Field(default=None, min_length=1, max_length=120)
    version: str | None = Field(default=None, min_length=1, max_length=120)
    process: str | None = Field(default=None, min_length=1, max_length=120)
    categories: list[str] | None = Field(default=None, max_length=100)
    k: int = Field(default=6, ge=1, le=100)
    retrieval_mode: Literal["lexical", "hybrid", "both"] = "lexical"
    rerank: bool = True
    rerank_failure: RerankFailure = Field(default="auto", description="Auto tolerates an unavailable reranker and reports errors from a loaded reranker.")
    both_quota: int = Field(default=0, ge=0, le=100)
    allow_missing_categories: bool = False
    allow_partial_embeddings: bool = False

    @field_validator("categories")
    @classmethod
    def validate_categories(cls, value):
        if value is not None and any(not x.strip() or len(x) > 160 for x in value):
            raise ValueError("categories must contain exact nonempty names")
        return value


class ReindexRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    project_id: str = Field(min_length=1, max_length=128)
    categories: list[str] | None = Field(default=None, max_length=100)


def _leg_of(scores: Mapping[Any, Any], chunk_id: Any) -> str | None:
    entry = scores.get(chunk_id)
    if isinstance(entry, str):
        return entry
    if isinstance(entry, Mapping):
        leg = entry.get("hybrid_leg") or entry.get("chunk_hybrid_leg")
        if leg:
            return str(leg)
        meta = entry.get("metadata")
        if isinstance(meta, Mapping):
            leg = meta.get("hybrid_leg") or meta.get("chunk_hybrid_leg")
            if leg:
                return str(leg)
    return None


def apply_both_quota(
    ordered_ids: Sequence[Any],
    fusion_ordered_ids: Sequence[Any],
    scores: Mapping[Any, Any],
    quota: int,
) -> tuple[list[Any], dict[str, Any]]:
    if quota < 0:
        raise ValueError("quota must be non-negative")
    deduped_ordered: list[Any] = []
    seen_ordered: set[Any] = set()
    for cid in ordered_ids:
        if cid not in seen_ordered:
            seen_ordered.add(cid)
            deduped_ordered.append(cid)

    both_available = [cid for cid in deduped_ordered if _leg_of(scores, cid) == "both"]
    first_before = bool(deduped_ordered and _leg_of(scores, deduped_ordered[0]) == "both")
    if quota == 0 or not deduped_ordered:
        return deduped_ordered, {
            "quota": quota,
            "noop": True,
            "changed": False,
            "both_available": len(both_available),
            "both_prefixed": 0,
            "backfilled": 0,
            "first_was_both_before": first_before,
            "first_was_both_after": first_before,
        }

    prefixed: list[Any] = []
    prefixed_set: set[Any] = set()
    for cid in fusion_ordered_ids:
        if cid in seen_ordered and cid not in prefixed_set and _leg_of(scores, cid) == "both":
            prefixed.append(cid)
            prefixed_set.add(cid)
            if len(prefixed) >= quota:
                break

    result = prefixed + [cid for cid in deduped_ordered if cid not in prefixed_set]
    initial_prefix = set(deduped_ordered[: len(prefixed)])
    backfilled = sum(1 for cid in prefixed if cid not in initial_prefix)
    return result, {
        "quota": quota,
        "noop": False,
        "changed": result != deduped_ordered,
        "both_available": len(both_available),
        "both_prefixed": len(prefixed),
        "backfilled": backfilled,
        "first_was_both_before": first_before,
        "first_was_both_after": bool(result and _leg_of(scores, result[0]) == "both"),
    }


def _tokens(text: str) -> list[str]:
    """CJK single characters and bigrams support Chinese without a dictionary."""
    tokens: list[str] = []
    for word in re.findall(r"[\u3400-\u9fff]+|[^\W\u3400-\u9fff]+", text.lower()):
        if re.fullmatch(r"[\u3400-\u9fff]+", word):
            tokens.extend(word)
            tokens.extend(word[i:i + 2] for i in range(len(word) - 1))
        else:
            tokens.append(word)
    return tokens


def _spans(text: str, size: int, overlap: int = 0):
    start = 0
    while start < len(text):
        end = min(len(text), start + size)
        if end < len(text):
            boundary = text.rfind("\n", start + size // 2, end)
            if boundary > start:
                end = boundary + 1
        yield start, end, text[start:end]
        if end == len(text):
            return
        start = max(start + 1, end - overlap)


def _validated_vector(vector, dimensions: int) -> list[float]:
    if not isinstance(vector, (list, tuple)) or len(vector) != dimensions:
        raise KnowledgeError("embedding_shape_invalid", "Embedding dimension does not match its identity")
    if any(isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) for x in vector):
        raise KnowledgeError("embedding_value_invalid", "Embedding must contain finite numbers")
    values = [float(x) for x in vector]
    if not math.isfinite(sum(x * x for x in values)) or not any(values):
        raise KnowledgeError("embedding_value_invalid", "Embedding norm must be finite and nonzero")
    return values


def _unit_vectors(vectors, np):
    scales = np.max(np.abs(vectors), axis=1)
    if not np.isfinite(scales).all() or np.any(scales == 0):
        raise KnowledgeError("embedding_value_invalid", "Embedding norm must be finite and nonzero")
    # Scaling before the norm also handles very small vectors and keeps
    # proportional vectors aligned for chunk-ID tie-breaking.
    vectors /= scales[:, None]
    vectors /= np.sqrt(np.einsum("ij,ij->i", vectors, vectors))[:, None]
    return vectors


def _decode_vectors(rows, dimensions, np):
    try:
        vectors = [_validated_vector(json.loads(row["vector"]), dimensions) for row in rows]
    except (json.JSONDecodeError, TypeError) as exc:
        raise KnowledgeError("embedding_value_invalid", "Stored embedding must contain finite numbers") from exc
    return _unit_vectors(np.asarray(vectors, dtype=np.float64), np)


def _rank_vector_scores(ids, similarities, limit, np):
    order = np.lexsort((ids, -similarities))[:limit]
    return [(int(ids[i]), float(similarities[i])) for i in order]


def _source_lines(raw: str, start: int, end: int) -> tuple[int, int]:
    # End offsets are exclusive. A trailing newline belongs to the line it ends.
    last = max(start, end - 1)
    if "\r" not in raw:
        return 1 + raw.count("\n", 0, start), 1 + raw.count("\n", 0, last)
    line_start = line_end = 1
    for match in _LINE_BREAK.finditer(raw):
        if match.end() > last:
            break
        line_end += 1
        line_start += match.end() <= start
    return line_start, line_end


class KnowledgeStore:
    def __init__(self, path: Path, *, embedding_backend: EmbeddingBackend | None = None,
                 reranker: Reranker | None = None, backend_warnings: Sequence[str] = (),
                 embedding_unavailable: bool = False, reranker_unavailable: bool = False):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.embedding_backend, self.reranker = embedding_backend, reranker
        self.backend_warnings = tuple(backend_warnings)
        self.embedding_unavailable = embedding_unavailable
        self.reranker_unavailable = reranker_unavailable
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            statements = [
                "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
                """CREATE TABLE IF NOT EXISTS documents (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL, category TEXT NOT NULL,
                    source TEXT NOT NULL, title TEXT NOT NULL, product TEXT, version TEXT,
                    process TEXT, content_hash TEXT NOT NULL, index_version INTEGER NOT NULL,
                    embedding_identity TEXT, ingested_at REAL NOT NULL)""",
                "CREATE INDEX IF NOT EXISTS documents_scope ON documents(project_id,category,product,version,process)",
                """CREATE TABLE IF NOT EXISTS parents (
                    id TEXT PRIMARY KEY, document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                    content TEXT NOT NULL, char_start INTEGER NOT NULL, char_end INTEGER NOT NULL)""",
                """CREATE TABLE IF NOT EXISTS children (
                    id INTEGER PRIMARY KEY, parent_id TEXT NOT NULL REFERENCES parents(id) ON DELETE CASCADE,
                    content TEXT NOT NULL, char_start INTEGER NOT NULL, char_end INTEGER NOT NULL,
                    content_hash TEXT NOT NULL, embedding_identity TEXT, vector TEXT)""",
                "CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(tokens)",
                """CREATE TABLE IF NOT EXISTS index_generations (
                    project_id TEXT NOT NULL, category TEXT NOT NULL, generation INTEGER NOT NULL,
                    published_generation INTEGER NOT NULL, PRIMARY KEY(project_id,category))""",
            ]
            for statement in statements:
                db.execute(statement)
            metadata = dict(db.execute("SELECT key,value FROM meta"))
            if (metadata.get("schema_version") not in (None, "1", str(SCHEMA_VERSION))
                    or metadata.get("tokenizer_version") not in (None, TOKENIZER_VERSION)
                    or metadata.get("chunker_version") not in (None, LEGACY_CHUNKER_VERSION, CHUNKER_VERSION)):
                raise KnowledgeError("index_migration_required", "Knowledge index version requires migration", 409)
            additions = {
                "documents": {"raw_content": "TEXT", "source_format": "TEXT NOT NULL DEFAULT 'text'",
                              "parser_version": "TEXT NOT NULL DEFAULT 'legacy-text-v1'",
                              "chunker_version": "TEXT NOT NULL DEFAULT '" + LEGACY_CHUNKER_VERSION + "'",
                              "source_metadata": "TEXT NOT NULL DEFAULT '{}'"},
                "parents": {"metadata": "TEXT NOT NULL DEFAULT '{}'"},
                "children": {"metadata": "TEXT NOT NULL DEFAULT '{}'", "retrieval_text": "TEXT"},
            }
            for table, columns in additions.items():
                existing = {row[1] for row in db.execute("PRAGMA table_info(" + table + ")")}
                for name, definition in columns.items():
                    if name not in existing:
                        db.execute("ALTER TABLE " + table + " ADD COLUMN " + name + " " + definition)
            for row in db.execute("SELECT id FROM documents WHERE raw_content IS NULL").fetchall():
                raw = "".join(part[0] for part in db.execute("SELECT content FROM parents WHERE document_id=? ORDER BY char_start", (row[0],)))
                db.execute("UPDATE documents SET raw_content=? WHERE id=?", (raw, row[0]))
            db.execute("UPDATE children SET retrieval_text=content WHERE retrieval_text IS NULL")
            db.execute("INSERT OR IGNORE INTO index_generations SELECT project_id,category,max(index_version),max(index_version) FROM documents GROUP BY project_id,category")
            for key, value in (("schema_version", str(SCHEMA_VERSION)), ("index_version", metadata.get("index_version", "0")),
                               ("chunker_version", CHUNKER_VERSION), ("tokenizer_version", TOKENIZER_VERSION)):
                db.execute("INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _version(db):
        return int(db.execute("SELECT value FROM meta WHERE key='index_version'").fetchone()[0])

    def _invalidate_vectors(self, revision):
        global _vector_cache
        path = self.path.resolve()
        with _vector_cache_lock:
            if _vector_cache and _vector_cache[0][0] == path and _vector_cache[0][1] < revision:
                _vector_cache = None

    def _database_identity(self):
        path = self.path.resolve()
        try:
            main = path.stat()
        except FileNotFoundError:
            return None
        try:
            wal = path.with_name(path.name + "-wal").stat()
        except FileNotFoundError:
            wal = None

        def identity(stat):
            return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size

        # A read connection may create an empty WAL. A header without frames
        # has no data to distinguish from the main database snapshot.
        return path, identity(main), identity(wal) if wal and wal.st_size > 32 else None

    def _vector_snapshot(self, db, revision, identity, database_identity, np):
        global _vector_cache
        with _vector_cache_lock:
            if database_identity is None or database_identity != self._database_identity():
                return None
            path, main, wal = database_identity
            fingerprint = identity.fingerprint
            key = (path, revision, fingerprint, main, wal)
            if _vector_cache and _vector_cache[0] == key:
                return _vector_cache[1:]
            # Release the previous generation before allocating a replacement.
            # In-flight readers can still finish against their own SQLite snapshot.
            _vector_cache = None
            where = "WHERE embedding_identity=? AND vector IS NOT NULL"
            count = db.execute(f"SELECT count(*) FROM children {where}", (fingerprint,)).fetchone()[0]
            if count * (identity.dimensions + 1) * 8 > _VECTOR_CACHE_BYTES:
                return None
            ids = np.empty(count, dtype=np.int64)
            vectors = np.empty((count, identity.dimensions), dtype=np.float64)
            cursor = db.execute(f"SELECT id,vector FROM children {where} ORDER BY id", (fingerprint,))
            start = 0
            while rows := cursor.fetchmany(_VECTOR_BATCH_ROWS):
                stop = start + len(rows)
                ids[start:stop] = [row["id"] for row in rows]
                vectors[start:stop] = _decode_vectors(rows, identity.dimensions, np)
                start = stop
            vectors.flags.writeable = ids.flags.writeable = False
            if database_identity == self._database_identity():
                _vector_cache = (key, ids, vectors)
            return ids, vectors

    def _vector_ranks(self, db, revision, identity, database_identity, query_vector, join, clause, parameters, limit):
        try:
            import numpy as np
        except ImportError as exc:
            raise KnowledgeError("vector_backend_unavailable", "Exact vector search requires NumPy", 503) from exc

        scope = f"{join} WHERE {clause} AND c.embedding_identity=? AND c.vector IS NOT NULL"
        scope_parameters = [*parameters, identity.fingerprint]
        ids = np.fromiter((row[0] for row in db.execute(f"SELECT c.id {scope} ORDER BY c.id", scope_parameters)),
                          dtype=np.int64)
        if not ids.size:
            return []
        query = _unit_vectors(np.asarray([query_vector], dtype=np.float64), np)[0]
        try:
            snapshot = self._vector_snapshot(db, revision, identity, database_identity, np)
        except KnowledgeError:
            # Validate only the selected scope when another project or category
            # contains a corrupt persisted vector.
            snapshot = None
        if snapshot is not None:
            index_ids, vectors = snapshot
            if ids.size == index_ids.size:
                similarities = np.einsum("ij,j->i", vectors, query)
            else:
                positions = np.searchsorted(index_ids, ids)
                if ids.size <= _VECTOR_BATCH_ROWS:
                    similarities = np.einsum("ij,j->i", vectors[positions], query)
                else:
                    similarities = np.einsum("ij,j->i", vectors, query)[positions]
            return _rank_vector_scores(ids, similarities, limit, np)

        # Without a compatible cached snapshot, scan in bounded matrices.
        best = []
        cursor = db.execute(f"SELECT c.id,c.vector {scope}", scope_parameters)
        while rows := cursor.fetchmany(_VECTOR_BATCH_ROWS):
            batch_ids = np.fromiter((row["id"] for row in rows), dtype=np.int64)
            vectors = _decode_vectors(rows, identity.dimensions, np)
            similarities = np.einsum("ij,j->i", vectors, query)
            best.extend(_rank_vector_scores(batch_ids, similarities, limit, np))
            best = sorted(best, key=lambda item: (-item[1], item[0]))[:limit]
        return best

    @staticmethod
    def _publish_generation(db, project_id, category, revision):
        db.execute("UPDATE meta SET value=? WHERE key='index_version'", (str(revision),))
        db.execute("""INSERT INTO index_generations VALUES (?,?,?,?)
                   ON CONFLICT(project_id,category) DO UPDATE SET generation=excluded.generation,
                   published_generation=excluded.published_generation""", (project_id, category, revision, revision))

    @staticmethod
    def _doc_id(request):
        key = [request.project_id, request.source, request.category, request.product, request.version, request.process]
        return hashlib.sha256(json.dumps(key, ensure_ascii=False).encode()).hexdigest()

    def _prepare(self, request: IngestRequest, parsed: DocumentIR | None = None):
        if not _source_allowed(request.source, request.text, request.title, request.category, request.project_id,
                               request.product, request.version, request.process):
            raise _restricted_source()
        try:
            parsed = parsed or parse_document(request.text, format=request.format, source=request.source)
            parents, children = chunk_document(parsed)
        except (ValueError, RuntimeError) as error:
            raise KnowledgeError("document_parse_failed", str(error)) from error
        identity = self.embedding_backend.identity if self.embedding_backend else None
        retrieval_texts = [(" > ".join(child.breadcrumb) + "\n" if child.breadcrumb else "") + child.content for child in children]
        if (any(contains_sensitive_material(text) for text in retrieval_texts)
                or any(contains_sensitive_material(parent.content) for parent in parents)):
            raise _restricted_source()
        vectors = None
        if self.embedding_backend:
            vectors = self.embedding_backend.embed_documents(retrieval_texts)
            if len(vectors) != len(children):
                raise KnowledgeError("embedding_shape_invalid", "Embedding count does not match chunk count")
            vectors = [_validated_vector(vector, identity.dimensions) for vector in vectors]
        return {"request": request, "parsed": parsed, "parents": parents, "children": children,
                "retrieval_texts": retrieval_texts, "vectors": vectors, "identity": identity,
                "identity_json": json.dumps(asdict(identity), sort_keys=True) if identity else None,
                "content_hash": hashlib.sha256(parsed.source_text.encode()).hexdigest(), "document_id": self._doc_id(request)}

    @staticmethod
    def _remove(db, document_id):
        db.execute("DELETE FROM chunks_fts WHERE rowid IN (SELECT c.id FROM children c JOIN parents p ON p.id=c.parent_id WHERE p.document_id=?)", (document_id,))
        db.execute("DELETE FROM documents WHERE id=?", (document_id,))

    def _write(self, db, prepared, revision):
        request, parsed, doc_id = prepared["request"], prepared["parsed"], prepared["document_id"]
        identity, vectors = prepared["identity"], prepared["vectors"]
        self._remove(db, doc_id)
        source_metadata = {"offset_basis": parsed.offset_basis, "blocks": [asdict(block) for block in parsed.blocks],
                           "source_file_hash": prepared.get("source_file_hash")}
        db.execute("""INSERT INTO documents(id,project_id,category,source,title,product,version,process,
                   content_hash,index_version,embedding_identity,ingested_at,raw_content,source_format,
                   parser_version,chunker_version,source_metadata) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                   (doc_id, request.project_id, request.category, request.source, request.title, request.product,
                    request.version, request.process, prepared["content_hash"], revision, prepared["identity_json"], time.time(),
                    parsed.source_text, parsed.format, parsed.parser_version, CHUNKER_VERSION, json.dumps(source_metadata, ensure_ascii=False)))
        for number, parent in enumerate(prepared["parents"]):
            db.execute("INSERT INTO parents(id,document_id,content,char_start,char_end,metadata) VALUES (?,?,?,?,?,?)",
                       (f"{doc_id}:{number}", doc_id, parent.content, parent.start, parent.end, json.dumps(parent.metadata(), ensure_ascii=False)))
        for number, child in enumerate(prepared["children"]):
            cursor = db.execute("""INSERT INTO children(parent_id,content,char_start,char_end,content_hash,
                              embedding_identity,vector,metadata,retrieval_text) VALUES (?,?,?,?,?,?,?,?,?)""",
                                (f"{doc_id}:{child.parent_index}", child.content, child.start, child.end,
                                 hashlib.sha256(child.content.encode()).hexdigest(), identity.fingerprint if identity else None,
                                 json.dumps(vectors[number]) if vectors else None, json.dumps(child.metadata(), ensure_ascii=False),
                                 prepared["retrieval_texts"][number]))
            db.execute("INSERT INTO chunks_fts(rowid,tokens) VALUES (?,?)", (cursor.lastrowid, " ".join(_tokens(prepared["retrieval_texts"][number]))))
        self._publish_generation(db, request.project_id, request.category, revision)

    def _check_embedding_replacement(self, records):
        if ((self.embedding_unavailable or self.embedding_backend is None)
                and any(row["embedding_identity"] is not None for row in records)):
            raise KnowledgeError("vector_backend_unavailable", "Restore the configured embedding backend before replacing a vector-indexed document", 503)

    def _ingest_prepared(self, prepared):
        request, doc_id = prepared["request"], prepared["document_id"]
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
            current_version = current["index_version"] if current else 0
            if request.expected_index_version is not None and current_version != request.expected_index_version:
                raise KnowledgeError("index_write_conflict", "Document changed; read its current revision before replacing it", 409)
            unchanged = (current and current["content_hash"] == prepared["content_hash"] and current["title"] == request.title
                         and current["embedding_identity"] == prepared["identity_json"] and current["source_format"] == prepared["parsed"].format
                         and json.loads(current["source_metadata"]).get("source_file_hash") == prepared.get("source_file_hash")
                         and current["parser_version"] == PARSER_VERSION and current["chunker_version"] == CHUNKER_VERSION)
            revision = current_version if unchanged else self._version(db) + 1
            if not unchanged:
                if current:
                    self._check_embedding_replacement((current,))
                self._write(db, prepared, revision)
        if not unchanged:
            self._invalidate_vectors(revision)
        return {"document_id": doc_id, "index_version": revision, "content_hash": prepared["content_hash"],
                "changed": not bool(unchanged), "parent_count": len(prepared["parents"]), "child_count": len(prepared["children"]),
                "embedding_identity": asdict(prepared["identity"]) if prepared["identity"] else None,
                "source_format": prepared["parsed"].format, "parser_version": PARSER_VERSION, "chunker_version": CHUNKER_VERSION}

    def ingest(self, request: IngestRequest, *, source_file_hash: str | None = None) -> dict:
        if source_file_hash is not None and _valid_source_file_hash(source_file_hash) is None:
            raise KnowledgeError("source_hash_invalid", "Source file hash must be a lowercase SHA-256 digest")
        prepared = self._prepare(request)
        prepared["source_file_hash"] = source_file_hash
        return self._ingest_prepared(prepared)

    def ingest_pdf(self, data: bytes, *, project_id: str, category: str, source: str, **metadata) -> dict:
        try:
            parsed = parse_pdf(data)
        except (ValueError, RuntimeError) as error:
            raise KnowledgeError("document_parse_failed", str(error)) from error
        request = IngestRequest(project_id=project_id, category=category, source=source, text=parsed.source_text, **metadata)
        prepared = self._prepare(request, parsed)
        prepared["source_file_hash"] = hashlib.sha256(data).hexdigest()
        return self._ingest_prepared(prepared)

    def delete(self, project_id: str, document_id: str, *, expected_index_version: int | None = None) -> dict:
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT * FROM documents WHERE id=? AND project_id=?", (document_id, project_id)).fetchone()
            if not current:
                return {"changed": False, "index_version": self._version(db)}
            if expected_index_version is not None and current["index_version"] != expected_index_version:
                raise KnowledgeError("index_write_conflict", "Document changed before deletion", 409)
            revision = self._version(db) + 1
            self._remove(db, document_id)
            self._publish_generation(db, project_id, current["category"], revision)
        self._invalidate_vectors(revision)
        return {"changed": True, "document_id": document_id, "index_version": revision}

    def reindex(self, project_id: str, *, categories: list[str] | None = None) -> dict:
        """Build outside the lock; publish atomically with selected-document CAS."""
        with self._connect() as db:
            db.execute("BEGIN")
            rows = db.execute("SELECT * FROM documents WHERE project_id=? ORDER BY id", (project_id,)).fetchall()
            rows = [row for row in rows if categories is None or row["category"] in categories]
            self._check_embedding_replacement(rows)
            generations = {row["category"]: row["generation"] for row in db.execute("SELECT category,generation FROM index_generations WHERE project_id=?", (project_id,))
                           if categories is None or row["category"] in categories}
        prepared = []
        for row in rows:
            request = IngestRequest(**{key: row[key] for key in ("project_id", "category", "source", "title", "product", "version", "process")},
                                    text=row["raw_content"], format=row["source_format"] if row["source_format"] != "pdf" else "text")
            parsed = None
            if row["source_format"] == "pdf":
                from .document_parser import Block, SourceSpan
                saved = json.loads(row["source_metadata"])
                blocks = tuple(Block(**{**block, "span": SourceSpan(**block["span"]),
                                        "breadcrumb": tuple(block["breadcrumb"]),
                                        "rows": tuple((item[0], SourceSpan(**item[1])) for item in block["rows"])}) for block in saved["blocks"])
                parsed = DocumentIR(row["raw_content"], "pdf", blocks, saved["offset_basis"])
            item = self._prepare(request, parsed)
            item["source_file_hash"] = json.loads(row["source_metadata"]).get("source_file_hash")
            prepared.append(item)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            current_generations = {row["category"]: row["generation"] for row in db.execute("SELECT category,generation FROM index_generations WHERE project_id=?", (project_id,))
                                   if categories is None or row["category"] in categories}
            if current_generations != generations:
                raise KnowledgeError("index_write_conflict", "Selected categories changed during reindex; retry from a new snapshot", 409)
            for row in rows:
                current = db.execute("SELECT index_version FROM documents WHERE id=?", (row["id"],)).fetchone()
                if not current or current[0] != row["index_version"]:
                    raise KnowledgeError("index_write_conflict", "Document changed during reindex; retry from a new snapshot", 409)
            revision = self._version(db) + bool(prepared)
            for item in prepared:
                self._write(db, item, revision)
        if prepared:
            self._invalidate_vectors(revision)
        return {"changed": bool(prepared), "document_count": len(prepared), "index_version": revision,
                "embedding_identity": asdict(self.embedding_backend.identity) if self.embedding_backend else None}

    def categories(self, project_id: str) -> dict:
        with self._connect() as db:
            rows = db.execute("SELECT category,product,version,process,count(*) n FROM documents WHERE project_id=? GROUP BY category,product,version,process ORDER BY category,product,version,process", (project_id,)).fetchall()
            result: dict[str, dict] = {}
            for row in rows:
                item = result.setdefault(row["category"], {"name": row["category"], "project_id": project_id,
                                                           "product_versions": [], "processes": [], "document_count": 0})
                item["document_count"] += row["n"]
                product_version = {"product": row["product"], "version": row["version"]}
                if product_version not in item["product_versions"]:
                    item["product_versions"].append(product_version)
                if row["process"] and row["process"] not in item["processes"]:
                    item["processes"].append(row["process"])
            return {"categories": list(result.values()), "project_id": project_id,
                    "index_version": self._version(db), "default_retrieval_mode": "lexical"}

    def status(self, project_id: str) -> dict:
        with self._connect() as db:
            db.execute("BEGIN")
            count = db.execute("SELECT count(*) FROM documents WHERE project_id=?", (project_id,)).fetchone()[0]
            identities = [json.loads(x[0]) if x[0] else None for x in db.execute("SELECT DISTINCT embedding_identity FROM documents WHERE project_id=?", (project_id,))]
            generations = [dict(row) for row in db.execute("SELECT category,generation,published_generation FROM index_generations WHERE project_id=? ORDER BY category", (project_id,))]
            return {"project_id": project_id, "document_count": count, "schema_version": SCHEMA_VERSION,
                    "index_version": self._version(db), "chunker_version": CHUNKER_VERSION,
                    "parser_version": PARSER_VERSION, "generations": generations,
                    "reranker": asdict(self.reranker.identity) if self.reranker else None,
                    "tokenizer_version": TOKENIZER_VERSION, "retrieval_modes": ["lexical", "hybrid", "both"] if self.embedding_backend else ["lexical", "both"],
                    "stored_embedding_identities": identities, "embedding_identity": asdict(self.embedding_backend.identity) if self.embedding_backend else None}

    def read_source(self, *, project_id: str = "cadence", document_id: str | None = None, source: str | None = None,
                    category: str | None = None, char_start: int, char_end: int,
                    expected_document_hash: str | None = None) -> dict:
        if (document_id is None) == (source is None):
            raise KnowledgeError("source_selector_invalid", "Provide either document_id or source")
        if char_start < 0 or not 0 <= char_end - char_start <= MAX_SOURCE_READ_CHARS:
            raise KnowledgeError("source_span_invalid", f"Use a half-open span of at most {MAX_SOURCE_READ_CHARS} characters")
        selector = "id=?" if document_id is not None else "source=?"
        parameters = [project_id, document_id if document_id is not None else source]
        if category is not None:
            selector += " AND category=?"
            parameters.append(category)
        with self._connect() as db:
            records = db.execute(f"SELECT id,source,category,title,version,project_id,product,process,raw_content,content_hash,source_metadata FROM documents "
                                 f"WHERE project_id=? AND {selector} LIMIT 2", parameters).fetchall()
        if not records:
            raise KnowledgeError("source_not_found", "No matching source in the selected project", 404)
        if len(records) > 1:
            raise KnowledgeError("source_ambiguous", "Source matches multiple documents; supply a document_id or a narrower category", 409)
        record = records[0]
        raw = record["raw_content"]
        if not _stored_source_allowed(record, raw):
            raise _restricted_source()
        document_hash = hashlib.sha256(raw.encode()).hexdigest()
        if document_hash != record["content_hash"] or (expected_document_hash is not None and expected_document_hash != document_hash):
            raise KnowledgeError("document_hash_mismatch", "Stored source does not match its recorded or expected document hash", 409)
        if char_end > len(raw):
            raise KnowledgeError("source_span_invalid", "Source span extends past the stored document")
        metadata = json.loads(record["source_metadata"])
        if any(contains_sensitive_material(block["content"]) for block in metadata.get("blocks", ())):
            raise _restricted_source()
        line_start, line_end = _source_lines(raw, char_start, char_end)
        return {**_source_provenance(record, line_start, line_end),
                "document_id": record["id"], "project_id": project_id, "source": record["source"],
                "content": raw[char_start:char_end], "char_start": char_start, "char_end": char_end,
                "line_start": line_start, "line_end": line_end, "document_hash": document_hash,
                "source_file_hash": _valid_source_file_hash(metadata.get("source_file_hash")), "hash_verified": True,
                "offset_basis": metadata.get("offset_basis", "source_unicode_characters")}

    @staticmethod
    def _screen_candidates(db, rows, sources):
        candidates, excluded = {}, set()
        for row in rows:
            doc_id = row["id"]
            if doc_id in excluded:
                continue
            if doc_id not in sources:
                raw, source_file_hash = db.execute(
                    "SELECT raw_content,json_extract(source_metadata,'$.source_file_hash') "
                    "FROM documents WHERE id=?", (doc_id,)
                ).fetchone()
                if not _stored_source_allowed(row, raw):
                    excluded.add(doc_id)
                    continue
                sources[doc_id] = _valid_source_file_hash(source_file_hash)
            if any(contains_sensitive_material(row[field]) for field in (
                "snippet", "context", "child_metadata", "parent_metadata"
            )):
                excluded.add(doc_id)
                continue
            candidates[row["chunk_id"]] = row
        return candidates, excluded

    @staticmethod
    def _screen_ranking_scope(db, clause, parameters, sources, excluded):
        # A legacy rejection warrants one streaming pass over the scoped
        # sources and their projections, then a single reranking of both legs.
        documents = db.execute(
            "SELECT d.id,d.source,d.title,d.category,d.project_id,d.product,d.version,d.process,d.raw_content,"
            "json_extract(d.source_metadata,'$.source_file_hash') AS source_file_hash "
            f"FROM documents d WHERE {clause}", parameters,
        )
        for row in documents:
            doc_id = row["id"]
            if doc_id in sources or doc_id in excluded:
                continue
            if _stored_source_allowed(row, row["raw_content"]):
                sources[doc_id] = _valid_source_file_hash(row["source_file_hash"])
            else:
                excluded.add(doc_id)

        for projection in (
            "SELECT d.id,p.content,p.metadata FROM parents p JOIN documents d ON d.id=p.document_id",
            "SELECT d.id,c.content,c.metadata FROM children c JOIN parents p ON p.id=c.parent_id "
            "JOIN documents d ON d.id=p.document_id",
        ):
            for doc_id, content, metadata in db.execute(
                f"{projection} WHERE {clause} AND knowledge_source_permitted(d.id)", parameters
            ):
                if doc_id not in excluded and (
                    contains_sensitive_material(content) or contains_sensitive_material(metadata)
                ):
                    excluded.add(doc_id)

    def search(self, request: SearchRequest) -> dict:
        tokens = list(dict.fromkeys(_tokens(request.query)))[:100]
        if not tokens:
            raise KnowledgeError("query_has_no_terms", "Query must contain searchable text")
        where, parameters = ["d.project_id=?"], [request.project_id]
        for name in ("product", "version", "process"):
            value = getattr(request, name)
            if value is not None:
                where.append(f"d.{name}=?")
                parameters.append(value)
        if request.categories is not None:
            where.append("d.category IN (" + ",".join("?" for _ in request.categories) + ")")
            parameters.extend(request.categories)
        clause = " AND ".join(where)
        join = "FROM children c JOIN parents p ON p.id=c.parent_id JOIN documents d ON d.id=p.document_id"
        limit = max(24, request.k * 4)
        warnings = list(self.backend_warnings)
        effective_mode = request.retrieval_mode
        if request.retrieval_mode == "both" and self.embedding_backend is None:
            effective_mode = "lexical"
            warnings.append("Vector backend unavailable; fell back to lexical BM25")
        elif request.retrieval_mode == "hybrid" and self.embedding_backend is None:
            raise KnowledgeError("vector_backend_unavailable", "Only lexical retrieval is configured", 503)
        # Sample before opening the transaction. Cache reuse and publication
        # require this file generation to survive the SQLite snapshot read.
        database_identity = self._database_identity() if effective_mode in ("hybrid", "both") else None
        with self._connect() as db:
            db.execute("BEGIN")  # catalogue, candidates and citations share one index snapshot
            revision = self._version(db)
            if request.categories:
                known = {r[0] for r in db.execute("SELECT DISTINCT category FROM documents WHERE project_id=?", (request.project_id,))}
                missing = sorted(set(request.categories) - known)
                if missing:
                    if not request.allow_missing_categories:
                        raise KnowledgeError("category_not_found", "A category is not present in this project", 404)
                    warnings.append(f"Missing categories ignored: {', '.join(missing)}")
            match = " OR ".join('"' + token.replace('"', '""') + '"' for token in tokens)
            lexical_leg = "lexical" if request.retrieval_mode == "lexical" else "bm25"
            identity = None
            if effective_mode in ("hybrid", "both"):
                identity = self.embedding_backend.identity
                mismatches = db.execute(f"SELECT count(*) {join} WHERE {clause} AND (c.embedding_identity IS NULL OR c.embedding_identity<>? OR c.vector IS NULL)", [*parameters, identity.fingerprint]).fetchone()[0]
                if mismatches and not request.allow_partial_embeddings:
                    raise KnowledgeError("embedding_identity_mismatch", "Reingest the selected documents with the configured embedding identity or explicitly use lexical retrieval", 409)
                try:
                    vector = self.embedding_backend.embed_query(request.query)
                except Exception as error:
                    if request.retrieval_mode == "hybrid":
                        raise KnowledgeError("vector_backend_unavailable", "Configured embedding backend failed", 503) from error
                    identity = None
                    effective_mode = "lexical"
                    warnings.append("Embedding inference unavailable. Search fell back to lexical BM25.")
                else:
                    query_vector = _validated_vector(vector, identity.dimensions)
                    if mismatches:
                        warnings.append(f"Skipped {mismatches} chunk(s) with missing or mismatched embedding identity.")
                    warnings.append("Vector search uses exact cosine scanning; provision a scalable backend before large collections.")
            if request.rerank and self.reranker_unavailable and request.rerank_failure == "error":
                raise KnowledgeError("reranker_failed", "Configured reranker is unavailable", 503)
            rerank = request.rerank and effective_mode == request.retrieval_mode
            if rerank and self.reranker is None:
                order = "lexical BM25" if effective_mode == "lexical" else "fusion"
                warnings.append(f"Reranker disabled or unavailable. Retained {order} order.")
            sources, excluded = {}, set()
            for scope_screened in (False, True):
                candidate_clause = clause + " AND knowledge_source_permitted(d.id)" if excluded else clause
                lexical = db.execute(f"SELECT c.id, bm25(chunks_fts) score {join} JOIN chunks_fts ON chunks_fts.rowid=c.id WHERE chunks_fts MATCH ? AND {candidate_clause} ORDER BY score, c.id LIMIT ?", [match, *parameters, limit]).fetchall()
                scores = {r["id"]: {"lexical_rank": n + 1, "bm25": r["score"], "fusion": 1 / (61 + n), "hybrid_leg": lexical_leg} for n, r in enumerate(lexical)}
                if identity is not None:
                    vector_scores = self._vector_ranks(db, revision, identity, database_identity, query_vector,
                                                      join, candidate_clause, parameters, limit)
                    for n, (chunk_id, score) in enumerate(vector_scores):
                        if chunk_id in scores:
                            hit = scores[chunk_id]
                            hit["hybrid_leg"] = "both"
                        else:
                            hit = scores.setdefault(chunk_id, {"fusion": 0.0, "hybrid_leg": "vector"})
                        hit.update(vector_rank=n + 1, cosine=score)
                        hit["fusion"] += 1 / (61 + n)
                ordered = sorted(scores, key=lambda chunk_id: (-scores[chunk_id]["fusion"], chunk_id))
                if not ordered:
                    candidates = {}
                    break
                # Capture rows and run the policy in the same SQLite snapshot as ranking.
                placeholders = ",".join("?" for _ in ordered)
                rows = db.execute(f"""SELECT c.id chunk_id,c.content snippet,c.char_start child_start,c.char_end child_end,
                    c.content_hash chunk_hash,c.metadata child_metadata,p.metadata parent_metadata,p.id parent_id,
                    p.content context,p.char_start parent_start,p.char_end parent_end,d.id,d.source,d.title,d.project_id,
                    d.category,d.product,d.version,d.process,d.content_hash,d.index_version,d.source_format,
                    d.parser_version,d.chunker_version {join} WHERE c.id IN ({placeholders}) AND {candidate_clause}""",
                    [*ordered, *parameters])
                if scope_screened:
                    candidates = {row["chunk_id"]: row for row in rows}
                    break
                candidates, rejected = self._screen_candidates(db, rows, sources)
                if not rejected:
                    break
                excluded.update(rejected)
                db.create_function("knowledge_source_permitted", 1, lambda doc_id: doc_id not in excluded)
                self._screen_ranking_scope(db, clause, parameters, sources, excluded)
                warnings.append("Excluded results outside the permitted corpus.")
            ordered = [chunk_id for chunk_id in ordered if chunk_id in candidates]
            fusion_ordered = list(ordered)
            reranked = False
            if rerank and self.reranker and ordered:
                documents = [RerankDocument(str(chunk_id), candidates[chunk_id]["snippet"], json.loads(candidates[chunk_id]["child_metadata"])) for chunk_id in ordered]
                try:
                    rerank_scores = validated_scores(self.reranker, request.query, documents)
                    for chunk_id, score in zip(ordered, rerank_scores):
                        scores[chunk_id]["rerank"] = score
                    ordered.sort(key=lambda chunk_id: (-scores[chunk_id]["rerank"], -scores[chunk_id]["fusion"], chunk_id))
                    reranked = True
                except Exception as error:
                    if request.rerank_failure != "fusion":
                        raise KnowledgeError("reranker_failed", "Configured reranker failed; no silent ranking fallback was made", 503) from error
                    warnings.append("Configured reranker failed; explicit rerank_failure=fusion retained fusion order.")
            both_quota_stats = None
            if request.both_quota > 0 and ordered:
                ordered, both_quota_stats = apply_both_quota(ordered, fusion_ordered, scores, request.both_quota)
            hits, seen_parents = [], set()
            current_doc_id = None
            for chunk_id in ordered:
                row = candidates[chunk_id]
                if row["parent_id"] in seen_parents:
                    continue
                seen_parents.add(row["parent_id"])
                if current_doc_id != row["id"]:
                    current_doc_id = row["id"]
                    raw = db.execute("SELECT raw_content FROM documents WHERE id=?", (current_doc_id,)).fetchone()[0]
                source_file_hash = sources[current_doc_id]
                line_start, line_end = _source_lines(raw, row["child_start"], row["child_end"])
                citation = {**json.loads(row["child_metadata"]), **_source_provenance(row, line_start, line_end),
                            "document_id": row["id"], "source": row["source"], "project_id": row["project_id"],
                            "product": row["product"], "process": row["process"], "document_hash": row["content_hash"],
                            "hybrid_leg": scores[chunk_id]["hybrid_leg"],
                            "chunk_hash": row["chunk_hash"], "document_index_version": row["index_version"],
                            "parent_id": row["parent_id"], "char_start": row["child_start"], "char_end": row["child_end"],
                            "line_start": line_start, "line_end": line_end,
                            "parent_char_start": row["parent_start"], "parent_char_end": row["parent_end"],
                            "source_format": row["source_format"], "parser_version": row["parser_version"],
                            "chunker_version": row["chunker_version"],
                            "source_file_hash": source_file_hash, "parent_provenance": json.loads(row["parent_metadata"])}
                hits.append({"snippet": row["snippet"], "context": row["context"], "citation": citation,
                             "score": scores[chunk_id]})
                if len(hits) >= request.k:
                    break
        response = {"status": "ok" if hits else "empty", "hits": hits, "index_version": revision,
                    "candidate_count": len(candidates), "reranked": reranked,
                    "reranker": asdict(self.reranker.identity) if rerank and self.reranker else None,
                    "retrieval_mode": effective_mode, "embedding_identity": asdict(self.embedding_backend.identity) if effective_mode in ("hybrid", "both") and self.embedding_backend else None,
                    "scope": request.model_dump(exclude={"query", "k", "retrieval_mode", "rerank", "rerank_failure", "both_quota", "allow_missing_categories", "allow_partial_embeddings"}),
                    "warnings": warnings}
        if both_quota_stats is not None:
            response["both_quota"] = both_quota_stats
        return response


class _CompatQueryRequest(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)
    query: str = Field(min_length=1, max_length=4000)
    project_id: str = Field(default="cadence", min_length=1, max_length=128)
    product: str | None = Field(default=None, min_length=1, max_length=120)
    version: str | None = Field(default=None, min_length=1, max_length=120)
    process: str | None = Field(default=None, min_length=1, max_length=120)
    categories: list[str] | None = Field(default=None, max_length=100)
    category: str | None = Field(default=None, min_length=1, max_length=160)
    k: int | None = Field(default=None, ge=1, le=100)
    top_k: int | None = Field(default=None, ge=1, le=100)
    num_chunks: int | None = Field(default=None, ge=1, le=100)
    retrieval_mode: Literal["lexical", "hybrid", "both"] = "both"
    rerank: bool = True
    rerank_failure: RerankFailure = "auto"
    both_quota: int = Field(default=0, ge=0, le=100)
    allow_missing_categories: bool = True
    allow_partial_embeddings: bool = True

    def to_search_request(self, *, default_k: int = 6) -> SearchRequest:
        cats = self.categories
        if cats is None and self.category is not None:
            cats = [self.category]
        resolved_k = self.k or self.top_k or self.num_chunks or default_k
        return SearchRequest(
            project_id=self.project_id,
            query=self.query,
            product=self.product,
            version=self.version,
            process=self.process,
            categories=cats,
            k=resolved_k,
            retrieval_mode=self.retrieval_mode,
            rerank=self.rerank,
            rerank_failure=self.rerank_failure,
            both_quota=self.both_quota,
            allow_missing_categories=self.allow_missing_categories,
            allow_partial_embeddings=self.allow_partial_embeddings,
        )


def _format_doc_summary(query: str, result: dict) -> dict:
    return {
        "query": query,
        "status": result["status"],
        "retrieval_mode": result["retrieval_mode"],
        "index_version": result["index_version"],
        "reranked": result["reranked"],
        "documents": [
            {
                "title": hit["citation"].get("title", ""),
                "source": hit["citation"].get("source", ""),
                "category": hit["citation"].get("category", ""),
                "product": hit["citation"].get("product"),
                "version": hit["citation"].get("version"),
                "breadcrumb": hit["citation"].get("breadcrumb", []),
                "snippet": hit["snippet"],
                "citation": hit["citation"],
                "score": hit["score"],
            }
            for hit in result["hits"]
        ],
        "warnings": result["warnings"],
    }


def configure_retrieval_backends(settings):
    """Load optional local models once per settings object. Serving never provisions model files."""
    embedder = getattr(settings, "knowledge_embedding_backend", None)
    reranker = getattr(settings, "reranker", None) or getattr(settings, "knowledge_reranker", None)
    if hasattr(settings, "knowledge_backend_warnings"):
        return embedder, reranker
    embedding_name = getattr(settings, "embedding_backend", None)
    reranker_name = getattr(settings, "reranker_backend", None)
    if embedding_name not in (None, "fastembed"):
        raise ValueError("Unsupported embedding backend")
    if reranker_name not in (None, "heuristic", "fastembed"):
        raise ValueError("Unsupported reranker backend")
    warnings = []

    def cached_model(label, directory, model_name, load):
        cache = Path(settings.data_dir) / directory / model_name.replace("/", "--")
        try:
            if not any(path.is_file() for path in cache.rglob("*.onnx")):
                reason = "local ONNX cache missing"
            else:
                # FastEmbed/ONNX providers raise different exception classes
                # for a missing dependency, tokenizer or invalid model file.
                return load()
        except Exception as exc:
            reason = f"local model load failed ({type(exc).__name__})"
        message = f"{label} unavailable: {reason}."
        logging.getLogger(__name__).warning(message)
        warnings.append(message)
        return None

    local = copy(settings)
    local.embedding_allow_download = local.reranker_allow_download = False
    if embedding_name and embedder is None:
        from .embeddings import FastEmbedBackend
        embedder = cached_model("Embedding", "models", local.embedding_model, lambda: FastEmbedBackend(local))
    if reranker_name and reranker is None:
        if reranker_name == "fastembed":
            reranker = cached_model("Reranker", "rerankers", local.reranker_model, lambda: build_reranker(local))
        else:
            reranker = build_reranker(local)
    settings.knowledge_embedding_backend = embedder
    settings.knowledge_reranker = reranker
    settings.reranker = reranker
    settings.knowledge_backend_warnings = tuple(warnings)
    return embedder, reranker


def _store(settings) -> KnowledgeStore:
    configured = None if hasattr(settings, "knowledge_backend_warnings") else configure_retrieval_backends(settings)
    # Hooks used by offline callers may perform configuration in-place and
    # return None. Treat that as an explicit lexical-only configuration.
    embedder, reranker = configured or (getattr(settings, "knowledge_embedding_backend", None),
                                       getattr(settings, "reranker", None))
    return KnowledgeStore(Path(settings.data_dir) / "knowledge.sqlite3",
                          embedding_backend=embedder, reranker=reranker,
                          backend_warnings=getattr(settings, "knowledge_backend_warnings", ()),
                          embedding_unavailable=embedder is None and getattr(settings, "embedding_backend", None) is not None,
                          reranker_unavailable=reranker is None and getattr(settings, "reranker_backend", None) is not None)


def create_router(settings) -> APIRouter:
    router = APIRouter()
    store = _store(settings)

    def perform(fn, *args):
        try:
            return fn(*args)
        except KnowledgeError as error:
            raise HTTPException(error.status, detail={"code": error.code, "message": str(error)}) from None
        except ValidationError:
            raise HTTPException(422, detail={"code": "knowledge_request_invalid", "message": "Invalid knowledge scope or metadata"}) from None

    @router.post("/api/knowledge/ingest")
    def ingest(request: IngestRequest):
        return perform(store.ingest, request)

    @router.post("/api/knowledge/ingest/pdf")
    async def ingest_pdf(request: Request, project_id: str = Query(min_length=1, max_length=128),
                         category: str = Query(min_length=1, max_length=160), source: str = Query(min_length=1, max_length=2048),
                         product: str | None = None, version: str | None = None, process: str | None = None):
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/pdf":
            raise HTTPException(415, "Send a raw application/pdf request body")
        content = bytearray()
        async for chunk in request.stream():
            content.extend(chunk)
            if len(content) > 50_000_000:
                raise HTTPException(413, "PDF exceeds 50 MB input limit")
        return await run_in_threadpool(perform, lambda: store.ingest_pdf(bytes(content), project_id=project_id,
                                       category=category, source=source, product=product, version=version, process=process))

    @router.post("/api/knowledge/search")
    def search(request: SearchRequest):
        return perform(store.search, request)

    @router.get("/api/knowledge/categories")
    def categories(project_id: str):
        return store.categories(project_id)

    @router.get("/api/knowledge/status")
    def status(project_id: str):
        return store.status(project_id)

    @router.delete("/api/knowledge/documents/{document_id}")
    def delete(document_id: str, project_id: str, expected_index_version: int | None = None):
        return perform(lambda: store.delete(project_id, document_id, expected_index_version=expected_index_version))

    @router.post("/api/knowledge/reindex")
    def reindex(request: ReindexRequest):
        return perform(lambda: store.reindex(request.project_id, categories=request.categories))

    @router.get("/api/aai/v1/retrieval/capabilities")
    def aai_capabilities():
        return {
            "retrieval_modes": ["lexical", "hybrid", "both"] if store.embedding_backend else ["lexical", "both"],
            "default_retrieval_mode": "both" if store.embedding_backend else "lexical",
            "rerank_enabled": store.reranker is not None,
            "reranker": asdict(store.reranker.identity) if store.reranker else None,
            "embedding_enabled": store.embedding_backend is not None,
            "embedding_identity": asdict(store.embedding_backend.identity) if store.embedding_backend else None,
            "warnings": list(store.backend_warnings),
            "supports_both_quota": True,
            "supports_allow_missing_categories": True,
            "supports_allow_partial_embeddings": True,
            "schema_version": SCHEMA_VERSION,
        }

    @router.post("/api/aai/v1/retrieval/query")
    def aai_retrieval_query(request: _CompatQueryRequest):
        def _run():
            result = store.search(request.to_search_request(default_k=6))
            result["query"] = request.query
            return result
        return perform(_run)

    @router.get("/api/copilot/v1/index/loaded_doc_categories")
    def copilot_loaded_doc_categories(project_id: str = "cadence"):
        return store.categories(project_id)

    @router.post("/api/copilot/v1/index/search_doc")
    def copilot_search_doc(request: _CompatQueryRequest):
        def _run():
            result = store.search(request.to_search_request(default_k=5))
            return _format_doc_summary(request.query, result)
        return perform(_run)

    @router.post("/api/copilot/v1/index/retrieve_doc")
    def copilot_retrieve_doc(request: _CompatQueryRequest):
        def _run():
            result = store.search(request.to_search_request(default_k=5))
            result["query"] = request.query
            return result
        return perform(_run)

    return router


def build_tools(settings) -> list[ToolDefinition]:
    """Deprecated split knowledge tools; unified retrieval lives in edastack.kb_engine."""
    return []
