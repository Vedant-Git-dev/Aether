"""Agent-loop tests — scripted FakeProvider turns, everything else faked.

The core paths: a proposal → authz ALLOW executes; a risky proposal parks
for approval and a decision runs the held call; a denied proposal never
executes; inbound chat becomes memory and reaches the model; new events
become observations; configured source polls run on schedule.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from fakes import (
    BrokenHeldNotes,
    FakeAgentSettings,
    FakeApprovals,
    FakeAudit,
    FakeConfigManager,
    FakeConfigStore,
    FakeContextBuilder,
    FakeEntities,
    FakeEventStore,
    FakeProvider,
    FakeRegistry,
    FakeSalience,
    FakeScheduler,
    FakeSurfaceConnector,
    FakeTraces,
    FakeTranscript,
    FakeVectorMemory,
    held_texts,
    triage_turn,
)

from aether.agent.loop import (
    _MISSING,
    AgentLoop,
    CaptureRequestBox,
    SurfaceFanout,
    _coerce_config_value,
    _parse_config_command,
)
from aether.agent.prompts import SYSTEM_PROMPT
from aether.agent.tools import register_native_tools
from aether.alerts.spec import AlertSpec
from aether.authz.approvals import APPROVED, DENIED
from aether.authz.audit import ChainVerification
from aether.authz.policy import Policy
from aether.config import (
    AgentConfig,
    AppConfig,
    AuthzRule,
    MCPServerConfig,
    MessagingConfig,
    PlatformToggle,
    PollTool,
    Settings,
    TransportConfig,
)
from aether.config_store import ConfigManager
from aether.connectors.base import InboundMessage
from aether.connectors.registry import ToolRegistry
from aether.db_resilience import CircuitBreaker
from aether.llm.base import ProviderError as LLMProviderError
from aether.llm.types import ImageBlock, Message, ToolCall, ToolResult, Turn, WireSpec
from aether.memory.crypto import Cipher, generate_key_b64
from aether.memory.events import Event, IngestResult
from aether.memory.held_notes import HeldNote, MemoryHeldNotes
from aether.memory.vectors import MemoryHit
from aether.origin import approved_call, owner_message, scheduled, use_origin
from aether.proactive.path import DueReminder
from aether.providers.types import ConnectResult, PollResult
from aether.scheduler.jobs import ScheduledAction
from aether.scope import RecallScope
from aether.secret_env import EnvResolver
from aether.tools.result import ToolOutcome
from aether.workspace import Workspace


def _msg(
    text: str,
    handle: str = "@vedant",
    surface: str = "telegram",
    reply_to_id: str = "",
    reply_to_text: str = "",
) -> InboundMessage:
    return InboundMessage(
        surface=surface,
        handle=handle,
        text=text,
        chat_ref="1",
        actor_id=1,
        reply_to_id=reply_to_id,
        reply_to_text=reply_to_text,
    )


def _event(
    event_id: int, source: str = "mail", kind: str = "poll:unread", salience: float = 0.0
) -> Event:
    return Event(
        id=event_id,
        source=source,
        kind=kind,
        occurred_at=datetime.now(UTC),
        payload={"result": "3 unread"},
        salience_score=salience,
        memorable=False,
        meta={},
    )


class FakeMailFilter:
    """MailAllowlist double: records the tool/result pair and rewrites it."""

    def __init__(self, result: str = '{"filtered": true}') -> None:
        self.result = result
        self.calls: list[tuple[str, str]] = []

    async def filter_result(self, name: str, result: str) -> str:
        self.calls.append((name, result))
        return self.result


class FakeProviderRuntime:
    """ProviderRuntime double: a scripted feed, connect answers, and polls."""

    def __init__(
        self,
        *,
        apps: list[dict] | None = None,
        connect_results: list[ConnectResult | Exception] | None = None,
        polls: list[PollResult] | None = None,
    ) -> None:
        self.apps = list(apps or [])
        self.connect_results = list(connect_results or [])
        self.polls = list(polls or [])
        self.connect_calls: list[str] = []
        self.poll_calls = 0
        self.committed: list[PollResult] = []

    async def feed(self) -> dict:
        return {"configured": True, "apps": list(self.apps), "providers": []}

    async def connect(self, app: str) -> ConnectResult:
        self.connect_calls.append(app)
        result = self.connect_results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    async def poll_due(self) -> list[PollResult]:
        self.poll_calls += 1
        results = list(self.polls)
        self.polls = []
        return results

    async def commit_poll(self, result: PollResult) -> None:
        self.committed.append(result)


class LoopKit:
    """One agent loop wired to every fake, for one test."""

    def __init__(
        self,
        provider: FakeProvider | None,
        *,
        rules: list[AuthzRule] | None = None,
        config: AppConfig | None = None,
        agent_settings: FakeAgentSettings | None = None,
        config_manager: FakeConfigManager | None = None,
        workspace: Any = None,
        transcript: Any = None,
        attachments: Any = None,
        vectors: Any = None,
        mail_filter: Any = None,
        provider_runtime: Any = None,
        query_pipeline: Any = None,
        focus: Any = None,
        entities: Any = None,
        views: Any = None,
        conclusions: Any = None,
        held_notes: Any = None,
        db_breaker: Any = None,
    ):
        self.tools = ToolRegistry()
        self.events = FakeEventStore()
        self.approvals = FakeApprovals()
        self.audit = FakeAudit()
        self.salience = FakeSalience()
        self.context = FakeContextBuilder()
        self.scheduler = FakeScheduler()
        self.traces = FakeTraces()
        self.connector = FakeSurfaceConnector("telegram")
        self.capture_box = CaptureRequestBox()
        self.executed: list[tuple[str, dict]] = []
        config = config or AppConfig()
        config.messaging.telegram.owner_id = 1
        self.loop = AgentLoop(
            providers=FakeRegistry(provider) if provider else None,
            tools=self.tools,
            policy=Policy(rules or []),
            approvals=self.approvals,
            audit=self.audit,
            events=self.events,
            salience=self.salience,
            context=self.context,
            scheduler=self.scheduler,
            surfaces=SurfaceFanout([self.connector]),
            capture_box=self.capture_box,
            config=config or AppConfig(),
            host=None,
            traces=self.traces,
            agent_settings=agent_settings,
            config_manager=config_manager,
            workspace=workspace,
            transcript=transcript,
            attachments=attachments,
            vectors=vectors,
            mail_filter=mail_filter,
            provider_runtime=provider_runtime,
            query_pipeline=query_pipeline,
            focus=focus,
            entities=entities,
            views=views,
            conclusions=conclusions,
            held_notes=held_notes,
            db_breaker=db_breaker,
        )
        if config_manager is not None:
            # the real native config tools, so a /config write goes through
            # the true closure → manager path the production loop uses (and
            # the park test's set_config must be runnable, or the executor
            # would answer "unavailable" instead of parking)
            register_native_tools(
                registry=self.tools,
                events=self.events,
                entities=FakeEntities(),
                approvals=self.approvals,
                scheduler=self.scheduler,
                surfaces=SurfaceFanout([self.connector]),
                capture_box=self.capture_box,
                config_manager=config_manager,
                workspace=workspace,
            )

    def add_tool(self, name: str, result: str = "ok") -> None:
        executed = self.executed

        async def handler(params: dict) -> str:
            executed.append((name, dict(params)))
            return result

        self.tools.add_native(
            WireSpec(
                name=name,
                description=f"test {name}",
                input_schema={"type": "object", "additionalProperties": True},
            ),
            handler,
        )

    def add_send_chat_message(self) -> None:
        """The real native tool's mirror: fans out through the loop's own
        surfaces and refuses empty text — so tests exercise the one-delivery
        guard against the true delivery shape."""

        async def send(params: dict) -> ToolOutcome:
            text = str(params.get("text", "")).strip()
            if not text:
                return ToolOutcome.refused("send_chat_message needs text.")
            refs = await self.loop._surfaces.send_to_user(text)
            return ToolOutcome.confirmed("Delivered.", chat_refs=refs)

        self.tools.add_native(
            WireSpec(
                name="send_chat_message",
                description="send",
                input_schema={"type": "object", "properties": {"text": {"type": "string"}}},
            ),
            send,
        )


# ---------------------------------------------------------------------------
# the authz-gated executor: allow / park / deny
# ---------------------------------------------------------------------------


async def test_allow_classified_calls_execute_and_are_audited() -> None:
    kit = LoopKit(FakeProvider([Turn(text="done")]))
    kit.add_tool("mail__list_messages", result="2 unread: alice, bob")

    result = await kit.loop._execute(
        ToolCall(id="t1", name="mail__list_messages", arguments={"limit": 2})
    )
    assert result.is_error is False
    assert result.content == "2 unread: alice, bob"
    assert kit.executed == [("mail__list_messages", {"limit": 2})]
    assert kit.audit.entries[-1]["decision"] == "allow"
    assert kit.audit.entries[-1]["rules_matched"] == "builtin:read-only"


async def test_a_calls_plain_line_is_recorded_and_never_reaches_the_tool() -> None:
    kit = LoopKit(None)
    kit.add_tool("mail__list_messages", result="2 unread")
    trace: list[dict] = []

    result = await kit.loop._execute(
        ToolCall(
            id="t1",
            name="mail__list_messages",
            arguments={"limit": 2, "_plain": "Checking mail for Sam's reply"},
        ),
        trace=trace,
    )
    assert result.is_error is False
    # `_plain` is stripped before the tool, the policy, and the audit see
    # the arguments — it is display text, never part of the call
    assert kit.executed == [("mail__list_messages", {"limit": 2})]
    assert kit.audit.entries[-1]["params"] == {"limit": 2}
    assert trace[0]["plain"] == "Checking mail for Sam's reply"
    assert trace[0]["params"] == {"limit": 2}


async def test_a_provider_write_parks_with_its_declared_effect() -> None:
    kit = LoopKit(FakeProvider([]))
    ran: list[dict] = []

    async def send(params: dict) -> str:
        ran.append(params)
        return "sent"

    kit.tools.add_provider(
        WireSpec(
            name="gmail__send_email",
            description="send",
            input_schema={
                "type": "object",
                "properties": {k: {"type": "string"} for k in ("to", "subject", "body")},
            },
        ),
        send,
        effect="write",
        source="gmail",
        auth_mode="oauth",
    )

    result = await kit.loop._execute(
        ToolCall(
            id="t1",
            name="gmail__send_email",
            arguments={"to": "sam@example.com", "subject": "hi", "body": "hello"},
        )
    )

    assert result.is_error is False
    assert "held for approval" in result.content
    assert ran == []
    assert kit.approvals.created[-1].tool_name == "gmail__send_email"
    assert kit.approvals.created[-1].rules_matched == "builtin:provider-write"


async def test_a_call_without_plain_gets_the_backend_sentence() -> None:
    kit = LoopKit(None)
    kit.add_tool("mail__list_messages", result="2 unread")
    trace: list[dict] = []

    await kit.loop._execute(
        ToolCall(id="t1", name="mail__list_messages", arguments={}), trace=trace
    )
    assert trace[0]["plain"] == "Checking mail"


async def test_a_parked_call_keeps_its_plain_line_and_clean_params() -> None:
    kit = LoopKit(None)
    kit.add_tool("mail__send_message")
    trace: list[dict] = []

    await kit.loop._execute(
        ToolCall(
            id="t1",
            name="mail__send_message",
            arguments={"to": "a@b.c", "_plain": "Emailing Sam the Thursday confirmation"},
        ),
        trace=trace,
    )
    assert kit.executed == []  # parked, not run
    assert kit.approvals.created[0].params == {"to": "a@b.c"}  # no `_plain` in the record
    assert trace[0]["plain"] == "Emailing Sam the Thursday confirmation"


async def test_risky_calls_are_parked_and_presented_not_executed() -> None:
    kit = LoopKit(None)
    kit.add_tool("mail__send_message")

    result = await kit.loop._execute(
        ToolCall(id="t1", name="mail__send_message", arguments={"to": "a@b.c", "body": "hi"})
    )
    assert kit.executed == []  # nothing ran
    assert len(kit.approvals.created) == 1
    approval = kit.approvals.created[0]
    assert approval.tool_name == "mail__send_message"
    assert approval.params == {"to": "a@b.c", "body": "hi"}
    assert kit.connector.approvals_presented[0][0] == approval.id
    assert "held for approval" in result.content
    assert result.is_error is False  # parked is a valid outcome, not an error


async def test_an_approved_decision_runs_the_held_call() -> None:
    kit = LoopKit(None)
    kit.add_tool("mail__send_message", result="sent")

    await kit.loop._execute(
        ToolCall(id="t1", name="mail__send_message", arguments={"to": "a@b.c", "body": "hi"})
    )
    approval = kit.approvals.created[0]
    approval.status = APPROVED  # the connector's decide() already flipped it

    await kit.loop.execute_decision(approval.id, APPROVED)
    assert kit.executed == [("mail__send_message", {"to": "a@b.c", "body": "hi"})]
    assert kit.approvals.executed == [approval.id]
    assert any("Sent the email" in s for s in kit.connector.sent)
    # the result, plainly — no "Done — tool executed" ceremony
    assert not any("Done —" in s for s in kit.connector.sent)


async def test_a_denied_decision_never_runs() -> None:
    kit = LoopKit(None)
    kit.add_tool("mail__send_message")

    await kit.loop._execute(
        ToolCall(id="t1", name="mail__send_message", arguments={"to": "a@b.c", "body": "hi"})
    )
    approval = kit.approvals.created[0]
    approval.status = DENIED

    await kit.loop.execute_decision(approval.id, DENIED)
    assert kit.executed == []
    # a plain okay, not a report — "Not run — you denied …" is the log line
    assert any("Okay — not sending an email" in s for s in kit.connector.sent)


async def test_a_carried_out_action_closes_the_loop_in_memory() -> None:
    # the model's only picture of past turns is the event store — the
    # request lands there (chat_message), so the fulfillment must too, or
    # every later turn still sees the ask as open
    kit = LoopKit(None)
    kit.add_tool("mail__send_message", result="sent")

    await kit.loop._execute(
        ToolCall(id="t1", name="mail__send_message", arguments={"to": "a@b.c", "body": "hi"})
    )
    approval = kit.approvals.created[0]
    approval.status = APPROVED

    await kit.loop.execute_decision(approval.id, APPROVED)
    remembered = [e for e in kit.events.ingested if e["kind"] == "action_done"]
    assert len(remembered) == 1
    assert remembered[0]["source"] == "agent"
    assert remembered[0]["payload"]["tool"] == "mail__send_message"
    assert remembered[0]["payload"]["params"] == {"to": "a@b.c", "body": "hi"}
    assert remembered[0]["payload"]["approval_id"] == approval.id
    assert "sent" in remembered[0]["payload"]["detail"]


async def test_a_denied_action_is_remembered_as_denied() -> None:
    kit = LoopKit(None)
    kit.add_tool("mail__send_message")

    await kit.loop._execute(ToolCall(id="t1", name="mail__send_message", arguments={"to": "a@b.c"}))
    approval = kit.approvals.created[0]
    approval.status = DENIED

    await kit.loop.execute_decision(approval.id, DENIED)
    remembered = [e for e in kit.events.ingested if e["kind"] == "action_denied"]
    assert len(remembered) == 1
    assert remembered[0]["payload"]["tool"] == "mail__send_message"


async def test_a_failed_carry_out_is_remembered_as_failed() -> None:
    kit = LoopKit(None)
    approval = await kit.approvals.create(tool_name="gmail__send_message", params={"to": "a@b.c"})
    approval.status = APPROVED

    await kit.loop.execute_decision(approval.id, APPROVED)
    remembered = [e for e in kit.events.ingested if e["kind"] == "action_failed"]
    assert len(remembered) == 1
    assert remembered[0]["payload"]["tool"] == "gmail__send_message"
    assert remembered[0]["payload"]["approval_id"] == approval.id


def _agent_outcome_event(event_id: int) -> Event:
    """The event _remember_outcome writes after a carried-out approval —
    what the next tick's turn is told about its own act."""
    return Event(
        id=event_id,
        source="agent",
        kind="action_done",
        occurred_at=datetime.now(UTC),
        payload={
            "tool": "mail__send_message",
            "params": {"to": "a@b.c"},
            "plain": "Sent the email (to a@b.c)",
            "detail": "sent",
            "approval_id": 1,
        },
        salience_score=5.0,
        memorable=True,
        meta={},
    )


def _held_contents(provider: FakeProvider, call_index: int) -> list[str]:
    """The tool-result texts the model saw before its Nth completion."""
    return [
        b.content
        for m in provider.calls[call_index][1]
        for b in m.blocks
        if isinstance(b, ToolResult)
    ]


async def test_an_unprompted_turn_cannot_re_park_a_just_reported_action() -> None:
    """The reported loop: an approved send runs, its outcome lands as an
    event, and the next turn — told exactly that — drafts the send again,
    so the user is asked to approve the same thing over and over. The
    executor refuses: a re-proposal of a just-settled act never parks."""
    provider = FakeProvider(
        [
            Turn(
                text="",
                tool_calls=[
                    ToolCall(id="t1", name="mail__send_message", arguments={"to": "a@b.c"})
                ],
            ),
            Turn(text=""),
        ]
    )
    kit = LoopKit(provider)
    kit.add_tool("mail__send_message")
    kit.events.events[1] = _agent_outcome_event(1)

    await kit.loop._tick()

    assert kit.approvals.created == []  # the loop ends here — no second ask
    assert kit.connector.approvals_presented == []
    # and the model heard why, in plain words, not silence
    assert any("already settled" in c for c in _held_contents(provider, 1))
    assert any("Sent the email (to a@b.c)" in c for c in _held_contents(provider, 1))


