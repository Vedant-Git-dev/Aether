from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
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
