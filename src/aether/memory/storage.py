"""The storage guard's async side: the boot audit and the sealed write path.

The registry itself lives in `memory/allowlist.py` so the CI guard can run
without database imports. This module re-exports it and adds the two
database-facing pieces:

  - `enforce_schema` checks `information_schema.columns` at boot
  - `SealedStore` is the narrow writer for rows with sealed columns

`LEGACY_PLAINTEXT` is the migration ledger; it shrinks to empty as the
plaintext columns are sealed and dropped. Until then the audit warns, and
`enforce` mode refuses to boot.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from contextlib import asynccontextmanager, nullcontext
from datetime import timedelta
from typing import Any

import asyncpg

from ..scope import AccessChanged, require_access
from .access import LEGACY, LEVELS, Continuity, MemoryPreferences, revision
from .allowlist import (
    IDENTIFIER_RE,
    KEY_VERSION,
    LEGACY_PLAINTEXT,
    PLAINTEXT_ALLOWLIST,
    SEALED_COLUMNS,
    StorageGuardError,
    audit_columns,
    check_identifier,
    check_write,
    classify,
)
from .crypto import Cipher, CryptoError

log = logging.getLogger("aether.memory.storage")

__all__ = [
    "IDENTIFIER_RE",
    "KEY_VERSION",
    "LEGACY_PLAINTEXT",
    "PLAINTEXT_ALLOWLIST",
    "SEALED_COLUMNS",
    "SealedStore",
    "StorageGuardError",
    "audit_columns",
    "check_identifier",
    "check_write",
    "classify",
    "enforce_schema",
    "schema_violations",
]


def operation_tokens(cipher: Cipher, binding: dict) -> tuple[bytes, bytes, bytes]:
    return (
        cipher.blind_token("write_intent", binding["intent"]),
        cipher.blind_token("write_effect", binding["effect"]),
        cipher.blind_token("write_key", "write_operations"),
    )


async def schema_violations(pool: asyncpg.Pool) -> list[str]:
    # base tables only: a view is a projection of storage that already
    # exists (the `watches` compatibility view over `alerts`), not a column
    # of its own to classify
    rows = await pool.fetch(
        "SELECT table_name, column_name, data_type"
        " FROM information_schema.columns"
        " WHERE table_schema = 'public'"
        " AND table_name IN ("
        "   SELECT table_name FROM information_schema.tables"
        "   WHERE table_schema = 'public' AND table_type = 'BASE TABLE'"
        " )"
        " ORDER BY table_name, ordinal_position"
    )
    return audit_columns(rows)


async def enforce_schema(pool: asyncpg.Pool, mode: str = "warn") -> list[str]:
    """Check the live schema. `off` skips; `warn` logs and boots; `enforce`
    refuses to start. Returns the violations for tests and logs."""
    if mode == "off":
        return []
    violations = await schema_violations(pool)
    if not violations:
        log.info("schema audit: every column is allowlisted or sealed")
        return []
    shown = violations[:8]
    more = len(violations) - len(shown)
    detail = "; ".join(shown) + (f"; and {more} more" if more > 0 else "")
    if mode == "enforce":
        raise StorageGuardError(f"schema audit failed ({len(violations)} violation(s)): {detail}")
    log.warning(
        "schema audit: %d column(s) still violate the sealed-storage rule — %s",
        len(violations),
        detail,
    )
    return violations


class SealedStore:
    """The only sanctioned writer for sealed rows.

    It validates every table and column against the registry, inserts the
    row to obtain its id (the AAD binds to that id), then seals the values
    and updates the same row. Reads that need plaintext columns still go
    through the owning store; this class exists so no new code can write a
    user-derived value into a plain column by accident.
    """

    def __init__(self, pool: asyncpg.Pool, cipher: Cipher) -> None:
        self._pool = pool
        self._cipher = cipher
        self._columns: dict[str, frozenset[str]] = {}

    async def _existing_columns(self, table: str) -> frozenset[str]:
        """The table's real columns, so the write path can stamp a key
        version only where the migration has added the column. One query
        per table per process."""
        cached = self._columns.get(table)
        if cached is None:
            rows = await self._pool.fetch(
                "SELECT column_name FROM information_schema.columns"
                " WHERE table_schema = 'public' AND table_name = $1",
                table,
            )
            cached = frozenset(str(row["column_name"]) for row in rows)
            self._columns[table] = cached
        return cached

    async def insert(
        self,
        table: str,
        *,
        plaintext: Mapping[str, Any] | None = None,
        sealed: Mapping[str, Any] | None = None,
        returning: str = "id",
    ) -> asyncpg.Record:
        plain = dict(plaintext or {})
        if KEY_VERSION in await self._existing_columns(table):
            plain.setdefault(KEY_VERSION, self._cipher.key_id)
        check_write(table, plain)
        for column in sealed or {}:
            if classify(table, column) != "sealed":
                raise StorageGuardError(f"{table}.{column} is not a sealed column")
        check_identifier(returning)

        columns = [*plain, *(sealed or {})]
        if not columns:
            raise StorageGuardError("insert needs at least one column")
        placeholders = ", ".join(f"${i}" for i in range(1, len(columns) + 1))
        values = [plain.get(c, b"") for c in columns]
        sql = (
            f"INSERT INTO {table} ({', '.join(columns)})"
            f" VALUES ({placeholders}) RETURNING {returning}"
        )
        async with self._pool.acquire() as conn, conn.transaction():
            if table == "held_notes":
                await guard_write(conn)
            row = await conn.fetchrow(sql, *values)
            if row is None:
                raise StorageGuardError(f"insert into {table} returned no row")
            if sealed:
                assignments: list[str] = []
                sealed_values: list[Any] = []
                for column, value in sealed.items():
                    sealed_values.append(
                        self.seal(value, table=table, column=column, row_id=row[returning])
                    )
                    assignments.append(f"{column} = ${len(sealed_values)}")
                sealed_values.append(row[returning])
                await conn.execute(
                    f"UPDATE {table} SET {', '.join(assignments)}"
                    f" WHERE {returning} = ${len(sealed_values)}",
                    *sealed_values,
                )
        return row

    async def update(
        self,
        table: str,
        row_id: Any,
        *,
        plaintext: Mapping[str, Any] | None = None,
        sealed: Mapping[str, Any] | None = None,
        key: str = "id",
    ) -> None:
        check_identifier(key)
        plain = dict(plaintext or {})
        check_write(table, plain)
        for column in sealed or {}:
            if classify(table, column) != "sealed":
                raise StorageGuardError(f"{table}.{column} is not a sealed column")
        assignments: list[str] = []
        values: list[Any] = []
        for column, value in plain.items():
            values.append(value)
            assignments.append(f"{column} = ${len(values)}")
        for column, value in (sealed or {}).items():
            values.append(self.seal(value, table=table, column=column, row_id=row_id))
            assignments.append(f"{column} = ${len(values)}")
        if not assignments:
            return
        values.append(row_id)
        await self._pool.execute(
            f"UPDATE {table} SET {', '.join(assignments)} WHERE {key} = ${len(values)}",
            *values,
        )

    def seal(self, value: Any, *, table: str, column: str, row_id: Any) -> bytes:
        """Seal one value under the row's own AAD."""
        return self._cipher.encrypt_json(value, aad=f"{table}:{column}:{row_id}")

    def unseal(self, blob: bytes, *, table: str, column: str, row_id: Any) -> Any:
        return self._cipher.decrypt_json(blob, aad=f"{table}:{column}:{row_id}")


