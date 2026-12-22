"""The focus object: what the last turn was about.

One row per chat, keyed by a blind token over the chat reference. The state
is sealed — it names the user's people, their last offer and their last
attachment — and it exists so a later turn can resolve "it", "that", "send
then" and "the assignment" without a search.

This layer only persists and maintains the object. The deterministic
reference resolution that reads it belongs to the query router; this module
is the storage and the bounded shape, not the resolution.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg

from .crypto import Cipher
from .storage import guard_write

log = logging.getLogger("aether.memory.focus")

# The object is a working set, not a history: the last handful of people the
# turn named, the one previous offer, the one open task, and the handful of
# attachments the last turn offered (several photos arrive as one turn).
MAX_RECENT_ENTITIES = 8
MAX_RECENT_ATTACHMENTS = 4


def _optional_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


# `LEAVE` is "this turn said nothing about the field" — distinct from an
# explicit None, which clears it (the open task was closed).
LEAVE = object()


@dataclass
class FocusState:
    """The sealed contents of one focus row."""

    recent_entities: list[int] = field(default_factory=list)
    last_offer: dict[str, Any] | None = None
    open_task: dict[str, Any] | None = None
    last_attachment: dict[str, Any] | None = None
    # kept alongside `last_attachment` because older rows only carry the
    # single one; the newest attachment is always `recent_attachments[0]`
    recent_attachments: list[dict[str, Any]] = field(default_factory=list)
    updated_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    active_work: str = ""
    explicit: bool = False
    selected_at: datetime | None = None
    recent_work: list[str] = field(default_factory=list)
    anchors: list[dict[str, str]] = field(default_factory=list)
    last_exchange: str = ""

    def select(self, key: str, *, explicit=True):
        self.explicit = explicit
        self.active_work = key
        self.selected_at = datetime.now(UTC)
        self.open_task = None
        self.recent_work = [key, *(i for i in self.recent_work if i != key)][:5]

    def remove(self, key: str):
        if self.active_work == key:
            self.active_work = ""
            self.explicit = False
            self.selected_at = None
        self.recent_work = [i for i in self.recent_work if i != key]
        self.anchors = [a for a in self.anchors if a.get("work") != key]

    def target(self, quote: str):
        if quote:
            return next((a["work"] for a in self.anchors if a["reply"] == quote), "")
        if (
            self.selected_at
            and self.selected_at.tzinfo
            and timedelta(0) <= datetime.now(UTC) - self.selected_at < timedelta(hours=24)
        ):
            return self.active_work
        return ""

    def to_payload(self) -> dict[str, Any]:
        return {
            "active_work": self.active_work,
            "explicit": self.explicit,
            "selected_at": self.selected_at.isoformat() if self.selected_at else None,
            "recent_work": self.recent_work[:5],
            "anchors": self.anchors[:8],
            "last_exchange": self.last_exchange,
            "recent_entities": [int(e) for e in self.recent_entities[:MAX_RECENT_ENTITIES]],
            "last_offer": self.last_offer,
            "open_task": self.open_task,
            "last_attachment": self.last_attachment,
            "recent_attachments": self.recent_attachments[:MAX_RECENT_ATTACHMENTS],
            "updated_at": self.updated_at.isoformat(),
        }

    @classmethod
    def from_payload(cls, data: Any) -> FocusState:
        """Whatever shape an older writer left, coerced — a malformed field
        degrades to empty rather than taking a turn down."""
        if not isinstance(data, dict):
            return cls()
        entities: list[int] = []
        for item in data.get("recent_entities") or []:
            try:
                value = int(item)
            except (TypeError, ValueError):
                continue
            if value not in entities:
                entities.append(value)
        attachments: list[dict[str, Any]] = []
        for item in data.get("recent_attachments") or []:
            if isinstance(item, dict):
                attachments.append(dict(item))
        last_attachment = _dict_or_none(data.get("last_attachment"))
        if not attachments and last_attachment is not None:
            # an older row: the single attachment is the whole set
            attachments = [last_attachment]

        def text(key):
            return data[key] if isinstance(data.get(key), str) else ""

        def items(key):
            return data[key] if isinstance(data.get(key), list) else []

        return cls(
            active_work=text("active_work"),
            explicit=data.get("explicit") is True,
            selected_at=_optional_time(data.get("selected_at")),
            recent_work=[i for i in items("recent_work") if isinstance(i, str)][:5],
            anchors=[
                a
                for a in items("anchors")
                if isinstance(a, dict)
                and all(isinstance(a.get(k), str) for k in ("reply", "work", "exchange"))
            ][:8],
            last_exchange=text("last_exchange"),
            recent_entities=entities[:MAX_RECENT_ENTITIES],
            last_offer=_dict_or_none(data.get("last_offer")),
            open_task=_dict_or_none(data.get("open_task")),
            last_attachment=last_attachment or (attachments[0] if attachments else None),
            recent_attachments=attachments[:MAX_RECENT_ATTACHMENTS],
            updated_at=_optional_time(data.get("updated_at")) or datetime.now(UTC),
        )


def _dict_or_none(value: Any) -> dict[str, Any] | None:
    return dict(value) if isinstance(value, dict) else None


class Focus:
    """Database-backed store for one chat's focus object."""

    def __init__(self, pool: asyncpg.Pool, cipher: Cipher) -> None:
        self._pool = pool
        self._cipher = cipher

    def _token(self, chat_ref: str) -> bytes:
        return self._cipher.blind_token("focus", chat_ref or "")

    def _aad(self, token: bytes) -> str:
        return f"focus:state_enc:{token.hex()}"

    async def get(self, chat_ref: str, conn=None) -> FocusState | None:
        """The current state, or None when there is none (or it cannot be
        read — a lost object costs a reference, never the turn)."""
        token = self._token(chat_ref)
        row = await (conn or self._pool).fetchrow(
            "SELECT state_enc FROM focus WHERE chat_ref_token = $1", token
        )
        if row is None:
            return None
        try:
            return FocusState.from_payload(
                self._cipher.decrypt_json(row["state_enc"], aad=self._aad(token))
            )
        except Exception:
            log.warning("focus state undecryptable — treated as empty")
            return None

    async def selected(self, conn, homes):
        tokens = {self._token(home) for home in homes}
        if not tokens:
            return set()
        rows = await conn.fetch(
            "SELECT chat_ref_token,state_enc FROM focus WHERE chat_ref_token=ANY($1::bytea[])",
            list(tokens),
        )
        keys = set()
        for row in rows:
            try:
                payload = self._cipher.decrypt_json(
                    row["state_enc"], aad=self._aad(row["chat_ref_token"])
                )
                keys.add(FocusState.from_payload(payload).target(""))
            except Exception:
                log.warning("Could not read a work selection.")
        return keys

    async def save(self, chat_ref: str, state: FocusState) -> None:
        async with self._pool.acquire() as conn, conn.transaction():
            await guard_write(conn)
            await self._write(conn, chat_ref, state)

    @asynccontextmanager
    async def edit(self, conn, chat_ref):
        # Work transitions and delivery both hold the access lock. A turn
        # may not restore an earlier selection after cancellation.
        state = await self.get(chat_ref, conn) or FocusState()
        yield state
        await self._write(conn, chat_ref, state)

    async def _write(self, conn, chat_ref, state):
        token = self._token(chat_ref)
        state.updated_at = datetime.now(UTC)
        await conn.execute(
            "INSERT INTO focus (chat_ref_token, state_enc, key_version, updated_at)"
            " VALUES ($1, $2, $3, now())"
            " ON CONFLICT (chat_ref_token) DO UPDATE SET"
            " state_enc = EXCLUDED.state_enc, key_version = EXCLUDED.key_version,"
            " updated_at = now()",
            token,
            self._cipher.encrypt_json(state.to_payload(), aad=self._aad(token)),
            self._cipher.key_id,
        )

    async def record_turn(
        self,
        chat_ref: str,
        *,
        entities: list[int] | None = None,
        offer: dict[str, Any] | None = None,
        open_task: dict[str, Any] | None | object = LEAVE,
        attachment: dict[str, Any] | None = None,
        attachments: list[dict[str, Any]] | None = None,
        exchange: str = "",
        reply_ref: str = "",
        quote: str = "",
        selection=None,
        work=None,
        text="",
    ) -> FocusState:
        """Fold one finished turn into the object.

        The people the turn named are merged to the front (newest first,
        capped). The offer and the attachments replace their previous value
        only when this turn produced one, so a turn that said nothing about
        the attachment does not erase it; `attachments` replaces the whole
        set (the several photos of one turn), while the older single
        `attachment` is folded in at the front. `open_task` is `LEAVE` when
        the turn did not resolve it, and an explicit value (including None,
        when nothing is open) otherwise.
        """
        if work and work.enabled:
            from .access import revision

            async with self._pool.acquire() as conn, conn.transaction():
                rev, controls = await work.access.read(conn)
                if rev != revision() or controls.restricted:
                    return FocusState()
                async with self.edit(conn, chat_ref) as state:
                    if selection is not False and state.selected_at != selection:
                        return state
                    if (
                        controls.allows("local")
                        and exchange
                        and reply_ref
                        and selection is not False
                    ):
                        key = await work.anchor(conn, chat_ref, state, quote, text)
                        state.explicit = False
                        state.last_exchange = exchange
                        anchor = {"exchange": exchange, "reply": reply_ref, "work": key}
                        state.anchors = [
                            anchor,
                            *(a for a in state.anchors if a["reply"] != reply_ref),
                        ][:8]
                    self._merge(
                        state,
                        entities,
                        offer,
                        None if state.target("") else open_task,
                        attachment,
                        attachments,
                    )
                    return state
        state = await self.get(chat_ref) or FocusState()
        self._merge(state, entities, offer, open_task, attachment, attachments)
        await self.save(chat_ref, state)
        return state

    @staticmethod
    def _merge(state, entities, offer, open_task, attachment, attachments):
        if entities:
            merged: list[int] = []
            for entity_id in list(entities) + list(state.recent_entities):
                try:
                    value = int(entity_id)
                except (TypeError, ValueError):
                    continue
                if value not in merged:
                    merged.append(value)
            state.recent_entities = merged[:MAX_RECENT_ENTITIES]
        if offer is not None:
            state.last_offer = offer
        if attachments is not None:
            kept: list[dict[str, Any]] = []
            for item in attachments:
                if isinstance(item, dict):
                    kept.append(dict(item))
            state.recent_attachments = kept[:MAX_RECENT_ATTACHMENTS]
            state.last_attachment = state.recent_attachments[0] if kept else None
        elif attachment is not None:
            state.last_attachment = attachment
            existing = [item for item in state.recent_attachments if item != attachment]
            state.recent_attachments = [attachment, *existing][:MAX_RECENT_ATTACHMENTS]
        if open_task is not LEAVE:
            state.open_task = open_task  # type: ignore[assignment]
