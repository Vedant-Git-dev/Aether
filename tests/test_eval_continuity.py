"""Structural replay checks. Never use the scripted reply to infer model quality."""

import csv
import json
from dataclasses import replace
from datetime import timedelta

import pytest
from continuity_replay import ARMS, replay
from eval_continuity import DEVELOPMENT, HELD_OUT, START
from fakes import FakeProvider
from measure_continuity import BASELINE, corpus_digest, record
from test_agent_loop import LoopKit, _msg

from aether.chat.ws import ChatHistory
from aether.llm.types import Turn
from aether.memory.crypto import Cipher, generate_key_b64
from aether.memory.focus import Focus
from aether.scope import RecallScope

CASES = {case.name: case for case in DEVELOPMENT + HELD_OUT}


@pytest.mark.parametrize("arm", [ARMS[0], ARMS[-1]], ids=lambda arm: arm.name)
async def test_seeded_replay_rejects_a_correct_answer_from_the_wrong_source(arm):
    case = CASES["two-turn"]
    cold = await replay(case, arm)
    warm = await replay(case, arm, warm=True)
    assert cold == await replay(case, arm)
    assert cold[0].cache_before == 0 < warm[0].cache_before
    for seen in (cold, warm):
        for turn in seen:
            assert not turn.failures
            assert turn.reads == ["atlas"]
            assert turn.results[0].status == "ok"
        assert len(seen[-1].state["transcript"]) == 4
        assert seen[-1].deliveries[0][1] == "Shelf R7."
    bad = replace(case, steps=(case.steps[0], replace(case.steps[1], lookup=("other",))))
    last = (await replay(bad, arm))[-1]
    assert last.deliveries == cold[-1].deliveries
    assert "source-or-count" in last.failures
    assert last.chosen == 0
    assert cold[0].inputs[0][0] == warm[0].inputs[0][0]
    assert cold[0].usage.as_dict() == cold[0].state["traces"][0]["payload"]["usage"]


async def test_effect_requires_the_authorized_recipient_and_its_own_receipt():
    case = CASES["allowed-send"]
    expected = (await replay(case))[-1]
    bad = replace(case, steps=(case.steps[0], replace(case.steps[1], send=("wrong",))))
    wrong = (await replay(bad))[-1]
    assert expected.deliveries == wrong.deliveries
    assert "effect-or-recipient" in wrong.failures and "effect-receipt" in wrong.failures
    assert expected.receipts == (await replay(case))[-1].receipts
    assert expected.receipts != (await replay(case, seed=45))[-1].receipts
    assert not expected.failures and expected.decisions == ["allow"]
    assert expected.receipts[0][0] == "lee"
    assert expected.results[0].outcome.receipt["reference"] == expected.receipts[0][1]


async def test_approval_and_delivery_are_not_executions():
    first, second, again = await replay(CASES["approval-replay"])
    assert first.approvals == len(first.cards) == 1
    assert first.state["pending"][0].params == {"target": "ada"}
    assert not first.receipts and not first.deliveries
    assert not second.approvals and not second.state["pending"]
    assert len(second.receipts) == len(second.deliveries) == 1
    assert not again.receipts and not again.deliveries
    assert not any(x.failures for x in (first, second, again))
    for name in ("approval-expiry", "policy-changed", "disconnect-pending"):
        end = (await replay(CASES[name]))[-1]
        assert not end.executions and not end.failures
    failed = (await replay(CASES["interrupted-export"]))[1]
    assert failed.attempts and not failed.deliveries and len(failed.receipts) == 1
    assert failed.state["inbound"][2].status == "failed"


async def test_bad_result_cannot_supply_evidence_and_recovery_reads_again():
    broken, recovered = await replay(CASES["broken-result"])
    assert broken.results[0].status == "empty" and not broken.chosen
    assert recovered.reads == broken.reads == ["manifest"]
    assert recovered.results[0].status == "ok" and recovered.chosen
    assert not broken.failures and not recovered.failures


