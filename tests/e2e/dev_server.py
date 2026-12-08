"""A real Aether web app wired to in-memory fakes instead of Postgres.

This is what the E2E tests drive with a real browser, and what a developer
can run by hand to click through the frontend without setting up a database:

    python tests/e2e/dev_server.py

Every fake here implements exactly the surface the real store classes do
(same methods, same return shapes) — routes.py and the frontend can't tell
the difference. Not a mock of the HTTP layer: the real FastAPI app, the
real routers, the real static files, just a fake persistence layer.
"""

from __future__ import annotations

import base64
import hmac
import secrets
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from re import compile as _re_compile

from fastapi import FastAPI, Request, Response, WebSocket
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, TypeAdapter, ValidationError

from aether.agent.traces import Trace
from aether.api import router as api_router
from aether.api.headers import PrivateNoStore
from aether.authz.approvals import PENDING, Approval
from aether.config import (
    AppConfig,
    AppContacts,
    AuthzConfig,
    AuthzRule,
    ContactRule,
    ContactsConfig,
    LLMConfig,
    MCPServerConfig,
    MessagingConfig,
    PlatformToggle,
    Settings,
    TransportConfig,
)
from aether.config_store import apply_note
from aether.connectors.base import InboundMessage
from aether.memory.entities import Entity, EntityNote
from aether.memory.events import Event
from aether.proactive import ProactiveTask
from aether.providers.types import ConnectResult, ProviderConnection
from aether.scheduler.jobs import ScheduledAction
from aether.tools.result import ToolOutcome
from aether.workspace import WorkspaceEntry

WEB_DIR = Path(__file__).resolve().parents[2] / "src" / "aether" / "web"
API_TOKEN = "secret"


def _fixture_authorized(request: Request) -> bool:
    # UI fixture only. The production guard admits a bearer bound to a live
    # panel session; tests/test_panel_guard.py covers that guard. Here the
    # issued session tokens and the seeded test credential are accepted.
    auth = request.headers.get("authorization", "")
    bearer = auth[7:] if auth.lower().startswith("bearer ") else ""
    sessions = getattr(request.app.state.vault_status, "sessions", set())
    return bool(bearer) and (bearer in sessions or hmac.compare_digest(bearer, API_TOKEN))


# the quiet window's shape — the fixture's own plain-words refusal gate
_QUIET_HOURS_RE = _re_compile(r"\d{2}:\d{2}-\d{2}:\d{2}")

# the apps that carry their own contacts slice, matching the config model
_APPS_WITH_OWN_LISTS = ("gmail", "telegram", "discord")


class FakeVaultStatus:
    """The connection-state double: authenticated status plus a test control.

    mode is "status" (normal), "unauthorized", "unpaired", "unavailable".
    """

    def __init__(self) -> None:
        self.state = "available"
        self.epoch = 1
        self.mode = "status"
        self.auto_consent = True
        self.intents: dict[str, str] = {}
        self.consented: set[str] = set()
        self.sessions: set[str] = set()


class FakeApprovals:
    def __init__(self, now: datetime) -> None:
        self._rows = {
            1: Approval(
                id=1,
                tool_name="mail__send_message",
                params={
                    "to": "sam@example.com",
                    "subject": "Re: Thursday",
                    "body": "Works for me.",
                },
                status=PENDING,
                created_at=now - timedelta(minutes=6),
                expires_at=now + timedelta(hours=24),
                decided_at=None,
                decided_by=None,
                rules_matched="builtin:risky",
                note="reaches an external system or is hard to undo",
            ),
            2: Approval(
                id=2,
                tool_name="telegram__send_message",
                params={"chat_ref": "@sam", "text": "confirmed for 4pm"},
                status=PENDING,
                created_at=now - timedelta(minutes=2),
                expires_at=now + timedelta(hours=24),
                decided_at=None,
                decided_by=None,
                rules_matched="user:telegram__send_message",
                note="one-tap sends",
            ),
            # a request with a long body: paragraphs, a numbered list and a
            # fenced code block — long enough to need the scroll box, and
            # rich enough to prove the card reads what it carries
            3: Approval(
                id=3,
                tool_name="github__create_issue",
                params={
                    "title": "Deploy script fails on the nightly build",
                    "body": (
                        "The nightly build has failed three nights in a row, always at "
                        "the same step.\n"
                        "\n"
                        "Steps to reproduce:\n"
                        "\n"
                        "1. Wait for the 2am nightly run\n"
                        "2. Open the deploy log for that run\n"
                        "3. Watch it stop right after the backup step\n"
                        "\n"
                        "The last run printed:\n"
                        "\n"
                        "```bash\n"
                        "deploy: backing up /var/app to /backup\n"
                        "deploy: ERROR 28: no space left on device\n"
                        "deploy: rollback aborted, the disk is still full\n"
                        "```\n"
                        "\n"
                        "The backup step keeps every run forever instead of keeping the "
                        "last seven, so the disk fills in about a week. The retention fix "
                        "should cap backups at seven nights and delete anything older "
                        "before the new backup is written. Please assign this to whoever "
                        "owns the deploy scripts, and link the run history from the "
                        "alerting page so on-call can tell at a glance whether it "
                        "happened again."
                    ),
                    "labels": ["bug", "infra"],
                    "assignees": [],
                },
                status=PENDING,
                created_at=now - timedelta(minutes=4),
                expires_at=now + timedelta(hours=24),
                decided_at=None,
                decided_by=None,
                rules_matched="builtin:risky",
                note="reaches an external system or is hard to undo",
            ),
            # nested structure: attendees list their own labelled fields,
            # a raw timestamp param, and an empty location
            4: Approval(
                id=4,
                tool_name="calendar__create_event",
                params={
                    "title": "Dentist",
                    "start": "2026-10-28T09:00:00",
                    "attendees": [
                        {"name": "Sam Rivera", "email": "sam@example.com"},
                        {"name": "Priya Nair", "email": "priya@example.com"},
                    ],
                    "location": "",
                    "description": "Bring the referral letter.\nAsk whether the insurance covers the cleaning.",
                },
                status=PENDING,
                created_at=now - timedelta(minutes=1),
                expires_at=now + timedelta(hours=24),
                decided_at=None,
                decided_by=None,
                rules_matched="builtin:risky",
                note="reaches an external system or is hard to undo",
            ),
            # an unrecognized tool held by the fail-safe, carrying the
            # shapes the card must read on its own: a path, a link, a diff
            5: Approval(
                id=5,
                tool_name="patch__apply_patch",
                params={
                    "path": "scripts/deploy.sh",
                    "reference": "https://example.com/deploys/rollback-plan",
                    "patch": (
                        "diff --git a/scripts/deploy.sh b/scripts/deploy.sh\n"
                        "--- a/scripts/deploy.sh\n"
                        "+++ b/scripts/deploy.sh\n"
                        "@@ -12,4 +12,4 @@\n"
                        " context line\n"
                        "-echo deploying the nightly release\n"
                        "+echo deploying the tagged release\n"
                    ),
                },
                status=PENDING,
                created_at=now - timedelta(seconds=45),
                expires_at=now + timedelta(hours=24),
                decided_at=None,
                decided_by=None,
                rules_matched="default:fail-safe",
                note="unknown tool — held for a human decision",
            ),
            # the gmail reply ask from 2026-10-25, byte-faithful to the one
            # a user actually approved: composio's thread reference is an
            # opaque token — the card must point at the decision record's
            # exact copy, never print it
            6: Approval(
                id=6,
                tool_name="composio__GMAIL_REPLY_TO_THREAD",
                params={
                    "thread_id": "19c2e6fe0b2f1a34",
                    "message": "Sounds good — Thursday works.",
                },
                status=PENDING,
                created_at=now - timedelta(seconds=30),
                expires_at=now + timedelta(hours=24),
                decided_at=None,
                decided_by=None,
                rules_matched="builtin:risky",
                note="reaches an external system or is hard to undo",
            ),
        }

    async def list_pending(self, limit: int | None = None, offset: int = 0) -> list[Approval]:
        rows = [a for a in self._rows.values() if a.status == PENDING]
        return rows[offset : offset + limit] if limit is not None else rows

    async def decide(self, approval_id: int, decision: str) -> Approval | None:
        row = self._rows.get(approval_id)
        if row is None or row.status != PENDING:
            return None
        status = "approved" if decision == "approve" else "denied"
        updated = Approval(
            id=row.id,
            tool_name=row.tool_name,
            params=row.params,
            status=status,
            created_at=row.created_at,
            expires_at=row.expires_at,
            decided_at=datetime.now(UTC),
            decided_by="web",
            rules_matched=row.rules_matched,
            note=row.note,
        )
        self._rows[approval_id] = updated
        return updated


class FakeAgent:
    def __init__(self, approvals: FakeApprovals) -> None:
        self._approvals = approvals

    async def decide(self, approval_id: int, decision: str) -> Approval | None:
        return await self._approvals.decide(approval_id, decision)

    def notify(self) -> None:
        pass

    def submit_message(self, msg: InboundMessage) -> None:
        pass

    async def announce_provider_connection(self, app: str, identity: str = "") -> None:
        pass


