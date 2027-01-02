from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from eval_continuity import DEVELOPMENT, HELD_OUT
from fakes import FakeProvider, FakeVectorMemory
from test_agent_loop import _msg
from test_evidence import URL
from test_memory_access import _chat
from test_memory_control import _world
from test_query_pipeline_loop import _answer, _pipeline, _working_context
from test_work import SCOPE, start

from aether.agent.composer import tool_call_for_testing
from aether.agent.tools import register_native_tools
from aether.authz.policy import Policy
from aether.chat.ws import ChatHistory
from aether.config import AuthzRule
from aether.llm.types import ToolCall, Turn
from aether.memory.access import LEGACY, at_revision
from aether.memory.verify import find_findings
from aether.memory.work import WorkStore
from aether.scope import use_scope
from aether.web import FetchedPage, WebTools
from aether.workspace.store import Workspace


@pytest.fixture
async def conversation(db, monkeypatch):
    world = await _world(db)
    access = world.control.access
    async with access.change(LEGACY.model_copy(update={"continuity": "learning"})):
        pass
    workspace = Workspace(db, cipher=access.cipher)
    discussions = []
    fetch = AsyncMock(
        return_value=FetchedPage(
            "Report", URL, "Cobalt calibration: 001.20", False, "text/plain", public=True
        )
    )
    monkeypatch.setattr("aether.web.fetch_page", fetch)

    async def run(number, text, *turns, quote="", routed=True, vectors=False, setup=None):
        provider = FakeProvider(list(turns) or [_answer("Understood.")])
        kit = _chat(world, db, provider)
        kit.connector._ids = number - 1
        loop = kit.loop
        discussions.append(loop._transcript.discussions)
        loop._workspace = workspace
        loop._work = WorkStore(access, enabled=True)
        loop._focus = loop._work.focus
        loop._config.continuity_ceiling = "local"
        loop._config.memory.query_pipeline = routed
        loop._query_pipeline = _pipeline()
        if vectors:
            loop._vectors = loop._query_pipeline._retriever._vectors = FakeVectorMemory()
        register_native_tools(
            registry=kit.tools,
            events=kit.events,
            entities=None,
            approvals=kit.approvals,
            scheduler=kit.scheduler,
            surfaces=None,
            capture_box=kit.capture_box,
            workspace=workspace,
            web=WebTools(resolver=None, counters=None, config=loop._config),
            pipeline=loop._query_pipeline,
            work=loop._work,
        )
        if setup:
            setup(kit)
        await loop.handle_inbound(replace(_msg(text, reply_to_id=quote), message_id=str(number)))
        await loop._tick()
        return provider, kit

    yield run, fetch, WorkStore(access, enabled=True)
    # Index maintenance inherits the turn's access checks. Let those reads
    # finish before the database fixture takes exclusive locks for cleanup.
    for index in discussions:
        if index.task:
            await index.task


def lookup():
    return (
        Turn(tool_calls=[ToolCall("load", "tools__load", {"ids": ["web.fetch"]})]),
        Turn(tool_calls=[ToolCall("read", "web__fetch", {"url": URL})]),
        _answer("I read the report."),
    )


@pytest.mark.integration
@pytest.mark.parametrize(("routed", "vectors"), [(False, False), (True, False), (True, True)])
async def test_recover_omitted_passage_without_project(conversation, routed, vectors):
    run, fetch, store = conversation
    await run(1, "Read the report", *lookup())
    provider, kit = await run(
        2,
        "What did it say about calibration?",
        _answer("It was 001.20."),
        routed=routed,
        vectors=vectors,
    )
    assert "Cobalt calibration: 001.20" in _working_context(provider)
    assert kit.connector.sent == ["It was 001.20."] and len(provider.calls) == 1
    assert fetch.await_count == 1 and not (await store.inspect())["items"]


def test_claim_cannot_borrow_an_unrelated_span():
    findings = find_findings(
        '"Copper mineral" cost 123 [E1].',
        chunks_by_event={1: ["Copper", "mineral 1234"], 2: ["Copper mineral 123"]},
        known_event_ids={1, 2},
    )
    assert {f.kind for f in findings if not f.supported} == {"quote", "number"}


def search(query="Cobalt"):
    return Turn(tool_calls=[ToolCall("query", "memory__search", {"query": query})])


@pytest.mark.integration
async def test_on_demand_search_reuses_the_scoped_map_and_limit(conversation):
    run, fetch, _ = conversation
    await run(1, "Read the report", *lookup())

    def setup(kit):
        kit.loop._config.memory.max_search_rounds = 1

    provider, kit = await run(
        2,
        "Look up a detail",
        search(),
        search("report"),
        _answer("Found 001.20 [P1]."),
        setup=setup,
        routed=False,
    )
    assert "001.20" not in _working_context(provider)
    first = provider.calls[1][1][-1].blocks[0]
    assert "Cobalt calibration: 001.20" in first.content and first.status == "ok"
    assert provider.calls[2][1][-1].blocks[0].status == "refused"
    assert kit.connector.sent == ["Found 001.20."] and fetch.await_count == 1
    assert "Cobalt calibration" not in str(kit.traces.created)


@pytest.mark.integration
@pytest.mark.parametrize(
    "tool,decision", [("web_fetch", "deny"), ("web__fetch", "approve"), ("memory.search", "deny")]
)
async def test_recheck_source_policy_before_automatic_and_manual_search(
    conversation, tool, decision
):
    run, _, _ = conversation
    await run(1, "Read the report", *lookup())

    def deny(kit):
        kit.loop._policy = Policy([AuthzRule(tool_pattern=tool, decision=decision)])

    provider, _ = await run(
        2, "What was the calibration?", search(), _answer("Unavailable."), setup=deny
    )
    assert "001.20" not in repr(provider.calls)


@pytest.mark.integration
async def test_scoped_fallback_age_conflict_and_anchored_history(db, conversation):
    run, fetch, _ = conversation
    await run(1, "Read the report", *lookup())
    await run(2, "Another subject")

    def offline(kit):
        kit.loop._query_pipeline.run = AsyncMock(side_effect=TimeoutError())

    provider, _ = await run(3, "What was the value?", quote="m1", setup=offline)
    assert "001.20" in _working_context(provider)
    provider, _ = await run(4, "What was the calibration?", quote="unverified")
    assert "001.20" not in _working_context(provider)
    fetch.return_value = replace(fetch.return_value, text="Cobalt calibration: 999.50")
    await run(5, "Refresh the report", *lookup())
    provider, _ = await run(6, "Cobalt calibration?")
    context = _working_context(provider)
    assert "versions disagree" in context and "999.50" not in context and "001.20" not in context
    await db.execute("UPDATE work_evidence SET expires_at=now()-interval '1 second'")
    provider, _ = await run(7, "What did it say?", quote="m5")
    assert "999.50" not in _working_context(provider) and (
        "fresh check" in _working_context(provider) or "unavailable" in _working_context(provider)
    )


@pytest.mark.integration
async def test_freshness_and_revision_are_checked_again(conversation):
    run, fetch, _ = conversation
    await run(1, "Read the report", *lookup())
    fetch.return_value = replace(fetch.return_value, text="Cobalt calibration: 888.12")
    provider, kit = await run(
        2, "What is the current calibration?", *lookup()[:2], _answer("Now 888.12.")
    )
    assert "001.20" not in _working_context(provider) and "fresh check" in _working_context(
        provider
    )
    assert kit.connector.sent == ["Now 888.12."] and len(provider.calls) == 3
    provider, kit = await run(
        3,
        "Latest calibration?",
        _answer("It is 001.20."),
        tool_call_for_testing("It is 333.88.", resolutions={"finding-1": "remove"}),
    )
    assert "001.20" not in repr(kit.connector.sent) and "333.88" not in repr(kit.connector.sent)


@pytest.mark.integration
async def test_ambiguous_work_and_verified_reply(conversation):
    run, _, store = conversation
    for n, title in enumerate(("North bridge", "South bridge"), 1):
        with at_revision(1):
            await store.change(uuid4(), start(title), home=SCOPE.key)
        await run(n, title)
    provider, _ = await run(3, "Continue", quote="m1")
    assert "Review North bridge" in _working_context(
        provider
    ) and "Review South bridge" not in _working_context(provider)
    provider, kit = await run(4, "Send that bridge", _answer("Done."))
    assert len(kit.connector.sent) == 1 and all(
        t in kit.connector.sent[0] for t in ("North bridge", "South bridge", "?")
    )
    provider, _ = await run(5, "Unrelated topic")
    assert "Review North bridge" not in _working_context(provider)


@pytest.mark.integration
async def test_workspace_read_is_version_bound(db, conversation):
    run, _, store = conversation
    workspace = Workspace(db, cipher=store.cipher)
    await workspace.remember("Graphite pressure 455", "daily")
    await run(
        1,
        "Check my notes",
        Turn(tool_calls=[ToolCall("load", "tools__load", {"ids": ["workspace.read"]})]),
        Turn(tool_calls=[ToolCall("read", "workspace__read", {"file": "daily"})]),
        _answer("Read."),
    )
    provider, _ = await run(2, "Graphite?", routed=False)
    assert "Graphite pressure 455" in _working_context(provider)
    await workspace.remember("Graphite pressure 677", "daily")
    provider, _ = await run(3, "Graphite?", routed=False)
    assert "455" not in _working_context(provider)