_DISCUSSION_PAIRS = """SELECT d.id,d.payload_enc, q.id AS request_id, q.payload_enc AS request_enc
 FROM chat_messages d LEFT JOIN LATERAL (
   SELECT id,payload_enc FROM chat_messages
   WHERE scope_token=d.scope_token AND exchange_token=d.exchange_token
   AND direction='in' AND id<d.id ORDER BY id DESC LIMIT 1
 ) q ON true WHERE d.scope_token=$1 AND d.direction='out' AND d.exchange_token IS NOT NULL """


async def archived_pairs(pool, token, before):
    return await pool.fetch(
        _DISCUSSION_PAIRS + " AND d.id<$2 ORDER BY d.id DESC LIMIT 128", token, before
    )


async def discussion_rows(
    pool: asyncpg.Pool, token: bytes, *, after: int = 0, selected: list[int] | None = None
) -> list[asyncpg.Record]:
    """Scoped encrypted pairs; WhatsApp file reminders have no incoming row."""
    if selected is not None:
        return await pool.fetch(
            _DISCUSSION_PAIRS + " AND d.id=ANY($2::bigint[]) ORDER BY d.id", token, selected
        )
    return await pool.fetch(
        _DISCUSSION_PAIRS + " AND d.id>$2 ORDER BY d.id DESC LIMIT 2048", token, after
    )


# ---------------------------------------------------------------------------
# the chunk rows the in-memory retrieval indexes are built from
# ---------------------------------------------------------------------------
# Chunk text is sealed, so the BM25 index decrypts it in process memory. The
# SQL stays here for the same reason the workspace's does: one module owns it.


async def newest_chunk_rows(pool: asyncpg.Pool, limit: int) -> list[asyncpg.Record]:
    """The newest chunk rows by id — the boot rebuild's bounded read."""
    return await pool.fetch(
        "SELECT id, event_id, text_enc, meta_enc, ordinal, key_version"
        " FROM memory_chunks ORDER BY id DESC LIMIT $1",
        limit,
    )


async def older_chunk_rows(pool: asyncpg.Pool, before_id: int, limit: int) -> list[asyncpg.Record]:
    """One cold batch of chunks older than `before_id`, newest first."""
    return await pool.fetch(
        "SELECT id, event_id, text_enc, meta_enc, ordinal, key_version"
        " FROM memory_chunks WHERE id < $1 ORDER BY id DESC LIMIT $2",
        before_id,
        limit,
    )


# ---------------------------------------------------------------------------
# the workspace's sealed file rows
# ---------------------------------------------------------------------------
# The workspace owns the content logic; these four functions own the SQL, so
# the storage guard's "SQL lives in the storage API" rule holds.


@asynccontextmanager
async def workspace_transaction(pool):
    async with pool.acquire() as conn, conn.transaction():
        await guard_write(conn)
        await conn.execute("LOCK TABLE workspace_files IN SHARE ROW EXCLUSIVE MODE")
        yield conn


async def profile_retired(conn, tags):
    return await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM forgotten_events WHERE dedup_mac=ANY($1::bytea[]))", tags
    )


async def retire_profile(conn, marker, source):
    await conn.execute(
        "INSERT INTO forgotten_events (dedup_mac,source_token) VALUES ($1,$2) ON CONFLICT DO NOTHING",
        marker,
        source,
    )


async def workspace_row(pool: asyncpg.Pool, token: bytes) -> asyncpg.Record | None:
    return await pool.fetchrow(
        "SELECT id, name_enc, content_enc FROM workspace_files WHERE name_token = $1",
        token,
    )


async def workspace_rows(pool: asyncpg.Pool) -> list[asyncpg.Record]:
    return await pool.fetch("SELECT id, name_enc, content_enc FROM workspace_files")


async def upsert_workspace_file(
    pool: asyncpg.Pool, cipher: Cipher, *, token: bytes, name: str, content: str, conn=None
) -> None:
    """Insert the row first so the AAD can bind to its id, then seal both
    the display name and the content."""
    async with pool.acquire() if conn is None else nullcontext(conn) as conn, conn.transaction():
        await guard_write(conn)
        row = await conn.fetchrow(
            "SELECT id FROM workspace_files WHERE name_token = $1 FOR UPDATE", token
        )
        if row is None:
            row = await conn.fetchrow(
                "INSERT INTO workspace_files (name_token, name_enc, content_enc,"
                " key_version) VALUES ($1, $2, $3, $4) RETURNING id",
                token,
                b"",
                b"",
                cipher.key_id,
            )
        row_id = row["id"]
        await conn.execute("DELETE FROM work_evidence WHERE workspace_id=$1", row_id)
        await conn.execute(
            "UPDATE workspace_files SET name_enc = $1, content_enc = $2,"
            " key_version = $3, updated_at = now() WHERE id = $4",
            cipher.encrypt_text(name, aad=f"workspace_files:name_enc:{row_id}"),
            cipher.encrypt_text(content, aad=f"workspace_files:content_enc:{row_id}"),
            cipher.key_id,
            row_id,
        )


async def delete_workspace_file(pool: asyncpg.Pool, token: bytes) -> None:
    await pool.execute("DELETE FROM workspace_files WHERE name_token = $1", token)


# ---------------------------------------------------------------------------
# the held notes waiting out quiet hours
# ---------------------------------------------------------------------------


async def held_note_rows(pool: asyncpg.Pool, limit: int) -> list[asyncpg.Record]:
    return await pool.fetch("SELECT id, body_enc FROM held_notes ORDER BY id LIMIT $1", limit)


async def delete_held_notes(pool: asyncpg.Pool, note_ids: list[int]) -> None:
    await pool.execute("DELETE FROM held_notes WHERE id = ANY($1::bigint[])", note_ids)


# WhatsApp device state and committed sync progress share one fenced link.


async def insert_whatsapp_link(conn, cipher: Cipher, binding: dict) -> int:
    link_id = await conn.fetchval(
        "INSERT INTO whatsapp_links (binding_enc, key_version) VALUES ($1, $2) RETURNING id",
        b"",
        cipher.key_id,
    )
    await conn.execute(
        "UPDATE whatsapp_links SET binding_enc=$1 WHERE id=$2",
        cipher.encrypt_json(binding, f"whatsapp_links:binding_enc:{link_id}"),
        link_id,
    )
    return link_id


# Short enough to recover from an abruptly stopped host. A running bridge
# renews once a minute; the child exits after 90 seconds without its parent.
_WHATSAPP_LEASE = timedelta(minutes=3)


async def claim_whatsapp_link(conn):
    return await conn.fetchrow(
        "UPDATE whatsapp_links SET generation=nextval('whatsapp_generation'),"
        " lease_until=clock_timestamp()+$1::interval"
        " WHERE NOT revoked AND (lease_until IS NULL OR lease_until <= clock_timestamp())"
        " RETURNING *",
        _WHATSAPP_LEASE,
    )


async def whatsapp_link(conn):
    return await conn.fetchrow(
        "SELECT generation, revoked, lease_until > clock_timestamp() AS leased FROM whatsapp_links"
    )


async def lock_whatsapp_link(conn, generation: int):
    return await conn.fetchrow(
        "SELECT * FROM whatsapp_links WHERE generation=$1 AND NOT revoked"
        " AND lease_until > clock_timestamp() FOR UPDATE",
        generation,
    )


async def renew_whatsapp_link(conn, generation: int) -> bool:
    return bool(
        await conn.fetchval(
            "UPDATE whatsapp_links SET lease_until=clock_timestamp()+$2::interval"
            " WHERE generation=$1 AND NOT revoked AND lease_until > clock_timestamp() RETURNING id",
            generation,
            _WHATSAPP_LEASE,
        )
    )