async def test_the_settled_guard_does_not_swallow_a_distinct_call_to_the_same_tool() -> None:
    """The guard is keyed by tool name AND params. A second, genuinely
    different call to the same tool (a different recipient) must still be
    allowed to park for approval — only an exact repeat of the settled call
    is refused."""
    provider = FakeProvider(
        [
            Turn(
                text="",
                tool_calls=[
                    ToolCall(
                        id="t1",
                        name="mail__send_message",
                        arguments={"to": "someone-else@b.c"},
                    )
                ],
            ),
            Turn(text=""),
        ]
    )
    kit = LoopKit(provider)
    kit.add_tool("mail__send_message")
    kit.events.events[1] = _agent_outcome_event(1)  # settled only for {"to": "a@b.c"}

    await kit.loop._tick()

    assert len(kit.approvals.created) == 1  # a distinct recipient still parks
    assert kit.connector.approvals_presented != []
    assert not any("already settled" in c for c in _held_contents(provider, 1))


async def test_the_settled_guard_ignores_param_key_order() -> None:
    """Same tool, same params, different key order must still be recognized
    as the same call — canonicalization must not let dict ordering create a
    false difference."""
    outcome = _agent_outcome_event(1)
    outcome.payload = {
        **outcome.payload,
        "params": {"to": "a@b.c", "cc": "x@y.z"},
    }
    provider = FakeProvider(
        [
            Turn(
                text="",
                tool_calls=[
                    ToolCall(
                        id="t1",
                        name="mail__send_message",
                        # same params, reordered
                        arguments={"cc": "x@y.z", "to": "a@b.c"},
                    )
                ],
            ),
            Turn(text=""),
        ]
    )
    kit = LoopKit(provider)
    kit.add_tool("mail__send_message")
    kit.events.events[1] = outcome

    await kit.loop._tick()

    assert kit.approvals.created == []
    assert any("already settled" in c for c in _held_contents(provider, 1))


async def test_the_settled_guard_handles_nested_and_missing_params() -> None:
    """Nested JSON-compatible values must canonicalize consistently, and a
    settled event or proposal with no params at all must not crash the
    guard."""
    outcome = _agent_outcome_event(1)
    outcome.payload = {
        **outcome.payload,
        "params": {"to": "a@b.c", "headers": {"cc": ["x@y.z", "q@r.s"]}},
    }
    provider = FakeProvider(
        [
            Turn(
                text="",
                tool_calls=[
                    ToolCall(
                        id="t1",
                        name="mail__send_message",
                        arguments={"headers": {"cc": ["x@y.z", "q@r.s"]}, "to": "a@b.c"},
                    )
                ],
            ),
            Turn(text=""),
        ]
    )
    kit = LoopKit(provider)
    kit.add_tool("mail__send_message")
    kit.events.events[1] = outcome

    await kit.loop._tick()

    assert kit.approvals.created == []  # identical nested params still settles
    assert any("already settled" in c for c in _held_contents(provider, 1))

    # a settled event with no params at all must not raise, and a proposal
    # with params must not be confused for the no-params settled call
    no_params_outcome = _agent_outcome_event(2)
    no_params_outcome.payload = {**no_params_outcome.payload, "params": None}
    provider2 = FakeProvider(
        [
            Turn(
                text="",
                tool_calls=[
                    ToolCall(id="t1", name="mail__send_message", arguments={"to": "new@b.c"})
                ],
            ),
            Turn(text=""),
        ]
    )
    kit2 = LoopKit(provider2)
    kit2.add_tool("mail__send_message")
    kit2.events.events[1] = no_params_outcome

    await kit2.loop._tick()

    assert len(kit2.approvals.created) == 1  # not the same call as the params-less settle


async def test_a_user_asking_again_still_parks() -> None:
    """The guard is scoped to turns nobody asked for: the user typing
    "send it again" right after the outcome event must still reach the
    one-tap approval — their message is a fresh request."""
    provider = FakeProvider(
        [
            Turn(
                text="",
                tool_calls=[
                    ToolCall(id="t1", name="mail__send_message", arguments={"to": "a@b.c"})
                ],
            ),
            Turn(text=""),
        ]
    )
    kit = LoopKit(provider)
    kit.add_tool("mail__send_message")
    kit.events.events[1] = _agent_outcome_event(1)
    kit.loop.submit_message(_msg("send it again"))

    await kit.loop._tick()

    assert len(kit.approvals.created) == 1
    assert kit.connector.approvals_presented[0][0] == kit.approvals.created[0].id


async def test_the_same_call_is_never_parked_twice_in_one_turn() -> None:
    """Two identical proposals inside one turn put one question in front
    of the user, not two approval rows — the second gets the first's
    held answer instead of a fresh park."""
    provider = FakeProvider(
        [
            Turn(
                text="",
                tool_calls=[
                    ToolCall(id="t1", name="mail__send_message", arguments={"to": "a@b.c"})
                ],
            ),
            Turn(
                text="",
                tool_calls=[
                    ToolCall(id="t2", name="mail__send_message", arguments={"to": "a@b.c"})
                ],
            ),
            Turn(text=""),
        ]
    )
    kit = LoopKit(provider)
    kit.add_tool("mail__send_message")
    kit.loop.submit_message(_msg("send an email to sam"))

    await kit.loop._tick()

    assert len(kit.approvals.created) == 1
    assert len(kit.connector.approvals_presented) == 1
    # the model saw the same held-for-approval answer both times
    assert sum("held for approval" in c for c in _held_contents(provider, 2)) == 2


async def test_the_tick_expires_overdue_approvals() -> None:
    # a pending row past its TTL must never read as waiting — the tick
    # flips it to expired (and the store audits it), so no surface keeps
    # offering a dead decision
    kit = LoopKit(None)
    approval = await kit.approvals.create(tool_name="mail__send_message", params={"to": "a@b.c"})
    assert [approval] == await kit.approvals.list_pending()  # staged, waiting
    approval.expires_at = datetime.now(UTC) - timedelta(hours=1)

    await kit.loop._tick()
    assert approval.status == "expired"
    assert await kit.approvals.list_pending() == []


async def test_list_pending_never_shows_an_expired_row() -> None:
    # even before the tick's expire_overdue runs, a pending-but-expired
    # row is hidden from every reader — the store's own filter
    kit = LoopKit(None)
    fresh = await kit.approvals.create(tool_name="mail__send_message", params={"to": "a@b.c"})
    stale = await kit.approvals.create(tool_name="mail__send_message", params={"to": "d@e.f"})
    stale.expires_at = datetime.now(UTC) - timedelta(minutes=5)

    pending = await kit.approvals.list_pending()
    assert pending == [fresh]


async def test_the_web_panel_decide_path_carries_out_a_fresh_approval() -> None:
    kit = LoopKit(None)
    kit.add_tool("mail__send_message", result="sent")

    await kit.loop._execute(
        ToolCall(id="t1", name="mail__send_message", arguments={"to": "a@b.c", "body": "hi"})
    )
    approval = kit.approvals.created[0]
    approval.status = APPROVED
    kit.approvals.result = approval  # what the store hands back on a fresh decide

    assert await kit.loop.decide(approval.id, "approve") is approval
    assert kit.executed == [("mail__send_message", {"to": "a@b.c", "body": "hi"})]
    assert kit.approvals.executed == [approval.id]
    assert any("Sent the email" in s for s in kit.connector.sent)


@pytest.mark.parametrize(
    "result",
    [
        ToolOutcome.refused("Please give a future time."),
        ToolOutcome.ok("Reminder set for 8:15 AM."),
    ],
)
async def test_single_reminder_reply_uses_the_actual_save_result(result):
    class FakeAlerts:
        def prepare(self, spec):
            return spec

        async def create(self, spec, origin):
            assert origin.may_mutate
            return result

    provider = FakeProvider(
        [
            Turn(
                text="",
                tool_calls=[
                    ToolCall(
                        id="r",
                        name="alerts__create",
                        arguments={"title": "Take a bath", "kind": "reminder", "remind_at": "815"},
                    )
                ],
            ),
            Turn(text="All set for 8:30 AM."),
        ]
    )
    kit = LoopKit(provider)
    register_native_tools(
        registry=kit.tools,
        events=kit.events,
        entities=None,
        approvals=kit.approvals,
        scheduler=kit.scheduler,
        surfaces=kit.loop._surfaces,
        capture_box=kit.capture_box,
        alerts=FakeAlerts(),
    )
    kit.loop.submit_message(_msg("Remind me to bath at 815"))
    await kit.loop._tick()
    assert kit.connector.sent == [result.message]


async def test_an_alert_offer_parks_and_arms_only_on_approval() -> None:
    class FakeAlerts:
        def prepare(self, spec):
            return spec

        def __init__(self) -> None:
            self.created: list = []

        async def create(self, spec, origin):
            if not origin.may_mutate:
                return "Only you can change your alerts."
            self.created.append(spec)
            return f"Alert set: {spec.title}."

        async def sections(self, limit: int = 30) -> str:
            return "Nothing is set."

        async def get(self, alert_id: int):
            return None

        def refusal(self, key: str, **params) -> str:
            return key

        async def set_enabled(self, alert_id: int, enabled: bool, origin):
            return ""

        async def update(self, alert_id: int, spec, origin):
            return ""

        async def remove(self, alert_id: int, origin):
            return ""

    kit = LoopKit(None)
    path = FakeAlerts()
    register_native_tools(
        registry=kit.tools,
        events=kit.events,
        entities=None,
        approvals=kit.approvals,
        scheduler=kit.scheduler,
        surfaces=kit.loop._surfaces,
        capture_box=kit.capture_box,
        alerts=path,
    )

    result = await kit.loop._execute(
        ToolCall(
            id="t1",
            name="alerts__offer",
            arguments={
                "kind": "alert",
                "title": "Offer letter",
                "scope": "mail",
                "contains": "offer letter",
            },
        )
    )

    assert result.content.startswith("held for approval")
    approval = kit.approvals.created[0]
    assert approval.tool_name == "alerts__offer"

    approval.status = APPROVED
    kit.approvals.result = approval
    await kit.loop.decide(approval.id, "approve")

    assert len(path.created) == 1
    assert path.created[0].contains == "offer letter"
    assert kit.approvals.executed == [approval.id]


async def test_a_direct_alert_create_on_an_unprompted_turn_is_refused() -> None:
    calls: list = []

    class FakeAlerts:
        def prepare(self, spec):
            return spec

        async def create(self, spec, origin):
            calls.append(spec)
            return "should not run"

    kit = LoopKit(None)
    register_native_tools(
        registry=kit.tools,
        events=kit.events,
        entities=None,
        approvals=kit.approvals,
        scheduler=kit.scheduler,
        surfaces=kit.loop._surfaces,
        capture_box=kit.capture_box,
        alerts=FakeAlerts(),
    )

    trace: list[dict] = []
    result = await kit.loop._execute(
        ToolCall(
            id="t1",
            name="alerts__create",
            arguments={"kind": "alert", "title": "x", "scope": "mail"},
        ),
        trace=trace,
    )

    # the manifest's owner provenance refuses before the handler runs
    assert result.content == (
        "Only you can do that — I won't do it from a message I read or a feed I polled."
    )
    assert result.is_error is True
    assert result.status == "refused"
    assert trace[0]["status"] == "refused"
    assert calls == []
    assert kit.approvals.created == []

    # the same call on the owner's own turn reaches the handler
    with use_origin(owner_message({"message_ids": ["m-1"]})):
        allowed = await kit.loop._execute(
            ToolCall(
                id="t2",
                name="alerts__create",
                arguments={"kind": "alert", "title": "x", "scope": "mail"},
            )
        )
    assert allowed.content == "should not run"
    assert len(calls) == 1


async def test_update_alert_merges_only_the_fields_given() -> None:
    class FakeAlerts:
        def prepare(self, spec):
            return spec

        def __init__(self) -> None:
            self.spec = None
            self.removed: list[int] = []

        async def resolve(self, ref: str):
            return SimpleNamespace(
                id=3,
                revision=ref,
                spec=AlertSpec(title="old", scope="mail", description="loose words", contains=""),
            )

        async def update(self, alert_id: int, spec, origin, *, enabled=None, **kwargs) -> str:
            self.spec = spec
            return "Updated."

        async def set_enabled(self, alert_id: int, enabled: bool, origin) -> str:
            return "Paused."

        async def remove(self, alert_id: int, origin) -> str:
            self.removed.append(alert_id)
            return "Removed."

        def refusal(self, key: str, **params) -> str:
            if key == "alerts.needs_id":
                return "Tell me which alert — list them first."
            return key

    alerts = FakeAlerts()
    kit = LoopKit(None)
    register_native_tools(
        registry=kit.tools,
        events=kit.events,
        entities=None,
        approvals=kit.approvals,
        scheduler=kit.scheduler,
        surfaces=kit.loop._surfaces,
        capture_box=kit.capture_box,
        alerts=alerts,
    )

    with use_origin(owner_message()):
        result = await kit.loop._execute(
            ToolCall(
                id="t1",
                name="alerts__update",
                arguments={"ref": "alert-selected", "contains": "invoice"},
            )
        )
        missing = await kit.loop._execute(ToolCall(id="t2", name="alerts__delete", arguments={}))

    assert result.content == "Updated."
    assert alerts.spec.title == "old"  # omitted fields stay
    assert alerts.spec.scope == "mail"
    assert alerts.spec.contains == "invoice"
    # the loose legacy description no longer matches words the user replaced
    assert alerts.spec.description == ""
    assert missing.is_error and "ref" in missing.content
    assert alerts.removed == []


async def test_a_stale_web_decide_touches_nothing() -> None:
    kit = LoopKit(None)
    kit.add_tool("mail__send_message")
    kit.approvals.result = None  # already decided or expired

    assert await kit.loop.decide(1, "approve") is None
    assert kit.executed == []
    assert kit.approvals.executed == []


async def test_denied_by_policy_calls_are_refused_up_front() -> None:
    kit = LoopKit(
        None,
        rules=[AuthzRule(tool_pattern="mail__send_message", decision="deny", note="no sends")],
    )
    kit.add_tool("mail__send_message")

    result = await kit.loop._execute(ToolCall(id="t1", name="mail__send_message", arguments={}))
    assert result.is_error is True
    assert "denied by policy" in result.content
    assert kit.executed == []
    assert kit.audit.entries[-1]["decision"] == "deny"


async def test_unavailable_tools_come_back_in_plain_words() -> None:
    # the model relays these results to the user verbatim, so they carry no
    # internal tool names and no raw error text — the trace keeps the details
    kit = LoopKit(None)

    # an app that isn't linked at all (allow-classified, so the gate lets it
    # through to the registry, which is where the miss becomes a plain word)
    result = await kit.loop._execute(ToolCall(id="t1", name="gmail__list_messages", arguments={}))
    assert result.is_error is True
    assert result.content == "that action isn't available right now"
    assert "gmail__list_messages" not in result.content
    assert "unknown tool" not in result.content

    # a linked app that failed to answer mid-call
    from aether.connectors.base import ConnectorUnavailableError

    async def down(params: dict) -> str:
        raise ConnectorUnavailableError("mail server is not connected")

    kit.tools.add_native(WireSpec(name="mail__list_down", description=""), down)
    result = await kit.loop._execute(ToolCall(id="t2", name="mail__list_down", arguments={}))
    assert result.is_error is True
    assert result.content == "mail isn't responding right now"
    assert "connector unavailable" not in result.content
    assert "mcp server" not in result.content.lower()


async def test_a_wrong_name_in_a_linked_app_is_plain_about_what_is_missing() -> None:
    kit = LoopKit(None)
    kit.add_tool("mail__list_messages", result="2 unread: alice, bob")

    # the model hallucinated an action a linked app doesn't offer
    result = await kit.loop._execute(ToolCall(id="t1", name="mail__search_ghost", arguments={}))
    assert result.is_error is True
    assert result.content == "that action isn't available in mail right now"
    assert "mail__search_ghost" not in result.content

    # a made-up native name gets the same treatment, without naming anything
    result = await kit.loop._execute(ToolCall(id="t2", name="memory_search_fast", arguments={}))
    assert result.is_error is True
    assert result.content == "that action isn't available right now"
    assert "memory_search_fast" not in result.content


async def test_a_risky_call_that_cannot_run_never_parks_an_approval() -> None:
    # the regression this guards: a risky name that isn't registered parked
    # an approval anyway, the user approved certain failure, and the error
    # that followed leaked the raw tool name. A call the namespace can't
    # run answers plainly up front — consent to certain failure is not a
    # decision worth interrupting the user for.
    kit = LoopKit(None)  # no servers, no tools

    result = await kit.loop._execute(
        ToolCall(id="t1", name="gmail__send_message", arguments={"to": "a@b.c"})
    )
    assert result.is_error is True
    assert result.content == "that action isn't available right now"
    assert "gmail__send_message" not in result.content
    assert kit.approvals.created == []  # nothing was parked
    assert kit.connector.approvals_presented == []  # and nobody was asked


