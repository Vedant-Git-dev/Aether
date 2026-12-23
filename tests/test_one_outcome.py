"""One turn, one terminal outcome — the reply-discipline seam.

The observed symptoms this file pins: a video that arrived with its
caption AND the same words again as a separate message (share_media's
delivery wasn't counted), a bare "OK." after an approval card (the card
is the turn's outcome; nothing else should follow), and one request
answered twice (an identical allowed send executed twice in a turn).

test_agent_loop.py owns the loop's general tests (and stays untouched);
this file covers only the one-outcome contract the fixes added.
"""

from __future__ import annotations

import pytest
from fakes import FakeProvider
from test_agent_loop import LoopKit, _msg

from aether.connectors.base import ConnectorUnavailableError
from aether.llm.types import ToolCall, Turn, Usage, WireSpec
from aether.memory.inbound import ANSWERED, FAILED
from aether.message_catalog import render
from aether.tools.result import ToolOutcome


def _add_share_media(kit: LoopKit, *, refuse: bool = False) -> None:
    """The real native tool's mirror: delivers through the loop's own
    surfaces and answers with the true delivery note — or, when the blob
    is gone, the real refusal that delivered nothing."""
    surfaces = kit.loop._surfaces

    async def share(params: dict) -> ToolOutcome:
        text = str(params.get("text", "")).strip()
        if not text:
            return ToolOutcome.refused(
                "share_media needs text — a short note to send with the file."
            )
        if refuse:
            return ToolOutcome.refused(
                "That media is no longer stored — it may have been removed "
                "to make room for newer files. Say so plainly; do not claim "
                "it was sent."
            )
        refs = await surfaces.send_to_user(text)
        return ToolOutcome.confirmed("Delivered.", chat_refs=refs)

    kit.tools.add_native(WireSpec(name="share_media", description="share"), share)


async def test_a_share_media_delivery_suppresses_the_duplicated_reply() -> None:
    """The video arrived with its caption, then the same words again as
    their own message: share_media delivering is a delivery — the final
    reply beside it is a duplicate, and must not go out."""
    provider = FakeProvider(
        [
            Turn(
                text="",
                tool_calls=[
                    ToolCall(
                        id="c1", name="share_media", arguments={"media_id": 2, "text": "the video"}
                    )
                ],
            ),
            Turn(text="the video"),
        ]
    )
    kit = LoopKit(provider)
    _add_share_media(kit)
    kit.loop.submit_message(_msg("send the video back"))
    await kit.loop._tick()

    assert kit.connector.sent == ["the video"]  # once, not twice
    payload = kit.traces.created[-1]["payload"]
    assert payload["reply"] == "the video"  # the trace still shows the words


async def test_a_refused_share_media_does_not_swallow_the_reply() -> None:
    """A refused share (the blob was gone) delivered nothing — the final
    reply is the turn's one delivery, and it must still go out. Delivery
    is detected by the handler's own note, never by the text the model
    proposed, or this refusal's non-empty text would read as sent."""
    provider = FakeProvider(
        [
            Turn(
                text="",
                tool_calls=[
                    ToolCall(
                        id="c1", name="share_media", arguments={"media_id": 9, "text": "the video"}
                    )
                ],
            ),
            Turn(text="That file is no longer stored — please send it again."),
        ]
    )
    kit = LoopKit(provider)
    _add_share_media(kit, refuse=True)
    kit.loop.submit_message(_msg("send the video back"))
    await kit.loop._tick()

    assert kit.connector.sent == ["That file is no longer stored — please send it again."]


async def test_a_park_suppresses_the_filler_after_the_card() -> None:
    """One email request produced three messages, one of them a bare
    "OK.": the approval card is the turn's one terminal outcome — a
    final reply after it reads as filler and stays in the trace only."""
    provider = FakeProvider(
        [
            Turn(
                text="",
                tool_calls=[
                    ToolCall(
                        id="c1", name="mail__send_message", arguments={"to": "a@b.c", "body": "hi"}
                    )
                ],
            ),
            Turn(text="OK."),
        ]
    )
    kit = LoopKit(provider)
    kit.add_tool("mail__send_message")
    kit.loop.submit_message(_msg("email a@b.c about the plan"))
    await kit.loop._tick()

    # the card went out; nothing else did
    assert len(kit.connector.approvals_presented) == 1
    assert kit.connector.sent == []
    payload = kit.traces.created[-1]["payload"]
    assert payload["reply"] == "OK."  # the trace keeps what was not sent