class FakeAudit:
    def __init__(self, now: datetime) -> None:
        self.rows = [
            {
                "seq": 1,
                "actor": "agent",
                "tool_name": "mail__list_messages",
                "decision": "allow",
                "rules_matched": "builtin:read-only",
                "outcome": "read-only tool, no side effects",
                "created_at": now - timedelta(hours=2),
                "entry_hash": "7e4c19a04f8e2d1b91a0c3f5d8e7b2a6c4d9f1e8b3a7c2d5e9f0a1b4c8d6e3f7",
            },
            {
                "seq": 2,
                "actor": "agent",
                "tool_name": "telegram__send_message",
                "decision": "approve",
                "rules_matched": "builtin:risky",
                "outcome": "parked for approval",
                "created_at": now - timedelta(hours=1),
                "entry_hash": "b8e4d2f19a3c7e0b5d8f2a6c9e1b4d7f0a3c6e9b2d5f8a1c4e7b0d3f6a9c2e5b",
            },
            # decided rows — the tasks page's "recently decided" strip reads these
            {
                "seq": 3,
                "actor": "user",
                "tool_name": "mail__send_message",
                "decision": "allow",
                "rules_matched": "",
                "outcome": "approved by user",
                "created_at": now - timedelta(minutes=40),
                "entry_hash": "c9f5e3a20b4d8f1c6e9a3d7f0b2e5c8a1d4f7b0e3c6a9d2f5b8e1c4a7d0f3b6e",
            },
            {
                "seq": 4,
                "actor": "agent",
                "tool_name": "mail__send_message",
                "decision": "info",
                "rules_matched": "",
                "outcome": "executed after approval",
                "created_at": now - timedelta(minutes=39),
                "entry_hash": "d0a6f4b31c5e9a2d7f0b4e8c1a6d3f9b2e5c8a1d4f7b0e3c6a9d2f5b8e1c4a7d",
            },
            # the background worker's own row — the same lifecycle words the
            # real store audits, so the audit page reads them plainly
            {
                "seq": 5,
                "actor": "worker",
                "tool_name": "proactive_task",
                "decision": "info",
                "rules_matched": "",
                "outcome": "task feedback recorded",
                "created_at": now - timedelta(minutes=12),
                "entry_hash": "e1b7c5d42f6a8e0c1d3f5b7a9c2e4d6f8a0c2e4b6d8f0a2c4e6b8d0f2a4c6e8b",
            },
        ]

    async def recent(self, limit: int = 100, offset: int = 0) -> list[dict]:
        rows = list(reversed(self.rows))  # newest first, matching the real AuditLog
        return rows[offset : offset + limit]

    async def append(
        self,
        *,
        actor: str,
        tool_name: str,
        decision: str,
        rules_matched: str = "",
        params: dict | None = None,
        outcome: str = "",
    ) -> int:
        # the Contacts page's writes land here in the dev fixture — a real
        # hash would need the crypto module; a fixed one keeps the shape
        self.rows.append(
            {
                "seq": len(self.rows) + 1,
                "actor": actor,
                "tool_name": tool_name,
                "decision": decision,
                "rules_matched": rules_matched,
                "outcome": outcome,
                "created_at": datetime.now(UTC),
                "entry_hash": "f" * 64,
            }
        )
        return len(self.rows)

    async def verify_chain(self):
        from aether.authz.audit import ChainVerification

        return ChainVerification(
            ok=True,
            entries=len(self.rows),
            head_hash=self.rows[0]["entry_hash"] if self.rows else None,
        )


class FakeMediaStore:
    """The real media route's double: get() hands back the stored shape
    (MediaRecord: sniffed type, stored name, decrypted bytes)."""

    # a real 1x1 PNG — the sniffed type is image/png and the browser can
    # actually render it; the mp4 is the ftyp signature the sniffer reads
    _PNG = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
        "AAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    _MP4 = b"\x00\x00\x00\x18ftypisom" + b"\x00" * 16

    def __init__(self) -> None:
        self.rows = {
            1: {
                "media_id": 1,
                "media_type": "image/png",
                "filename": "the-plan.png",
                "size": len(self._PNG),
                "data": self._PNG,
            },
            2: {
                "media_id": 2,
                "media_type": "video/mp4",
                "filename": "site-tour.mp4",
                "size": len(self._MP4),
                "data": self._MP4,
            },
        }

    async def get(self, media_id: int):
        row = self.rows.get(media_id)
        if row is None:
            return None
        from types import SimpleNamespace

        return SimpleNamespace(**row)


class FakeEventStore:
    def __init__(self, now: datetime) -> None:
        self.rows = [
            Event(
                id=9,
                source="telegram",
                kind="message",
                occurred_at=now - timedelta(seconds=10),
                payload={
                    "source": "telegram",
                    "source_id": "777000:42",
                    "kind": "message",
                    "chat_ref": "8977329495",
                    "sender": {
                        "platform": "telegram",
                        "handle": "id:8977329495",
                        "provider_id": "8977329495",
                    },
                    "_sender": {"platform": "telegram", "handle": "id:8977329495"},
                    "text": "checking in on telegram",
                },
                salience_score=6.0,
                memorable=True,
                meta={},
            ),
            # stored media, as the real ingest writes it: the sniffed
            # media_id beside the filename, sender under _sender
            Event(
                id=8,
                source="mail",
                kind="mail",
                occurred_at=now - timedelta(minutes=8),
                # the real stored mail shape: Gmail's opaque ids, its label
                # tokens and the unread flag beside a snippet AND the body
                payload={
                    "from": "Rahul Sharma <rahul@example.com>",
                    "subject": "Q3 planning doc",
                    "message_id": "18c2e6fe0b2f1a34",
                    "thread_id": "19c2e6fe0b2f1a34",
                    "label_ids": ["UNREAD", "CATEGORY_UPDATES", "INBOX"],
                    "unread": True,
                    "snippet": "The Q3 planning doc is ready for your review",
                    "text": (
                        "The Q3 planning doc is ready for your review. "
                        "Please add comments by Friday."
                    ),
                },
                salience_score=6.0,
                memorable=True,
                meta={},
            ),
            Event(
                id=7,
                source="telegram",
                kind="shared_image",
                occurred_at=now - timedelta(seconds=15),
                payload={
                    "filename": "the-plan.png",
                    "description": "a whiteboard sketch of the launch plan",
                    "media_type": "image/png",
                    "media_id": 1,
                    "_sender": {"platform": "telegram", "handle": "@sam"},
                },
                salience_score=6.0,
                memorable=True,
                meta={},
            ),
            Event(
                id=6,
                source="telegram",
                kind="shared_video",
                occurred_at=now - timedelta(seconds=20),
                payload={
                    "filename": "site-tour.mp4",
                    "description": "a walkthrough of the new landing page",
                    "media_id": 2,
                    "_sender": {"platform": "telegram", "handle": "@sam"},
                },
                salience_score=5.0,
                memorable=True,
                meta={},
            ),
            # a voice note whose blob is gone — the plain note in its place,
            # the same degradation every consumer speaks
            Event(
                id=5,
                source="telegram",
                kind="shared_audio",
                occurred_at=now - timedelta(seconds=25),
                payload={
                    "filename": "reminder.oga",
                    "transcript": "call the plumber before friday",
                    "media_id": 999,
                    "_sender": {"platform": "telegram", "handle": "@sam"},
                },
                salience_score=5.0,
                memorable=True,
                meta={},
            ),
            Event(
                id=3,
                source="agent",
                kind="action_done",
                occurred_at=now - timedelta(seconds=30),
                # the real agent-outcome shape (loop.py): tool is the raw
                # composio name and detail is str(result) — the raw JSON
                # envelope the tool returned, log_id and all
                payload={
                    "tool": "composio__GMAIL_WHO_AM_I",
                    "params": {},
                    # the model's own sentence, recorded by _remember_outcome
                    "plain": "Checking the connected Email account",
                    "detail": (
                        '{"successful":true,"data":{"data":{"email":"sam@example.com",'
                        '"name":"Sam"},"display_name":"sam@example.com"},'
                        '"error":null,"log_id":"log_abc123"}'
                    ),
                    "approval_id": 1,
                },
                salience_score=6.0,
                memorable=True,
                meta={},
            ),
            Event(
                id=4,
                source="agent",
                kind="action_done",
                occurred_at=now - timedelta(seconds=45),
                # no `plain` — a legacy agent row; the real events route
                # backfills it from the backend vocabulary
                payload={
                    "tool": "telegram__send_message",
                    "params": {"chat_ref": "@sam"},
                    "detail": "sent",
                    "approval_id": 2,
                },
                salience_score=5.0,
                memorable=True,
                meta={},
            ),
            Event(
                id=2,
                source="telegram",
                kind="chat_message",
                occurred_at=now - timedelta(minutes=1),
                # the real stored shape: the handle rides under _sender
                # (events.py SENDER_KEY), never as a top-level "handle"
                payload={
                    "text": "confirmed for 4pm",
                    "chat_ref": "@sam",
                    "_sender": {"platform": "telegram", "handle": "@sam"},
                },
                salience_score=8.0,
                memorable=True,
                meta={},
            ),
            Event(
                id=1,
                source="mail",
                kind="poll:unread",
                occurred_at=now - timedelta(minutes=10),
                payload={"from": "sam@example.com", "subject": "Re: Thursday"},
                salience_score=7.0,
                memorable=True,
                meta={},
            ),
        ]

    async def recent(self, limit: int = 50, offset: int = 0) -> list[Event]:
        return self.rows[offset : offset + limit]