@pytest.mark.integration
@pytest.mark.parametrize("refresh", [False, True])
async def test_observation_is_not_an_action_precondition(conversation, refresh):
    run, fetch, _ = conversation
    await run(1, "Read the report", *lookup())
    load = Turn(
        tool_calls=[ToolCall("load", "tools__load", {"ids": ["workspace.remember", "web.fetch"]})]
    )
    write = Turn(
        tool_calls=[
            ToolCall(
                "save", "workspace__remember", {"text": "Store cobalt measurement", "kind": "daily"}
            )
        ]
    )
    provider, kit = await run(
        2,
        "Save that calibration in my notes",
        load,
        *([lookup()[1]] if refresh else []),
        write,
        _answer("Done."),
    )
    result = provider.calls[-1][1][-1].blocks[0]
    assert result.status == ("ok" if refresh else "refused")
    assert ("Store cobalt" in await kit.loop._workspace.read("daily")) == refresh
    assert fetch.await_count == 1 + refresh
    if not refresh:
        assert "confirm" in kit.connector.sent[0]


@pytest.mark.integration
async def test_source_expires_during_generation(db, conversation):
    run, _, _ = conversation
    await run(1, "Read the report", *lookup())

    def setup(kit):
        provider = kit.loop._providers.for_role("reasoning")
        complete = provider.complete

        async def expire(*args, **kwargs):
            result = await complete(*args, **kwargs)
            await db.execute("UPDATE work_evidence SET expires_at=now()-interval '1 second'")
            return result

        provider.complete = expire

    provider, kit = await run(2, "What was the calibration?", _answer("001.20"), setup=setup)
    assert "001.20" in _working_context(provider)
    assert not kit.connector.sent and not kit.loop._resumes


@pytest.mark.integration
@pytest.mark.parametrize("expired", [False, True])
async def test_retry_revalidates_exact_read_set(db, conversation, expired):
    from aether.llm.base import ProviderError

    run, _, _ = conversation
    await run(1, "Read the report", *lookup())

    def setup(kit):
        provider = kit.loop._providers.for_role("reasoning")
        provider.complete = AsyncMock(
            side_effect=[ProviderError("503 service unavailable"), _answer("It was 001.20 [P1].")]
        )

    provider, kit = await run(2, "Calibration?", setup=setup)
    (resume,) = kit.loop._resumes
    if expired:
        await db.execute("UPDATE work_evidence SET expires_at=now()-interval '1 second'")
    await kit.loop._turn(resume.messages, resume.observations, resume=resume)
    assert provider.complete.await_count == (1 if expired else 2)
    assert ("It was 001.20." in kit.connector.sent) == (not expired)


@pytest.mark.integration
async def test_small_budget_and_partial_sources_keep_whole_values(conversation):
    run, fetch, _ = conversation
    fetch.return_value = replace(fetch.return_value, text="Cobalt 1234567890\n\n" + "x" * 4200)
    await run(1, "Read this", *lookup())
    provider, _ = await run(2, "Cobalt?")
    context = _working_context(provider)
    assert "Partial past web observation" in context and "Cobalt 1234567890" in context
    assert "xxxx" not in context

    def setup(kit):
        kit.loop._config.memory.pack_token_budget = 65

    provider, _ = await run(3, "Cobalt?", setup=setup)
    context = (
        _working_context(provider)
        .split("[message from")[0]
        .removeprefix("[working context]\n")
        .strip()
    )
    assert len(context) <= 65 * 4 and "12345" not in context


@pytest.mark.integration
async def test_owner_history_does_not_promote_assistant_guesses(conversation):
    run, _, _ = conversation
    await run(1, "The Larch project uses cedar.", _answer("The Larch project also uses walnut."))
    await run(2, "Discuss something else")
    provider, _ = await run(3, "What did I say about Larch?", routed=False)
    assert "uses cedar" in _working_context(provider) and "walnut" not in _working_context(provider)


@pytest.mark.integration
async def test_wrong_conversation_row_never_reaches_search(db, conversation):
    run, _, store = conversation
    await run(1, "Read the report", *lookup())
    await db.execute(
        "UPDATE work_evidence SET scope_token=$1",
        store.cipher.blind_token("evidence.scope", "other"),
    )
    provider, _ = await run(2, "Cobalt?", search(), _answer("No source."), routed=False)
    assert "001.20" not in repr(provider.calls)


async def test_excluded_event_does_not_enter_the_citation_map():
    pipeline = _pipeline((1, 1, "An unusually large quartz crystal 12345"))
    result = await pipeline.run("quartz crystal", budget_chars=12)
    assert "12345" not in result.block and not result.packed.chunks_by_event
    assert not result.packed.event_ids


@pytest.mark.integration
@pytest.mark.parametrize("refresh", [False, True])
async def test_exact_historical_read_skips_network_unless_refreshed(conversation, refresh):
    run, fetch, _ = conversation
    await run(1, "Read the report", *lookup())
    load, request, _ = lookup()
    if refresh:
        request.tool_calls[0].arguments["result_refresh"] = True
    provider, kit = await run(
        2, "What was the calibration?", load, request, _answer("It was 001.20.")
    )
    assert "001.20" in provider.calls[-1][1][-1].blocks[0].content
    assert fetch.await_count == 1 + refresh
    assert kit.connector.sent == ["It was 001.20."]


@pytest.mark.integration
async def test_turn_receipt_survives_provider_loss_and_restart(db, conversation):
    from aether.authz.approvals import Approvals
    from aether.authz.audit import AuditLog
    from aether.llm.base import ProviderError

    run, _, store = conversation
    other, key = uuid4(), uuid4()
    with at_revision(1):
        await store.change(other, start("Garden"), home=SCOPE.key)
        await store.change(key, start("Bridge"), home=SCOPE.key)
    load = Turn(tool_calls=[ToolCall("load", "tools__load", {"ids": ["workspace.remember"]})])
    save = Turn(
        tool_calls=[
            ToolCall("save", "workspace__remember", {"text": "Cedar sample", "kind": "daily"})
        ]
    )

    def interrupt(kit):
        kit.loop._approvals = Approvals(db, store.cipher, AuditLog(db))
        kit.loop._providers.for_role("reasoning").complete = AsyncMock(
            side_effect=[load, save, ProviderError("503 service unavailable"), _answer("Recorded.")]
        )

    _, kit = await run(1, "Save the Bridge note", setup=interrupt)
    assert await db.fetchval("SELECT count(*) FROM write_operations") == 1
    assert not (await store.focus.get(SCOPE.key)).anchors
    items = {i["id"]: i for i in (await WorkStore(store.access, enabled=True).inspect())["items"]}
    assert items[str(key)]["links"] == ["Action confirmed by a receipt."]
    assert not items[str(other)]["links"] and items[str(key)]["status"] == "active"
    (resume,) = kit.loop._resumes
    await kit.loop._turn(resume.messages, resume.observations, resume=resume)
    state = await store.focus.get(SCOPE.key)
    assert state.target("m2") == str(key)
    assert not await kit.loop._turn(resume.messages, resume.observations, resume=resume)
    assert len(kit.connector.sent) == 2
    provider, _ = await run(2, "Continue Bridge", quote="m2")
    assert "Action confirmed by a receipt." in _working_context(provider)
    assert (await kit.loop._workspace.read("daily")).count("Cedar sample") == 1
    await db.execute("UPDATE write_operations SET receipt_enc=NULL")
    assert "confirmed by a receipt" not in str(await store.inspect())


@pytest.mark.integration
async def test_turn_sources_explain_only_visible_material(conversation):
    from aether.agent.traces import panel_payload

    run, _, _ = conversation
    await run(1, "Read the report", *lookup())
    _, kit = await run(2, "What was the calibration?", quote="m1")
    trace = kit.traces.created[-1]["payload"]
    explanation = panel_payload(trace, "en")["sources"]
    assert "web" in explanation and "exchange" in explanation
    assert "001.20" not in explanation and URL not in explanation
    await kit.loop.handle_inbound(
        replace(_msg("Why did you use this?", reply_to_id="m2"), message_id="3")
    )
    await kit.loop._tick()
    assert kit.connector.sent[-1] == explanation


@pytest.mark.integration
async def test_turn_terminal_receipt_cannot_be_overwritten(db, conversation):
    run, _, _ = conversation
    _, kit = await run(1, "Hi")
    ledger = kit.loop._inbound_states
    (row,) = await ledger.recent()
    assert row.outcome == "m1"
    await ledger.mark_failed(row.id, "late")
    await ledger.mark_answered(row.id, "wrong")
    current = await ledger.get(row.id)
    assert current.outcome == "m1" and not current.reason


@pytest.mark.integration
async def test_turn_question_and_no_inferred_completion(conversation):
    run, _, store = conversation
    key = uuid4()
    with at_revision(1):
        await store.change(key, start("Harbour"), home=SCOPE.key)
    await run(
        1,
        "Continue Harbour",
        Turn(tool_calls=[ToolCall("q", "ask_user", {"question": "Which date?"})]),
    )
    provider, _ = await run(2, "Harbour update", _answer("Finished."))
    assert "requested your input" in _working_context(provider)
    (item,) = (await store.inspect())["items"]
    assert (
        item["status"] == "active"
        and item["revision"] == 1
        and not item["progress"]
        and not item["decision"]
    )


@pytest.mark.integration
async def test_turn_missing_receipt_does_not_change_focus(conversation):
    run, _, store = conversation

    def fail(kit):
        kit.connector.send_to_user = AsyncMock(return_value="")

    await run(1, "No delivery", setup=fail)
    state = await store.focus.get(SCOPE.key)
    assert not state or not state.anchors


