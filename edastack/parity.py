"""Read-only counter audit for docs/PARITY.md.

Every number in PARITY.md that can be derived from the checkout carries a
machine-readable marker such as ``<!-- parity:kb_documents=449 -->``. This
module measures the repository and compares the measurements with those
markers, so documentation drift fails ``--check`` instead of aging silently.

The audit never writes state, never touches the network, and never submits an
EDA job. The knowledge database is opened with a SQLite read-only URI and only
``COUNT(*)`` queries run; vectors are never loaded into memory.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any, Sequence


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DOC_RELATIVE = Path("docs") / "PARITY.md"
DB_RELATIVE = Path(".runtime") / "knowledge.sqlite3"
TOOLS_RELATIVE = Path("reference") / "agentstack-tools.json"

MARKER = re.compile(r"<!--\s*parity:([a-z][a-z0-9_]*)=(\d+)\s*-->")
# Comments that look like a marker (have a numeric value) but do not match MARKER exactly,
# e.g. ``<!-- parity:skills_cadence = 1 -->``. Documentation examples with non-numeric
# placeholders are ignored.
MALFORMED = re.compile(r"<!--\s*parity:[^<]*?=\s*\d+[^<]*?-->")


class ParityError(RuntimeError):
    """A counter cannot be measured or the marker block is malformed."""


def _files(path: Path, pattern: str) -> list[Path]:
    if not path.is_dir():
        raise ParityError(f"missing directory: {path}")
    return sorted(p for p in path.rglob(pattern) if p.is_file())


def _skill_counts(root: Path) -> tuple[int, int]:
    skills = _files(root / "skills", "SKILL.md")
    cadence = sum(1 for p in skills if p.relative_to(root / "skills").parts[0] == "cadence")
    return cadence, len(skills) - cadence


def _rules_counts(root: Path) -> tuple[int, int]:
    project = len([p for p in (root / "rules").glob("*.md") if p.is_file()])
    vendor = len([p for p in (root / "resources" / "cadence" / "source" / "rules").glob("*.txt") if p.is_file()])
    return project, vendor


def _knowledge_counts(db_path: Path) -> tuple[int, int, int, int]:
    if not db_path.is_file():
        raise ParityError(f"knowledge database not built: {db_path}")
    uri = db_path.resolve().as_uri() + "?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:  # pragma: no cover - environment dependent
        raise ParityError(f"cannot open {db_path} read-only: {exc}") from exc
    try:
        connection.execute("PRAGMA query_only = ON")
        try:
            documents = connection.execute("SELECT COUNT(*) FROM documents").fetchone()[0]
            parents = connection.execute("SELECT COUNT(*) FROM parents").fetchone()[0]
            vectors = connection.execute("SELECT COUNT(*) FROM children").fetchone()[0]
            categories = connection.execute("SELECT COUNT(DISTINCT category) FROM documents").fetchone()[0]
        except sqlite3.Error as exc:
            raise ParityError(f"cannot count rows in {db_path}: {exc}") from exc
    finally:
        connection.close()
    return int(categories), int(documents), int(parents), int(vectors)


def _context_counts() -> tuple[int, int]:
    # Reuse the module's own public exposure instead of guessing paths with a regex.
    from . import virtuoso_context

    exposed = virtuoso_context.schema("")["paths"]
    return len(exposed), len(virtuoso_context.PROVIDERS)


def _tool_count(root: Path) -> int:
    path = root / TOOLS_RELATIVE
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ParityError(f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ParityError(f"invalid JSON in {path}: {exc}") from exc
    tools = payload.get("tools") if isinstance(payload, dict) else None
    if not isinstance(tools, list):
        raise ParityError(f"{path} has no top-level 'tools' array")
    return len(tools)


def measure(root: Path | str = PROJECT_ROOT, db_path: Path | str | None = None) -> dict[str, int]:
    """Return every generated counter. Read-only; safe to call from tests."""
    root = Path(root)
    db = Path(db_path) if db_path is not None else root / DB_RELATIVE
    skills_cadence, skills_project = _skill_counts(root)
    rules_project, rules_vendor = _rules_counts(root)
    kb_categories, kb_documents, kb_parents, kb_vectors = _knowledge_counts(db)
    context_keys, context_provider_keys = _context_counts()
    return {
        "skills_cadence": skills_cadence,
        "skills_project": skills_project,
        "skills_total": skills_cadence + skills_project,
        "rules_project": rules_project,
        "rules_vendor": rules_vendor,
        "kb_categories": kb_categories,
        "kb_documents": kb_documents,
        "kb_parents": kb_parents,
        "kb_vectors": kb_vectors,
        "context_keys": context_keys,
        "context_provider_keys": context_provider_keys,
        "native_tools": _tool_count(root),
    }


def read_declared(doc_path: Path | str = PROJECT_ROOT / DOC_RELATIVE) -> dict[str, int]:
    """Parse the ``<!-- parity:key=value -->`` markers declared in PARITY.md."""
    doc_path = Path(doc_path)
    try:
        text = doc_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ParityError(f"cannot read {doc_path}: {exc}") from exc
    declared: dict[str, int] = {}
    duplicates: list[str] = []
    for match in MARKER.finditer(text):
        key, value = match.group(1), int(match.group(2))
        if key in declared:
            duplicates.append(key)
        declared[key] = value
    if duplicates:
        raise ParityError(f"duplicate parity markers in {doc_path}: {', '.join(sorted(set(duplicates)))}")
    broken = [m.group(0) for m in MALFORMED.finditer(text) if not MARKER.fullmatch(m.group(0))]
    if broken:
        raise ParityError(f"malformed parity markers in {doc_path}: {' '.join(broken)}")
    return declared


def compare(measured: dict[str, int], declared: dict[str, int]) -> list[dict[str, Any]]:
    """Return declared-vs-measured differences for every counter."""
    mismatches: list[dict[str, Any]] = []
    for key, value in measured.items():
        if key not in declared:
            mismatches.append({"counter": key, "declared": None, "measured": value})
        elif declared[key] != value:
            mismatches.append({"counter": key, "declared": declared[key], "measured": value})
    for key, value in declared.items():
        if key not in measured:
            mismatches.append({"counter": key, "declared": value, "measured": None})
    return mismatches


def _format_table(measured: dict[str, int], declared: dict[str, int]) -> str:
    width = max(len(key) for key in measured) if measured else 8
    lines = [f"{'counter':<{width}}  {'measured':>9}  {'declared':>9}  status",
             f"{'-' * width}  {'-' * 9}  {'-' * 9}  ------"]
    for key, value in measured.items():
        expected = declared.get(key)
        shown = "-" if expected is None else str(expected)
        status = "ok" if expected == value else ("missing marker" if expected is None else "DRIFT")
        lines.append(f"{key:<{width}}  {value:>9}  {shown:>9}  {status}")
    for key, value in declared.items():
        if key not in measured:
            lines.append(f"{key:<{width}}  {'-':>9}  {value:>9}  unknown marker")
    return "\n".join(lines)


def _format_mismatches(mismatches: list[dict[str, Any]]) -> str:
    width = max(len(item["counter"]) for item in mismatches)
    lines = [f"{'counter':<{width}}  {'declared':>9}  {'measured':>9}  delta",
             f"{'-' * width}  {'-' * 9}  {'-' * 9}  -----"]
    for item in mismatches:
        declared, measured = item["declared"], item["measured"]
        delta = "-" if declared is None or measured is None else f"{measured - declared:+d}"
        lines.append(f"{item['counter']:<{width}}  {str(declared) if declared is not None else 'missing':>9}  "
                     f"{str(measured) if measured is not None else 'unknown':>9}  {delta}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="parity-check",
        description="Read-only counter audit: compare docs/PARITY.md markers with the repository.",
    )
    parser.add_argument("--check", action="store_true",
                        help="Exit non-zero when a declared value differs from the measured value")
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of a table")
    parser.add_argument("--root", type=Path, default=PROJECT_ROOT, help="Project root (default: this checkout)")
    parser.add_argument("--db-path", type=Path, default=None,
                        help="Knowledge database (default: <root>/.runtime/knowledge.sqlite3)")
    parser.add_argument("--doc", type=Path, default=None, help="Parity document (default: <root>/docs/PARITY.md)")
    args = parser.parse_args(argv)

    try:
        measured = measure(args.root, args.db_path)
        declared = read_declared(args.doc or args.root / DOC_RELATIVE)
    except ParityError as exc:
        print(f"parity-check: {exc}", file=sys.stderr)
        return 2
    mismatches = compare(measured, declared)

    if args.json:
        print(json.dumps({
            "counters": measured,
            "declared": declared,
            "mismatches": mismatches,
            "ok": not mismatches,
        }, ensure_ascii=False, indent=2))
    else:
        print(_format_table(measured, declared))
        if mismatches:
            print("\n声明值 vs 实测值 (declared vs measured differences):")
            print(_format_mismatches(mismatches))

    if args.check and mismatches:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
