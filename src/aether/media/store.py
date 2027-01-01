"""Encrypted media storage — the keep-what-was-shared half of media.

Images, voice notes, videos, and generated files all become one
authenticated envelope or a series of sealed pieces, bound to the row id the same way event
payloads are (memory/events.py). Plain columns are metadata only.

The stored type is sniffed from magic bytes at put time; whatever the
sending platform claimed the file was is recorded as filename metadata
and never trusted for serving or classification.

Dedup is content-addressed but keyed: the stored tag is an HMAC over
an HKDF subkey of the encryption secret (crypto.Cipher.dedup_mac), so a
database reader cannot use the tag to confirm that some known file is
stored here, the way a bare sha256 column would let them.

Eviction is least-recently-used — put (including dedup hits) and get
both bump last_used_at — and skips WhatsApp originals and files still
needed by pending actions or undelivered task results. A put that would
breach the quota with nothing evictable raises MediaStoreFull; callers
turn that into a plain note, never a crash.
"""

from __future__ import annotations

import logging
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from ..config import MediaConfig
from ..memory.crypto import Cipher, CryptoError
from ..memory.storage import PROTECTED_MEDIA, lock_media
from ..scope import (
    current_scope,
    eligible,
    in_model_context,
    owner_source,
    require_access,
    scope_key,
    shared_upload,
    upload_scope,
)
from .pieces import blocks, read_bytes, seal_original

log = logging.getLogger("aether.media")

AAD_COLUMN = "bytes_enc"

# magic-byte signatures — the only source of truth for what a blob is
_PNG = b"\x89PNG\r\n\x1a\n"
_WEBP = b"RIFF"


def sniff_media_type(data: bytes) -> str:
    """The MIME the bytes themselves declare, by signature. Anything
    unrecognized is application/octet-stream — the serving allowlist
    treats that as a download, never an inline render."""
    if data[:8] == _PNG:
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == _WEBP and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if data[:4] == b"fLaC":
        return "audio/flac"
    if data[4:8] == b"ftyp":
        brand = data[8:12]
        if brand in (b"M4A ", b"M4B "):
            return "audio/mp4"
        if brand in (b"heic", b"heix", b"hevc", b"hevx"):
            return "image/heic"
        if brand in (b"avif", b"avis"):
            return "image/avif"
        return "video/mp4"
    if data[:4] == b"\x1a\x45\xdf\xa3":
        return "video/webm"
    if data[:4] == b"OggS":
        return "audio/ogg"
    if data[:3] == b"ID3" or (len(data) >= 2 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0):
        return "audio/mpeg"
    if data[:5] == b"%PDF-":
        return "application/pdf"
    if data[:2] == b"PK":
        return "application/zip"
    return "application/octet-stream"


@dataclass(frozen=True)
class MediaRef:
    """What a put hands back — the id and the sniffed truth, small
    enough to ride an event payload or a result row."""

    media_id: int
    media_type: str
    filename: str
    size: int


@dataclass(frozen=True)
class MediaRecord:
    """A stored blob opened: metadata plus the decrypted bytes."""

    media_id: int
    filename: str
    media_type: str
    size: int
    data: bytes


@dataclass(frozen=True)
class MediaSummary:
    """One stored blob's outside — metadata only, the bytes stay sealed.
    What a resolver needs to match a file by fact: id, sniffed kind,
    stored name, size, where it came from, and when."""

    media_id: int
    filename: str
    media_type: str
    size: int
    origin: str
    created_at: datetime | None


class MediaStoreFull(Exception):
    """The quota is spent and nothing evictable remains. The caller
    turns this into a plain note — media is refused, never a crash."""