async def release_whatsapp_link(pool, generation: int):
    await pool.execute("UPDATE whatsapp_links SET lease_until=NULL WHERE generation=$1", generation)


async def revoke_whatsapp_link(pool, generation: int):
    return await pool.fetchval(
        "UPDATE whatsapp_links SET revoked=true,"
        " lease_until=CASE WHEN revoked THEN NULL ELSE lease_until END"
        " WHERE generation=$1 RETURNING id",
        generation,
    )


async def purge_whatsapp_link(pool, generation: int):
    await pool.execute("DELETE FROM whatsapp_links WHERE revoked AND generation=$1", generation)


def check_whatsapp_table(table: str):
    if table not in {"whatsapp_keys", "whatsapp_sync", "whatsapp_prompts"}:
        raise StorageGuardError("Invalid WhatsApp table")


def whatsapp_token(cipher: Cipher, table: str, link_id: int, record: dict) -> bytes:
    return cipher.blind_token(table, f"{link_id}:{record['namespace']}:{record['ref']}")


async def whatsapp_tokens_current(conn, key_id: str) -> bool:
    return await conn.fetchval(
        "SELECT NOT EXISTS (SELECT 1 FROM whatsapp_keys WHERE token_version<>$1)"
        " AND NOT EXISTS (SELECT 1 FROM whatsapp_prompts WHERE token_version<>$1)"
        " AND NOT EXISTS (SELECT 1 FROM whatsapp_sync WHERE token_version<>$1)",
        key_id,
    )


async def retoken_whatsapp(conn, cipher: Cipher, row, *, table: str) -> bool:
    check_whatsapp_table(table)
    link = await conn.fetchval(
        "SELECT id FROM whatsapp_links WHERE id=$1 AND (lease_until IS NULL OR lease_until<=clock_timestamp()) FOR UPDATE",
        row["link_id"],
    )
    if not link:
        return False
    try:
        record = cipher.decrypt_json(row["record_enc"], f"{table}:record_enc:{row['id']}")
        if record["link_id"] != link:
            return False
        token = whatsapp_token(cipher, table, link, record)
    except (CryptoError, ValueError, KeyError, TypeError):
        return False
    return bool(
        await conn.fetchval(
            f"UPDATE {table} SET lookup_token=$1, token_version=$2 WHERE id=$3 AND record_enc=$4 RETURNING id",
            token,
            cipher.key_id,
            row["id"],
            row["record_enc"],
        )
    )


async def whatsapp_record(conn, table: str, token: bytes):
    check_whatsapp_table(table)
    return await conn.fetchrow(f"SELECT id, record_enc FROM {table} WHERE lookup_token=$1", token)


async def write_whatsapp_records(conn, table: str, rows: list, deletes: list[bytes]):
    check_whatsapp_table(table)
    if deletes:
        await conn.execute(f"DELETE FROM {table} WHERE lookup_token=ANY($1::bytea[])", deletes)
    if rows:
        await conn.executemany(
            f"INSERT INTO {table} (id, link_id, lookup_token, record_enc, key_version, token_version)"
            " VALUES ($1,$2,$3,$4,$5,$5) ON CONFLICT (lookup_token) DO UPDATE SET"
            " id=excluded.id, record_enc=excluded.record_enc, key_version=excluded.key_version,"
            " token_version=excluded.token_version",
            rows,
        )


async def advance_whatsapp_revision(conn, generation: int, revision: int):
    return await conn.fetchval(
        "UPDATE whatsapp_links SET revision=revision+1 WHERE generation=$1 AND revision=$2"
        " AND NOT revoked AND lease_until > clock_timestamp() RETURNING revision",
        generation,
        revision,
    )


async def reserve_whatsapp(conn, cipher):
    await conn.execute(
        "DELETE FROM whatsapp_links WHERE revoked AND (lease_until IS NULL OR lease_until <= clock_timestamp())"
    )
    link = await insert_whatsapp_link(conn, cipher, {"pending": True})
    return await conn.fetchval(
        "UPDATE whatsapp_links SET revoked=true, lease_until=clock_timestamp()+interval '4 minutes' WHERE id=$1 RETURNING generation",
        link,
    )


async def save_whatsapp_binding(conn, cipher, generation, binding, *, activate=False):
    row = await conn.fetchrow(
        "SELECT id FROM whatsapp_links WHERE generation=$1 AND revoked=$2 AND lease_until > clock_timestamp() FOR UPDATE",
        generation,
        activate,
    )
    if not row:
        return None
    link = row["id"]
    await conn.execute(
        "UPDATE whatsapp_links SET binding_enc=$1,key_version=$2,revoked=false,"
        " lease_until=CASE WHEN revoked THEN NULL ELSE lease_until END WHERE id=$3",
        cipher.encrypt_json(binding, f"whatsapp_links:binding_enc:{link}"),
        cipher.key_id,
        link,
    )
    return link


async def whatsapp_rows(pool, before, *, pending=False):
    return await pool.fetch(
        "SELECT event_id AS id, media_id, pending, meta_enc, payload_enc, dedup_mac FROM whatsapp_messages"
        " JOIN events ON event_id=events.id WHERE event_id<$1 AND (NOT $2 OR pending)"
        " ORDER BY event_id DESC LIMIT 32",
        before,
        pending,
    )


async def whatsapp_file_sources(pool, media_id):
    return await pool.fetch(
        "SELECT event_id FROM whatsapp_messages WHERE media_id=$1 ORDER BY event_id DESC LIMIT 2",
        media_id,
    )


async def whatsapp_message(conn, *, event_id=None, tag=None, source=None):
    return await conn.fetchrow(
        "SELECT event_id AS id, media_id, pending, meta_enc, payload_enc, dedup_mac FROM whatsapp_messages"
        " JOIN events ON event_id=events.id WHERE event_id=$1 OR (dedup_mac=$2 AND source_token=$3)",
        event_id,
        tag,
        source,
    )


async def save_message(conn, cipher, event_id, payload, meta, pending, media_id=None):
    await conn.execute(
        "UPDATE events SET meta_enc=$2, payload_enc=$3, indexed_at=now(), key_version=$4 WHERE id=$1",
        event_id,
        cipher.encrypt_json(meta, f"events:meta_enc:{event_id}"),
        cipher.encrypt_json(payload, f"events:payload_enc:{event_id}"),
        cipher.key_id,
    )
    await conn.execute(
        "INSERT INTO whatsapp_messages (event_id, pending, media_id) VALUES ($1,$2,$3)"
        " ON CONFLICT (event_id) DO UPDATE SET pending=$2,media_id=$3",
        event_id,
        pending,
        media_id,
    )


async def forget_message(conn, cipher, tag):
    await conn.execute(
        "INSERT INTO forgotten_events (dedup_mac, source_token) VALUES ($1,$2) ON CONFLICT DO NOTHING",
        tag,
        cipher.blind_token("source", "whatsapp"),
    )
    row = await whatsapp_message(conn, tag=tag, source=cipher.blind_token("source", "whatsapp"))
    if row:
        await conn.execute("DELETE FROM events WHERE id=$1", row["id"])
        await release_file(conn, row["media_id"])


async def cancel_whatsapp(conn, context_id=None):
    return await conn.fetchval(
        "WITH canceled AS (UPDATE write_operations SET status='canceling', wake_at='-infinity'"
        " WHERE status IN ('queued','typing') AND ($1::uuid IS NULL OR context_id=$1)"
        " RETURNING id) SELECT EXISTS (SELECT FROM canceled)",
        context_id,
    )


