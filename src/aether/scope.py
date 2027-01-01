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
from dataclasses import dataclass, replace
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

    def history_key(self, rev):
        """Only after verification of the enrolled destination and history consent."""
        if self.surface != "whatsapp":
            return self.key
        return (
            replace(self, generation=f"owner-chat-v1:{rev}", permission=0).key
            if self.work_key
            else ""
        )

    @cached_property
    def work_key(self) -> str:
        """An objective belongs to the enrolled owner, not a transport lease."""
        if self.surface != "whatsapp":
            return self.key
        if not self.link or not self.owner or not self.account or self.owner != self.conversation:
            return ""
        return replace(self, generation="owner-work-v1", permission=0).key


class AccessChanged(Exception):
    """Stop rather than retry an answer under a different binding."""


_owner_history = ContextVar("whatsapp_owner_history", default=False)
_plain_delivery = ContextVar("plain_delivery", default=False)
_model: ContextVar[bool] = ContextVar("model_context", default=False)
_binding: ContextVar[RecallScope | None] = ContextVar("chat_binding", default=None)
_scope: ContextVar[RecallScope | None] = ContextVar("recall_scope", default=None)
_check: ContextVar[Callable[[], Awaitable[bool]] | None] = ContextVar("scope_check", default=None)


def plain_delivery() -> bool:
    return _plain_delivery.get()


def current_scope() -> RecallScope | None:
    return _scope.get()


def bound_scope() -> RecallScope | None:
    """The live request identity, even during an upload-scope read."""
    return _binding.get()


def work_key() -> str:
    scope = bound_scope()
    return scope.work_key if scope else ""


def scope_key() -> str:
    scope = current_scope()
    return scope.key if scope else ""


@contextmanager
def use_scope(
    scope: RecallScope | None,
    check: Callable[[], Awaitable[bool]] | None = None,
    *,
    plain_delivery: bool = False,
    whatsapp_history: bool = False,
) -> Iterator[None]:
    active = _model.set(True)
    binding = _binding.set(scope)
    token = _scope.set(scope)
    guard = _check.set(check)
    plain = _plain_delivery.set(plain_delivery)
    history = _owner_history.set(whatsapp_history)
    try:
        yield
    finally:
        _owner_history.reset(history)
        _plain_delivery.reset(plain)
        _check.reset(guard)
        _scope.reset(token)
        _binding.reset(binding)
        _model.reset(active)


@contextmanager
def upload_scope():
    """Use the link's lifetime for owner files, not the current socket lease.

    Both lease and permission counters rotate on reconnect. Keep the live
    guard for those checks; persist only across the same account, owner,
    conversation and enrolled link. Never change the general chat scope.
    """
    current = current_scope()
    if not current or current.surface != "whatsapp":
        yield
        return
    token = _scope.set(replace(current, generation="owner-files-v1", permission=0))
    try:
        yield
    finally:
        _scope.reset(token)


def whatsapp_history_key() -> str:
    """Bind saved dialogue to enrollment, not a renewable socket lease.

    The live guard still checks both rotating counters. Never grant this
    longer-lived key to ordinary scope users, jobs or unverified chat reads.
    """
    scope = current_scope()
    rev = revision()
    if (
        not _owner_history.get()
        or not scope
        or scope.surface != "whatsapp"
        or not scope.link
        or scope.owner != scope.conversation
        or not scope.owner
        or not scope.account
        or rev is None
        or _check.get() is None
    ):
        return ""
    return scope.history_key(rev)


async def require_access() -> None:
    check = _check.get()
    if check is not None and not await check():
        raise AccessChanged


def in_model_context() -> bool:
    return _model.get()


def eligible(key: str | None, *, owner_wide: bool = False) -> bool:
    return key == scope_key() if key else owner_wide


UPLOAD_CHANNELS = {"telegram": "telegram", "whatsapp_upload": "whatsapp"}


def shared_upload(source, key, *, panel=False):
    """Only explicit owner uploads can cross private channel boundaries."""
    channel = UPLOAD_CHANNELS.get(source)
    if not channel:
        return False
    if panel:
        return True
    scope = bound_scope()
    if not (
        scope
        and scope.account
        and scope.owner
        and scope.owner == scope.conversation
        and scope.work_key
        and scope.surface in UPLOAD_CHANNELS.values()
    ):
        return False
    # Within the source channel keep the existing account and link checks.
    return scope.surface != channel or (source == "telegram" and not key)


def visible_upload(event):
    """For file retrieval only. General chat and memory lookups stay scoped."""
    return visible_event(event) or shared_upload(event.source, event.meta.get("scope"))


def visible_event(event) -> bool:
    return eligible(
        event.meta.get("scope"),
        owner_wide=not in_model_context() or owner_source(event.source, event.kind),
    )


def owner_source(source, kind=""):
    # Keep historical Discord rows private even after removal of the connector.
    return (
        bool(source)
        and source not in {"telegram", "discord", "whatsapp", "whatsapp_upload", "delivery"}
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