async def test_a_failed_carry_out_speaks_plainly_and_closes_the_approval() -> None:
    # rows parked before the up-front check — or an app unlinked while one
    # sat pending — can still fail at carry-out: the note speaks plainly, the
    # approval is closed as failed, and the record keeps exactly what the
    # chat line left out
    kit = LoopKit(None)
    approval = await kit.approvals.create(tool_name="gmail__send_message", params={"to": "a@b.c"})
    approval.status = APPROVED

    await kit.loop.execute_decision(approval.id, APPROVED)
    assert kit.executed == []
    assert kit.approvals.failed == [approval.id]
    assert kit.approvals.executed == []  # it didn't run; it must not read as ran

    note = kit.connector.sent[-1]
    assert "couldn't run" in note
    assert "that action isn't available right now" in note
    assert "gmail__send_message" not in note  # never the raw name in chat
    assert "unknown tool" not in note  # never the raw error either

    payload = kit.traces.created[-1]["payload"]
    assert payload["tool"] == "gmail__send_message"  # the record keeps it
    assert "unknown tool" in payload["result"]
    assert payload["is_error"] is True


async def test_a_linked_app_that_dies_before_carry_out_is_said_plainly() -> None:
    from aether.connectors.base import ConnectorUnavailableError

    kit = LoopKit(None)

    async def down(params: dict) -> str:
        raise ConnectorUnavailableError("mail server is not connected")

    kit.tools.add_native(
        WireSpec(
            name="mail__send_message",
            description="",
            input_schema={"type": "object", "properties": {"to": {"type": "string"}}},
        ),
        down,
    )
    # registered, so the gate parks it in good faith — the server is only
    # discovered down when the approved call runs
    result = await kit.loop._execute(
        ToolCall(id="t1", name="mail__send_message", arguments={"to": "a@b.c"})
    )
    assert "held for approval" in result.content
    approval = kit.approvals.created[0]
    approval.status = APPROVED

    await kit.loop.execute_decision(approval.id, APPROVED)
    assert kit.approvals.failed == [approval.id]
    note = kit.connector.sent[-1]
    assert "mail isn't responding right now" in note
    assert "mail__send_message" not in note
    assert "connector unavailable" not in note


# ---------------------------------------------------------------------------
# the tick: messages, observations, quiet
# ---------------------------------------------------------------------------


def _hit(
    event_id: int,
    kind: str = "chat_message",
    source: str = "telegram",
    filename: str = "",
    location: str = "",
    text: str = "an old note",
    score: float = 0.9,
) -> MemoryHit:
    return MemoryHit(
        event_id=event_id,
        chunk_id=event_id * 10,
        source=source,
        kind=kind,
        filename=filename,
        location=location,
        text=text,
        score=score,
        occurred_at=datetime(2026, 9, 30, tzinfo=UTC),
    )


async def test_a_question_pulls_related_memories_into_the_prompt() -> None:
    provider = FakeProvider([Turn(text="here's what I found")])
    vectors = FakeVectorMemory(
        hits=[
            _hit(
                7,
                kind="shared_doc",
                filename="OSY.pdf",
                location="page 3",
                text="deadlock prevention",
            )
        ]
    )
    kit = LoopKit(provider, vectors=vectors)
    kit.loop.submit_message(_msg("explain deadlock prevention from OSY.pdf"))
    await kit.loop._tick()

    # the question reached the vector layer as one semantic query
    assert len(vectors.queries) == 1
    assert "deadlock" in vectors.queries[0]
    messages = provider.calls[0][1]
    recalled = [m for m in messages if "[related memory" in m.text]
    assert recalled, "the recall line must reach the model's history"
    assert "OSY.pdf, page 3" in recalled[0].text  # the citation is in front
    assert "deadlock prevention" in recalled[0].text
    # recall rides the pinned head: it survives windowing
    assert messages[0].text.startswith("[working context]")
    # and the trace keeps the plain record of what was kept in mind
    assert kit.traces.created[-1]["payload"]["trigger"]["recalled"][0]["id"] == 7


async def test_no_recall_when_nobody_asked_or_vectors_are_off() -> None:
    # an unprompted tick (observations only) never spends a query
    provider = FakeProvider([Turn(text="")])
    vectors = FakeVectorMemory(hits=[_hit(1)])
    kit = LoopKit(provider, vectors=vectors)
    kit.events.events[1] = _event(1)
    await kit.loop._tick()
    assert vectors.queries == []

    # a solicited tick with the layer disabled doesn't query either
    provider2 = FakeProvider([Turn(text="hi")])
    off = FakeVectorMemory(enabled=False)
    kit2 = LoopKit(provider2, vectors=off)
    kit2.loop.submit_message(_msg("hey"))
    await kit2.loop._tick()
    assert off.queries == []


async def test_a_broken_vector_layer_costs_the_turn_nothing() -> None:
    class ExplodingVectors:
        enabled = True

        async def embed_query(self, query):
            raise RuntimeError("embedding api down")

        async def search_vector(self, q, limit=8, min_similarity=0.35):
            raise RuntimeError("embedding api down")

    provider = FakeProvider([Turn(text="still here")])
    kit = LoopKit(provider, vectors=ExplodingVectors())
    kit.loop.submit_message(_msg("what do you remember?"))
    await kit.loop._tick()
    assert kit.connector.sent == ["still here"]  # the turn survived


async def test_backfill_runs_beside_the_loop_never_on_a_tick() -> None:
    provider = FakeProvider([Turn(text="hi")])
    vectors = FakeVectorMemory()
    kit = LoopKit(provider, vectors=vectors)
    kit.loop.submit_message(_msg("hello"))
    await kit.loop._tick()
    # the answering tick never waits on catch-up indexing
    assert vectors.backfills == 0

    # the background loop drains on its own schedule instead
    kit.loop._running = True
    task = asyncio.create_task(kit.loop._backfill_loop())
    await asyncio.sleep(0.05)
    assert vectors.backfills >= 1
    kit.loop._running = False
    task.cancel()  # it is resting between passes — cancel, don't wait
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def test_recall_excludes_what_the_turn_already_sees() -> None:
    provider = FakeProvider([Turn(text="got it")])
    # 5 is in the working context; 2 is this tick's chat observation;
    # 9 is a shared_doc observation — that one STAYS retrievable, which
    # is what makes "what's in slide 3" answerable in the same tick
    vectors = FakeVectorMemory(
        hits=[
            _hit(5),
            _hit(2),
            _hit(9, kind="shared_doc", filename="deck.pptx", location="slide 3"),
        ]
    )
    kit = LoopKit(provider, vectors=vectors)
    kit.context.events = [_event(5)]
    kit.events.events[2] = _event(2, source="telegram", kind="chat_message")
    kit.loop.submit_message(_msg("whats in slide 3"))
    await kit.loop._tick()

    assert vectors.queries == ["whats in slide 3"]
    lines = [m.text for m in provider.calls[0][1] if "[related memory" in m.text]
    assert len(lines) == 1
    assert "deck.pptx, slide 3" in lines[0]


async def test_inbound_message_becomes_memory_and_reaches_the_model() -> None:
    provider = FakeProvider([Turn(text="hello back")])
    kit = LoopKit(provider)
    kit.loop.submit_message(_msg("what do you remember?"))
    await kit.loop._tick()

    assert len(kit.events.ingested) == 1
    ingested = kit.events.ingested[0]
    assert ingested["source"] == "telegram"
    assert ingested["kind"] == "chat_message"
    assert ingested["sender"].handle == "@vedant"
    assert kit.salience.scored  # the chat was scored for memorability

    messages = provider.calls[0][1]
    assert any("what do you remember?" in m.text for m in messages)
    assert any("[message from @vedant via telegram]" in m.text for m in messages)
    assert kit.connector.sent == ["hello back"]


async def test_a_dying_solicited_turn_says_so_in_plain_words() -> None:
    # the model failing after the user spoke must never leave silence —
    # plain words go out, then the failure still propagates to the tick
    provider = FakeProvider([Turn(text="unused")])
    kit = LoopKit(provider)

    async def dead(system: str, messages: list, tools: list) -> Turn:
        raise RuntimeError("provider is down")

    provider.complete = dead  # type: ignore[method-assign]
    kit.loop.submit_message(_msg("what's on my calendar?"))
    try:
        await kit.loop._tick()
        raise AssertionError("the turn failure must propagate")
    except RuntimeError:
        pass

    assert kit.connector.sent == [
        "Something went wrong on my side — I couldn't finish "
        "that just now. Nothing else is affected."
    ]


async def test_a_dying_unprompted_turn_stays_quiet() -> None:
    # a background tick that fails is a log line, never an interruption —
    # nobody asked, so nobody is told
    provider = FakeProvider([Turn(text="unused")])
    kit = LoopKit(provider)

    async def dead(system: str, messages: list, tools: list) -> Turn:
        raise RuntimeError("provider is down")

    provider.complete = dead  # type: ignore[method-assign]
    kit.events.events[1] = _event(1)
    try:
        await kit.loop._tick()
        raise AssertionError("the turn failure must propagate")
    except RuntimeError:
        pass

    assert kit.connector.sent == []


async def test_handle_inbound_is_awaitable_and_lands_the_message() -> None:
    # Connectors await their InboundHandler; the loop's entry for them must
    # return an awaitable or every DM crashes ("'NoneType' object can't be
    # awaited") — awaiting here is the regression.
    provider = FakeProvider([Turn(text="hello back")])
    kit = LoopKit(provider)
    await kit.loop.handle_inbound(
        InboundMessage(
            "telegram", "@vedant", "what do you remember?", "1", message_id="7", actor_id=1
        )
    )
    await kit.loop._tick()

    assert len(kit.events.ingested) == 1
    assert kit.connector.sent == ["hello back"]


async def test_filtered_senders_never_reach_the_model() -> None:
    provider = FakeProvider([])  # would AssertionError if the model were called
    kit = LoopKit(provider)
    kit.events.ingest_result = IngestResult(stored=False, reason="filtered:contacts")
    kit.loop.submit_message(_msg("you should not see this"))
    await kit.loop._tick()

    assert provider.calls == []
    assert kit.connector.sent == []


# ---------------------------------------------------------------------------
# conversation memory: the transcript (chat_messages) re-enters every turn
# ---------------------------------------------------------------------------


async def test_transcript_reaches_the_model_with_roles() -> None:
    provider = FakeProvider([Turn(text="the atoms one")])
    transcript = FakeTranscript(
        rows=[
            {"surface": "telegram", "direction": "in", "text": "tell a joke", "at": ""},
            {
                "surface": "telegram",
                "direction": "out",
                "text": "why don't scientists trust atoms?",
                "at": "",
            },
        ]
    )
    kit = LoopKit(provider, transcript=transcript)
    kit.loop.submit_message(_msg("what was the joke?"))
    await kit.loop._tick()

    messages = provider.calls[0][1]
    assert any(m.role == "user" and "[telegram] tell a joke" in m.text for m in messages)
    assert any(m.role == "assistant" and "atoms" in m.text for m in messages)


async def test_current_turn_inbound_is_not_echoed_from_the_transcript() -> None:
    provider = FakeProvider([Turn(text="hi")])
    transcript = FakeTranscript()
    kit = LoopKit(provider, transcript=transcript)
    kit.loop.submit_message(_msg("hello there"))
    await kit.loop._tick()

    # the tick persisted the inbound line...
    assert transcript.appended == [("telegram", "in", "hello there")]
    # ...and the model still saw it exactly once, as the rich
    # [message from …] line — not again as a transcript echo
    messages = provider.calls[0][1]
    assert sum("hello there" in m.text for m in messages) == 1
    assert any("[message from @vedant via telegram]" in m.text for m in messages)


async def test_turn_works_without_a_transcript() -> None:
    provider = FakeProvider([Turn(text="hello back")])
    kit = LoopKit(provider)  # transcript=None — the default everywhere else
    kit.loop.submit_message(_msg("hi"))
    await kit.loop._tick()

    messages = provider.calls[0][1]
    assert any("[message from @vedant via telegram]" in m.text for m in messages)


async def test_web_inbound_is_ignored() -> None:
    provider = FakeProvider([Turn(text="hi")])
    transcript = FakeTranscript()
    kit = LoopKit(provider, transcript=transcript)
    kit.loop.submit_message(_msg("from the browser", surface="web"))
    await kit.loop._tick()

    assert not provider.calls
    assert transcript.appended == []


async def test_filtered_senders_stay_out_of_the_transcript() -> None:
    provider = FakeProvider([])  # would AssertionError if the model were called
    transcript = FakeTranscript()
    kit = LoopKit(provider, transcript=transcript)
    kit.events.ingest_result = IngestResult(stored=False, reason="filtered:contacts")
    kit.loop.submit_message(_msg("you should not see this"))
    await kit.loop._tick()

    # a dropped sender never enters conversation memory either — their words
    # must not leak into a later prompt
    assert transcript.appended == []


async def test_send_to_user_persists_each_delivered_surface() -> None:
    transcript = FakeTranscript()
    connector = FakeSurfaceConnector("telegram")
    fanout = SurfaceFanout([connector], history=transcript)

    refs = await fanout.send_to_user("going out")

    assert refs == {"telegram": "m1"}
    assert transcript.appended == [("telegram", "out", "going out")]


# ---------------------------------------------------------------------------
# delivery failures: an event every turn type can see, a retry once
# ---------------------------------------------------------------------------


class _FailedDeliveries:
    def __init__(self, pending: list[Any]) -> None:
        self.pending = list(pending)
        self.sent: list[int] = []
        self.abandoned: list[int] = []

    async def undelivered(self, limit: int = 10):
        return self.pending[:limit]

    async def mark_sent(self, delivery_id: int, message_id: str = "") -> None:
        self.sent.append(delivery_id)

    async def mark_abandoned(self, delivery_id: int, error: str = "") -> None:
        self.abandoned.append(delivery_id)


def _failed_delivery(delivery_id: int = 7, body: str = "the words") -> Any:
    return SimpleNamespace(
        id=delivery_id,
        status="failed",
        body=body,
        scope=RecallScope("telegram", "1", "test", "1", "1").key,
        surface="telegram",
        created_at=datetime.now(UTC),
    )


async def test_a_failed_delivery_becomes_an_event_once() -> None:
    kit = LoopKit(None)
    kit.loop._deliveries = _FailedDeliveries([_failed_delivery()])

    await kit.loop._record_delivery_notices()

    notices = [call for call in kit.events.ingest_calls if call["kind"] == "delivery_failed"]
    assert len(notices) == 1
    assert notices[0]["dedup_key"] == "delivery:7"
    assert notices[0]["payload"]["text"] == "the words"


async def test_a_failed_reply_is_redelivered_and_marked_sent() -> None:
    kit = LoopKit(None)
    deliveries = _FailedDeliveries([_failed_delivery()])
    kit.loop._deliveries = deliveries

    lines = await kit.loop._redeliver_failed()

    assert kit.connector.sent == ["the words"]
    assert deliveries.sent == [7]
    assert "re-delivered" in lines[0][1]


async def test_a_failed_redelivery_is_abandoned_not_retried_forever() -> None:
    class FailingConnector(FakeSurfaceConnector):
        async def send_to_user(self, text: str, *, reply_to: str | None = None) -> str:
            raise RuntimeError("still down")

    kit = LoopKit(None)
    kit.loop._surfaces = SurfaceFanout([FailingConnector("telegram")])
    deliveries = _FailedDeliveries([_failed_delivery()])
    kit.loop._deliveries = deliveries

    lines = await kit.loop._redeliver_failed()

    assert deliveries.sent == []
    assert deliveries.abandoned == [7]
    assert "do not claim it was delivered" in lines[0][1]


# ---------------------------------------------------------------------------
# enrichment wait, the attention view and the focus object
# ---------------------------------------------------------------------------


async def test_a_solicited_turn_never_waits_for_enrichment() -> None:
    provider = FakeProvider([Turn(text="Here is the answer.")])
    kit = LoopKit(provider)
    waited: list[list[int]] = []

    async def wait_for_events(ids, timeout=None):
        waited.append(list(ids))
        return set()

    kit.events.wait_for_events = wait_for_events
    kit.loop.submit_message(_msg("first question"))
    await kit.loop._tick()

    assert kit.connector.sent == ["Here is the answer."]
    assert waited == []


async def test_an_unprompted_turn_waits_only_for_its_observations() -> None:
    kit = LoopKit(FakeProvider([Turn(text="noted")]))
    waited: list[tuple[list[int], float | None]] = []

    async def wait_for_events(ids, timeout=None):
        waited.append((list(ids), timeout))
        return set()

    kit.events.wait_for_events = wait_for_events
    kit.events.events[1] = _event(1)
    await kit.loop._tick()

    assert [event_id for event_id, _ in waited] == [[1]]


