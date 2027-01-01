"""Shared bounded file readers, usable in the disposable decoder without importing the agent."""

from __future__ import annotations

import csv
import io
import logging
import posixpath
import re
import zipfile
from decimal import Decimal
from pathlib import Path
from xml.etree import ElementTree

from defusedxml import ElementTree as safe_xml
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter
from pypdf import PdfReader

log = logging.getLogger("aether.connectors.attachments")


class _ZipBombSuspected(RuntimeError):
    """A zip-based document (docx/xlsx/pptx) decompressed past one of the
    hard ceilings below, or declared more entries/entity definitions than a
    real office file ever needs. Treated like any other unreadable file —
    logged and degraded to "", never allowed to run away with memory/CPU."""


def extract_doc_text(filename: str, media_type: str, data: bytes) -> str:
    try:
        ext = Path(filename or "").suffix.lower().lstrip(".")
        if ext == "pdf" or "pdf" in (media_type or ""):
            return _pdf_text(data)
        if ext == "docx":
            return _zip_text(data, "word/document.xml", _docx_text)
        if ext == "xlsx":
            return "\n".join(f"{label} {text}" for label, text in workbook(data))
        if ext == "pptx":
            return "\n".join(text for _, text in _pptx_parts(data))
        if ext in ("txt", "csv", "md") or (media_type or "").startswith("text/"):
            return data.decode("utf-8", errors="replace")
        return ""
    except _ZipBombSuspected as exc:
        log.warning("text extraction refused — %s", exc)
        return ""
    except Exception:
        # the filename never rides the log — a file the user sent is
        # sensitive data, and the event's payload already records the name
        log.warning("text extraction failed — continuing", exc_info=True)
        return ""


def extract_doc_parts(filename: str, media_type: str, data: bytes) -> list[tuple[str, str]]:
    """The same text as extract_doc_text, but as `(location, text)` parts a
    document keeps its structure in: one part per pdf page, one per slide.
    This is what makes "what's in slide 3" a question with an answer — and
    what the vector memory indexes, so every chunk knows where it lived.
    Unstructured formats are one whole part; size-splitting happens later on
    paragraph boundaries."""
    try:
        ext = Path(filename or "").suffix.lower().lstrip(".")
        if ext == "pdf" or "pdf" in (media_type or ""):
            reader = PdfReader(io.BytesIO(data))
            return [
                (f"page {i}", page.extract_text() or "") for i, page in enumerate(reader.pages, 1)
            ]
        if ext == "pptx":
            return _pptx_parts(data)
        if ext == "xlsx":
            return workbook(data)
        if ext == "csv":
            text = data.decode("utf-8-sig", errors="replace")
            if "\n" in text.strip():
                return table("CSV", csv.reader(io.StringIO(text)))
        # everything else is one whole part: retrieval is semantic, so
        # plain paragraph-boundary chunking finds the right passage — and
        # only pdf/pptx carry a real location worth citing
        text = extract_doc_text(filename, media_type, data)
        return [("", text)] if text else []
    except Exception:
        log.warning("structured extraction failed — continuing", exc_info=True)
        return []


def _pdf_text(data: bytes) -> str:
    reader = PdfReader(io.BytesIO(data))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


# Hard ceilings for zip-based office documents. A decompression bomb hides a
# huge payload behind a tiny compressed size — the zip's own central
# directory is attacker-controlled and never trusted as the sole guard, so
# every member is read in chunks with a running check against these caps
# rather than pulled fully into memory first and measured afterward.
MAX_ZIP_ENTRIES = 2_000
MAX_ZIP_ENTRY_BYTES = 10 * 1024 * 1024  # one decompressed member
MAX_ZIP_TOTAL_BYTES = 30 * 1024 * 1024  # every member read for one document
_ZIP_READ_CHUNK = 64 * 1024


def _open_bounded_zip(data: bytes) -> zipfile.ZipFile:
    zf = zipfile.ZipFile(io.BytesIO(data))
    if len(zf.infolist()) > MAX_ZIP_ENTRIES:
        raise _ZipBombSuspected(f"{len(zf.infolist())} archive entries exceeds the cap")
    return zf


def _read_bounded(zf: zipfile.ZipFile, name: str, total_read: list[int]) -> bytes:
    """One member's bytes, decompressed in chunks so an oversized member is
    caught well before a single `.read()` call would buffer the whole
    thing. `total_read` is a one-item list shared across every member read
    for the same document, so the combined decompressed size of a
    many-small-members bomb is capped too, not just any single member."""
    info = zf.getinfo(name)
    # the declared size is a hint, not a guarantee (it can under-report
    # what actually decompresses) — it only lets an honest giant fail fast
    if info.file_size > MAX_ZIP_ENTRY_BYTES:
        raise _ZipBombSuspected(f"{name} declares {info.file_size} bytes, over the per-entry cap")
    out = bytearray()
    with zf.open(name) as member:
        while chunk := member.read(_ZIP_READ_CHUNK):
            out += chunk
            total_read[0] += len(chunk)
            if len(out) > MAX_ZIP_ENTRY_BYTES:
                raise _ZipBombSuspected(f"{name} decompressed past the per-entry cap")
            if total_read[0] > MAX_ZIP_TOTAL_BYTES:
                raise _ZipBombSuspected("document decompressed past the total cap")
    return bytes(out)


