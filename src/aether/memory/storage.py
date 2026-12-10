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

import json
import logging
from collections.abc import Mapping
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any

import asyncpg

from ..vault.scope import KeyScope, Location, VaultFormatError
from .allowlist import (
    IDENTIFIER_RE,
    KEY_VERSION,
    LEGACY_PLAINTEXT,
    PLAINTEXT_ALLOWLIST,
    SEALED_COLUMNS,
    STORAGE_CATEGORIES,
    StorageGuardError,
    audit_columns,
    check_identifier,
    check_write,
    classify,
)
from .crypto import Cipher

if TYPE_CHECKING:
    from .rows import Rows

log = logging.getLogger("aether.memory.storage")


async def retained_lookup_versions(db: Any, vault: bytes, domain: str) -> tuple[int, ...]:
    rows = await db.fetch(
        "SELECT version FROM vault_rotation_lookup WHERE vault_id = $1 AND domain = $2 ORDER BY version",
        vault,
        domain,
    )
    return tuple(row["version"] for row in rows)


async def historical_lookup_proofs(db: Any, domain: str) -> list[bytes]:
    """Read the key proofs required to use one historical lookup domain."""
    return (
        await db.fetchval(
            "SELECT proofs FROM historical_lookup_requirements WHERE domain = $1", domain
        )
        or []
    )


__all__ = [
    "IDENTIFIER_RE",
    "KEY_VERSION",
    "LEGACY_PLAINTEXT",
    "PLAINTEXT_ALLOWLIST",
    "SEALED_COLUMNS",
    "ScopedStore",
    "SealedStore",
    "StorageGuardError",
    "audit_columns",
    "check_identifier",
    "check_write",
    "classify",
    "enforce_schema",
    "schema_violations",
]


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

    def __init__(
        self, pool: asyncpg.Pool, cipher: Cipher | None = None, *, rows: Rows | None = None
    ) -> None:
        if (cipher is None) == (rows is None):
            raise ValueError("SealedStore needs exactly one of cipher or rows")
        if rows is None:
            from .rows import CipherRows  # local import: rows imports this module

            rows = CipherRows(cipher)
        self._rows: Rows = rows
        self._scoped = self._rows.scoped
        self._pool = pool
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
        self.preflight()
        plain = dict(plaintext or {})
        if KEY_VERSION in await self._existing_columns(table):
            plain.setdefault(KEY_VERSION, self._rows.key_version)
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
        self.preflight()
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
        return self._rows.seal(value, table=table, column=column, row_id=row_id)

    def unseal(self, blob: bytes, *, table: str, column: str, row_id: Any) -> Any:
        return self._rows.open(blob, table=table, column=column, row_id=row_id)

    def preflight(self) -> None:
        self._rows.preflight()