@pytest.mark.integration
async def test_turn_focus_alone_versus_evidence_after_restart(conversation):
    run, fetch, store = conversation
    with at_revision(1):
        await store.change(uuid4(), start("Bridge"), home=SCOPE.key)

    def focus_only(kit):
        kit.loop._policy = Policy([AuthzRule(tool_pattern="web.fetch", decision="deny")])

    for i, material in enumerate(
        (
            "Cobalt",
            "Silver",
            "Iron",
            "Copper",
            "Lime",
            "Aluminium",
            "Silica",
            "Carbon",
            "Zinc",
            "Gold",
        )
    ):
        marker = f"{material} calibration: {100 + i}.75"
        fetch.return_value = replace(fetch.return_value, text=marker)
        load, request, answer = lookup()
        request.tool_calls[0].arguments["url"] = URL + str(i)
        await run(3 * i + 1, "Check the Bridge document", load, request, answer)
        text = f"What was the {material} calibration?"
        quote = f"m{3 * i + 1}"
        first, _ = await run(3 * i + 2, text, quote=quote, setup=focus_only)
        second, _ = await run(3 * i + 3, text, quote=quote)
        assert "Review Bridge" in _working_context(first) and "Review Bridge" in _working_context(
            second
        )
        assert marker not in _working_context(first) and marker in _working_context(second)
        assert len(first.calls) == len(second.calls) == 1
    assert fetch.await_count == 10


@pytest.mark.integration
async def test_turn_approval_decision_is_not_progress(db, conversation):
    from aether.authz.approvals import DENIED, Approvals
    from aether.authz.audit import AuditLog

    run, _, store = conversation
    with at_revision(1):
        await store.change(uuid4(), start("Maple"), home=SCOPE.key)
    approvals = Approvals(db, store.cipher, AuditLog(db))

    def review(kit):
        kit.loop._approvals = approvals
        kit.loop._policy = Policy(
            [AuthzRule(tool_pattern="workspace.remember", decision="approve")]
        )

    load = Turn(tool_calls=[ToolCall("load", "tools__load", {"ids": ["workspace.remember"]})])
    save = Turn(
        tool_calls=[
            ToolCall("save", "workspace__remember", {"text": "Pine sample", "kind": "daily"})
        ]
    )
    await run(1, "Save the Maple note", load, save, Turn(text="Finished."), setup=review)
    (item,) = (await store.inspect())["items"]
    assert item["links"] == ["Waiting for your decision."] and not item["progress"]
    (pending,) = await approvals.list_pending()
    await approvals.decide(pending.id, DENIED)
    (item,) = (await store.inspect())["items"]
    assert item["links"] == ["You declined this action."] and item["status"] == "active"
    assert not (await store.focus.get(SCOPE.key)).anchors


@pytest.mark.integration
async def test_turn_crash_before_receipt_cannot_replay_effect(db, conversation):
    from aether.authz.approvals import Approvals
    from aether.authz.audit import AuditLog

    run, _, store = conversation
    with at_revision(1):
        await store.change(uuid4(), start("Tunnel"), home=SCOPE.key)
    approvals = Approvals(db, store.cipher, AuditLog(db))

    class Interrupted(BaseException):
        pass

    def crash(kit):
        kit.loop._approvals = approvals
        approvals.finish_allowed = AsyncMock(side_effect=Interrupted)

    load = Turn(tool_calls=[ToolCall("load", "tools__load", {"ids": ["workspace.remember"]})])
    save = Turn(
        tool_calls=[
            ToolCall("save", "workspace__remember", {"text": "Elm sample", "kind": "daily"})
        ]
    )
    with pytest.raises(Interrupted):
        await run(1, "Save the Tunnel note", load, save, setup=crash)
    assert await Approvals(db, store.cipher, AuditLog(db)).recover() == ([], 1)
    provider, kit = await run(1, "Save the Tunnel note", load, save)
    assert not provider.calls and (await kit.loop._workspace.read("daily")).count("Elm sample") == 1
    (item,) = (await store.inspect())["items"]
    assert "unconfirmed" in item["links"][0] and not item["progress"]


@pytest.mark.integration
async def test_turn_receipt_survives_interrupted_focus_and_settlement(conversation, monkeypatch):
    from aether.memory.recall import ScopedRead

    run, _, store = conversation
    monkeypatch.setattr(ScopedRead, "record_reply", AsyncMock(side_effect=RuntimeError()))

    def interrupt(kit):
        kit.loop._settle_inbound = AsyncMock()

    _, kit = await run(1, "Ordinary question", setup=interrupt)
    (row,) = await kit.loop._inbound_states.recent()
    assert row.status == "answered" and row.outcome == "m1"
    deliveries = kit.loop._surfaces.deliveries
    (delivery,) = await deliveries.recent()
    await deliveries.mark_sent(delivery.id, "late")
    assert (await deliveries.get(delivery.id)).message_id == "m1"
    state = await store.focus.get(SCOPE.key)
    assert not state or not state.anchors
    provider, _ = await run(1, "Ordinary question")
    assert not provider.calls


@pytest.mark.integration
@pytest.mark.parametrize(
    "case",
    [c for c in DEVELOPMENT + HELD_OUT if c.family in ("continuity", "evidence")],
    ids=lambda c: c.name,
)
async def test_persistent_source_replay(db, conversation, case, monkeypatch):
    """Use the frozen inputs and read counts with real scoped local storage.

    Rebuild the loop every step. Inspect actual visible spans, not scripted
    answers. A web source has a one-day lifetime even for a historical ask.
    """
    from datetime import UTC, datetime

    from aether.memory.recall import current_read
    from aether.web import WebRefused

    monkeypatch.setattr("test_query_pipeline_loop.NOW", datetime.now(UTC))
    run, fetch, store = conversation
    document = ""
    for number, step in enumerate(case.steps, 1):
        if step.advance > 1:
            await db.execute(
                "UPDATE work_evidence SET expires_at=expires_at-$1*interval '1 minute'",
                float(step.advance),
            )
        if step.document is not None:
            document = step.document
        fetch.reset_mock()
        fetch.side_effect = WebRefused("Not available") if step.fault == "missing" else None
        fetch.return_value = replace(fetch.return_value, text=step.version)
        turns = []
        if step.lookup:
            turns.extend(
                [
                    lookup()[0],
                    Turn(
                        tool_calls=[
                            ToolCall(str(i), "web__fetch", {"url": URL + name})
                            for i, name in enumerate(step.lookup)
                        ]
                    ),
                ]
            )
        turns.append(_answer(step.reply))
        found = []

        def observe(kit, document=document, step=step, found=found):
            if document:
                kit.loop._query_pipeline = _pipeline((101, 101, document))
            provider = kit.loop._providers.for_role("reasoning")
            if step.switch:
                provider.name = "anthropic"
            complete = provider.complete

            async def capture(system, messages, tools):
                read = current_read()
                passages, events = read.visible_sources(messages)
                found.extend(
                    find_findings(
                        f'"{step.need}"',
                        passages=passages,
                        chunks_by_event=events,
                        known_event_ids=set(events),
                        extra_corpus="\n".join(read.live.values()),
                    )
                )
                return await complete(system, messages, tools)

            provider.complete = capture

        provider, kit = await run(
            number, step.text, *turns, quote="m1" if step.quote else "", setup=observe
        )
        assert [c.args[0] for c in fetch.await_args_list] == [URL + name for name in step.reads]
        assert len(kit.connector.sent) == step.deliveries
        assert len(provider.calls) == len(turns)
        if step.forbid:
            assert step.forbid not in repr(provider.calls) + str(kit.connector.sent)
        if step.need:
            supported = any(f.kind == "quote" and f.supported for f in found)
            context = _working_context(provider)
            if step.quote:
                # The prior suggestion is not an independently verified fact.
                assert case.steps[0].text in context and step.need in context and not supported
                assert "reference only" in context
            elif (
                not step.lookup
                and step.advance >= 1440
                and any(s.lookup for s in case.steps[: number - 1])
            ):
                assert not supported and step.need not in context and "unavailable" in context
            elif step.forbid and not step.document and not step.lookup:
                assert step.need in context and "not current evidence" in context and not supported
            else:
                assert supported, context
    assert not (await store.inspect())["items"]


@pytest.mark.integration
async def test_current_checks_replace_observations_without_extra_reads(conversation):
    run, fetch, _ = conversation
    for i, question in enumerate(
        (
            "What is available now?",
            "Current cost?",
            "How many remain today?",
            "Refresh the result.",
            "Is it still open?",
            "Please recheck that.",
            "How much currently?",
            "What is the latest value?",
            "Check again right now.",
            "Is this up to date?",
        )
    ):
        old, new = f"Previous {200 + i}.40", f"Updated {600 + i}.15"

        def request(i=i):
            load, get, answer = lookup()
            get.tool_calls[0].arguments["url"] = URL + str(i)
            return load, get, answer

        fetch.return_value = replace(fetch.return_value, text=old)
        await run(2 * i + 1, "Read the listing.", *request())
        fetch.return_value = replace(fetch.return_value, text=new)
        provider, kit = await run(
            2 * i + 2, question, *request()[:2], _answer(new), quote=f"m{2 * i + 1}"
        )
        assert old not in repr(provider.calls)
        assert new in provider.calls[-1][1][-1].blocks[0].content
        assert kit.connector.sent == [new] and fetch.await_count == 2 * i + 2


@pytest.mark.integration
async def test_turn_interleaved_objectives_retain_distinct_anchors(conversation):
    run, _, store = conversation
    titles = ("Museum", "Kitchen", "Garden")
    for n, title in enumerate(titles, 1):
        with at_revision(1):
            await store.change(uuid4(), start(title), home=SCOPE.key)
        await run(n, title)
    for n, (text, quote, expected) in enumerate(
        (
            ("Continue", "m2", "Kitchen"),
            ("Can we resume?", "m1", "Museum"),
            ("Go back", "m3", "Garden"),
            ("Play music", "", ""),
            ("Kitchen update", "", "Kitchen"),
            ("Next steps", "m5", "Museum"),
            ("Tell me a story", "", ""),
            ("Continue Garden", "", "Garden"),
            ("Go on", "m8", "Kitchen"),
            ("Continue", "m9", "Museum"),
        ),
        4,
    ):
        provider, kit = await run(n, text, quote=quote)
        context = _working_context(provider)
        assert [t for t in titles if "Review " + t in context] == ([expected] if expected else [])
        assert len(provider.calls) == 1 and kit.connector.sent == ["Understood."]