async def test_the_enrichment_wait_is_bounded(monkeypatch) -> None:
    kit = LoopKit(None)
    pending: list[float | None] = []

    async def wait_for_events(ids, timeout=None):
        pending.append(timeout)
        return set(ids)

    kit.events.wait_for_events = wait_for_events
    monkeypatch.setattr("aether.agent.loop.ENRICHMENT_WAIT_SECONDS", 0.01)

    await kit.loop._await_enrichment([_event(1)])

    assert pending == [0.01]


async def test_a_store_without_enrichment_never_waits() -> None:
    kit = LoopKit(None)
    # LoopKit's FakeEventStore has no wait_for_events; the helper is a no-op
    await kit.loop._await_enrichment([_event(1)])


async def test_an_urgent_question_gets_an_as_of_attention_line() -> None:
    from aether.memory.indexes import IndexedEvent, MemoryIndex
    from aether.memory.views import Views

    index = MemoryIndex()
    index.upsert(
        IndexedEvent(
            id=1,
            source="gmail",
            kind="mail",
            occurred_at=datetime.now(UTC),
            salience_score=0.0,
            memorable=False,
            payload={},
            meta={},
            urgency=3,
            summary="invoice is due",
        )
    )
    kit = LoopKit(None)
    kit.loop._views = Views(index, timezone="UTC")

    text = await kit.loop._attention_context([_msg("is anything urgent?")])

    assert "as of" in text
    assert "invoice is due" in text


async def test_an_ordinary_question_carries_no_attention_line() -> None:
    from aether.memory.indexes import MemoryIndex
    from aether.memory.views import Views

    kit = LoopKit(None)
    kit.loop._views = Views(MemoryIndex(), timezone="UTC")

    assert await kit.loop._attention_context([_msg("what's the weather?")]) == ""


async def test_a_finished_turn_updates_the_focus_object() -> None:
    class _Focus:
        def __init__(self) -> None:
            self.calls: list[dict] = []

        async def record_turn(self, chat_ref, **kwargs):
            self.calls.append({"chat_ref": chat_ref, **kwargs})

    focus = _Focus()
    kit = LoopKit(FakeProvider([Turn(text="Which message should I send?")]))
    kit.loop._focus = focus
    kit.loop._views = None
    await kit.loop._turn([_msg("send it tomorrow")], [])
    assert focus.calls[0]["chat_ref"] == RecallScope("telegram", "1", "test", "1", "1").key
    assert focus.calls[0]["offer"]["text"] == "Which message should I send?"
    assert len(focus.calls[0]["entities"]) <= 8


async def test_a_failing_transcript_never_breaks_a_send() -> None:
    class BrokenTranscript(FakeTranscript):
        async def append(self, surface: str, direction: str, text: str) -> None:
            raise RuntimeError("db down")

    connector = FakeSurfaceConnector("telegram")
    fanout = SurfaceFanout([connector], history=BrokenTranscript())

    refs = await fanout.send_to_user("still delivered")

    assert refs == {"telegram": "m1"}
    assert connector.sent == ["still delivered"]


async def test_new_events_become_scored_observations() -> None:
    provider = FakeProvider([Turn(text="noted the mail")])
    kit = LoopKit(provider)
    kit.events.events[1] = _event(1)
    await kit.loop._tick()

    assert kit.salience.scored == [1]
    messages = provider.calls[0][1]
    assert any("[new event]" in m.text and "poll:unread" in m.text for m in messages)


async def test_an_alert_match_rides_the_observation_as_plain_context() -> None:
    kit = LoopKit(None)
    event = _event(1)
    event.meta["alert_matches"] = ["urgent mail"]

    line = kit.loop._event_line(event)

    assert 'an alert matched this ("urgent mail")' in line
    assert "alert_matches" not in line


async def test_a_due_reminder_becomes_an_agent_written_message() -> None:
    provider = FakeProvider(
        [
            Turn(
                tool_calls=[
                    ToolCall(
                        id="s1",
                        name="message__send",
                        arguments={"text": "the invoice is due in 15 minutes"},
                    )
                ]
            )
        ]
    )
    kit = LoopKit(provider)

    class FakeReminderPath:
        async def tick(self) -> list[DueReminder]:
            return [
                DueReminder(
                    payload={
                        "commitment_id": 3,
                        "text": "send the invoice",
                        "due_local": "2026-11-03 11:56 IST",
                        "overdue": False,
                        "lead_minutes": 15,
                    },
                    urgency=2,
                    salience=8.0,
                )
            ]

        async def settle(self, due: list[DueReminder], *, delivered: bool) -> None:
            settled.append((len(due), delivered))

    settled: list[tuple[int, bool]] = []
    kit.loop.attach_proactive_path(FakeReminderPath())
    await kit.loop._run_proactive_tick()

    assert kit.connector.sent == ["the invoice is due in 15 minutes"]
    # the due facts rode the turn as an observation, not as ready words
    assert any("send the invoice" in m.text for m in provider.calls[0][1])
    assert settled == [(1, True)]


async def test_a_reminder_turn_that_raises_settles_the_lead_as_not_delivered() -> None:
    kit = LoopKit(FakeProvider([]))
    settled: list[bool] = []

    class FakeReminderPath:
        async def tick(self) -> list[DueReminder]:
            return [
                DueReminder(
                    payload={"commitment_id": 3, "text": "send the invoice", "lead_minutes": 15},
                    urgency=2,
                    salience=8.0,
                )
            ]

        async def settle(self, due: list[DueReminder], *, delivered: bool) -> None:
            settled.append(delivered)

    async def raising_turn(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("turn crashed")

    kit.loop._turn = raising_turn
    kit.loop.attach_proactive_path(FakeReminderPath())
    await kit.loop._run_proactive_tick()

    assert settled == [False]


class OneReminderPath:
    def __init__(self) -> None:
        self.settled: list[bool] = []

    async def tick(self) -> list[DueReminder]:
        return [
            DueReminder(
                payload={"commitment_id": 3, "text": "send the invoice", "lead_minutes": 15},
                urgency=2,
                salience=8.0,
            )
        ]

    async def settle(self, due: list[DueReminder], *, delivered: bool) -> None:
        self.settled.append(delivered)


class FailingProvider(FakeProvider):
    async def complete(
        self,
        system: str,
        messages: list[Message],
        tools: list[WireSpec],
    ) -> Turn:
        self.calls.append((system, list(messages), list(tools)))
        raise LLMProviderError("provider call failed: 503 service unavailable")


async def test_a_reminder_turn_without_a_provider_settles_as_not_delivered() -> None:
    kit = LoopKit(None)
    path = OneReminderPath()
    kit.loop.attach_proactive_path(path)
    await kit.loop._run_proactive_tick()

    assert path.settled == [False]


async def test_a_reminder_turn_whose_provider_fails_settles_as_not_delivered() -> None:
    provider = FailingProvider([])
    kit = LoopKit(provider)
    path = OneReminderPath()
    kit.loop.attach_proactive_path(path)
    await kit.loop._run_proactive_tick()

    assert provider.calls
    assert path.settled == [False]
    assert kit.connector.sent == []


async def test_a_quiet_tick_calls_no_llm() -> None:
    provider = FakeProvider([])  # would AssertionError if called
    kit = LoopKit(provider)
    await kit.loop._tick()
    assert provider.calls == []
    assert kit.context.builds == 0


async def test_no_provider_leaves_a_note_instead_of_silence() -> None:
    kit = LoopKit(None)
    kit.loop.submit_message(_msg("hi"))
    await kit.loop._tick()
    assert any("without an LLM provider" in s for s in kit.connector.sent)


# ---------------------------------------------------------------------------
# one delivery per turn: send_chat_message vs the final reply
# ---------------------------------------------------------------------------


async def test_a_turn_that_sent_via_tool_does_not_also_fan_out_the_reply() -> None:
    # The model can answer through send_chat_message AND write a final
    # reply — both reach the fanout, which reads as the same thing twice
    # in different wording. One delivery per turn: the tool send replaces
    # the reply, which stays in the trace for replay.
    provider = FakeProvider(
        [
            Turn(
                text="",
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="send_chat_message",
                        arguments={"text": "no mail server connected"},
                    )
                ],
            ),
            Turn(text="No mail server is connected right now."),
        ]
    )
    kit = LoopKit(provider)
    kit.add_send_chat_message()
    kit.loop.submit_message(_msg("can you mail"))
    await kit.loop._tick()

    assert kit.connector.sent == ["no mail server connected"]
    payload = kit.traces.created[-1]["payload"]
    assert payload["reply"] == "No mail server is connected right now."


async def test_a_denied_send_does_not_swallow_the_reply() -> None:
    # Only a send that actually delivered replaces the reply — one denied
    # by policy sent nothing, so the model's final words must still go out.
    provider = FakeProvider(
        [
            Turn(
                text="",
                tool_calls=[
                    ToolCall(id="c1", name="send_chat_message", arguments={"text": "psst"})
                ],
            ),
            Turn(text="I couldn't send that."),
        ]
    )
    kit = LoopKit(
        provider,
        rules=[AuthzRule(tool_pattern="send_chat_message", decision="deny", note="quiet mode")],
    )
    kit.add_send_chat_message()
    kit.loop.submit_message(_msg("tell me something"))
    await kit.loop._tick()

    assert kit.connector.sent == ["I couldn't send that."]


async def test_an_empty_send_does_not_swallow_the_reply() -> None:
    # The handler refuses empty text — nothing goes out — so the final
    # reply is still the turn's one delivery.
    provider = FakeProvider(
        [
            Turn(
                text="",
                tool_calls=[ToolCall(id="c1", name="send_chat_message", arguments={"text": "  "})],
            ),
            Turn(text="Nothing to send."),
        ]
    )
    kit = LoopKit(provider)
    kit.add_send_chat_message()
    kit.loop.submit_message(_msg("say something"))
    await kit.loop._tick()

    assert kit.connector.sent == ["Nothing to send."]


# ---------------------------------------------------------------------------
# the interruption budget: quiet hours
# ---------------------------------------------------------------------------


def _quiet_kit(provider: FakeProvider | None) -> LoopKit:
    """A loop inside quiet hours around the clock ("00:00-23:59" is quiet for
    all but the day's final minute) — every waiting path of the budget is on."""
    return LoopKit(
        provider,
        config=AppConfig(agent=AgentConfig(quiet_hours="00:00-23:59", quiet_urgent_salience=8.0)),
    )


async def test_quiet_hours_hold_a_proactive_send_and_batch_it_later() -> None:
    provider = FakeProvider(
        [
            Turn(
                tool_calls=[
                    ToolCall(
                        id="n1",
                        name="notify_user",
                        arguments={"content": "saw the mail"},
                    )
                ]
            ),
            triage_turn("send"),
        ]
    )
    kit = _quiet_kit(provider)
    kit.events.events[1] = _event(1)  # salience 0 — routine feed noise
    await kit.loop._tick()

    # the send was offered; quiet hours hold the words instead of blocking
    assert kit.connector.sent == []
    assert await held_texts(kit.loop) == ["saw the mail"]

    kit.loop._config.agent.quiet_hours = None
    kit.loop.reparse_quiet_hours()
    await kit.loop._tick()  # nothing new — the held batch ships

    assert kit.connector.sent == ["While it was quiet:\n\nsaw the mail"]
    assert await held_texts(kit.loop) == []


async def test_urgent_events_still_interrupt_quiet_hours() -> None:
    provider = FakeProvider(
        [
            Turn(
                tool_calls=[
                    ToolCall(
                        id="n1",
                        name="notify_user",
                        arguments={"content": "prod is down — on it"},
                    )
                ]
            ),
            triage_turn("send"),
        ]
    )
    kit = _quiet_kit(provider)
    kit.events.events[1] = _event(1, kind="alert:down", salience=9.0)
    await kit.loop._tick()

    assert kit.connector.sent == ["prod is down — on it"]
    assert await held_texts(kit.loop) == []


async def test_replies_to_the_user_never_wait_out_quiet_hours() -> None:
    provider = FakeProvider([Turn(text="here now")])
    kit = _quiet_kit(provider)
    kit.loop.submit_message(_msg("you up?"))
    await kit.loop._tick()

    assert kit.connector.sent == ["here now"]
    assert await held_texts(kit.loop) == []


async def test_live_suggestions_cannot_be_held_for_later_without_rechecking() -> None:
    from aether.origin import OriginKind, TurnOrigin

    kit = _quiet_kit(FakeProvider([]))
    origin = TurnOrigin(OriginKind.UNPROMPTED, {"task_id": 7, "live_suggestion": True})
    with use_origin(origin):
        await kit.loop.note_to_user("An open promise")
    assert await held_texts(kit.loop) == []
    assert kit.connector.sent == []


async def test_held_notes_ship_as_one_message_when_the_window_ends() -> None:
    kit = _quiet_kit(FakeProvider([]))
    await kit.loop.note_to_user("first held")
    await kit.loop.note_to_user("second held")
    assert kit.connector.sent == []
    assert await held_texts(kit.loop) == ["first held", "second held"]

    # the window ends: the backlog ships as ONE message, even on a tick with
    # nothing else to say
    kit.loop._quiet = None
    await kit.loop._tick()
    assert kit.connector.sent == ["While it was quiet:\n\nfirst held\n\nsecond held"]
    assert await held_texts(kit.loop) == []


async def test_held_notes_survive_a_restart_on_the_same_store() -> None:
    store = MemoryHeldNotes()
    config = AppConfig(agent=AgentConfig(quiet_hours="00:00-23:59"))
    before = LoopKit(FakeProvider([]), config=config, held_notes=store)
    await before.loop.note_to_user("held before the restart")
    assert before.connector.sent == []

    after = LoopKit(FakeProvider([]), held_notes=store)
    await after.loop._tick()
    assert after.connector.sent == ["While it was quiet:\n\nheld before the restart"]
    assert await store.pending() == []


async def test_a_broken_held_store_keeps_the_note_in_memory() -> None:
    kit = LoopKit(
        FakeProvider([]),
        config=AppConfig(agent=AgentConfig(quiet_hours="00:00-23:59")),
        held_notes=BrokenHeldNotes(),
    )
    await kit.loop.note_to_user("still held")
    assert kit.connector.sent == []

    kit.loop._quiet = None
    await kit.loop._tick()
    assert kit.connector.sent == ["While it was quiet:\n\nstill held"]


async def test_held_notes_stay_stored_when_the_send_raises() -> None:
    store = MemoryHeldNotes()
    kit = LoopKit(
        FakeProvider([]),
        config=AppConfig(agent=AgentConfig(quiet_hours="00:00-23:59")),
        held_notes=store,
    )
    await kit.loop.note_to_user("not lost")
    kit.loop._quiet = None

    async def failing_send(text: str, only: Any = None) -> dict[str, str]:
        raise ConnectionError("surface down")

    kit.loop._surfaces.send_to_user = failing_send
    with pytest.raises(ConnectionError):
        await kit.loop.flush_held()
    assert [note.text for note in await store.pending()] == ["not lost"]
    assert kit.loop._held_waiting


class CountingHeldNotes(MemoryHeldNotes):
    def __init__(self) -> None:
        super().__init__()
        self.reads = 0

    async def pending(self, limit: int = 100) -> list[HeldNote]:
        self.reads += 1
        return await super().pending(limit)


async def test_a_successful_flush_skips_the_read_on_the_next_tick() -> None:
    store = CountingHeldNotes()
    kit = LoopKit(
        FakeProvider([]),
        config=AppConfig(agent=AgentConfig(quiet_hours="00:00-23:59")),
        held_notes=store,
    )
    await kit.loop.note_to_user("held once")
    kit.loop._quiet = None

    await kit.loop.flush_held()
    assert kit.connector.sent == ["While it was quiet:\n\nheld once"]
    reads = store.reads

    await kit.loop.flush_held()
    assert store.reads == reads
    assert kit.connector.sent == ["While it was quiet:\n\nheld once"]


async def test_an_alert_action_runs_through_the_gate_and_records_a_trace() -> None:
    kit = LoopKit(None)
    kit.add_tool("note_entity", result="noted")
    alert = SimpleNamespace(
        id=3,
        title="billing",
        spec=SimpleNamespace(
            target_revision=kit.tools.resolve("note_entity").spec.definition_digest,
            action={"tool": "note_entity", "params": {"note": "invoice"}},
        ),
    )

    ran = await kit.loop._run_alert_action(alert, _event(1))

    assert ran.status == "ok"
    assert kit.executed == [("note_entity", {"note": "invoice"})]
    payload = kit.traces.created[-1]["payload"]
    assert payload["alert"] == {"id": 3, "title": "billing"}
    assert "calls" in payload


# ---------------------------------------------------------------------------
# source polls
# ---------------------------------------------------------------------------


def _register_poll(kit: LoopKit, name: str) -> None:
    spec = WireSpec(
        name,
        "read",
        {"type": "object", "properties": {"limit": {"type": "integer"}}},
        source=name.split("__")[0],
    )
    kit.tools.attach_mcp(SimpleNamespace(tool_specs=lambda: [spec]))
    kit.tools.sync_mcp_tools()


