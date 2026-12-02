"""Idempotent ingestion for the 18 ViraStack .kb mappings, rules, external docs, and SKILL Finder summaries."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
from dataclasses import asdict, dataclass
import gc
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
from typing import Any, Mapping, Sequence
from urllib.parse import quote, unquote

from .document_parser import CHUNKER_VERSION, PARSER_VERSION, DocumentFormat
from .knowledge import (EmbeddingBackend, IngestRequest, KnowledgeError, KnowledgeStore,
                        _valid_source_file_hash, contains_sensitive_material, is_protected_source_path)
from .settings import Settings


KB_MAPPINGS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("leShortcuts", ("kb/bindkeys/Layout.txt",)),
    ("schShortcuts", ("kb/bindkeys/Schematics.txt", "kb/bindkeys/Symbol.txt", "kb/bindkeys/SchematicAssistant.txt")),
    ("adeShortcuts", ("kb/bindkeys/adexl.txt", "kb/bindkeys/adegxl.txt")),
    ("deBaseShortcuts", ("kb/bindkeys/TextEditor.txt", "kb/bindkeys/SkillIDE.txt", "kb/bindkeys/PcellIDE.txt",
                         "kb/bindkeys/TechfileIDE.txt", "kb/bindkeys/verifier.txt")),
    ("eadGUIShortcuts", ("kb/bindkeys/pexBindKeys.txt", "kb/bindkeys/PDKTools.txt")),
    ("lxShortcuts", ("all_skills_flat_txt/vxl-*.txt",)),
    ("vfpShortcuts", ("all_skills_flat_txt/vfp-*.txt",)),
    ("afpShortcuts", ("all_skills_flat_txt/analog-fastspice-*.txt",)),
    ("sacShortcuts", ("all_skills_flat_txt/sac-*.txt",)),
    ("voltusXFiShortcuts", ("all_skills_flat_txt/voltusxfi-*.txt",)),
    ("sklintFixes", ("kb/sklint_rules/*.txt",)),
    ("measurements", ("kb/measurements/measurements_catalog.txt",)),
    ("waveformMeasurements", ("kb/measurements/waveform_functions.txt",)),
    ("promptsAFB", ("chipstack/prompts/**/*.txt",)),
    ("promptsVvaShortcuts", ("all_skills_flat_txt/vse-*.txt", "all_skills_flat_txt/maestro-*.txt")),
    ("CIW_menu", ("mcp/SKILL_references/chap*.txt",)),
    ("VSE_menu", ("mcp/SKILL_references/*.txt",)),
    ("VLS_menu", ("mcp/SKILL_references/*.txt",)),
)

AIC_DOCS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("aic_engineering", ("docs/CADENCE_PITFALLS.md", "docs/VM_LAYOUT.md", "docs/WORKFLOWS.md", "docs/EDA_RESOURCES.md"), "markdown"),
    ("pdk_index", ("docs/PDK_INDEX.json", "PDK_INDEX.json"), "text"),
)

DEFAULT_FND_ROOT = (
    Path.home()
    / ".cache"
    / "virtuoso_bridge"
    / "skill_finder"
    / (os.environ.get("ANALOG_COPILOT_SSH_ALIAS") or os.environ.get("EDASTACK_SSH_ALIAS") or "default")
)
MAX_DOC_CHARS = 1_900_000
MAX_CORPUS_BYTES = 4 * MAX_DOC_CHARS


@dataclass(frozen=True)
class CorpusSpec:
    category: str
    source: str
    title: str
    path: Path
    product: str | None
    version: str | None
    format: DocumentFormat
    is_fnd: bool = False
    fnd_area: str | None = None
    approved_sha256: str | None = None


def parse_fnd_entries(text: str) -> list[tuple[str, str, str]]:
    """Parse Cadence .fnd S-expression 3-string tuples: ("name" "signature" "description")."""
    entries: list[tuple[str, str, str]] = []
    n = len(text)
    i = 0

    def skip_ws_and_comments(pos: int) -> int:
        while pos < n:
            ch = text[pos]
            if ch in " \t\r\n":
                pos += 1
            elif ch == ";":
                nl = text.find("\n", pos)
                pos = n if nl == -1 else nl + 1
            else:
                break
        return pos

    def read_string(pos: int) -> tuple[str, int] | None:
        if pos >= n or text[pos] != '"':
            return None
        pos += 1
        out: list[str] = []
        while pos < n:
            ch = text[pos]
            if ch == "\\":
                pos += 1
                if pos < n:
                    esc = text[pos]
                    out.append({
                        "n": "\n",
                        "t": "\t",
                        "r": "\r",
                        '"': '"',
                        "\\": "\\",
                    }.get(esc, esc))
                    pos += 1
            elif ch == '"':
                return "".join(out), pos + 1
            else:
                out.append(ch)
                pos += 1
        return "".join(out), n

    while i < n:
        i = skip_ws_and_comments(i)
        if i >= n:
            break
        if text[i] != "(":
            i += 1
            continue
        i += 1
        strings: list[str] = []
        while len(strings) < 3 and i < n:
            i = skip_ws_and_comments(i)
            if i < n and text[i] == '"':
                parsed = read_string(i)
                if parsed is None:
                    break
                s, i = parsed
                strings.append(s)
            elif i < n and text[i] == ")":
                break
            else:
                break
        depth = 1
        while i < n and depth > 0:
            ch = text[i]
            if ch == '"':
                parsed = read_string(i)
                i = parsed[1] if parsed else n
            elif ch == "(":
                depth += 1
                i += 1
            elif ch == ")":
                depth -= 1
                i += 1
            else:
                i += 1
        if len(strings) >= 2 and strings[0].strip():
            name = strings[0].strip()
            sig = strings[1].strip()
            desc = strings[2].strip() if len(strings) > 2 else ""
            entries.append((name, sig, desc))
    return entries


def render_fnd_markdown(area: str, filename: str, text: str) -> str:
    entries = parse_fnd_entries(text)
    if not entries:
        return f"# {area} — {filename}\n\n{text.strip()}\n"
    lines = [f"# SKILL API Reference: {area} ({filename})", "", f"Total functions: {len(entries)}", ""]
    for name, sig, desc in entries:
        lines.append(f"## `{name}`")
        if sig:
            lines.append("```skill")
            lines.append(sig)
            lines.append("```")
        if desc:
            lines.append(desc)
        lines.append("")
    return "\n".join(lines)


def _infer_format(category: str, path: Path) -> DocumentFormat:
    suffix = path.suffix.lower()
    if suffix in (".md", ".markdown"):
        return "markdown"
    if category in ("measurements", "waveformMeasurements", "CIW_menu", "VSE_menu", "VLS_menu",
                    "lxShortcuts", "vfpShortcuts", "sacShortcuts", "voltusXFiShortcuts", "promptsVvaShortcuts"):
        return "markdown"
    return "text"


def _admitted_path(path: Path) -> bool:
    path = path.absolute()
    return (path.anchor == "/" and not is_protected_source_path(path.as_posix())
            and not contains_sensitive_material(unquote(path.as_posix()))
            and not any(ord(char) < 32 for char in path.as_posix())
            and not any(part.is_symlink() for part in (path, *path.parents)))


def _expand_pattern(root: Path, pattern: str) -> list[Path]:
    if not _admitted_path(root) or is_protected_source_path(pattern):
        return []
    return sorted(p for p in root.glob(pattern) if _admitted_path(p) and p.is_file())


def discover_corpus(
    *,
    kb_root: Path | None,
    extra_docs_root: Path | None = None,
    fnd_root: Path | None = None,
    only_categories: set[str] | None = None,
    include_fnd: bool = False,
    approved_kb_files: Mapping[str, str] | None = None,
) -> list[CorpusSpec]:
    specs: list[CorpusSpec] = []
    for category, patterns in (*KB_MAPPINGS, ("virastackRules", ("rules/*.txt",))):
        if kb_root is None or (only_categories is not None and category not in only_categories):
            continue
        seen_paths: set[Path] = set()
        for pattern in patterns:
            for path in _expand_pattern(kb_root, pattern):
                rel = path.relative_to(kb_root).as_posix()
                if path in seen_paths or (approved_kb_files is not None and rel not in approved_kb_files):
                    continue
                seen_paths.add(path)
                product = "chipstack" if category == "promptsAFB" else "virtuoso"
                version = None if category == "promptsAFB" else "IC26.1"
                specs.append(CorpusSpec(
                    category=category,
                    source=f"cadence://kb/{category}/{quote(rel)}",
                    title=f"{category}: {path.name}",
                    path=path,
                    product=product,
                    version=version,
                    format=_infer_format(category, path),
                    approved_sha256=approved_kb_files[rel] if approved_kb_files is not None else None,
                ))

    if extra_docs_root and _admitted_path(extra_docs_root):
        seen_extra: set[tuple[str, Path]] = set()
        for category, rel_paths, fmt in AIC_DOCS:
            if only_categories is not None and category not in only_categories:
                continue
            for rel_path in rel_paths:
                path = extra_docs_root / rel_path
                if _admitted_path(path) and path.is_file():
                    if (category, path) in seen_extra:
                        continue
                    seen_extra.add((category, path))
                    specs.append(CorpusSpec(
                        category=category,
                        source=f"external_docs://{rel_path}",
                        title=path.name,
                        path=path,
                        product="external_docs",
                        version=None,
                        format=fmt,  # type: ignore[arg-type]
                    ))

    if include_fnd and fnd_root and _admitted_path(fnd_root):
        category = "skill_finder"
        if only_categories is None or category in only_categories:
            for path in _expand_pattern(fnd_root, "**/*.fnd"):
                rel = path.relative_to(fnd_root)
                area = rel.parent.as_posix() if rel.parent != Path(".") else "general"
                specs.append(CorpusSpec(
                    category=category,
                    source=f"skill_finder://{quote(area)}/{quote(path.name)}",
                    title=f"SKILL Finder ({area}): {path.stem}",
                    path=path,
                    product="virtuoso",
                    version="IC26.1",
                    format="markdown",
                    is_fnd=True,
                    fnd_area=area,
                ))
    return specs


def _read_corpus_bytes(path: Path) -> bytes:
    path = path.absolute()
    if not _admitted_path(path):
        raise KnowledgeError("source_not_approved", "Corpus path is excluded from ingestion")
    # Walk with no-follow descriptors so discovery and open cannot be separated
    # by substitution of a symlink. Multi-linked files may alias protected inputs.
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        directory = os.open("/", directory_flags)
        stack.callback(os.close, directory)
        for part in path.parts[1:-1]:
            directory = os.open(part, directory_flags, dir_fd=directory)
            stack.callback(os.close, directory)
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise KnowledgeError("source_not_approved", "Corpus source must be a regular, unaliased file")
            if info.st_size > MAX_CORPUS_BYTES:
                raise KnowledgeError("source_too_large", "Corpus source exceeds the read limit")
            data = stream.read(MAX_CORPUS_BYTES + 1)
    if len(data) > MAX_CORPUS_BYTES:
        raise KnowledgeError("source_too_large", "Corpus source exceeds the read limit")
    return data


def _read_spec_text(spec: CorpusSpec) -> tuple[str, str]:
    data = _read_corpus_bytes(spec.path)
    sha256 = hashlib.sha256(data).hexdigest()
    if spec.approved_sha256 is not None and sha256 != spec.approved_sha256:
        raise KnowledgeError("source_hash_unapproved", "Corpus source differs from the registered input")
    if b"\0" in data:
        raise KnowledgeError("source_not_approved", "Corpus source must be plain text")
    raw = data.decode("utf-8", errors="replace")
    if contains_sensitive_material(raw):
        raise KnowledgeError("source_not_approved", "Corpus source contains excluded material")
    if spec.is_fnd and raw.strip():
        text = render_fnd_markdown(spec.fnd_area or "general", spec.path.name, raw)
    else:
        text = raw
    return text[:MAX_DOC_CHARS], sha256


def _load_existing_docs(db_path: Path, project_id: str) -> dict[str, tuple[str, str, str | None, str, str, str | None]]:
    if not db_path.exists():
        return {}
    conn = sqlite3.connect(db_path.absolute().as_uri() + "?mode=ro", uri=True, timeout=10)
    try:
        rows = conn.execute(
            "SELECT id, content_hash, title, embedding_identity, parser_version, chunker_version, "
            "json_extract(source_metadata, '$.source_file_hash') "
            "FROM documents WHERE project_id=?",
            (project_id,),
        ).fetchall()
        return {r[0]: r[1:] for r in rows}
    except sqlite3.OperationalError:
        return {}
    finally:
        conn.close()


def _resolve_embedding_backend(settings: Settings, *, lexical_only: bool) -> EmbeddingBackend | None:
    if lexical_only:
        return None
    injected = getattr(settings, "knowledge_embedding_backend", None)
    if injected is not None:
        return injected
    if getattr(settings, "embedding_backend", None) == "fastembed":
        from .embeddings import FastEmbedBackend
        backend = FastEmbedBackend(settings)
        settings.knowledge_embedding_backend = backend
        return backend
    return None


def ingest_jedai_kb(
    settings: Settings | None = None,
    *,
    project_id: str = "cadence",
    only_categories: Sequence[str] | None = None,
    dry_run: bool = False,
    lexical_only: bool = False,
    include_fnd: bool = False,
    limit_docs: int | None = None,
    db_path: Path | None = None,
    kb_root: Path | None = None,
    extra_docs_root: Path | None = None,
    fnd_root: Path | None = None,
    store: KnowledgeStore | None = None,
) -> dict[str, Any]:
    if settings is None:
        settings = Settings.load()
    target_db = Path(db_path) if db_path is not None else Path(settings.data_dir) / "knowledge.sqlite3"
    resolved_kb_root = Path(kb_root).absolute() if kb_root is not None else None
    resolved_extra_docs_root = Path(extra_docs_root).absolute() if extra_docs_root is not None else None
    resolved_fnd_root = Path(fnd_root) if fnd_root is not None else DEFAULT_FND_ROOT

    cat_filter = {c.strip() for c in only_categories if c and c.strip()} if only_categories else None
    approved_kb_files = None
    if resolved_kb_root is not None and resolved_kb_root.parts[-3:] == ("resources", "cadence", "source"):
        try:
            manifest = json.loads(_read_corpus_bytes(resolved_kb_root.parent / "manifest.json"))
            entries = manifest["files"]
            approved_kb_files = {item["path"]: item["sha256"] for item in entries}
            if len(approved_kb_files) != len(entries) or any(
                not isinstance(path, str) or _valid_source_file_hash(sha256) is None
                for path, sha256 in approved_kb_files.items()
            ):
                raise ValueError("Invalid file approvals")
        except (OSError, KeyError, TypeError, ValueError):
            raise KnowledgeError("corpus_manifest_invalid", "Cannot verify the registered corpus manifest") from None

    if store is not None:
        embedding_backend = None if lexical_only else store.embedding_backend
        if not dry_run and lexical_only and store.embedding_backend is not None:
            store = KnowledgeStore(store.path)
    else:
        embedding_backend = _resolve_embedding_backend(settings, lexical_only=lexical_only)
        if not dry_run:
            store = KnowledgeStore(target_db, embedding_backend=embedding_backend)

    identity = embedding_backend.identity if embedding_backend else None
    identity_json = json.dumps(asdict(identity), sort_keys=True) if identity else None

    specs = discover_corpus(
        kb_root=resolved_kb_root,
        extra_docs_root=resolved_extra_docs_root,
        fnd_root=resolved_fnd_root,
        only_categories=cat_filter,
        include_fnd=include_fnd,
        approved_kb_files=approved_kb_files,
    )
    mapped_categories = {spec.category for spec in specs}
    empty_mappings = [category for category, _ in KB_MAPPINGS
                      if (cat_filter is None or category in cat_filter) and category not in mapped_categories]
    if limit_docs is not None and limit_docs >= 0:
        specs = specs[:limit_docs]

    existing = _load_existing_docs(store.path if store is not None else target_db, project_id)

    stats: dict[str, Any] = {
        "project_id": project_id,
        "db_path": str(store.path if store is not None else target_db),
        "dry_run": dry_run,
        "lexical_only": lexical_only,
        "include_fnd": include_fnd,
        "embedding_identity": asdict(identity) if identity else None,
        "total_discovered": len(specs),
        "ingested": 0,
        "skipped_unchanged": 0,
        "skipped_empty": 0,
        "skipped_empty_sources": [],
        "empty_mappings": empty_mappings,
        "errors": [],
        "categories": {},
    }

    for idx, spec in enumerate(specs, 1):
        cat_stat = stats["categories"].setdefault(
            spec.category,
            {"discovered": 0, "ingested": 0, "skipped_unchanged": 0, "skipped_empty": 0},
        )
        cat_stat["discovered"] += 1
        try:
            text, source_file_hash = _read_spec_text(spec)
            if not text.strip():
                stats["skipped_empty"] += 1
                stats["skipped_empty_sources"].append(spec.source)
                cat_stat["skipped_empty"] += 1
                continue
            req = IngestRequest(
                project_id=project_id,
                category=spec.category,
                source=spec.source,
                text=text,
                product=spec.product,
                version=spec.version,
                title=spec.title,
                format=spec.format,
            )
            doc_id = KnowledgeStore._doc_id(req)
            content_hash = hashlib.sha256(text.encode()).hexdigest()
            prev = existing.get(doc_id)
            if prev is not None:
                prev_hash, prev_title, prev_identity, prev_parser, prev_chunker, prev_source_file_hash = prev
                if (
                    prev_hash == content_hash
                    and prev_title == req.title
                    and prev_identity == identity_json
                    and prev_parser == PARSER_VERSION
                    and prev_chunker == CHUNKER_VERSION
                    and prev_source_file_hash == source_file_hash
                ):
                    stats["skipped_unchanged"] += 1
                    cat_stat["skipped_unchanged"] += 1
                    continue

            if dry_run:
                stats["ingested"] += 1
                cat_stat["ingested"] += 1
            else:
                assert store is not None
                res = store.ingest(req, source_file_hash=source_file_hash)
                if res["changed"]:
                    stats["ingested"] += 1
                    cat_stat["ingested"] += 1
                    existing[doc_id] = (
                        res["content_hash"],
                        req.title,
                        identity_json,
                        res["parser_version"],
                        res["chunker_version"],
                        source_file_hash,
                    )
                else:
                    stats["skipped_unchanged"] += 1
                    cat_stat["skipped_unchanged"] += 1
            if idx % 50 == 0:
                gc.collect()
        except Exception as exc:
            code = exc.code if isinstance(exc, KnowledgeError) else type(exc).__name__
            stats["errors"].append({"source": spec.source, "category": spec.category, "error": code})

    return stats


def _parse_categories_arg(values: list[str] | None) -> list[str] | None:
    if not values:
        return None
    result: list[str] = []
    for item in values:
        for part in item.split(","):
            part = part.strip()
            if part:
                result.append(part)
    return result or None


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ingest-jedai-kb",
        description="Ingest the 18 ViraStack .kb mappings, governance rules, external docs/PDK, and IC26.1 SKILL Finder summaries.",
    )
    parser.add_argument("--project-id", default="cadence", help="Target project_id (default: cadence)")
    parser.add_argument("--dry-run", action="store_true", help="Inspect corpus and report changes without writing SQLite")
    parser.add_argument("--lexical-only", action="store_true", help="Skip embedding computation and ingest lexical BM25 only")
    parser.add_argument("--include-fnd", action="store_true", help="Include locally cached IC26.1 .fnd SKILL API summaries")
    parser.add_argument("--only-categories", nargs="+", help="Restrict ingestion to specific categories (space or comma separated)")
    parser.add_argument("--limit-docs", type=int, default=None, help="Maximum number of documents to process")
    parser.add_argument("--db-path", type=Path, default=None, help="Override SQLite knowledge database path")
    parser.add_argument("--kb-root", type=Path, default=None, help="Opt in to mapped files under an approved Cadence source directory")
    parser.add_argument("--extra-docs-root", type=Path, default=None, help="Opt in to allowlisted documents under an approved external docs directory")
    parser.add_argument("--fnd-root", type=Path, default=None, help="Override .fnd skill_finder cache directory")
    args = parser.parse_args(argv)

    settings = Settings.load()
    stats = ingest_jedai_kb(
        settings,
        project_id=args.project_id,
        only_categories=_parse_categories_arg(args.only_categories),
        dry_run=args.dry_run,
        lexical_only=args.lexical_only,
        include_fnd=args.include_fnd,
        limit_docs=args.limit_docs,
        db_path=args.db_path,
        kb_root=args.kb_root,
        extra_docs_root=args.extra_docs_root,
        fnd_root=args.fnd_root,
    )
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 1 if stats["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