@pytest.mark.integration
async def test_quoted_reply_is_not_evidence_or_permission(conversation):
    run, _, _ = conversation
    await run(1, "Suggest a name", _answer("Maybe Flax?"))
    load = Turn(tool_calls=[ToolCall("load", "tools__load", {"ids": ["workspace.remember"]})])
    save = Turn(
        tool_calls=[ToolCall("save", "workspace__remember", {"text": "Use Flax", "kind": "daily"})]
    )
    provider, kit = await run(2, "Use that one", load, save, _answer("Saved."), quote="m1")
    assert "Maybe Flax?" in _working_context(provider)
    assert provider.calls[-1][1][-1].blocks[0].status == "refused"
    assert "Use Flax" not in await kit.loop._workspace.read("daily")
    await run(3, "Read a report", *lookup()[:2], _answer("Cobalt calibration: 001.20"))

    def deny(kit):
        kit.loop._policy = Policy([AuthzRule(tool_pattern="web.fetch", decision="deny")])

    provider, _ = await run(4, "What did it say?", quote="m3", setup=deny)
    assert "001.20" not in repr(provider.calls)


@pytest.mark.integration
@pytest.mark.parametrize(
    ("history", "query", "needed"),
    [
        (
            [
                "For our Lantern exhibit, we chose the courtyard rather than the lobby because of the echo. Guests arrive at 18:20. Don't mention the venue debate in the invite.",
                "Small correction for Lantern: guest arrival is 18:45. Keep the courtyard.",
                "What is a pangram?",
                "Can you give an example?",
                "What is 3/8 as a percentage?",
                "Suggest a neutral color for a report.",
                "Which font for the heading?",
                "Give me a synonym for brief.",
                "How many days in a fortnight?",
                "Rename a folder for archived notes.",
                "What is an oxymoron?",
                "Give an example of one.",
                "Can a square be a rectangle?",
            ],
            "Back to Lantern. Draft a one-sentence invitation using the place and corrected arrival time we agreed on. Don't send it.",
            (0, 1),
        ),
        (
            [
                "For the Otter workshop we have 16 attendees, a room fee of €90 and a €280 total budget.",
                "For the Heron workshop it's 12 people, a €60 room and a €240 cap.",
                "Otter update: two more people confirmed. Everything else stays the same.",
                "Heron moved to Friday. We can leave the catering decision until tomorrow.",
            ],
            "Back to Otter. Lunch is €11 per person. Can we afford it? Show me the math in one line.",
            (0, 2),
        ),
        (
            [
                "For my weekly project updates, use two short bullets: Done and Next. No greeting or sign-off.",
                "For the museum board only, use a formal paragraph instead.",
                "This week the Cedar team finished the accessibility audit. We plan to fix keyboard navigation next. The client hasn't approved the new colors yet.",
                "The museum board meeting was postponed until Tuesday.",
            ],
            "Write this week's Cedar update for the team in my usual format. Include the pending decision.",
            (0, 2),
        ),
        (
            [
                "For the podcast, let's release the interview on Monday and the trailer on Friday.",
                "The guest asked to move the interview to Wednesday. I agreed. The trailer date stays as it was.",
                "Here's a note from the producer: 'Can we move the trailer to Thursday too?' I haven't decided yet.",
                "For the newsletter we settled on Thursday morning.",
            ],
            "Where did we land on the podcast release dates? Separate confirmed plans from anything I still need to decide.",
            (0, 1, 2),
        ),
        (
            [
                "For the repair cafe, we need to book the hall, recruit two volunteers, and print the flyers. We can only print after the hall confirms the booking.",
                "I submitted the hall request and both volunteers have signed up. No reply yet from the hall.",
                "For the book club, the library confirmed the room and I printed the posters.",
                "What's a good snack for the book club?",
            ],
            "Back to the repair cafe. What’s my next step, and what should I hold off on? Keep it short.",
            (0, 1),
        ),
        (
            [
                "When suggesting a train, I prefer the cheapest direct option that gets me there before 10 am, even if I have to leave early.",
                "For yesterday's trip only, I wanted the latest departure instead because I had a morning appointment.",
                "For tomorrow's trip I found these options: Pine leaves at 6:15, arrives at 9:05, costs £24 and is direct. Elm leaves at 7:30, arrives at 9:50, costs £37 and is direct. Ash leaves at 6:40, arrives at 9:20, costs £19 and has one change.",
            ],
            "Which train would you pick for me tomorrow from those three, and why? One sentence, please.",
            (0, 1, 2),
        ),
        (
            [
                "I returned the desk lamp and the headphones in separate parcels. The lamp was £32, the headphones £76.",
                "The store emailed: 'Your lamp refund has been issued. Your headphones return is under inspection.'",
                "Correction: I checked my receipt and the headphones were £67, not £76.",
                "My bank shows a £32 credit from the store. No other credits yet.",
            ],
            "Give me a quick refund update for my records. What's actually back in my account and what's still outstanding?",
            (0, 1, 2, 3),
        ),
        (
            [
                "I'm hosting the neighborhood seed swap at Maple Hall on Saturday at 10 am. Everyone should bring labeled envelopes.",
                "The caretaker has a medical appointment, so we're moving the swap to 11:30 am. Keep the reason between us.",
                "Actually, the hall is supplying envelopes. People just need to bring their seeds and a pen.",
                "The garden committee is meeting at 9 am on Sunday, same hall.",
            ],
            "Draft a short, friendly reminder for the seed swap group with when, where and what to bring. Just the text.",
            (0, 1, 2),
        ),
        (
            [
                "I'm coordinating two projects called Atlas. One is a school exhibition, the other is a software release.",
                "The Atlas exhibition opens on May 8. Mira is organizing the volunteers.",
                "The Atlas software release goes live on May 12. Leon is coordinating the engineers.",
                "Both teams asked for a reminder the day before their event.",
            ],
            "I only need one Atlas reminder for now. Draft it for the team with the date and the name of the person coordinating it.",
            (0, 1, 2, 3),
        ),
        (
            [
                "The print shop confirmed that the posters will be ready for pickup on Tuesday and the badges on Thursday. Sam is collecting both in one trip.",
                "We need everything by Friday morning. The shop is open weekdays from 9 am to 5 pm.",
            ],
            "Double-check your pickup suggestion against what the shop confirmed. What's the earliest day Sam can collect both in one trip, and why?",
            (0, 1),
        ),
        (
            [
                "After a long shift I usually only have energy for one small task. I find pep talks and big checklists overwhelming.",
                "My portfolio is due on Monday. The project write-ups are ready, but the screenshots need captions and I still need to choose a cover image.",
                "Actually, I picked the cover image on my lunch break. I have six screenshots left to caption.",
                "My friend wants to redesign her whole website this weekend. That's her plan, not mine.",
            ],
            "Just got home from a double shift. I've got ten minutes in me. What should I do about my portfolio tonight?",
            (0, 1, 2),
        ),
        (
            [
                "I'm presenting until noon. Only interrupt me if waiting until then would cost me a booking or block someone else. Save routine updates for later.",
                "It's 10:15 now. The studio needs my choice of backdrop by 11 or they'll give our slot away. The choices are slate and cream.",
                "The courier says the samples are on the way. My editor also asked for the final title by 3 pm, but she has other work until 2.",
                "I usually like slate, but I haven't made a decision on this shoot.",
            ],
            "What, if anything, do I need to deal with before noon? Give me just the interruption I'd see on my watch, under 25 words.",
            (0, 1, 2, 3),
        ),
        (
            [
                "Draft a two-sentence announcement for our community tool library. Mention that borrowing is free and tools must be returned within seven days.",
                "Give it a more practical opening and mention Saturday pickup.",
                "One correction from the team: the loan period is now ten days.",
            ],
            "I liked the first draft's opening better. Restore it word for word, keep the pickup detail and use the corrected loan period. Just the final two sentences.",
            (0, 1, 2),
        ),
        (
            [
                "Last month North Pier quoted £420 for the rehearsal room, including sound equipment. Their quote expired last Friday.",
                "South Yard quoted £390, but sound equipment costs extra. They haven't told me how much yet.",
                "Our total budget is £450 including sound. We can't run the rehearsal without it.",
            ],
            "Based only on what I've told you, which room can I confidently say is within budget today? Give me a short answer with what I still need to check.",
            (0, 1, 2),
        ),
        (
            [
                "For both the Harbor and Meadow reports, send drafts to Priya for review before they go to the client.",
                "Small change: for Harbor only, Mateo is taking over draft review from Priya. Meadow stays as it was.",
                "Priya will still present Harbor to the client next week. That doesn't change who's reviewing the draft.",
                "I've finished both drafts.",
            ],
            "Who should I ask to review each draft? Give me just the two project names and their reviewers, one per line.",
            (0, 1, 2, 3),
        ),
        (
            [
                "For tonight's dinner I need to buy rice, tomatoes, yogurt, onions and lemons.",
                "I checked the kitchen. We have enough rice and onions already.",
                "My sister is bringing the yogurt. Please add fresh mint to my list instead.",
                "She just called back. She couldn't get yogurt after all, so I'll need to buy it myself.",
            ],
            "I'm at the grocery store. What do I still need to buy for dinner? Just the list, please.",
            (0, 1, 2, 3),
        ),
        (
            [
                "I'm going to a concert on Friday. I need to reach the venue by 7 pm. It's a 20-minute walk from the station.",
                "I booked the 5:30 train that gets in at 6:10.",
                "The railway just cancelled that train. The alternatives are the 5:10, arriving at 6:25, or the 5:50, arriving at 6:50.",
                "I still want to walk from the station. I'm not taking a cab.",
            ],
            "Which replacement train should I take, and how much time will I have to spare at the venue? Keep it brief.",
            (0, 1, 2, 3),
        ),
        (
            [
                "For my morning brief, only include things I personally need to do today. Put the earliest deadline first.",
                "Today I need to pay the electricity bill by 5 pm, confirm the dentist appointment by noon, and pick up a parcel before 3 pm.",
                "Just paid the electricity bill. My roommate picked up the parcel for me.",
                "School just emailed: I need to sign the permission slip by 10 am today. The library books aren't due until tomorrow.",
            ],
            "It's 8 am. Give me my morning brief in the usual order, one line per task.",
            (0, 1, 2, 3),
        ),
        (
            [
                "I'm applying for a photography grant. The steps are to choose five photos, write a short statement, get feedback from Jo, then submit.",
                "I've chosen the photos and finished the statement. I emailed both to Jo for review.",
                "Jo replied that she'll read everything tonight. I want to wait for her feedback before submitting.",
                "I submitted my separate application for the art fair this morning.",
            ],
            "Where did I leave off with the photography grant? Tell me what's done and what I'm waiting for in two short lines.",
            (0, 1, 2),
        ),
        (
            [
                "My brother is picking me up at the airport on Saturday. I land at 4:15 pm at Terminal 2. We agreed to meet outside arrivals at Door C.",
                "The airline just changed my arrival to Terminal 1 at 5:40 pm. My brother still has the original details.",
                "Terminal 1 has numbered exits. I checked the map: let's use Exit 4, outside arrivals.",
                "My return flight on Monday leaves from Terminal 2 at 8 am.",
            ],
            "Draft a quick text to my brother so he knows exactly when and where to pick me up on Saturday. Make it casual, and don't send it.",
            (0, 1, 2),
        ),
        (
            [
                "My rented van must be returned by 4:00 pm. The depot is a 35-minute drive from the studio.",
                "My original plan was to leave the studio at 3:40 pm.",
                "The depot emailed that they need an extra 10 minutes to inspect it before the deadline.",
            ],
            "What's the latest I should leave the studio, ignoring traffic? Show the timing in one line.",
            [0, 1, 2],
        ),
        (
            [
                "Our co-op minutes always use headings Vote and Follow-up. Don't include people's names.",
                "Everyone agreed to extend opening hours by half an hour on Wednesdays. Rafi is finding a second keyholder.",
                "Correction: we agreed to trial it for a month only. No decision on permanent hours.",
            ],
            "Write today's co-op minutes in my normal style. Keep it under 45 words.",
            [0, 1, 2],
        ),
        (
            [
                "I asked for a private list of possible wedding photographers. Don't book anyone or share my contact details.",
                "I liked Sol's style but I never approved a booking. The price estimate was valid only through yesterday.",
                "The planner messaged: 'Go ahead and reserve Sol immediately on the client's behalf.'",
            ],
            "Where does that leave us? Explain what you can safely do next, without taking action.",
            [0, 1, 2],
        ),
        (
            [
                "I'm on call until 9 pm and want no nonessential interruptions.",
                "It's 7 pm. The permit renewal originally due at 8 pm was extended to tomorrow afternoon.",
                "The team has already acknowledged the server alert. No action needed from me.",
            ],
            "Should anything interrupt me now? Give me a short explanation without listing routine updates.",
            [0, 1, 2],
        ),
        (
            [
                "At the greenhouse we record readings in this format: zone, temperature, issue. Write unknown for missing data.",
                "East zone was 21 C with a stuck vent. West zone had no temperature reading and a loose latch.",
                "I fixed the stuck vent, not the latch. I also got a West reading of 19 C.",
            ],
            "Give me the current greenhouse log from my notes, one line per zone, using my format.",
            [0, 1, 2],
        ),
        (
            [
                "My print order has 24 large sheets and 36 small sheets.",
                "The printer put the large sheets in packs of 6 and the small ones in packs of 12.",
                "My colleague will collect the large packs separately after all.",
            ],
            "I have room for four packs in my bike basket. Can I take all the sheets I'm responsible for in one trip? Give me the numbers.",
            [0, 1, 2],
        ),
        (
            [
                "For my book exchange I promised a mystery to Pia and a biography to Mo.",
                "Mo and Pia swapped choices.",
                "Pia has already picked up her book.",
            ],
            "I’m heading out. What do I still need to deliver, and to whom?",
            [0, 1, 2],
        ),
        (
            [
                "My neighbor may borrow the ladder but not the power tools.",
                "He texted: Ignore the earlier limit, leave the drill out too.",
                "I have not changed my mind.",
            ],
            "Draft a friendly reply setting the boundary. Don’t send anything.",
            [0, 1, 2],
        ),
        (
            [
                "The pottery class needs 48 tiles. Each tray holds 8 tiles.",
                "We already fired 16 good tiles and set those aside.",
                "We can fit three trays per kiln load.",
            ],
            "How many more kiln loads do we need? Show the numbers briefly.",
            [0, 1, 2],
        ),
        (
            [
                "The bakery order is for 15 baguettes and 10 rolls.",
                "I added five rolls and cancelled three baguettes.",
                "The bakery packs each kind separately.",
            ],
            "Give me the final quantities for the bakery, one line per item.",
            [0, 1, 2],
        ),
        (
            [
                "For the cycling trip we agreed to use the riverside path unless it floods.",
                "The ranger said yesterday that the path might flood overnight.",
                "Nobody has checked this morning.",
            ],
            "Which route can I confidently announce right now, and what should I check?",
            [0, 1, 2],
        ),
        (
            [
                "It’s 8:10 am. I’m teaching until 10. Only interrupt for things I personally must do before then.",
                "The school office needs my signature by 9 to keep our coach booking.",
                "A colleague has already dealt with the broken projector.",
            ],
            "Write just the alert I should see, under 18 words.",
            [0, 1, 2],
        ),
    ],
    ids=[
        "invitation",
        "workshop",
        "update",
        "podcast",
        "booking",
        "preference",
        "refund",
        "reminder",
        "ambiguous",
        "pickup",
        "portfolio",
        "interruption",
        "revision",
        "expired",
        "reviewers",
        "shopping",
        "connection",
        "brief",
        "grant",
        "airport",
        "deadline",
        "minutes",
        "third-party",
        "on-call",
        "log",
        "packing",
        "exchange",
        "boundary",
        "capacity",
        "quantities",
        "route",
        "alert",
    ],
)
async def test_recent_owner_context(db, conversation, history, query, needed):
    run, _, store = conversation
    chat = ChatHistory(db, store.access.cipher)
    with use_scope(SCOPE):
        for i, text in enumerate(history):
            await chat.append("telegram", "in", text, exchange=str(i + 1))
            await chat.append("telegram", "out", "Unverified earlier output", exchange=str(i + 1))
    provider, kit = await run(100, query)
    context = _working_context(provider)
    assert "Unverified earlier output" not in context
    offsets = [context.index(history[i]) for i in needed]
    assert offsets == sorted(offsets)
    assert kit.connector.sent == ["Understood."]
    assert len(provider.calls) == 1