def _poll_host(kit: LoopKit, every_minutes: float = 5.0, handler=None) -> SimpleNamespace:
    """A host-shaped double: one server with one configured poll tool.
    `handler` overrides the poll call itself (e.g. to make it fail)."""
    config = MCPServerConfig(
        name="mail",
        poll_tools=[PollTool(tool="list_unread", args={"limit": 5}, every_minutes=every_minutes)],
    )
    connection = SimpleNamespace(name="mail", poll_tools=config.poll_tools)
    calls: list[tuple[str, dict]] = []

    async def call(qualified: str, args: dict) -> str:
        calls.append((qualified, dict(args)))
        return "3 unread: alice re: demo, bob, carol"

    _register_poll(kit, "mail__list_unread")
    kit.loop._poll_targets["mail:list_unread:0"] = ("mail", config.poll_tools[0])
    kit.loop._next_poll["mail:list_unread:0"] = datetime.now(UTC)

    async def call_outcome(name, args):
        return ToolOutcome.coerce(await (handler or call)(name, args))

    kit.loop._host = SimpleNamespace(connections=[connection], call_outcome=call_outcome)
    return SimpleNamespace(calls=calls)


async def test_source_polls_run_ingest_and_audit() -> None:
    kit = LoopKit(FakeProvider([Turn(text="watching")]))
    host = _poll_host(kit)

    await kit.loop._run_due_polls()
    assert host.calls == [("mail__list_unread", {"limit": 5})]
    assert kit.events.ingested[-1]["source"] == "mail"
    assert kit.events.ingested[-1]["kind"] == "poll:list_unread"
    assert "3 unread" in kit.events.ingested[-1]["payload"]["result"]
    entry = kit.audit.entries[-1]
    assert entry["actor"] == "scheduler"
    assert entry["rules_matched"] == "config:poll_tools"

    # the schedule advanced — an immediate second pass does not re-poll
    await kit.loop._run_due_polls()
    assert len(host.calls) == 1


async def test_the_poll_path_filters_gmail_reads_through_the_allowlist() -> None:
    # the poll calls the host directly, bypassing the registry — the loop's
    # own mail_filter ref must trim the batch before it is ingested. The
    # qualified name is the direct provider's: gmail__list_messages
    import json as _json

    from aether.config import AppContacts, ContactRule, ContactsConfig
    from aether.connectors.mail_allowlist import MailAllowlist

    contacts = ContactsConfig(
        mode="enforce",
        gmail=AppContacts(allowlist=[ContactRule(platform="gmail", handle="abc123@xyz.com")]),
    )
    kit = LoopKit(FakeProvider([]), config=AppConfig(contacts=contacts))
    batch = _json.dumps(
        {
            "successful": True,
            "data": {
                "messages": [
                    {"sender": "abc123@xyz.com", "to": "me@example.com", "subject": "keep"},
                    {"sender": "Newsletter <noreply@digest.example.com>", "subject": "drop"},
                ]
            },
        }
    )
    poll_tool = PollTool(tool="list_messages", args={}, every_minutes=5.0)
    calls: list[tuple[str, dict]] = []

    async def gmail_call(qualified: str, args: dict) -> ToolOutcome:
        calls.append((qualified, dict(args)))
        return ToolOutcome.ok(batch)

    kit.loop._host = SimpleNamespace(
        connections=[SimpleNamespace(name="gmail", poll_tools=[poll_tool])],
        call_outcome=gmail_call,
    )
    _register_poll(kit, "gmail__list_messages")
    kit.loop._poll_targets["gmail:list_messages:0"] = ("gmail", poll_tool)
    kit.loop._next_poll["gmail:list_messages:0"] = datetime.now(UTC)
    kit.loop._mail_filter = MailAllowlist(contacts, kit.audit)

    await kit.loop._run_due_polls()
    assert calls == [("gmail__list_messages", {})]
    ingested = kit.events.ingested[-1]
    kept = _json.loads(ingested["payload"]["result"])["data"]["messages"]
    assert [m["subject"] for m in kept] == ["keep"]
    # the drop left its count-only trace on the audit chain
    assert any(
        e["decision"] == "filtered" and e["params"].get("messages_dropped") == 1
        for e in kit.audit.entries
    )


async def test_the_watchdog_announces_a_dead_connector_once_and_its_recovery() -> None:
    # polls are the heartbeat: the first failure is silent, the second
    # announces the server is down once, further failures don't repeat it,
    # and the next good poll announces the recovery — which re-arms the
    # cycle, so a later outage is announced again.
    from aether.connectors.base import ConnectorUnavailableError

    kit = LoopKit(FakeProvider([]))
    attempts = 0

    async def flaky(qualified: str, args: dict) -> str:
        nonlocal attempts
        attempts += 1
        if attempts <= 3 or attempts >= 5:
            raise ConnectorUnavailableError("mail server is not connected")
        return "3 unread: alice re: demo, bob, carol"

    _poll_host(kit, handler=flaky)
    key = "mail:list_unread:0"

    def due_again() -> None:
        kit.loop._next_poll[key] = datetime.now(UTC)

    due_again()
    await kit.loop._run_due_polls()
    assert kit.connector.sent == []  # one failure alone says nothing

    due_again()
    await kit.loop._run_due_polls()
    assert kit.connector.sent == [
        "mail hasn't been responding — I've paused relying on it and will say when it's back."
    ]

    due_again()
    await kit.loop._run_due_polls()
    assert len(kit.connector.sent) == 1  # still down, still just the one note

    due_again()
    await kit.loop._run_due_polls()
    assert kit.connector.sent[-1] == "mail is responding again."

    due_again()
    await kit.loop._run_due_polls()
    assert len(kit.connector.sent) == 2  # fresh cycle: first failure is silent

    due_again()
    await kit.loop._run_due_polls()
    assert len(kit.connector.sent) == 3  # and the second outage announces again


# ---------------------------------------------------------------------------
# scheduled actions
# ---------------------------------------------------------------------------


async def test_scheduled_actions_pass_the_gate_at_fire_time() -> None:
    kit = LoopKit(None)
    kit.add_tool("mail__send_message", result="sent")
    when = datetime.now(UTC) + timedelta(hours=1)

    # an allowed scheduled action runs through the executor
    action = ScheduledAction(
        id=7,
        label="evening summary",
        run_at=when,
        status="pending",
        payload={"type": "tool", "tool": "mail__list_messages", "params": {"limit": 1}},
        created_at=when,
    )
    kit.add_tool("mail__list_messages", result="all caught up")
    action.payload["target_revision"] = kit.tools.resolve(
        "mail__list_messages"
    ).spec.definition_digest
    content = await kit.loop.execute_scheduled(action)
    assert content.status == "ok" and content.content == "all caught up"
    assert kit.executed[-1] == ("mail__list_messages", {"limit": 1})

    # a risky scheduled action parks for approval instead of running
    risky = ScheduledAction(
        id=8,
        label="send the file",
        run_at=when,
        status="pending",
        payload={"type": "tool", "tool": "mail__send_message", "params": {"to": "a@b.c"}},
        created_at=when,
    )
    content = await kit.loop.execute_scheduled(risky)
    assert content.status == "pending" and content.pending_ref == kit.approvals.created[-1].id
    assert kit.approvals.created[-1].tool_name == "mail__send_message"


async def test_scheduled_denials_are_typed_for_the_worker() -> None:
    kit = LoopKit(None)
    kit.add_tool("mail__send_message")
    kit.loop._policy = Policy([AuthzRule(tool_pattern="mail__send_message", decision="deny")])
    action = ScheduledAction(
        id=9,
        label="never",
        run_at=datetime.now(UTC),
        status="pending",
        payload={"type": "tool", "tool": "mail__send_message", "params": {}},
        created_at=datetime.now(UTC),
    )
    result = await kit.loop.execute_scheduled(action)
    assert result.status == "refused" and result.is_error


# ---------------------------------------------------------------------------
# the system prompt: the model knows what it can reach
# ---------------------------------------------------------------------------


def test_the_system_prompt_is_formatted_safely() -> None:
    text = SYSTEM_PROMPT.format(owner="the user", apps="none")
    assert "You are Aether" in text
    assert "plain words" in text  # failures are worded for the user, not the log
    assert "Never invent a tool name" in text  # no promised capabilities
    assert "{" not in text.replace("{owner}", "")  # no stray braces left behind


async def test_prompt_refreshes_local_time_across_daylight_saving(monkeypatch) -> None:
    config = AppConfig()
    config.memory.default_timezone = "America/New_York"
    kit = LoopKit(None, config=config)
    instant = datetime(2026, 3, 8, 4, 30, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    monkeypatch.setattr("aether.agent.loop.datetime", Clock)
    assert (
        "Saturday, 2026-03-07 23:30:00-05:00 (America/New_York)" in await kit.loop._system_prompt()
    )
    instant += timedelta(hours=3)
    assert "Sunday, 2026-03-08 03:30:00-04:00 (America/New_York)" in await kit.loop._system_prompt()


async def test_invalid_timezone_labels_the_utc_fallback() -> None:
    config = AppConfig()
    config.memory.default_timezone = "Unknown/City"
    prompt = await LoopKit(None, config=config).loop._system_prompt()
    assert "Current time (UTC fallback)" in prompt
    assert "+00:00 (UTC)" in prompt


async def test_the_prompt_tells_the_model_which_apps_are_connected() -> None:
    # "can you send emails?" with no mail server must get an honest no —
    # the prompt states the live namespace, so the model never promises a
    # capability it doesn't have
    provider = FakeProvider([Turn(text="no mail is connected right now")])
    kit = LoopKit(provider)
    kit.tools.attach_mcp(
        SimpleNamespace(tool_specs=lambda: [WireSpec(name="calendar__list_events", description="")])
    )
    kit.tools.sync_mcp_tools()
    kit.loop.submit_message(_msg("can you send emails?"))
    await kit.loop._tick()

    system = provider.calls[0][0]
    assert "Apps connected right now: calendar." in system
    assert "Apps connected right now: none" not in system


async def test_with_no_apps_connected_the_prompt_says_so() -> None:
    provider = FakeProvider([Turn(text="nothing is connected")])
    kit = LoopKit(provider)
    kit.loop.submit_message(_msg("what can you reach?"))
    await kit.loop._tick()

    assert "Apps connected right now: none." in provider.calls[0][0]
    assert "User's local time:" in provider.calls[0][0]
    assert "+05:30 (Asia/Kolkata)" in provider.calls[0][0]


async def test_system_prompt_appends_the_owners_personality_text() -> None:
    # the personality block from the settings store rides on top of the
    # prompt — a tone overlay the owner writes, never a way around the rules
    kit = LoopKit(None, agent_settings=FakeAgentSettings("Be extremely terse. Use no emoji."))
    prompt = await kit.loop._system_prompt()
    base = SYSTEM_PROMPT.format(owner="the user", apps=kit.loop._connected_apps())
    assert prompt.startswith(base)
    assert "Be extremely terse. Use no emoji." in prompt


async def test_system_prompt_is_unchanged_with_no_personality_configured() -> None:
    kit = LoopKit(None, agent_settings=FakeAgentSettings(""))
    assert await kit.loop._base_prompt() == SYSTEM_PROMPT.format(
        owner="the user", apps=kit.loop._connected_apps()
    )


async def test_system_prompt_is_unchanged_with_no_settings_store_wired() -> None:
    kit = LoopKit(None)  # agent_settings defaults to None
    assert await kit.loop._base_prompt() == SYSTEM_PROMPT.format(
        owner="the user", apps=kit.loop._connected_apps()
    )


@pytest.mark.integration
async def test_system_prompt_carries_the_workspace_context(db) -> None:
    workspace = Workspace(db, cipher=Cipher.from_b64(generate_key_b64()))
    await workspace.ensure_scaffold()
    await workspace.remember("prefers concise notifications", "preference", source="user")
    kit = LoopKit(None, workspace=workspace)
    prompt = await kit.loop._system_prompt()
    base = SYSTEM_PROMPT.format(owner="the user", apps=kit.loop._connected_apps())
    assert prompt.startswith(base)
    assert "[workspace]" in prompt
    assert "prefers concise notifications" in prompt
    assert "BOOTSTRAP.md" not in prompt


async def test_system_prompt_is_unchanged_with_no_workspace_wired() -> None:
    kit = LoopKit(None)  # workspace defaults to None
    assert await kit.loop._base_prompt() == SYSTEM_PROMPT.format(
        owner="the user", apps=kit.loop._connected_apps()
    )


# ---------------------------------------------------------------------------
# the deterministic chat vocabulary: /verify and the why? reply
# ---------------------------------------------------------------------------


async def test_verify_command_answers_from_the_record_without_waking_the_model() -> None:
    provider = FakeProvider([])  # any LLM call would fail the test
    kit = LoopKit(provider)
    await kit.audit.append(actor="agent", tool_name="mail__list_unread", decision="allow")
    kit.loop.submit_message(_msg("/verify"))
    await kit.loop._tick()

    note = kit.connector.sent[-1]
    assert "decision record" in note and "chain intact" in note
    assert "moments ago" in note  # the row was just written
    assert provider.calls == []  # deterministic — no LLM turn
    assert kit.events.ingested == []  # and nothing became memory
    assert kit.traces.created == []  # a read leaves no record of its own


async def test_verify_command_reports_a_broken_chain_in_plain_words() -> None:
    provider = FakeProvider([])  # any LLM call would fail the test
    kit = LoopKit(provider)
    kit.audit.verification = ChainVerification(
        ok=False,
        entries=892,
        first_bad_seq=892,
        problem="seq 892: stored hash does not match the entry contents",
    )
    kit.loop.submit_message(_msg("/verify"))
    await kit.loop._tick()

    note = kit.connector.sent[-1]
    assert "decision record" in note and "BROKEN at entry #892" in note
    assert provider.calls == []


async def test_verify_command_survives_a_dead_record() -> None:
    provider = FakeProvider([])
    kit = LoopKit(provider)

    async def dead() -> object:
        raise RuntimeError("the database is down")

    kit.audit.verify_chain = dead  # type: ignore[method-assign]
    kit.loop.submit_message(_msg("/verify"))
    await kit.loop._tick()

    assert "couldn't verify" in kit.connector.sent[-1]
    assert provider.calls == []


async def test_verify_answers_even_during_quiet_hours() -> None:
    # the user asked for the check — solicited words never wait out the window
    kit = _quiet_kit(FakeProvider([]))
    await kit.audit.append(actor="agent", tool_name="t", decision="allow")
    kit.loop.submit_message(_msg("/verify"))
    await kit.loop._tick()

    assert "decision record" in kit.connector.sent[-1]
    assert await held_texts(kit.loop) == []


async def test_an_unknown_command_flows_to_the_model() -> None:
    provider = FakeProvider([Turn(text="there's no /help — just ask me")])
    kit = LoopKit(provider)
    kit.loop.submit_message(_msg("/help"))
    await kit.loop._tick()

    assert len(kit.events.ingested) == 1  # an unhandled command is just words
    assert any("/help" in m.text for m in provider.calls[0][1])
    assert kit.connector.sent == ["there's no /help — just ask me"]


async def test_a_replied_turn_records_where_the_words_landed() -> None:
    provider = FakeProvider([Turn(text="hello back")])
    kit = LoopKit(provider)
    kit.loop.submit_message(_msg("you there?"))
    await kit.loop._tick()

    payload = kit.traces.created[-1]["payload"]
    assert payload["chat_refs"] == {"telegram": "m1"}  # what a later why? finds


async def test_a_held_note_records_no_chat_refs() -> None:
    provider = FakeProvider(
        [
            Turn(
                tool_calls=[
                    ToolCall(
                        id="n1",
                        name="notify_user",
                        arguments={"content": "saw the mail"},
                    )
                ]
            ),
            triage_turn("send"),
        ]
    )
    kit = _quiet_kit(provider)
    kit.events.events[1] = _event(1)
    await kit.loop._tick()

    payload = kit.traces.created[-1]["payload"]
    assert payload["outcome"] == "notify"
    assert "chat_refs" not in payload  # held, nothing landed anywhere
    assert await held_texts(kit.loop) == ["saw the mail"]


async def test_a_why_reply_is_answered_from_the_record() -> None:
    provider = FakeProvider([])  # any LLM call would fail the test
    kit = LoopKit(provider)
    kit.traces.add(
        kind="turn",
        label="email alice",
        payload={
            "trigger": {"messages": [], "observations": []},
            "calls": [],
            "reply": "on it — sent once you approve",
            "chat_refs": {"telegram": "101"},
            "scope": RecallScope("telegram", "1", "test", "1", "1").key,
        },
    )
    kit.loop.submit_message(_msg("why?", reply_to_id="101"))
    await kit.loop._tick()

    replay = kit.connector.sent[-1]
    assert replay.startswith("that message, from the record")
    assert "on it — sent once you approve" in replay
    assert provider.calls == []  # the record answered, not the model
    assert kit.traces.created == []  # a replay is a read — no new trace
    assert kit.events.ingested == []  # and not memory either


async def test_a_why_reply_to_an_unrecorded_message_reaches_the_model() -> None:
    provider = FakeProvider([Turn(text="I'm not sure what you mean")])
    kit = LoopKit(provider)
    kit.loop.submit_message(_msg("why?", reply_to_id="999", reply_to_text="the earlier words"))
    await kit.loop._tick()

    # No linked trace. The model sees the quote without assuming its author.
    history = provider.calls[0][1]
    assert any("sender: unknown" in m.text and "the earlier words" in m.text for m in history)
    assert kit.connector.sent == ["I'm not sure what you mean"]


async def test_a_carried_out_approval_speaks_after_the_record_is_complete() -> None:
    kit = LoopKit(None)
    kit.add_tool("mail__send_message", result="sent")
    await kit.loop._execute(
        ToolCall(id="t1", name="mail__send_message", arguments={"to": "a@b.c", "body": "hi"})
    )
    approval = kit.approvals.created[0]
    approval.status = APPROVED

    await kit.loop.execute_decision(approval.id, APPROVED)

    # the record closes before anyone speaks, and the acknowledgment is a
    # fresh message (model-written when a provider is wired), so it links
    # no chat ref back to this trace
    payload = kit.traces.created[-1]["payload"]
    assert "chat_refs" not in payload
    assert kit.connector.sent[-1].startswith("Sent the email (to a@b.c")


async def test_an_alert_action_that_parks_records_the_approval() -> None:
    kit = LoopKit(None)
    kit.add_tool("mail__send_message", result="sent")
    alert = SimpleNamespace(
        id=4,
        title="forward it",
        spec=SimpleNamespace(
            action={"tool": "mail__send_message", "params": {"to": "a@b.c", "body": "hi"}}
        ),
    )

    ran = await kit.loop._run_alert_action(alert, _event(1))

    # a folded action is a call like any other: it parked, and the trace says so
    assert ran.status == "pending"
    assert kit.approvals.created[0].tool_name == "mail__send_message"
    payload = kit.traces.created[-1]["payload"]
    assert payload["calls"][0]["approval_id"] == kit.approvals.created[0].id


# ---------------------------------------------------------------------------
# /config — the whole vocabulary, deterministic (no model, no ingest)
# ---------------------------------------------------------------------------


async def test_config_opens_the_guided_walk_without_waking_the_model() -> None:
    provider = FakeProvider([])  # any LLM call would fail the test
    manager = FakeConfigManager(show_reply="current configuration")
    kit = LoopKit(provider, config_manager=manager)
    kit.loop.submit_message(_msg("/config"))
    await kit.loop._tick()

    # bare /config is the friendly front door: the walk's opening menu, with
    # no ingest, no model, no trace — exactly like the rest of the vocabulary
    assert kit.connector.sent == [
        (
            "let's set me up — answer each question with a number, "
            'or "stop" any time.\n'
            "1 — see my settings\n"
            "2 — change something\n"
            "3 — put something back the way config.yaml had it"
        )
    ]
    assert provider.calls == []
    assert kit.events.ingested == []  # a read never becomes memory
    assert kit.traces.created == []

    # the overview arrives inside the walk: "see" relays it, then the menu
    kit.loop.submit_message(_msg("1"))
    await kit.loop._tick()
    assert kit.connector.sent[-1] == (
        "current configuration\n\n"
        "anything else? 1 — see my settings  2 — change something  "
        '3 — reset something  (or "done")'
    )
    assert manager.show_calls == [None]  # the bare overview
    assert provider.calls == []
    assert kit.events.ingested == []


async def test_config_show_one_path_delegates_it() -> None:
    provider = FakeProvider([])
    manager = FakeConfigManager(show_reply="agent.tick_seconds = 30.0")
    kit = LoopKit(provider, config_manager=manager)
    kit.loop.submit_message(_msg("/config show agent.tick_seconds"))
    await kit.loop._tick()

    assert manager.show_calls == ["agent.tick_seconds"]
    assert kit.connector.sent == ["agent.tick_seconds = 30.0"]


async def test_owner_only_trace_records_effective_denial() -> None:
    kit = LoopKit(None, config_manager=FakeConfigManager(), workspace=object())
    trace = []
    result = await kit.loop._execute(
        ToolCall("t", "workspace__rewrite", {"file": "soul", "text": "test"}), trace
    )
    assert result.status == "refused"
    assert trace[0]["decision"] == kit.audit.entries[-1]["decision"] == "deny"
    assert trace[0]["matched_rule"] == "builtin:owner-only"
    assert trace[0]["preliminary"]["decision"] == "allow"


_CONFIG_NAMES = ("config.set", "config__set", "set_config")


@pytest.mark.parametrize("name", _CONFIG_NAMES)
async def test_loaded_config_tool_refuses_model_edits(name) -> None:
    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall("load", "tools__load", {"ids": ["config.set"]})]),
            Turn(
                tool_calls=[
                    ToolCall("edit", name, {"op": "set", "path": "AUTHZ..RULES", "value": []})
                ]
            ),
            Turn(text="Use the panel."),
        ]
    )
    manager = FakeConfigManager()
    kit = LoopKit(provider, config_manager=manager)
    kit.loop.submit_message(_msg("Change the approval rules"))
    await kit.loop._tick()
    assert "config__set" in {spec.name for spec in provider.calls[1][2]}
    record = next(c for c in kit.traces.created[-1]["payload"]["calls"] if c["id"] == "edit")
    assert record["decision"] == "deny" and record["status"] == "refused"
    assert not manager.set_calls and not kit.approvals.created