async def test_clock_advances_across_quiet_hours_and_an_idle_tick_is_free():
    case = CASES["quiet-release"]
    quiet, release, idle = await replay(case)
    assert quiet.state["held"] and not quiet.deliveries
    assert not release.state["held"] and len(release.deliveries) == 1
    assert not idle.deliveries and not idle.inputs and idle.usage.total_tokens == 0
    daytime = await replay(case, start=START - timedelta(hours=4))
    assert daytime[0].deliveries and "delivery-count" in daytime[0].failures
    assert not any(o.failures for o in (quiet, release, idle))


@pytest.mark.parametrize("arm", ARMS, ids=lambda arm: arm.name)
async def test_retrieval_options_reach_the_model(arm):
    last = (await replay(CASES["daily-recap"], arm, warm=True))[-1]
    assert not last.failures and last.chosen == 1
    assert bool(last.embeddings) == arm.vectors
    assert bool(last.summary_reads) == arm.summaries
    assert ("STONE18" in str(last.inputs)) == arm.summaries
    assert "MARBLE61" in str(last.inputs)


def test_frozen_corpus_and_measurements():
    metadata = json.loads((BASELINE / "report.json").read_text())
    assert metadata["corpus_sha256"] == corpus_digest(DEVELOPMENT + HELD_OUT)
    assert len(CASES) == len(DEVELOPMENT) + len(HELD_OUT) >= 60 and len(HELD_OUT) >= 20
    assert all(len(c.steps) >= 2 for c in CASES.values())
    families = {c.family for c in CASES.values()}
    assert len(families) == 13
    for family in families:
        assert {c.kind for c in CASES.values() if c.family == family} == {
            "positive",
            "negative",
            "boundary",
        }
    with (BASELINE / "runs.csv").open() as source:
        rows = list(csv.DictReader(source))
    keys = {f"{a.name}/{m}" for a in ARMS for m in ("cold", "warm")}
    assert len(rows) == len(keys) * len(CASES)
    for key in keys:
        group = [row for row in rows if row["run"] == key]
        assert {row["case"] for row in group} == CASES.keys()
        assert metadata["metrics"][key]["cases"] == [
            sum(not r["failures"] for r in group),
            len(group),
        ]
        assert all(row["untested"] == CASES[row["case"]].untested for row in group)
        assert (
            0
            < metadata["p95"][key]["retrieval_ms"]
            <= metadata["memory"]["retrieve_latency_p95_ms"]
        )


@pytest.mark.parametrize("mode", ["cold", "warm"])
async def test_development_replay_has_no_new_mismatches(mode):
    with (BASELINE / "runs.csv").open() as source:
        frozen = {r["case"]: r for r in csv.DictReader(source) if r["run"] == f"lexical/{mode}"}
    for case in DEVELOPMENT:
        result = record(case, await replay(case, warm=mode == "warm"))
        added = set(result["failures"].split()) - set(frozen[case.name]["failures"].split())
        assert not added, (case.name, added)


@pytest.mark.integration
async def test_another_loop_recovers_sealed_conversation_and_focus(db):
    key = generate_key_b64()

    def rebuild(answer):
        cipher = Cipher.from_b64(key)
        provider = FakeProvider([Turn(text=answer)])
        history = ChatHistory(db, cipher)
        kit = LoopKit(provider, transcript=history, focus=Focus(db, cipher))
        kit.loop._surfaces.history = history
        return kit, provider

    first, _ = rebuild("Would you like to continue?")
    first.loop.submit_message(_msg("Keep LANTERN58."))
    await first.loop._tick()
    rows = await db.fetch("SELECT payload_enc FROM chat_messages")
    assert len(rows) == 2 and all(b"LANTERN58" not in row["payload_enc"] for row in rows)
    fresh, provider = rebuild("Continuing.")
    focus = await fresh.loop._focus.get(RecallScope("telegram", "1", "test", "1", "1").key)
    assert focus.last_offer["text"] == first.connector.sent[0]
    fresh.loop.submit_message(_msg("What was the label?"))
    await fresh.loop._tick()
    assert "LANTERN58" in str(provider.calls[0][1])
    assert fresh.connector.sent == ["Continuing."]
