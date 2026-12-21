import json
from pathlib import Path

import pytest
import yaml
from fakes import FakeConfigManager, FakeProvider
from test_agent_loop import LoopKit, _msg

from aether.config import TOOL_ROUTES, AgentConfig, ToolRoute
from aether.llm.openai_provider import OpenAIProvider, tools_to_openai
from aether.llm.types import Message, ToolCall, ToolResult, Turn
from aether.tools.grants import CapabilityGrants
from aether.tools.model import ToolSpec
from aether.tools.result import ToolOutcome


def size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


async def test_catalog_selection(monkeypatch):
    fixture = yaml.safe_load(Path("src/aether/evals/tools.yaml").read_text())["selection"]
    budget = fixture["budget"]
    sizes = []
    for profile in ("rich", "compact"):
        route = ToolRoute(
            "openai", "parameters", profile=profile, offer_bytes=budget["offer_bytes"]
        )
        monkeypatch.setitem(TOOL_ROUTES, "openai", route)

        class Script(FakeProvider):
            name = "openai"
            projection = OpenAIProvider.projection
            scope = ("fake", "fake")

        provider = Script(
            [
                Turn(tool_calls=[ToolCall("search", "tools__search", {"query": "buscar correo"})]),
                Turn(
                    tool_calls=[ToolCall("load", "tools__load", {"ids": ["email.list_messages"]})]
                ),
                Turn(tool_calls=[ToolCall("read", "email__list_messages", {"query": "atlas"})]),
                Turn(text="Done."),
            ]
        )
        kit = LoopKit(provider, config_manager=FakeConfigManager())
        ran = []

        async def read(args, ran=ran):
            ran.append(args)
            return "found"

        for intent in [
            *(f"sibling{i}" for i in range(fixture["siblings"])),
            "send_email",
            "list_messages",
        ]:
            kit.tools.add_native(
                ToolSpec(
                    f"email.{intent}",
                    "email",
                    intent,
                    "Mail",
                    "Search mail by query.",
                    raw_schema={"type": "object", "properties": {"query": {"type": "string"}}},
                    decision="allow",
                ),
                read,
            )
        kit.tools.grants = CapabilityGrants(lambda name: name != "hidden")
        kit.tools.add_native(
            ToolSpec("hidden.mail", "hidden", "mail", "buscar correo", "Private"), read
        )
        kit.loop.submit_message(_msg(fixture["query"]))
        await kit.loop._tick()
        assert kit.tools.search("buscar correo")[0].id == "email.list_messages"
        assert kit.tools.search(fixture["alternate_query"])[0].id == "email.list_messages"
        assert ran == [fixture["args"]]
        assert len(provider.calls) == budget["rounds"]
        assert sum(len(m.tool_calls) for m in provider.calls[-1][1]) == budget["calls"]
        assert all(
            "hidden__mail" not in prompt and all(w.name != "hidden__mail" for w in tools)
            for prompt, _, tools in provider.calls
        )
        system, history, offer = provider.calls[2]
        assert fixture["expected_tool"] in history[-3].blocks[0].content
        assert "hidden__mail" not in history[-3].blocks[0].content
        loaded = next(t for t in offer if t.name == "email__list_messages")
        assert '"query"' in loaded.description
        index = kit.loop._tool_index([], route=route)
        assert index in system and "tools__search" in index
        sizes.append(size(tools_to_openai(provider.projection(offer).tools)) + len(index.encode()))
        assert sizes[-1] <= route.offer_bytes
    assert sizes[1] < sizes[0]


@pytest.mark.parametrize("change", ["none", "owner", "revoked", "arguments"])
async def test_document_continues_only_on_original_read(change, monkeypatch):
    from aether.llm import agent

    dispatch = agent._dispatch
    results = []

    async def capture(*args, **kwargs):
        batch = await dispatch(*args, **kwargs)
        results.extend(batch)
        return batch

    monkeypatch.setattr(agent, "_dispatch", capture)

    class Script(FakeProvider):
        async def complete(self, system, messages, tools):
            if len(self.calls) == 1:
                result = messages[-1].blocks[0]
                if change == "revoked":
                    kit.tools.grants = CapabilityGrants(lambda name: False)
                if change == "owner":
                    kit.loop._config.messaging.telegram.owner_id = 2
                args = {"result_cursor": result.outcome.cursor}
                if change == "arguments":
                    args["id"] = "different"
                self.turns.insert(
                    0,
                    Turn(tool_calls=[ToolCall("more", "docs__read", args)]),
                )
            return await super().complete(system, messages, tools)

    provider = Script([Turn(tool_calls=[ToolCall("read", "docs__read", {})]), Turn(text="Done.")])
    kit = LoopKit(provider)
    kit.loop._config.agent.result_bytes = 600
    doc = "界" * 220

    async def read(args):
        kit.executed.append(("docs__read", args))
        return json.dumps({"document": {"id": "d", "text": doc}})

    kit.tools.add_native(
        ToolSpec(
            "docs.read",
            "docs",
            "read",
            "Read",
            "Read",
            core=True,
            decision="allow",
            raw_schema={"type": "object", "properties": {"id": {"type": "string"}}},
        ),
        read,
    )
    kit.loop.submit_message(_msg("Read"))
    await kit.loop._tick()
    if change == "owner":
        assert len(provider.calls) == 2 and not kit.connector.sent
    else:
        assert results == [messages[-1].blocks[0] for _, messages, _ in provider.calls[1:]]
    assert len(results) == 2 and results[0].outcome.cursor
    assert all(len(r.model_content().encode()) <= 600 for r in results)
    if change == "none":
        assert "".join(json.loads(r.content)["document"]["text"] for r in results) == doc
    else:
        assert results[-1].is_error and "界" not in results[-1].content
    assert kit.executed == [("docs__read", {})]