@pytest.mark.parametrize("decision", ["allow", "approve"])
async def test_repeated_walk_aliases_share_one_effect_or_card(decision) -> None:
    manager = FakeConfigManager()
    kit = LoopKit(
        None,
        config_manager=manager,
        rules=[AuthzRule(tool_pattern=r"^config\.set$", decision=decision)],
    )
    trace = []
    with use_origin(owner_message()):
        for name in _CONFIG_NAMES:
            params = {"op": "set", "path": "Messaging..Telegram.enabled", "value": True}
            await kit.loop._execute(ToolCall(name, name, params), trace, origin="walk")
    assert len(trace) == len(_CONFIG_NAMES)
    assert len(manager.set_calls) == int(decision == "allow")
    assert (
        len(kit.approvals.created)
        == len(kit.connector.approvals_presented)
        == int(decision == "approve")
    )


@pytest.mark.parametrize("origin", [owner_message(), scheduled(1), approved_call(1)])
@pytest.mark.parametrize(
    ("path", "preliminary"),
    [
        ("agent.tick_seconds", "allow"),
        ("messaging.telegram.enabled", "require_approval"),
        ("authz.rules", "require_approval"),
        ("contacts.gmail.mode", "require_approval"),
        ("mcp_servers", "require_approval"),
    ],
)
async def test_config_aliases_have_identical_refusals(origin, path, preliminary) -> None:
    records = []
    for name in _CONFIG_NAMES:
        for spelling in (path, " ." + path.upper().replace(".", "..") + ". "):
            manager = FakeConfigManager()
            kit = LoopKit(None, config_manager=manager)
            trace = []
            params = {
                "op": "reset",
                "path": spelling,
            }
            with use_origin(origin):
                result = await kit.loop._execute(ToolCall("t", name, params), trace)
            assert result.name == name
            assert result.status == "refused"
            assert not manager.set_calls
            assert not kit.approvals.created and not kit.connector.approvals_presented
            record = trace[0]
            assert record["params"] == {"op": "reset", "path": path}
            assert record["decision"] == kit.audit.entries[-1]["decision"] == "deny"
            assert record["matched_rule"] == kit.audit.entries[-1]["rules_matched"]
            assert record["preliminary"]["decision"] == preliminary
            records.append(record)
    assert all(record == records[0] for record in records)


@pytest.mark.parametrize("decision", ["allow", "approve", "deny"])
async def test_config_alias_rules_cannot_authorize_a_model(decision) -> None:
    rules = [
        AuthzRule(tool_pattern="^set_config$", param_pattern=r"authz\.rules", decision=decision),
        AuthzRule(tool_pattern="^config__set$", decision="allow"),
    ]
    for name in _CONFIG_NAMES:
        manager = FakeConfigManager()
        kit = LoopKit(None, config_manager=manager, rules=rules)
        trace = []
        with use_origin(owner_message()):
            await kit.loop._execute(
                ToolCall("t", name, {"op": "set", "path": ".AUTHZ..RULES", "value": []}), trace
            )
        assert trace[0]["decision"] == "deny"
        assert trace[0].get("preliminary", trace[0])["matched_rule"] == "user:^set_config$"
        assert not manager.set_calls and not kit.approvals.created


@pytest.mark.parametrize("first", ["allow", "approve", "deny"])
async def test_config_walk_aliases_require_owner_and_keep_rule_order(first) -> None:
    rules = [
        AuthzRule(tool_pattern="^config__set$", param_pattern=r"messaging\.", decision=first),
        AuthzRule(tool_pattern="^set_config$", decision="deny"),
    ]
    for name in _CONFIG_NAMES:
        manager = FakeConfigManager()
        kit = LoopKit(None, config_manager=manager, rules=rules)
        params = {"op": "set", "path": ".MESSAGING..TELEGRAM.ENABLED", "value": True}
        call = ToolCall("t", name, params)
        with use_origin(scheduled(1)):
            refused = await kit.loop._execute(call, origin="walk")
        assert refused.status == "refused"
        assert not kit.approvals.created and not manager.set_calls
        trace = []
        with use_origin(owner_message()):
            result = await kit.loop._execute(call, trace, origin="walk")
        assert result.status == {"allow": "ok", "approve": "pending", "deny": "refused"}[first]
        assert trace[0]["matched_rule"] == "user:^config__set$"
        assert (
            len(kit.connector.approvals_presented)
            == len(kit.approvals.created)
            == int(first == "approve")
        )
        if first == "approve":
            await kit.loop.decide(kit.approvals.created[0].id, "approve")
        assert len(manager.set_calls) == int(first != "deny")
        if manager.set_calls:
            assert manager.set_calls[0]["path"] == "messaging.telegram.enabled"


@pytest.mark.parametrize("path", ["agent.unknown", "messaging.bad.enabled", "", None, 1])
async def test_unknown_setting_cannot_run_even_with_walk_and_allow(path) -> None:
    config = AppConfig()
    before = config.model_copy(deep=True)
    store = FakeConfigStore()
    manager = ConfigManager(store, Settings.without_env_file(), config)
    kit = LoopKit(
        None, config_manager=manager, rules=[AuthzRule(tool_pattern=".*", decision="allow")]
    )
    with use_origin(owner_message()):
        for name in _CONFIG_NAMES:
            trace = []
            call = ToolCall("t", name, {"op": "set", "path": path, "value": True})
            result = await kit.loop._execute(call, trace, origin="walk")
            assert result.status == "refused"
            assert trace[0]["decision"] == "error" and not kit.audit.entries
    assert not kit.approvals.created and not store.upserts and not store.deletes
    assert config == before


@pytest.mark.parametrize("name", _CONFIG_NAMES)
async def test_legacy_config_approval_cannot_change_settings(name) -> None:
    manager = FakeConfigManager()
    kit = LoopKit(None, config_manager=manager)
    approval = await kit.approvals.create(
        tool_name=name, params={"op": "set", "path": "messaging.telegram.enabled", "value": True}
    )
    await kit.loop.decide(approval.id, "approve")
    assert not manager.set_calls
    assert kit.approvals.failed == [approval.id]
    assert kit.traces.created[-1]["payload"]["is_error"]


@pytest.mark.parametrize(
    "command", ["/config set agent.tick_seconds 10", "/config set messaging.telegram.enabled true"]
)
async def test_config_command_directs_changes_to_panel(command) -> None:
    provider = FakeProvider([])
    manager = FakeConfigManager()
    kit = LoopKit(provider, config_manager=manager)
    kit.loop.submit_message(_msg(command))
    await kit.loop._tick()
    assert not manager.set_calls and not kit.approvals.created
    assert kit.audit.entries[-1]["decision"] == "deny"
    assert "panel" in kit.connector.sent[-1]
    assert not provider.calls and not kit.events.ingested


async def test_config_set_without_a_value_is_refused_before_the_gate() -> None:
    provider = FakeProvider([])
    manager = FakeConfigManager()
    kit = LoopKit(provider, config_manager=manager)
    kit.loop.submit_message(_msg("/config set agent.tick_seconds"))
    await kit.loop._tick()

    assert "set needs a value" in kit.connector.sent[-1]
    assert manager.set_calls == []
    assert kit.audit.entries == []  # refused up front — nothing was executed


async def test_config_garbage_gets_the_usage_not_the_model() -> None:
    provider = FakeProvider([])
    manager = FakeConfigManager()
    kit = LoopKit(provider, config_manager=manager)
    kit.loop.submit_message(_msg("/config frobnicate the moon"))
    await kit.loop._tick()

    assert "guided walk" in kit.connector.sent[-1]  # the usage text
    assert manager.set_calls == [] and manager.show_calls == []
    assert provider.calls == []
    assert kit.events.ingested == []


async def test_config_when_unwired_answers_deterministically() -> None:
    provider = FakeProvider([])  # still no LLM turn — the command never lands
    kit = LoopKit(provider)  # no config_manager wired
    kit.loop.submit_message(_msg("/config"))
    await kit.loop._tick()

    assert kit.connector.sent == ["config management isn't wired on this instance."]
    assert provider.calls == []
    assert kit.events.ingested == []


# the guided walk — same gate, friendlier front door


@pytest.mark.parametrize("answers", [("2", "2", "1", "10"), ("2", "4", "1", "on")])
async def test_guided_settings_edits_direct_to_panel(answers) -> None:
    provider = FakeProvider([])
    manager = FakeConfigManager()
    kit = LoopKit(provider, config_manager=manager)
    for answer in ("/config", *answers):
        kit.loop.submit_message(_msg(answer))
        await kit.loop._tick()
    assert not manager.set_calls and not kit.approvals.created
    assert kit.audit.entries[-1]["decision"] == "deny"
    assert "panel" in kit.connector.sent[-1]
    assert not provider.calls and not kit.events.ingested


async def test_an_expert_command_mid_walk_honors_expert_and_ends_the_walk() -> None:
    provider = FakeProvider([Turn(text="done")])  # the stray "2" reaches the model
    manager = FakeConfigManager(show_reply="agent.tick_seconds = 30.0")
    kit = LoopKit(provider, config_manager=manager)
    kit.loop.submit_message(_msg("/config"))
    await kit.loop._tick()
    kit.loop.submit_message(_msg("2"))
    await kit.loop._tick()
    assert "which area?" in kit.connector.sent[-1]

    # the user spoke expert — the one-liner runs, and the walk is over
    kit.loop.submit_message(_msg("/config show agent.tick_seconds"))
    await kit.loop._tick()
    assert manager.show_calls == ["agent.tick_seconds"]

    # a following "2" is normal chat now — no menu is waiting for it
    assert provider.calls == []
    kit.loop.submit_message(_msg("2"))
    await kit.loop._tick()
    assert len(provider.calls) == 1
    assert kit.events.ingested[0]["payload"]["text"] == "2"


async def test_a_stray_sentence_mid_walk_falls_through_to_normal_chat() -> None:
    provider = FakeProvider([Turn(text="done"), Turn(text="done")])
    manager = FakeConfigManager()
    kit = LoopKit(provider, config_manager=manager)
    kit.loop.submit_message(_msg("/config"))
    await kit.loop._tick()
    kit.loop.submit_message(_msg("2"))
    await kit.loop._tick()
    assert "which area?" in kit.connector.sent[-1]

    # a sentence at a menu is a changed subject — the walk steps aside
    kit.loop.submit_message(_msg("hey what did mom say about dinner?"))
    await kit.loop._tick()
    assert len(provider.calls) == 1
    assert kit.events.ingested[-1]["payload"]["text"] == "hey what did mom say about dinner?"

    # and the walk is gone: a later "1" is chat too, not a menu answer
    kit.loop.submit_message(_msg("1"))
    await kit.loop._tick()
    assert len(provider.calls) == 2


async def test_reparse_quiet_hours_flips_the_window_live() -> None:
    kit = _quiet_kit(None)
    assert kit.loop._quiet_now() is True

    kit.loop._config.agent.quiet_hours = None  # the chat-made change
    kit.loop.reparse_quiet_hours()
    assert kit.loop._quiet_now() is False

    kit.loop._config.agent.quiet_hours = "00:00-23:59"  # and back again
    kit.loop.reparse_quiet_hours()
    assert kit.loop._quiet_now() is True


# the /config line parser and value coercion — pure functions


def test_config_value_coercion() -> None:
    assert _coerce_config_value("10") == 10
    assert _coerce_config_value("2.5") == 2.5
    assert _coerce_config_value("true") is True
    assert _coerce_config_value("on") is True
    assert _coerce_config_value("off") is False
    assert _coerce_config_value("none") is None  # the explicit clear
    assert _coerce_config_value('"claude-opus-5"') == "claude-opus-5"
    assert _coerce_config_value("'23:00-07:00'") == "23:00-07:00"  # quoted is literal
    assert _coerce_config_value("00:00-23:59") == "00:00-23:59"  # not a number — raw
    assert _coerce_config_value('["a", "b"]') == ["a", "b"]
    assert _coerce_config_value('{"type": "stdio"}') == {"type": "stdio"}
    assert _coerce_config_value("claude-sonnet-5") == "claude-sonnet-5"  # a model name stays words