def _reject_doctype(xml: bytes) -> None:
    """Office XML parts never legitimately declare a DOCTYPE or custom
    entities — stdlib expat expands entities by default, which turns a few
    bytes of declarations into an unbounded parse (the "billion laughs"
    shape). A DOCTYPE must precede the root element in well-formed XML, so
    a check of the first few KB is enough to catch one; this is used
    instead of reaching into ElementTree's internals, which no longer
    expose expat's own handlers in current Python (the C accelerator
    doesn't carry them)."""
    if b"<!DOCTYPE" in xml[:4096] or b"<!ENTITY" in xml[:4096]:
        raise _ZipBombSuspected("XML DOCTYPE/entity declarations are not allowed")


def _parse_xml(xml: bytes) -> ElementTree.Element:
    if len(xml) > MAX_ZIP_ENTRY_BYTES:  # belt-and-braces; callers already cap this
        raise _ZipBombSuspected("XML member too large to parse")
    _reject_doctype(xml)
    return safe_xml.fromstring(xml, forbid_dtd=True)


def _zip_text(data: bytes, member: str, to_text) -> str:
    with _open_bounded_zip(data) as zf:
        return to_text(_read_bounded(zf, member, [0]))


_WORD_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_DRAWING_NS = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_SHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"


def _docx_text(xml: bytes) -> str:
    root = _parse_xml(xml)
    lines = []
    for para in root.iter(f"{_WORD_NS}p"):
        line = "".join(t.text or "" for t in para.iter(f"{_WORD_NS}t")).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def _xlsx_text(data: bytes) -> str:
    """Shared strings plus the literal cell values — a memory aid for
    "what did that sheet say", not a spreadsheet engine."""
    with _open_bounded_zip(data) as zf:
        total_read = [0]
        parts: list[str] = []
        if "xl/sharedStrings.xml" in zf.namelist():
            root = _parse_xml(_read_bounded(zf, "xl/sharedStrings.xml", total_read))
            for si in root.iter(f"{_SHEET_NS}si"):
                text = "".join(t.text or "" for t in si.iter(f"{_SHEET_NS}t")).strip()
                if text:
                    parts.append(text)
        for name in sorted(zf.namelist()):
            if name.startswith("xl/worksheets/") and name.endswith(".xml"):
                root = _parse_xml(_read_bounded(zf, name, total_read))
                for value in root.iter(f"{_SHEET_NS}v"):
                    if value.text and value.text.strip():
                        parts.append(value.text.strip())
        return "\n".join(parts)


def _pptx_parts(data):
    # PowerPoint stores presentation order separately from slide filenames.
    with _open_bounded_zip(data) as zf:
        total = [0]

        def read(name):
            return _parse_xml(_read_bounded(zf, name, total))

        if "ppt/presentation.xml" in zf.namelist():
            rels = read("ppt/_rels/presentation.xml.rels")
            targets = {
                rel.get("Id"): posixpath.normpath(
                    posixpath.join("ppt", rel.get("Target", ""))
                ).lstrip("/")
                for rel in rels
                if rel.get("TargetMode") != "External"
            }
            names = []
            for slide in read("ppt/presentation.xml").findall(".//{*}sldId"):
                rid = slide.get(
                    "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
                )
                names.append((len(names) + 1, targets[rid]))
        else:
            names = sorted(
                (int(match[1]), name)
                for name in zf.namelist()
                if (match := re.fullmatch(r"ppt/slides/slide(\d+)\.xml", name))
            )
        return [
            (
                f"slide {number}",
                " ".join(t.text or "" for t in read(name).iter(f"{_DRAWING_NS}t")).strip(),
            )
            for number, name in names
        ]


def table(sheet, rows):
    """Keep addresses, headers, and literal formulas. Never evaluate workbook code."""
    parts = []
    headers = {}
    totals = {}
    for row, values in enumerate(rows, 1):
        line = []
        for i, value in enumerate(values, 1):
            if value is None or value == "":
                continue
            col = get_column_letter(i)
            text = str(value)
            if (
                row == 1
                and isinstance(value, str)
                and not re.fullmatch(r"[+-]?\d+(?:\.\d+)?", text)
            ):
                headers[col] = text[:100]
            label = f" ({headers[col]})" if row > 1 and col in headers else ""
            line.append(f"{col}{row}{label}: {text}")
            if re.fullmatch(r"[+-]?\d{1,18}(?:\.\d{1,8})?", text.strip()):
                count, total = totals.get(col, (0, Decimal(0)))
                totals[col] = (count + 1, total + Decimal(text))
        if line:
            parts.append((f"{sheet} row {row}", " | ".join(line)))
    for col, (count, total) in totals.items():
        if count > 1:
            parts.append(
                (
                    f"{sheet} column {col} {headers.get(col, '')}",
                    "Numeric cells only (including any subtotals; formulas excluded): "
                    + f"count {count}, sum {total}, average {total / count}",
                )
            )
    return parts


def workbook(data):
    with _open_bounded_zip(data) as zf:
        if "xl/workbook.xml" not in zf.namelist():
            # A fragment may have text but no workbook or row coordinates.
            return [("Unstructured values", _xlsx_text(data))]
        total = [0]
        for name in zf.namelist():
            member = _read_bounded(zf, name, total)
            if name.endswith((".xml", ".rels")):
                _reject_doctype(member)
    book = load_workbook(io.BytesIO(data), read_only=True, keep_links=False)
    try:
        result = []
        for sheet in book.worksheets:
            sheet.reset_dimensions()
            result.extend(table(sheet.title, sheet.values))
        return result
    finally:
        book.close()
