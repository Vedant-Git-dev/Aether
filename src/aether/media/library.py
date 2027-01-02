"""Persistent, local-only indexing. Never copy a chat description to another source."""

import asyncio
import logging
from dataclasses import replace

from ..memory import storage
from ..memory.lexical import tokenize
from ..memory.uploads import UPLOAD_KINDS, file_words, searchable, source_message
from ..scope import visible_upload
from .pieces import read_bytes
from .reader import decode, document_parts, evidence, segments

log = logging.getLogger(__name__)


async def analyze(data, meta):
    mime = meta["media_type"]
    if mime.startswith("image/"):
        return await decode(data, "picture"), []
    if mime.startswith(("video/", "audio/")):
        report = await decode(data, "overview", mime=mime)
        return report, [
            (f"{time:.2f} seconds", "Sampled video frame") for time in report.get("times", [])
        ]
    parts = await document_parts(data, mime, meta["filename"])
    return ({"sections": len(parts)} if parts else {}), list(segments(parts))


def postings(parts):
    # Only the encrypted result is stored. A missing or overly large index
    # must never make an otherwise readable passage disappear.
    by_term = {}
    count = 0
    for i, (where, text) in enumerate(parts):
        for term in set(tokenize(where + " " + text)):
            count += 1
            if count > 180000:
                return None
            by_term.setdefault(term, []).append(i)
    return by_term


async def link_old_sources(events, budget):
    """Backfill references for pre-library owner uploads without changing sealed events."""
    before = 2**63 - 1
    while budget.can_spend(queries=2):
        rows = await storage.unlinked_media_events(
            events._pool,
            before,
            [events._cipher.blind_token("source", src) for src in ("telegram", "whatsapp_upload")],
        )
        if not rows:
            return
        before = rows[-1]["id"]
        pairs = []
        for row in rows:
            event = events._to_event(row)
            if event.kind in UPLOAD_KINDS and type(mid := event.payload.get("media_id")) is int:
                pairs.append((event.id, mid))
        if pairs:
            async with events._pool.acquire() as conn:
                await storage.link_media_events(conn, pairs)
        await asyncio.sleep(0.05)


async def index_next(store, access, budget):
    pool, cipher = store._pool, store._cipher
    if not budget.can_spend(queries=5):
        return False
    pending = await storage.pending_media(pool)
    if not pending or not budget.can_spend(bytes_estimate=pending["size"]):
        return False
    rev, prefs = await access.read()
    if prefs.restricted:
        return False
    mid = pending["media_id"]
    lease = await storage.claim_media_job(pool, mid)
    if not lease:
        return True
    row = await storage.media_job_input(pool, mid)
    if not row:
        return True
    meta = store._meta(row, mid)
    report, parts = {}, []
    # Imported history and contacts require live source-specific checks;
    # they are handled only by the authorized on-demand reader.
    excluded = not meta or meta.get("origin") in ("whatsapp", "contact_upload")
    if not excluded:
        try:
            report, parts = await analyze(await read_bytes(pool, cipher, mid, row), meta)
        except Exception:
            log.warning("Could not prepare a stored file for search.")
    lookup = await asyncio.to_thread(postings, parts) if parts else None
    if (rev, prefs) != await access.read():
        return False
    async with pool.acquire() as conn, conn.transaction():
        attempts = await storage.lock_media_job(conn, mid, lease)
        if not attempts:
            return True
        if not report and not excluded and attempts < 3:
            await storage.retry_media_job(conn, mid)
            return True
        await storage.delete_media_passages(conn, mid)
        if parts:
            await storage.write_media_passages(
                conn,
                (
                    (mid, i, cipher.encrypt_json(part, f"media_segments:{mid}:{i}"))
                    for i, part in enumerate(parts)
                ),
            )
        await storage.finish_media_job(
            conn,
            mid,
            cipher.encrypt_json(report, f"media_jobs:{mid}"),
            cipher.encrypt_json(lookup, f"media_jobs:search:{mid}") if lookup else None,
        )
    return True


async def maintain(store, events, budget):
    linked = False
    while True:
        try:
            if not linked and not (await events.access.read())[1].restricted:
                await link_old_sources(events, budget)
                linked = True
            more = await index_next(store, events.access, budget)
        except Exception:
            log.warning("File processing paused; will retry.")
            more = False
        await asyncio.sleep(0.2 if more else 30)


async def file_parts(pool, cipher, mid, query="", lookup=None):
    terms = set(tokenize(query))
    wanted = None
    if lookup and terms:
        index = cipher.decrypt_json(lookup, f"media_jobs:search:{mid}")
        wanted = sorted({n for word in terms for n in index.get(word, [])})
    rows = await storage.read_media_passages(pool, mid, wanted or None)
    return [
        cipher.decrypt_json(row["body_enc"], f"media_segments:{mid}:{row['ordinal']}")
        for row in rows
    ]