class FakeChatHistory:
    def __init__(self) -> None:
        self.rows: list[dict] = []

    async def append(self, surface: str, direction: str, text: str) -> None:
        self.rows.append(
            {"direction": direction, "text": text, "at": datetime.now(UTC).isoformat()}
        )

    async def recent(self, limit: int = 50, offset: int = 0) -> list[dict]:
        if offset == 0:
            return self.rows[-limit:]
        return self.rows[offset : offset + limit]


class FakeChatHub:
    def __init__(self, history: FakeChatHistory) -> None:
        self._history = history
        self._clients: set[WebSocket] = set()

    @property
    def connected(self) -> int:
        return len(self._clients)

    def connect(self, ws: WebSocket) -> None:
        self._clients.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self._clients.discard(ws)

    async def broadcast(self, text: str, *, persist: bool = True) -> None:
        if persist:
            await self._history.append("web", "out", text)
        for ws in list(self._clients):
            try:
                await ws.send_json({"type": "chat", "text": text})
            except Exception:
                self.disconnect(ws)


class FakeAgentSettings:
    def __init__(self) -> None:
        self.personality = ""

    async def get_personality(self) -> str:
        return self.personality

    async def set_personality(self, text: str) -> str:
        self.personality = text.strip()
        return self.personality


class FakeEntities:
    def __init__(self, now: datetime) -> None:
        self.people = [
            Entity(id=1, display_name="Sam", confidence=0.94, handles=[("telegram", "@sam")]),
        ]
        self.notes = {
            1: [
                EntityNote(
                    id=1,
                    identity_id=1,
                    created_at=now - timedelta(hours=2),
                    # the real note_entity tool payload: {kind, note, handle, platform}
                    payload={
                        "kind": "relationship",
                        "note": "coworker on the infra team",
                        "handle": "@sam",
                        "platform": "telegram",
                    },
                )
            ],
        }

    async def list_people(self, limit: int = 50, offset: int = 0) -> list[Entity]:
        return self.people[offset : offset + limit]

    async def latest_notes(self, identity_ids: list[int]) -> dict[int, EntityNote]:
        out = {}
        for identity_id in identity_ids:
            notes = await self.notes_for(identity_id, limit=1)
            if notes:
                out[identity_id] = notes[0]
        return out

    async def notes_for(self, identity_id: int, limit: int = 10) -> list[EntityNote]:
        return self.notes.get(identity_id, [])[:limit]


class FakeAlertRow:
    def __init__(
        self, alert_id: int, *, kind: str, title: str, condition: str, when: str = ""
    ) -> None:
        from types import SimpleNamespace

        self.id = alert_id
        self.status = "active"
        self.last_notified_at = None
        self.created_at = datetime.now(UTC)
        self._condition = condition
        self._when = when
        self.spec = SimpleNamespace(
            title=title, kind=kind, style="immediate", is_reminder=kind == "reminder"
        )


class FakeAlertEngine:
    """The alert surface: plain words only, the same shapes the backend sends."""

    def __init__(self, now: datetime) -> None:
        self.now = now
        self.rows = [
            FakeAlertRow(
                1, kind="alert", title="Landlord", condition="Mail, from landlord@example.com"
            ),
            FakeAlertRow(
                2,
                kind="reminder",
                title="Send the invoice",
                condition="",
                when="2026-11-20 09:00 UTC",
            ),
        ]

    def describe(self, spec) -> str:
        return next((row._condition for row in self.rows if row.spec is spec), "Mail")

    def when(self, spec) -> str:
        return next((row._when for row in self.rows if row.spec is spec), "")

    async def set_enabled(self, alert_id: int, enabled: bool, origin) -> ToolOutcome:
        for row in self.rows:
            if row.id == alert_id:
                row.status = "active" if enabled else "paused"
        return ToolOutcome.ok("Resumed." if enabled else "Paused.")

    async def remove(self, alert_id: int, origin) -> ToolOutcome:
        self.rows = [row for row in self.rows if row.id != alert_id]
        return ToolOutcome.ok("Removed.")


class FakeAlertStore:
    def __init__(self, engine: FakeAlertEngine) -> None:
        self.engine = engine

    async def list(self, limit: int = 50, offset: int = 0):
        return self.engine.rows[offset : offset + limit]


class FakeMemoryControl:
    """The inspection/forget surface for the Memory page — the real route's
    response shapes, with plain sentences the panel can render."""

    def __init__(self, now: datetime) -> None:
        self.rows = [
            {
                "id": 3,
                "kind": "mail",
                "source": "gmail",
                "at": (now - timedelta(minutes=20)).isoformat(),
                "plain": "an email from Sam about the Thursday confirmation",
            },
            {
                "id": 4,
                "kind": "chat_message",
                "source": "telegram",
                "at": (now - timedelta(hours=3)).isoformat(),
                "plain": "a message saying “call the plumber before friday”",
            },
        ]
        self.claim_rows = [
            {"id": 1, "kind": "fact", "plain": "you — favourite tea: masala chai"},
            {"id": 2, "kind": "commitment", "plain": "promise: send Sam the deck"},
        ]
        self.forgotten: list[tuple[str, int]] = []

    async def overview(self) -> dict:
        return {
            "resident_events": len(self.rows),
            "indexed_chunks": 7,
            "active_facts": 1,
            "open_commitments": 1,
            "active_alerts": 0,
            "semantic_search": {"on": True, "model": "gemini-embedding-001", "note": ""},
            "flags": {"enrichment": False, "query_pipeline": True, "summaries": False},
        }

    async def items(self, *, query: str = "", limit: int = 30) -> list[dict]:
        if query:
            needle = query.lower()
            return [row for row in self.rows if needle in row["plain"].lower()][:limit]
        return self.rows[:limit]

    async def claims(self, *, limit: int = 50) -> list[dict]:
        return self.claim_rows[:limit]

    async def _drop(self, kind: str, item_id: int):
        from aether.memory.control import ForgetReport

        if item_id not in {row["id"] for row in self.rows} | {row["id"] for row in self.claim_rows}:
            return ForgetReport(found=False)
        if (kind, item_id) in self.forgotten:
            return ForgetReport(found=False)
        self.forgotten.append((kind, item_id))
        return ForgetReport(found=True, kind=kind, label=f"Forgot the {kind}.")

    async def forget_event(self, event_id: int):
        return await self._drop("event", event_id)

    async def forget_fact(self, fact_id: int):
        return await self._drop("fact", fact_id)

    async def forget_commitment(self, commitment_id: int):
        return await self._drop("commitment", commitment_id)

    async def forget_summary(self, summary_id: int):
        return await self._drop("summary", summary_id)


class FakeScheduler:
    def __init__(self, now: datetime) -> None:
        self.actions = [
            ScheduledAction(
                id=1,
                label="follow up with sam re: thursday",
                run_at=now + timedelta(hours=3),
                status="pending",
                payload={"type": "tool", "tool": "mail__send_message", "params": {}},
                created_at=now - timedelta(minutes=30),
            ),
        ]

    async def list(self, limit: int = 50, offset: int = 0) -> list[ScheduledAction]:
        return self.actions[offset : offset + limit]