class MediaStore:
    """Encrypted blobs in Postgres, kept under a live-read quota."""

    def __init__(self, pool: Any, cipher: Cipher, config: MediaConfig) -> None:
        self._pool = pool
        self._cipher = cipher
        self._config = config

    whatsapp = None

    @property
    def quota_bytes(self) -> int:
        return self._config.storage_quota_mb * 1024 * 1024

    async def put(
        self,
        data: bytes,
        *,
        filename: str = "",
        origin: str = "",
        width: int | None = None,
        height: int | None = None,
        duration_s: float | None = None,
        transaction=None,
        evict: bool = True,
        parents: tuple[int, ...] = (),
    ) -> MediaRef:
        """Store bytes (or return the existing row for the same bytes).
        Raises MediaStoreFull when the quota is spent with nothing
        evictable left."""
        if not data:
            raise ValueError("the media store refuses empty bytes")
        if transaction is None:
            await require_access()
        key = scope_key() if origin not in ("whatsapp", "contact_upload") else ""
        owner_file = bool(
            key and origin in ("edit", "generated") and current_scope().surface == "whatsapp"
        )
        if owner_file:
            with upload_scope():
                key = scope_key()
        mac = self._cipher.media_tag(data, origin, key)
        media_type = sniff_media_type(data)
        async with (
            nullcontext(transaction) if transaction else self._pool.acquire() as conn,
            conn.transaction(),
        ):
            # Serialize capacity checks across all writers, including downloads.
            # Otherwise concurrent inserts can both fit the same remaining space.
            await lock_media(conn)
            # one statement settles the race: the first same-bytes put
            # inserts, every later one lands on the conflict path and
            # walks away with the existing id (and a fresh last_used_at)
            row = await conn.fetchrow(
                "INSERT INTO media_blobs"
                " (size, dedup_mac, bytes_enc, meta_enc, origin_token, key_version)"
                " VALUES ($1, $2, $3, $4, $5, $6)"
                " ON CONFLICT (dedup_mac)"
                " DO UPDATE SET last_used_at = now()"
                " RETURNING id, size, meta_enc, (xmax = 0) AS inserted",
                len(data),
                mac,
                b"",
                b"",
                self._cipher.blind_token("source", origin),
                self._cipher.key_id,
            )
            media_id = int(row["id"])
            if not row["inserted"]:  # dedup hit — the bytes already exist
                meta = self._meta(row, media_id)
                return MediaRef(
                    media_id=media_id,
                    media_type=str(meta.get("media_type", "")),
                    filename=str(meta.get("filename", "")),
                    size=int(row["size"]),
                )
            # the new row is already in the table — make_room counts it in
            # the total, must never count it as eviction fodder, and on
            # refusal the surrounding transaction rolls the insert back
            if (
                not evict
                and await conn.fetchval("SELECT SUM(size) FROM media_blobs") > self.quota_bytes
            ):
                raise MediaStoreFull
            await self._make_room(conn, media_id)
            blob = await seal_original(conn, self._cipher, media_id, data)
            await conn.execute("INSERT INTO media_jobs(media_id) VALUES ($1)", media_id)
            meta_blob = self._cipher.encrypt_json(
                {
                    "filename": filename,
                    "media_type": media_type,
                    "width": width,
                    "height": height,
                    "duration_s": duration_s,
                    "origin": origin,
                    "scope": key,
                    "parents": list(parents),
                    "owner_file": owner_file,
                },
                aad=f"media_blobs:meta_enc:{media_id}",
            )
            await conn.execute(
                "UPDATE media_blobs SET bytes_enc = $1, meta_enc = $2 WHERE id = $3",
                blob,
                meta_blob,
                media_id,
            )
        return MediaRef(media_id=media_id, media_type=media_type, filename=filename, size=len(data))

    async def matching_upload(self, data: bytes, origin: str) -> MediaRecord | None:
        """Reopen only identical bytes already retained in this conversation."""
        await require_access()
        if not scope_key():
            return None
        media_id = await self._pool.fetchval(
            "SELECT id FROM media_blobs WHERE dedup_mac = $1",
            self._cipher.media_tag(data, origin, scope_key()),
        )
        return await self.get(media_id, max_bytes=len(data)) if media_id else None

    async def get(
        self,
        media_id: int,
        *,
        event_id: int | None = None,
        max_bytes: int | None = None,
        contact_check=None,
    ) -> MediaRecord | None:
        record, _ = await self.read_original(
            media_id, event_id=event_id, max_bytes=max_bytes, contact_check=contact_check
        )
        return record

    async def read_original(
        self,
        media_id: int,
        *,
        event_id: int | None = None,
        max_bytes: int | None = None,
        contact_check=None,
    ) -> tuple[MediaRecord | None, str]:
        """Keep a failed access check distinct from absence and unreadable bytes."""
        row = await self._pool.fetchrow(
            "SELECT size, bytes_enc, meta_enc FROM media_blobs WHERE id = $1 AND ($2::bigint IS NULL OR size <= $2)",
            media_id,
            max_bytes,
        )
        if row is None:
            return None, "missing" if max_bytes is None else "unavailable"
        meta = self._meta(row, media_id)
        if (
            not meta
            or (meta.get("origin") != "whatsapp" and not self._visible(meta))
            or (
                meta.get("origin") == "contact_upload"
                and (
                    not contact_check or not event_id or not await contact_check(event_id, media_id)
                )
            )
            or (
                meta.get("origin") == "whatsapp"
                and (
                    not event_id
                    or not self.whatsapp
                    or not await self.whatsapp.file_allowed(event_id, media_id)
                )
            )
        ):
            return None, "unavailable"
        try:
            data = await read_bytes(self._pool, self._cipher, media_id, row)
        except CryptoError:
            log.warning("Could not read encrypted file contents.")
            return None, "unreadable"
        await self._pool.execute(
            "UPDATE media_blobs SET last_used_at = now() WHERE id = $1",
            media_id,
        )
        if meta.get("origin") == "whatsapp" and not await self.whatsapp.file_allowed(
            event_id, media_id
        ):
            return None, "unavailable"
        if meta.get("origin") == "contact_upload" and not await contact_check(event_id, media_id):
            return None, "unavailable"
        return MediaRecord(
            media_id=media_id,
            filename=str(meta.get("filename", "")),
            media_type=str(meta.get("media_type", "")),
            size=int(row["size"]),
            data=data,
        ), ""

    async def catalogue(self, question, kind, similar, offset):
        from .library import catalogue

        return await catalogue(self, question, kind, similar, offset)

    async def panel_original(self, media_id):
        row = await self._pool.fetchrow(
            "SELECT size,bytes_enc,meta_enc FROM media_blobs WHERE id=$1 AND NOT EXISTS(SELECT FROM whatsapp_messages WHERE media_id=$1)",
            media_id,
        )
        meta = self._meta(row, media_id) if row else None
        if (
            not meta
            or not self._visible(meta, panel=True)
            or meta.get("origin") in ("contact_upload", "whatsapp")
        ):
            return None

        def stream(start, stop):
            return blocks(self._pool, self._cipher, media_id, row, start, stop)

        return MediaSummary(
            media_id, meta["filename"], meta["media_type"], row["size"], meta["origin"], None
        ), stream

    async def manage(self, media_id, action):
        if not await self.panel_original(media_id):
            return False
        async with self._pool.acquire() as conn, conn.transaction():
            await lock_media(conn)
            if action in ("keep", "unpin"):
                return (
                    await conn.execute(
                        "UPDATE media_jobs SET pinned=$2 WHERE media_id=$1",
                        media_id,
                        action == "keep",
                    )
                    == "UPDATE 1"
                )
            if action in ("analyze", "clear"):
                updated = await conn.execute(
                    "UPDATE media_jobs SET ready_at=CASE WHEN $2 THEN now() ELSE NULL END,attempts=0,report_enc=NULL,search_enc=NULL WHERE media_id=$1",
                    media_id,
                    action == "analyze",
                )
                await conn.execute("DELETE FROM media_segments WHERE media_id=$1", media_id)
                return updated == "UPDATE 1"
            if action == "remove":
                return (
                    await conn.execute(
                        f"""DELETE FROM media_blobs WHERE id=$1 AND id NOT IN ({PROTECTED_MEDIA})
                    AND NOT EXISTS(SELECT FROM whatsapp_messages WHERE media_id=$1)
                    AND NOT EXISTS(SELECT FROM media_sources WHERE media_id=$1)
                    AND NOT EXISTS(SELECT FROM media_jobs WHERE media_id=$1 AND pinned)""",
                        media_id,
                    )
                    == "DELETE 1"
                )
        return False

    async def stored(self, media_id):
        return await self._pool.fetchval(
            "SELECT EXISTS(SELECT 1 FROM media_blobs WHERE id=$1)", media_id
        )

    async def recent(self, limit: int | None = 8) -> list[MediaSummary]:
        """The newest stored blobs, metadata only — bytes stay sealed and
        no last-use is bumped, so listing never reshuffles eviction. The
        resolver's eyes: which files exist, what each sniffed as, and
        how new it is, so a "the video I sent" resolves by fact and
        never by a guessed id."""
        rows = await self._pool.fetch(
            "SELECT id, size, created_at, meta_enc"
            " FROM media_blobs WHERE NOT EXISTS (SELECT 1 FROM whatsapp_messages WHERE media_id=media_blobs.id)"
            " ORDER BY created_at DESC, id DESC LIMIT $1",
            limit,
        )
        summaries: list[MediaSummary] = []
        for row in rows:
            media_id = int(row["id"])
            meta = self._meta(row, media_id)
            if (
                not meta
                or not self._visible(meta)
                or meta.get("origin") in ("whatsapp", "contact_upload")
            ):
                continue
            summaries.append(
                MediaSummary(
                    media_id=media_id,
                    filename=str(meta.get("filename", "")),
                    media_type=str(meta.get("media_type", "")),
                    size=int(row["size"]),
                    origin=str(meta.get("origin", "") or ""),
                    created_at=row["created_at"],
                )
            )
        return summaries

    @staticmethod
    def _visible(meta, *, panel=False):
        if shared_upload(meta.get("origin"), meta.get("scope"), panel=panel):
            return True
        # Owner files follow enrollment, not a rotating socket lease.
        if meta.get("origin") == "whatsapp_upload" or meta.get("owner_file"):
            with upload_scope():
                return bool(meta.get("scope")) and eligible(meta["scope"])
        return eligible(
            meta.get("scope"),
            owner_wide=not in_model_context() or owner_source(meta.get("origin") or "local"),
        )

    def _meta(self, row: Any, media_id: int) -> dict[str, Any]:
        """Sealed media metadata."""
        blob = row.get("meta_enc")
        if not blob:
            return {}
        try:
            return self._cipher.decrypt_json(blob, aad=f"media_blobs:meta_enc:{media_id}")
        except Exception:
            log.warning("media %s metadata undecryptable — treated as empty", media_id)
            return {}

    async def total_bytes(self) -> int:
        """Everything currently kept — the quota's other side."""
        row = await self._pool.fetchrow("SELECT COALESCE(SUM(size), 0) AS total FROM media_blobs")
        return int(row["total"]) if row else 0

    async def _make_room(self, conn: Any, media_id: int) -> None:
        """Evict least-recently-used unprotected blobs until the table
        fits the quota again. The just-inserted row is already counted
        in the total and is never eviction fodder; when nothing else
        can cover the need, MediaStoreFull aborts the put (and the
        surrounding transaction rolls the insert back — a refused put
        stores nothing)."""
        row = await conn.fetchrow("SELECT COALESCE(SUM(size), 0) AS total FROM media_blobs")
        total = int(row["total"])
        if total <= self.quota_bytes:
            return
        need = total - self.quota_bytes
        # Owner uploads are separate from mirrored chat attachments. Do not
        # classify a blob under a retired key by comparing current blind tokens.
        eligible_sql = f"""id <> $1 AND key_version=$2 AND origin_token <> $3
            AND NOT EXISTS (SELECT 1 FROM whatsapp_messages WHERE media_id=media_blobs.id)
            AND NOT EXISTS (SELECT 1 FROM media_jobs WHERE media_id=media_blobs.id AND pinned)
            AND id NOT IN ({PROTECTED_MEDIA})"""
        params = (
            media_id,
            self._cipher.key_id,
            self._cipher.blind_token("source", "whatsapp_upload"),
        )
        evictable = await conn.fetchrow(
            f"SELECT COALESCE(SUM(size), 0) AS freeable FROM media_blobs WHERE {eligible_sql}",
            *params,
        )
        if int(evictable["freeable"]) < need:
            raise MediaStoreFull("media storage is full — nothing unreferenced is left to remove")
        # walking the LRU order, every row whose predecessors have not
        # yet covered the need goes; the row that crosses the line is
        # the one that completes the eviction, taken whole
        await conn.execute(
            "WITH doomed AS ("
            "  SELECT id FROM ("
            "    SELECT id, size,"
            "           SUM(size) OVER (ORDER BY last_used_at ASC, id ASC) AS running"
            f"    FROM media_blobs WHERE {eligible_sql}"
            "  ) ranked WHERE running - size < $4"
            ")"
            " DELETE FROM media_blobs WHERE id IN (SELECT id FROM doomed)",
            *params,
            need,
        )
        log.info("evicted %d bytes of media to fit the quota", need)
