"""Typed outcomes shared by trusted adapters, the loop and background workers."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..memory.evidence import Passage

from ..message_catalog import render

OK, EMPTY, PENDING = "ok", "empty", "pending"
REFUSED, UNAVAILABLE, ERROR = "refused", "unavailable", "error"
PARTIAL, UNCERTAIN = "partial", "uncertain"
FAILURES = frozenset({REFUSED, UNAVAILABLE, ERROR, PARTIAL, UNCERTAIN})
STATUSES = (OK, EMPTY, PENDING, *FAILURES)
_RECOVERY = {
    "malformed": (True, "regenerate", "Return one complete object with valid types."),
    "correlation": (True, "regenerate", "Use fresh call IDs from the last valid round."),
    "missing": (True, "correct", "Supply the missing field or ask for it."),
    "unexpected": (True, "correct", "Remove the extra field only if the action stays the same."),
    "type": (True, "correct", "Use the required field type."),
    "value": (True, "correct", "Check the supplied value and units."),
    "conflict": (True, "correct", "Correct the conflicting fields together."),
    "ambiguous": (False, "ask", "Ask the owner to clarify the target."),
    "not_loaded": (True, "load", "Load the action and wait for the next offer."),
    "unknown_tool": (True, "search", "Search for an available action."),
    "unsupported": (False, "explain", "Explain why the connection cannot perform this safely."),
    "skipped": (True, "observe", "Wait for the prerequisite result."),
    "denied": (False, "stop", "Respect the denied action."),
    "expired": (False, "stop", "A new request needs new review."),
    "stale": (False, "refresh", "Read the current definition and request fresh review."),
    "not_found": (True, "lookup", "List current targets before choosing again."),
    "access": (False, "reconnect", "Ask the owner to restore access."),
    "capacity": (False, "narrow", "Report unfinished work and narrow the request."),
    "transient": (True, "wait", "Wait before retrying a read or a request known not to have run."),
    "rejected": (False, "explain", "Explain the service rejection."),
    "incomplete_read": (True, "continue", "Fetch the authorized remainder or narrow the request."),
    "partial_write": (False, "inspect", "Keep completed work and inspect the missing part."),
    "unconfirmed": (False, "reconcile", "Check the destination before another attempt."),
    "internal": (False, "stop", "Report the local failure without internal details."),
}


def is_queued(row):
    return (
        row.get("status") == "pending"
        and isinstance(row.get("data"), dict)
        and row["data"].get("queued") is True
        and str(row.get("operation_id", "")).startswith("write-")
    )


@dataclass(frozen=True)
class ToolOutcome:
    status: str
    message: str
    data: dict[str, Any] = field(default_factory=dict)
    receipt: dict[str, Any] | None = None
    pending_ref: int | str | None = None
    code: str = ""
    truncated: bool = False
    cursor: str | None = None
    operation_id: str | None = None
    observations: tuple[str, ...] = field(default=(), repr=False, compare=False)
    passage: Passage | None = field(default=None, repr=False, compare=False)
    # Trusted, turn-local resolver output. Never parse references from filenames,
    # model arguments, or excerpts, and never include them in the wire envelope.
    owner_files: tuple[tuple[int, str], ...] = field(default=(), repr=False, compare=False)

    matched_image_id: int | None = field(default=None, repr=False, compare=False)
    file_candidates: tuple[tuple[int, str, bool], ...] = field(
        default=(), repr=False, compare=False
    )
    contact_matches: tuple[tuple[int, int], ...] = field(default=(), repr=False, compare=False)
    ambiguous_files: tuple[int, ...] = field(default=(), repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.status not in STATUSES or not self.message.strip():
            raise ValueError("invalid tool status or empty message")
        if self.receipt is not None and (
            not self.receipt or self.status not in (OK, PARTIAL, UNCERTAIN)
        ):
            raise ValueError("invalid receipt")
        if self.status == UNCERTAIN and self.code not in ("", "unconfirmed"):
            raise ValueError("an unresolved change must be reconciled")
        if self.pending_ref is not None and self.status != PENDING:
            raise ValueError("only pending work has a pending reference")
        if self.code and (not self.is_error or self.code not in _RECOVERY):
            raise ValueError("invalid recovery code")

    @property
    def is_error(self) -> bool:
        return self.status in FAILURES

    @property
    def effect(self) -> str:
        if self.status == UNCERTAIN:
            return "unknown"
        if self.receipt:
            return PARTIAL if self.status == PARTIAL else "confirmed"
        return "none"

    def envelope(self, call_id: str) -> dict[str, Any]:
        view = {
            "call_id": call_id,
            "status": self.status,
            "effect": self.effect,
            "message": self.message,
            "data": self.data,
            "truncated": self.truncated,
        }
        if self.operation_id or self.effect != "none" or self.status == PENDING:
            view["operation_id"] = self.operation_id or (
                f"approval-{self.pending_ref}" if self.pending_ref is not None else call_id
            )
        if self.receipt:
            view["receipt"] = self.receipt
        if self.cursor:
            view["cursor"] = self.cursor
        if self.status == PENDING:
            view.update(pending_ref=self.pending_ref, next="wait")
        if self.is_error:
            code = (
                self.code
                or {
                    REFUSED: "denied",
                    UNAVAILABLE: "access",
                    ERROR: "internal",
                    PARTIAL: "partial_write" if self.receipt else "incomplete_read",
                    UNCERTAIN: "unconfirmed",
                }[self.status]
            )
            retryable, step, hint = _RECOVERY[code]
            error = {"code": code, "retryable": retryable, "next": step, "hint": hint}
            if "field" in self.data:
                error["path"] = self.data["field"]
            view["error"] = error
        return view

    @classmethod
    def from_record(cls, entry: dict) -> ToolOutcome:
        return cls(
            entry.get("status") or (ERROR if entry.get("is_error") else OK),
            entry.get("result") or entry.get("message") or "No visible results.",
            data=entry.get("data", {}),
            receipt=entry.get("receipt"),
            pending_ref=entry.get("pending_ref"),
            code=(entry.get("error") or {}).get("code", ""),
            truncated=entry.get("truncated", False),
            cursor=entry.get("cursor"),
            operation_id=entry.get("operation_id"),
        )

    @classmethod
    def ok(cls, message: str, **data: Any) -> ToolOutcome:
        return cls(OK, message, data)

    @classmethod
    def confirmed(cls, message: str, **receipt: Any) -> ToolOutcome:
        return cls(OK, message, receipt=receipt)

    @classmethod
    def uncertain(cls, receipt: dict | None = None) -> ToolOutcome:
        return cls(UNCERTAIN, render("results.uncertain"), receipt=receipt)

    @classmethod
    def empty(cls, message: str, **data: Any) -> ToolOutcome:
        return cls(EMPTY, message, data)

    @classmethod
    def refused(cls, message: str, **data: Any) -> ToolOutcome:
        return cls(REFUSED, message, data, code="value" if "field" in data else "denied")

    @classmethod
    def pending(
        cls, message: str, pending_ref: int | str | None = None, **data: Any
    ) -> ToolOutcome:
        return cls(PENDING, message, data, pending_ref=pending_ref)

    @classmethod
    def unavailable(cls, message: str, **data: Any) -> ToolOutcome:
        return cls(UNAVAILABLE, message, data)

    @classmethod
    def error(cls, message: str, **data: Any) -> ToolOutcome:
        return cls(ERROR, message, data)

    @classmethod
    def coerce(cls, result: Any) -> ToolOutcome:
        if isinstance(result, ToolOutcome):
            return result
        text = (
            result
            if isinstance(result, str)
            else json.dumps(result, ensure_ascii=False, default=str)
        )
        payload = result
        if isinstance(result, dict):
            if result.get("successful") is False:
                return cls(ERROR, text, code="rejected")
            if result.get("successful") is True:
                payload = result.get("data")
                if isinstance(payload, dict):
                    if payload.get("incomplete_results") is True:
                        return cls(PARTIAL, text)
                    cursor = payload.get("next_page_token")
                    if isinstance(cursor, str) and cursor:
                        return cls(OK, text, cursor=cursor)
        if (
            payload in (None, [], {})
            or not text.strip()
            or (
                isinstance(payload, dict)
                and any(
                    payload.get(k) == []
                    for k in (
                        "messages",
                        "events",
                        "files",
                        "issues",
                        "pull_requests",
                        "notifications",
                        "items",
                    )
                )
                and not payload.get("next_page_token")
            )
        ):
            return cls.empty(text if text.strip() else "No visible results.")
        return cls.ok(text)