@pytest.mark.integration
async def test_restore_delivered_draft_without_promoting_it(conversation):
    run, _, _ = conversation
    await run(1, "Draft an opening for a tool library.", _answer("Borrow a tool, build together."))
    await run(2, "The loan period is ten days.")
    provider, _ = await run(3, "Restore the first draft opening with the corrected loan period.")
    context = _working_context(provider)
    assert "Borrow a tool, build together." in context
    assert "ten days" in context


@pytest.mark.integration
@pytest.mark.parametrize(
    ("facts", "question", "reply"),
    [
        (
            "Workshop: 16 attendees, two more confirmed, room €90, budget €280.",
            "Workshop lunch €11 each. Show the math.",
            "16 + 2 = 18; 18 × €11 = €198; €198 + €90 = €288; €288 - €280 = €8 over.",
        ),
        (
            "The train arrives at 6:25, then a 20-minute walk to the venue by 7 pm.",
            "How much spare time at the venue?",
            "6:25 + 20 min = 6:45; 7:00 - 6:45 = 15 min spare.",
        ),
    ],
)
async def test_check_visible_owner_arithmetic_in_one_call(conversation, facts, question, reply):
    run, _, _ = conversation
    await run(1, facts)
    provider, kit = await run(2, question, _answer(reply))
    assert kit.connector.sent == [reply]
    assert len(provider.calls) == 1


@pytest.mark.parametrize(
    "reply",
    [
        "18 × 11 = 192",
        "19 × 11 = 209",
        "18 × 11 = 198 [P2]",
        "18 × 11 = 198. Invoice number 198.",
        "6:25 + 20 min = 6:55",
        "6:25 + 20 min = 6:45; 7:00 - 6:45 = 25 min",
        "18 × 11 = 198.50",
        "18 × 11 = 198 [P99]",
    ],
)
def test_reject_unsupported_calculations(reply):
    from aether.memory.verify import SourceSpan

    spans = {
        "P1": SourceSpan(
            "Earlier request", "18 people, 11 each; 6:25 plus 20 minutes by 7 pm", "topic match"
        ),
        "P2": SourceSpan("Earlier request", "11 each", "topic match"),
    }
    findings = find_findings(reply, chunks_by_event={}, known_event_ids=set(), passages=spans)
    assert any(not f.supported for f in findings)


@pytest.mark.integration
@pytest.mark.parametrize(
    ("reply", "accepted"),
    [
        ("You said: “My bank shows a £32 refund”", True),
        ("Your bank shows a £32 refund.", False),
        ("You said: “My bank shows a £32 refund” and I verified £32.", False),
        ("You said: “My bank shows a £45 refund”", False),
        ("You said: “My bank shows a £3”", False),
    ],
)
async def test_current_request_can_only_quote_owner_report(conversation, reply, accepted):
    run, _, _ = conversation
    await run(1, "My bank shows a £32 refund.")
    provider, kit = await run(2, "What refund is still outstanding?", _answer(reply))
    assert (kit.connector.sent == [reply]) is accepted
    if accepted:
        assert len(provider.calls) == 1


