"""Typed tool outcomes: the status is for code, the sentence is for people."""

from __future__ import annotations

import pytest

from aether.connectors.registry import ToolRegistry
from aether.llm.types import WireSpec
from aether.tools.result import ToolOutcome


def test_a_string_or_dict_is_coerced_to_ok() -> None:
    assert ToolOutcome.coerce("done").status == "ok"
    assert ToolOutcome.coerce({"a": 1}).message == '{"a": 1}'
    outcome = ToolOutcome.refused("no")
    assert ToolOutcome.coerce(outcome) is outcome


def test_error_statuses_and_plain_statuses_are_distinct() -> None:
    assert ToolOutcome.refused("no").is_error is True
    assert ToolOutcome.unavailable("gone").is_error is True
    assert ToolOutcome.error("broken").is_error is True
    assert ToolOutcome.ok("done").is_error is False
    assert ToolOutcome.empty("nothing").is_error is False
    assert ToolOutcome.pending("waiting").is_error is False


def test_an_unknown_status_or_empty_message_is_refused() -> None:
    with pytest.raises(ValueError):
        ToolOutcome("maybe", "x")
    with pytest.raises(ValueError):
        ToolOutcome.ok("   ")


async def test_the_registry_keeps_the_sentence_and_types_the_status() -> None:
    registry = ToolRegistry()

    async def refused(params: dict) -> ToolOutcome:
        return ToolOutcome.refused("not on your own words")

    registry.add_native(WireSpec(name="memory__forget", description="forget"), refused)

    assert await registry.execute("memory__forget", {}) == "not on your own words"
    outcome = await registry.execute_outcome("memory__forget", {})
    assert outcome.status == "refused"
    assert outcome.message == "not on your own words"


async def test_a_plain_string_handler_stays_ok() -> None:
    registry = ToolRegistry()

    async def plain(params: dict) -> str:
        return "done"

    registry.add_native(WireSpec(name="note_entity", description="note"), plain)

    outcome = await registry.execute_outcome("note_entity", {})
    assert outcome.status == "ok"
    assert outcome.is_error is False


def test_service_status_and_empty_reads():
    failed = ToolOutcome.coerce({"successful": False, "error": "rejected"})
    assert failed.status == "error"
    assert failed.envelope("a")["error"]["code"] == "rejected"
    assert ToolOutcome.coerce({"status": "error"}).status == "ok"
    assert ToolOutcome.coerce({"successful": True, "data": {"messages": []}}).status == "empty"
    assert ToolOutcome.coerce([]).status == "empty"


def test_mcp_failure_and_unsupported_parts():
    from types import SimpleNamespace

    from aether.connectors.mcp_host import _flatten

    assert _flatten(SimpleNamespace(isError=True, content=[])).is_error
    assert (
        _flatten(SimpleNamespace(isError=False, content=[SimpleNamespace(type="image")])).status
        == "uncertain"
    )


async def test_validated_no_body_delete():
    from unittest.mock import AsyncMock

    import httpx

    from aether.providers.google import delete_event

    ctx = AsyncMock()
    for status, expected in [(204, "ok"), (202, "uncertain")]:
        ctx.request.return_value = httpx.Response(status)
        result = await delete_event(ctx, {"event_id": "e"})
        assert result.status == expected
        if status == 204:
            assert result.receipt["deleted"] == "e"


@pytest.mark.parametrize(("status", "expected"), [(400, "partial"), (504, "uncertain")])
async def test_document_keeps_creation_receipt(status, expected):
    from unittest.mock import AsyncMock

    from aether.providers.google import create_document
    from aether.providers.types import ProviderHTTPError

    ctx = AsyncMock()
    ctx.json.side_effect = [{"documentId": "doc"}, ProviderHTTPError(status, "failed")]
    result = await create_document(ctx, {"title": "example", "text": "body"})
    assert result.status == expected
    assert result.receipt == {"document_id": "doc"}
    assert result.is_error and not result.envelope("a")["error"]["retryable"]


def test_envelope_keeps_evidence_and_reads_legacy_rows():
    from aether.llm.types import ToolResult

    assert ToolOutcome.from_record({"result": "old", "is_error": True}).status == "error"
    outcome = ToolOutcome.uncertain({"document_id": "doc"})
    result = ToolResult.from_outcome("c", "write", outcome)
    assert result.envelope()["effect"] == "unknown"
    assert ToolOutcome.from_record(result.envelope()).envelope("c") == result.envelope()
    page = ToolOutcome.coerce(
        {"successful": True, "data": {"items": [], "next_page_token": "page"}}
    )
    assert page.status == "ok" and page.cursor == "page"
    with pytest.raises(ValueError):
        ToolOutcome("uncertain", "lost", code="transient")


async def test_config_receipt_separates_save_and_activation(monkeypatch):
    from unittest.mock import AsyncMock

    from test_config_store import _manager
    from test_native_tools import NativeKit

    manager, store, _ = _manager()
    registry = NativeKit(config_manager=manager).registry
    params = {"op": "set", "path": "agent.tick_seconds", "value": 10}
    outcome = await registry.execute_outcome("set_config", params)
    assert outcome.receipt == {"persisted": True, "activation": "next_use"}
    monkeypatch.setattr(manager, "_hooks", AsyncMock(side_effect=RuntimeError()))
    outcome = await registry.execute_outcome("set_config", dict(params, value=11))
    assert store.rows["agent.tick_seconds"] == 11
    assert outcome.status == "partial" and outcome.receipt["activation"] == "unverified"


@pytest.mark.parametrize(
    ("body", "status"),
    [({"id": "sent"}, "ok"), ({"id": None}, "uncertain"), ({}, "uncertain"), (None, "uncertain")],
)
async def test_gmail_write_requires_a_receipt(body, status):
    import httpx
    from test_provider_runtime import FakeOAuth, FakeStore, _runtime

    from aether.providers.google import GMAIL_COMPOSE, GOOGLE_PROVIDER
    from aether.providers.types import ProviderConnection

    attempts = []

    def send(request):
        attempts.append(request.url.path)
        if body is None:
            raise httpx.ReadTimeout("lost")
        return httpx.Response(200, json=body)

    connection = ProviderConnection(
        provider="google",
        auth_mode="oauth",
        app="gmail",
        access_token="fake",
        scopes=GMAIL_COMPOSE,
        status="active",
    )
    runtime = _runtime(FakeStore(connection), FakeOAuth(), send, definitions=[GOOGLE_PROVIDER])
    await runtime.register_tools()
    result = await runtime._registry.execute_outcome(
        "gmail__send_email", {"to": "a@example.test", "subject": "test", "body": "hello"}
    )
    assert result.status == status
    assert len(attempts) == 1
    if status == "ok":
        assert result.receipt["ref"] == "sent"
    else:
        assert result.effect == "unknown"