class ScopedStore:
    """The AE2 write path for one category family.

    It binds the table, column, row and purpose into the authenticated
    location and never sees a raw key. Callers hold a `KeyScope` acquired for
    the task; a missing grant raises `VaultLocked` here, before any query.
    """

    def __init__(self, scope: KeyScope, *, cat: str, ver: int) -> None:
        self._scope = scope
        self._cat = cat
        self._ver = ver

    def location(
        self, *, table: str, column: str, row_id: Any, purpose: str = "content"
    ) -> Location:
        if STORAGE_CATEGORIES.get(table) != self._cat or column not in SEALED_COLUMNS.get(
            table, ()
        ):
            raise VaultFormatError("field is not registered for this storage category")
        return Location(
            cat=self._cat,
            ver=self._ver,
            table=table,
            column=column,
            row=str(row_id),
            purpose=purpose,
        )

    def seal(
        self, value: Any, *, table: str, column: str, row_id: Any, purpose: str = "content"
    ) -> bytes:
        plaintext = json.dumps(value, ensure_ascii=False).encode("utf-8")
        return self._scope.seal(
            self.location(table=table, column=column, row_id=row_id, purpose=purpose),
            plaintext,
        )

    def unseal(
        self, blob: bytes, *, table: str, column: str, row_id: Any, purpose: str = "content"
    ) -> Any:
        plaintext = self.unseal_bytes(
            blob, table=table, column=column, row_id=row_id, purpose=purpose
        )
        return json.loads(plaintext)

    def seal_bytes(
        self, value: bytes, *, table: str, column: str, row_id: Any, purpose: str = "content"
    ) -> bytes:
        return self._scope.seal(
            self.location(table=table, column=column, row_id=row_id, purpose=purpose),
            value,
        )

    def unseal_bytes(
        self, blob: bytes, *, table: str, column: str, row_id: Any, purpose: str = "content"
    ) -> bytes:
        return self._scope.open_versioned(
            self.location(table=table, column=column, row_id=row_id, purpose=purpose),
            blob,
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


async def workspace_row(
    pool: asyncpg.Pool | asyncpg.Connection, token: bytes
) -> asyncpg.Record | None:
    return await pool.fetchrow(
        "SELECT id, name_enc, content_enc FROM workspace_files WHERE name_token = $1",
        token,
    )


async def workspace_rows(pool: asyncpg.Pool) -> list[asyncpg.Record]:
    return await pool.fetch("SELECT id, name_enc, content_enc FROM workspace_files")


async def upsert_workspace_file(
    pool: asyncpg.Pool,
    rows: Rows,
    *,
    token: bytes,
    name: str,
    content: str,
    connection: asyncpg.Connection | None = None,
) -> None:
    """Insert the row first so the AAD can bind to its id, then seal both
    the display name and the content."""
    async with (
        pool.acquire() if connection is None else nullcontext(connection) as conn,
        conn.transaction(),
    ):
        row = await conn.fetchrow("SELECT id FROM workspace_files WHERE name_token = $1", token)
        if row is None:
            row = await conn.fetchrow(
                "INSERT INTO workspace_files (name_token, name_enc, content_enc,"
                " key_version) VALUES ($1, $2, $3, $4) RETURNING id",
                token,
                b"",
                b"",
                rows.key_version,
            )
        row_id = row["id"]
        await conn.execute(
            "UPDATE workspace_files SET name_enc = $1, content_enc = $2,"
            " key_version = $3, updated_at = now() WHERE id = $4",
            rows.seal_bytes(
                name.encode("utf-8"),
                table="workspace_files",
                column="name_enc",
                row_id=row_id,
            ),
            rows.seal_bytes(
                content.encode("utf-8"),
                table="workspace_files",
                column="content_enc",
                row_id=row_id,
            ),
            rows.key_version,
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


async def queue_chat_index(conn, event_id: int) -> None:
    await conn.execute(
        "INSERT INTO vault_chat_index (event_id) VALUES ($1) ON CONFLICT DO NOTHING", event_id
    )


async def chat_index_coverage(pool, model_token: bytes):
    return await pool.fetchrow(
        "SELECT count(*) AS eligible, count(*) FILTER (WHERE model_token=$1) AS indexed,"
        " count(*) FILTER (WHERE failures>0) AS failed,"
        " max(indexed_at) FILTER (WHERE model_token=$1) AS last_indexed FROM vault_chat_index",
        model_token,
    )


async def has_chat_index(pool) -> bool:
    return bool(await pool.fetchval("SELECT 1 FROM vault_chat_index LIMIT 1"))


async def due_chat_index(conn, model_token: bytes):
    return await conn.fetch(
        "SELECT i.event_id FROM vault_chat_index i JOIN events e ON e.id=i.event_id"
        " WHERE i.model_token IS DISTINCT FROM $1 AND (i.retry_at IS NULL OR i.retry_at < now())"
        " ORDER BY i.event_id LIMIT 4 FOR UPDATE OF i, e SKIP LOCKED",
        model_token,
    )


async def delay_chat_index(conn, event_id: int, *, revoked: bool = False) -> None:
    await conn.execute(
        "UPDATE vault_chat_index SET failures=failures+$2,"
        " retry_at=now()+make_interval(mins => $3) WHERE event_id=$1",
        event_id,
        0 if revoked else 1,
        60 if revoked else 1,
    )


async def replace_chat_index_chunks(conn, event_id: int, model_token: bytes) -> None:
    await conn.execute(
        "DELETE FROM memory_chunks WHERE event_id=$1 AND embed_model_token=$2",
        event_id,
        model_token,
    )


async def complete_chat_index(conn, event_id: int, model_token: bytes) -> None:
    await conn.execute(
        "UPDATE vault_chat_index SET model_token=$2, indexed_at=now(),"
        " failures=0, retry_at=NULL WHERE event_id=$1",
        event_id,
        model_token,
    )


async def recent_chat_index_events(conn, limit: int):
    return await conn.fetch(
        "SELECT e.id, e.payload_enc, e.meta_enc, e.created_at FROM vault_chat_index i"
        " JOIN events e ON e.id=i.event_id ORDER BY e.id DESC LIMIT $1",
        limit,
    )


async def retained_chat_event_ids(conn, ids) -> set[int]:
    rows = await conn.fetch("SELECT id FROM events WHERE id=ANY($1::bigint[])", list(ids))
    return {row["id"] for row in rows}
