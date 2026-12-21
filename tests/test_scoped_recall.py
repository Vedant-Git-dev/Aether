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
from aether.config import AuthzRule
from aether.llm.types import ToolCall, Turn
from aether.memory.access import LEGACY, at_revision
from aether.memory.verify import find_findings
from aether.memory.work import WorkStore
from aether.web import FetchedPage, WebTools
from aether.workspace.store import Workspace


@pytest.fixture
async def conversation(db, monkeypatch):
    world = await _world(db)
    access = world.control.access
    async with access.change(LEGACY):
        pass
    workspace = Workspace(db, cipher=access.cipher)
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

    return run, fetch, WorkStore(access, enabled=True)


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