async def archive(events, question, refs, revisions, *, rank_chunks=None):
    """Scope and revision first. Enrich ephemeral copies only, never the hot event cache."""
    pool, cipher = events._pool, events._cipher
    before = 2**63 - 1
    result = []
    terms = set(tokenize(question))
    if not terms and not refs:
        return []
    # Old indexes contain individual words. Only expand a compound when
    # both parts occur in the index; verify adjacency against actual text.
    splits = [
        (word[:i], word[i:])
        for word in terms
        if word.isalpha() and len(word) <= 64
        for i in range(2, len(word) - 1)
    ]
    while True:
        rows = await storage.upload_archive_batch(pool, before)
        if not rows:
            break
        before = rows[-1]["id"]
        batch = []
        for row in rows:
            event = events._to_event(row)
            if (
                event.kind not in UPLOAD_KINDS
                or not visible_upload(event)
                or event.meta.get("memory_revision") not in revisions
            ):
                continue
            mid = row["media_id"] if row["media_id"] == event.payload.get("media_id") else None
            batch.append((event, mid if event.kind == "shared_doc" else None))
        # Score only live, permitted uploads. The resident vector cache may no
        # longer contain any of these chunks. Do not confuse a hit with a quote.
        semantic = (
            await rank_chunks([event.id for event, _ in batch]) if rank_chunks and batch else set()
        )
        ids = {mid for _, mid in batch if mid}
        indexes = (
            {
                row["media_id"]: row["search_enc"]
                for row in await storage.media_indexes(pool, list(ids))
            }
            if ids
            else {}
        )
        for event, mid in batch:
            direct = source_message(event) in refs
            hit = direct or bool(terms & file_words(searchable(event), terms))
            passage_query = question
            lookup = indexes.get(mid)
            if lookup and not hit:
                index = cipher.decrypt_json(lookup, f"media_jobs:search:{mid}")
                variants = {
                    part for pair in splits if all(word in index for word in pair) for part in pair
                }
                variants.update(f"{a}_{b}" for a, b in splits if f"{a}_{b}" in index)
                if variants:
                    passage_query += " " + " ".join(sorted(variants))
                hit = bool(variants) or not terms.isdisjoint(index)
            if mid in indexes and (hit or not lookup):
                parts = await file_parts(pool, cipher, mid, passage_query, lookup)
                if parts and (text := evidence(parts, passage_query, 10000)):
                    event = replace(event, payload={**event.payload, "text": text})
                    hit = hit or bool(terms & file_words(text, terms))
            if hit or event.id in semantic:
                result.append(event)
    return result


async def catalogue(store, question="", kind="", similar=None, offset=0):
    """Panel only: apply the same visibility predicate as original downloads."""
    rows = await storage.panel_files(store._pool)
    visible = {}
    for row in rows:
        mid = row["id"]
        meta = store._meta(row, mid)
        if (
            not meta
            or meta.get("origin") in ("whatsapp", "contact_upload")
            or not store._visible(meta, panel=True)
        ):
            continue
        report = (
            store._cipher.decrypt_json(row["report_enc"], f"media_jobs:{mid}")
            if row["report_enc"]
            else {}
        )
        visible[mid] = (row, meta, report)
    fingerprint = visible[similar][2].get("fingerprint") if similar in visible else None
    if similar is not None and fingerprint is None:
        return []
    result = []
    terms = set(tokenize(question))
    for mid, (row, meta, report) in visible.items():
        group = meta["media_type"].partition("/")[0]
        if group not in ("image", "audio", "video"):
            group = "document"
        if kind and kind != group:
            continue
        if fingerprint is not None and (
            mid == similar
            or "fingerprint" not in report
            or (fingerprint ^ report["fingerprint"]).bit_count() > 12
        ):
            continue
        title = meta["filename"] or "Untitled file"
        if question and row["search_enc"] and question.casefold() not in title.casefold():
            index = store._cipher.decrypt_json(row["search_enc"], f"media_jobs:search:{mid}")
            if not terms.difference(tokenize(title)).issubset(index):
                continue
        passages = (
            await file_parts(store._pool, store._cipher, mid, question, row["search_enc"])
            if group == "document"
            else []
        )
        text = evidence(passages, question, 1700)
        if (
            question
            and question.casefold() not in title.casefold()
            and not (terms and terms.issubset(tokenize(title + " " + text)))
        ):
            continue
        if offset:
            offset -= 1
            continue
        result.append(
            {
                "id": mid,
                "title": title,
                "kind": group,
                "created": row["created_at"].isoformat(),
                "size": row["size"],
                "origin": meta["origin"],
                "plain": text,
                "pinned": row["pinned"],
                "working": bool(row["ready_at"]),
                "prepared": bool(report),
                "preview": report.get("image"),
                "comparable": "fingerprint" in report,
                "duration": report.get("duration"),
                "parents": [
                    visible[i][1]["filename"] for i in meta.get("parents", []) if i in visible
                ],
            }
        )
        if len(result) == 25:
            break
    return result
