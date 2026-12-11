"""The panel chat transcript and hub.

The authenticated socket lives with the vault panel ingress: it accepts a
one-use ticket for a live panel session, so no token ever rides in a query or
a header here. This module keeps the encrypted transcript and the broadcast
fan-out that the agent and the tests use.
"""

from __future__ import annotations

import logging
from typing import Any

import asyncpg
from fastapi import WebSocket

from ..memory.crypto import Cipher
from ..memory.rows import CipherRows, Rows, ScopedRows
from ..vault.scope import KeyScope

log = logging.getLogger("aether.chat")


class ChatHistory:
    """The chat transcript, encrypted at rest like everything personal."""

    def __init__(
        self, pool: asyncpg.Pool, cipher: Cipher | None, *, rows: Rows | None = None
    ) -> None:
        if (cipher is None) == (rows is None):
            raise ValueError("ChatHistory needs exactly one of cipher or rows")
        self._rows: Rows = rows if rows is not None else CipherRows(cipher)
        self._scoped = self._rows.scoped
        self._pool = pool

    @classmethod
    def scoped(cls, pool: asyncpg.Pool, scope: KeyScope, *, ver: int = 1) -> ChatHistory:
        """Explicit scoped construction. The caller owns the task and scope."""
        return cls(pool, None, rows=ScopedRows(scope, cat="memory", ver=ver))

    async def append(
        self,
        surface: str,
        direction: str,
        text: str,
        *,
        conversation: str | None = None,
        job: bytes | None = None,
        message_id: str | None = None,
        receipts: list[dict] | None = None,
    ) -> None:
        self._rows.preflight()
        async with self._pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "INSERT INTO chat_messages (direction, payload_enc,"
                " surface_token, key_version, conversation_token, vault_job_id)"
                " VALUES ($1, $2, $3, $4, $5, $6)"
                " ON CONFLICT (vault_job_id, direction) DO NOTHING RETURNING id",
                direction,
                b"",  # placeholder until the id exists; replaced below, same transaction
                self._rows.token("chat.surface", "source", surface),
                self._rows.key_version,
                self._rows.token("chat.conversation", "conversation", conversation)
                if conversation is not None
                else None,
                job,
            )
            if row is None:
                return
            blob = self._rows.seal(
                {
                    "text": text,
                    "surface": surface,
                    "conversation": conversation,
                    "message_id": message_id,
                    "receipts": receipts,
                },
                table="chat_messages",
                column="payload_enc",
                row_id=row["id"],
                aad=f"chat_messages:payload_enc:{row['id']}",
            )
            await conn.execute(
                "UPDATE chat_messages SET payload_enc = $1 WHERE id = $2",
                blob,
                row["id"],
            )

    async def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        self._rows.preflight()
        rows = await self._pool.fetch(
            "SELECT id, direction, created_at, payload_enc"
            " FROM chat_messages ORDER BY id DESC LIMIT $1",
            limit,
        )
        return self._decode(rows)

    async def conversation(
        self, identity: str, limit: int = 24, *, before_job: bytes | None = None
    ) -> list[dict[str, Any]]:
        self._rows.preflight()
        token = self._rows.token("chat.conversation", "conversation", identity)
        rows = await self._pool.fetch(
            "SELECT id, direction, created_at, payload_enc FROM chat_messages"
            " WHERE conversation_token = $1 AND ($3::bytea IS NULL OR vault_job_id <> $3)"
            " ORDER BY id DESC LIMIT $2",
            token,
            limit,
            before_job,
        )
        return self._decode(rows, identity)

    def _decode(self, rows, identity: str | None = None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in reversed(rows):  # oldest first for display
            try:
                payload = self._rows.open(
                    row["payload_enc"],
                    table="chat_messages",
                    column="payload_enc",
                    row_id=row["id"],
                    aad=f"chat_messages:payload_enc:{row['id']}",
                )
            except Exception:
                if self._scoped:
                    raise
                continue
            if identity is not None and payload.get("conversation") != identity:
                continue
            out.append(
                {
                    "surface": str(payload.get("surface", "")),
                    "direction": row["direction"],
                    "text": payload.get("text", ""),
                    "at": row["created_at"].isoformat(),
                    **(
                        {
                            "message_id": payload.get("message_id"),
                            "receipts": payload.get("receipts") or [],
                        }
                        if identity is not None
                        else {}
                    ),
                }
            )
        return out


class ChatHub:
    """Every connected web client. broadcast() fans out to all of them and
    persists the outgoing line; a dead socket drops out quietly."""

    def __init__(self, history: ChatHistory) -> None:
        self._history = history
        self._clients: set[WebSocket] = set()

    @property
    def connected(self) -> int:
        return len(self._clients)

    def connect(self, websocket: WebSocket) -> None:
        self._clients.add(websocket)

    def disconnect(self, websocket: WebSocket) -> None:
        self._clients.discard(websocket)

    async def broadcast(self, text: str, *, persist: bool = True) -> None:
        if persist:
            await self._history.append("web", "out", text)
        dead: list[WebSocket] = []
        for websocket in list(self._clients):
            try:
                await websocket.send_json({"type": "chat", "text": text})
            except Exception:
                dead.append(websocket)
        for websocket in dead:
            self.disconnect(websocket)