PROTECTED_MEDIA = """
    SELECT media_id FROM write_operations WHERE media_id IS NOT NULL
       AND status IN ('queued','typing','dispatched') AND expires_at > now()
    UNION
    SELECT media_id FROM pending_approvals
     WHERE media_id IS NOT NULL
       AND (status='pending' OR (status='approved' AND EXISTS (
           SELECT 1 FROM write_operations w WHERE w.approval_id=pending_approvals.id
             AND w.status IN ('reserved','dispatched'))))
       AND expires_at > now()
    UNION
    SELECT media_id FROM proactive_tasks
     WHERE media_id IS NOT NULL
       AND result_enc IS NOT NULL
       AND feedback IS NULL
"""


async def release_file(conn, media_id):
    if media_id:
        await conn.execute(
            "DELETE FROM media_blobs WHERE id=$1 AND NOT EXISTS"
            " (SELECT 1 FROM whatsapp_messages WHERE media_id=$1)"
            f" AND id NOT IN ({PROTECTED_MEDIA})",
            media_id,
        )


async def reserve_message(conn, cipher, tag):
    return await conn.fetchval(
        "INSERT INTO events(payload_enc,meta_enc,key_version,source_token,dedup_mac)"
        " VALUES ($1,$1,$2,$3,$4) RETURNING id",
        b"",
        cipher.key_id,
        cipher.blind_token("source", "whatsapp"),
        tag,
    )


async def lock_media(conn):
    # Serialize capacity checks and releases across all writers.
    await conn.execute("SELECT pg_advisory_xact_lock(834671002)")


async def lock_messages(conn):
    await conn.execute("SELECT pg_advisory_xact_lock(834671001)")


async def whatsapp_owner_history_count(pool, cipher):
    return await pool.fetchval(
        "SELECT count(*) FROM chat_messages WHERE surface_token=$1",
        cipher.blind_token("source", "whatsapp"),
    )


async def delete_whatsapp_owner_history(conn, cipher):
    # Include retired scopes and old links, but never erase imported chats.
    return await conn.fetchval(
        "WITH removed AS (DELETE FROM chat_messages WHERE surface_token=$1 RETURNING 1)"
        " SELECT count(*) FROM removed",
        cipher.blind_token("source", "whatsapp"),
    )


async def history_deleted(conn, tags):
    return await conn.fetchval(
        "SELECT 1 FROM forgotten_events WHERE dedup_mac=ANY($1::bytea[]) LIMIT 1", tags
    )


async def whatsapp_cursors(pool, generation, after):
    return await pool.fetch(
        "SELECT s.id,s.record_enc FROM whatsapp_sync s JOIN whatsapp_links l ON s.link_id=l.id"
        " WHERE l.generation=$1 AND NOT revoked AND lease_until>clock_timestamp()"
        " AND s.id>$2 ORDER BY s.id LIMIT 64",
        generation,
        after,
    )


async def retire_whatsapp_prompt(conn, approval_id):
    await conn.execute("DELETE FROM whatsapp_prompts WHERE approval_id=$1", approval_id)


async def bind_whatsapp_prompt(conn, cipher, record, approval_id, task_id):
    from uuid import uuid4

    link = record["link_id"]
    key = uuid4()
    await conn.execute(
        "DELETE FROM whatsapp_prompts WHERE approval_id=$1 OR task_id=$2",
        approval_id,
        task_id,
    )
    await conn.execute(
        "INSERT INTO whatsapp_prompts(id,link_id,approval_id,task_id,lookup_token,record_enc,key_version,token_version)"
        " VALUES ($1,$2,$3,$4,$5,$6,$7,$7)",
        key,
        link,
        approval_id,
        task_id,
        whatsapp_token(cipher, "whatsapp_prompts", link, record),
        cipher.encrypt_json(record, f"whatsapp_prompts:record_enc:{key}"),
        cipher.key_id,
    )


async def pending_whatsapp_item(conn, item_id, task):
    return await conn.fetchval(
        "SELECT updated_at FROM proactive_tasks WHERE id=$1 AND feedback IS NULL AND result_enc IS NOT NULL FOR UPDATE"
        if task
        else "SELECT id FROM pending_approvals WHERE id=$1 AND status='pending' AND expires_at>clock_timestamp() FOR UPDATE",
        item_id,
    )


async def take_whatsapp_task(conn, task_id, token):
    return await conn.fetchval(
        "DELETE FROM whatsapp_prompts WHERE task_id=$1 AND lookup_token=$2 RETURNING id",
        task_id,
        token,
    )


async def guard_write(conn):
    expected = revision()
    if expected is not None and expected != await conn.fetchval(
        "SELECT revision FROM memory_access WHERE id=1 FOR SHARE"
    ):
        raise AccessChanged


class MemoryAccess:
    def __init__(self, pool, cipher):
        self.pool = pool
        self.cipher = cipher
        self.evidence = EvidenceStore(self)

    async def initialize_install(self, applied: list[str], ceiling: Continuity) -> None:
        """Seed only a new database, never a legacy or restored revision-zero row."""
        if not {"001_init", "039_memory_access"}.issubset(applied) or ceiling == "off":
            return
        initial = LEGACY.model_copy(update={"continuity": ceiling})
        blob = self.cipher.encrypt_json(initial.model_dump(), aad="memory_access:controls_enc:1:1")
        await self.pool.execute(
            "UPDATE memory_access SET revision=1, controls_enc=$1, key_version=$2 "
            "WHERE id=1 AND revision=0",
            blob,
            self.cipher.key_id,
        )

    async def reconcile_ceiling(self, ceiling: Continuity) -> None:
        """Persist reductions before starting readers. Never restore consent on upgrade."""
        rev, prefs = await self.read()
        if LEVELS.index(prefs.continuity) > LEVELS.index(ceiling):
            async with self.change(prefs.model_copy(update={"continuity": ceiling}), expected=rev):
                pass

    async def read(self, conn=None):
        row = await (conn or self.pool).fetchrow(
            "SELECT revision, controls_enc FROM memory_access WHERE id=1"
            + (" FOR UPDATE" if conn else "")
        )
        if not row:
            raise AccessChanged
        rev = row["revision"]
        if rev == 0:
            return rev, LEGACY
        body = self.cipher.decrypt_json(
            row["controls_enc"], aad=f"memory_access:controls_enc:1:{rev}"
        )
        return rev, MemoryPreferences.model_validate(body)

    async def current(self, expected):
        try:
            return expected is not None and expected == await self.pool.fetchval(
                "SELECT revision FROM memory_access WHERE id=1"
            )
        except Exception:
            return False

    @asynccontextmanager
    async def change(
        self, preferences=None, *, expected=None, invalidate=False, profile=False, connection=None
    ):
        """Publish the revision and the whole cleanup in one transaction.

        No retry queue to drain after a crash. Unattributed derived caches
        cannot safely be split, so retire them rather than replaying them.
        """
        acquire = self.pool.acquire() if connection is None else nullcontext(connection)
        async with acquire as conn, conn.transaction():
            rev, old = await self.read(conn)
            if expected is not None and rev != expected:
                raise AccessChanged
            if revision() is not None and revision() != rev:
                raise AccessChanged
            new = preferences or old
            blob = self.cipher.encrypt_json(
                new.model_dump(), aad=f"memory_access:controls_enc:1:{rev + 1}"
            )
            await conn.execute(
                "UPDATE memory_access SET revision=revision+1, controls_enc=$1,key_version=$2,"
                " upload_revision=CASE WHEN $3 THEN COALESCE(upload_revision,revision) END,"
                " attention_enc=NULL,attention_key_version=NULL WHERE id=1",
                blob,
                self.cipher.key_id,
                profile and new == old and not new.restricted,
            )
            if profile:
                # Work, attachments and owner choices are primary records.
                # Only generated offers and live replies used the old profile.
                await conn.execute("LOCK TABLE workspace_files IN SHARE ROW EXCLUSIVE MODE")
                await self._retire_profile_context(conn)
            else:
                await conn.execute("DELETE FROM focus; DELETE FROM conclusions")
            await conn.execute(
                "DELETE FROM held_notes; UPDATE deliveries SET status='abandoned' WHERE status IN ('failed','queued')"
            )
            if new != old:
                await conn.execute("DELETE FROM work_evidence")
            if invalidate or new != old:
                # Outbound history may quote any selected source. Retain it
                # for explicit inspection, but never assemble it again.
                await conn.execute(
                    "UPDATE chat_messages SET scope_token=NULL WHERE direction='out' AND scope_token IS NOT NULL"
                )
            yield conn

    async def _retire_profile_context(self, conn):
        changes = []
        async for row in conn.cursor("SELECT chat_ref_token,state_enc FROM focus FOR UPDATE"):
            token = row["chat_ref_token"]
            aad = f"focus:state_enc:{token.hex()}"
            body = self.cipher.decrypt_json(row["state_enc"], aad)
            if body.get("last_offer"):
                body["last_offer"] = None
                changes.append((self.cipher.encrypt_json(body, aad), self.cipher.key_id, token))
        if changes:
            await conn.executemany(
                "UPDATE focus SET state_enc=$1,key_version=$2 WHERE chat_ref_token=$3", changes
            )
        stale = []
        async for row in conn.cursor("SELECT key_token,value_enc FROM conclusions FOR UPDATE"):
            token = row["key_token"]
            body = self.cipher.decrypt_json(
                row["value_enc"], f"conclusions:value_enc:{token.hex()}"
            )
            if body.get("source") == "live":
                stale.append(token)
        if stale:
            await conn.execute("DELETE FROM conclusions WHERE key_token=ANY($1::bytea[])", stale)

    async def pause_sources(self):
        rev, controls = await self.read()
        async with self.change(
            controls.model_copy(update={"connected": False}), expected=rev, invalidate=True
        ):
            pass

    async def invalidate(self):
        async with self.change(invalidate=True) as conn:
            await conn.execute("DELETE FROM work_evidence")