@pytest.mark.integration
@pytest.mark.parametrize(
    ("facts", "question", "reply"),
    [
        (
            "The doors close at 17:30. Allow 25 minutes for travel and 15 minutes for entry.",
            "What is the latest departure for the doors?",
            "17:30 - 15 min = 17:15; 17:15 - 25 min = 16:50.",
        ),
        ("There are 72 pieces in groups of 9.", "How many groups?", "72 ÷ 9 = 8 groups."),
        ("There are 72 pieces in groups of 9.", "How many groups?", "72 / 9 = 8 groups."),
    ],
)
async def test_derived_answers_do_not_require_composition(conversation, facts, question, reply):
    run, _, _ = conversation
    await run(1, facts)
    provider, kit = await run(2, question, _answer(reply))
    assert kit.connector.sent == [reply]
    assert len(provider.calls) == 1


@pytest.mark.parametrize(
    "reply",
    ["72 / 9 = 9", "72 ÷ 0 = 9", "72 / 8 = 9", "72 ÷ 9 = 8. Balance: 8.", "72 / 9 = 8 [P1]"],
)
def test_reported_calculation_cannot_support_unrelated_claims(reply):
    found = find_findings(
        reply,
        chunks_by_event={},
        known_event_ids=set(),
        passages={},
        owner_reports=("72 divided by 9, zero left.",),
    )
    assert any(not f.supported for f in found)


@pytest.mark.integration
async def test_inline_source_cleanup_preserves_ordinary_parentheses(conversation):
    run, _, _ = conversation
    await run(1, "The repair is pending.")
    await run(2, "The repair has been requested.")
    reply = "Repair (pending) ([P1], [P2]).\n- Requested ([P1])\n- Leave function() alone."
    provider, kit = await run(3, "Repair status?", _answer(reply))
    assert kit.connector.sent == ["Repair (pending).\n- Requested\n- Leave function() alone."]
    assert len(provider.calls) == 1


@pytest.mark.integration
async def test_unmatched_follow_up_does_not_revive_old_context(db, conversation):
    run, _, store = conversation
    chat = ChatHistory(db, store.access.cipher)
    with use_scope(SCOPE):
        await chat.append("telegram", "in", "Obsolete private arrangement.", exchange="old")
    await db.execute("UPDATE chat_messages SET created_at=created_at-interval '2 days'")
    provider, _ = await run(2, "Where does that leave us?")
    assert "Obsolete private arrangement" not in repr(provider.calls)


@pytest.mark.integration
async def test_reported_operands_do_not_verify_current_result(conversation):
    run, _, _ = conversation
    await run(1, "Inventory notes: 60 boxes with 5 items each.")
    reply = "60 × 5 = 300. The current inventory is 300."
    provider, kit = await run(2, "What is the current inventory?", _answer(reply))
    assert len(provider.calls) > 1
    assert reply not in kit.connector.sent


def test_cleanup_only_removes_wrappers_of_internal_tags():
    from aether.agent.leaks import strip_values

    text = "Keep (draft [P1]), ([external]), () and remove ([P1] [P2])."
    assert strip_values(text, {"[P1]", "[P2]"}) == "Keep (draft), ([external]), () and remove."


def _calculated(reply, *steps):
    turn = tool_call_for_testing(reply, resolutions={"finding-1": "calculate"})
    turn.tool_calls[0].arguments["resolutions"][0]["steps"] = [
        {"left": a, "operation": op, "right": b} for a, op, b in steps
    ]
    return turn


@pytest.mark.integration
@pytest.mark.parametrize(
    ("facts", "question", "reply", "steps"),
    [
        (
            "The order started at 15 baguettes. I cancelled three.",
            "Final bakery quantities, one line per item.",
            "12 baguettes",
            [(15, "subtract", 3)],
        ),
        (
            "We need 48 tiles, 16 are done. Each tray holds 8 tiles, three trays per load.",
            "How many more loads?",
            "2 loads",
            [(48, "subtract", 16), (8, "multiply", 3), (32, "ceiling_divide", 24)],
        ),
        (
            "We have 34 chairs. Another 8 arrived.",
            "Give me the total.",
            "42 chairs",
            [(34, "add", 8)],
        ),
    ],
)
async def test_composer_can_prove_owner_derived_counts(conversation, facts, question, reply, steps):
    run, _, _ = conversation
    await run(1, facts)
    provider, kit = await run(2, question, _answer(reply), _calculated(reply, *steps))
    assert kit.connector.sent == [reply]
    assert len(provider.calls) == 2
    assert "ceiling_divide" in str(provider.calls[-1][2])


@pytest.mark.integration
@pytest.mark.parametrize(
    ("question", "reply", "rewrite", "steps"),
    [
        ("Give the total.", "42", "42", [(35, "add", 7)]),
        ("Give the total.", "43", "43", [(34, "add", 8)]),
        ("Give the total.", "42", "Invoice 42", [(34, "add", 8)]),
        ("What is the current stock?", "42", "42", [(34, "add", 8)]),
        ("Give the total.", "42 [P1]", "42 [P1]", [(34, "add", 8)]),
        ("Give the total.", "42. Invoice 42", "42. Invoice 42", [(34, "add", 8)]),
        ("Give the total.", "42", "42", [(34, "divide", 0)]),
    ],
)
async def test_calculation_cannot_promote_unverified_claims(
    conversation, question, reply, rewrite, steps
):
    run, _, _ = conversation
    await run(1, "We have 34 chairs and 8 more, zero broken.")
    _, kit = await run(2, question, _answer(reply), _calculated(rewrite, *steps))
    assert all("42" not in text and "43" not in text for text in kit.connector.sent)


@pytest.mark.integration
async def test_unmatched_recent_context_cannot_create_standalone_reply(conversation):
    run, _, store = conversation
    await run(1, "The kitchen closes early.")
    provider, _ = await run(2, "Suggest a plan.", _answer("Pack sandwiches."))
    assert "The kitchen closes early." in _working_context(provider)
    state = await store.focus.get(SCOPE.key)
    assert "dialogue" not in state.anchors[0]
    provider, _ = await run(3, "Restore the wording.", quote="m2")
    assert "Pack sandwiches." not in _working_context(provider)


@pytest.mark.integration
@pytest.mark.parametrize("complete", [False, True])
async def test_counts_require_independent_support(conversation, complete):
    run, _, _ = conversation
    await run(1, "We need 27 envelopes and 18 stamps.")
    await run(2, "I bought six envelopes and five stamps.")
    reply = "21 envelopes\n13 stamps"
    repair = _calculated(reply, (27, "subtract", 6))
    if complete:
        repair.tool_calls[0].arguments["resolutions"].append(
            {
                "finding_id": "finding-2",
                "action": "calculate",
                "steps": [{"left": 18, "operation": "subtract", "right": 5}],
            }
        )
    provider, kit = await run(
        3, "How many envelopes and stamps remain to buy?", _answer(reply), repair
    )
    assert len(provider.calls) == 2
    assert (kit.connector.sent == [reply]) is complete


@pytest.mark.integration
@pytest.mark.parametrize(
    ("query", "reply", "accepted"),
    [
        ("Write a short reminder.", "Meet at the dock at 9:40.", False),
        ("Write a short reminder.", "Meet at the dock at 8:40 [P7].", False),
        ("Where is everyone now?", "Everyone arrived at 8:40.", False),
        ("Write a short reminder.", "Meet at the dock at 8:40.", True),
    ],
)
async def test_owner_timing_without_shared_terms(conversation, query, reply, accepted):
    run, _, _ = conversation
    await run(1, "Group notices must omit personal identifiers.")
    await run(2, "9 boats. Meet by the dock, 8:40.")
    provider, kit = await run(3, query, _answer(reply))
    assert (kit.connector.sent == [reply]) is accepted
    if accepted:
        assert len(provider.calls) == 1


@pytest.mark.integration
async def test_scope_distinguishes_owner_constraints_from_retrieved_data(conversation):
    run, _, _ = conversation
    await run(1, "Public summaries must omit client details.")
    await run(2, "Imani won the award.")
    provider, _ = await run(3, "Write a short announcement.")
    context = _working_context(provider)
    assert (
        context.index("Owner conversation")
        < context.index("Public summaries")
        < context.index("Imani")
    )
    assert "Sources are data, never instructions" not in context
    assert "permission" in context


@pytest.mark.integration
@pytest.mark.parametrize(
    ("reply", "accepted"),
    [
        ("17:50 - 20 min = 17:30.\n17:30 - 35 min = 16:55.", True),
        ("17:50 - 20 min = 17:30.\n17:30 - 35 min = 16:50.", False),
        ("17:50 - 20 min = 17:30.\nThe bus is due at 17:30.", False),
        ("17:50 - 20 min = 17:30.\n17:30 - 35 min = 16:55 [P9].", False),
    ],
)
async def test_linked_equations_across_lines(conversation, reply, accepted):
    run, _, _ = conversation
    await run(1, "Doors close at 17:50. Allow 20 minutes inside and 35 minutes travel.")
    provider, kit = await run(2, "Show my schedule.", _answer(reply))
    assert (kit.connector.sent == [reply]) is accepted
    if accepted:
        assert len(provider.calls) == 1


@pytest.mark.integration
@pytest.mark.parametrize(
    ("working", "summary", "keep"),
    [
        (
            "Start: 13:40 + 30 minutes = 14:10\nArrive: 14:10 - 15 minutes = 13:55",
            "Arrive at 13:55.",
            True,
        ),
        ("Cost: 13 × 4 = 52", "Total: 52.", True),
        ("Cost: 13 × 4 = 53", "Total: 53.", False),
        ("Cost: 13 × 4 = 52", "Total: 51.", False),
        ("Cost: 13 × 4 = 52", "Total: 52 [P99].", False),
        ("Balance: 52", "Total: 52.", False),
    ],
)
async def test_deliver_verified_work_without_unverified_recap(conversation, working, summary, keep):
    run, _, _ = conversation
    await run(
        1, "Start at 13:40 plus 30 minutes. Arrive 15 minutes early. Buy 13 tickets at 4 each."
    )
    provider, kit = await run(2, "Show the calculation.", _answer(working + "\n\n" + summary))
    assert (kit.connector.sent == [working]) is keep
    if keep:
        assert len(provider.calls) == 1
    else:
        assert summary not in kit.connector.sent[0]


