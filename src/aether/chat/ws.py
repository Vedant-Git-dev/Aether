"""Encrypted conversation history for connected apps."""

from __future__ import annotations

from typing import Any

import asyncpg

from ..memory.crypto import Cipher


class ChatHistory:
    """The chat transcript, encrypted at rest like everything personal."""

    def __init__(self, pool: asyncpg.Pool, cipher: Cipher) -> None:
        self._pool = pool
        self._cipher = cipher

    async def append(self, surface: str, direction: str, text: str) -> None:
        async with self._pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "INSERT INTO chat_messages (direction, payload_enc,"
                " surface_token, key_version)"
                " VALUES ($1, $2, $3, $4) RETURNING id",
                direction,
                b"",  # placeholder until the id exists; replaced below, same transaction
                self._cipher.blind_token("source", surface),
                self._cipher.key_id,
            )
            blob = self._cipher.encrypt_json(
                {"text": text, "surface": surface},
                aad=f"chat_messages:payload_enc:{row['id']}",
            )
            await conn.execute(
                "UPDATE chat_messages SET payload_enc = $1 WHERE id = $2",
                blob,
                row["id"],
            )

    async def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = await self._pool.fetch(
            "SELECT id, direction, created_at, payload_enc"
            " FROM chat_messages ORDER BY id DESC LIMIT $1",
            limit,
        )
        out: list[dict[str, Any]] = []
        for row in reversed(rows):  # oldest first for display
            try:
                payload = self._cipher.decrypt_json(
                    row["payload_enc"], aad=f"chat_messages:payload_enc:{row['id']}"
                )
            except Exception:
                continue
            out.append(
                {
                    "surface": str(payload.get("surface", "")),
                    "direction": row["direction"],
                    "text": payload.get("text", ""),
                    "at": row["created_at"].isoformat(),
                }
            )
        return out