async def test_an_identical_send_runs_once_per_turn() -> None:
    provider = FakeProvider(
        [
            Turn(
                text="",
                tool_calls=[
                    ToolCall(id="c1", name="send_chat_message", arguments={"text": "on it"}),
                    ToolCall(id="c2", name="send_chat_message", arguments={"text": "on it"}),
                ],
            ),
            Turn(text="done"),
        ]
    )
    kit = LoopKit(provider)
    kit.add_send_chat_message()
    kit.loop.submit_message(_msg("remind me later"))
    await kit.loop._tick()

    # the fanout is the executor here: a second execution would put the
    # same words on the surface twice — one entry is the whole proof
    assert kit.connector.sent == ["on it", "Did you want me to do that a second time?"]


async def test_two_different_sends_both_deliver() -> None:
    """The dedup catches identical repeats, not a second legitimate
    send — two different texts in one turn both go out."""
    provider = FakeProvider(
        [
            Turn(
                text="",
                tool_calls=[
                    ToolCall(id="c1", name="send_chat_message", arguments={"text": "first"}),
                    ToolCall(id="c2", name="send_chat_message", arguments={"text": "second"}),
                ],
            ),
            Turn(text="done"),
        ]
    )
    kit = LoopKit(provider)
    kit.add_send_chat_message()
    kit.loop.submit_message(_msg("tell me two things"))
    await kit.loop._tick()

    assert kit.connector.sent == ["first", "second"]


async def test_a_failed_send_stays_retryable_in_the_same_turn() -> None:
    """Only a successful first call satisfies the repeat — one that
    errored must not poison a second attempt in the same turn."""
    provider = FakeProvider(
        [
            Turn(
                text="",
                tool_calls=[
                    ToolCall(id="c1", name="send_chat_message", arguments={"text": "retry me"}),
                    ToolCall(id="c2", name="send_chat_message", arguments={"text": "retry me"}),
                ],
            ),
            Turn(text="done"),
        ]
    )
    kit = LoopKit(provider)
    fails = 1

    async def flaky(params: dict) -> ToolOutcome:
        nonlocal fails
        if fails:
            fails -= 1
            raise ConnectorUnavailableError("surface down for a moment")
        refs = await kit.loop._surfaces.send_to_user(str(params.get("text", "")))
        return ToolOutcome.confirmed("Delivered.", chat_refs=refs)

    kit.tools.add_native(
        WireSpec(
            name="send_chat_message",
            description="send",
            input_schema={"type": "object", "properties": {"text": {"type": "string"}}},
        ),
        flaky,
    )
    kit.loop.submit_message(_msg("say it"))
    await kit.loop._tick()

    assert kit.connector.sent == ["retry me"]  # the retry delivered


async def test_load_requires_observation_before_invocation():
    from test_tool_layer import _add_loader, _add_mail

    provider = FakeProvider(
        [
            Turn(
                tool_calls=[
                    ToolCall("l", "tools__load", {"ids": ["mail__read"]}),
                    ToolCall("r", "mail__read"),
                ]
            ),
            Turn(text="end"),
        ]
    )
    kit = LoopKit(provider)
    _add_loader(kit)
    _add_mail(kit)
    kit.loop.submit_message(_msg("read mail"))
    await kit.loop._tick()
    assert kit.executed == []
    assert [r.status for r in provider.calls[1][1][-1].blocks] == ["ok", "refused"]
    assert "mail__read" in {s.name for s in provider.calls[1][2]}


async def test_send_cannot_claim_success_in_same_batch():
    provider = FakeProvider(
        [
            Turn(
                tool_calls=[
                    ToolCall("s", "send_chat_message", {"text": "one"}),
                    ToolCall("t", "message__send", {"text": "done"}),
                ]
            ),
            Turn(text="observed"),
        ]
    )
    kit = LoopKit(provider)
    kit.add_send_chat_message()
    kit.loop.submit_message(_msg("send one"))
    await kit.loop._tick()
    assert kit.connector.sent == ["one"]
    assert [r.status for r in provider.calls[1][1][-1].blocks] == ["ok", "refused"]


async def test_invalid_sibling_prevents_send():
    provider = FakeProvider(
        [
            Turn(
                tool_calls=[
                    ToolCall("s", "send_chat_message", {"text": "one"}),
                    ToolCall("t", "send_chat_message", {"text": False}),
                ]
            ),
            Turn(text="correct details"),
        ]
    )
    kit = LoopKit(provider)
    kit.add_send_chat_message()
    kit.loop.submit_message(_msg("send one"))
    await kit.loop._tick()
    assert kit.connector.sent == ["correct details"]
    assert all(r.is_error for r in provider.calls[1][1][-1].blocks)


