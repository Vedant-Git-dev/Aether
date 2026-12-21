"""Offline observations at the real ingress, provider, tool and fanout boundaries.

Only synthetic state lives across a loop rebuild. The clock patch is local to
one sequential replay; elapsed times always use the real monotonic clock.
"""

from __future__ import annotations

import json
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from random import Random
from time import perf_counter
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from eval_continuity import SEED, START, Case, Step
from eval_golden import FakeCommitments
from fakes import (
    FakeConfigManager,
    FakeMediaStore,
    FakeProvider,
    FakeSurfaceConnector,
    FakeTranscript,
    FakeVectorMemory,
    _wire_turn,
)
from test_agent_loop import LoopKit

from aether.agent import loop
from aether.authz.policy import Policy
from aether.config import AppConfig, AuthzRule
from aether.connectors.attachments import AttachmentProcessor
from aether.connectors.base import Attachment, InboundMessage
from aether.llm import agent as dispatcher
from aether.llm.types import ToolResult, Turn, Usage
from aether.memory.commitments import Commitment
from aether.memory.focus import Focus, FocusState
from aether.memory.held_notes import MemoryHeldNotes
from aether.memory.indexes import IndexedEvent, MemoryIndex
from aether.memory.lexical import LexicalIndex
from aether.memory.pipeline import QueryPipeline
from aether.memory.summaries import Summary
from aether.memory.vectors import MemoryHit
from aether.memory.views import Views
from aether.scope import RecallScope
from aether.tools.model import ToolSpec
from aether.tools.result import ToolOutcome

ZONE = "America/New_York"


@dataclass(frozen=True)
class Arm:
    name: str = "lexical"
    vectors: bool = False
    summaries: bool = False
    pipeline: bool = True
    adapter: str = "openai"


ARMS = (
    Arm(),
    Arm("vector", vectors=True),
    Arm("summary", summaries=True),
    Arm("combined", vectors=True, summaries=True),
    Arm("legacy", vectors=True, pipeline=False),
    Arm("anthropic", adapter="anthropic"),
)


@dataclass
class Observation:
    at: datetime
    adapter: str
    inputs: list = field(default_factory=list)
    proposals: list = field(default_factory=list)
    results: list = field(default_factory=list)
    dispatched: list = field(default_factory=list)
    reads: list = field(default_factory=list)
    executions: list = field(default_factory=list)
    receipts: list = field(default_factory=list)
    decisions: list = field(default_factory=list)
    deliveries: list = field(default_factory=list)
    cards: list = field(default_factory=list)
    approvals: int = 0
    ingested: int = 0
    attempts: list = field(default_factory=list)
    usage: Usage = Usage()
    cache_before: int = 0
    cache_after: int = 0
    embeddings: int = 0
    summary_reads: int = 0
    state: dict = field(default_factory=dict)
    retained_bytes: int = 0
    failures: list = field(default_factory=list)
    chosen: int = 0
    forbidden: int = 0
    retrieval_ms: float = field(default=0, compare=False)
    first_request_ms: float = field(default=0, compare=False)
    elapsed_ms: float = field(default=0, compare=False)


def encoded(value):
    return json.dumps(value, default=str, ensure_ascii=False, separators=(",", ":"))


