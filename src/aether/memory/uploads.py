"""Bounded excerpts of encrypted files shared by the owner."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace

from ..scope import (
    UPLOAD_CHANNELS,
    current_scope,
    require_access,
    upload_scope,
    visible_event,
    visible_upload,
)
from .lexical import fold_text, tokenize
from .topics import Topic

UPLOAD_KINDS = frozenset({"shared_doc", "shared_image", "shared_audio", "shared_video"})


def upload_token(cipher, source, kind, meta):
    if source != "telegram" or kind not in UPLOAD_KINDS:
        return None
    if not meta.get("scope") or not meta.get("source_message"):
        return None
    return cipher.blind_token(
        "upload.message", json.dumps([source, meta["scope"], meta["source_message"]])
    )


def _lines(value):
    if isinstance(value, str):
        return [value] if value else []
    if not isinstance(value, list):
        return []
    lines = []
    for item in value:
        if isinstance(item, str):
            lines.append(item)
        elif isinstance(item, dict) and item.get("text"):
            lines.append(
                " ".join(str(item[k]) for k in ("timestamp", "speaker", "text") if k in item)
            )
    return lines


def upload_text(payload, *, full=False):
    """Both structured uploads and plain/legacy WhatsApp perception text."""
    parts = []
    for key in (
        "text",
        "description",
        "people",
        "text_visible",
        "summary",
        "notable",
        "understand_note",
        "transcribe_note",
        "seen_note",
        "speech_status",
        "transcript",
        "text_spoken",
        "last_statements",
    ):
        lines = _lines(payload.get(key))
        if lines and key in ("transcript", "text_spoken"):
            parts.append("Spoken words:")
        if lines and key == "text_visible":
            parts.append("Visible text (not speech):")
        parts.extend(lines)
    if colors := _lines(payload.get("colors")):
        parts.append("Prominent colors (approximate): " + ", ".join(colors))
    text = "\n".join(parts)
    return text if full or len(text) <= 20_000 else text[:14995] + " … " + text[-5000:]


def media_excerpt(text, terms, limit):
    """Retain the description, matching sections and final dialogue together."""
    if len(text) <= limit:
        return text
    tail = limit // 3
    head = _excerpt(text[:-tail], terms, limit - tail - 3, ())
    return head + " … " + text[-tail:]


def source_message(row):
    if not visible_event(row) and visible_upload(row):
        # A foreign message ID must never resolve as a local quote.
        return f"upload:{row.id}"
    return row.meta.get("source_message") or row.payload.get("source_message")


def file_only(row):
    if visible_event(row):
        return row
    # A WhatsApp quote may include the owner's question and chat identifiers.
    payload = {
        k: v
        for k, v in row.payload.items()
        if k not in {"caption", "request_message", "source_message", "chat_ref"}
    }
    return replace(row, payload=payload, meta={**row.meta, "source_message": source_message(row)})


def file_kind(row):
    return row.kind.removeprefix("shared_").replace("doc", "document")


def file_words(text, wanted):
    """Match joined query words only across adjacent heading or filename parts."""
    words = set(tokenize(text))
    if "_" in text:
        words.update(tokenize(text.replace("_", " ")))
    missing = wanted - words
    if missing:
        previous, end = "", 0
        folded = fold_text(text)
        for part in re.finditer(r"[^\W_]+", folded):
            word = part.group()
            if (
                previous
                and previous + word in missing
                and re.fullmatch(r"[\s_-]+", folded[end : part.start()])
            ):
                words.add(previous + word)
            previous, end = word, part.end()
    return words


def searchable(row):
    data = row.payload
    # A WhatsApp quote stores the request itself under caption. It isn't
    # evidence of the file's subject; index the actual file caption instead.
    caption = data.get("file_caption", data.get("caption", ""))
    return " ".join((str(data.get("filename", "")), str(caption), upload_text(data, full=True)))


def _record_lines(text, name):
    """Find whole name components on the same row, including surname-first lists."""
    parts = set(re.findall(r"[^\W_]+", name.casefold()))
    if not parts:
        return []
    return [
        line for line in text.splitlines() if parts <= set(re.findall(r"[^\W_]+", line.casefold()))
    ]


def _prior_selection(text, terms, previous):
    """Identify the last on-file question about rows, not a column correction."""
    if not previous:
        return "", set()
    header, _, body = text.partition("\n")
    row_words = set(tokenize(body or text)) - set(tokenize(header[:100] if body else ""))
    if terms & row_words:
        return "", set()
    for question in reversed(previous):
        matched = set(tokenize(question)) & row_words
        if matched:
            return question[:600], matched
    return "", set()


def _excerpt(text, terms, limit, prior):
    if len(text) <= limit and not prior:
        return text
    # A table can contain matches on many pages. Prefer coverage of distinct
    # terms, keeping a heading and overlapping neighborhoods so a boundary
    # does not cut a name away from the value on its row.
    heading = text.partition("\n")[0][:200] if prior else text[:200]
    width = 480
    windows = {}
    for start in range(0, len(text), width // 2):
        words = set(tokenize(text[start : start + width]))
        interior = set(tokenize(text[start + 60 : start + width - 60]))
        windows[start] = (words, interior)
    wanted = set(terms) - set(tokenize(heading)) if prior else set(terms)
    prior = set(prior)
    starts = []
    used = len(heading)

    # Prefer a match inside the window to one on its cut edge.
    def rank(start):
        words, interior = windows[start]
        return len(wanted & words), len(prior & words), len(interior & (wanted | prior))

    while windows and used + width + 3 <= limit:
        start = max(windows, key=rank)
        found, _ = windows.pop(start)
        if not (wanted | prior) & found:
            break
        wanted -= found
        prior -= found
        starts.append(start)
        used += width + 3
    if not starts:
        return text[:limit]
    end = len(heading)
    parts = [heading]
    for start in sorted(starts):
        if start > end:
            parts.append(" … ")
        parts.append(text[max(end, start) : start + width])
        end = start + width
    return "".join(parts)


@dataclass(frozen=True, repr=False)
class FileContext:
    prompt: str = ""
    refs: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()
    focus: str = ""
    media_ids: frozenset[int] = frozenset()


async def upload_context(store, message, *, prior_refs=(), missing=False):
    selected = await select_uploads(store, message, prior_refs=prior_refs, missing=missing)
    return selected.prompt


async def available_uploads(store, message, *, refs=(), queries=()):
    """One bounded access-checked snapshot for topic matching and excerpt selection."""
    if not message.scope or message.scope != current_scope() or message.reply_file_context:
        return []
    refs = {ref for ref in (*refs, message.reply_to_id) if ref}
    question = " ".join((message.text, *queries))
    return await scoped_uploads(store, message.memory_revision, refs=refs, question=question)


async def scoped_uploads(
    store, memory_revision, *, refs=(), question="", semantic_ids=(), rank_chunks=None
):
    with upload_scope():
        await require_access()
        revisions = (
            await store.upload_revisions(memory_revision)
            if hasattr(store, "upload_revisions")
            else (memory_revision,)
        )
        rows = await store.recent_uploads()
        if refs and current_scope() and current_scope().surface == "telegram":
            # Existing rows without a token remain eligible through the recent path.
            by_id = {row.id: row for row in rows}
            for row in await store.owner_uploads(refs):
                by_id[row.id] = row
            rows = list(by_id.values())
        elif refs and current_scope() and current_scope().surface == "whatsapp":
            # Revalidate the binding in PostgreSQL, including after a cold start.
            rows = [r for r in rows if source_message(r) not in refs]
            rows.extend(await store.whatsapp_uploads(refs))
        if question and current_scope() and hasattr(store, "matching_uploads"):
            by_id = {row.id: row for row in rows}
            for event_id in semantic_ids:
                if event_id not in by_id and (event := await store.get(event_id)):
                    by_id[event_id] = event
            options = {"rank_chunks": rank_chunks} if rank_chunks else {}
            for row in await store.matching_uploads(question, refs, revisions, **options):
                by_id[row.id] = row
            rows = list(by_id.values())
        await require_access()
        visible = [
            file_only(row)
            for row in rows
            if visible_upload(row)
            and row.kind in UPLOAD_KINDS
            and isinstance(row.payload, dict)
            and row.meta.get("memory_revision") in revisions
        ]

        # Old text-only events never had originals. Keep those, but don't
        # resurrect excerpts from a deleted or evicted original via the index.
        ids = {mid for row in visible if type(mid := row.payload.get("media_id")) is int}
        if ids and hasattr(store, "existing_media"):
            existing = await store.existing_media(ids)
            await require_access()
            missing = ids - existing
            visible = [row for row in visible if row.payload.get("media_id") not in missing]
        if hasattr(store, "preview_colors") and set(tokenize(question)) & {
            "red",
            "orange",
            "yellow",
            "green",
            "cyan",
            "blue",
            "purple",
            "pink",
        }:
            # Limit legacy thumbnail reads to recent candidates. These are
            # temporary copies, never additions to the hot index or SQL.
            legacy = [
                row.payload["media_id"]
                for row in visible
                if row.kind == "shared_image"
                and not row.payload.get("colors")
                and type(row.payload.get("media_id")) is int
            ][:8]
            if legacy:
                colors = await store.preview_colors(set(legacy))
                await require_access()
                visible = [
                    replace(row, payload={**row.payload, "colors": colors[row.payload["media_id"]]})
                    if row.kind == "shared_image"
                    and row.payload.get("media_id") in colors
                    and not row.payload.get("colors")
                    else row
                    for row in visible
                ]
        return visible


def visual_match(rows, question):
    """A colour alone cannot select an image or override a named file."""
    topic = Topic.for_turn(question)
    if topic.identifiers or topic.references or (topic.media and "shared_image" not in topic.media):
        return None
    matches = []
    for row in rows:
        name = row.payload.get("filename")
        if name and name.casefold() in question.casefold():
            return None
        if row.kind != "shared_image":
            continue
        colors = topic.subject.intersection(_lines(row.payload.get("colors")))
        if not colors:
            continue
        words = set(tokenize(upload_text(row.payload)))
        if topic.names <= words and (topic.media or (topic.subject - colors) & words):
            matches.append(row)
    return matches[0] if len(matches) == 1 else None


def upload_matches(rows, terms):
    """Expose only the current question's overlapping terms, never file contents."""
    matches = {}
    for row in rows:
        if source := source_message(row):
            matches.setdefault(source, set()).update(terms.intersection(tokenize(searchable(row))))
    return matches