async def test_aliases_ask_before_a_second_effect():
    provider = FakeProvider(
        [
            Turn(
                tool_calls=[
                    ToolCall("s", "send_chat_message", {"text": "one"}),
                    ToolCall("t", "native.send_chat_message", {"text": "one", "_plain": "other"}),
                ]
            ),
            Turn(text="done"),
        ]
    )
    kit = LoopKit(provider)
    kit.add_send_chat_message()
    kit.loop.submit_message(_msg("send one"))
    await kit.loop._tick()
    assert kit.connector.sent == ["one", "Did you want me to do that a second time?"]


async def test_memory_search_reserves_before_dispatch():
    import asyncio

    from aether.tools.model import ToolSpec

    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall(i, "memory__search", {"query": i}) for i in ("a", "b")]),
            Turn(text="done"),
        ]
    )
    kit = LoopKit(provider)
    kit.loop._config.memory.max_search_rounds = 1
    seen = []

    async def search(args):
        seen.append(args)
        await asyncio.sleep(0)
        return ToolOutcome.ok("found")

    kit.tools.add_native(
        ToolSpec(
            id="memory.search",
            capability="memory",
            intent="search",
            summary="Search",
            description="Search",
            core=True,
            raw_schema={"type": "object", "properties": {"query": {"type": "string"}}},
        ),
        search,
    )
    kit.loop.submit_message(_msg("find"))
    await kit.loop._tick()
    assert seen == [{"query": "a"}]
    assert [r.status for r in provider.calls[1][1][-1].blocks] == ["ok", "refused"]


async def test_resume_keeps_load_and_remaining_rounds():
    from test_tool_layer import _add_loader, _add_mail
    from test_turn_hygiene import FlakyProvider, _due_now, _rate_limited

    provider = FlakyProvider(
        [
            Turn(tool_calls=[ToolCall("a", "tools__load", {"ids": ["mail__read"]})]),
            Turn(tool_calls=[ToolCall("b", "mail__read")]),
            Turn(text="done"),
        ],
        [None, _rate_limited()],
    )
    kit = LoopKit(provider)
    kit.loop._config.agent.max_tool_iterations = 2
    _add_loader(kit)
    _add_mail(kit)
    kit.loop.submit_message(_msg("read mail"))
    await kit.loop._tick()
    _due_now(kit)
    await kit.loop._tick()
    assert "mail__read" in {s.name for s in provider.calls[1][2]}
    assert kit.executed == [("mail__read", {})]
    assert provider.calls[2][2] == []


async def test_blank_terminal_blocks_sibling_write():
    provider = FakeProvider(
        [
            Turn(
                tool_calls=[
                    ToolCall("s", "send_chat_message", {"text": "one"}),
                    ToolCall("t", "message__send", {"text": " "}),
                ]
            ),
            Turn(text="correct details"),
        ]
    )
    kit = LoopKit(provider)
    kit.add_send_chat_message()
    kit.loop.submit_message(_msg("send one"))
    await kit.loop._tick()
    assert kit.connector.sent == ["correct details"]
    assert [c["id"] for c in kit.traces.created[-1]["payload"]["calls"]] == ["s", "t"]


@pytest.mark.parametrize("status", ["pending", "uncertain", "partial"])
async def test_final_after_unresolved_result_stops_without_another_completion(status):
    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall("action", "note_entity")], usage=Usage(input_tokens=10)),
            Turn(
                text="Done.",
                tool_calls=[ToolCall("final", "message__send", {"text": "Done."})],
                usage=Usage(input_tokens=20),
            ),
            Turn(text="Everything worked."),
        ]
    )
    kit = LoopKit(provider)
    kit.loop._config.agent.max_tool_iterations = 2
    kit.add_tool("note_entity", ToolOutcome(status, "Not confirmed."))
    kit.loop.submit_message(_msg("Remember this."))
    await kit.loop._tick()
    assert len(provider.calls) == 2
    assert kit.executed == [("note_entity", {})]
    assert kit.connector.sent == [render(f"results.{status}")]
    trace = kit.traces.created[-1]["payload"]
    assert trace["usage"]["input_tokens"] == 30
    assert trace["calls"][-1]["status"] == "refused"
    assert (await kit.loop._inbound_states.recent())[0].status == FAILED