class EvidenceStore:
    """One installation, one owner. Serialize quota checks with access changes."""

    def __init__(self, access: MemoryAccess):
        self.access = access
        self.cipher = access.cipher

    async def cleanup(self, conn=None):
        # Equality tokens cannot safely span key rotations. These are disposable.
        await (conn or self.access.pool).execute(
            "DELETE FROM work_evidence WHERE expires_at<=clock_timestamp() OR key_version<>$1",
            self.cipher.key_id,
        )

    async def capture(self, spec, outcome, *, quota):
        from dataclasses import asdict

        from ..origin import OriginKind, current_origin
        from ..scope import current_scope
        from ..tools.model import digest
        from ..workspace.store import looks_like_secret
        from .evidence import Passage

        origin = current_origin()
        scope = current_scope()
        ids = origin.reference.get("message_ids", [])
        passage = outcome.passage
        if (
            not isinstance(passage, Passage)
            or not passage.eligible(spec.behavior, outcome)
            or origin.kind != OriginKind.OWNER_MESSAGE
            or not scope
            or not scope.work_key
            or not ids
            or not revision()
            or quota <= 0
        ):
            return None
        if passage.kind == "web":
            if (
                not passage.excerpt
                or len(passage.excerpt.encode()) > 4096
                or not Passage.public_page(passage.locator, passage.excerpt, partial=True)
            ):
                return None
        elif passage.kind != "workspace" or passage.excerpt is not None:
            return None
        await require_access()
        token = self.cipher.blind_token
        key = token("evidence.scope", scope.key)
        exchanges = [token("evidence.exchange", scope.key + str(i)) for i in set(ids)]
        if len(exchanges) > 64:
            return None
        source = token("evidence.source", digest([passage.kind, passage.locator]))
        body = {
            **asdict(passage),
            "definition": spec.definition_digest,
            "scope": scope.key,
            "freshness": passage.freshness,
            "retention": passage.retention,
            "visibility": "private_owner",
            "background": False,
        }
        identity = token("evidence.passage", digest(body))
        async with self.access.pool.acquire() as conn, conn.transaction():
            rev, prefs = await self.access.read(conn)
            if rev != revision() or not prefs.allows("local"):
                return None
            await self.cleanup(conn)
            workspace_id = None
            if passage.kind == "workspace":
                row = await conn.fetchrow(
                    "SELECT id,content_enc FROM workspace_files WHERE name_token=$1 FOR SHARE",
                    token("workspace", passage.locator),
                )
                if not row:
                    return None
                workspace_id = row["id"]
                content = self.cipher.decrypt_text(
                    row["content_enc"], f"workspace_files:content_enc:{workspace_id}"
                )
                if digest(content) != passage.version or looks_like_secret(content):
                    return None
            existing = await conn.fetchrow(
                "SELECT id,exchange_tokens FROM work_evidence WHERE scope_token=$1 AND passage_token=$2",
                key,
                identity,
            )
            if existing:
                extra = list(set(exchanges) - set(existing["exchange_tokens"]))
                if not extra:
                    return existing["id"]
                if len(extra) + len(existing["exchange_tokens"]) > 64:
                    return None
            else:
                extra = exchanges
            if await conn.fetchval(
                "SELECT EXISTS (SELECT 1 FROM work_evidence WHERE scope_token=$1 AND exchange_tokens && $2::bytea[] OFFSET 2)",
                key,
                extra,
            ):
                return None
            if existing:
                row_id = existing["id"]
                await conn.execute(
                    "UPDATE work_evidence SET exchange_tokens=exchange_tokens || $2::bytea[] WHERE id=$1",
                    row_id,
                    extra,
                )
            else:
                row_id = await conn.fetchval("SELECT nextval('work_evidence_id_seq')")
                blob = self.cipher.encrypt_json(body, f"work_evidence:body_enc:{row_id}")
                await conn.execute(
                    "INSERT INTO work_evidence (id,scope_token,exchange_tokens,source_token,passage_token,workspace_id,expires_at,body_enc,key_version) VALUES ($1,$2,$3,$4,$5,$6,statement_timestamp()+interval '24 hours',$7,$8)",
                    row_id,
                    key,
                    exchanges,
                    source,
                    identity,
                    workspace_id,
                    blob,
                    self.cipher.key_id,
                )
            # Bound even tiny references. Charge encrypted bytes and link tokens,
            # evicting the oldest observations without touching primary stores.
            await conn.execute(
                """WITH ranked AS (
                SELECT id, row_number() OVER (PARTITION BY scope_token ORDER BY observed_at DESC,id DESC) AS scoped,
                row_number() OVER (PARTITION BY source_token ORDER BY observed_at DESC,id DESC) AS sourced,
                row_number() OVER w AS owned,
                sum(octet_length(body_enc)+32*cardinality(exchange_tokens)) OVER w AS used
                FROM work_evidence WINDOW w AS (ORDER BY observed_at DESC,id DESC))
                DELETE FROM work_evidence USING ranked r WHERE work_evidence.id=r.id
                AND (scoped>64 OR sourced>16 OR owned>512 OR used>$1)""",
                min(quota, 2 * 1024 * 1024),
            )
            return await conn.fetchval("SELECT id FROM work_evidence WHERE id=$1", row_id)

    def _body(self, row):
        return self.cipher.decrypt_json(row["body_enc"], f"work_evidence:body_enc:{row['id']}")

    async def candidates(self, definitions, exchanges):
        """Resolve only the current home, in one bounded read including file versions."""
        from ..scope import current_scope
        from ..tools.model import digest

        scope = current_scope()
        if not scope or not scope.work_key or not revision() or not definitions:
            return []
        await require_access()
        rev, prefs = await self.access.read()
        if rev != revision() or not prefs.allows("local"):
            raise AccessChanged
        token = self.cipher.blind_token
        links = {token("evidence.exchange", scope.key + x): x for x in exchanges if x}
        rows = await self.access.pool.fetch(
            """SELECT e.*, f.content_enc, e.expires_at<=clock_timestamp() AS expired
          FROM work_evidence e LEFT JOIN workspace_files f ON e.workspace_id=f.id
          WHERE e.scope_token=$1 AND e.key_version=$2 ORDER BY e.observed_at DESC,e.id DESC LIMIT 64""",
            token("evidence.scope", scope.key),
            self.cipher.key_id,
        )
        found = []
        for row in rows:
            body = self._body(row)
            kind = body["kind"]
            if (
                body["scope"] != scope.key
                or body["definition"] != definitions.get(kind)
                or body["coverage"] not in ("complete", "partial")
            ):
                continue
            linked = {links[t] for t in row["exchange_tokens"] if t in links}
            text = None
            if not row["expired"]:
                if kind == "workspace" and row["content_enc"]:
                    content = self.cipher.decrypt_text(
                        row["content_enc"], f"workspace_files:content_enc:{row['workspace_id']}"
                    )
                    if digest(content) == body["version"]:
                        text = content
                elif kind == "web":
                    text = body["excerpt"]
            found.append((row["id"], body, linked, row["observed_at"], text))
        await require_access()
        return found

    async def valid(self, ids, work, method=None):
        """A write removes workspace references in the same transaction as the edit."""
        from ..scope import scope_key

        if not ids and not work:
            return True
        return await self.access.pool.fetchval(
            """SELECT
            (SELECT count(*) FROM work_evidence WHERE scope_token=$1 AND key_version=$2
              AND id=ANY($3::bigint[]) AND expires_at>clock_timestamp())=$4
            AND NOT EXISTS (SELECT 1 FROM unnest($5::uuid[], $6::bigint[]) AS expected(id, revision)
              WHERE NOT EXISTS (SELECT 1 FROM work_items w WHERE w.id=expected.id
                AND w.revision=expected.revision AND w.status IN ('active','waiting')))
            AND ($7::uuid IS NULL OR EXISTS (SELECT 1 FROM work_items WHERE id=$7
              AND revision=$8 AND status IN ('active','completed')))""",
            self.cipher.blind_token("evidence.scope", scope_key()),
            self.cipher.key_id,
            list(ids),
            len(ids),
            [key for key, _ in work],
            [version for _, version in work],
            *(method or (None, None)),
        )

    async def inspect(self, *, exchange=None, spec=None):
        """Owner inspection, not a model search or a current-state assertion.

        The panel can enumerate its own copies while paused. A scoped owner
        request must name an exchange and a currently permitted definition.
        """
        from ..origin import OriginKind, current_origin
        from ..scope import current_scope, in_model_context

        scope = current_scope()
        if in_model_context() or exchange is not None:
            if (
                not scope
                or not exchange
                or not spec
                or current_origin().kind != OriginKind.OWNER_MESSAGE
                or spec.behavior.retention == "none"
                or not revision()
            ):
                return []
            await require_access()
            rev, preferences = await self.access.read()
            if rev != revision() or not preferences.allows("local"):
                return []
            rows = await self.access.pool.fetch(
                """SELECT id,body_enc FROM work_evidence WHERE scope_token=$1
                AND $2=ANY(exchange_tokens) AND key_version=$3 AND expires_at>clock_timestamp()
                ORDER BY observed_at DESC""",
                self.cipher.blind_token("evidence.scope", scope.key),
                self.cipher.blind_token("evidence.exchange", scope.key + exchange),
                self.cipher.key_id,
            )
            await require_access()
            if not await self.access.current(rev):
                return []
        else:
            await self.cleanup()
            rows = await self.access.pool.fetch(
                "SELECT id,body_enc FROM work_evidence WHERE expires_at>clock_timestamp() ORDER BY observed_at DESC"
            )
        result = []
        for row in rows:
            try:
                body = self._body(row)
                if scope and (
                    body["scope"] != scope.key or body["definition"] != spec.definition_digest
                ):
                    continue
                plain = (
                    "Workspace reference: " + body["locator"]
                    if body["kind"] == "workspace"
                    else (
                        "Partial web excerpt: "
                        if body["coverage"] == "partial"
                        else "Web excerpt: "
                    )
                    + body["excerpt"]
                )
            except (CryptoError, KeyError, TypeError):
                if scope:
                    continue
                plain = "Unreadable temporary source."
            result.append({"id": row["id"], "kind": "evidence", "plain": plain})
        return result


