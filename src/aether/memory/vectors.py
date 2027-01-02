"""Vector memory: every event's meaningful text as embedded, sourced chunks.

One retrieval system for everything the agent remembers — chat messages,
shared documents (per page/slide), image descriptions, poll results. Each
chunk keeps the identity of what it came from (event, source, kind,
filename, page/slide), so results from different documents never merge and
every answer can say where it came from.

Indexing rides the single ingest choke point (EventStore) plus a rich
doc path from the attachment processor, which has the *full* extracted
text — the event payload keeps only a 20k-char preview, but the chunks
cover the whole document. `backfill` picks up events that predate the
feature (or lost a race with a rate limit), a batch per tick.

Cosine similarity runs in Python over decrypted vectors — embeddings are
content-derived (inversion can reconstruct approximate text from them),
so they are encrypted like everything else and the ranking can no longer
happen in SQL. Chunk counts are personal-agent scale (thousands), so
scanning them in memory costs milliseconds, and only the top-k get their
text decrypted. No pgvector, no numpy, no new service.

Every public method is failure-tolerant: retrieval must never kill a
tick, and a missing embedder turns the whole layer into a quiet no-op
(memory search then reports the failure plainly).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import asyncpg
import numpy as np

from ..llm.embeddings import Embedder, pack_vector, unpack_vector
from ..scope import (
    chunk_scope,
    in_model_context,
    owner_source,
    require_access,
    scope_key,
    visible_chunk,
)
from .access import at_revision
from .budget import DailyBudget
from .crypto import Cipher
from .mail import MAIL_KIND, parse_addresses, strip_quoted
from .storage import guard_write, upload_vectors

log = logging.getLogger("aether.memory.vectors")

# the event kinds with a rich indexing path of their own — the attachment
# processor indexes the full document text, so the generic event hook must
# not double-chunk the payload preview
_RICH_INDEX_KINDS = frozenset({"shared_doc"})

# what one backfill batch may read and write, roughly: 50 event payloads plus
# their chunk rows. Only the optional-work budget consumes this estimate.
_BACKFILL_ESTIMATE_BYTES = 256 * 1024

# A chunk is the unit retrieval reasons over, so its size is a retrieval
# choice: about 250-400 tokens with 15% overlap, which keeps a
# citation tight enough to point at and wide enough to be worth reading.
CHUNK_CHARS = 1_400
CHUNK_OVERLAP = 210


@dataclass(frozen=True)
class MemoryHit:
    """One retrieved chunk, with everything needed to cite it."""

    event_id: int
    chunk_id: int
    source: str
    kind: str
    filename: str
    location: str
    text: str
    score: float
    occurred_at: datetime


def split_text(text: str, max_chars: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Long text -> overlapping chunks on paragraph/line boundaries, so a
    sentence never straddles two chunks mid-word. Falls back to hard
    windows only when a single paragraph itself exceeds the budget."""
    text = text.strip()
    if not text or len(text) <= max_chars:
        return [text] if text else []
    out: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + max_chars, len(text))
        if end < len(text):
            # prefer a break at the last paragraph/line/space before the cap
            for sep in ("\n\n", "\n", " "):
                cut = text.rfind(sep, start + max_chars // 2, end)
                if cut != -1:
                    end = cut
                    break
        out.append(text[start:end].strip())
        if end >= len(text):
            break
        start = max(end - overlap, start + 1)
    return [c for c in out if c]


def chunk_header(*, name: str = "", location: str = "", sender: str = "", when: Any = None) -> str:
    """The context line a chunk carries into the index.

    A chunk retrieved on its own has to say what it is: which document or
    message, which page, who it came from and when. Without it a page of a
    slide deck retrieves as anonymous text, and the model cannot cite it.
    """
    stamp = _stamp(when)
    bits = [
        name.strip(),
        location.strip(),
        f"from {sender.strip()}" if sender and sender.strip() else "",
        stamp,
    ]
    parts = [bit for bit in bits if bit]
    return f"[{' | '.join(parts)}]" if parts else ""


# rows read per cache-load query; the boot load walks the table in these
CACHE_BATCH = 1_000


def _stamp(when: Any) -> str:
    if isinstance(when, datetime):
        return f"{when.astimezone(UTC):%Y-%m-%d %H:%M} UTC"
    return ""


class VectorMemory:
    """The chunked, embedded, searchable half of the event store."""

    def __init__(
        self,
        pool: asyncpg.Pool,
        cipher: Cipher,
        embedder: Embedder | None,
        budget: DailyBudget | None = None,
    ) -> None:
        self._pool = pool
        self._cipher = cipher
        self._embedder = embedder
        # optional-work guard: the backfill pauses when the day is spent.
        # Nothing interactive consults this.
        self._budget = budget
        # background index tasks in flight — tracked so the loop is never
        # garbage-collected mid-await and shutdown can drain them
        self._inflight: set[asyncio.Task[None]] = set()
        # in-memory index halves watching the chunk writer (the lexical
        # BM25 index registers here). One callback per commit — the only
        # chunk writer there is, so no index can drift from the store.
        self._chunk_listeners: list[Callable[[dict[str, Any]], None]] = []
        # the backfill loop waits here instead of polling: a failed
        # background index pass is the one thing that needs a retry
        self._backfill_wake = asyncio.Event()
        # the resident vector matrix: ids, event ids and float32 rows, loaded
        # once in bounded batches and kept current by the one chunk writer.
        # Recall then ranks in process without reading memory_chunks at all.
        self._restricted: dict[int, bytes | None] = {}
        self._cache_ids: list[int] = []
        self._cache_events: list[int] = []
        self._cache_vectors: list[np.ndarray] = []
        self._cache_id_set: set[int] = set()
        self._cache_matrix: np.ndarray | None = None
        self._cache_norms: np.ndarray | None = None
        self._cache_loaded = False
        self._cache_watermark = 0
        self._cache_dims = 0
        self._cache_batch = CACHE_BATCH
        self._cache_max_chunks = 8_000

    def wake_backfill(self) -> None:
        """Ask the loop's backfill pass to run now (boot and failed indexes)."""
        self._backfill_wake.set()

    async def wait_backfill(self, timeout: float) -> None:
        """Sleep until a retry is needed or the fallback interval passes."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._backfill_wake.wait(), timeout=max(0.05, timeout))
        self._backfill_wake.clear()

    def add_chunk_listener(self, listener: Callable[[dict[str, Any]], None]) -> None:
        """An in-memory index that wants every committed chunk. The event
        says "add" with (chunk_id, ordinal, location, text, vector, source,
        kind, filename, occurred_at) or "remove" with just event_id. The
        vector rides along so the resident matrix needs no re-read. Callbacks
        are synchronous and in-memory: they run inside the indexing task,
        and a raising listener never fails the write."""
        self._chunk_listeners.append(listener)

    def _notify(self, event: dict[str, Any]) -> None:
        self._cache_apply(event)
        for listener in self._chunk_listeners:
            try:
                listener(event)
            except Exception:
                log.warning("chunk listener failed — its index may be behind", exc_info=True)

    # -- vector cache ----------------------------------------------------------

    async def load_cache(self, *, batch: int = CACHE_BATCH, max_chunks: int = 8_000) -> None:
        """Load the resident vector matrix, newest first, in bounded batches.

        Only ids, scope tokens and sealed vectors are read; text and metadata stay on the
        database until a hit is actually cited. The newest `max_chunks` are
        kept when the table is larger, and recall simply cannot cite chunks
        older than it.
        """
        if not self.enabled or self._cache_loaded:
            return
        self._cache_batch = max(1, int(batch))
        self._cache_max_chunks = max(1, int(max_chunks))
        token = self._cipher.blind_token("embed_model", self._embedder.model)
        owner_token = self._cipher.blind_token("chunk.scope", "")
        restricted = {}
        ids: list[int] = []
        events: list[int] = []
        vectors: list[np.ndarray] = []
        before: int | None = None
        capped = False
        while len(ids) < self._cache_max_chunks:
            limit = min(self._cache_batch, self._cache_max_chunks - len(ids))
            if before is None:
                rows = await self._pool.fetch(
                    "SELECT id, event_id, embedding_enc, scope_token FROM memory_chunks"
                    " WHERE embed_model_token = $1 AND embedding_enc IS NOT NULL"
                    " ORDER BY id DESC LIMIT $2",
                    token,
                    limit,
                )
            else:
                rows = await self._pool.fetch(
                    "SELECT id, event_id, embedding_enc, scope_token FROM memory_chunks"
                    " WHERE embed_model_token = $1 AND embedding_enc IS NOT NULL"
                    " AND id < $2 ORDER BY id DESC LIMIT $3",
                    token,
                    before,
                    limit,
                )
            if not rows:
                break
            for row in rows:
                vector = self._open_vector(row)
                if vector is None:
                    continue
                if self._cache_dims and len(vector) != self._cache_dims:
                    log.warning(
                        "chunk %s has %d dims, expected %d — left out of the cache",
                        row["id"],
                        len(vector),
                        self._cache_dims,
                    )
                    continue
                self._cache_dims = len(vector)
                key = row.get("scope_token")
                if key != owner_token:
                    restricted[int(row["id"])] = key
                ids.append(int(row["id"]))
                events.append(int(row["event_id"]))
                vectors.append(vector)
            before = int(rows[-1]["id"])
            if len(rows) < limit:
                break
        if len(ids) >= self._cache_max_chunks:
            capped = True
        # the query walked newest to oldest; keep the cache oldest to newest
        # so hitting the cap evicts from the front (the oldest chunk) and the
        # watermark stays the highest id either way
        ids.reverse()
        events.reverse()
        vectors.reverse()
        self._restricted = restricted
        self._cache_ids = ids
        self._cache_events = events
        self._cache_vectors = vectors
        self._cache_id_set = set(ids)
        self._cache_watermark = max(ids, default=0)
        self._cache_loaded = True
        self._cache_matrix = None
        self._cache_norms = None
        log.info(
            "vector cache loaded: %d chunk(s), %d dims%s",
            len(ids),
            self._cache_dims,
            " (capped)" if capped else "",
        )

    def _open_vector(self, row: Any) -> np.ndarray | None:
        try:
            values = unpack_vector(
                self._cipher.decrypt_bytes(
                    row["embedding_enc"], aad=f"chunks:embedding_enc:{row['id']}"
                )
            )
        except Exception:
            log.warning("chunk %s vector undecryptable — skipped", row["id"])
            return None
        if not values:
            return None
        return np.asarray(values, dtype=np.float32)

    def _cache_apply(self, event: dict[str, Any]) -> None:
        if not self._cache_loaded:
            return
        if event.get("action") == "remove":
            self._cache_remove_event(int(event["event_id"]))
            return
        vector = event.get("vector")
        chunk_id = event.get("chunk_id")
        if vector is None or chunk_id is None:
            return
        if key := chunk_scope(event):
            self._restricted[int(chunk_id)] = (
                self._cipher.blind_token("chunk.scope", key) if key != "legacy" else None
            )
        self._cache_add(int(chunk_id), int(event["event_id"]), np.asarray(vector, dtype=np.float32))

    def _cache_add(self, chunk_id: int, event_id: int, vector: np.ndarray) -> None:
        if chunk_id in self._cache_id_set:
            return
        if self._cache_dims and vector.shape[0] != self._cache_dims:
            return
        self._cache_dims = int(vector.shape[0])
        if len(self._cache_ids) >= self._cache_max_chunks:
            # keep the newest: drop the oldest row rather than grow forever
            self._restricted.pop(self._cache_ids[0], None)
            self._cache_id_set.discard(self._cache_ids[0])
            del self._cache_ids[0]
            del self._cache_events[0]
            del self._cache_vectors[0]
        self._cache_ids.append(chunk_id)
        self._cache_events.append(event_id)
        self._cache_vectors.append(vector)
        self._cache_id_set.add(chunk_id)
        self._cache_watermark = max(self._cache_watermark, chunk_id)
        self._cache_matrix = None
        self._cache_norms = None

    def _cache_remove_event(self, event_id: int) -> None:
        keep = [index for index, value in enumerate(self._cache_events) if value != event_id]
        if len(keep) == len(self._cache_ids):
            return
        for i, value in enumerate(self._cache_events):
            if value == event_id:
                self._restricted.pop(self._cache_ids[i], None)
        self._cache_ids = [self._cache_ids[index] for index in keep]
        self._cache_events = [self._cache_events[index] for index in keep]
        self._cache_vectors = [self._cache_vectors[index] for index in keep]
        self._cache_id_set = set(self._cache_ids)
        self._cache_matrix = None
        self._cache_norms = None

    def _ensure_matrix(self) -> None:
        if self._cache_matrix is not None:
            return
        if not self._cache_vectors:
            self._cache_matrix = np.empty((0, 0), dtype=np.float32)
            self._cache_norms = np.empty(0, dtype=np.float32)
            return
        self._cache_matrix = np.vstack(self._cache_vectors).astype(np.float32, copy=False)
        norms = np.linalg.norm(self._cache_matrix, axis=1).astype(np.float32)
        self._cache_norms = np.maximum(norms, np.float32(1e-12))

    @property
    def enabled(self) -> bool:
        return self._embedder is not None

    # -- indexing ---------------------------------------------------------------

    async def index_event(
        self,
        event_id: int,
        source: str,
        kind: str,
        payload: dict[str, Any],
        occurred_at: datetime,
    ) -> None:
        """One event in, chunks out — the generic path EventStore calls on
        every stored ingest. `shared_doc` is skipped: the attachment
        processor indexes the full document text itself. The embed+insert
        runs on a background task so ingest returns at once — indexing is
        catch-up work, never part of the reply path. A failure leaves
        indexed_at unset, and the loop's backfill heals it."""
        if not self.enabled or kind in _RICH_INDEX_KINDS:
            return
        parts = _chunk_text(source, kind, payload, occurred_at)
        filename = str(payload.get("filename") or "") if kind.startswith("shared_") else ""
        self._spawn(self._index_and_mark(event_id, source, kind, filename, parts, occurred_at))

    async def _index_and_mark(
        self,
        event_id: int,
        source: str,
        kind: str,
        filename: str,
        parts: list[tuple[str, str]],
        occurred_at: datetime,
    ) -> None:
        await self._index_chunks(event_id, source, kind, filename, parts, occurred_at)
        await self._mark_indexed(event_id)

    def _spawn(self, coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coro)
        self._inflight.add(task)
        task.add_done_callback(self._reap)

    def _reap(self, task: asyncio.Task[None]) -> None:
        self._inflight.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            # the event stays indexed_at NULL — backfill retries it
            log.warning("background event indexing failed — backfill will retry", exc_info=exc)
            self.wake_backfill()

    async def wait_idle(self) -> None:
        """Every background index currently in flight — shutdowns and tests
        wait here so they never assert on work still mid-air."""
        while self._inflight:
            await asyncio.gather(*self._inflight, return_exceptions=True)

    async def index_doc(
        self, event_id: int, source: str, filename: str, parts: list[tuple[str, str]]
    ) -> None:
        """The rich path for shared documents: full extracted text, one part
        per page/slide (location) or size-split for unstructured formats.
        Called by the attachment processor right after the ingest lands.

        Each chunk carries a context header naming the document and the
        page it came from, so a page retrieved on its own can still be
        cited.
        """
        if not self.enabled:
            return
        when = await self._event_time(event_id)
        chunks: list[tuple[str, str]] = []
        for location, text in parts:
            header = chunk_header(
                name=f"Doc: {filename}" if filename else "Doc", location=location, when=when
            )
            for piece in split_text(text):
                chunks.append((location, f"{header}\n{piece}" if header else piece))
        await self._index_chunks(event_id, source, "shared_doc", filename, chunks, when)
        await self._mark_indexed(event_id)

    async def replace_with_summary(self, event_id: int, summary: str) -> None:
        """A noise event keeps one chunk, not twenty.

        A newsletter is thousands of words of marketing boilerplate: chunked
        normally it wins vector slots from real mail on any question its
        words happen to touch. Once the classifier has judged it noise,
        what is kept is the one-line summary, so it stays recallable without
        competing.
        """
        if not self.enabled or not (summary or "").strip():
            return
        row = await self._pool.fetchrow(
            "SELECT id, meta_enc, created_at FROM events WHERE id = $1", event_id
        )
        if row is None:
            return
        source, kind, when = self._event_meta(row)
        await self._pool.execute("DELETE FROM memory_chunks WHERE event_id = $1", event_id)
        self._notify({"action": "remove", "event_id": event_id})
        await self._index_chunks(event_id, source, kind, "", [("", summary.strip())], when)
        await self._mark_indexed(event_id)

    def evict(self, event_id: int) -> None:
        self._notify({"action": "remove", "event_id": event_id})

    async def remove_event(self, event_id: int) -> int:
        """Forget one event's chunks: delete the sealed rows and tell every
        in-memory index half, so search loses them in the same breath.

        No embedding call and no dependency on `enabled` — the notify is what
        keeps a listener correct when the vector layer itself is off. Returns
        how many chunk rows were removed.
        """
        result = await self._pool.execute("DELETE FROM memory_chunks WHERE event_id = $1", event_id)
        self._notify({"action": "remove", "event_id": event_id})
        try:
            return int(result.rsplit(" ", 1)[-1])
        except (ValueError, IndexError):
            return 0

    async def _index_chunks(
        self,
        event_id: int,
        source: str,
        kind: str,
        filename: str,
        parts: list[tuple[str, str]],
        occurred_at: datetime,
    ) -> None:
        """Embed and store `(location, text)` parts as chunk rows. The
        parent event must already be committed (FK). Two-step
        insert-then-update mirrors events.ingest, so the cipher's AAD can
        carry the row id — both the text and the packed vector are sealed
        to their chunk. A failure raises — callers decide whether to
        retry later (backfill leaves indexed_at NULL)."""
        assert self._embedder is not None
        if not parts:
            return
        await require_access()
        vectors = await self._embedder.embed([text for _, text in parts], task="document")
        await require_access()
        key = chunk_scope({"source": source, "kind": kind, "scope": scope_key()})
        token = self._cipher.blind_token("chunk.scope", key) if key != "legacy" else None
        committed: list[dict[str, Any]] = []
        async with self._pool.acquire() as conn, conn.transaction():
            await guard_write(conn)
            for ordinal, ((location, text), vector) in enumerate(zip(parts, vectors, strict=True)):
                row = await conn.fetchrow(
                    "INSERT INTO memory_chunks (event_id, text_enc, embed_model_token,"
                    " dims, ordinal, key_version,scope_token)"
                    " VALUES ($1, $2, $3, $4, $5, $6,$7) RETURNING id",
                    event_id,
                    b"",
                    self._cipher.blind_token("embed_model", self._embedder.model),
                    len(vector),
                    ordinal,
                    self._cipher.key_id,
                    token,
                )
                if row is None:
                    raise RuntimeError(f"chunk insert for event {event_id} returned no id")
                chunk_id = row["id"]
                text_blob = self._cipher.encrypt_text(text, aad=f"chunks:text_enc:{chunk_id}")
                vec_blob = self._cipher.encrypt_bytes(
                    pack_vector(vector), aad=f"chunks:embedding_enc:{chunk_id}"
                )
                meta_blob = self._cipher.encrypt_json(
                    {
                        "scope": scope_key(),
                        "source": source,
                        "kind": kind,
                        "filename": filename,
                        "location": location,
                        "occurred_at": occurred_at.isoformat(),
                        # kept sealed so a later key rotation can re-derive
                        # embed_model_token without re-embedding the chunk
                        "embed_model": self._embedder.model,
                    },
                    aad=f"memory_chunks:meta_enc:{chunk_id}",
                )
                await conn.execute(
                    "UPDATE memory_chunks SET text_enc = $1, embedding_enc = $2,"
                    " meta_enc = $3 WHERE id = $4",
                    text_blob,
                    vec_blob,
                    meta_blob,
                    chunk_id,
                )
                committed.append(
                    {
                        "chunk_id": chunk_id,
                        "ordinal": ordinal,
                        "location": location,
                        "text": text,
                        "vector": vector,
                    }
                )
        # the transaction has committed — declare the chunks to whichever
        # in-memory index halves are watching (a plain index add: the text
        # never travels, it is already decrypted in this process)
        for chunk in committed:
            self._notify(
                {
                    "action": "add",
                    "scope": scope_key(),
                    "event_id": event_id,
                    **chunk,
                    "source": source,
                    "kind": kind,
                    "filename": filename,
                    "occurred_at": occurred_at,
                }
            )

    async def _mark_indexed(self, event_id: int) -> None:
        await self._pool.execute(
            "UPDATE events SET indexed_at = now() WHERE id = $1 AND indexed_at IS NULL",
            event_id,
        )

    # -- backfill -----------------------------------------------------------------

    access = None

    async def backfill(self, batch: int = 50) -> int | None:
        if self.access and self.enabled:
            rev, preferences = await self.access.read()
            if preferences.restricted:
                return None
            with at_revision(rev):
                return await self._backfill(batch)
        return await self._backfill(batch)

    async def _backfill(self, batch):
        """Index the oldest events that have never been attempted — a
        feature-preexisting event, or one whose realtime embed was refused
        by a rate limit. `shared_doc` rows get their payload preview chunked:
        the bytes were never stored, so the preview is all that exists.
        Returns how many were handled, or None when caught up."""
        if not self.enabled:
            return None
        if self._budget is not None and not self._budget.can_spend(
            queries=1, bytes_estimate=_BACKFILL_ESTIMATE_BYTES
        ):
            return None
        rows = await self._pool.fetch(
            "SELECT id, payload_enc, meta_enc, created_at FROM events"
            " WHERE indexed_at IS NULL AND NOT EXISTS (SELECT 1 FROM whatsapp_messages WHERE event_id=events.id) ORDER BY id LIMIT $1",
            batch,
        )
        if not rows:
            return None

        for row in rows:
            try:
                meta = self._cipher.decrypt_json(
                    row["meta_enc"], aad=f"events:meta_enc:{row['id']}"
                )
                source, kind = meta["source"], meta["kind"]
                occurred_at = _meta_time(meta.get("occurred_at"), row.get("created_at"))
            except Exception:
                log.warning("Skipping unreadable event metadata for %s", row["id"])
                continue
            if meta.get("extra", {}).get("scope") or not owner_source(source, kind):
                await self._mark_indexed(row["id"])
                continue
            try:
                payload = self._cipher.decrypt_json(
                    row["payload_enc"], aad=f"events:payload_enc:{row['id']}"
                )
            except Exception:
                payload = {}
            if kind in _RICH_INDEX_KINDS:
                # an old shared document: the attachment processor indexed
                # new ones at ingest; here the preview is all that exists
                text = split_text(str(payload.get("text") or ""))
                parts = [("", piece) for piece in text]
                await self._index_chunks(
                    row["id"],
                    source,
                    kind,
                    str(payload.get("filename") or ""),
                    parts,
                    occurred_at,
                )
            else:
                # _chunk_text already returns (location, text) parts
                parts = _chunk_text(source, kind, payload, occurred_at)
                filename = str(payload.get("filename") or "") if kind.startswith("shared_") else ""
                await self._index_chunks(row["id"], source, kind, filename, parts, occurred_at)
            await self._mark_indexed(row["id"])
        return len(rows)

    # -- retrieval -----------------------------------------------------------------

    async def upload_ranker(self, queries, floor):
        """Embed once, then stream the best passage per query and authorized upload."""
        if not self.enabled:
            return None
        await require_access()
        vectors = np.asarray(
            await self._embedder.embed(list(queries), task="query"), dtype=np.float32
        )
        await require_access()
        vectors /= np.maximum(
            np.linalg.norm(vectors, axis=1, keepdims=True), np.finfo(np.float32).eps
        )
        token = self._cipher.blind_token("embed_model", self._embedder.model)

        async def rank(ids):
            best = {}
            before = 2**63 - 1
            while True:
                await require_access()
                rows = await upload_vectors(self._pool, ids, token, before)
                if not rows:
                    break
                before = rows[-1]["id"]
                for row in rows:
                    doc = self._open_vector(row)
                    if doc is None or len(doc) != vectors.shape[1]:
                        continue
                    scores = (vectors @ doc) / (np.linalg.norm(doc) or 1.0)
                    for i in np.flatnonzero(scores >= floor):
                        key = (queries[i], row["event_id"])
                        score = float(scores[i])
                        if key in best and best[key][0] >= score:
                            continue
                        best[key] = score, row
            hits = []
            for (query, event_id), (score, row) in best.items():
                meta = self._chunk_meta(row)
                if not meta or not visible_chunk(chunk_scope(meta)):
                    continue
                text = self._cipher.decrypt_text(
                    row["text_enc"], aad=f"chunks:text_enc:{row['id']}"
                )
                hits.append(
                    (
                        query,
                        MemoryHit(
                            event_id,
                            row["id"],
                            meta.get("source", ""),
                            meta.get("kind", ""),
                            meta.get("filename", ""),
                            meta.get("location", ""),
                            text,
                            score,
                            _meta_time(meta.get("occurred_at")),
                        ),
                    )
                )
            return hits

        return rank

    async def search(
        self, query: str, limit: int = 8, min_similarity: float = 0.35
    ) -> list[MemoryHit]:
        """Semantic search: embed the question, rank the resident matrix by
        cosine. The ranking happens in `search_vector`, in process — hits
        under the bar drop."""
        q = await self.embed_query(query)
        if q is None:
            return []
        return await self.search_vector(q, limit, min_similarity)

    async def embed_query(self, query: str) -> list[float] | None:
        """The embedding half of search, on its own so a turn can start it
        early and let the round trip overlap its context assembly. None on
        any failure — that turn simply recalls nothing."""
        if not self.enabled or not query.strip():
            return None
        assert self._embedder is not None
        try:
            await require_access()
            vectors = await self._embedder.embed([query], task="query")
        except Exception:
            log.warning("query embedding failed — no semantic recall this turn", exc_info=True)
            return None
        return vectors[0] if vectors else None

    async def search_vector(
        self, q: list[float], limit: int = 8, min_similarity: float = 0.35
    ) -> list[MemoryHit]:
        """The ranking half: cosine of every cached chunk of this model's
        space against an already-embedded query.

        Vectors are resident (sealed at rest, decrypted once at boot), so
        ranking is one matrix-vector product in process. Only the top-k rows
        fetch their text and metadata by id. A warm query reads no
        memory_chunks rows for ranking at all.
        """
        if self._embedder is None:
            return []
        if not self._cache_loaded:
            await self.load_cache(batch=self._cache_batch, max_chunks=self._cache_max_chunks)
        if not self._cache_ids:
            return []
        self._ensure_matrix()
        assert self._cache_matrix is not None and self._cache_norms is not None
        q_arr = np.asarray(q, dtype=np.float32)
        if self._cache_dims and q_arr.shape[0] != self._cache_dims:
            log.warning(
                "query has %d dims, cached vectors have %d — no vector recall",
                q_arr.shape[0],
                self._cache_dims,
            )
            return []
        qnorm = float(np.linalg.norm(q_arr)) or 1.0
        matrix, norms = self._cache_matrix, self._cache_norms
        allowed = None
        if self._restricted:
            permitted = {self._cipher.blind_token("chunk.scope", scope_key())}
            if not in_model_context():
                permitted.add(None)
            allowed = np.array(
                [
                    i
                    for i, c in enumerate(self._cache_ids)
                    if c not in self._restricted or self._restricted[c] in permitted
                ],
                dtype=np.intp,
            )
            matrix, norms = matrix[allowed], norms[allowed]
        scores = (matrix @ q_arr) / (norms * np.float32(qnorm))
        candidates = np.flatnonzero(scores >= min_similarity)
        if candidates.size == 0:
            return []
        if candidates.size > limit:
            part = np.argpartition(-scores[candidates], limit - 1)[:limit]
            candidates = candidates[part]
        order = candidates[np.argsort(-scores[candidates])]
        top = order[:limit]
        selected = [
            (self._cache_ids[i], self._cache_events[i], float(scores[j]))
            for j in top
            for i in [j if allowed is None else allowed[j]]
        ]
        details: dict[int, asyncpg.Record] = {}
        if top.size:
            detail_rows = await self._pool.fetch(
                "SELECT id, text_enc, meta_enc FROM memory_chunks WHERE id = ANY($1::bigint[])",
                [item[0] for item in selected],
            )
            details = {row["id"]: row for row in detail_rows}
        hits: list[MemoryHit] = []
        for chunk_id, event_id, score in selected:
            detail = details.get(chunk_id)
            if detail is None:
                log.warning("chunk %s disappeared before its text could be read", chunk_id)
                continue
            meta = self._chunk_meta(detail)
            if not visible_chunk(chunk_scope(meta)):
                continue
            try:
                text = self._cipher.decrypt_text(
                    detail["text_enc"], aad=f"chunks:text_enc:{chunk_id}"
                )
            except Exception:
                log.warning("chunk %s undecryptable — skipped", chunk_id)
                continue
            hits.append(
                MemoryHit(
                    event_id=event_id,
                    chunk_id=chunk_id,
                    source=str(meta.get("source", "")),
                    kind=str(meta.get("kind", "")),
                    filename=str(meta.get("filename", "")),
                    location=str(meta.get("location", "")),
                    text=text,
                    score=score,
                    occurred_at=_meta_time(meta.get("occurred_at")),
                )
            )
        return hits

    def _chunk_meta(self, row: asyncpg.Record) -> dict[str, Any]:
        """The sealed chunk metadata."""
        blob = row.get("meta_enc")
        if not blob:
            return {}
        try:
            return self._cipher.decrypt_json(blob, aad=f"memory_chunks:meta_enc:{row['id']}")
        except Exception:
            log.warning("chunk %s metadata undecryptable — treating as empty", row["id"])
            return {}

    async def _event_time(self, event_id: int) -> datetime:
        row = await self._pool.fetchrow(
            "SELECT id, meta_enc, created_at FROM events WHERE id = $1", event_id
        )
        if row is None:
            return datetime.now(UTC)
        return self._event_meta(row)[2]

    def _event_meta(self, row: asyncpg.Record) -> tuple[str, str, datetime]:
        if row.get("meta_enc"):
            try:
                meta = self._cipher.decrypt_json(
                    row["meta_enc"], aad=f"events:meta_enc:{row['id']}"
                )
                return (
                    str(meta.get("source", "")),
                    str(meta.get("kind", "")),
                    _meta_time(meta.get("occurred_at"), row.get("created_at")),
                )
            except Exception:
                log.warning("event %s metadata undecryptable — indexing as unknown", row["id"])
        return "", "", row.get("created_at") or datetime.now(UTC)

    async def read_document(self, event_id: int) -> str:
        """Every stored chunk of one event, in document order — the full
        untruncated document, page by page. The channel memory_search uses
        to re-read a shared document by id.

        Chunks written since the header landed carry their own context header, so the
        location is prefixed only for the older rows that do not — otherwise
        a page would announce itself twice.
        """
        rows = await self._pool.fetch(
            "SELECT id, text_enc, meta_enc FROM memory_chunks"
            " WHERE event_id = $1 ORDER BY ordinal, id",
            event_id,
        )
        parts: list[str] = []
        for row in rows:
            meta = self._chunk_meta(row)
            if not visible_chunk(chunk_scope(meta)):
                return ""
            try:
                text = self._cipher.decrypt_text(
                    row["text_enc"], aad=f"chunks:text_enc:{row['id']}"
                )
            except Exception:
                continue
            location = str(meta.get("location", ""))
            if location and not text.startswith("["):
                text = f"{location}: {text}"
            parts.append(text)
        return "\n\n".join(parts)


def _meta_time(value: Any, fallback: datetime | None = None) -> datetime:
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    return fallback or datetime.now(UTC)


def _chunk_text(
    source: str, kind: str, payload: dict[str, Any], occurred_at: datetime | None = None
) -> list[tuple[str, str]]:
    """The chunks a plain event contributes — its meaningful text, not the
    raw JSON. Messages are their words; image memories are the description;
    mail is its body with the quoted replies cut and a header naming it."""
    p = payload or {}
    if kind == "chat_message" and p.get("text"):
        return [("", str(p["text"]))]
    if kind == MAIL_KIND:
        return [("", text) for text in _mail_chunks(p, occurred_at)]
    if kind in ("shared_video", "shared_audio"):
        from .uploads import upload_text

        body = upload_text(p)
        caption = p.get("file_caption", p.get("caption"))
        heading = " ".join(str(value) for value in (p.get("filename"), caption) if value)
        if p.get("media_id") is not None:
            heading += f" (media id {p['media_id']})"
        return [
            ("", (heading + "\n" + piece).strip())
            for piece in (split_text(body) or [""])
            if heading or piece
        ]
    if kind == "shared_image":
        bits = []
        # the file's own facts lead the chunk — a later "send it back"
        # resolves by the id and name, never by a guess
        if p.get("media_id") is not None:
            bits.append(
                f"shared file: {p.get('filename') or 'image'} (media id {p.get('media_id')})"
            )
        bits.extend(
            [
                str(p.get("description") or p.get("text") or ""),
                str(p.get("file_caption", p.get("caption")) or ""),
                "people: " + ", ".join(p["people"]) if p.get("people") else "",
                "visible text: " + " | ".join(p["text_visible"]) if p.get("text_visible") else "",
            ]
        )
        text = "; ".join(b for b in bits if b)
        return [("", text)] if text else []
    from .events import event_text  # local: events imports vectors' protocol

    rendered = event_text(SimpleNamespace(payload=p))  # reads .payload only
    if rendered and len(rendered) <= 6000:
        return [("", rendered)]
    return []


def _mail_chunks(payload: dict[str, Any], occurred_at: datetime | None) -> list[str]:
    """One mail, chunked with its own header.

    The quoted replies are cut first: a thread's history rides
    inside every later message, and indexed whole it would make each reply
    retrieve as all the earlier ones. The header then names the message,
    its sender and its time, so a single chunk can be cited on its own.
    """
    body = strip_quoted(str(payload.get("body") or "")) or str(payload.get("snippet") or "")
    if not body.strip():
        return []
    header = chunk_header(
        name=f"Mail: {payload.get('subject')}" if payload.get("subject") else "Mail",
        sender=_address_label(payload.get("sender")),
        when=occurred_at,
    )
    return [f"{header}\n{piece}" if header else piece for piece in split_text(body)]


def _address_label(raw: Any) -> str:
    parsed = parse_addresses(raw)
    if not parsed:
        return ""
    first = parsed[0]
    return f"{first.name} <{first.address}>" if first.name else first.address