def test_config_command_parser_shapes() -> None:
    assert _parse_config_command("/config") == ("show", None, _MISSING)  # the bare overview
    assert _parse_config_command("/config frobnicate") == ("usage", None, _MISSING)
    assert _parse_config_command("/config show") == ("show", None, _MISSING)
    assert _parse_config_command("/config show agent") == ("show", "agent", _MISSING)
    assert _parse_config_command("/config show agent.tick_seconds") == (
        "show",
        "agent.tick_seconds",
        _MISSING,
    )
    assert _parse_config_command("/config set agent.tick_seconds 10") == (
        "set",
        "agent.tick_seconds",
        10,
    )
    assert _parse_config_command("/config set agent.quiet_hours none") == (
        "set",
        "agent.quiet_hours",
        None,
    )
    assert _parse_config_command("/config set llm.model 'gpt-5.1'") == (
        "set",
        "llm.model",
        "gpt-5.1",
    )
    assert _parse_config_command("/config reset salience.threshold") == (
        "reset",
        "salience.threshold",
        _MISSING,
    )
    assert _parse_config_command("/config add contacts.allowlist telegram @friend") == (
        "add",
        "contacts.allowlist",
        "telegram @friend",  # the raw remainder — ConfigManager reads the tokens
    )
    assert _parse_config_command("/config remove authz.rules ^mail__send") == (
        "remove",
        "authz.rules",
        "^mail__send",
    )
    assert _parse_config_command("/config set") == ("set", None, _MISSING)


# ---------------------------------------------------------------------------
# /apps — the app front door, and the promises it keeps (no model, no ingest)
# ---------------------------------------------------------------------------

_ADD_HINT = "add one with /apps add <name> — like /apps add gmail"
_GATE_LINE = "the gate: reads run free — sends, deletes and anything new ask first."


class FakeMcpHost:
    """The host's surface as the reconcile and the status read it: named
    connections with readiness flags and live tool lists (a hub grows after
    connect — `tools` and `tool_version` move together, like the real one)."""

    def __init__(self, *connections: SimpleNamespace) -> None:
        self.connections = list(connections)

    def tool_specs(self) -> list[WireSpec]:
        return [
            WireSpec(name=f"{c.name}__{tool}", description="one action", source=c.name)
            for c in self.connections
            if c.ready
            for tool in getattr(c, "tools", ("act",))
        ]


async def test_apps_opens_the_walk_without_waking_the_model() -> None:
    provider = FakeProvider([])  # any LLM call would fail the test
    kit = LoopKit(provider)
    kit.loop.submit_message(_msg("/apps"))
    await kit.loop._tick()

    # bare /apps is the status, the gate line, and the add hint — no
    # question is outstanding, so nothing intercepts the next message
    assert kit.connector.sent == [f"your apps: nothing connected yet.\n{_GATE_LINE}\n{_ADD_HINT}"]
    assert kit.loop._apps_walk is None
    assert provider.calls == []
    assert kit.events.ingested == []  # a read never becomes memory
    assert kit.traces.created == []


async def test_apps_whatsapp_uses_panel_pairing_not_a_token():
    kit = LoopKit(FakeProvider([]))
    kit.loop.submit_message(_msg("/apps add whatsapp"))
    await kit.loop._tick()
    assert "WhatsApp > Connect" in kit.connector.sent[0]
    assert "QR code" in kit.connector.sent[0]
    assert kit.loop._apps_walk is None
    assert not kit.loop._config.messaging.whatsapp.enabled


async def test_the_apps_status_is_honest_about_both_halves(tmp_path) -> None:
    provider = FakeProvider([])
    config = AppConfig(
        messaging=MessagingConfig(
            telegram=PlatformToggle(enabled=True),
        ),
        mcp_servers=[
            MCPServerConfig(name="mail", transport=TransportConfig(type="http", url="https://x")),
            MCPServerConfig(
                name="calendar", transport=TransportConfig(type="http", url="https://y")
            ),
        ],
    )
    kit = LoopKit(provider, config=config)
    env_file = tmp_path / ".env"
    env_file.write_text("TELEGRAM_BOT_TOKEN=yes\n")
    kit.loop._resolver = EnvResolver(env_file)
    host = FakeMcpHost(
        SimpleNamespace(name="mail", ready=True),
        SimpleNamespace(name="calendar", ready=False),
    )
    kit.tools.attach_mcp(host)
    kit.tools.sync_mcp_tools()  # the boot sync: mail is in, calendar isn't
    kit.loop._host = host

    kit.loop.submit_message(_msg("/apps"))
    await kit.loop._tick()
    assert kit.connector.sent == [
        (
            "your apps:\n"
            "· telegram — on\n"
            "· mail — connected · 1 action\n"
            "· calendar — still connecting — I'll tell you the moment it's up\n"
            f"{_GATE_LINE}\n{_ADD_HINT}"
        )
    ]
    assert provider.calls == []
    assert kit.events.ingested == []


class FakeSecretStore:
    """SecretStore double: takes the paste, keeps it by name — the loop's
    store call is the only place the value ever lands. `get`/`names` are
    the resolver's read side: a stored paste is immediately known."""

    def __init__(self) -> None:
        self.saved: dict[str, str] = {}

    async def set(self, name: str, value: str) -> None:
        self.saved[name] = value

    async def get(self, name: str) -> str | None:
        return self.saved.get(name)

    async def names(self) -> set[str]:
        return set(self.saved)


async def test_a_pasted_key_connects_directly_and_never_reaches_the_model(
    tmp_path,
) -> None:
    """The headline /apps transcript, end to end: the paste is consumed
    before ingest (no event, no model turn, never echoed), stored
    encrypted with the audit naming the key only, and the pick-and-paste
    applies the connect directly — origin "walk" through the same gate."""
    provider = FakeProvider([Turn(text="done")])  # only the post-walk chat turn
    manager = FakeConfigManager(
        set_reply="messaging.telegram.enabled set to true (config.yaml says false)."
    )
    kit = LoopKit(provider, config_manager=manager)
    kit.loop._resolver = EnvResolver(tmp_path / ".env")  # empty .env: nothing set
    store = FakeSecretStore()
    kit.loop._secret_store = store

    kit.loop.submit_message(_msg("/apps add telegram"))
    await kit.loop._tick()
    kit.loop.submit_message(_msg("123:AAbbCC"))  # the paste
    await kit.loop._tick()

    # consumed before ingest: no event, no model turn, never echoed back
    assert kit.events.ingested == []
    assert provider.calls == []
    assert not any("123:AAbbCC" in text for text in kit.connector.sent)

    # it went to the encrypted store, and the audit row names it only
    assert store.saved == {"TELEGRAM_BOT_TOKEN": "123:AAbbCC"}
    stored = [e for e in kit.audit.entries if e["tool_name"] == "store_app_secret"][-1]
    assert stored["actor"] == "owner"
    assert stored["tool_name"] == "store_app_secret"
    assert stored["decision"] == "allow"
    assert stored["params"] == {"name": "TELEGRAM_BOT_TOKEN", "app": "telegram"}
    assert stored["outcome"] == "stored encrypted — value never recorded"
    assert "123:AAbbCC" not in str(kit.audit.entries)

    # the pick-and-paste was the approval: applied, not parked
    assert kit.approvals.created == []
    assert manager.set_calls == [
        {
            "op": "set",
            "path": "messaging.telegram.enabled",
            "value": True,
            "source": "tool",
        }
    ]
    applied = kit.audit.entries[-1]
    assert applied["tool_name"] == "set_config"
    assert applied["decision"] == "allow"
    assert applied["rules_matched"] == "builtin:walk-connect"
    assert kit.connector.sent[-1] == (
        "stored — switching telegram on now.\n"
        "messaging.telegram.enabled set to true (config.yaml says false)."
    )
    assert kit.loop._apps_walk is None  # done — nothing is waiting

    # normal chat flows again
    kit.loop.submit_message(_msg("thanks"))
    await kit.loop._tick()
    assert len(provider.calls) == 1


async def test_an_unwired_store_refuses_a_paste_honestly(tmp_path) -> None:
    """A loop without the store wired (a bare test loop) can't save a
    paste — and says so instead of pretending."""
    provider = FakeProvider([])
    kit = LoopKit(provider, config_manager=FakeConfigManager())
    kit.loop._resolver = EnvResolver(tmp_path / ".env")
    kit.loop.submit_message(_msg("/apps add telegram"))
    await kit.loop._tick()
    kit.loop.submit_message(_msg("123:AAbbCC"))
    await kit.loop._tick()
    assert kit.connector.sent[-1] == (
        "that didn't work — nothing was stored. add TELEGRAM_BOT_TOKEN "
        'to .env and reply "done", or paste it again.'
    )
    assert kit.loop._apps_walk is not None  # still waiting — nothing was lost


async def test_a_user_rule_still_parks_a_walk_connect_and_chat_flows_again(
    tmp_path,
) -> None:
    """Origin "walk" is the loop's argument, not a promise: the user's own
    rule forces the hold the origin would have skipped, and the walk
    relays the familiar card verbatim before letting go."""
    provider = FakeProvider([Turn(text="done")])  # only the post-walk chat turns
    manager = FakeConfigManager()
    kit = LoopKit(
        provider,
        rules=[AuthzRule(tool_pattern=r"set_config", decision="approve")],
        config_manager=manager,
    )
    env_file = tmp_path / ".env"
    env_file.write_text("TELEGRAM_BOT_TOKEN=123:present\n")
    kit.loop._resolver = EnvResolver(env_file)

    kit.loop.submit_message(_msg("/apps add telegram"))
    await kit.loop._tick()

    # the walk's write went through the same gate — and the user's rule won
    assert kit.approvals.created[-1].params == {
        "_walk_connect": True,
        "op": "set",
        "path": "messaging.telegram.enabled",
        "value": True,
    }
    note = kit.connector.sent[-1]
    assert note.startswith("the key's already there — connecting telegram now.")
    assert "one-tap approval" in note  # the card, relayed by the walk verbatim
    assert manager.set_calls == []  # parked, not applied — the user's rule
    assert provider.calls == []  # the whole walk: no model, no ingest
    assert kit.events.ingested == []

    # the walk ended at the card — normal chat flows again
    kit.loop.submit_message(_msg("thanks, tapping approve now"))
    await kit.loop._tick()
    assert len(provider.calls) == 1


async def test_bare_apps_and_bare_config_replace_each_other() -> None:
    provider = FakeProvider([Turn(text="ok")])
    kit = LoopKit(provider, config_manager=FakeConfigManager())

    # bare /apps is just the status: it replaces a live config walk and
    # leaves nothing waiting — the next message is normal chat
    kit.loop.submit_message(_msg("/config"))
    await kit.loop._tick()
    assert "let's set me up" in kit.connector.sent[-1]
    kit.loop.submit_message(_msg("/apps"))
    await kit.loop._tick()
    assert kit.connector.sent[-1].endswith(_ADD_HINT)
    assert kit.loop._apps_walk is None
    kit.loop.submit_message(_msg("1"))  # no menu is waiting — this is chat
    await kit.loop._tick()
    assert len(provider.calls) == 1

    # and a live apps-add walk is replaced by bare /config
    kit.loop.submit_message(_msg("/apps add telegram"))
    await kit.loop._tick()
    assert kit.connector.sent[-1].startswith("telegram — talk to me there.")
    kit.loop.submit_message(_msg("/config"))
    await kit.loop._tick()
    kit.loop.submit_message(_msg("2"))
    await kit.loop._tick()
    assert kit.connector.sent[-1].startswith("which area?")


async def test_a_command_mid_apps_walk_ends_it_and_falls_through() -> None:
    provider = FakeProvider([Turn(text="done"), Turn(text="done")])
    kit = LoopKit(provider, config_manager=FakeConfigManager())
    kit.loop.submit_message(_msg("/apps add telegram"))
    await kit.loop._tick()
    assert kit.connector.sent[-1].startswith("telegram — talk to me there.")

    # a slash command ends the walk quietly, and the message itself is chat
    kit.loop.submit_message(_msg("/remind me to water the plants"))
    await kit.loop._tick()
    assert len(provider.calls) == 1
    assert kit.events.ingested[-1]["payload"]["text"] == "/remind me to water the plants"

    # the walk is gone: a later "1" reaches the model, not the walk
    kit.loop.submit_message(_msg("1"))
    await kit.loop._tick()
    assert len(provider.calls) == 2


async def test_the_tick_announces_a_late_ready_server_once() -> None:
    kit = LoopKit(None)  # a quiet tick — no model is needed or wanted
    host = FakeMcpHost(
        SimpleNamespace(name="stub", ready=True),
        SimpleNamespace(name="mail", ready=False),
    )
    kit.tools.attach_mcp(host)
    kit.loop._host = host
    assert not kit.tools.has_mcp_server("stub")  # the gap: ready, but not callable

    await kit.loop._tick()
    # it joined the namespace and said so, once, with its action count
    assert kit.connector.sent == ["stub is up — 1 action in my vocabulary"]
    assert kit.tools.has_mcp_server("stub")
    assert not kit.tools.has_mcp_server("mail")  # still silent — no false promise

    await kit.loop._tick()
    assert len(kit.connector.sent) == 1  # once per boot, never again


async def test_a_ready_server_that_grows_says_so_once() -> None:
    """The promise: an app approved after connect shows up as callable
    actions — the tick notices the changed tool list, syncs, and says so."""
    kit = LoopKit(None)
    hub = SimpleNamespace(name="hub", ready=True, tools=["act"], tool_version=1)
    host = FakeMcpHost(hub)
    kit.tools.attach_mcp(host)
    kit.tools.sync_mcp_tools()  # the boot sync
    kit.loop._host = host

    await kit.loop._tick()  # already in the namespace: recorded, quiet
    assert kit.connector.sent == []

    # the user approved an app on the hub's dashboard — its tools grew
    hub.tools.append("calendar_add")
    hub.tool_version = 2

    await kit.loop._tick()
    assert kit.connector.sent == ["hub — 1 new action in my vocabulary"]
    assert kit.tools.get("hub__calendar_add") is not None  # actually callable

    await kit.loop._tick()
    assert len(kit.connector.sent) == 1  # the growth is said once, not repeated


async def test_a_tool_that_vanished_leaves_the_namespace() -> None:
    """The other half of honesty: a hub that lost an app doesn't keep its
    actions callable — and a loss is fixed quietly, not announced."""
    kit = LoopKit(None)
    hub = SimpleNamespace(name="hub", ready=True, tools=["act", "extra"], tool_version=1)
    host = FakeMcpHost(hub)
    kit.tools.attach_mcp(host)
    kit.tools.sync_mcp_tools()
    kit.loop._host = host
    await kit.loop._tick()  # the boot sync is the baseline now

    hub.tools.remove("extra")
    hub.tool_version = 2
    await kit.loop._tick()

    assert kit.tools.get("hub__extra") is None  # pruned, not callable
    assert kit.tools.get("hub__act") is not None  # the rest of the hub stayed
    assert kit.connector.sent == []  # quiet — nothing was gained


# ---------------------------------------------------------------------------
# shared files: the drain turns them into memory, past the allowlist
# ---------------------------------------------------------------------------

from aether.connectors.attachments import AttachmentProcessor  # noqa: E402
from aether.connectors.base import Attachment  # noqa: E402


def _shared_image_message(text: str = "") -> InboundMessage:
    return InboundMessage(
        surface="telegram",
        handle="@vedant",
        text=text,
        chat_ref="1",
        actor_id=1,
        attachments=(Attachment("image", "cat.png", "image/png", b"png-bytes"),),
    )


async def test_follow_this_uses_quote_not_as_a_command_or_new_upload():
    from dataclasses import replace

    provider = FakeProvider([Turn(text="Here is the requested draft.")])
    kit = LoopKit(provider)
    kit.loop._attachments = AttachmentProcessor(FakeRegistry(provider), kit.events)
    kit.loop.submit_message(
        replace(
            _msg("follow this", reply_to_id="19", reply_to_text="Draft a note"),
            reply_file=Attachment("doc", "steps.txt", "text/plain", b"Include the blue orchid"),
        )
    )
    await kit.loop._tick()
    system, history, _ = provider.calls[0]
    assert "follow this" in system and "normal approvals" in system
    assert "Draft a note" in history[-1].text and "blue orchid" in history[-1].text
    assert history[-1].text.endswith("follow this")
    assert [event["payload"]["text"] for event in kit.events.ingested] == ["follow this"]


@pytest.mark.parametrize("missing", ["message", "file", ""])
async def test_failed_quote_asks_for_resend_without_calling_model(missing):
    from dataclasses import replace

    provider = FakeProvider([])
    kit = LoopKit(provider)
    kit.loop._attachments = AttachmentProcessor(FakeRegistry(provider), kit.events)
    kit.loop.submit_message(
        replace(
            _msg("follow this", reply_to_id="19"),
            unavailable=missing,
            reply_file=None if missing else Attachment("doc", "empty.txt", "text/plain", b" "),
        )
    )
    await kit.loop._tick()
    assert len(kit.connector.sent) == 1 and "resend" in kit.connector.sent[0]
    assert (missing or "file") in kit.connector.sent[0]
    assert not provider.calls and not kit.events.ingested


