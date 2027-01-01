"""One isolated decoder and one location-aware evidence selector across all sources."""

import asyncio
import json
import re
import sys
from pathlib import Path

from ..memory.lexical import tokenize


def verify_readers():
    # Missing native bindings are installation failures, not unreadable uploads.
    import av
    import defusedxml
    import openpyxl
    import pypdf
    import pypdfium2
    from PIL import Image

    return (
        av.open,
        defusedxml,
        openpyxl.load_workbook,
        pypdf.PdfReader,
        pypdfium2.PdfDocument,
        Image.open,
    )


async def decode(data, action, **options):
    # -I excludes user site installations; forward installed package paths
    # explicitly, never the working directory or the parent's environment.
    paths = [
        str(Path(__file__).parent),
        *(p for p in sys.path if p and Path(p).name in ("site-packages", "dist-packages")),
    ]
    command = "import sys,json;sys.path[:0]=json.loads(sys.argv[1]);import decoder;decoder.main()"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        command,
        json.dumps(paths),
        env={"OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(20):
            output, _ = await process.communicate(
                json.dumps({"action": action, **options}).encode() + b"\n" + data
            )
        if not process.returncode and output:
            return json.loads(output)
    except TimeoutError:
        pass
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    return {}


async def document_parts(data, mime, name):
    ext = Path(name).suffix.lower()
    if ext != ".csv" and (
        mime.startswith("text/") or (mime == "application/octet-stream" and ext in (".txt", ".md"))
    ):
        return [("", data.decode("utf8", errors="replace").replace("\0", ""))]
    if mime == "application/pdf":
        ext = ".pdf"
    elif not (
        (mime == "application/zip" and ext in (".docx", ".xlsx", ".pptx"))
        or (ext == ".csv" and (mime == "application/octet-stream" or mime.startswith("text/")))
    ):
        return []
    result = await decode(data, "document", mime=mime, ext="input" + ext)
    return [(loc, text) for loc, text in result.get("parts", [])]


def segments(parts, width=1400):
    for label, text in parts:
        if not text.strip():
            continue
        for i in range(0, len(text), width):
            where = label
            if len(text) > width:
                where = f"{label} characters {i + 1}–{min(i + width, len(text))}".strip()
            yield where, text[i : i + width]


def requested_page(question):
    m = re.search(r"\b(page|slide)\s*#?\s*([1-9]\d{0,5})\b", question, re.I)
    return f"{m[1].lower()} {m[2]}" if m else ""


def instant(question):
    m = re.search(r"\b(?:(\d{1,3}):)?(\d{1,3}):([0-5]\d)\b", question)
    if m:
        return int(m[1] or 0) * 3600 + int(m[2]) * 60 + int(m[3])
    minute = re.search(r"\b(\d{1,4})\s*(?:minutes?|mins?)\b", question, re.I)
    m = re.search(r"\b(\d{1,6})\s*(?:seconds?|secs?|s)\b", question, re.I)
    return (int(minute[1]) * 60 if minute else 0) + (int(m[1]) if m else 0) if m or minute else None


def evidence(parts, question, limit=5600):
    """Rank across the entire file before spending a turn's evidence budget."""
    target = requested_page(question)
    if target:
        parts = [
            (label, text)
            for label, text in parts
            if label == target or label.startswith(target + " characters ")
        ]
    pieces = list(segments(parts))
    if not pieces:
        return ""
    terms = set(tokenize(question))
    last = bool(re.search(r"\b(last|final|end|ending|conclusion)\b", question, re.I))
    aggregate = bool(re.search(r"\b(total|sum|average|mean|count)\b", question, re.I))

    overlaps = [terms.intersection(tokenize(label + " " + text)) for label, text in pieces]

    def rank(i):
        label, _ = pieces[i]
        return (
            aggregate and " column " in label,
            len(overlaps[i]),
            i if last else -i,
        )

    # Cover distinct requested terms before filling the budget with repeated
    # headings. This matters for rows on distant pages of the same document.
    order = sorted(range(len(pieces)), key=rank, reverse=True)
    covered = set()
    primary, rest = [], []
    for i in order:
        hits = overlaps[i]
        (primary if hits - covered else rest).append(i)
        covered.update(hits)
    selected = []
    left = limit - 90
    for i in primary + rest:
        label, text = pieces[i]
        line = f"[{label}] {text}" if label else text
        if len(line) + 1 <= left:
            selected.append((i, line))
            left -= len(line) + 1
        else:
            break
        if left < 20:
            break
    result = "\n".join(line for _, line in sorted(selected))
    if len(selected) < len(pieces):
        result += "\n[Selected passages only; not a complete reading.]"
    return result


async def scoped_document(data, mime, name):
    return evidence(await document_parts(data, mime, name), "", 20000)
