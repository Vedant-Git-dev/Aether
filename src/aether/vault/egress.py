"""Keep private vault work and its descendants off generic outbound paths."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from .errors import VaultProtocolError

_private_work = ContextVar("aether_private_work", default=False)
_chat_adapter = ContextVar("aether_chat_adapter", default=None)


@contextmanager
def private_work() -> Iterator[None]:
    token = _private_work.set(True)
    try:
        yield
    finally:
        _private_work.reset(token)


def require_unscoped() -> None:
    if _private_work.get():
        raise VaultProtocolError("bad_scope")


@contextmanager
def bot_chat_adapter(adapter: object) -> Iterator[None]:
    token = _chat_adapter.set(adapter)
    try:
        yield
    finally:
        _chat_adapter.reset(token)


def require_model_access(adapter: object, tools: list) -> None:
    if tools or _chat_adapter.get() is not adapter:
        require_unscoped()