async def current_work(pool, key, work_revision, access_revision):
    """Both revisions in one snapshot, without reading the sealed body again."""
    return await pool.fetchval(
        """SELECT EXISTS(SELECT 1 FROM work_items w, memory_access a
            WHERE w.id=$1 AND w.revision=$2 AND a.id=1 AND a.revision=$3)""",
        key,
        work_revision,
        access_revision,
    )


async def claim_delegated(conn, owners):
    # Same lock order as owner edits: access, work, then the day's counter.
    return await conn.fetchrow(
        """SELECT * FROM work_items WHERE delegated AND owner_token=ANY($1::bytea[])
           ORDER BY updated_at,id LIMIT 1 FOR UPDATE SKIP LOCKED""",
        owners,
    )


async def work_rows(conn, owners, homes, *, item=None, cursor=None, limit=1, keys=None):
    return await conn.fetch(
        """SELECT * FROM work_items WHERE owner_token=ANY($1::bytea[])
        AND ($2::bytea[] IS NULL OR scope_token=ANY($2))
        AND ($3::uuid IS NULL OR id=$3) AND ($4::uuid IS NULL OR id>$4)
        AND ($6::uuid[] IS NULL OR id=ANY($6)) ORDER BY id LIMIT $5""",
        owners,
        homes,
        item,
        cursor,
        limit,
        keys,
    )


def method_tags(cipher, body):
    return cipher.dedup_tags(
        b"aether:method:criteria:" + body["home"].encode() + b"\x00" + body["success"].encode()
    )


async def write_work(conn, cipher, key, owner, home, status, expected, body):
    # Any unrelated revision ends dispatch, including a foreground operation.
    plan = body.get("delegation")
    if (
        plan
        and plan["state"] in ("ready", "paused", "review", "proposed")
        and plan["revision"] != expected + 1
    ):
        plan["state"] = "stopped"
    ready = bool(plan and status == "active" and plan["state"] == "ready")
    # The caller holds the access row through the focus change and read-back.
    blob = cipher.encrypt_json(body, f"work_items:body_enc:{key}:{expected + 1}:{status}")
    if expected:
        token = None
        if body.get("method", {}).get("reach") == "matching" and status in ("active", "completed"):
            token = method_tags(cipher, body)[0]
        return await conn.fetchrow(
            """UPDATE work_items SET owner_token=$2,scope_token=$3,
            status=$4,key_version=$5,body_enc=$6,revision=revision+1,updated_at=clock_timestamp(),method_token=$8,delegated=$9
            WHERE id=$1 AND revision=$7 RETURNING *""",
            key,
            owner,
            home,
            status,
            cipher.key_id,
            blob,
            expected,
            token,
            ready,
        )
    return await conn.fetchrow(
        """INSERT INTO work_items
        (id,owner_token,scope_token,status,key_version,body_enc,revision)
        VALUES ($1,$2,$3,$4,$5,$6,1) ON CONFLICT DO NOTHING RETURNING *""",
        key,
        owner,
        home,
        status,
        cipher.key_id,
        blob,
    )


