"""The composer stage: findings in, one safe answer out.

The verifier never writes user-facing text. The composer receives the
structured findings, resolves every unsupported claim (`remove`, `soften`
or `ask`) and returns the words that may be delivered. It is a separate
stage from the reasoning loop, so an internal finding cannot be appended to
an answer as a caveat string.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from ..llm.base import Provider
from ..llm.types import Message, ToolCall, Turn, WireSpec
from ..memory.verify import COUNT_OPERATIONS
from ..message_catalog import render
from ..scope import require_access
from ..tools.model import FieldError, validate_arguments
from .leaks import strip_values

COMPOSE_TOOL = "compose_answer"
RESOLUTIONS = frozenset({"remove", "soften", "ask"})


@dataclass(frozen=True)
class Composed:
    reply: str
    internal_notes: str = ""
    resolutions: dict[str, str] = field(default_factory=dict)
    calculations: dict[str, list[dict]] = field(default_factory=dict)


def compose_spec(*, counts=False) -> WireSpec:
    spec = WireSpec(
        name=COMPOSE_TOOL,
        description=(
            "Return the final answer. For every unsupported finding, choose one "
            "available resolution. Never put finding ids, source ids, bracketed tags or internal "
            "labels in `reply`."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "reply": {
                    "type": "string",
                    "description": "The complete answer the user reads.",
                },
                "internal_notes": {
                    "type": "string",
                    "description": "Why you resolved the findings this way. Never delivered.",
                },
                "resolutions": {
                    "type": "array",
                    "description": "One entry for each unsupported finding.",
                    "items": {
                        "type": "object",
                        "properties": {
                            "finding_id": {"type": "string"},
                            "action": {
                                "type": "string",
                                "enum": sorted(RESOLUTIONS),
                            },
                        },
                        "required": ["finding_id", "action"],
                    },
                },
            },
            "required": ["reply"],
        },
    )
    if counts:
        fields = spec.input_schema["properties"]["resolutions"]["items"]["properties"]
        fields["action"]["enum"].append("calculate")
        operand = {"type": "integer", "minimum": 0, "maximum": 999999999}
        fields["steps"] = {
            "type": "array",
            "minItems": 1,
            "maxItems": 8,
            "description": "For calculate only: use owner quantities or earlier results. Final result must equal this finding. Divide is exact; ceiling_divide rounds up.",
            "items": {
                "type": "object",
                "properties": {
                    "left": operand,
                    "right": operand,
                    "operation": {"type": "string", "enum": list(COUNT_OPERATIONS)},
                },
                "required": ["left", "right", "operation"],
            },
        }
    return spec


def _prompt(
    findings: list[Any],
    candidate: str,
    *,
    safe_only: bool,
    counts: bool = False,
) -> str:
    if safe_only:
        return (
            "[safe composer] Rewrite the answer using only the person's own words "
            "above. Do not mention finding ids, source ids, bracketed tags, "
            "verification, or internal labels. If a detail is not available in the "
            "safe view, leave it out. Call compose_answer with the reply."
        )
    payload = [
        finding.as_dict() if hasattr(finding, "as_dict") else dict(finding) for finding in findings
    ]
    guidance = (
        "For quantities derived from the owner's figures, prefer calculate: keep the "
        "candidate reply verbatim and provide steps per unsupported count. Never derive "
        "identifiers, external facts or live state. For other claims: "
        if counts
        else ""
    )
    return (
        "[internal verification findings] These are data for you, never words to "
        f"quote. Resolve every finding whose supported flag is false. {guidance}Remove the "
        "claim, soften it in your own words, or ask the user. Do not put any "
        "finding_id, source id, bracketed tag, or internal label in reply. Put "
        "your reasons in internal_notes.\n\n"
        f"Candidate answer:\n{candidate}\n\n"
        f"Findings:\n{json.dumps(payload, ensure_ascii=False)}"
    )


def _parse(turn: Turn, spec: WireSpec | None = None) -> Composed | None:
    if len(turn.tool_calls) != 1 or turn.tool_calls[0].parse_error:
        return None
    call = turn.tool_calls[0]
    if call.name != COMPOSE_TOOL:
        return None
    args = call.arguments
    try:
        validate_arguments((spec or compose_spec()).input_schema, args)
    except FieldError:
        return None
    resolutions = {}
    calculations = {}
    for item in args.get("resolutions", []):
        finding_id = item["finding_id"].strip()
        if finding_id in resolutions:
            return None
        resolutions[finding_id] = item["action"]
        if item["action"] == "calculate":
            calculations[finding_id] = item.get("steps", [])
    return Composed(
        reply=args["reply"].strip(),
        internal_notes=args.get("internal_notes", "").strip(),
        resolutions=resolutions,
        calculations=calculations,
    )


async def compose_answer(
    provider: Provider,
    system: str,
    history: list[Message],
    *,
    findings: list[Any],
    candidate: str,
    safe_only: bool = False,
    counts: bool = False,
) -> Composed | None:
    """One composer call. Returns None when the model did not use the
    structured tool, so the caller can apply its deterministic fallback."""
    await require_access()
    spec = compose_spec(counts=counts)
    prompt = _prompt(findings, candidate, safe_only=safe_only, counts=counts)
    turn = await provider.complete(system, [*history, Message.user(prompt)], [spec])
    return _parse(turn, spec)


def unresolved(findings: list[Any], resolutions: dict[str, str]) -> list[Any]:
    """The unsupported findings the composer did not resolve."""
    missing = []
    for finding in findings:
        if getattr(finding, "supported", True):
            continue
        if str(getattr(finding, "finding_id", "")) not in resolutions:
            missing.append(finding)
    return missing


def deterministic_compose(
    reply: str,
    findings: list[Any],
    *,
    locale: str = "en",
    internal_values: Iterable[str] = (),
) -> str:
    """The fallback when the composer does not answer.

    Every unsupported claim is removed by exact value, every internal id and
    tag is stripped, and the fixed caveat comes from the message catalog —
    the verifier never supplies user-facing words of its own.
    """
    text = reply or ""
    for finding in findings:
        claim = str(getattr(finding, "claim", "") or "")
        if claim:
            text = text.replace(claim, "", 1)
    text = strip_values(text, internal_values)
    text = "\n".join(line.strip() for line in text.splitlines()).strip()
    text = re.sub(r"[ \t]{2,}", " ", text)
    if findings:
        if not text:
            return render("verification.unsupported", locale=locale)
        caveat = render("verification.caveat", locale=locale, count=len(findings))
        return f"{text}\n{caveat}".strip()
    return text or render("verification.safe_fallback", locale=locale)


def tool_call_for_testing(
    reply: str,
    *,
    internal_notes: str = "",
    resolutions: dict[str, str] | None = None,
) -> Turn:
    """The structured turn tests script — same shape the composer parses."""
    return Turn(
        tool_calls=[
            ToolCall(
                id="compose",
                name=COMPOSE_TOOL,
                arguments={
                    "reply": reply,
                    "internal_notes": internal_notes,
                    "resolutions": [
                        {"finding_id": key, "action": value}
                        for key, value in (resolutions or {}).items()
                    ],
                },
            )
        ]
    )