async def test_approval_is_the_only_outcome_even_when_model_tries_to_ask_again():
    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall("action", "mail__send_message", {"to": "a@b.c"})]),
            Turn(tool_calls=[ToolCall("final", "message__ask", {"question": "Should I send it?"})]),
            Turn(text="Please confirm."),
        ]
    )
    kit = LoopKit(provider)
    kit.add_tool("mail__send_message")
    kit.loop.submit_message(_msg("Email a@b.c"))
    await kit.loop._tick()
    assert len(provider.calls) == 2
    assert len(kit.connector.approvals_presented) == 1
    assert not kit.executed and not kit.connector.sent
    assert (await kit.loop._inbound_states.recent())[0].status == ANSWERED


async def test_invalid_final_without_unresolved_action_can_still_be_corrected():
    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall("bad", "message__send", {"text": " "})]),
            Turn(
                tool_calls=[
                    ToolCall("good", "message__send", {"text": "The revised date is Monday."})
                ]
            ),
        ]
    )
    kit = LoopKit(provider)
    kit.loop.submit_message(_msg("When is the meeting?"))
    await kit.loop._tick()
    assert len(provider.calls) == 2
    assert kit.connector.sent == ["The revised date is Monday."]


async def test_resumed_unconfirmed_action_cannot_turn_into_a_success():
    from test_turn_hygiene import FlakyProvider, _due_now, _rate_limited

    provider = FlakyProvider(
        [
            Turn(tool_calls=[ToolCall("action", "note_entity")]),
            Turn(tool_calls=[ToolCall("final", "message__send", {"text": "Saved."})]),
        ],
        [None, _rate_limited()],
    )
    kit = LoopKit(provider)
    kit.add_tool("note_entity", ToolOutcome.uncertain())
    kit.loop.submit_message(_msg("Remember this."))
    await kit.loop._tick()
    _due_now(kit)
    await kit.loop._tick()
    assert kit.executed == [("note_entity", {})]
    assert len(provider.calls) == 2
    assert kit.connector.sent[-1] == render("results.uncertain")
    assert "Saved." not in kit.connector.sent
    assert (await kit.loop._inbound_states.recent())[0].status == FAILED


async def test_tool_delivery_without_follow_up_still_settles_the_inbound():
    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall("send", "send_chat_message", {"text": "Here it is."})]),
            Turn(text=""),
        ]
    )
    kit = LoopKit(provider)
    kit.add_send_chat_message()
    kit.loop.submit_message(_msg("Show me."))
    await kit.loop._tick()
    assert kit.connector.sent == ["Here it is."]
    assert (await kit.loop._inbound_states.recent())[0].status == ANSWERED


async def test_empty_retry_may_return_one_validated_reply_without_executing_tools():
    provider = FakeProvider(
        [
            Turn(tool_calls=[ToolCall("empty", "message__send", {"text": "None"})]),
            Turn(
                tool_calls=[
                    ToolCall(
                        "retry",
                        "message__send",
                        {
                            "text": "No decisions are pending.",
                            "internal_notes": "Not for delivery.",
                        },
                    )
                ]
            ),
        ]
    )
    kit = LoopKit(provider)
    kit.loop.submit_message(_msg("Anything pending?"))
    await kit.loop._tick()
    assert len(provider.calls) == 2 and not provider.calls[-1][2]
    assert not kit.executed
    assert kit.connector.sent == ["No decisions are pending."]
    assert (await kit.loop._inbound_states.recent())[0].status == ANSWERED


@pytest.mark.parametrize(
    "calls",
    [
        [ToolCall("retry", "message__send", {"text": "Not confirmed."}, parse_error="Invalid")],
        [ToolCall("retry", "message__send", {"text": 123})],
        [ToolCall("retry", "message__send", {"text": "None"})],
        [ToolCall("action", "note_entity", {"text": "Saved."})],
        [ToolCall("retry", "message__send", {"text": "Saved."}), ToolCall("action", "note_entity")],
    ],
)
async def test_empty_retry_does_not_execute_or_trust_malformed_or_mixed_calls(calls):
    from aether.agent.tools import EMPTY_REPLY

    provider = FakeProvider([Turn(text=""), Turn(tool_calls=calls)])
    kit = LoopKit(provider)
    kit.add_tool("note_entity")
    kit.loop.submit_message(_msg("Anything pending?"))
    await kit.loop._tick()
    assert not kit.executed and not kit.connector.approvals_presented
    assert kit.connector.sent == [EMPTY_REPLY]
    assert (await kit.loop._inbound_states.recent())[0].status == FAILED
