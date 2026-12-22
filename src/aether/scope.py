"""Conversation visibility is independent of permission to act. Keys belong only
inside sealed records or domain-separated blind indexes. No scope means no
private context, including in workers spawned outside a conversation.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import cached_property

from .memory.access import revision


@dataclass(frozen=True, repr=False)
class RecallScope:
    surface: str
    owner: str
    account: str
    conversation: str
    generation: str
    link: int = 0
    permission: int = 0

    @cached_property
    def key(self) -> str:
        material = json.dumps(
            [
                "private-owner-v1",
                self.surface,
                self.owner,
                self.account,
                self.conversation,
                self.generation,
                self.link,
                self.permission,
            ],
            separators=(",", ":"),
        )

        return hashlib.sha256(material.encode()).hexdigest()


class AccessChanged(Exception):
    """Stop rather than retry an answer under a different binding."""


_plain_delivery = ContextVar("plain_delivery", default=False)
_model: ContextVar[bool] = ContextVar("model_context", default=False)
_scope: ContextVar[RecallScope | None] = ContextVar("recall_scope", default=None)
_check: ContextVar[Callable[[], Awaitable[bool]] | None] = ContextVar("scope_check", default=None)


def plain_delivery() -> bool:
    return _plain_delivery.get()


def current_scope() -> RecallScope | None:
    return _scope.get()


def scope_key() -> str:
    scope = current_scope()
    return scope.key if scope else ""


@contextmanager
def use_scope(
    scope: RecallScope | None,
    check: Callable[[], Awaitable[bool]] | None = None,
    *,
    plain_delivery: bool = False,
) -> Iterator[None]:
    active = _model.set(True)
    token = _scope.set(scope)
    guard = _check.set(check)
    plain = _plain_delivery.set(plain_delivery)
    try:
        yield
    finally:
        _plain_delivery.reset(plain)
        _check.reset(guard)
        _scope.reset(token)
        _model.reset(active)


async def require_access() -> None:
    check = _check.get()
    if check is not None and not await check():
        raise AccessChanged


def in_model_context() -> bool:
    return _model.get()


def eligible(key: str | None, *, owner_wide: bool = False) -> bool:
    return key == scope_key() if key else owner_wide


def visible_event(event) -> bool:
    return eligible(
        event.meta.get("scope"),
        owner_wide=not in_model_context() or owner_source(event.source, event.kind),
    )


def owner_source(source, kind=""):
    return (
        bool(source)
        and source not in {"telegram", "discord", "whatsapp", "delivery"}
        and kind != "chat_message"
    )


def visible_record(record: dict) -> bool:
    if revision() is not None and record.get("memory_revision", 0) != revision():
        return False
    return eligible(record.get("scope"), owner_wide=not in_model_context())


def chunk_scope(meta: dict) -> str:
    return meta.get("scope") or (
        "" if owner_source(meta.get("source"), meta.get("kind")) else "legacy"
    )


def visible_chunk(key: str) -> bool:
    return eligible(key, owner_wide=True) or (key == "legacy" and not in_model_context())
