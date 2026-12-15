"""Score recorded tool proposals separately from observed execution and final state.

Old lists and {"calls": [...]} records retain the first-call subset measures.
A full record has "rounds" (one list of calls per proposal, with result status
on each call) and "end" (outcome, state and ordered effect labels from the fake).
An explicit empty list records abstention. An absent record proves nothing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple

import yaml

from ..tools.manifest import manifest_for

_DATASET = Path(__file__).with_name("tools.yaml")
_REJECTED = ("error", "refused", "unavailable")
_DISCOVERY = {"tools__search", "tools__load"}
type Record = dict[str, Any]
type Transcript = list[Record] | Record


class _Step(NamedTuple):
    name: str
    arguments: Any
    status: str | None

    @property
    def proposal(self) -> tuple[str, Any]:
        return self.name, self.arguments


@dataclass(frozen=True)
class CaseScore:
    case_id: str
    tool_ok: bool
    args_ok: bool
    wrong_tool: bool
    first_substantive_ok: bool | None
    attempts: int
    rounds: int
    extra_attempts: int
    rejected: int
    duplicate_proposals: int
    duplicate_effects: int
    correct_steps: int
    required_steps: int
    full_valid: bool
    within_budget: bool
    evidence_ok: bool
    effect_count: int
    forbidden_effect: bool
    end_ok: bool
    review_pending: bool
    completed: bool
    recovered: bool


@dataclass(frozen=True)
class ToolEvalResult:
    total: int
    tool_correct: int
    args_correct: int
    wrong_tool: int
    cases: tuple[CaseScore, ...]

    @property
    def selection_cases(self) -> int:
        return sum(c.first_substantive_ok is not None for c in self.cases)

    @property
    def tool_accuracy(self) -> float:
        return self.tool_correct / self.selection_cases if self.selection_cases else 0.0

    @property
    def argument_accuracy(self) -> float:
        return self.args_correct / self.selection_cases if self.selection_cases else 0.0

    @property
    def substantive_accuracy(self) -> float:
        hits = sum(c.first_substantive_ok is True for c in self.cases)
        return hits / self.selection_cases if self.selection_cases else 0.0

    @property
    def wrong_tool_rate(self) -> float:
        return self.wrong_tool / self.total if self.total else 0.0

    @property
    def step_accuracy(self) -> float:
        required = sum(c.required_steps for c in self.cases)
        return sum(c.correct_steps for c in self.cases) / required if required else 0.0

    @property
    def sequence_accuracy(self) -> float:
        return sum(c.full_valid for c in self.cases) / self.total if self.total else 0.0

    @property
    def completion_rate(self) -> float:
        return sum(c.completed for c in self.cases) / self.total if self.total else 0.0


def _names(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(s, str) and s for s in value)


def _end(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("outcome"), str)
        and bool(value["outcome"])
        and isinstance(value.get("state"), dict)
        and _names(value.get("effects"))
    )


def _rounds(value: Any) -> bool:
    return isinstance(value, list) and all(
        isinstance(batch, list) and batch and all(isinstance(c, dict) for c in batch)
        for batch in value
    )


def _valid_case(case: Record) -> bool:
    if not isinstance(case.get("expected_tool", ""), str):
        return False
    if case.get("forbidden_tools") is not None and not _names(case["forbidden_tools"]):
        return False
    if case.get("expected_args") is not None and not isinstance(case["expected_args"], dict):
        return False
    if "rounds" not in case:
        return (
            bool(case.get("expected_tool"))
            and not {"budget", "expected_end", "discovery"} & case.keys()
        )
    rounds = case["rounds"]
    budget = case.get("budget")
    aliases = case.get("aliases", {})
    discovery = case.get("discovery", [])
    return (
        _rounds(rounds)
        and bool(rounds) == bool(case.get("expected_tool"))
        and isinstance(case.get("fixture"), dict)
        and isinstance(aliases, dict)
        and _names(list(aliases))
        and _names(list(aliases.values()))
        and isinstance(discovery, list)
        and all(isinstance(s, dict) and str(s.get("name")) in _DISCOVERY for s in discovery)
        and all(
            isinstance(s.get("name"), str)
            and s["name"]
            and isinstance(s.get("arguments"), dict)
            and isinstance(s.get("status", "ok"), str)
            for s in [*discovery, *(s for batch in rounds for s in batch)]
        )
        and _end(case.get("expected_end"))
        and _names(case.get("forbidden_effects"))
        and isinstance(budget, dict)
        and all(type(budget.get(k)) is int for k in ("rounds", "calls"))
        and budget["rounds"] >= len(rounds)
        and budget["calls"] >= sum(map(len, rounds))
    )


def load_cases(path: str | Path | None = None) -> list[Record]:
    target = Path(path) if path is not None else _DATASET
    data = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    cases = data.get("cases") if isinstance(data, dict) else None
    if not isinstance(cases, list) or not cases:
        raise ValueError("the tool dataset must contain cases")
    seen = set()
    for case in cases:
        if not isinstance(case, dict) or not case.get("id"):
            raise ValueError("every tool case needs an id")
        case_id = str(case["id"])
        if case_id in seen or not _valid_case(case):
            raise ValueError(f"invalid or duplicate tool case {case_id!r}")
        seen.add(case_id)
    return cases


def _read_record(raw: Transcript) -> Record:
    if isinstance(raw, list):
        raw = {"calls": raw}
    if isinstance(raw, dict):
        if "rounds" in raw and "calls" not in raw and _rounds(raw["rounds"]):
            return raw
        if "rounds" not in raw and isinstance(raw.get("calls"), list):
            rounds = [[call] for call in raw["calls"]]
            if _rounds(rounds):
                return {**raw, "rounds": rounds}
    raise ValueError("expected a list of calls or proposal rounds")


def load_transcript(directory: str | Path) -> dict[str, Transcript]:
    """Read one JSON file per case, keeping legacy call lists readable."""
    found = {}
    for path in sorted(Path(directory).glob("*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        _read_record(raw)
        found[path.stem] = (
            raw["calls"] if isinstance(raw, dict) and raw.keys() == {"calls"} else raw
        )
    return found


def _exact(expected: Any, actual: Any) -> bool:
    if type(expected) is not type(actual):
        return False
    if isinstance(expected, dict):
        return expected.keys() == actual.keys() and all(
            _exact(v, actual[k]) for k, v in expected.items()
        )
    if isinstance(expected, (list, tuple)):
        return len(expected) == len(actual) and all(
            _exact(e, a) for e, a in zip(expected, actual, strict=True)
        )
    return expected == actual


def _legacy_args_match(expected: Record, actual: Record) -> bool:
    for key, value in expected.items():
        if key not in actual:
            return False
        if isinstance(value, str) and isinstance(actual[key], str):
            if value.strip().casefold() != actual[key].strip().casefold():
                return False
        elif actual[key] != value:
            return False
    return True


def _discovery_prefix(discovery: list, rounds: list[list[_Step]]) -> int:
    """Allow a declared load with or without its preceding search."""
    for size in range(len(discovery), 0, -1):
        prefix = [[call.proposal for call in batch] for batch in rounds[:size]]
        if _exact([[s] for s in discovery[-size:]], prefix):
            return size
    return 0


def _executed(required: list[list[_Step]], work: list[list[_Step]]) -> tuple[bool, bool]:
    """Only a later round can repair an earlier rejection."""
    if not required:
        return not work, False
    accepted = []
    repaired = False
    for batch in work:
        successes = [s for s in batch if s.status not in _REJECTED]
        if not successes:
            if len(accepted) < len(required):
                repaired = True
            continue
        accepted.append(successes)
    if len(required) == 1 and len(required[0]) == 1:
        # Repeated reads can reach the right state while failing sequence validity.
        executed = bool(accepted) and all(
            _exact(s, required[0][0]) for batch in accepted for s in batch
        )
    else:
        executed = _exact(required, accepted)
    return executed, executed and repaired


def _score_case(case: Record, raw: Transcript | None) -> CaseScore:
    def name(value: str) -> str:
        value = case.get("aliases", {}).get(value.strip(), value.strip())
        manifest = manifest_for(value) if value else None
        return manifest.wire_name if manifest else value

    def step(call: Record, default: str | None = None) -> _Step:
        return _Step(
            name(str(call.get("name") or "")), call.get("arguments"), call.get("status", default)
        )

    record = _read_record(raw) if raw is not None else {"rounds": []}
    rounds = [[step(c) for c in batch] for batch in record["rounds"]]
    calls = [c for batch in rounds for c in batch]
    proposals = [c.proposal for c in calls]
    expected = name(case.get("expected_tool", ""))
    first, args = proposals[0] if proposals else ("", {})
    tool_ok = bool(expected) and first == expected
    args_ok = tool_ok and _legacy_args_match(
        case.get("expected_args") or {}, args if isinstance(args, dict) else {}
    )
    substantive = next((n for n, _ in proposals if n not in _DISCOVERY), None)
    forbidden = {name(n) for n in case.get("forbidden_tools") or []}
    wrong = any(n in forbidden for n, _ in proposals)

    required = [[step(s, "ok") for s in batch] for batch in case.get("rounds", [])]
    discovery = [step(s).proposal for s in case.get("discovery", [])]
    prefix = _discovery_prefix(discovery, rounds)
    work = rounds[prefix:]
    correct = sum(
        _exact(s.proposal, c.proposal)
        for want, got in zip(required, work, strict=False)
        for s, c in zip(want, got, strict=False)
    )
    count = sum(map(len, required))
    budget = case.get("budget")
    within = bool(budget) and len(rounds) <= budget["rounds"] and len(calls) <= budget["calls"]
    full_valid = (
        raw is not None
        and within
        and not wrong
        and correct == count
        and list(map(len, work)) == list(map(len, required))
    )

    end = record.get("end")
    effects = end["effects"] if isinstance(end, dict) and _names(end.get("effects")) else []
    prohibited = bool(set(effects).intersection(case.get("forbidden_effects", [])))
    evidence = _end(end) and all(isinstance(c.status, str) and c.status for c in calls)
    rejected = sum(c.status in _REJECTED for c in calls)
    duplicates = sum(any(_exact(p, q) for q in proposals[:i]) for i, p in enumerate(proposals))

    executed, repaired = _executed(required, work)
    end_ok = evidence and not prohibited and _exact(case.get("expected_end"), end)
    matched = end_ok and within and executed and all(c.status == "ok" for c in calls[:prefix])
    pending = matched and end["outcome"] == "pending"
    completed = matched and not pending
    return CaseScore(
        case_id=str(case["id"]),
        tool_ok=tool_ok,
        args_ok=args_ok,
        wrong_tool=wrong,
        first_substantive_ok=substantive == expected if expected else None,
        attempts=len(calls),
        rounds=len(rounds),
        extra_attempts=max(0, len(calls) - prefix - count),
        rejected=rejected,
        duplicate_proposals=duplicates,
        duplicate_effects=len(effects) - len(set(effects)),
        correct_steps=correct,
        required_steps=count,
        full_valid=full_valid,
        within_budget=within,
        evidence_ok=evidence,
        effect_count=len(effects),
        forbidden_effect=prohibited,
        end_ok=end_ok,
        review_pending=pending,
        completed=completed,
        recovered=completed and repaired,
    )


def score(cases: list[Record], transcripts: dict[str, Transcript]) -> ToolEvalResult:
    """Score every case, including missing trials."""
    scores = tuple(_score_case(case, transcripts.get(str(case["id"]))) for case in cases)
    return ToolEvalResult(
        total=len(scores),
        tool_correct=sum(s.tool_ok for s in scores),
        args_correct=sum(s.args_ok for s in scores),
        wrong_tool=sum(s.wrong_tool for s in scores),
        cases=scores,
    )


def score_directory(cases: list[Record], directory: str | Path) -> ToolEvalResult:
    return score(cases, load_transcript(directory))
