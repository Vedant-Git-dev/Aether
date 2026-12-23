"""Persisted, user-editable agent behavior settings.

Chat personality and standing background directions are independent encrypted fields.
"""

from __future__ import annotations

from typing import Annotated
from urllib.parse import urlsplit

import asyncpg
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from ..memory.crypto import Cipher

MAX_PERSONALITY_CHARS = 4000
_AAD = "agent_settings:personality_enc:1"


_DIRECTIONS_AAD = "agent_settings:responsibilities_enc:1"
PublicQuery = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)]


class Responsibility(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    text: str = Field(min_length=1, max_length=4000)
    searches: list[PublicQuery] = Field(default_factory=list, max_length=8)
    apps: bool = Field(default=True, strict=True)
    pages: list[
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1024)]
    ] = Field(default_factory=list, max_length=8)
    paused: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def sources(self):
        for address in self.pages:
            page = urlsplit(address)
            if (
                page.scheme != "https"
                or not page.hostname
                or page.username is not None
                or page.fragment
                or any(c.isspace() for c in address)
            ):
                raise ValueError("Use a public HTTPS page without credentials or fragments.")
        if not self.apps and not self.searches and not self.pages:
            raise ValueError("Choose at least one source.")
        return self


class Directions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[Responsibility] = Field(max_length=8)


class AgentSettings:
    """Single-row store: one owner, one personality block."""

    def __init__(self, pool: asyncpg.Pool, cipher: Cipher) -> None:
        self._pool = pool
        self._cipher = cipher

    async def get_personality(self) -> str:
        row = await self._pool.fetchrow("SELECT personality_enc FROM agent_settings WHERE id = 1")
        if row is None or row["personality_enc"] is None:
            return ""
        try:
            data = self._cipher.decrypt_json(row["personality_enc"], aad=_AAD)
        except Exception:
            return ""
        return str(data.get("text", "")) if isinstance(data, dict) else ""

    async def set_personality(self, text: str) -> str:
        text = text.strip()[:MAX_PERSONALITY_CHARS]
        blob = self._cipher.encrypt_json({"text": text}, aad=_AAD)
        await self._pool.execute(
            "INSERT INTO agent_settings (id, personality_enc, updated_at)"
            " VALUES (1, $1, now())"
            " ON CONFLICT (id) DO UPDATE SET personality_enc = $1, updated_at = now()",
            blob,
        )
        return text

    async def responsibilities(self) -> Directions:
        blob = await self._pool.fetchval(
            "SELECT responsibilities_enc FROM agent_settings WHERE id = 1"
        )
        if not blob:
            return Directions(items=[])
        return Directions.model_validate(self._cipher.decrypt_json(blob, aad=_DIRECTIONS_AAD))

    async def set_responsibilities(self, directions: Directions) -> None:
        blob = (
            self._cipher.encrypt_json(directions.model_dump(), aad=_DIRECTIONS_AAD)
            if directions.items
            else None
        )
        await self._pool.execute(
            """INSERT INTO agent_settings (id, responsibilities_enc) VALUES (1, $1)
            ON CONFLICT (id) DO UPDATE SET responsibilities_enc = EXCLUDED.responsibilities_enc, updated_at = now()""",
            blob,
        )

    async def add_responsibility(self, item: Responsibility) -> bool:
        """Merge an owner request with any intervening edits; never replace the list."""
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(
                "INSERT INTO agent_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING"
            )
            blob = await conn.fetchval(
                "SELECT responsibilities_enc FROM agent_settings WHERE id=1 FOR UPDATE"
            )
            directions = (
                Directions.model_validate(self._cipher.decrypt_json(blob, aad=_DIRECTIONS_AAD))
                if blob
                else Directions(items=[])
            )
            if len(directions.items) >= 8 or any(
                existing.text == item.text for existing in directions.items
            ):
                return False
            directions.items.append(item)
            await conn.execute(
                "UPDATE agent_settings SET responsibilities_enc=$1, updated_at=now() WHERE id=1",
                self._cipher.encrypt_json(directions.model_dump(), aad=_DIRECTIONS_AAD),
            )
            return True