async def delete_work(conn, key, revision, owners):
    return await conn.fetchval(
        "DELETE FROM work_items WHERE id=$1 AND revision=$2 AND owner_token=ANY($3::bytea[]) RETURNING id",
        key,
        revision,
        owners,
    )


async def work_links(conn, refs):
    """Batch live routing states only. No source bodies or execution grants."""
    if not refs:
        return {}
    rows = await conn.fetch(
        """SELECT 'commitment' AS kind,id,status FROM commitments WHERE id=ANY($1::bigint[])
        UNION ALL SELECT 'job',id,status FROM proactive_tasks WHERE id=ANY($2::bigint[])
        UNION ALL SELECT 'approval',id,CASE WHEN status='pending' AND expires_at<=clock_timestamp()
            THEN 'expired' ELSE status END FROM pending_approvals WHERE id=ANY($3::bigint[])
        UNION ALL SELECT 'artifact',id,'stored' FROM media_blobs WHERE id=ANY($4::bigint[])""",
        *[
            [i for k, i in refs if k == kind]
            for kind in ("commitment", "job", "approval", "artifact")
        ],
    )
    return {(r["kind"], r["id"]): r["status"] for r in rows}


async def work_outcomes(conn, cipher, operations):
    """Project authoritative states in one batch, never receipt contents or arguments."""
    if not operations:
        return {}
    rows = await conn.fetch(
        """SELECT w.id,w.status,w.receipt_enc,a.status AS decision,
        w.expires_at <= clock_timestamp() AS expired FROM write_operations w
        LEFT JOIN pending_approvals a ON a.id=w.approval_id WHERE w.id=ANY($1::bigint[])""",
        list(operations),
    )
    results = dict.fromkeys(operations, "Action record unavailable. Check before repeating it.")
    for row in rows:
        op = row["id"]
        status = row["status"]
        if row["decision"] == "denied":
            results[op] = "You declined this action."
        elif row["expired"] or row["decision"] == "expired":
            results[op] = "Action record expired. Check before repeating it."
        elif status == "ok" and row["receipt_enc"]:
            try:
                receipt = cipher.decrypt_json(
                    row["receipt_enc"], aad=f"write_operations:receipt_enc:{op}"
                )
            except CryptoError:
                continue
            if receipt.get("status") == "ok" and receipt.get("receipt"):
                results[op] = "Action confirmed by a receipt."
        elif row["decision"] == "failed":
            results[op] = "The approved action could not run."
        elif status == "reserved" and row["decision"] == "pending":
            results[op] = "Waiting for your decision."
        elif status in ("pending", "queued", "typing", "canceling", "reserved"):
            results[op] = "Action pending. Do not repeat it."
        elif status == "partial":
            results[op] = "Action partly completed. Check before continuing."
        elif status in ("refused", "unavailable", "error"):
            results[op] = "Action did not succeed."
        else:
            results[op] = "Action unconfirmed. Check before repeating it."
    return results


async def method_sources(conn, owners, homes, tags):
    return await conn.fetch(
        """SELECT * FROM work_items WHERE owner_token=ANY($1::bytea[])
        AND scope_token=ANY($2::bytea[]) AND status IN ('active','completed')
        AND method_token=ANY($3::bytea[]) LIMIT 2""",
        owners,
        homes,
        tags,
    )


class OutputUnavailable(ValueError):
    """Only fixed, owner-readable reasons may leave the store."""


async def output_source(conn, cipher, kind, ref, rev):
    """Resolve one panel-owned output under the same lock as its review."""
    from ..media.store import MediaStore, sniff_media_type

    missing = "The file expired, changed or is no longer accessible."
    try:
        if kind == "artifact":
            row = await conn.fetchrow(
                """SELECT meta_enc,bytes_enc,size FROM media_blobs WHERE id=$1
                AND size<=16777216 AND NOT EXISTS (SELECT 1 FROM whatsapp_messages WHERE media_id=$1)
                FOR SHARE""",
                ref,
            )
            if not row:
                raise OutputUnavailable(missing)
            meta = cipher.decrypt_json(row["meta_enc"], f"media_blobs:meta_enc:{ref}")
            if meta.get("origin") not in ("generated", "edit") or not MediaStore._visible(meta):
                raise OutputUnavailable(missing)
            from ..media.pieces import read_bytes

            data = await read_bytes(conn, cipher, ref, row)
            mime = sniff_media_type(data)
            if not mime.startswith(("image/", "video/")):
                raise OutputUnavailable(missing)
            return data, mime
        if kind != "job":
            raise AccessChanged
        row = await conn.fetchrow(
            """SELECT status,meta_enc,result_enc FROM proactive_tasks
            WHERE id=$1 AND media_id IS NULL AND COALESCE(octet_length(result_enc),0)<=65536 FOR SHARE""",
            ref,
        )
        if (
            not row
            or not row["meta_enc"]
            or cipher.decrypt_json(row["meta_enc"], f"proactive_tasks:meta_enc:{ref}").get(
                "memory_revision"
            )
            != rev
        ):
            raise OutputUnavailable("This job result is unavailable or access changed.")
        if row["status"] != "done" or not row["result_enc"]:
            raise OutputUnavailable(
                "The job has no confirmed result. Check its progress before trying again."
            )
        text = cipher.decrypt_text(row["result_enc"], f"proactive_tasks:result_enc:{ref}")
        if not text.strip():
            raise OutputUnavailable("The job returned no text.")
        return text.encode(), "text/plain"
    except CryptoError:
        raise OutputUnavailable("The original output cannot be opened.") from None


async def attention_state(conn, cipher, rev):
    # Caller serializes with work edits and revocation via MemoryAccess.read(conn).
    blob = await conn.fetchval("SELECT attention_enc FROM memory_access WHERE id=1")
    if blob is not None:
        return cipher.decrypt_json(blob, f"memory_access:attention_enc:1:{rev}")
    return {}


async def save_attention(conn, cipher, rev, state):
    blob = cipher.encrypt_json(state, f"memory_access:attention_enc:1:{rev}") if state else None
    if blob and len(blob) > 65536:
        raise AccessChanged
    await conn.execute(
        "UPDATE memory_access SET attention_enc=$1,attention_key_version=$2 WHERE id=1",
        blob,
        cipher.key_id if blob else None,
    )


async def attention_work(conn, store):
    return await conn.fetch(
        """SELECT * FROM work_items WHERE owner_token=ANY($1::bytea[])
        AND scope_token=ANY($2::bytea[]) AND status IN ('active','waiting')
        ORDER BY updated_at DESC,id LIMIT 32""",
        store.owners,
        store.homes("owner-panel"),
    )


async def attention_promises(conn, ids):
    # Only live, owner-linked sources. A queued, held, retrying or delivered alert
    # already owns its event, independently of the notification's wording.
    if not ids:
        return []
    return await conn.fetch(
        """SELECT c.*,e.meta_enc,
        EXISTS(SELECT 1 FROM alert_notifications a WHERE a.event_id=e.id) AS alerted,
        EXISTS(SELECT 1 FROM commitment_reminders r WHERE r.commitment_id=c.id) AS reminded
        FROM commitments c JOIN events e ON e.id=c.source_event_id
        WHERE c.id=ANY($1::bigint[]) AND c.status='open'
        ORDER BY c.id DESC LIMIT 64""",
        list(ids),
    )