class FakeTraces:
    """Legacy and current trace payloads for all four kinds."""

    def __init__(self, now: datetime) -> None:
        # the real AgentLoop._event_line format — the panel parses the payload
        # back out of this rather than ever showing the raw line
        mail_line = (
            f"{(now - timedelta(minutes=10)):%Y-%m-%d %H:%M} mail/poll:unread (salience 7): "
            '{"from": "sam@example.com", "subject": "Re: Thursday"}'
        )
        self.rows = [
            Trace(
                id=5,
                kind="turn",
                label="Chat reply",
                payload={
                    "trigger": {"messages": [{"handle": "user", "text": "Find my planning note"}]},
                    "calls": [
                        {
                            "id": "search",
                            "name": "workspace_search",
                            "plain": "Searching your workspace notes",
                            "decision": "allow",
                            "status": "ok",
                            "result": "Planning note found",
                        }
                    ],
                    "model_steps": [
                        {
                            "thinking": "The workspace may have the note.",
                            "thinking_is_summary": True,
                            "call_indexes": [0],
                        },
                        {"thinking": "", "thinking_is_summary": False, "call_indexes": []},
                    ],
                    "chat_output": ["I found the planning note."],
                },
                created_at=now,
            ),
            Trace(
                id=4,
                kind="carry_out",
                label="approval #1 — mail__send_message",  # the real label carries the raw tool name
                payload={
                    "approval_id": 1,
                    "tool": "mail__send_message",
                    "params": {
                        "to": "sam@example.com",
                        "subject": "Re: Thursday",
                        "thread_id": "19c2e6fe0b2f1a34",
                    },
                    "decided_by": "user",
                    "result": "sent",
                    "is_error": False,
                },
                created_at=now - timedelta(minutes=39),
            ),
            Trace(
                id=3,
                kind="scheduled",
                label="follow up with sam re: thursday",
                payload={
                    # real payload: run_at formatted "%Y-%m-%d %H:%M:%S%z", not ISO
                    "action": {
                        "id": 1,
                        "label": "follow up with sam re: thursday",
                        "run_at": f"{now + timedelta(hours=3):%Y-%m-%d %H:%M:%S%z}",
                    },
                    "calls": [
                        {
                            "name": "mail__list_messages",
                            "decision": "allow",
                            "matched_rule": "builtin:read-only",
                            "reason": "read-only tool, no side effects",
                            "result": "3 unread messages",
                            "is_error": False,
                        },
                        {
                            # composio actions arrive UPPER_SNAKE with the
                            # toolkit as the first word — the panel must read
                            # this as gmail, never as "composio"
                            "name": "composio__GMAIL_SEND_EMAIL",
                            "decision": "require_approval",
                            "matched_rule": "builtin:risky",
                            "reason": "reaches an external system or is hard to undo",
                            # the real parked-call result is an instruction to
                            # the model — the panel must not quote it
                            "result": (
                                "held for approval (#1) — the user has been asked on "
                                "their chat surfaces and the web panel"
                            ),
                            "is_error": False,
                            "approval_id": 1,
                        },
                    ],
                    "result": "no reply yet — nudge queued",
                    "is_error": False,
                },
                created_at=now - timedelta(minutes=30),
            ),
            Trace(
                id=2,
                kind="alert",
                label="morning mail triage",
                payload={
                    "alert": {"id": 1, "title": "morning mail triage"},
                    "event": {"id": 1, "source": "mail", "kind": "poll:unread", "line": mail_line},
                    "calls": [
                        {
                            "name": "note_entity",
                            "decision": "allow",
                            "matched_rule": "builtin:internal",
                            "reason": "internal tool, touches only Aether's own state",
                            "result": "noted",
                            "is_error": False,
                        }
                    ],
                },
                created_at=now - timedelta(minutes=20),
            ),
            Trace(
                id=1,
                kind="turn",
                # the real _trace_label: the text of the message that drove the turn
                label="can you confirm thursday at 4?",
                payload={
                    "trigger": {
                        "messages": [
                            {
                                "surface": "telegram",
                                "handle": "@sam",
                                "text": "can you confirm thursday at 4?",
                            }
                        ],
                        "observations": [
                            {"id": 1, "source": "mail", "kind": "poll:unread", "line": mail_line}
                        ],
                    },
                    "calls": [
                        {
                            "name": "mail__send_message",
                            # the model's own sentence, attached as `_plain`
                            # and recorded by _note_call — the new-row path
                            "plain": "Emailing Sam the Thursday confirmation",
                            "params": {"to": "sam@example.com", "subject": "Re: Thursday"},
                            "decision": "require_approval",
                            "matched_rule": "builtin:risky",
                            "reason": "reaches an external system or is hard to undo",
                            "approval_id": 1,
                        },
                        {
                            # no `plain` — a legacy row; the real route
                            # backfills it from the backend vocabulary
                            "name": "telegram__send_message",
                            "params": {"chat_ref": "@sam", "text": "confirmed for 4pm"},
                            "decision": "require_approval",
                            "matched_rule": "user:telegram__send_message",
                            "reason": "one-tap sends",
                            "approval_id": 2,
                        },
                    ],
                    # a line repeated across loop steps — the panel collapses
                    # consecutive duplicates rather than showing it twice
                    "reasoning": [
                        "Sam asked for a confirmation; the mail thread already has my draft reply.",
                        "Sam asked for a confirmation; the mail thread already has my draft reply.",
                        # models narrate raw tool names and paste raw JSON into
                        # their reasoning — the panel transcribes both
                        'I will run composio__GMAIL_SEND_EMAIL once approved — last check returned {"successful": true, "data": {"id": "msg-9"}}.',
                        'The whole batch came back as [{"id": "msg-8", "subject": "hi"}].',
                    ],
                    "reply": "I've drafted the reply to Sam — approve it and it goes out.",
                    # the model's internal notes and the decisions behind the
                    # turn: stored sealed, rendered under "Internal", and
                    # scrubbed of finding ids and source tags before display
                    "internal_notes": (
                        "Resolved finding-7 by removing the claim; [E99] was not in the pack."
                    ),
                    "internal": "Nothing worth sending on this tick.",
                },
                created_at=now - timedelta(minutes=6),
            ),
        ]

    async def recent(self, limit: int = 30, offset: int = 0) -> list[Trace]:
        return self.rows[offset : offset + limit]  # already newest first

    async def recent_summaries(self, limit: int = 30, offset: int = 0) -> list[Trace]:
        rows = self.rows[offset : offset + limit]
        return [
            Trace(id=t.id, kind=t.kind, label=t.label, payload={}, created_at=t.created_at)
            for t in rows
        ]

    async def get(self, trace_id: int) -> Trace | None:
        return next((t for t in self.rows if t.id == trace_id), None)


class FakeProactiveStore:
    """The background worker's task rows — two finished pieces of work with
    live one-tap verdicts (one carrying a staged approval, so the panel
    shows the three-button shape), and one already settled."""

    def __init__(self, now: datetime) -> None:
        self.rows = [
            ProactiveTask(
                id=3,
                skill="research",
                label="notes on the distributed-systems paper",
                status="done",
                opportunity_key="research:paper",
                opportunity={},
                plan={},
                result=(
                    "The paper's core claim holds only for small clusters; the "
                    "section on failure modes lists three worth watching."
                ),
                feedback=None,
                feedback_note=None,
                provider="modal",
                day=f"{now:%Y-%m-%d}",
                created_at=now - timedelta(minutes=25),
                updated_at=now - timedelta(minutes=20),
            ),
            ProactiveTask(
                id=2,
                skill="followups",
                label="draft reply to sam about thursday",
                status="done",
                opportunity_key="followups:2",
                opportunity={},
                # a staged action — this row's Approve carries the send out
                plan={"approval_id": 1},
                result="Drafted a short reply confirming Thursday at 4 — it waits for your approval.",
                feedback=None,
                feedback_note=None,
                provider=None,
                day=f"{now:%Y-%m-%d}",
                created_at=now - timedelta(hours=2),
                updated_at=now - timedelta(hours=2),
            ),
            ProactiveTask(
                id=1,
                skill="media",
                label="describe the standup recording you shared",
                status="done",
                opportunity_key="media:1",
                opportunity={},
                plan={},
                result=(
                    "A twelve-minute recording of a standup; the only decision "
                    "taken was moving the demo to Friday."
                ),
                feedback="discarded",
                feedback_note="too detailed",
                provider="modal",
                day=f"{now:%Y-%m-%d}",
                created_at=now - timedelta(hours=5),
                updated_at=now - timedelta(hours=4),
            ),
        ]

    async def list(self, limit: int = 50, offset: int = 0) -> list[ProactiveTask]:
        return self.rows[offset : offset + limit]  # newest first, matching the real store

    async def record_feedback(self, task_id: int, feedback: str, note: str = "") -> None:
        row = next((r for r in self.rows if r.id == task_id), None)
        if row is not None:
            row.feedback = feedback
            row.feedback_note = note or None


class FakeProactiveWorker:
    """The panel's one-tap verdicts on finished work — the same decide path
    the chat-surface buttons take, applied to the fixture's rows so the
    round trip works by hand."""

    _FEEDBACK = {"approve": "approved", "revise": "revised", "discard": "discarded"}
    _NOTES = {
        "approve": "noted — I'll keep doing things like that.",
        "revise": "noted — send me the corrected version and I'll take it from there.",
        "discard": "dropped — I'll do less of that.",
    }

    def __init__(self, store: FakeProactiveStore) -> None:
        self._store = store
        self.verdicts: list[tuple[int, str]] = []

    async def decide_task(self, task_id: int, verdict: str) -> str | None:
        self.verdicts.append((task_id, verdict))
        row = next((r for r in self._store.rows if r.id == task_id), None)
        if row is None:
            return "that task could not be found."
        if row.feedback is not None:
            return "that task was already decided."
        await self._store.record_feedback(task_id, self._FEEDBACK[verdict])
        return self._NOTES[verdict]


