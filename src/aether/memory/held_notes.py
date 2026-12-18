from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Protocol

from .storage import SealedStore, delete_held_notes, held_note_rows

log = logging.getLogger("aether.memory.held_notes")


@dataclass(frozen=True)
class HeldNote:
    id: int
    text: str
    destinations: dict | None = None


class HeldNotes(Protocol):
    async def hold(self, text: str, destinations: dict | None = None) -> None: ...
    async def pending(self, limit: int = 100) -> list[HeldNote]: ...
    async def release(self, note_ids: list[int]) -> None: ...


class MemoryHeldNotes:
    def __init__(self) -> None:
        self._rows: dict[int, HeldNote] = {}
        self._next_id = 1

    async def hold(self, text: str, destinations: dict | None = None) -> None:
        self._rows[self._next_id] = HeldNote(self._next_id, text, destinations)
        self._next_id += 1

    async def pending(self, limit: int = 100) -> list[HeldNote]:
        return list(self._rows.values())[:limit]

    async def release(self, note_ids: list[int]) -> None:
        for note_id in note_ids:
            self._rows.pop(note_id, None)


class DbHeldNotes:
    def __init__(self, pool: Any, cipher: Any) -> None:
        self._pool = pool
        self._sealed = SealedStore(pool, cipher)

    async def hold(self, text: str, destinations: dict | None = None) -> None:
        await self._sealed.insert(
            "held_notes", sealed={"body_enc": {"text": text, "destinations": destinations}}
        )

    async def pending(self, limit: int = 100) -> list[HeldNote]:
        rows = await held_note_rows(self._pool, limit)
        return [self.open_body(row) for row in rows]

    async def release(self, note_ids: list[int]) -> None:
        if note_ids:
            await delete_held_notes(self._pool, list(note_ids))

    def open_body(self, row: Any) -> HeldNote:
        try:
            body = self._sealed.unseal(
                row["body_enc"], table="held_notes", column="body_enc", row_id=row["id"]
            )
        except Exception:
            log.warning("held note %s undecryptable, released without sending", row["id"])
            body = ""
        if isinstance(body, dict):
            return HeldNote(row["id"], body["text"], body.get("destinations"))
        return HeldNote(row["id"], body if isinstance(body, str) else "")