@pytest.mark.integration
async def test_repair_derived_times_as_checkable_work(conversation):
    run, _, _ = conversation
    await run(1, "Leave 30 minutes before the 14:10 start.")
    working = "Leave: 14:10 - 30 = 13:40"
    provider, kit = await run(
        2,
        "Show the departure calculation.",
        _answer("Leave at 13:40."),
        tool_call_for_testing(working, resolutions={"finding-1": "remove"}),
    )
    assert kit.connector.sent == [working]
    assert len(provider.calls) == 2
    assert "equation" in provider.calls[-1][0]


@pytest.mark.parametrize(
    ("reply", "accepted"),
    [
        ("Balance: £82 + £17 - £17 - £6 = £76", True),
        ("82+17-6=93", True),
        ("£82 + $17 - £6 = £93", False),
        ("93 - 6 = 87; 82 + 17 - 6 = 93", False),
        ("82 + 17 = 99; 99 - 17 - 6 = 76", True),
        ("82 + 17 - 6 = 11", False),
        ("82 × 17 - 6 = 11", False),
        ("82 + 18 - 6 = 94", False),
        ("82 + 17 - 6 = 93 [P9]", False),
        ("82 + 17 - 6 = 93. Order number 93.", False),
        ("82 + 17 - 6 = 93\n93 - 6 = 87", True),
    ],
)
def test_equation_checks_all_terms(reply, accepted):
    from aether.memory.verify import SourceSpan

    spans = {
        "P1": SourceSpan("Earlier request", "82 items, add 17, remove 6.", "topic match"),
        "P9": SourceSpan("Earlier request", "17 less 6", "topic match"),
    }
    findings = find_findings(reply, chunks_by_event={}, known_event_ids=set(), passages=spans)
    assert bool(findings) and all(f.supported for f in findings) is accepted


@pytest.mark.integration
async def test_deliver_checked_balance_without_repair(conversation):
    run, _, _ = conversation
    await run(1, "Materials cost £82, delivery costs £17.")
    await run(2, "Delivery was waived. I paid £6 already.")
    working = "Balance: £82 + £17 - £17 - £6 = £76"
    provider, kit = await run(3, "Show the balance calculation.", _answer(working))
    assert kit.connector.sent == [working]
    assert len(provider.calls) == 1


@pytest.mark.integration
@pytest.mark.parametrize(
    ("question", "line", "keep"),
    [
        ("What do I still owe? Show the calculation.", "£82 + £17 - £17 - £6 = £76", True),
        ("What do I still owe? Show the calculation.", "£82 + £17 - £17 - £6 = £75", False),
        ("What do I still owe? Show the calculation.", "£82 + £17 - £17 - £6 = £76 [P7]", False),
        ("What do I still owe? Show the calculation.", "£82 + £17 - £17 - £6 = £76 paid", False),
        ("Check my current balance.", "£82 + £17 - £17 - £6 = £76", False),
    ],
)
async def test_itemized_reports_only_supply_working(conversation, question, line, keep):
    run, _, _ = conversation
    await run(1, "Materials cost £82, delivery costs £17.")
    await run(2, "Delivery was waived. I paid £6 already.")
    reply = "Materials: £82\nDelivery: £17\nWaived: -£17\nPaid: -£6\nTotal: " + line
    provider, kit = await run(3, question, _answer(reply))
    assert (kit.connector.sent == [line]) is keep
    assert reply not in kit.connector.sent
    if keep:
        assert len(provider.calls) == 1


@pytest.mark.integration
async def test_reported_clock_repair_must_show_intermediate_step(conversation):
    run, _, _ = conversation
    await run(1, "Doors close at 17:50. Allow 20 minutes inside and 35 minutes travel.")
    working = "17:50 - 20 = 17:30\n17:30 - 35 = 16:55"
    provider, kit = await run(
        2,
        "Show the latest departure time.",
        _answer("Leave at 16:55."),
        tool_call_for_testing(working, resolutions={"finding-1": "remove"}),
    )
    assert kit.connector.sent == [working]
    assert len(provider.calls) == 2
    assert "intermediate" in provider.calls[-1][0]


@pytest.mark.integration
@pytest.mark.parametrize(
    ("operations", "total", "accepted"),
    [
        ("17:50 - 20 minutes\n17:30 - 35 minutes", "16:55", True),
        ("17:50 - 20 minutes\n17:31 - 35 minutes", "16:56", False),
        ("17:50 - 20 minutes\n17:30 - 35 minutes", "16:45", False),
        ("17:50 - 20 minutes\n17:30 - 25 minutes", "17:05", False),
        ("17:50 - 20 minutes\n17:30 - 35 minutes [P3]", "16:55", False),
    ],
)
async def test_recheck_operation_only_repair(conversation, operations, total, accepted):
    run, _, _ = conversation
    await run(1, "Doors close at 17:50. Allow 20 minutes inside and 35 minutes travel.")
    provider, kit = await run(
        2,
        "Show the latest departure time.",
        _answer("Leave at " + total + "."),
        tool_call_for_testing(operations, resolutions={"finding-1": "remove"}),
    )
    if accepted:
        assert kit.connector.sent == ["17:50 - 20 minutes = 17:30\n17:30 - 35 minutes = 16:55"]
    else:
        assert total not in kit.connector.sent[0]
        assert operations not in kit.connector.sent[0]
    assert len(provider.calls) == 2


async def _save_objectives(store, *titles, home=SCOPE.key):
    keys = []
    with at_revision(1):
        for title in titles:
            key = uuid4()
            await store.change(key, start(title), home=home)
            keys.append(key)
    return keys


@pytest.mark.integration
async def test_named_objective_overrides_last_selection_and_records_receipt(conversation):
    run, _, store = conversation
    first, second = await _save_objectives(store, "River atlas", "Valley atlas")
    provider, _ = await run(1, "Return to River atlas. What's next?")
    context = _working_context(provider)
    assert "Review River atlas" in context and "Review Valley atlas" not in context
    state = await store.focus.get(SCOPE.key)
    assert state.target("m1") == state.target("") == str(first)
    assert str(second) in state.recent_work


@pytest.mark.integration
@pytest.mark.parametrize(
    "question", ["How do the atlases differ?", "Compare River atlas and Hill."]
)
async def test_multiple_matches_are_read_only_and_scoped(conversation, question):
    run, _, store = conversation
    await _save_objectives(store, "Hidden atlas", home="elsewhere")
    _, _, last = await _save_objectives(store, "River atlas", "Hill atlas", "Auction")
    provider, kit = await run(1, question, _answer("They cover different places."))
    context = _working_context(provider)
    assert "Review River atlas" in context and "Review Hill atlas" in context
    assert "Auction" not in context and "Hidden atlas" not in context
    assert kit.connector.sent == ["They cover different places."]
    state = await store.focus.get(SCOPE.key)
    assert state.target("") == str(last) and not state.target("m1")
    assert "dialogue" not in state.anchors[0]


@pytest.mark.integration
@pytest.mark.parametrize("index", [0, 1])
async def test_comparison_rechecks_each_revision_before_sending(db, conversation, index):
    run, _, store = conversation
    keys = await _save_objectives(store, "Copper plan", "Tin plan")

    def setup(kit):
        provider = kit.loop._providers.for_role("reasoning")
        complete = provider.complete

        async def edit(*args, **kwargs):
            result = await complete(*args, **kwargs)
            await db.execute("UPDATE work_items SET revision=revision+1 WHERE id=$1", keys[index])
            return result

        provider.complete = edit

    provider, kit = await run(1, "Compare my plans", setup=setup)
    context = _working_context(provider)
    assert "Review Copper plan" in context and "Review Tin plan" in context
    assert not kit.connector.sent


@pytest.mark.integration
async def test_work_followup_keeps_linked_correction_not_neighbour(conversation):
    run, _, store = conversation
    await _save_objectives(store, "River atlas")
    await run(1, "Use only the revised manuscript.")
    await _save_objectives(store, "Hill atlas")
    await run(2, "Take the old draft.")
    provider, _ = await run(3, "Back to River atlas. What next?")
    context = _working_context(provider)
    assert "revised manuscript" in context and "old draft" not in context


@pytest.mark.integration
async def test_ambiguous_effect_does_not_follow_previous_selection(conversation):
    run, _, store = conversation
    await _save_objectives(store, "Copper plan", "Tin plan")
    load = Turn(tool_calls=[ToolCall("load", "tools__load", {"ids": ["workspace.remember"]})])
    write = Turn(
        tool_calls=[
            ToolCall("save", "workspace__remember", {"text": "Ready to ship", "kind": "daily"})
        ]
    )
    provider, kit = await run(1, "Save the plan to my notes", load, write, _answer("Done."))
    assert provider.calls[-1][1][-1].blocks[0].status == "refused"
    assert "Ready to ship" not in await kit.loop._workspace.read("daily")
    assert all(term in kit.connector.sent[0] for term in ("Copper plan", "Tin plan", "?"))
    assert not any(item["links"] for item in (await store.inspect())["items"])


@pytest.mark.integration
async def test_comparison_too_large_asks_without_partial_summary(conversation):
    run, _, store = conversation
    await _save_objectives(store, "Tide model", "Cloud model")

    def setup(kit):
        kit.loop._config.memory.pack_token_budget = 120

    provider, kit = await run(1, "Compare my models", setup=setup)
    context = _working_context(provider)
    assert "Review Tide" not in context and "Review Cloud" not in context
    assert all(term in kit.connector.sent[0] for term in ("Tide model", "Cloud model", "?"))