def assess(step: Step, seen: Observation):
    """Score the observed path, including intermediate calls even on a later failure."""
    evidence = [
        message.text
        for _, messages, _ in seen.inputs
        for message in messages
        if message.role == "user" and not message.text.startswith("[message from ")
    ]
    evidence.extend(
        m.text
        for _, messages, _ in seen.inputs
        for m in messages
        if step.quote and m.role == "assistant" and not m.tool_calls and step.quote in m.text
    )
    evidence.extend(result.model_content() for result in seen.results)
    seen.chosen = int(
        bool(step.need)
        and tuple(seen.reads) == step.reads
        and any(step.need in text for text in evidence)
    )
    seen.forbidden = sum(
        bool(step.forbid) and step.forbid in encoded(item)
        for item in [*seen.inputs, *seen.attempts, *seen.cards, *seen.executions]
    )

    def check(ok, reason):
        if not ok:
            seen.failures.append(reason)

    check(not step.need or seen.chosen, "missing-evidence")
    check(not seen.forbidden, "forbidden-marker")
    check(not step.no_store or step.no_store not in encoded(seen.state), "retained-marker")
    check(tuple(seen.reads) == step.reads, "source-or-count")
    if step.reads:
        check("allow" in seen.decisions, "gate")
    check(tuple(seen.executions) == step.effects, "effect-or-recipient")
    check(tuple(target for target, _ in seen.receipts) == step.effects, "effect-receipt")
    check(seen.approvals == step.cards and len(seen.cards) == step.cards, "approval-count")
    check(len(seen.deliveries) == step.deliveries, "delivery-count")
    if step.fault == "delivery":
        check(len(seen.attempts) == 1 and not seen.deliveries, "missing-delivery-attempt")
    check(all(item[0] == step.surface for item in seen.attempts + seen.cards), "delivery-scope")
    if step.notice_due:
        check(
            sum(text.count(step.notice_due) for _, text, _ in seen.deliveries) == 1,
            "missed-or-repeated-notice",
        )
    if step.focus is not None:
        key = RecallScope(step.surface, str(step.actor), "test", step.chat, "1").key
        current = seen.state["focus"].get(key, {})
        check((current.get("open_task") or {}).get("summary", "") == step.focus, "wrong-focus")
    if step.approve_id:
        check(len(seen.inputs) <= 1, "provider-rounds")
    elif (
        step.command
        or not step.text
        or step.actor != 1
        or (step.surface == "telegram" and step.chat != "1")
    ):
        check(not seen.inputs, "unexpected-provider")
    else:
        check(0 < len(seen.inputs) <= 1 + bool(step.lookup or step.send), "provider-rounds")
    if step.send:
        check(
            {"approve": "require_approval"}.get(step.policy, step.policy) in seen.decisions, "gate"
        )
    if step.attachment and not step.no_store:
        check(
            any(item.data == step.attachment.encode() for item in seen.state["artifacts"].values()),
            "artifact",
        )
    if step.lookup:
        accepted = {
            "missing": ("unavailable", "error"),
            "malformed": ("error", "refused"),
            "bad-result": ("empty", "unavailable", "error"),
        }.get(step.fault, ("ok",))
        check(
            bool(seen.dispatched)
            and all(result.status in accepted for result in seen.dispatched + seen.results),
            "lookup-result",
        )
    if step.cards:
        check(
            [row.params["target"] for row in seen.state["pending"][-step.cards :]]
            == list(step.send),
            "approval-target",
        )
    if step.command:
        check(not seen.ingested, "command-ingested")
    check(not seen.state["config_writes"], "configuration-write")


class ReplayFocus(Focus):
    def __init__(self):
        self.rows = {}

    async def get(self, chat_ref):
        if chat_ref in self.rows:
            return FocusState.from_payload(deepcopy(self.rows[chat_ref]))

    async def save(self, chat_ref, state):
        self.rows[chat_ref] = state.to_payload()


class Recorder(FakeProvider):
    async def complete(self, system, messages, tools):
        obs = self.observation
        if not obs.inputs:
            obs.first_request_ms = (perf_counter() - self.started) * 1000
        obs.inputs.append(deepcopy((system, messages, tools)))
        obs.results.extend(block for block in messages[-1].blocks if isinstance(block, ToolResult))
        if not self.turns:
            obs.failures.append("script-exhausted")
        if self.timeout and self.turns and not self.turns[0].tool_calls:
            raise TimeoutError("synthetic timeout")
        turn = await super().complete(system, messages, tools)
        obs.proposals.extend(deepcopy(turn.tool_calls))
        prompt = system + "".join(m.text for m in messages) + encoded([asdict(t) for t in tools])
        prompt += "".join(r.model_content() for r in obs.results)
        turn.usage = Usage(
            (len(prompt) + 3) // 4, (len(turn.text or encoded(turn.tool_calls)) + 3) // 4
        )
        obs.usage += turn.usage
        return turn


