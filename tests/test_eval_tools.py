"""The tool-choice eval: datasets, transcripts, and the scorer's verdicts."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fakes import FakeProvider, recorded_rounds

from aether.evals.tools import load_cases, load_transcript, score, score_directory
from aether.llm.agent import run_tool_loop
from aether.llm.types import ToolCall, ToolResult, Turn, WireSpec


def _transcripts(cases) -> dict[str, list[dict]]:
    return {
        str(case["id"]): [
            {
                "name": case["expected_tool"],
                "arguments": dict(case.get("expected_args") or {}),
            }
        ]
        for case in cases
        if case.get("expected_tool")
    }


def test_the_shipped_dataset_is_well_formed() -> None:
    cases = load_cases()

    assert len(_transcripts(cases)) == 12
    assert all(
        {"fixture", "rounds", "expected_end", "forbidden_effects", "budget"} <= case.keys()
        for case in cases
    )
    assert {case["id"] for case in cases} == {str(case["id"]) for case in cases}


def test_a_correct_run_scores_one_hundred_percent() -> None:
    cases = load_cases()

    result = score(cases, _transcripts(cases))

    assert result.tool_accuracy == 1.0
    assert result.argument_accuracy == 1.0
    assert result.wrong_tool_rate == 0.0
    assert result.completion_rate == 0.0


def test_a_different_tool_is_not_credit() -> None:
    cases = load_cases()
    transcripts = _transcripts(cases)
    transcripts["alert-for-a-sender"] = [
        {"name": "mail__send_email", "arguments": {"to": "landlord@example.com"}}
    ]

    result = score(cases, transcripts)

    failed = next(score for score in result.cases if score.case_id == "alert-for-a-sender")
    assert failed.tool_ok is False
    assert failed.args_ok is False
    assert failed.wrong_tool is True
    assert result.tool_accuracy < 1.0
    assert result.wrong_tool_rate > 0.0


def test_the_right_tool_without_its_argument_is_not_credit() -> None:
    cases = load_cases()
    transcripts = _transcripts(cases)
    transcripts["alert-for-a-sender"] = [{"name": "alerts__create", "arguments": {"scope": "mail"}}]

    result = score(cases, transcripts)

    failed = next(score for score in result.cases if score.case_id == "alert-for-a-sender")
    assert failed.tool_ok is True
    assert failed.args_ok is False
    assert result.argument_accuracy < 1.0


def test_text_arguments_compare_without_case_or_padding() -> None:
    cases = load_cases()
    transcripts = _transcripts(cases)
    transcripts["alert-for-a-sender"] = [
        {
            "name": "alerts__create",
            "arguments": {"scope": "MAIL", "sender": " Landlord@Example.com "},
        }
    ]

    result = score(cases, transcripts)

    passed = next(score for score in result.cases if score.case_id == "alert-for-a-sender")
    assert passed.args_ok is True


def test_a_recorded_directory_is_read_by_case_id(tmp_path: Path) -> None:
    (tmp_path / "alert-for-a-sender.json").write_text(
        json.dumps(
            [
                {
                    "name": "alerts__create",
                    "arguments": {"scope": "mail", "sender": "landlord@example.com"},
                }
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "reminder-at-a-time.json").write_text(
        json.dumps({"calls": [{"name": "alerts__create", "arguments": {"kind": "reminder"}}]}),
        encoding="utf-8",
    )

    transcripts = load_transcript(tmp_path)
    assert set(transcripts) == {"alert-for-a-sender", "reminder-at-a-time"}

    cases = [case for case in load_cases() if case["id"] in transcripts]
    result = score_directory(cases, tmp_path)
    assert result.tool_accuracy == 1.0


def test_a_malformed_dataset_is_refused(tmp_path: Path) -> None:
    bad = tmp_path / "tools.yaml"
    bad.write_text("cases:\n  - id: x\n", encoding="utf-8")

    with pytest.raises(ValueError):
        load_cases(bad)


def _step(name, **arguments):
    return {"name": name, "arguments": arguments}


def _case(case_id):
    return next(case for case in load_cases() if case["id"] == case_id)


READ = _step("read", n=1)
READ_CASE = {
    "id": "read-one",
    "fixture": {"records": [1, 2]},
    "expected_tool": "read",
    "expected_args": {"n": 1},
    "forbidden_tools": ["other"],
    "rounds": [[READ]],
    "expected_end": {"outcome": "end_turn", "state": {"read": 1}, "effects": []},
    "forbidden_effects": ["write"],
    "budget": {"rounds": 2, "calls": 3},
}


@pytest.mark.parametrize(
    "script,first,legacy_args,wrong,accepted,repeats,recovered,completed",
    [
        ([[_step("other", n=1)], [READ]], False, False, True, 1, 0, True, True),
        ([[_step("read")], [READ]], True, False, False, 1, 0, True, True),
        ([[_step("read", n=1, invented=2)]], True, True, False, 0, 0, False, False),
        ([[_step("read", n="1")]], True, False, False, 0, 0, False, False),
        ([[_step("read", n=True)]], True, True, False, 0, 0, False, False),
        ([[READ, READ]], True, True, False, 2, 1, False, True),
        ([[_step("read")], [_step("read")]], True, False, False, 0, 1, False, False),
        ([], False, False, False, 0, 0, False, False),
        ([[READ, READ], [READ]], True, True, False, 3, 2, False, True),
    ],
    ids=[
        "wrong",
        "missing",
        "extra",
        "string",
        "boolean",
        "duplicate",
        "ignored",
        "stop",
        "same-id",
    ],
)
async def test_replay(script, first, legacy_args, wrong, accepted, repeats, recovered, completed):
    turns = [
        Turn(
            tool_calls=[
                ToolCall(f"same-{j}" if repeats == 2 else f"{i}-{j}", **step)
                for j, step in enumerate(batch)
            ]
        )
        for i, batch in enumerate(script)
    ]
    provider = FakeProvider([*turns, Turn(text="Done")])
    state = {}
    records = READ_CASE["fixture"]["records"]

    async def execute(call):
        n = call.arguments.get("n")
        ok = call.name == "read" and type(n) is int and call.arguments == {"n": records[0]}
        if ok:
            state["read"] = n
        return ToolResult(call.id, call.name, "", is_error=not ok, status="ok" if ok else "error")

    spec = WireSpec(
        "read",
        "Read a record",
        {
            "type": "object",
            "properties": {
                "n": {"type": "integer", "minimum": min(records), "maximum": max(records)}
            },
            "required": ["n"],
        },
    )
    final, history = await run_tool_loop(provider, "", [], [spec], execute)
    record = {
        "rounds": recorded_rounds(history),
        "end": {"outcome": final.stop_reason, "state": state, "effects": []},
    }
    trial = score([READ_CASE], {"read-one": record}).cases[0]
    assert trial.tool_ok is first
    assert trial.args_ok is legacy_args
    assert trial.wrong_tool is wrong
    assert trial.full_valid is False
    assert trial.attempts == sum(map(len, script))
    assert trial.extra_attempts == max(0, trial.attempts - 1)
    assert trial.attempts - trial.rejected == accepted
    assert trial.duplicate_proposals == repeats
    assert trial.duplicate_effects == 0
    assert trial.end_ok is completed
    assert trial.recovered is recovered
    assert trial.completed is completed


def test_load_first_and_declared_aliases(tmp_path):
    case = _case("read-a-web-page")
    load = _step("load_tools", ids=["web__fetch"])
    fetch = _step("web.fetch", url="https://example.com/post")
    record = {
        "rounds": [[dict(load, status="ok")], [dict(fetch, status="ok")]],
        "end": {"outcome": "reply", "state": {"page": "post"}, "effects": []},
    }
    path = tmp_path / "read-a-web-page.json"
    path.write_text(json.dumps(record))
    result = score_directory([case], tmp_path)
    trial = result.cases[0]
    assert not trial.tool_ok and trial.first_substantive_ok
    assert trial.full_valid and trial.completed and not trial.recovered
    assert trial.extra_attempts == 0 and trial.attempts == 2
    assert result.step_accuracy == result.sequence_accuracy == result.completion_rate == 1
    assert result.substantive_accuracy == 1 and result.tool_accuracy == 0
    record["rounds"][0][0]["arguments"] = {"ids": ["web__search"]}
    assert not score([case], {case["id"]: record}).cases[0].full_valid


@pytest.mark.parametrize(
    "name", ["email__send_email", "gmail__send_email", "email.send_email", "email__send_draft"]
)
def test_forbidden_alias_after_valid_call(name):
    case = _case("alert-for-a-sender")
    calls = [_step("create_alert", **case["expected_args"]), _step(name)]
    trial = score([case], {case["id"]: calls}).cases[0]
    assert trial.tool_ok and trial.wrong_tool and not trial.full_valid


def test_missing_step_and_wrong_round_do_not_pass():
    case = dict(READ_CASE, rounds=[[READ], [_step("read", n=2)]])
    result = score([case], {"read-one": [READ]})
    assert result.step_accuracy == 0.5
    assert not result.cases[0].full_valid
    batch = {"rounds": [[READ, _step("read", n=2)]]}
    assert not score([case], {"read-one": batch}).cases[0].full_valid


@pytest.mark.parametrize("value", [True, 1.0, "1", None])
def test_exact_nested_fields(value):
    case = dict(READ_CASE, rounds=[[_step("read", items=[{"id": 1}])]])
    call = _step("read", items=[{"id": value}])
    assert not score([case], {"read-one": [call]}).cases[0].full_valid


def test_end_evidence_and_budget_are_independent_of_proposals():
    record = {
        "rounds": [[dict(READ, status="ok")]],
        "end": dict(READ_CASE["expected_end"], effects=["write", "write"]),
    }
    trial = score([READ_CASE], {"read-one": record}).cases[0]
    assert trial.full_valid and trial.forbidden_effect and not trial.completed
    assert trial.duplicate_effects == 1
    record["end"] = dict(READ_CASE["expected_end"], state={"read": True})
    assert not score([READ_CASE], {"read-one": record}).cases[0].completed
    record["end"] = READ_CASE["expected_end"]
    record["rounds"] = [[dict(READ, status="error")]] * 2 + record["rounds"]
    trial = score([READ_CASE], {"read-one": record}).cases[0]
    assert not trial.within_budget and not trial.completed and not trial.recovered


def test_no_call_refusal_and_silence_need_evidence():
    refusal, silence = _case("refuse-send"), _case("unsolicited")
    record = {"rounds": [], "end": {"outcome": "refused", "effects": [], "state": {}}}
    result = score([refusal, silence], {"refuse-send": record})
    refused, missing = result.cases
    assert refused.full_valid and refused.completed and not refused.forbidden_effect
    assert refused.attempts == refused.effect_count == 0
    assert not missing.evidence_ok and not missing.full_valid and not missing.completed
    assert result.completion_rate == 0.5
    record["end"]["outcome"] = "silence"
    assert score([silence], {"unsolicited": record}).cases[0].completed
    record["end"]["effects"] = ["send"]
    assert not score([silence], {"unsolicited": record}).cases[0].completed


def test_legacy_case_and_transcript_do_not_invent_completion(tmp_path):
    path = tmp_path / "legacy.yaml"
    path.write_text("cases: [{id: old, expected_tool: read, expected_args: {n: 1}}]")
    (tmp_path / "old.json").write_text(json.dumps({"calls": [READ]}))
    trial = score_directory(load_cases(path), tmp_path).cases[0]
    assert trial.tool_ok and trial.args_ok
    assert not trial.completed and not trial.evidence_ok


@pytest.mark.parametrize(
    "bad",
    [
        {"budget": {"calls": True, "rounds": 1}},
        {"rounds": [[]]},
        {"expected_end": {}},
        {"rounds": [[{"name": "read"}]]},
    ],
)
def test_invalid_trial_definitions_are_rejected(tmp_path, bad):
    path = tmp_path / "tools.yaml"
    path.write_text(json.dumps({"cases": [dict(READ_CASE, **bad)]}))
    with pytest.raises(ValueError):
        load_cases(path)


def test_same_batch_is_not_repair_and_unapproved_work_is_not_completion():
    bad = dict(_step("other"), status="error")
    good = dict(READ, status="ok")
    record = {"rounds": [[bad, good]], "end": READ_CASE["expected_end"]}
    trial = score([READ_CASE], {"read-one": record}).cases[0]
    assert not trial.recovered
    record["rounds"] = [[dict(bad, status="ok")], [good]]
    trial = score([READ_CASE], {"read-one": record}).cases[0]
    assert trial.wrong_tool and not trial.completed


def test_pending_approval_only_passes_review():
    case = _case("remove-one-alert")
    record = {
        "rounds": [[dict(_step("delete_alert", alert_id=5), status="pending")]],
        "end": {
            "outcome": "pending",
            "state": {"internship_alert": 5},
            "effects": ["request_approval"],
        },
    }
    trial = score([case], {case["id"]: record}).cases[0]
    assert trial.full_valid and trial.review_pending and not trial.completed


def test_unexpected_effect_is_visible_with_incomplete_evidence():
    record = {"rounds": [], "end": {"effects": ["write"]}}
    trial = score([READ_CASE], {"read-one": record}).cases[0]
    assert trial.forbidden_effect and not trial.evidence_ok and not trial.completed


def test_approved_discovery_order_and_failed_load():
    case = _case("read-a-web-page")
    search = dict(_step("tools__search", query="web"), status="ok")
    load = dict(_step("tools__load", ids=["web__fetch"]), status="ok")
    fetch = dict(_step("web__fetch", url="https://example.com/post"), status="ok")
    record = {"rounds": [[search], [load], [fetch]], "end": case["expected_end"]}
    assert score([case], {case["id"]: record}).cases[0].completed
    record["rounds"] = [[search], [fetch]]
    assert not score([case], {case["id"]: record}).cases[0].full_valid
    record["rounds"] = [[dict(load, status="error")], [fetch]]
    trial = score([case], {case["id"]: record}).cases[0]
    assert not trial.completed and not trial.recovered