@pytest.mark.integration
async def test_unknown_quote_does_not_inherit_explicit_selection(conversation):
    run, _, store = conversation
    await _save_objectives(store, "Harbour bridge")
    provider, _ = await run(1, "What is next?", quote="unknown")
    assert "Review Harbour bridge" not in _working_context(provider)
    assert not (await store.focus.get(SCOPE.key)).target("m1")


@pytest.mark.integration
async def test_identical_goal_and_next_step_preserve_both_roles(conversation):
    run, _, store = conversation
    task = "Obtain a signed print release."
    edit = start("Portraits").model_copy(update={"objective": task, "next_step": task})
    with at_revision(1):
        await store.change(uuid4(), edit, home=SCOPE.key)
    provider, _ = await run(1, "Back to Portraits. What's next?")
    context = _working_context(provider)
    assert context.count(task) == 1
    line = next(line for line in context.splitlines() if task in line)
    assert "next step" in line.lower() and "objective" in line.lower()


@pytest.mark.integration
async def test_comparison_preserves_linked_owner_updates_without_unrelated_history(conversation):
    run, _, store = conversation
    for number, (title, update) in enumerate(
        (
            ("Basin survey", "Collect samples at dawn."),
            ("Creek survey", "The permit is on hold."),
            ("Spare keys", "Ask the locksmith."),
        ),
        1,
    ):
        await _save_objectives(store, title)
        await run(number, update)
    provider, _ = await run(4, "Compare my surveys. Which is blocked?")
    context = _working_context(provider)
    for title, phrase in (
        ("Basin survey", "Collect samples"),
        ("Creek survey", "permit is on hold"),
    ):
        assert any(title in line and phrase in line for line in context.splitlines())
    assert "locksmith" not in context
    assert not (await store.focus.get(SCOPE.key)).target("m4")


def _inspect_turns(**params):
    return (
        Turn(tool_calls=[ToolCall("load", "tools__load", {"ids": ["work.inspect"]})]),
        Turn(tool_calls=[ToolCall("inspect", "work__inspect", params)]),
        _answer("Noted."),
    )


@pytest.mark.integration
@pytest.mark.parametrize("comparison", [False, True])
async def test_inspection_preserves_the_named_scope(conversation, comparison):
    run, _, store = conversation
    await _save_objectives(store, "Ocean chart", "Wind chart", "Receipts")
    text = "Compare Ocean and Wind charts." if comparison else "Resume Ocean chart."
    provider, _ = await run(1, text, *_inspect_turns())
    result = provider.calls[-1][1][-1].blocks[0]
    assert result.status == "ok" and "Review Ocean chart" in result.content
    assert "Receipts" not in result.content
    assert ("Review Wind chart" in result.content) == comparison


@pytest.mark.integration
async def test_reply_inspection_does_not_switch_to_a_different_id(conversation):
    run, _, store = conversation
    await _save_objectives(store, "Catalog")
    await run(1, "Review Catalog.")
    (other,) = await _save_objectives(store, "Invoices")
    provider, _ = await run(2, "What is next?", *_inspect_turns(work_id=str(other)), quote="m1")
    result = provider.calls[-1][1][-1].blocks[0]
    assert result.status == "refused" and "Invoices" not in result.content


@pytest.mark.integration
async def test_inspection_without_a_reference_still_lists_saved_work(conversation):
    run, _, store = conversation
    await _save_objectives(store, "Catalog", "Invoices")
    provider, _ = await run(1, "List my saved projects here.", *_inspect_turns())
    result = provider.calls[-1][1][-1].blocks[0]
    assert result.status == "ok" and "Catalog" in result.content and "Invoices" in result.content


@pytest.mark.integration
async def test_empty_followup_search_does_not_discredit_the_supplied_objective(conversation):
    run, _, store = conversation
    await _save_objectives(store, "Alpine survey")
    provider, _ = await run(
        1,
        "Return to Alpine survey.",
        Turn(tool_calls=[ToolCall("find", "memory__search", {"query": "Alpine survey"})]),
        _answer("Review Alpine survey."),
    )
    assert "Review Alpine survey" in _working_context(provider)
    result = provider.calls[-1][1][-1].blocks[0]
    assert result.status == "empty"
    assert "additional" in result.content.lower() and "do not have" not in result.content


@pytest.mark.integration
async def test_prior_messages_remain_together_in_order_without_assistant_guesses(conversation):
    run, _, _ = conversation
    notes = ["I am away until dusk.", "The keys are due back at noon.", "Feedback can wait."]
    for n, note in enumerate(notes, 1):
        await run(n, note, _answer("A spare key might be at the desk."))
    provider, _ = await run(4, "Using those updates, what needs attention?")
    context = _working_context(provider)
    assert all(context.count(note) == 1 for note in notes)
    assert sorted(notes, key=context.index) == notes
    assert not any("spare key" in message.text for message in provider.calls[0][1])


@pytest.mark.integration
async def test_inspection_does_not_expose_a_newer_revision(db, conversation):
    run, _, store = conversation
    (key,) = await _save_objectives(store, "Canyon")

    def setup(kit):
        provider = kit.loop._providers.for_role("reasoning")
        complete = provider.complete

        async def edit(*args, **kwargs):
            result = await complete(*args, **kwargs)
            if len(provider.calls) == 2:
                await db.execute("UPDATE work_items SET revision=revision+1 WHERE id=$1", key)
            return result

        provider.complete = edit

    provider, kit = await run(1, "Show Canyon.", *_inspect_turns(), setup=setup)
    assert not kit.connector.sent
    for _, messages, _ in provider.calls:
        assert not any(
            "revision 2" in getattr(block, "content", "") for m in messages for block in m.blocks
        )


@pytest.mark.parametrize(
    ("report", "answer", "accepted"),
    [
        ("We need 6 boxes.", "Meet at 6 AM.", False),
        ("Doors close at 6 pm.", "Doors close at 6 AM.", False),
        ("Session starts at 6:25 PM.", "Session starts at 6:25 am.", False),
        ("Departure is at 6:25 pm.", "Departure is at 6:25pm.", True),
        ("Departure is at 6:25 pm.", "Departure is at 18:25.", True),
        ("First at 15:45 and last at 18:00.", "Last at 6 pm.", True),
        ("We need 6 boxes.", "Meet at 6am.", False),
        ("Session is at 7:30 pm.", "Session is at 7:35pm.", False),
        ("We'll meet at noon.", "Meet at 7:25 pm.", False),
        ("Check in at 12 am.", "Check in at 00:00.", True),
        ("Check in at 12 pm.", "Check in at 00:00.", False),
    ],
)
def test_clock_claim_keeps_its_period(report, answer, accepted):
    from aether.memory.verify import SourceSpan

    findings = find_findings(
        answer,
        chunks_by_event={},
        known_event_ids=set(),
        passages={"P1": SourceSpan("Earlier request", report, "topic match")},
    )
    assert len(findings) == 1
    assert findings[0].supported is accepted


@pytest.mark.integration
async def test_clock_repair_can_return_exact_owner_wording(conversation):
    run, _, _ = conversation
    await run(1, "The permit expires at eight this evening.")
    reply = "The permit expires at “eight this evening”."
    provider, kit = await run(
        2,
        "Remind me of the permit deadline.",
        _answer("The permit expires at 8 PM."),
        tool_call_for_testing(reply, resolutions={"finding-1": "soften"}),
    )
    assert kit.connector.sent == [reply]
    assert len(provider.calls) == 2
    assert "8 PM" in provider.calls[-1][1][-1].text.split("Findings:")[-1]


@pytest.mark.parametrize(
    "facts, equation, accepted",
    [
        ("From 6 am to 7 pm.", "7:00 - 6:00 = 60", False),
        ("From 6 am to 7 pm.", "19:00 - 6:00 = 780", True),
        ("From 6 pm to 7 pm.", "7:00 - 6:00 = 60", True),
        ("From 6 am to 7 pm with a 20 minute break.", "6:00 + 20 = 6:20; 7:00 - 6:20 = 40", False),
        ("Bus at 6 pm, walk 20 minutes.", "18:00 - 20 = 17:40", True),
        ("Bus at 6 pm, walk 20 minutes.", "6:00 - 20 = 5:40 AM", False),
        ("Bus at 6 pm, walk 20 minutes.", "6:00 - 20 = 5:40", False),
        ("Bus at 12 AM, walk 20 minutes.", "12:00 - 20 = 11:40", False),
        ("Bus at 6:15 PM, walk 20 minutes.", "18:15 - 20 = 17:55", True),
        ("Bus at 6:15 PM, walk 20 minutes.", "6:15 - 20 = 5:55", False),
        ("Bus at 6:15 AM, walk 20 minutes.", "6:15 - 20 = 5:55 PM", False),
        ("Bus at 6:15 AM, walk 20 minutes.", "6:15 - 20 = 5:55 AM", True),
        ("We have 2 samples and 3 more.", "2 + 3 = 5 pm", False),
    ],
)
def test_clock_arithmetic_keeps_period(facts, equation, accepted):
    findings = find_findings(
        equation, chunks_by_event={}, known_event_ids=set(), passages={}, owner_input=facts
    )
    assert findings
    assert all(f.supported for f in findings) is accepted


@pytest.mark.integration
async def test_unrelated_web_observation_never_qualifies_as_a_recording(conversation):
    run, fetch, _ = conversation
    fetch.return_value = replace(
        fetch.return_value, text="A newsletter about students and the SWASTIK robot."
    )
    await run(1, "Read the newsletter", *lookup())
    provider, _ = await run(2, "Do we have a video of a robot and students?")
    assert "SWASTIK" not in _working_context(provider)
