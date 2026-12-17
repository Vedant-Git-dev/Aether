"""Approval outcomes follow the adapter verdict, independent of wording."""

from __future__ import annotations

from fakes import FakeProvider
from test_agent_loop import LoopKit

from aether.authz.approvals import APPROVED, DENIED
from aether.llm.types import Turn


async def _park_send(kit):
    name = "mail__send_message"
    return await kit.approvals.create(
        tool_name=name,
        params={"to": "a@b.c"},
        definition_digest=kit.tools.get(name).spec.definition_digest,
    )


async def test_legacy_approval_requires_new_review():
    kit = LoopKit(None)
    kit.add_tool("mail__send_message", "sent")
    approval = await kit.approvals.create(tool_name="mail__send_message", params={})
    await kit.loop.decide(approval.id, APPROVED)
    assert kit.executed == []
    assert kit.approvals.failed == [approval.id]


async def test_a_tool_error_answer_never_reads_as_sent() -> None:
    kit = LoopKit(None)
    kit.add_tool(
        "mail__send_message",
        {"successful": False, "error": "the account is over its sending quota"},
    )
    approval = await _park_send(kit)
    approval.status = APPROVED

    await kit.loop.execute_decision(approval.id, APPROVED)

    assert kit.approvals.failed == [approval.id]
    assert kit.approvals.executed == []  # it must never read as ran

    note = kit.connector.sent[-1]
    assert "didn't go through" in note
    assert "not completed" in note
    assert "quota" not in note  # the provider's words stay in the record
    assert "Sent the email" not in note  # and success is never claimed

    payload = kit.traces.created[-1]["payload"]
    assert payload["is_error"] is True
    assert "over its sending quota" in payload["result"]  # the record keeps them

    # and memory closes the loop as a failure, so a later turn never
    # remembers the act as done
    outcome = kit.events.ingested[-1]
    assert outcome["kind"] == "action_failed"
    assert outcome["payload"]["approval_id"] == approval.id


async def test_a_clean_answer_still_reads_as_sent() -> None:
    kit = LoopKit(None)
    kit.add_tool("mail__send_message", "message id 12345 sent")
    approval = await _park_send(kit)
    approval.status = APPROVED

    await kit.loop.execute_decision(approval.id, APPROVED)

    assert kit.approvals.executed == [approval.id]
    assert kit.approvals.failed == []
    assert kit.connector.sent[-1] == "Sent the email (to a@b.c)."

    outcome = kit.events.ingested[-1]
    assert outcome["kind"] == "action_done"


async def test_an_error_answer_after_a_denial_is_never_reached() -> None:
    """A denied approval never runs the tool at all — the refusal to
    narrate is not a claim about what the tool would have said."""
    kit = LoopKit(None)
    kit.add_tool("mail__send_message", "error: should never be produced")
    approval = await _park_send(kit)
    approval.status = "denied"

    await kit.loop.execute_decision(approval.id, DENIED)

    assert kit.executed == []
    assert kit.connector.sent[-1] == "Okay — not sending an email (to a@b.c)."


async def test_an_approved_send_gets_the_model_own_reply() -> None:
    """With a reasoning provider, the acknowledgment is the model's own
    line, not a canned status: exactly the scripted reply lands, once,
    answering a prompt that carries the ask as the user read it and the
    action's own report — with no tools, so nothing further can be
    proposed."""
    provider = FakeProvider([Turn(text="Sent — it went out just now.")])
    kit = LoopKit(provider)
    kit.add_tool("mail__send_message", "message id 12345 sent")
    approval = await _park_send(kit)
    approval.status = APPROVED

    await kit.loop.execute_decision(approval.id, APPROVED)
    await kit.loop._decision_reply  # the spawned reply lands before we read

    assert kit.connector.sent == ["Sent — it went out just now."]
    assert len(provider.calls) == 1
    _, messages, tools = provider.calls[0]
    instruction = messages[-1].text
    assert "Send the email?" in instruction
    assert "To: a@b.c" in instruction
    assert "message id 12345 sent" in instruction
    assert tools == []
    assert "chat_refs" not in kit.traces.created[-1]["payload"]


async def test_a_failed_send_gets_the_model_own_reply_with_the_real_reason() -> None:
    """The failure path: the model's prompt carries the service's own error
    words, so its reply can say what went wrong — while the approval still
    closes as failed and never reads as ran."""
    provider = FakeProvider([Turn(text="It didn't go through — the account is out of quota.")])
    kit = LoopKit(provider)
    kit.add_tool(
        "mail__send_message",
        {"successful": False, "error": "the account is over its sending quota"},
    )
    approval = await _park_send(kit)
    approval.status = APPROVED

    await kit.loop.execute_decision(approval.id, APPROVED)
    await kit.loop._decision_reply

    assert kit.approvals.failed == [approval.id]
    assert kit.approvals.executed == []
    assert kit.connector.sent == ["It didn't go through — the account is out of quota."]
    instruction = provider.calls[0][1][-1].text
    assert "Send the email?" in instruction
    assert "over its sending quota" in instruction  # the model sees the real error