async def event_announced(conn, event_id):
    return await conn.fetchval(
        """SELECT EXISTS(SELECT 1 FROM alert_notifications WHERE event_id=$1)
        OR EXISTS(SELECT 1 FROM commitments c JOIN commitment_reminders r ON r.commitment_id=c.id WHERE c.source_event_id=$1)""",
        event_id,
    )


async def bind_episode(conn, scope, topic, delivery):
    """Bind both halves. An orphan is not an episode; file-focus is checked by the caller."""
    row = await conn.fetchrow(_DISCUSSION_PAIRS + " AND d.id=$2", scope, delivery)
    if not row:
        return None
    ids = [delivery]
    if row["request_id"]:
        ids.append(row["request_id"])
    bound = await conn.fetch(
        """UPDATE chat_messages SET topic_token=$1
        WHERE id=ANY($2::bigint[]) AND scope_token=$3 AND topic_token IS NULL RETURNING id""",
        topic,
        ids,
        scope,
    )
    if len(bound) != len(ids):
        raise ValueError("An exchange already belongs to another topic.")
    return row


async def topic_state(conn, scope, topic):
    return await conn.fetchrow(
        "SELECT last_id,state_enc FROM discussion_topics WHERE scope_token=$1 AND topic_token=$2 FOR UPDATE",
        scope,
        topic,
    )


async def save_topic(conn, scope, topic, last_id, blob, version):
    await conn.execute(
        """INSERT INTO discussion_topics (scope_token,topic_token,last_id,state_enc,key_version)
        VALUES ($1,$2,$3,$4,$5) ON CONFLICT(scope_token,topic_token) DO UPDATE
        SET last_id=excluded.last_id,state_enc=excluded.state_enc,key_version=excluded.key_version
        WHERE discussion_topics.last_id <= excluded.last_id""",
        scope,
        topic,
        last_id,
        blob,
        version,
    )


async def topic_page(pool, scope, before, limit=128):
    return await pool.fetch(
        """SELECT topic_token,last_id,state_enc FROM discussion_topics
        WHERE scope_token=$1 AND last_id<$2 ORDER BY last_id DESC LIMIT $3""",
        scope,
        before,
        limit,
    )


async def refresh_topic(conn, scope, topic, last_id, blob, version):
    # A concurrent deletion or a newer episode must win over background work.
    await conn.execute(
        """UPDATE discussion_topics SET state_enc=$4,key_version=$5
        WHERE scope_token=$1 AND topic_token=$2 AND last_id=$3""",
        scope,
        topic,
        last_id,
        blob,
        version,
    )


async def unindexed_pairs(pool, scope, after):
    return await pool.fetch(
        _DISCUSSION_PAIRS
        + """ AND d.id>$2 AND d.topic_token IS NULL
        ORDER BY d.id LIMIT 32""",
        scope,
        after,
    )


async def bound_pairs(conn, scope, token):
    return await conn.fetch(
        _DISCUSSION_PAIRS + """ AND d.topic_token=$2 ORDER BY d.id""", scope, token
    )


async def topic_version(conn, scope, token):
    return await conn.fetchval(
        "SELECT last_id FROM discussion_topics WHERE scope_token=$1 AND topic_token=$2",
        scope,
        token,
    )


# Encrypted media: keep the query surface here, independent of codecs and model adapters.


async def save_media_piece(conn, mid, ordinal, sealed):
    return await conn.execute(
        "INSERT INTO media_pieces(media_id, ordinal, bytes_enc) VALUES ($1,$2,$3)",
        mid,
        ordinal,
        sealed,
    )


async def media_piece(conn, mid, ordinal):
    return await conn.fetchval(
        "SELECT bytes_enc FROM media_pieces WHERE media_id=$1 AND ordinal=$2", mid, ordinal
    )


async def unlinked_media_events(conn, before, sources):
    return await conn.fetch(
        """SELECT id,payload_enc,meta_enc,created_at FROM events
            WHERE id<$1 AND source_token=ANY($2::bytea[])
            AND NOT EXISTS (SELECT FROM media_sources WHERE event_id=events.id)
            ORDER BY id DESC LIMIT 128""",
        before,
        sources,
    )


async def link_media_events(conn, pairs):
    return await conn.executemany(
        "INSERT INTO media_sources(event_id,media_id) SELECT e.id,m.id FROM events e, media_blobs m WHERE e.id=$1 AND m.id=$2 ON CONFLICT DO NOTHING",
        pairs,
    )


async def pending_media(conn):
    return await conn.fetchrow(
        "SELECT media_id,size FROM media_jobs JOIN media_blobs ON id=media_id WHERE ready_at<=now() ORDER BY ready_at,media_id DESC LIMIT 1"
    )


async def claim_media_job(conn, mid):
    return await conn.fetchval(
        "UPDATE media_jobs SET ready_at=now()+interval '90 seconds', attempts=attempts+1 WHERE media_id=$1 AND ready_at<=now() RETURNING ready_at",
        mid,
    )


async def media_job_input(conn, mid):
    return await conn.fetchrow("SELECT size,meta_enc,bytes_enc FROM media_blobs WHERE id=$1", mid)


async def lock_media_job(conn, mid, lease):
    return await conn.fetchval(
        "SELECT attempts FROM media_jobs WHERE media_id=$1 AND ready_at=$2 FOR UPDATE", mid, lease
    )


async def retry_media_job(conn, mid):
    return await conn.execute(
        "UPDATE media_jobs SET ready_at=now()+interval '2 minutes' WHERE media_id=$1", mid
    )


async def delete_media_passages(conn, mid):
    return await conn.execute("DELETE FROM media_segments WHERE media_id=$1", mid)


async def write_media_passages(conn, passages):
    return await conn.executemany(
        "INSERT INTO media_segments(media_id,ordinal,body_enc) VALUES ($1,$2,$3)", passages
    )


async def finish_media_job(conn, mid, report, lookup):
    return await conn.execute(
        "UPDATE media_jobs SET ready_at=NULL,report_enc=$2,search_enc=$3 WHERE media_id=$1",
        mid,
        report,
        lookup,
    )


async def read_media_passages(conn, mid, wanted):
    return await conn.fetch(
        "SELECT ordinal,body_enc FROM media_segments WHERE media_id=$1 AND ($2::integer[] IS NULL OR ordinal=ANY($2)) ORDER BY ordinal",
        mid,
        wanted,
    )


async def upload_vectors(pool, ids, model, before):
    return await pool.fetch(
        """SELECT id,event_id,embedding_enc,meta_enc,text_enc FROM memory_chunks
        WHERE event_id=ANY($1::bigint[]) AND embed_model_token=$2
        AND embedding_enc IS NOT NULL AND id<$3 ORDER BY id DESC LIMIT 256""",
        ids,
        model,
        before,
    )


async def upload_archive_batch(conn, before):
    return await conn.fetch(
        """SELECT e.id,e.payload_enc,e.meta_enc,e.created_at,s.media_id FROM events e
            LEFT JOIN media_sources s ON s.event_id=e.id WHERE e.id<$1
            AND (e.upload_token IS NOT NULL OR s.media_id IS NOT NULL)
            ORDER BY e.id DESC LIMIT 128""",
        before,
    )


async def media_indexes(conn, ids):
    return await conn.fetch(
        "SELECT media_id,search_enc FROM media_jobs WHERE media_id=ANY($1::bigint[]) AND ready_at IS NULL",
        ids,
    )


async def panel_files(conn):
    return await conn.fetch("""SELECT id, meta_enc, size, created_at, ready_at, pinned, report_enc, search_enc
        FROM media_blobs JOIN media_jobs ON media_id=id
        WHERE NOT EXISTS (SELECT FROM whatsapp_messages WHERE media_id=media_blobs.id)
        ORDER BY created_at DESC,id DESC""")
