"""Local document IR with provenance, independent of indexes and embedding models.

Offsets address Python Unicode characters in the supplied source, not UTF-8 bytes.
PDF offsets address extracted text and are explicitly labelled; page numbers are
one-based. Parsers never fetch links, execute markup, or send document data away.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import csv
from html import unescape
from html.parser import HTMLParser
import io
from pathlib import Path
import re
from typing import Literal

PARSER_VERSION = "structured-local-v1"
CHUNKER_VERSION = "structured-parent4000-child1000-v2"
DocumentFormat = Literal["auto", "text", "markdown", "html", "csv"]


@dataclass(frozen=True)
class SourceSpan:
    start: int
    end: int
    page: int | None = None


@dataclass(frozen=True)
class Block:
    kind: str
    content: str
    span: SourceSpan
    breadcrumb: tuple[str, ...] = ()
    language: str | None = None
    level: int | None = None
    # Table rows retain individual source offsets, and repeat headers at chunking.
    rows: tuple[tuple[str, SourceSpan], ...] = ()


@dataclass(frozen=True)
class DocumentIR:
    source_text: str
    format: str
    blocks: tuple[Block, ...]
    offset_basis: str = "source_unicode_characters"
    parser_version: str = PARSER_VERSION


@dataclass(frozen=True)
class Chunk:
    content: str
    spans: tuple[SourceSpan, ...]
    breadcrumb: tuple[str, ...] = ()
    kinds: tuple[str, ...] = ()
    language: str | None = None
    parent_index: int | None = None
    offset_basis: str = "source_unicode_characters"

    @property
    def start(self):
        return min(span.start for span in self.spans)

    @property
    def end(self):
        return max(span.end for span in self.spans)

    def metadata(self):
        return {"source_spans": [asdict(span) for span in self.spans],
                "breadcrumb": list(self.breadcrumb), "block_types": list(self.kinds),
                "language": self.language, "offset_basis": self.offset_basis}


def _lines(text):
    position = 0
    for line in text.splitlines(keepends=True):
        yield position, line
        position += len(line)


def spans(text: str, size: int, overlap: int = 0):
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


def _crumb(headings, level, title):
    del headings[level - 1:]
    while len(headings) < level - 1:
        headings.append("")
    headings.append(title)
    return tuple(item for item in headings if item)


def _markdown(text):
    lines = list(_lines(text))
    headings, blocks, i = [], [], 0
    while i < len(lines):
        start, line = lines[i]
        if not line.strip():
            i += 1
            continue
        heading = re.match(r"^ {0,3}(#{1,6})\s+(.+?)\s*#*\s*$", line)
        fence = re.match(r"^ {0,3}(`{3,}|~{3,})([^\n]*)", line)
        if heading:
            level = len(heading[1])
            blocks.append(Block("heading", line.rstrip(), SourceSpan(start, start + len(line)),
                                _crumb(headings, level, heading[2]), level=level))
            i += 1
            continue
        if fence:
            j = i + 1
            while j < len(lines):
                if re.match(r"^ {0,3}" + re.escape(fence[1][0]) + "{" + str(len(fence[1])) + r",}\s*$", lines[j][1]):
                    j += 1
                    break
                j += 1
            end = lines[j - 1][0] + len(lines[j - 1][1])
            language = fence[2].strip().split()[0] if fence[2].strip() else None
            blocks.append(Block("code", text[start:end], SourceSpan(start, end), tuple(x for x in headings if x), language))
            i = j
            continue
        is_table = (i + 1 < len(lines) and "|" in line and
                    re.fullmatch(r"\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)+\|?\s*", lines[i + 1][1]))
        if is_table:
            j = i + 2
            while j < len(lines) and "|" in lines[j][1] and lines[j][1].strip():
                j += 1
            end = lines[j - 1][0] + len(lines[j - 1][1])
            rows = tuple((raw.rstrip(), SourceSpan(pos, pos + len(raw))) for pos, raw in lines[i:j])
            blocks.append(Block("table", text[start:end], SourceSpan(start, end), tuple(x for x in headings if x), rows=rows))
            i = j
            continue
        kind = "list" if re.match(r"^\s*(?:[-*+]\s|\d+[.)]\s)", line) else "paragraph"
        j = i + 1
        while j < len(lines) and lines[j][1].strip():
            candidate = lines[j][1]
            if re.match(r"^ {0,3}(?:#{1,6}\s|`{3,}|~{3,})", candidate):
                break
            if kind == "list" and re.match(r"^\s*(?:[-*+]\s|\d+[.)]\s)", candidate):
                break
            if j + 1 < len(lines) and "|" in candidate and re.match(r"^\s*\|?\s*:?-+", lines[j + 1][1]):
                break
            j += 1
        end = lines[j - 1][0] + len(lines[j - 1][1])
        blocks.append(Block(kind, text[start:end], SourceSpan(start, end), tuple(x for x in headings if x)))
        i = j
    return blocks


def _plain_html(fragment):
    fragment = re.sub(r"<(script|style)\b[^>]*>.*?</\1\s*>|<!--.*?-->", "", fragment, flags=re.I | re.S)
    fragment = re.sub(r"<br\s*/?>", "\n", fragment, flags=re.I)
    return unescape(re.sub(r"<[^>]*>", "", fragment)).strip()


class _HTMLBlocks(HTMLParser):
    containers = {"p", "li", "pre", "table", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote"}

    def __init__(self, text):
        super().__init__(convert_charrefs=False)
        self.text = text
        self.line_offsets = [pos for pos, _ in _lines(text)]
        self.blocks, self.headings = [], []
        self.active = None
        self.skip_depth = 0

    def _source_offset(self):
        line, column = self.getpos()
        return self.line_offsets[line - 1] + column

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.skip_depth += 1
        if self.skip_depth:
            return
        if self.active is None and tag in self.containers:
            self.active = (tag, self._source_offset())

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.skip_depth = max(0, self.skip_depth - 1)
            return
        if self.skip_depth or not self.active or self.active[0] != tag:
            return
        start = self.active[1]
        end_tag = self.text.find(">", self._source_offset())
        end = len(self.text) if end_tag < 0 else end_tag + 1
        raw = self.text[start:end]
        kind, content, language, level, rows = "paragraph", _plain_html(raw), None, None, ()
        if tag.startswith("h") and tag[1:].isdigit():
            kind, level = "heading", int(tag[1:])
            _crumb(self.headings, level, content)
        elif tag == "pre":
            kind = "code"
            match = re.search(r"(?:language|lang)-([\w+-]+)", raw)
            language = match[1] if match else None
            content = "```" + (language or "") + "\n" + _plain_html(raw) + "\n```"
        elif tag == "li":
            kind, content = "list", "- " + content
        elif tag == "table":
            kind = "table"
            collected = []
            for match in re.finditer(r"<tr\b[^>]*>.*?</tr\s*>", raw, re.I | re.S):
                cells = re.findall(r"<t[hd]\b[^>]*>(.*?)</t[hd]\s*>", match[0], re.I | re.S)
                if cells:
                    collected.append(("| " + " | ".join(_plain_html(c).replace("|", "\\|") for c in cells) + " |",
                                      SourceSpan(start + match.start(), start + match.end())))
            if collected:
                separator = "| " + " | ".join("---" for _ in re.findall(r"<t[hd]\b", re.search(r"<tr\b[^>]*>.*?</tr\s*>", raw, re.I | re.S)[0], re.I)) + " |"
                collected.insert(1, (separator, collected[0][1]))
                rows = tuple(collected)
                content = "\n".join(item[0] for item in rows)
        if content.strip():
            self.blocks.append(Block(kind, content, SourceSpan(start, end), tuple(x for x in self.headings if x), language, level, rows))
        self.active = None

    def handle_data(self, data):
        if self.active is None and not self.skip_depth and data.strip():
            start = self._source_offset()
            self.blocks.append(Block("paragraph", data, SourceSpan(start, start + len(data)), tuple(x for x in self.headings if x)))

    def handle_entityref(self, name):
        if self.active is None and not self.skip_depth:
            start = self._source_offset()
            self.blocks.append(Block("paragraph", unescape("&" + name + ";"), SourceSpan(start, start + len(name) + 2), tuple(x for x in self.headings if x)))

    def handle_charref(self, name):
        self.handle_entityref("#" + name)

    def finish(self):
        if self.active:
            tag, start = self.active
            raw = self.text[start:]
            if _plain_html(raw):
                self.blocks.append(Block("paragraph", _plain_html(raw), SourceSpan(start, len(self.text)), tuple(x for x in self.headings if x)))
        return self.blocks


def _csv(text):
    line_offsets = [pos for pos, _ in _lines(text)] + [len(text)]
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    rows, previous_line, columns = [], 0, None
    try:
        for row in reader:
            if row:
                if columns is None:
                    columns = len(row)
                rendered = "| " + " | ".join(cell.replace("|", "\\|").replace("\n", "<br>") for cell in row) + " |"
                rows.append((rendered, SourceSpan(line_offsets[previous_line], line_offsets[reader.line_num])))
            previous_line = reader.line_num
    except csv.Error as exc:
        raise ValueError("Invalid CSV document") from exc
    if not rows:
        return []
    rows.insert(1, ("| " + " | ".join("---" for _ in range(columns)) + " |", rows[0][1]))
    return [Block("table", "\n".join(row[0] for row in rows), SourceSpan(0, len(text)), rows=tuple(rows))]


def parse_document(text: str, *, format: DocumentFormat = "auto", source: str = "") -> DocumentIR:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("Document contains no text")
    if format == "auto":
        suffix = Path(source.split("?", 1)[0]).suffix.lower()
        format = {".md": "markdown", ".markdown": "markdown", ".html": "html", ".htm": "html", ".csv": "csv"}.get(suffix, "text")
    if format == "markdown":
        blocks = _markdown(text)
    elif format == "html":
        parser = _HTMLBlocks(text)
        parser.feed(text)
        parser.close()
        blocks = parser.finish()
    elif format == "csv":
        blocks = _csv(text)
    elif format == "text":
        blocks = [Block("paragraph", text, SourceSpan(0, len(text)))]
    else:
        raise ValueError("Unsupported document format")
    if not blocks:
        raise ValueError("Document contains no indexable content")
    return DocumentIR(text, format, tuple(blocks))


def parse_pdf(data: bytes, *, max_pages: int = 2000, max_characters: int = 2_000_000) -> DocumentIR:
    """Optional pypdf parser. Scans require a separately implemented OCR backend."""
    if len(data) > 50_000_000:
        raise ValueError("PDF exceeds the local parser's 50 MB input limit")
    try:
        from pypdf import PdfReader
        from pypdf.errors import PyPdfError
    except ImportError as exc:
        raise RuntimeError('Install optional RAG dependencies (`pip install -e ".[rag]"`) for PDF parsing') from exc
    try:
        reader = PdfReader(io.BytesIO(data), strict=True)
        if reader.is_encrypted:
            raise ValueError("Encrypted PDF requires a separately authorized decryption step")
        if len(reader.pages) > max_pages:
            raise ValueError("PDF exceeds page limit")
        blocks, parts, offset = [], [], 0
        for page_number, page in enumerate(reader.pages, 1):
            text = (page.extract_text() or "") + "\n"
            if offset + len(text) > max_characters:
                raise ValueError("PDF exceeds extracted text limit")
            parts.append(text)
            if text.strip():
                blocks.append(Block("paragraph", text, SourceSpan(offset, offset + len(text), page_number)))
            offset += len(text)
        if not blocks:
            raise ValueError("PDF contains no extractable text; OCR is not configured")
        return DocumentIR("".join(parts), "pdf", tuple(blocks), "pdf_extracted_unicode_characters")
    except PyPdfError as error:
        raise ValueError("PDF is malformed or unsupported by the configured parser") from error


def _units(block: Block, size: int):
    """Keep table headers and code fences at every child boundary."""
    if block.kind == "table" and block.rows:
        headers, rows = block.rows[:2], block.rows[2:]
        if not rows:
            return [(block.content, (block.span,))]
        result, group, length = [], [], sum(len(x[0]) + 1 for x in headers)
        for row in rows:
            if group and length + len(row[0]) > size:
                selected = (*headers, *group)
                result.append(("\n".join(x[0] for x in selected), tuple(dict.fromkeys(x[1] for x in selected))))
                group, length = [], sum(len(x[0]) + 1 for x in headers)
            group.append(row)
            length += len(row[0]) + 1
        selected = (*headers, *group)
        result.append(("\n".join(x[0] for x in selected), tuple(dict.fromkeys(x[1] for x in selected))))
        return result
    if block.kind == "code" and len(block.content) > size:
        lines = block.content.splitlines(keepends=True)
        fence = re.match(r"^ {0,3}(?:`{3,}|~{3,})", lines[0] if lines else "")
        inner = "".join(lines[1:-1]) if fence and len(lines) > 1 and re.match(r"^ {0,3}(?:`{3,}|~{3,})\s*$", lines[-1]) else "".join(lines[1:]) if fence else block.content
        # For HTML code the source is markup; retain its enclosing source span.
        return [("```" + (block.language or "") + "\n" + part.rstrip() + "\n```", (block.span,))
                for _, _, part in spans(inner, max(1, size - 32))]
    if len(block.content) <= size:
        return [(block.content, (block.span,))]
    exact_source = block.span.end - block.span.start == len(block.content)
    return [(part, (SourceSpan(block.span.start + start, block.span.start + end, block.span.page) if exact_source else block.span,))
            for start, end, part in spans(block.content, size)]


def chunk_document(document: DocumentIR, *, parent_size: int = 4000, child_size: int = 1000) -> tuple[list[Chunk], list[Chunk]]:
    if child_size < 64 or parent_size < child_size:
        raise ValueError("Chunk sizes require 64 <= child_size <= parent_size")
    parents, children = [], []
    if document.format == "text":
        # Preserve existing exact source slices for the plain-text API.
        for start, end, content in spans(document.source_text, parent_size):
            parent_index = len(parents)
            parents.append(Chunk(content, (SourceSpan(start, end),), kinds=("paragraph",)))
            for child_start, child_end, child in spans(content, child_size, min(120, child_size // 4)):
                children.append(Chunk(child, (SourceSpan(start + child_start, start + child_end),), kinds=("paragraph",), parent_index=parent_index))
        return parents, children

    def emit(group):
        if not group:
            return
        parent_index = len(parents)
        parent = Chunk("\n\n".join(item[1] for item in group), tuple(dict.fromkeys(span for item in group for span in item[2])),
                       group[0][0].breadcrumb, tuple(dict.fromkeys(item[0].kind for item in group)), offset_basis=document.offset_basis)
        parents.append(parent)
        for block, content, source_spans, child_units in group:
            for child, child_spans in child_units:
                children.append(Chunk(child, child_spans, block.breadcrumb, (block.kind,), block.language, parent_index, document.offset_basis))

    group, length = [], 0
    for block in document.blocks:
        if block.kind == "heading" and block.level == 1:
            emit(group)
            group, length = [], 0
        child_units = _units(block, child_size)
        # Oversized blocks become bounded child-sized units before grouping;
        # each table unit already contains its header and row source ranges.
        parts = [(block.content, (block.span,), child_units)] if len(block.content) <= parent_size else [
            (content, source_spans, [(content, source_spans)]) for content, source_spans in child_units]
        for content, source_spans, selected_children in parts:
            if group and length + len(content) + 2 > parent_size:
                emit(group)
                group, length = [], 0
            group.append((block, content, source_spans, selected_children))
            length += len(content) + 2
    emit(group)
    return parents, children