async def test_a_denial_gets_the_model_own_acknowledgment() -> None:
    """A denial gets the model's own okay: the prompt says the user denied
    it and nothing ran, the tool never executes, and the scripted reply is
    the only thing that lands."""
    provider = FakeProvider([Turn(text="Understood — I won't send it.")])
    kit = LoopKit(provider)
    kit.add_tool("mail__send_message", "should never be produced")
    approval = await _park_send(kit)
    approval.status = DENIED

    await kit.loop.execute_decision(approval.id, DENIED)
    await kit.loop._decision_reply

    assert kit.executed == []
    assert kit.connector.sent == ["Understood — I won't send it."]
    instruction = provider.calls[0][1][-1].text
    assert "Send the email?" in instruction
    assert "denied it — nothing ran" in instruction


async def test_a_dead_provider_still_gets_the_user_plain_words() -> None:
    """The model turn dies — the plain fallback line lands instead: a user
    who just acted never gets silence."""
    kit = LoopKit(FakeProvider([]))  # complete() raises — a dead provider
    kit.add_tool("mail__send_message", "message id 12345 sent")
    approval = await _park_send(kit)
    approval.status = APPROVED

    await kit.loop.execute_decision(approval.id, APPROVED)
    await kit.loop._decision_reply

    assert kit.connector.sent == ["Sent the email (to a@b.c)."]


async def test_an_empty_model_reply_falls_back_the_same_way() -> None:
    """A turn that comes back with nothing to say is as good as a dead one
    — the fallback line lands, never a blank message."""
    kit = LoopKit(FakeProvider([Turn(text="   ")]))
    kit.add_tool("mail__send_message", "message id 12345 sent")
    approval = await _park_send(kit)
    approval.status = APPROVED

    await kit.loop.execute_decision(approval.id, APPROVED)
    await kit.loop._decision_reply

    assert kit.connector.sent == ["Sent the email (to a@b.c)."]


async def test_error_looking_success_is_not_a_refusal():
    kit = LoopKit(None)
    kit.add_tool("mail__send_message", "error: budget report was the subject")
    approval = await _park_send(kit)
    await kit.loop.decide(approval.id, APPROVED)
    assert kit.approvals.executed == [approval.id]


async def test_lost_response_is_never_settled_or_replayed():
    kit = LoopKit(None)
    kit.add_tool("mail__send_message")
    attempts = []

    async def lost(params):
        attempts.append(params)
        raise TimeoutError()

    kit.tools.get("mail__send_message").handler = lost
    approval = await _park_send(kit)
    await kit.loop.decide(approval.id, APPROVED)
    assert not kit.approvals.executed and not kit.approvals.failed
    trace = kit.traces.created[-1]["payload"]
    assert trace["status"] == "uncertain" and trace["effect"] == "unknown"
    assert trace["error"]["next"] == "reconcile"
    assert "check" in kit.connector.sent[-1].lower()
    await kit.loop.execute_decision(approval.id, APPROVED)
    assert len(attempts) == 1


async def test_unresolved_turn_overrides_model_and_blocks_repetition():
    from test_agent_loop import _msg

    from aether.llm.types import ToolCall
    from aether.message_catalog import render
    from aether.tools.result import ToolOutcome

    name = "note_entity"
    provider = FakeProvider(
        [Turn(tool_calls=[ToolCall("a", name, {}), ToolCall("b", name, {})]), Turn(text="Done.")]
    )
    kit = LoopKit(provider)
    kit.add_tool(name, ToolOutcome.uncertain())
    kit.loop.submit_message(_msg("remember this"))
    await kit.loop._tick()
    assert kit.executed == [(name, {})]
    assert kit.connector.sent == [render("results.uncertain")]


async def test_unresolved_observation_cannot_become_a_success():
    from dataclasses import replace

    from test_agent_loop import _agent_outcome_event

    from aether.llm.types import ToolCall, ToolResult
    from aether.message_catalog import render

    event = _agent_outcome_event(1)
    event = replace(
        event,
        kind="action_uncertain",
        payload={
            **event.payload,
            "plain": render("results.uncertain"),
            "operation_id": "approval-1",
        },
    )
    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall("a", event.payload["tool"], event.payload["params"])]),
            Turn(text=""),
        ]
    )
    kit = LoopKit(provider)
    kit.add_tool(event.payload["tool"])
    kit.events.events[1] = event
    await kit.loop._tick()
    assert not kit.executed and not kit.approvals.created
    result = next(b for m in provider.calls[1][1] for b in m.blocks if isinstance(b, ToolResult))
    assert result.status == "uncertain" and result.envelope()["operation_id"] == "approval-1"