class FakeWorkspace:
    """The profile surface the Settings card reads — confirmed entries plus
    the pending ones waiting for one yes, with the same flip the real
    workspace's confirm makes."""

    @staticmethod
    def _at(now: datetime, minutes: int) -> str:
        # the real store's shape: _now_iso(), an ISO string to the second
        return (now - timedelta(minutes=minutes)).isoformat(timespec="seconds")

    def __init__(self, now: datetime) -> None:
        self.files = {
            "identity": "# IDENTITY.md\n\n- Name: Aether\n",
            "soul": "# SOUL.md\n\n- Communicate plainly.\n",
            "agents": "# AGENTS.md\n\n- Use the workspace sparingly.\n",
            "user": "# USER.md\n",
            "memory": "# MEMORY.md\n",
        }
        self.entries = [
            WorkspaceEntry(
                id="p-you",
                text="you prefer short, plain replies",
                source="user",
                at=self._at(now, 4320),
                status="confirmed",
            ),
            WorkspaceEntry(
                id="p-evening",
                text="you are usually free after 7 in the evening",
                source="user",
                at=self._at(now, 4260),
                status="confirmed",
            ),
            WorkspaceEntry(
                id="p-proj",
                text="you are building a personal assistant you call Aether",
                source="agent",
                at=self._at(now, 90),
                status="pending",
                confidence=0.8,
            ),
            WorkspaceEntry(
                id="p-paper",
                text="you are reading a paper on distributed systems",
                source="agent",
                at=self._at(now, 60),
                status="pending",
                confidence=0.7,
            ),
        ]

    async def profile(self) -> list[WorkspaceEntry]:
        return [e for e in self.entries if e.status == "confirmed"]

    async def pending_profile(self) -> list[WorkspaceEntry]:
        return [e for e in self.entries if e.status == "pending"]

    async def confirm_profile(self, entry_ids: list[str]) -> int:
        confirmed = 0
        for i, entry in enumerate(self.entries):
            if entry.id in entry_ids and entry.status == "pending":
                self.entries[i] = replace(entry, status="confirmed")
                confirmed += 1
        return confirmed

    async def needs_bootstrap(self) -> bool:
        return False

    async def feed(self) -> tuple[bool, dict[str, str]]:
        return False, dict(self.files)

    async def read(self, file: str, *, date_str: str | None = None) -> str:
        return self.files.get(file, "")

    async def entries(self, file: str, *, date_str: str | None = None) -> list[WorkspaceEntry]:
        return []

    async def write_raw(self, file: str, text: str) -> None:
        self.files[file] = text

    async def search(self, query: str, limit: int = 10) -> list:
        return []

    def today(self) -> str:
        return datetime.now(UTC).date().isoformat()

    async def export_files(self) -> dict[str, str]:
        return dict(self.files)

    async def import_files(self, files: dict[str, str]) -> int:
        self.files.update(files)
        return len(files)


class FakeConfigManager:
    """The read surface the panel uses (effective() like the real one) plus
    the write surface the Settings and Contacts pages need — validated like
    the real manager and applied to the fixture's live AppConfig in memory,
    so the page round-trips by hand without Postgres. Nothing persists:
    restart resets the fixture."""

    # the sections whose plain fields the Settings page edits
    _SETTABLE = ("llm", "agent", "salience", "authz")

    def __init__(self, config: AppConfig) -> None:
        self._config = config
        # the override rows effective() reports — seeded with the baseline
        # the fixture pretends chat made, grown by every panel write
        self._changed: dict[str, object] = {
            "authz.approval_ttl_hours": 24,
            "agent.personality": "warm and a little informal",
        }
        self._baseline: dict[str, object] = {}  # path -> value before its first override

    async def effective(self) -> dict:
        return {
            "sections": {
                "messaging": {
                    "telegram": {"enabled": True},
                    "discord": {"enabled": False},
                },
                "mcp_servers": [{"name": "mail", "enabled": True}],
                "contacts": {"mode": "enforce"},
                "authz": {"approval_ttl_hours": 24},
                "agent": {"quiet_hours": ""},
                "llm": {"provider": "anthropic", "model": "claude-sonnet-5"},
            },
            "overrides": [{"path": p, "value": v} for p, v in self._changed.items()],
        }

    def _live_target(self, path: str) -> tuple[BaseModel, str] | None:
        """(holder, field) the path writes to, or None when the path isn't
        one the fixture's vocabulary speaks."""
        parts = path.split(".")
        if len(parts) == 2 and parts[0] in self._SETTABLE:
            return getattr(self._config, parts[0]), parts[1]
        if (
            len(parts) == 3
            and parts[0] == "messaging"
            and parts[1] in type(self._config.messaging).model_fields
            and parts[2] == "enabled"
        ):
            return getattr(self._config.messaging, parts[1]), "enabled"
        if len(parts) == 3 and parts[0] == "mcp_servers" and parts[2] == "enabled":
            server = next((s for s in self._config.mcp_servers if s.name == parts[1]), None)
            if server is not None:
                return server, "enabled"
        return None

    async def set_verdict(
        self, *, op: str, path: str, value: object = None, source: str = "panel"
    ) -> tuple[bool, str]:
        # plain fields: validate against the model's own annotation so a
        # refusal reads the way the real manager's would
        target = self._live_target(path)
        if target is not None:
            holder, field = target
            if op == "reset":
                if path not in self._baseline:
                    return False, "that one is already what config.yaml says"
                setattr(holder, field, self._baseline[path])
                del self._changed[path]
                return True, f"{path} is back to what config.yaml says."
            if field == "enabled" and not isinstance(value, bool):
                return False, "it needs to be true or false"
            annotation = type(holder).model_fields[field].annotation
            if field == "quiet_hours" and not (
                value is None or (isinstance(value, str) and _QUIET_HOURS_RE.fullmatch(value))
            ):
                return False, "the quiet window reads like 23:00-08:00, or none"
            try:
                checked = TypeAdapter(annotation).validate_python(value)
            except ValidationError:
                return False, "that isn't a value this setting takes"
            if path not in self._baseline:
                self._baseline[path] = getattr(holder, field)
            setattr(holder, field, checked)
            self._changed[path] = checked
            return True, f"{path} set to {_plain(checked)}{apply_note(path)}"

        # the contacts vocabulary the panel writes: the default's mode and
        # list, plus one app's own contacts.<app>.mode / contacts.<app>.allowlist
        parts = path.split(".")
        default_section: ContactsConfig | AppContacts = self._config.contacts
        if len(parts) == 3 and parts[0] == "contacts" and parts[1] in _APPS_WITH_OWN_LISTS:
            default_section = getattr(self._config.contacts, parts[1])
            field = parts[2]
        elif len(parts) == 2 and parts[0] == "contacts":
            field = parts[1]
        else:
            return False, "the dev fixture only speaks the settings the pages show"
        if field == "mode":
            if op == "reset":
                # only an app's own switch resets — back to following the default
                if not isinstance(default_section, AppContacts):
                    return False, "the default switch can't be reset from here"
                default_section.mode = None
            elif str(value) in ("enforce", "off"):
                default_section.mode = str(value)  # type: ignore[assignment]
            else:
                return False, "it must be one of: enforce, off, default"
        elif field == "allowlist":
            entries = default_section.allowlist
            if op == "add":
                entries.append(ContactRule.model_validate(value))
            else:
                gone = ContactRule.model_validate(value)
                if not any(
                    r.platform == gone.platform and r.handle == gone.handle for r in entries
                ):
                    return False, f"{gone.platform}/{gone.handle} isn't on the allowlist."
                entries[:] = [
                    r
                    for r in entries
                    if not (r.platform == gone.platform and r.handle == gone.handle)
                ]
        else:
            return False, "the dev fixture only speaks mode and allowlist"
        return True, "changed in the dev fixture — nothing persists across restarts"


def _plain(value: object) -> str:
    """A value the way the real manager says it — none/true/false."""
    if value is None:
        return "none"
    if value is True:
        return "true"
    if value is False:
        return "false"
    return str(value)


class FakeSecretStore:
    """The encrypted store's write surface: values in, names and times out,
    and a removal that forgets — a pasted credential never travels anywhere
    the page could read it back."""

    def __init__(self) -> None:
        self.stored: dict[str, str] = {}
        self.stamps: dict[str, datetime] = {}

    async def set(self, name: str, value: str) -> None:
        self.stored[name] = value
        self.stamps[name] = datetime.now(UTC)

    async def remove(self, name: str) -> None:
        self.stored.pop(name, None)
        self.stamps.pop(name, None)

    async def get(self, name: str) -> str | None:
        return self.stored.get(name)

    async def names(self) -> set[str]:
        return set(self.stored)


class FakeTools:
    """The registry's read surface: which MCP servers answered and how many
    actions each exposes."""

    def mcp_status(self) -> dict:
        return {"mail": True}

    def server_action_count(self, name: str) -> int:
        return {"mail": 6}.get(name, 0)