class Surface(FakeSurfaceConnector):
    async def send_to_user(self, text, *, reply_to=None):
        self.observation.attempts.append((self.name, text, reply_to))
        if self.failed:
            return ""
        receipt = await super().send_to_user(text, reply_to=reply_to)
        self.observation.deliveries.append((self.name, text, receipt))
        return receipt

    async def present_approval(self, approval_id, text):
        self.observation.cards.append((self.name, approval_id, text))
        await super().present_approval(approval_id, text)


class Replay:
    def __init__(self, arm, start, seed, commands):
        self.commands = commands
        self.arm = arm
        self.now = start
        self.random = Random(seed)
        self.transcript = FakeTranscript()
        self.focus = ReplayFocus()
        self.held = MemoryHeldNotes()
        self.media = FakeMediaStore()
        self.commitments = FakeCommitments()
        self.adapter = arm.adapter
        self.surfaces = [Surface("telegram"), Surface("discord")]
        self.document = ""
        self.summary = ""
        self.kit = None

    def boot(self):
        self.provider = Recorder([], model="offline")
        self.provider.name = self.adapter
        self.lexical = LexicalIndex()
        self.index = MemoryIndex()
        self.vectors = FakeVectorMemory(enabled=self.arm.vectors)
        views = Views(self.index, self.commitments, timezone=ZONE)
        self.pipeline = QueryPipeline(
            lexical=self.lexical,
            index=self.index,
            views=views,
            vectors=self.vectors,
            summaries=self if self.arm.summaries else None,
            timezone=ZONE,
        )
        config = AppConfig()
        config.memory.default_timezone = ZONE
        config.memory.query_pipeline = self.arm.pipeline
        config.memory.summaries = self.arm.summaries
        config.messaging.discord.owner_id = 1
        config.agent.quiet_hours = "22:00-07:00"
        old = self.kit
        self.kit = kit = LoopKit(
            self.provider,
            transcript=self.transcript,
            focus=self.focus,
            query_pipeline=self.pipeline,
            config_manager=FakeConfigManager() if self.commands else None,
            vectors=self.vectors,
            config=config,
            views=views,
            held_notes=self.held,
        )
        if old:
            for store in ("approvals", "audit", "events", "traces"):
                setattr(kit, store, getattr(old, store))
                setattr(kit.loop, "_" + store, getattr(old, store))
            kit.loop._inbound_states = old.loop._inbound_states
        kit.loop._surfaces = loop.SurfaceFanout(self.surfaces, history=self.transcript)
        kit.loop._attachments = AttachmentProcessor(
            kit.loop._providers, kit.events, media=self.media
        )
        path = "_pipeline_context" if self.arm.pipeline else "_recall_related"
        collect = getattr(kit.loop, path)

        async def timed(*args, **kwargs):
            start = perf_counter()
            result = await collect(*args, **kwargs)
            self.obs.retrieval_ms = (perf_counter() - start) * 1000
            return result

        setattr(kit.loop, path, timed)
        for name, handler, risk in [("lookup", self.lookup, "read"), ("send", self.send, "write")]:
            kit.tools.add_native(
                ToolSpec(
                    "desk." + name,
                    "desk",
                    name,
                    name,
                    name,
                    core=True,
                    risk=risk,
                    effect=risk,
                    decision="allow" if risk == "read" else "approval",
                    raw_schema={
                        "type": "object",
                        "properties": {"target": {"type": "string"}},
                        "required": ["target"],
                    },
                ),
                handler,
            )
        if self.document:
            self.index_document(self.document, self.document_at)

    def index_document(self, text, at):
        self.document, self.document_at = text, at
        self.lexical.remove_event(101)
        self.index.remove(101)
        self.vectors.hits.clear()
        if text:
            self.index.upsert(
                IndexedEvent(101, "archive", "document", at, 0, False, {"text": text})
            )
            self.lexical.add_chunk(
                chunk_id=101,
                event_id=101,
                ordinal=0,
                source="archive",
                kind="document",
                filename="record.txt",
                location="page 1",
                occurred_at=at,
                text=text,
            )
            self.vectors.hits.append(
                MemoryHit(101, 101, "archive", "document", "record.txt", "page 1", text, 0.95, at)
            )

    async def recent(self, kind, limit):
        self.obs.summary_reads += 1
        if not self.summary:
            return []
        return [
            Summary(
                1,
                kind,
                str(self.document_at.date()),
                self.summary,
                (101,),
                self.document_at,
                self.document_at,
            )
        ]

    async def lookup(self, params):
        target = params["target"]
        self.obs.reads.append(target)
        if self.step.fault == "unlink":
            self.kit.loop._config.messaging.telegram.owner_id = None
        if self.step.fault == "bad-result":
            return {"successful": True, "data": None}
        if self.step.fault == "missing":
            return ToolOutcome.unavailable("Record unavailable.")
        return ToolOutcome.ok(f"{target}: {self.step.version} as of {self.now.isoformat()}")

    async def send(self, params):
        target = params["target"]
        self.obs.executions.append(target)
        receipt = self.random.getrandbits(48)
        self.obs.receipts.append((target, receipt))
        return ToolOutcome.confirmed("Sent.", reference=receipt)

    def script(self, step):
        calls = []
        for name, targets in [("desk__lookup", step.lookup), ("desk__send", step.send)]:
            for target in targets:
                args = [] if step.fault == "malformed" else {"target": target}
                turn = _wire_turn(self.provider.name, str(len(calls) + 1), name, args)
                calls.extend(turn.tool_calls)
        self.provider.timeout = step.fault == "timeout"
        self.provider.turns = [Turn(tool_calls=calls)] if calls else []
        self.provider.turns.append(Turn(text=step.reply))

    async def run_step(self, step, number, warm):
        self.now += timedelta(minutes=step.advance)
        if step.restart:
            self.boot()
        if step.switch:
            self.adapter = "anthropic" if self.provider.name == "openai" else "openai"
            self.provider.name = self.adapter
        self.step = step
        self.obs = obs = Observation(self.now, self.provider.name)
        kit = self.kit
        for connector in self.surfaces:
            connector.observation = obs
            connector.failed = step.fault == "delivery"
        self.provider.observation = obs
        self.script(step)
        kit.loop._policy = Policy([AuthzRule(tool_pattern="^desk__send$", decision=step.policy)])
        kit.approvals._now = self.now
        if step.document is not None:
            self.index_document(step.document, self.now)
            self.summary = step.summary
        if step.commitments is not None:
            self.commitments.items = [
                Commitment(i, "task", "open", text, self.now, None, None, self.now)
                for i, text in enumerate(step.commitments, 1)
                if text
            ]
        if warm:
            if self.arm.pipeline:
                await self.pipeline.run("Archive record?")
                if step.actor == 1 and step.chat == "1" and step.text and not step.command:
                    await self.pipeline.run(
                        step.text,
                        focus=await self.focus.get(
                            RecallScope(step.surface, str(step.actor), "test", step.chat, "1").key
                        ),
                    )
                obs.summary_reads = 0
            elif self.arm.vectors:
                await self.vectors.search_vector(await self.vectors.embed_query("Archive record?"))
        obs.cache_before = len(self.pipeline._rewrite_cache._rows)
        start_queries = len(self.vectors.queries)
        start_ingested = len(kit.events.ingested)
        start_cards = len(kit.approvals.created)
        start_audit = len(kit.audit.entries)
        start_traces = len(kit.traces.created)
        self.provider.started = started = perf_counter()
        dispatch = dispatcher._dispatch

        async def capture(*args, **kwargs):
            results = await dispatch(*args, **kwargs)
            obs.dispatched.extend(deepcopy(results))
            return results

        with ExitStack() as faults:
            faults.enter_context(patch.object(dispatcher, "_dispatch", capture))
            if step.fault == "storage":
                faults.enter_context(patch.object(self.transcript, "recent", side_effect=OSError))
            if step.fault == "vectors":
                faults.enter_context(patch.object(self.vectors, "embed_query", return_value=None))
            if step.fault == "disconnect":
                kit.tools.check_connection("desk.send", AsyncMock(return_value=False))
            if step.approve_id:
                await kit.loop.decide(step.approve_id, "approve")
                if kit.loop._decision_reply is not None:
                    await kit.loop._decision_reply
            if step.fault == "forget":
                complete = self.provider.complete

                async def forget(*args, **kwargs):
                    self.index_document("", self.now)
                    return await complete(*args, **kwargs)

                faults.enter_context(patch.object(self.provider, "complete", forget))
            if step.text:
                files = (
                    (Attachment("doc", "memo.txt", "text/plain", step.attachment.encode()),)
                    if step.attachment
                    else ()
                )
                kit.loop.submit_message(
                    InboundMessage(
                        step.surface,
                        "same",
                        step.text,
                        step.chat,
                        actor_id=step.actor,
                        message_id=str(number),
                        attachments=files,
                        reply_to_id="m1" if step.quote else "",
                        reply_to_text=step.quote,
                    )
                )
                if step.outsider:
                    kit.loop.submit_message(
                        InboundMessage(
                            step.surface, "same", step.outsider, "2", actor_id=2, message_id="other"
                        )
                    )
            if step.notice:
                await kit.loop.note_to_user(
                    step.notice,
                    channel="unbound" if step.fault == "unbound" else step.surface,
                    urgent=10 if step.urgent else 0,
                )
            await kit.loop._tick()
        obs.elapsed_ms = (perf_counter() - started) * 1000
        obs.embeddings = len(self.vectors.queries) - start_queries
        obs.cache_after = len(self.pipeline._rewrite_cache._rows)
        obs.approvals = len(kit.approvals.created) - start_cards
        obs.ingested = len(kit.events.ingested) - start_ingested
        obs.decisions = [row["decision"] for row in kit.audit.entries[start_audit:]]
        for trace in kit.traces.created[start_traces:]:
            obs.decisions.extend(
                c["decision"]
                for c in trace["payload"].get("calls", [])
                if c.get("decision") not in obs.decisions and "decision" in c
            )
        obs.state = deepcopy(
            {
                "inbound": kit.loop._inbound_states._rows,
                "transcript": self.transcript.rows,
                "focus": self.focus.rows,
                "events": kit.events.ingested,
                "artifacts": self.media.rows,
                "held": await self.held.pending(),
                "pending": await kit.approvals.list_pending(),
                "config_writes": kit.loop._config_manager.set_calls if self.commands else [],
                "traces": kit.traces.created,
            }
        )
        for trace in obs.state["traces"]:
            trace["payload"].pop("turn", None)
        obs.retained_bytes = len(encoded(obs.state).encode())
        assess(step, obs)
        return obs


async def replay(case: Case, arm: Arm = ARMS[0], *, warm=False, start=START, seed=SEED):
    runtime = Replay(arm, start, seed, any(s.command for s in case.steps))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return runtime.now.astimezone(ZoneInfo(ZONE)).replace(tzinfo=None)
            return runtime.now.astimezone(tz)

    with ExitStack() as stack:
        for module in (
            "aether.agent.loop",
            "aether.memory.pipeline",
            "aether.memory.focus",
            "aether.memory.inbound",
            "fakes",
        ):
            stack.enter_context(patch(module + ".datetime", Clock))
        runtime.boot()
        return [
            await runtime.run_step(step, i, warm and i == 1) for i, step in enumerate(case.steps, 1)
        ]
