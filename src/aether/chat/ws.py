"""Encrypted conversation history for connected apps."""

from __future__ import annotations

from typing import Any

import asyncpg

from ..memory.crypto import Cipher
from ..memory.storage import guard_write
from ..scope import current_scope, eligible, scope_key


class ChatHistory:
    """The chat transcript, encrypted at rest like everything personal."""

    def __init__(self, pool: asyncpg.Pool, cipher: Cipher) -> None:
        self._pool = pool
        self._cipher = cipher

    async def append(self, surface: str, direction: str, text: str, *, exchange: str = "") -> None:
        scope = current_scope()
        if scope and (surface != scope.surface or surface == "whatsapp"):
            return
        key = scope_key()
        exchange = exchange if key else ""
        async with self._pool.acquire() as conn, conn.transaction():
            await guard_write(conn)
            row = await conn.fetchrow(
                "INSERT INTO chat_messages (direction, payload_enc,"
                " surface_token, key_version, scope_token, exchange_token)"
                " VALUES ($1, $2, $3, $4, $5, $6) RETURNING id",
                direction,
                b"",  # placeholder until the id exists; replaced below, same transaction
                self._cipher.blind_token("source", surface),
                self._cipher.key_id,
                self._cipher.blind_token("chat.scope", key) if key else None,
                self._cipher.blind_token("chat.exchange", key + exchange) if exchange else None,
            )
            blob = self._cipher.encrypt_json(
                {"text": text, "surface": surface, "scope": key, "exchange": exchange},
                aad=f"chat_messages:payload_enc:{row['id']}",
            )
            await conn.execute(
                "UPDATE chat_messages SET payload_enc = $1 WHERE id = $2",
                blob,
                row["id"],
            )

    async def recent(self, limit: int = 50, *, scoped: bool = False) -> list[dict[str, Any]]:
        key = scope_key()
        if scoped and not key:
            return []
        rows = await self._pool.fetch(
            "SELECT id, direction, created_at, payload_enc"
            " FROM chat_messages"
            + (" WHERE scope_token = $2" if scoped else "")
            + " ORDER BY id DESC LIMIT $1",
            limit,
            *([self._cipher.blind_token("chat.scope", key)] if scoped else []),
        )
        out: list[dict[str, Any]] = []
        for row in reversed(rows):  # oldest first for display
            try:
                payload = self._cipher.decrypt_json(
                    row["payload_enc"], aad=f"chat_messages:payload_enc:{row['id']}"
                )
            except Exception:
                continue
            if scoped and not eligible(payload.get("scope")):
                continue
            out.append(
                {
                    "surface": str(payload.get("surface", "")),
                    "direction": row["direction"],
                    "text": payload.get("text", ""),
                    "at": row["created_at"].isoformat(),
                    **({"exchange": payload.get("exchange", "")} if scoped else {}),
                }
            )
        return out