def test_scoped_records_and_storage_failure(monkeypatch):
    from aether.tools.pages import ResultPages

    limits = AgentConfig(result_bytes=520)
    pages = ResultPages(limits)
    rows = [{"id": i, "subject": "字" * 30} for i in range(10)]
    original = ToolOutcome.ok(json.dumps({"messages": rows}))
    first = pages.page("a", original, "owner/task/account")
    assert first.truncated and first.cursor
    for wrong in ("other/task/account", "owner/other/account", "owner/task/revoked"):
        assert pages.resume(first.cursor, wrong, "b").is_error
    output = []
    page = first
    while True:
        assert size(page.envelope("b")) <= limits.result_bytes
        output.extend(json.loads(page.message)["messages"])
        if not page.cursor:
            break
        page = pages.resume(page.cursor, "owner/task/account", "b")
    assert output == rows
    assert pages.resume(first.cursor, "owner/task/account", "b").is_error
    assert ResultPages(limits).resume(first.cursor, "owner/task/account", "b").is_error
    expired = pages.page("a", original, "scope", expires=-1)
    assert pages.resume(expired.cursor, "scope", "b").code == "expired"
    monkeypatch.setattr(pages.cipher, "encrypt_json", lambda *a: 1 / 0)
    failed = pages.page("c", original, "scope")
    assert failed.is_error and failed.truncated and not failed.cursor


def test_total_preserves_recent_errors_and_receipts():
    from aether.tools.pages import fit_history

    limits = AgentConfig(result_bytes=700, total_result_bytes=1000)
    receipt = ToolOutcome.confirmed("Sent", id="exact")
    results = [
        ToolResult("a", "read", "x" * 500),
        ToolResult("b", "read", "y" * 500),
        ToolResult("c", "read", "failed", True),
        ToolResult.from_outcome("d", "send", receipt),
    ]
    history = [Message.tool_results(results)]
    fit_history(history, limits)
    assert sum(len(r.model_content().encode()) for r in history[0].blocks) <= 1000
    assert history[0].blocks[-2:] == results[-2:]
    assert history[0].blocks[-1].outcome.receipt == {"id": "exact"}


async def test_oversized_load_is_refused_without_losing_other_actions(monkeypatch):
    route = ToolRoute("openai", "parameters", profile="compact")
    monkeypatch.setitem(TOOL_ROUTES, "fake", route)
    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall("large", "tools__load", {"ids": ["docs.big"]})]),
            Turn(tool_calls=[ToolCall("small", "tools__load", {"ids": ["config.get"]})]),
            Turn(text="Done."),
        ]
    )
    kit = LoopKit(provider, config_manager=FakeConfigManager())
    kit.tools.max_loaded = 1

    async def unused(args):
        pytest.fail("Loading must not dispatch")

    kit.tools.add_native(
        ToolSpec("docs.big", "docs", "big", "Large", "界" * route.offer_bytes), unused
    )
    kit.loop.submit_message(_msg("Inspect settings"))
    await kit.loop._tick()
    assert provider.calls[1][1][-1].blocks[0].status == "refused"
    assert "config__get" in {w.name for w in provider.calls[2][2]}
    assert all(w.name != "docs__big" for _, _, tools in provider.calls for w in tools)


def test_examples_match_google_schemas():
    from aether.providers.google import CALENDAR_APP, GMAIL_APP
    from aether.tools.model import validate_arguments

    examples = yaml.safe_load(Path("src/aether/tools/discovery.yaml").read_text())
    for app, capability in [(GMAIL_APP, "email"), (CALENDAR_APP, "calendar")]:
        for tool in app.tools:
            if item := examples.get(f"{capability}.{tool.key}"):
                validate_arguments(tool.input_schema, item["example"])


def test_single_oversized_record_never_becomes_partial_json():
    from aether.tools.pages import ResultPages

    pages = ResultPages(AgentConfig(result_bytes=520))
    record = {"id": "a", "subject": "x" * 1000}
    outcome = pages.page(
        "a", ToolOutcome.coerce({"successful": True, "data": {"messages": [record]}}), "scope"
    )
    assert outcome.truncated and outcome.code == "capacity" and not outcome.cursor
    assert not pages.remaining


def test_filtered_mail_pages_keep_the_record_and_service_cursor():
    from aether.tools.pages import ResultPages

    limits = AgentConfig(result_bytes=600)
    pages = ResultPages(limits)
    mail = {"id": "m", "body": "नमस्ते" * 100}
    data = {"messages": [mail], "allowlist_note": "filtered"}
    first = pages.page(
        "a", ToolOutcome("ok", json.dumps({"data": data}), data, cursor="upstream"), "scope"
    )
    assert first.truncated and first.cursor != "upstream" and not first.is_error
    assert ResultPages(limits).resume(first.cursor, "scope", "b").is_error
    text = ""
    page = first
    while True:
        assert size(page.envelope("a")) <= limits.result_bytes
        assert page.data["allowlist_note"] == "filtered"
        assert page.data["messages"][0]["id"] == "m"
        text += page.data["messages"][0]["body"]
        if not page.truncated:
            break
        page = pages.resume(page.cursor, "scope", "a")
    assert page.cursor == "upstream" and text == mail["body"]
