"""Mail read filtering: the Gmail allowlist, enforced on the results
themselves.

ingest() drops non-allowlisted senders before storage, but a bulk read
(`gmail__list_messages` — the model's own calls and the 5-minute poll)
answers with a whole inbox at once, senderless from ingest's point of
view. This filter sits on the
tool-result paths instead: it walks the returned message batch and keeps
only what the user's Gmail list and the cross-app bucket allow — mail from
an allowlisted sender, mail the user sent to an allowlisted person, and
self-addressed mail (from me to me), which needs no knowledge of the
account's own address to recognize.

Drops are silent to Aether — the model never sees the removed messages —
and the only trace is one audit row naming the count. Sender addresses
never reach the audit log.
"""

from __future__ import annotations

import json
import re
from typing import Any

from ..authz.audit import AuditLog
from ..config import ContactsConfig
from ..memory.entities import Sender
from ..memory.events import is_allowlisted

# 'Display Name <addr@example.com>' or a bare address — one shape reader
_ADDRESS_IN_ANGLE = re.compile(r"<([^<>@\s]+@[^<>\s]+)>")


def _addresses(value: Any) -> list[str]:
    """Pull the bare addresses out of a sender/to field, which arrives as
    'Name <addr>', a bare address, a comma-separated run of either — and
    any of those can be a list."""
    parts = value if isinstance(value, list) else [value]
    out: list[str] = []
    for part in parts:
        if not isinstance(part, str):
            continue
        for piece in part.split(","):
            found = _ADDRESS_IN_ANGLE.search(piece)
            addr = (found.group(1) if found else piece).strip().lower()
            if "@" in addr and addr not in out:
                out.append(addr)
    return out


class MailAllowlist:
    """Filters gmail tool results down to the allowlisted people."""

    def __init__(self, contacts: ContactsConfig, audit: AuditLog) -> None:
        self._contacts = contacts
        self._audit = audit

    async def filter_result(self, name: str, result: str | dict) -> str | dict:
        """Filter both provider envelopes and structured mail data before use."""
        if not name.startswith(("gmail__", "email__")):
            return result
        if not self._armed():
            return result
        try:
            envelope = json.loads(result) if isinstance(result, str) else result
        except (json.JSONDecodeError, TypeError):
            envelope = None
        data = envelope.get("data", envelope) if isinstance(envelope, dict) else None
        messages = data.get("messages") if isinstance(data, dict) else None
        if not isinstance(messages, list):
            if name not in {
                "gmail__list_messages",
                "gmail__get_message",
                "email__list_messages",
                "email__get_message",
            }:
                return result
            if not result:
                return result
            empty = {"messages": []}
            return json.dumps({"data": empty}) if isinstance(result, str) else empty
        kept = [m for m in messages if self._keep(m)]
        dropped = len(messages) - len(kept)
        # the note rides the result itself, so the model can tell the user
        # their mail is always filtered — the same plain words every turn,
        # instead of results that look complete when they aren't
        note = "these results are filtered by the Gmail allowlist"
        if dropped:
            verb = "was" if dropped == 1 else "were"
            note += f" — {dropped} message{'' if dropped == 1 else 's'} not on it {verb} left out"
            await self._audit.append(
                actor="system",
                tool_name=name,
                decision="filtered",
                params={"messages_kept": len(kept), "messages_dropped": dropped},
                outcome=(
                    f"dropped {dropped} message{'' if dropped == 1 else 's'}"
                    " not on the Gmail allowlist"
                ),
            )
        filtered = {"messages": kept, "allowlist_note": note}
        for key in ("next_page_token", "incomplete_results"):
            if key in data:
                filtered[key] = data[key]
        if data is not envelope:
            filtered = {"successful": envelope.get("successful") is True, "data": filtered}
        return json.dumps(filtered, ensure_ascii=False) if isinstance(result, str) else filtered

    def _armed(self) -> bool:
        """Whether the allowlist actually bites for gmail — a probe through
        the same precedence _keep uses (the app's own switch, else the
        section default), so "off" never claims its results are filtered
        and "enforce" never hides that it is."""
        return not is_allowlisted(
            self._contacts, "gmail", Sender(platform="email", handle="probe@aether.invalid")
        )

    def _keep(self, message: Any) -> bool:
        """The user's mail rule: keep self-addressed mail, mail from an
        allowlisted sender, and mail the user sent to an allowlisted
        person; everything else goes."""
        if not isinstance(message, dict):
            return False
        sender_addrs = _addresses(message.get("sender") or message.get("from"))
        to_addrs = _addresses(message.get("to") or message.get("recipient"))
        if not sender_addrs and not to_addrs:
            return False
        if any(s in to_addrs for s in sender_addrs):
            return True  # from me to me
        # from an allowlisted sender, or mail the user sent an allowlisted person
        return any(
            is_allowlisted(self._contacts, "gmail", Sender(platform="email", handle=a))
            for a in sender_addrs + to_addrs
        )
