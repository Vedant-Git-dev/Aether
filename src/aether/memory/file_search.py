"""Rank original files across equivalent descriptions, without an age window."""

import asyncio
import logging

from ..origin import OriginKind, current_origin
from ..scope import AccessChanged, current_scope, upload_scope
from .access import revision
from .lexical import tokenize
from .topics import Topic, relevant_vectors
from .uploads import (
    UPLOAD_KINDS,
    file_words,
    media_excerpt,
    scoped_uploads,
    searchable,
    source_message,
    upload_text,
)

log = logging.getLogger(__name__)


async def _semantic(vectors, topics, floor, hits):
    """One bounded batch of queries. Never use an embedding as an access grant."""
    if not vectors or not vectors.enabled:
        return None

    def accept(query, hit):
        if hit.kind not in UPLOAD_KINDS or not relevant_vectors(
            [hit], query, topic=topics[query], floor=floor
        ):
            return
        prior = hits.get(hit.event_id)
        if not prior or hit.score > prior.score:
            hits[hit.event_id] = hit

    try:
        async with asyncio.timeout(10):
            if not hasattr(vectors, "upload_ranker"):
                for query in topics:
                    for hit in await vectors.search(query, limit=32, min_similarity=floor):
                        accept(query, hit)
                return None
            rank = await vectors.upload_ranker(tuple(topics), floor)
    except AccessChanged:
        raise
    except Exception:
        log.warning("Semantic file lookup unavailable, using saved text.")
        return None

    async def score(ids):
        try:
            for query, hit in await rank(ids):
                accept(query, hit)
        except AccessChanged:
            raise
        except Exception:
            log.warning("File embeddings unavailable for this batch, using saved text.")
        return hits.keys()

    return score if rank else None


async def rank_files(rows, queries, events, vectors, floor, links):
    topics = {query: Topic.for_turn(query) for query in queries}
    terms = {q: t.subject or t.terms for q, t in topics.items()}
    focus = set().union(*terms.values())
    evidence = {}
    refs = {}
    if queries and current_scope() and current_origin().kind == OriginKind.OWNER_MESSAGE:
        hits = {}
        with upload_scope():
            rank = await _semantic(vectors, topics, floor, hits)
        uploads = await scoped_uploads(
            events,
            revision(),
            refs=tuple(links),
            question=" ".join(queries),
            semantic_ids=hits,
            rank_chunks=rank,
        )
        for upload in uploads:
            mid = upload.payload.get("media_id")
            if not mid:
                continue
            body = searchable(upload)
            words = file_words(body, focus)
            matched = [
                q
                for q, topic in topics.items()
                if terms[q] and (terms[q] <= words or topic.relevance(body, kind=upload.kind))
            ]
            hit = hits.get(upload.id)
            ref = source_message(upload) or ""
            if not matched and not hit and ref not in links:
                continue
            score = (ref in links, len(matched), len(focus & words), hit.score if hit else 0.0)
            if mid in evidence and score <= evidence[mid][0]:
                continue
            text = upload_text(upload.payload, full=True)
            if hit and upload.kind == "shared_doc" and not focus.intersection(tokenize(text)):
                text = hit.text
            evidence[mid] = (score, media_excerpt(text, focus, 1400))
            refs[mid] = ref

    ranked = []
    for row in rows:
        name = row.filename.lower()
        exact = any(query in name for query in queries)
        words = file_words(name, focus)
        named = any(wanted and wanted <= words for wanted in terms.values())
        score, excerpt = evidence.get(row.media_id, ((False, 0, 0, 0.0), ""))
        if queries and not (exact or named or row.media_id in evidence):
            continue
        ranked.append(((exact, named, score[1], score[0], *score[2:]), row, excerpt))
    ranked.sort(key=lambda item: item[0], reverse=True)
    return ranked, refs