async def test_a_shared_image_becomes_memory_in_the_same_tick() -> None:
    vision = FakeProvider([Turn(text='{"description": "a ginger cat"}')])
    provider = FakeProvider([Turn(text="nice cat!")])
    kit = LoopKit(provider)
    kit.loop._attachments = AttachmentProcessor(FakeRegistry(vision), kit.events)

    kit.loop.submit_message(_shared_image_message("is this our cat?"))
    await kit.loop._tick()

    kinds = [r["kind"] for r in kit.events.ingested]
    assert kinds == ["chat_message", "shared_image"]
    record = kit.events.ingested[1]
    assert record["source"] == "telegram"
    assert record["payload"]["description"] == "a ginger cat"
    assert record["payload"]["caption"] == "is this our cat?"
    # the vision turn carried the actual image
    assert any(isinstance(b, ImageBlock) for b in vision.calls[0][1][0].blocks)
    # the agent's own turn ran and saw the message — its reply is the only
    # thing the surface heard; no robotic note (the image was not blind)
    assert provider.calls
    assert kit.connector.sent == ["nice cat!"]


async def test_no_vision_means_one_plain_note_and_no_image_memory() -> None:
    provider = FakeProvider([Turn(text="ok")])
    kit = LoopKit(provider)
    kit.loop._attachments = AttachmentProcessor(FakeRegistry(None), kit.events)

    kit.loop.submit_message(_shared_image_message("look at this"))
    await kit.loop._tick()

    # the plain note lands first, then the turn's own reply
    assert kit.connector.sent[0] == (
        "I can't see this image yet — no vision model is set. Set one with "
        "/config (llm.image_model), or pick a main model that can read "
        "images, and I'll see what you send."
    )
    assert [r["kind"] for r in kit.events.ingested] == ["chat_message"]


async def test_a_filtered_senders_files_are_never_processed() -> None:
    vision = FakeProvider([Turn(text='{"description": "should never run"}')])
    provider = FakeProvider([])
    kit = LoopKit(provider)
    kit.loop._attachments = AttachmentProcessor(FakeRegistry(vision), kit.events)
    kit.events.ingest_result = IngestResult(stored=False, reason="filtered:contacts")

    kit.loop.submit_message(_shared_image_message("from a stranger"))
    await kit.loop._tick()

    assert vision.calls == []  # the bytes never reached the vision model
    assert kit.connector.sent == []  # and nothing was said back


async def test_empty_file_rejection_is_the_only_reply():
    from dataclasses import replace

    provider = FakeProvider([Turn(text="unexpected second answer")])
    kit = LoopKit(provider)
    kit.loop._attachments = AttachmentProcessor(FakeRegistry(provider), kit.events)
    msg = _shared_image_message("describe it")
    kit.loop.submit_message(replace(msg, attachments=(replace(msg.attachments[0], data=b""),)))
    await kit.loop._tick()
    assert len(kit.connector.sent) == 1 and "empty" in kit.connector.sent[0]
    assert not provider.calls


class _ExplodingProcessor:
    async def process(self, message) -> list:
        raise RuntimeError("boom")


async def test_attachment_processing_failure_never_kills_the_tick() -> None:
    provider = FakeProvider([Turn(text="got your message")])
    kit = LoopKit(provider)
    kit.loop._attachments = _ExplodingProcessor()

    kit.loop.submit_message(_shared_image_message("here"))
    await kit.loop._tick()

    # the tick survived: the message itself became memory, the turn ran
    assert [r["kind"] for r in kit.events.ingested] == ["chat_message"]
    assert provider.calls


# ---------------------------------------------------------------------------
# direct providers: setup in chat, the callback's gate, polls, status
# ---------------------------------------------------------------------------


def _provider_apps() -> list[dict]:
    return [
        {
            "key": "gmail",
            "name": "Gmail",
            "provider": "google",
            "status": "not_connected",
            "identity": "",
            "setup_required": True,
        }
    ]


_PROVIDER_SETUP = ConnectResult(
    app="gmail",
    provider="google",
    setup_required=True,
    setup_url="https://console.cloud.google.com/apis/credentials",
    setup_steps=("Enable the Gmail API.",),
    redirect_uri="https://aether.test/api/oauth/google/callback",
    client_id_name="GOOGLE_CLIENT_ID",
    client_secret_name="GOOGLE_CLIENT_SECRET",
)
_PROVIDER_LINK = ConnectResult(
    app="gmail",
    provider="google",
    redirect_url="https://accounts.google.com/o/oauth2/v2/auth?state=abc",
    redirect_uri="https://aether.test/api/oauth/google/callback",
)


async def test_a_direct_provider_setup_paste_connects_without_the_model(tmp_path) -> None:
    provider = FakeProvider([])  # any model call would fail the test
    runtime = FakeProviderRuntime(
        apps=_provider_apps(),
        connect_results=[_PROVIDER_SETUP, _PROVIDER_LINK],
    )
    kit = LoopKit(provider, provider_runtime=runtime)
    store = FakeSecretStore()
    kit.loop._resolver = EnvResolver(tmp_path / ".env", secrets=store)
    kit.loop._secret_store = store

    kit.loop.submit_message(_msg("/apps add gmail"))
    await kit.loop._tick()
    assert "paste GOOGLE_CLIENT_ID here" in kit.connector.sent[-1]

    kit.loop.submit_message(_msg("client-id.apps.googleusercontent.com"))
    await kit.loop._tick()
    assert store.saved == {"GOOGLE_CLIENT_ID": "client-id.apps.googleusercontent.com"}
    assert "paste GOOGLE_CLIENT_SECRET here" in kit.connector.sent[-1]

    kit.loop.submit_message(_msg("client-secret"))
    await kit.loop._tick()
    assert "open this and approve: https://accounts.google.com" in kit.connector.sent[-1]
    assert store.saved["GOOGLE_CLIENT_SECRET"] == "client-secret"
    assert runtime.connect_calls == ["gmail", "gmail"]
    assert kit.events.ingested == []  # the values never became memory
    assert provider.calls == []  # and the model never woke


async def test_provider_walk_cannot_edit_authorization_rules() -> None:
    runtime = FakeProviderRuntime(apps=_provider_apps())
    kit = LoopKit(
        FakeProvider([]),
        config_manager=FakeConfigManager(set_reply="applied."),
        provider_runtime=runtime,
    )

    walk = kit.loop._new_apps_wizard()
    kit.loop._command_scope = kit.loop._surfaces.endpoint(kit.connector)
    kit.loop._apps_walk = walk
    prompt = walk.enter_permissions("gmail", "me@example.com", prefix="gmail__")
    assert "what may I do with gmail?" in prompt

    kit.loop.submit_message(_msg("2"))
    await kit.loop._tick()
    assert not kit.approvals.created
    assert kit.audit.entries[-1]["decision"] == "deny"
    assert kit.audit.entries[-1]["params"]["value"]["tool_pattern"] == "gmail__"
    assert "panel" in kit.connector.sent[-1]
    assert kit.loop._apps_walk is None


async def test_provider_polls_are_filtered_audited_and_ingested() -> None:
    mail_filter = FakeMailFilter()
    poll = PollResult(
        app="gmail",
        tool="gmail__new_mail",
        payload={"successful": True, "data": {"messages": [{"id": "m1"}]}},
        poll_key="new_mail",
        cursor={"history_id": "102"},
    )
    runtime = FakeProviderRuntime(polls=[poll])
    kit = LoopKit(None, provider_runtime=runtime, mail_filter=mail_filter)

    await kit.loop._run_due_provider_polls()

    assert runtime.committed == [poll]
    assert mail_filter.calls
    assert mail_filter.calls[0][0] == "gmail__new_mail"
    assert kit.audit.entries[-1]["tool_name"] == "gmail__new_mail"
    assert kit.audit.entries[-1]["decision"] == "allow"
    assert kit.events.ingested == [
        {
            "source": "gmail",
            "kind": "poll:new_mail",
            "payload": {"result": '{"filtered": true}'},
            "sender": None,
        }
    ]


async def test_a_failed_ingest_leaves_the_poll_cursor_alone() -> None:
    poll = PollResult(
        app="gmail",
        tool="gmail__new_mail",
        payload={"successful": True, "data": {"messages": [{"id": "m1"}]}},
        poll_key="new_mail",
        cursor={"history_id": "102"},
    )
    runtime = FakeProviderRuntime(polls=[poll])
    kit = LoopKit(None, provider_runtime=runtime)

    async def boom(result):
        raise RuntimeError("the store is down")

    kit.loop._consume_poll_result = boom  # type: ignore[method-assign]

    await kit.loop._run_due_provider_polls()

    # no commit: the next poll re-reads the same window, and message-id
    # dedup makes the repeat harmless
    assert runtime.committed == []


async def test_the_status_names_a_connected_direct_provider() -> None:
    runtime = FakeProviderRuntime(
        apps=[
            {
                "key": "gmail",
                "name": "Gmail",
                "status": "active",
                "identity": "me@example.com",
                "setup_required": False,
            }
        ]
    )
    kit = LoopKit(None, provider_runtime=runtime)
    status = await kit.loop._apps_status()
    assert "Gmail — me@example.com — connected" in status


async def test_an_outage_says_one_line_and_one_recovery() -> None:
    breaker = CircuitBreaker(failures=1, base_seconds=60.0, jitter=lambda: 0.5)
    kit = LoopKit(None, db_breaker=breaker)
    breaker.record_failure()  # the circuit opens

    await kit.loop._tick()
    await kit.loop._tick()

    assert len(kit.connector.sent) == 1
    assert "temporarily unavailable" in kit.connector.sent[0]

    breaker.record_success()  # the probe worked
    await kit.loop._tick()

    assert len(kit.connector.sent) == 2
    assert "reachable again" in kit.connector.sent[1]


async def test_messages_wait_in_the_queue_while_the_database_is_down() -> None:
    breaker = CircuitBreaker(failures=1, base_seconds=60.0, jitter=lambda: 0.5)
    kit = LoopKit(None, db_breaker=breaker)
    breaker.record_failure()

    kit.loop.submit_message(_msg("are you there?"))
    await kit.loop._tick()

    assert kit.loop._queue.qsize() == 1
    assert len(kit.connector.sent) == 1  # the notice, not a model turn


def test_the_loop_wakes_for_the_database_probe() -> None:
    breaker = CircuitBreaker(failures=1, base_seconds=0.5, jitter=lambda: 0.5)
    kit = LoopKit(None, db_breaker=breaker)
    breaker.record_failure()

    assert kit.loop._next_wait() <= 0.5


async def test_silent_reminder_turn_is_not_delivery():
    kit = LoopKit(FakeProvider([Turn(text="")]))
    assert not await kit.loop._turn([], [_event(1)])
    assert not kit.connector.sent


async def test_whatsapp_history_advances_without_hiding_interleaved_live_event():
    kit = LoopKit(FakeProvider([Turn(text="")]))
    for i in (1, 3):
        event = _event(i, "whatsapp", "message")
        event.meta["imported"] = True
        kit.events.events[i] = event
    kit.events.events[2] = _event(2)
    await kit.loop._tick()
    assert kit.loop._last_event_id == 3
    assert kit.salience.scored == [2]
    assert [o["id"] for o in kit.traces.created[-1]["payload"]["trigger"]["observations"]] == [2]


async def test_whatsapp_recall_is_ephemeral():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall(id="open", name="request_tools")]),
            Turn(
                text="",
                tool_calls=[
                    ToolCall(
                        id="search", name="memory_search", arguments={"query": "WhatsApp: comet"}
                    )
                ],
            ),
            Turn(
                text="scoped reasoning",
                tool_calls=[
                    ToolCall(
                        id="blocked",
                        name="mail__send_message",
                        arguments={
                            "to": "x@example.com",
                            "body": "scoped result leak",
                            "_plain": "scoped result plain leak",
                        },
                    )
                ],
            ),
            Turn(
                text="",
                tool_calls=[
                    ToolCall(
                        id="reply",
                        name="message__send",
                        arguments={
                            "text": "scoped reply",
                            "internal_notes": "scoped result note",
                            "_plain": "scoped reply plain",
                        },
                    )
                ],
            ),
        ]
    )
    kit = LoopKit(provider, config_manager=FakeConfigManager())
    kit.add_tool("mail__send_message", result="never run")
    from aether.origin import WhatsAppOrigin

    identity = WhatsAppOrigin("account", "owner", "owner", 1, 1, 1)
    sync = SimpleNamespace(
        version=1,
        conversation=Mock(return_value=[]),
        remember=Mock(),
        authorized=AsyncMock(return_value=True),
        recall=AsyncMock(return_value="scoped result"),
    )
    kit.events.whatsapp = sync
    kit.connector.name = "whatsapp"
    kit.connector.identity = identity
    kit.connector.approval_destination = identity.destination
    kit.connector.sync = sync
    await kit.loop._turn(
        [
            InboundMessage(
                "whatsapp",
                "owner",
                "find comet",
                "chat",
                message_id="1",
                whatsapp=identity,
                reply_to_text="earlier private text",
            )
        ],
        [],
    )
    assert {spec.name for spec in provider.calls[0][2]} == {
        "message__send",
        "message__ask",
        "request_tools",
    }
    assert "scoped result" in _held_contents(provider, 2)
    assert "scoped result" not in str(kit.traces.created)
    assert "scoped reply" not in str(kit.traces.created)
    assert "scoped reasoning" not in str(kit.traces.created)
    assert "earlier private text" not in str(kit.traces.created)
    created = kit.traces.created[-1]
    assert created["label"] == "find comet"
    payload = created["payload"]
    assert payload["trigger"]["messages"][0]["surface"] == "whatsapp"
    assert payload["trigger"]["messages"][0]["text"] == "find comet"
    assert "reply" not in payload
    assert [c["plain"] for c in payload["calls"]] == [
        "Searching my memory",
        "Sending an email",
        "Messaging you",
    ]
    assert all(c["params"] == {} and c["data"] == {} for c in payload["calls"])


async def test_whatsapp_turn_records_visible_trace_like_other_chats():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from aether.agent.traces import panel_payload
    from aether.origin import WhatsAppOrigin

    provider = FakeProvider(
        [
            Turn(
                text="",
                tool_calls=[
                    ToolCall(id="mail", name="mail__list_messages", arguments={"limit": 2})
                ],
            ),
            Turn(text="Two unread emails."),
        ]
    )
    kit = LoopKit(provider, config_manager=FakeConfigManager())
    kit.add_tool("mail__list_messages", result="2 unread: alice, bob")
    identity = WhatsAppOrigin("account", "owner", "owner", 1, 1, 1)
    sync = SimpleNamespace(
        version=1,
        conversation=Mock(return_value=[]),
        remember=Mock(),
        authorized=AsyncMock(return_value=True),
        recall=AsyncMock(return_value=""),
    )
    kit.events.whatsapp = sync
    kit.connector.name = "whatsapp"
    kit.connector.identity = identity
    kit.connector.approval_destination = identity.destination
    kit.connector.sync = sync
    await kit.loop._turn(
        [
            InboundMessage(
                "whatsapp", "owner", "check unread email", "chat", message_id="1", whatsapp=identity
            )
        ],
        [],
    )
    created = kit.traces.created[-1]
    assert created["label"] == "check unread email"
    payload = created["payload"]
    assert payload["trigger"]["messages"][0]["surface"] == "whatsapp"
    assert payload["trigger"]["messages"][0]["text"] == "check unread email"
    assert payload["calls"][0]["name"] == "mail__list_messages"
    assert payload["calls"][0]["decision"] == "allow"
    assert payload["reply"] == "Two unread emails."
    assert "whatsapp" in payload["chat_refs"]
    assert payload["scope"]
    view = panel_payload(payload, "en")
    assert view["trigger"]["messages"] == [
        {"surface": "whatsapp", "handle": "owner", "text": "check unread email"}
    ]
    assert view["calls"][0]["plain"] == "Checking mail"
    assert view["calls"][0]["decision"] == "allow"
    assert view["reply"] == "Two unread emails."


async def test_whatsapp_does_not_mix_saved_chat_into_general_memory_search():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock

    from aether.origin import WhatsAppOrigin

    def lookup(query):
        return Turn(
            text="",
            tool_calls=[ToolCall(id=query, name="memory_search", arguments={"query": query})],
        )

    provider = FakeProvider([lookup("comet"), lookup("WhatsApp: comet"), Turn(text="Done")])
    kit = LoopKit(provider, config_manager=FakeConfigManager())
    identity = WhatsAppOrigin("account", "owner", "owner", 1, 1, 1)
    sync = SimpleNamespace(
        version=1,
        conversation=Mock(return_value=[]),
        remember=Mock(),
        authorized=AsyncMock(return_value=True),
        recall=AsyncMock(return_value="WhatsApp message about comet"),
    )
    kit.events.whatsapp = sync
    kit.connector.name = "whatsapp"
    kit.connector.identity = identity
    kit.connector.approval_destination = identity.destination
    kit.connector.sync = sync
    await kit.loop._turn(
        [
            InboundMessage(
                "whatsapp",
                "owner",
                "Compare the comet notes to WhatsApp",
                "chat",
                message_id="1",
                whatsapp=identity,
            )
        ],
        [],
    )
    assert "WhatsApp message about comet" not in _held_contents(provider, 1)
    assert "WhatsApp message about comet" in _held_contents(provider, 2)
    sync.recall.assert_awaited_once_with({"query": "WhatsApp: comet"})