class FakeResolver:
    """Secret-name surface only — the apps and settings feeds check key
    presence by name. Names pasted into the fake store count too, so a
    credential paste flips its badge in one round-trip."""

    def __init__(self, store: FakeSecretStore) -> None:
        self._store = store

    async def known_names(self) -> set[str]:
        return {"TELEGRAM_BOT_TOKEN"} | await self._store.names()

    async def stamps(self) -> dict[str, datetime]:
        return dict(self._store.stamps)


class FakeModelCatalog:
    """The live model list's double: models from several providers so the
    Settings pickers render real grouped choices, and one model that
    appears only after a refresh is asked for — the refresh button's
    visible effect. The fixture's saved main model sits on no list (the
    kept-as-saved note's e2e case) while its embedding model does (a
    legacy bare id that is still served — no note, kept as typed)."""

    def __init__(self) -> None:
        self._refreshed = False

    async def feed(self, *, refresh: bool = False) -> dict:
        if refresh:
            self._refreshed = True
        anthropic = ["claude-haiku-4-5-20251001", "claude-opus-5"]
        if self._refreshed:
            anthropic.append("claude-opus-4-1")
        return {
            "configured": True,
            "providers": [
                {"provider": "anthropic", "models": sorted(anthropic), "error": ""},
                {
                    "provider": "gemini",
                    "models": [
                        "gemini-2.5-flash",
                        "gemini-3.1-flash-lite",
                        "gemini-embedding-001",
                    ],
                    "error": "",
                },
                {
                    "provider": "nvidia",
                    "models": [
                        "meta/llama-3.1-405b-instruct",
                        "meta/llama-3.2-90b-vision-instruct",
                    ],
                    "error": "",
                },
                {
                    "provider": "ollama",
                    "models": [],
                    "error": "couldn't be reached — its models are left out this time",
                },
            ],
        }


class FakeProviderRuntime:
    """The direct-provider runtime double: Gmail, Calendar, Drive, and Docs on
    one Google connection, plus GitHub and LinkedIn, the write-only client
    setup, a callback that lands connected, and disconnect. The real routes
    call exactly these methods."""

    def __init__(self) -> None:
        self.client_configured = False
        self.connected = False
        self.identity = ""
        self.github_connected = False
        self.github_identity = ""
        self.linkedin_configured = False
        self.linkedin_connected = False
        self.linkedin_identity = ""
        self.picker_configured = False
        self.picker_api_key = ""
        self.picker_app_id = ""

    def _app(self) -> dict:
        return {
            "key": "gmail",
            "name": "Gmail",
            "provider": "google",
            "connected": self.connected,
            "status": "active" if self.connected else "not_connected",
            "identity": self.identity,
            "auth_mode": "oauth",
            "scopes": [
                "https://www.googleapis.com/auth/gmail.readonly",
                "https://www.googleapis.com/auth/gmail.compose",
            ],
            "actions": 6 if self.connected else 0,
            "setup_required": not self.client_configured,
            "setup_url": "https://console.cloud.google.com/apis/credentials",
            "setup_steps": [
                "Open Google Cloud Console and create or select a project.",
                "Enable the Gmail API and Google Calendar API.",
            ],
            "redirect_uri": "http://test/api/oauth/google/callback",
            "last_error": "",
            "auth_modes": ["oauth"],
            "default_auth_mode": "oauth",
            "token_label": "",
            "token_steps": [],
            "token_expires": False,
            "token_url": "",
        }

    def _calendar_app(self) -> dict:
        return {
            "key": "calendar",
            "name": "Google Calendar",
            "provider": "google",
            "connected": self.connected,
            "status": "active" if self.connected else "not_connected",
            "identity": self.identity,
            "auth_mode": "oauth",
            "scopes": [
                "https://www.googleapis.com/auth/calendar.readonly",
                "https://www.googleapis.com/auth/calendar.events",
            ],
            "actions": 5 if self.connected else 0,
            "setup_required": not self.client_configured,
            "setup_url": "https://console.cloud.google.com/apis/credentials",
            "setup_steps": [
                "Open Google Cloud Console and create or select a project.",
                "Enable the Gmail API and Google Calendar API.",
            ],
            "redirect_uri": "http://test/api/oauth/google/callback",
            "last_error": "",
            "auth_modes": ["oauth"],
            "default_auth_mode": "oauth",
            "token_label": "",
            "token_steps": [],
            "token_expires": False,
            "token_url": "",
        }

    def _drive_app(self) -> dict:
        return {
            "key": "drive",
            "name": "Google Drive",
            "provider": "google",
            "connected": self.connected,
            "status": "active" if self.connected else "not_connected",
            "identity": self.identity,
            "auth_mode": "oauth",
            "scopes": ["https://www.googleapis.com/auth/drive.file"],
            "actions": 3 if self.connected else 0,
            "setup_required": not self.client_configured,
            "setup_url": "https://console.cloud.google.com/apis/credentials",
            "setup_steps": [
                "Open Google Cloud Console and create or select a project.",
                "Enable the Google Drive API and Google Picker API.",
            ],
            "redirect_uri": "http://test/api/oauth/google/callback",
            "last_error": "",
            "auth_modes": ["oauth"],
            "default_auth_mode": "oauth",
            "token_label": "",
            "token_steps": [],
            "token_expires": False,
            "token_url": "",
        }

    def _docs_app(self) -> dict:
        return {
            **self._drive_app(),
            "key": "docs",
            "name": "Google Docs",
            "actions": 3 if self.connected else 0,
        }

    def _github_app(self) -> dict:
        return {
            "key": "github",
            "name": "GitHub",
            "provider": "github",
            "connected": self.github_connected,
            "status": "active" if self.github_connected else "not_connected",
            "identity": self.github_identity,
            "auth_mode": "token",
            "scopes": [
                "Metadata: read-only",
                "Issues: read and write",
                "Pull requests: read and write",
            ],
            "actions": 8 if self.github_connected else 0,
            "setup_required": False,
            "setup_url": "https://github.com/settings/developers",
            "setup_steps": ["Create a GitHub OAuth App for browser sign-in."],
            "redirect_uri": "http://test/api/oauth/github/callback",
            "last_error": "",
            "auth_modes": ["token", "oauth"],
            "default_auth_mode": "token",
            "token_label": "GitHub fine-grained personal access token",
            "token_steps": [
                "Open GitHub Settings, Developer settings, Personal access tokens, Fine-grained tokens.",
                "Select only the repositories Aether may use.",
                "Grant Metadata read-only, Issues read and write, and Pull requests read and write.",
            ],
            "token_expires": True,
            "token_url": "https://github.com/settings/tokens?type=beta",
        }

    def _linkedin_app(self) -> dict:
        return {
            "key": "linkedin",
            "name": "LinkedIn",
            "provider": "linkedin",
            "connected": self.linkedin_connected,
            "status": "active" if self.linkedin_connected else "not_connected",
            "identity": self.linkedin_identity,
            "auth_mode": "oauth",
            "scopes": ["openid", "profile", "email", "w_member_social"],
            "actions": 2 if self.linkedin_connected else 0,
            "setup_required": not self.linkedin_configured,
            "setup_url": "https://www.linkedin.com/developers/apps",
            "setup_steps": [
                "Open LinkedIn Developers and create an app.",
                "Request Share on LinkedIn and Sign In with LinkedIn using OpenID Connect.",
            ],
            "redirect_uri": "http://test/api/oauth/linkedin/callback",
            "last_error": "",
            "auth_modes": ["oauth"],
            "default_auth_mode": "oauth",
            "token_label": "",
            "token_steps": [],
            "token_expires": False,
            "token_url": "",
            "note": (
                "LinkedIn personal sign-ins last about 60 days. Aether will ask "
                "you to reconnect when this one expires."
            ),
        }

    def _recipe(self, provider: str = "google") -> dict:
        if provider == "linkedin":
            app = self._linkedin_app()
            return {
                "provider": "linkedin",
                "name": "LinkedIn",
                "configured": self.linkedin_configured,
                "setup_url": app["setup_url"],
                "setup_steps": app["setup_steps"],
                "redirect_uri": app["redirect_uri"],
                "client_id_name": "LINKEDIN_CLIENT_ID",
                "client_secret_name": "LINKEDIN_CLIENT_SECRET",
            }
        app = self._app()
        return {
            "provider": "google",
            "name": "Google",
            "configured": self.client_configured,
            "setup_url": app["setup_url"],
            "setup_steps": app["setup_steps"],
            "redirect_uri": app["redirect_uri"],
            "client_id_name": "GOOGLE_CLIENT_ID",
            "client_secret_name": "GOOGLE_CLIENT_SECRET",
        }

    async def feed(self) -> dict:
        return {
            "configured": True,
            "apps": [
                self._app(),
                self._calendar_app(),
                self._drive_app(),
                self._docs_app(),
                self._github_app(),
                self._linkedin_app(),
            ],
            "providers": [
                {
                    "key": "google",
                    "name": "Google",
                    "configured": self.client_configured,
                    "auth_modes": ["oauth"],
                    "default_auth_mode": "oauth",
                    "setup_url": "https://console.cloud.google.com/apis/credentials",
                    "setup_steps": [],
                    "redirect_uri": "http://test/api/oauth/google/callback",
                    "client_id_name": "GOOGLE_CLIENT_ID",
                    "client_secret_name": "GOOGLE_CLIENT_SECRET",
                },
                {
                    "key": "github",
                    "name": "GitHub",
                    "configured": True,
                    "auth_modes": ["token", "oauth"],
                    "default_auth_mode": "token",
                    "setup_url": "https://github.com/settings/developers",
                    "setup_steps": ["Create a GitHub OAuth App for browser sign-in."],
                    "redirect_uri": "http://test/api/oauth/github/callback",
                    "client_id_name": "GITHUB_CLIENT_ID",
                    "client_secret_name": "GITHUB_CLIENT_SECRET",
                },
                {
                    "key": "linkedin",
                    "name": "LinkedIn",
                    "configured": self.linkedin_configured,
                    "auth_modes": ["oauth"],
                    "default_auth_mode": "oauth",
                    "setup_url": "https://www.linkedin.com/developers/apps",
                    "setup_steps": [],
                    "redirect_uri": "http://test/api/oauth/linkedin/callback",
                    "client_id_name": "LINKEDIN_CLIENT_ID",
                    "client_secret_name": "LINKEDIN_CLIENT_SECRET",
                },
            ],
        }

    async def setup_recipe(self, provider: str) -> dict:
        return self._recipe(provider)

    async def save_client(self, provider: str, client_id: str, client_secret: str) -> dict:
        assert client_id and client_secret
        if provider == "linkedin":
            self.linkedin_configured = True
        else:
            self.client_configured = True
        return self._recipe(provider)

    async def picker_recipe(self, provider: str) -> dict:
        return {
            "provider": provider,
            "configured": bool(
                self.client_configured and self.picker_api_key and self.picker_app_id
            ),
            "client_id": "client-id.apps.googleusercontent.com",
            "api_key": self.picker_api_key,
            "app_id": self.picker_app_id,
            "scope": "https://www.googleapis.com/auth/drive.file",
            "origin": "http://test",
            "setup_url": "https://console.cloud.google.com/apis/credentials",
        }

    async def save_picker(self, provider: str, api_key: str, app_id: str) -> dict:
        assert api_key and app_id
        self.picker_api_key = api_key
        self.picker_app_id = app_id
        self.picker_configured = True
        return await self.picker_recipe(provider)

    async def drive_files(self, app: str, *, query: str, limit: int) -> dict:
        assert app == "drive" and self.connected
        file = {
            "id": "fixture-drive-file",
            "name": "Planning notes",
            "mime_type": "application/vnd.google-apps.document",
        }
        return {
            "files": [file] if limit > 0 and query.casefold() in file["name"].casefold() else []
        }

    async def record_picker_selection(self, app: str, files: list[dict]) -> dict:
        assert app == "drive"
        return {"selected": files, "count": len(files)}

    async def connect(
        self, app: str, *, auth_mode: str | None = None, surface: str = "panel"
    ) -> ConnectResult:
        if app == "github":
            if auth_mode == "oauth":
                return ConnectResult(
                    app=app,
                    provider="github",
                    redirect_url="https://github.com/login/oauth/authorize?state=e2e",
                    redirect_uri="http://test/api/oauth/github/callback",
                )
            return ConnectResult(
                app=app,
                provider="github",
                token_required=True,
                setup_steps=(
                    "Open GitHub Settings, Developer settings, Personal access tokens.",
                    "Select only the repositories Aether may use.",
                ),
            )
        if app == "linkedin":
            if not self.linkedin_configured:
                return ConnectResult(
                    app=app,
                    provider="linkedin",
                    setup_required=True,
                    setup_url="https://www.linkedin.com/developers/apps",
                    setup_steps=(
                        "Open LinkedIn Developers and create an app.",
                        "Request Share on LinkedIn and Sign In with LinkedIn using OpenID Connect.",
                    ),
                    redirect_uri="http://test/api/oauth/linkedin/callback",
                    client_id_name="LINKEDIN_CLIENT_ID",
                    client_secret_name="LINKEDIN_CLIENT_SECRET",
                )
            return ConnectResult(
                app=app,
                provider="linkedin",
                redirect_url="https://www.linkedin.com/oauth/v2/authorization?state=e2e",
                redirect_uri="http://test/api/oauth/linkedin/callback",
            )
        if not self.client_configured:
            return ConnectResult(
                app=app,
                provider="google",
                setup_required=True,
                setup_url="https://console.cloud.google.com/apis/credentials",
                setup_steps=("Enable the Gmail API and Google Calendar API.",),
                redirect_uri="http://test/api/oauth/google/callback",
                client_id_name="GOOGLE_CLIENT_ID",
                client_secret_name="GOOGLE_CLIENT_SECRET",
            )
        return ConnectResult(
            app=app,
            provider="google",
            redirect_url="https://accounts.google.com/o/oauth2/v2/auth?state=e2e",
            redirect_uri="http://test/api/oauth/google/callback",
        )

    async def connect_token(self, app: str, token: str, *, expires_at=None) -> ProviderConnection:
        assert token.startswith("github_pat_")
        self.github_connected = True
        self.github_identity = "octocat"
        return ProviderConnection(
            provider="github",
            auth_mode="token",
            app=app,
            account_label=self.github_identity,
            access_token=token,
            expires_at=expires_at,
        )

    async def handle_callback(
        self, provider: str, *, code: str, state: str
    ) -> tuple[ProviderConnection, str]:
        if provider == "github":
            self.github_connected = True
            self.github_identity = "octocat"
            connection = ProviderConnection(
                provider="github",
                auth_mode="oauth",
                app="github",
                account_label=self.github_identity,
                access_token="token",
            )
        elif provider == "linkedin":
            self.linkedin_connected = True
            self.linkedin_identity = "ada@example.com"
            connection = ProviderConnection(
                provider="linkedin",
                auth_mode="oauth",
                app="linkedin",
                account_id="member-1",
                account_label=self.linkedin_identity,
                access_token="token",
            )
        else:
            self.connected = True
            self.identity = "me@example.com"
            connection = ProviderConnection(
                provider=provider,
                auth_mode="oauth",
                app="gmail",
                account_label=self.identity,
                access_token="token",
            )
        return connection, "panel"

    async def disconnect(self, app: str) -> None:
        if app == "github":
            self.github_connected = False
            self.github_identity = ""
            return
        if app == "linkedin":
            self.linkedin_connected = False
            self.linkedin_identity = ""
            return
        self.connected = False
        self.identity = ""

    async def poll_due(self) -> list:
        return []


