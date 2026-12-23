"""Turn-local encrypted read remainders and byte limits on model-visible envelopes."""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import asdict, replace
from functools import cached_property

from ..config import AgentConfig
from ..llm.base import ProviderError
from ..llm.types import Message, ToolResult
from ..memory.crypto import KEY_BYTES, Cipher
from ..message_catalog import render
from .result import ToolOutcome


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _splitter(outcome):
    structured = bool(outcome.data)
    if structured:
        root = outcome.data
    else:
        try:
            root = json.loads(outcome.message)
        except ValueError:
            return outcome.message, lambda text: replace(outcome, message=text)

    def locate(value):
        if isinstance(value, list) and value:
            return value, lambda rows: rows
        if isinstance(value, dict):
            messages = value.get("messages")
            if (
                isinstance(messages, list)
                and len(messages) == 1
                and isinstance(messages[0], dict)
                and isinstance(messages[0].get("body"), str)
            ):
                return messages[0]["body"], lambda text: {
                    **value,
                    "messages": [{**messages[0], "body": text}],
                }
            for key, child in value.items():
                if key in ("text", "body", "content") and isinstance(child, str):
                    return child, lambda text, key=key: {**value, key: text}
            for key, child in value.items():
                if isinstance(child, (list, dict)):
                    found = locate(child)
                    if found:
                        items, rebuild = found
                        return items, lambda part, key=key, rebuild=rebuild: {
                            **value,
                            key: rebuild(part),
                        }
        return None

    found = locate(root)
    if not found:
        return None
    items, rebuild = found

    def make(part):
        record = rebuild(part)
        if structured:
            return replace(outcome, data=record)
        return replace(outcome, message=_json(record))

    return items, make


class ResultPages:
    def __init__(self, limits: AgentConfig):
        self.limits = limits
        self.reads: dict[str, tuple[float, ToolOutcome]] = {}
        self.remaining: dict[str, tuple[float, bytes]] = {}

    @cached_property
    def cipher(self):
        # Only an actual remainder needs a key, always local to this turn.
        return Cipher(secrets.token_bytes(KEY_BYTES))

    def lookup(self, key: str, refresh: bool) -> ToolOutcome | None:
        hit = self.reads.pop(key, None)
        if hit and not refresh and time.monotonic() < hit[0]:
            self.reads[key] = hit
            return hit[1]
        return None

    def remember(self, key: str, outcome: ToolOutcome):
        if outcome.status in ("ok", "empty") and not (
            outcome.cursor or outcome.truncated or outcome.receipt or outcome.operation_id
        ):
            self.reads[key] = (time.monotonic() + self.limits.result_lifetime_seconds, outcome)

    def prune(self, history):
        # Never resurrect content removed by the history budget.
        if not self.reads:
            return
        visible = {id(r.outcome) for m in history if m.role == "tool" for r in m.blocks}
        self.reads = {k: v for k, v in self.reads.items() if id(v[1]) in visible}

    def resume(self, token: str, scope: str, call_id: str) -> ToolOutcome:
        try:
            expires, blob = self.remaining[token]
            if time.monotonic() < expires:
                outcome = ToolOutcome(**self.cipher.decrypt_json(blob, scope + token))
                del self.remaining[token]
                return self.page(call_id, outcome, scope, expires)
            del self.remaining[token]
        except Exception:
            pass
        return ToolOutcome(
            "refused", render("results.expired", locale=self.limits.locale), code="expired"
        )

    def page(self, call_id: str, outcome: ToolOutcome, scope: str, expires=None) -> ToolOutcome:
        def fits(item):
            return len(_json(item.envelope(call_id)).encode()) <= min(
                self.limits.result_bytes, self.limits.total_result_bytes
            )

        if outcome.status != "ok" or outcome.receipt or fits(outcome):
            return outcome
        failure = ToolOutcome(
            "error",
            render("results.narrow", locale=self.limits.locale),
            code="capacity",
            truncated=True,
        )
        if outcome.data:
            try:
                payload = json.loads(outcome.message)
            except ValueError:
                payload = None
            if isinstance(payload, dict) and payload.get("data", payload) == outcome.data:
                outcome = replace(
                    outcome, message=render("results.page", locale=self.limits.locale)
                )
                if fits(outcome):
                    return outcome
        split = _splitter(outcome)
        if not split:
            return failure
        items, make = split
        token = secrets.token_urlsafe()

        def preview(n):
            return replace(make(items[:n]), truncated=True, cursor=token)

        lo, hi = 0, min(len(items) - 1, self.limits.result_bytes)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if fits(preview(mid)):
                lo = mid
            else:
                hi = mid - 1
        if lo <= 0:
            return failure
        try:
            blob = self.cipher.encrypt_json(asdict(make(items[lo:])), scope + token)
            self.remaining[token] = (
                expires or time.monotonic() + self.limits.result_lifetime_seconds,
                blob,
            )
        except Exception:
            return failure
        return preview(lo)


def fit_history(history: list[Message], limits: AgentConfig) -> None:
    """Keep call pairing, statuses and receipts intact, dropping older payloads first."""
    total = 0
    candidates = []
    for i, message in enumerate(history):
        if message.role != "tool":
            continue
        for j, result in enumerate(message.blocks):
            size = len(result.model_content().encode())
            total += size
            candidates.append((result.is_error or bool(result.outcome.receipt), i, j, result, size))
    for _, i, j, result, size in sorted(candidates):
        if total <= limits.total_result_bytes and size <= limits.result_bytes:
            continue
        outcome = replace(
            result.outcome,
            message=render("results.omitted", locale=limits.locale),
            data={},
            truncated=True,
        )
        smaller = ToolResult.from_outcome(result.tool_call_id, result.name, outcome)
        reduced = len(smaller.model_content().encode())
        if min(reduced, size) > limits.result_bytes:
            raise ProviderError("A required result cannot fit the configured budget.")
        if reduced < size:
            total -= size - reduced
            blocks = history[i].blocks.copy()
            blocks[j] = smaller
            history[i] = replace(history[i], blocks=blocks)
    if total > limits.total_result_bytes:
        raise ProviderError("Required tool results exceed the configured budget.")