async def select_uploads(store, message, *, prior_refs=(), previous=(), missing=False):
    rows = await available_uploads(store, message, refs=prior_refs)
    return select_excerpts(rows, message, prior_refs=prior_refs, previous=previous, missing=missing)


def select_excerpts(
    rows,
    message,
    *,
    prior_refs=(),
    previous=(),
    missing=False,
    comparison=False,
    queries=(),
    owner="",
):
    topic = Topic.for_turn(message.text)
    alternatives = []
    if not (
        topic.constrained or message.attachments or message.reply_to_id or prior_refs or missing
    ):
        for query in queries:
            words = Topic.for_turn(query).subject
            if words and (len(words) > 1 or any(len(word) >= 4 for word in words)):
                alternatives.append(words)
    terms = topic.terms.union(*alternatives)
    names = {
        term
        for word in message.text.split()
        if word[:1].isupper() or any(ch.isdigit() for ch in word)
        for term in tokenize(word)
        if len(term) >= 4
    }
    names.intersection_update(terms)
    ranked = []
    for row in rows:
        payload = row.payload
        source = source_message(row)
        direct = bool(source and source in (message.message_id, message.reply_to_id))
        active = bool(
            source and (source in prior_refs or payload.get("request_message") in prior_refs)
        )
        if not direct and (
            missing or message.attachments or (not active and (message.reply_to_id or prior_refs))
        ):
            continue
        text = upload_text(payload, full=True)
        if missing and not text and not payload.get("media_id"):
            continue
        name = str(payload.get("filename") or "file")[:255]
        named = bool(
            len(name) > 2
            and ("." in name or name.casefold() == message.text.strip().casefold() or topic.media)
            and re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", message.text, re.I)
        )
        body = searchable(row)
        hits = topic.matches(body)
        kind = file_kind(row)
        # A file type plus a subject is a stronger clue than an isolated noun.
        typed = row.kind in topic.media and bool(topic.subject.intersection(tokenize(body)))
        # Short personal questions can reduce to one label. Require evidence
        # in the contents themselves, never just a filename or prior request.
        content = set(tokenize(text))
        coverage = len(topic.subject & content)
        # Planner phrases are search hints only. Each must match in full
        # inside one piece of authorized evidence, never just a caption.
        alternate = max((len(words) for words in alternatives if words <= content), default=0)
        if not topic.names <= content:
            alternate = 0
        records = _record_lines(text, owner) if owner else []
        # A label may abbreviate its last word. Require both the named row
        # and a substantive field clue. Identity by itself never selects a file.
        labeled = bool(
            records
            and not topic.constrained
            and topic.names <= content
            and len(topic.subject - content) <= 1
            and next((t for t in tokenize(message.text) if t in topic.subject), "") in content
            and any(len(t) >= 5 for t in topic.subject & content)
        )
        if not (
            direct
            or active
            or named
            or alternate
            or labeled
            or topic.relevance(body, kind=row.kind)
        ):
            continue
        single = (
            len(topic.subject) == coverage == 1
            and bool(re.search(r"\b(?:my|our|mine)\b", message.text, re.I))
            and any(len(word) >= 3 for word in topic.subject)
        )
        if not (
            direct
            or active
            or named
            or typed
            or alternate
            or labeled
            or single
            or hits >= 2
            or hits
            and names.intersection(content)
        ):
            continue
        score = (
            direct,
            named and not comparison,
            active,
            typed,
            bool(records),
            max(coverage, alternate),
            coverage,
            hits,
            row.occurred_at,
        )
        focus = ""
        if (
            records
            and kind == "document"
            and len(text.splitlines()) > 2
            and all(
                len(line) <= 600 and re.search(r"[|\t\d]", re.sub(r"^\[[^]]+\]", "", line))
                for line in records
            )
        ):
            # Keep every matching row within the budget. Never silently resolve
            # duplicate names by row order or copy a neighboring person's value.
            headings = [
                line
                for line in text.splitlines()
                if len(line) <= 300
                and terms.intersection(tokenize(line))
                and not any(ch.isdigit() for ch in re.sub(r"^\[[^]]+\]", "", line))
            ]
            excerpt = "\n".join([*headings[:2], *records])[:3200]
        elif kind == "document":
            focus, prior = _prior_selection(text, terms, previous if active else ())
            excerpt = _excerpt(text, terms | set(tokenize(owner)), 3200, prior)
        else:
            excerpt = media_excerpt(text, terms | set(tokenize(owner)), 3200)
        ranked.append(
            (
                score,
                source,
                excerpt,
                {
                    "file": name,
                    **({"confirmed owner name": owner} if owner else {}),
                    **({"multiple matching lines": True} if len(records) > 1 else {}),
                    "type": "File type: " + kind,
                    "format": payload.get("media_type", ""),
                    "coverage": "saved excerpt" if excerpt else "contents unavailable",
                    **({"media id": payload["media_id"]} if payload.get("media_id") else {}),
                    "channel": UPLOAD_CHANNELS.get(row.source, message.surface),
                    **(
                        {"file caption": payload["file_caption"]}
                        if payload.get("file_caption")
                        else {}
                    ),
                    "shared": row.occurred_at.date().isoformat(),
                    **(
                        {"latest row selection": focus}
                        if focus
                        else {"earlier question": str(payload.get("caption") or "")[:600]}
                    ),
                    "excerpt": excerpt or "No readable text available.",
                },
            )
        )
    ranked.sort(key=lambda item: item[0], reverse=True)
    if not ranked:
        return FileContext()
    best = ranked[0][0]
    chosen = [
        item
        for item in ranked
        if item[0][:3] == best[:3]
        and (comparison or not best[3] or item[0][3])
        and (comparison or best[0] or best[1] or best[2] or not best[4] or item[0][4])
    ]
    if comparison or best[0] or best[1] or len(prior_refs) > 2:
        budget = max(600, 16000 // len(chosen))
        for _, _, _, entry in chosen:
            if len(entry["excerpt"]) > budget:
                entry["excerpt"] = media_excerpt(entry["excerpt"], terms, budget)
    else:
        chosen = chosen[:2]
    return FileContext(
        json.dumps([entry for _, _, _, entry in chosen], ensure_ascii=False),
        tuple(dict.fromkeys(source for _, source, _, _ in chosen if source)),
        tuple(entry["excerpt"] for _, _, text, entry in chosen if text),
        chosen[0][3].get("latest row selection", "") if len(chosen) == 1 else "",
        media_ids=frozenset(
            mid
            for _, _, _, entry in chosen
            if type(mid := entry.get("media id")) is int and mid > 0
        ),
    )