class _FixtureState(dict):
    """Request state that falls back to the fixture's app state."""

    def __init__(self, owner) -> None:
        super().__init__()
        self._owner = owner

    def __missing__(self, key):
        return getattr(self._owner, key)


class _FixtureOwner:
    """The fixture's stand-in for the production panel guard.

    It marks a request as the owner when it carries a bearer issued by the
    fixture's sign-in exchange (or the seeded test credential). Everything
    else reaches the real route code unauthenticated, which is what the
    signed-out states exercise.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        path = scope.get("path", "")
        guarded = scope["type"] == "http" and (path.startswith("/api/") or path.startswith("/v1/"))
        if (
            guarded
            and not path.startswith(("/api/v1/vault/", "/api/workbench/"))
            and not (scope.get("method") == "GET" and path.startswith("/api/oauth/"))
        ):
            headers = dict(scope.get("headers", ()))
            auth = headers.get(b"authorization", b"").decode()
            bearer = auth[7:] if auth.lower().startswith("bearer ") else ""
            sessions = scope["app"].state.vault_status.sessions
            if bearer and (bearer in sessions or bearer == API_TOKEN):
                state = _FixtureState(scope["app"].state)
                state["vault_owner"] = True
                scope["state"] = state
        await self.app(scope, receive, send)


def build_app() -> FastAPI:
    """A fresh app + fresh in-memory state — call once per test for isolation."""
    now = datetime.now(UTC)
    app = FastAPI(title="Aether (e2e dev fixture)")
    app.add_middleware(PrivateNoStore)
    app.add_middleware(_FixtureOwner)
    app.include_router(api_router)
    # same unbuilt-panel guard as the real app: the panel is a Vite build
    # artifact, and a fresh checkout doesn't have it yet
    panel_built = (WEB_DIR / "index.html").is_file()
    if panel_built:
        app.mount("/assets", StaticFiles(directory=WEB_DIR), name="web-assets")

    # .env is deliberately not read: a real one may sit next to this fixture
    app.state.settings = Settings.without_env_file(api_token=API_TOKEN)
    config = AppConfig(
        # the saved main model pretends chat typed it before the dropdown
        # existed — a bare id no key's list carries, so the picker's
        # kept-as-saved note has its e2e case (and the embedding default,
        # which the fake catalog does serve, has the no-note one)
        llm=LLMConfig(
            provider="anthropic",
            model="claude-sonnet-5",
            embedding_model="gemini-embedding-001",
        ),
        authz=AuthzConfig(
            rules=[
                AuthzRule(
                    tool_pattern="telegram__send_message", decision="approve", note="one-tap sends"
                ),
            ],
            approval_ttl_hours=24,
        ),
        messaging=MessagingConfig(
            telegram=PlatformToggle(enabled=True),
            discord=PlatformToggle(enabled=False),
        ),
        contacts=ContactsConfig(
            mode="enforce",
            allowlist=[
                # platform defaults to "*" — the page renders this as "Any platform"
                ContactRule(handle="sam@example.com"),
            ],
            # one app's own people: gmail's list also decides which inbox
            # mail the agent may read; telegram's holds its chat contacts
            gmail=AppContacts(allowlist=[ContactRule(platform="gmail", handle="abc123@xyz.com")]),
            telegram=AppContacts(allowlist=[ContactRule(platform="telegram", handle="@sam")]),
        ),
        mcp_servers=[
            MCPServerConfig(name="mail", transport=TransportConfig(type="http", url="https://x")),
            # a stale pre-cutover entry: the panel must never render it
            MCPServerConfig(
                name="composio", transport=TransportConfig(type="http", url="https://hub.test/mcp")
            ),
        ],
    )
    app.state.config = config
    approvals = FakeApprovals(now)
    app.state.approvals = approvals
    app.state.media_store = FakeMediaStore()
    app.state.audit = FakeAudit(now)
    app.state.events = FakeEventStore(now)
    app.state.agent = FakeAgent(approvals)
    chat_history = FakeChatHistory()
    app.state.chat_history = chat_history
    app.state.chat_hub = FakeChatHub(chat_history)
    app.state.agent_settings = FakeAgentSettings()
    app.state.entities = FakeEntities(now)
    app.state.memory_control = FakeMemoryControl(now)
    alert_engine = FakeAlertEngine(now)
    app.state.alerts = alert_engine
    app.state.alerts_store = FakeAlertStore(alert_engine)
    app.state.scheduler = FakeScheduler(now)
    app.state.traces = FakeTraces(now)
    proactive_store = FakeProactiveStore(now)
    app.state.proactive_store = proactive_store
    app.state.proactive_worker = FakeProactiveWorker(proactive_store)
    app.state.workspace = FakeWorkspace(now)
    app.state.config_manager = FakeConfigManager(config)
    app.state.tools = FakeTools()
    secret_store = FakeSecretStore()
    app.state.secrets = secret_store
    app.state.resolver = FakeResolver(secret_store)
    app.state.model_catalog = FakeModelCatalog()
    app.state.provider_runtime = FakeProviderRuntime()
    app.state.vault_status = FakeVaultStatus()

    panel_cookie = "__Host-aether-panel"
    panel_cookie_args = {"secure": True, "httponly": True, "samesite": "strict"}

    @app.post("/api/v1/vault/status")
    async def resume_panel(request: Request) -> Response:
        token = request.cookies.get(panel_cookie)
        if token is None:
            return Response(status_code=204)
        status = app.state.vault_status
        if token not in status.sessions or status.mode in ("unauthorized", "unpaired"):
            response = JSONResponse({"code": "unauthorized"}, status_code=401)
            response.delete_cookie(panel_cookie, **panel_cookie_args)
            return response
        if status.mode == "unavailable":
            return JSONResponse({"code": "unavailable"}, status_code=503)
        if status.state == "locked":
            return JSONResponse({"code": "locked"}, status_code=423)
        return JSONResponse({"token": token, "state": status.state, "epoch": status.epoch})

    @app.get("/api/v1/vault/status")
    async def vault_status(request: Request) -> Response:
        status = app.state.vault_status
        if not request.headers.get("authorization"):
            return JSONResponse(
                {"pairing_required": status.mode == "unpaired"},
                headers={"Cache-Control": "no-store"},
            )
        if not _fixture_authorized(request):
            return JSONResponse(
                {"code": "unauthorized"},
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )
        if status.mode == "unauthorized":
            return JSONResponse(
                {"code": "unauthorized"},
                status_code=401,
                headers={"Cache-Control": "no-store"},
            )
        if status.mode == "unpaired":
            return JSONResponse({"pairing_required": True}, headers={"Cache-Control": "no-store"})
        if status.mode == "unavailable":
            return JSONResponse(
                {"code": "unavailable"},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse(
            {"state": status.state, "epoch": status.epoch},
            headers={"Cache-Control": "no-store"},
        )

    def _match_intent(status, intent16: str) -> str | None:
        for code in status.intents:
            raw = base64.urlsafe_b64decode(code + "=" * (-len(code) % 4))[:16]
            if base64.urlsafe_b64encode(raw).rstrip(b"=").decode() == intent16:
                return code
        return None

    @app.post("/api/v1/vault/panel-intent")
    async def panel_intent(request: Request) -> Response:
        body = await request.json()
        digest = body.get("challenge_hash") if isinstance(body, dict) else None
        if not isinstance(digest, str) or not digest or len(digest) > 64:
            return JSONResponse({"code": "bad_field"}, status_code=400)
        status = app.state.vault_status
        code = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
        status.intents[code] = digest
        if status.auto_consent:
            status.consented.add(code)
        return JSONResponse(
            {"intent": code, "expires": int(time.time()) + 120},
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/v1/vault/panel-consent")
    async def panel_consent(request: Request) -> Response:
        body = await request.json()
        intent = body.get("intent") if isinstance(body, dict) else None
        if not isinstance(intent, str):
            return Response(status_code=400)
        status = app.state.vault_status
        code = _match_intent(status, intent)
        if code is None:
            return JSONResponse({"code": "conflict"}, status_code=409)
        status.consented.add(code)
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/vault/panel-token")
    async def panel_token(request: Request) -> Response:
        body = await request.json()
        if not isinstance(body, dict):
            return Response(status_code=400)
        intent = body.get("intent")
        secret = body.get("secret")
        if not isinstance(intent, str) or not isinstance(secret, str):
            return Response(status_code=400)
        status = app.state.vault_status
        code = _match_intent(status, intent)
        if code is None or code not in status.consented:
            return JSONResponse({"code": "unauthorized"}, status_code=401)
        digest = sha256(base64.urlsafe_b64decode(secret + "=" * (-len(secret) % 4))).digest()
        if base64.urlsafe_b64encode(digest).rstrip(b"=").decode() != status.intents[code]:
            return JSONResponse({"code": "unauthorized"}, status_code=401)
        token = "e2e-" + secrets.token_urlsafe(24)
        status.sessions.add(token)
        status.intents.pop(code, None)
        status.consented.discard(code)
        mode = request.query_params.get("persist")
        response = JSONResponse(
            {"token": token, "persistent": True}
            if mode in ("browser", "app")
            else {"token": token, "expires": int(time.time()) + 900},
            headers={"Cache-Control": "no-store"},
        )
        if mode == "browser":
            response.set_cookie(panel_cookie, token, max_age=3600, **panel_cookie_args)
        return response

    @app.post("/api/v1/vault/sign-out")
    async def sign_out(request: Request) -> Response:
        auth = request.headers.get("authorization", "")
        bearer = auth[7:] if auth.lower().startswith("bearer ") else ""
        app.state.vault_status.sessions.discard(bearer)
        response = Response(status_code=204, headers={"Cache-Control": "no-store"})
        if bearer and request.cookies.get(panel_cookie) == bearer:
            response.delete_cookie(panel_cookie, **panel_cookie_args)
        return response

    @app.post("/api/v1/vault/ws-ticket")
    async def ws_ticket(request: Request) -> Response:
        if not _fixture_authorized(request):
            return JSONResponse({"code": "unauthorized"}, status_code=401)
        token = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
        return JSONResponse(
            {"ticket": token, "expires": int(time.time()) + 30},
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/__e2e/vault-state")
    async def set_vault_state(request: Request) -> dict:
        body = await request.json()
        status = app.state.vault_status
        if body.get("state") in ("available", "locked"):
            status.state = body["state"]
        if isinstance(body.get("epoch"), int):
            status.epoch = body["epoch"]
        if body.get("mode") in ("status", "unauthorized", "unpaired", "unavailable"):
            status.mode = body["mode"]
        if isinstance(body.get("auto_consent"), bool):
            status.auto_consent = body["auto_consent"]
        if body.get("sign_out"):
            status.sessions.clear()
        if body.get("sessions"):
            return {"sessions": len(status.sessions)}
        return {"state": status.state, "epoch": status.epoch, "mode": status.mode}

    @app.get("/healthz")
    @app.get("/health")
    async def healthz() -> dict:
        return {"ok": True}

    @app.get("/")
    async def index() -> Response:
        if not panel_built:
            return PlainTextResponse(
                "panel not built — run: cd webapp && npm install && npm run build",
                status_code=503,
            )
        return FileResponse(WEB_DIR / "index.html")

    return app


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(build_app(), host="127.0.0.1", port=8731, log_level="info")
