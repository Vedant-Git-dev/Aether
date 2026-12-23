"""The citation verifier: every memory claim checked against its source.

A packed chunk is only useful if the answer built on it can be checked.
This pass reads a finished reply against the chunks the turn actually
retrieved and records four kinds of claim:

  - **ids**: `[E123]` and whether event 123 was in the pack (the model
    wrote an id it never saw);
  - **quotes**: text inside quotation marks and whether it appears in a
    cited chunk — a "quote" the model composed cannot be passed off as
    the user's words;
  - **dates and numbers**: an absolute date or a long number and whether it
    appears in a chunk — the typical way a hallucinated deadline or amount
    slips in.

The verifier returns data only. It never writes user-facing text and never
appends a caveat to an answer; the composer resolves each unsupported claim
and the message catalog owns the fixed words. Keeping the two apart is what
stops internal verification language from reaching the person.
"""

from __future__ import annotations

import operator
import re
from dataclasses import dataclass
from string import punctuation
from typing import Any

from .enrich import clock_readings

_ID_RE = re.compile(r"\[({?[EP]?)(\d+)(?:[^\]\d]*)\]")
_EXACT_NUMBER_RE = re.compile(r"\b\d+(?:[.,]\d+)*\b")
_EXACT_QUOTE_RE = re.compile(r'["“]([^"”]+)["”]')
_QUOTED_RE = re.compile(r'"([^"]{8,})"')
_DATE_RE = re.compile(
    r"\b("
    r"\d{4}-\d{2}-\d{2}"  # 2026-11-03
    r"|\d{1,2}/\d{1,2}(?:/\d{2,4})?"  # 3/11, 03/11/26
    r"|\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{2,4}"  # 3 Nov 2026
    r"|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},\s*\d{4}"  # Nov 3, 2026
    r")\b",
    re.IGNORECASE,
)
_NUMBER_RE = re.compile(r"\b(?:\d+(?:[.,]\d+)+|\d{3,})\b")


@dataclass(frozen=True)
class SourceSpan:
    kind: str
    text: str
    reason: str
    partial: bool = False
    locator: str = ""


@dataclass(frozen=True)
class Violation:
    """One claim the pack cannot support."""

    kind: str  # id | quote | date | number
    span: str
    detail: str


@dataclass(frozen=True)
class Finding:
    """One claim the verifier checked, as data.

    `finding_id` is the internal identity of this finding; `source_ids` are
    the packed events that support it (empty when nothing does). A finding
    never carries user-facing text — the composer decides what to do with
    it, and the leak guard blocks any of these values from being echoed.
    """

    finding_id: str
    kind: str  # id | quote | date | number
    claim: str
    supported: bool
    source_ids: tuple[int, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "finding_id": self.finding_id,
            "kind": self.kind,
            "claim": self.claim,
            "supported": self.supported,
            "source_ids": list(self.source_ids),
        }


# Only explicit, bounded calculations. Neither guessed operands nor a result
# elsewhere in the answer can establish the truth of an equation.
_QUANTITY = r"(?:[01]?\d|2[0-3]):[0-5]\d|(?:0|[1-9]\d{0,8})"
_EQUATION = re.compile(
    rf"(?<![\w:.,+−-])[$€£]?({_QUANTITY})\s*([+×*−-])\s*[$€£]?({_QUANTITY})"
    rf"(?:\s*min(?:utes?)?)?\s*=\s*[$€£]?({_QUANTITY})(?![\w:]|[.,]\d)"
)
_COUNTS = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
    "eleven",
    "twelve",
]


_OPERAND = re.compile(r"(?<![\w:])(?:\d{1,2}:\d{2}|\d+(?:[.,]\d+)*)(?![\w:])")


def _operands(inputs: list[str], *, afternoon=None) -> set[str]:
    known = set()
    for source in inputs:
        clocks = {m.start(): (m, clock) for m, clock in clock_readings(source)}
        known.update(m.group() for m in _OPERAND.finditer(source) if m.start() not in clocks)
        for match, clock in clocks.values():
            if clock is None:
                continue
            hour, minute = clock
            known.update((f"{hour}:{minute:02}", f"{hour:02}:{minute:02}"))
            # A difference can also be written on the same 12-hour face.
            # Keep this separate from proof of an absolute time. Never
            # shift an explicit morning time into the afternoon.
            if afternoon is not None:
                if 12 < hour <= 23:
                    afternoon.add(f"{hour - 12}:{minute:02}")
                elif (
                    0 < hour < 12
                    and match.group()[-1].isdecimal()
                    and not match.group().startswith("0")
                ):
                    afternoon.add(match.group())
        words = {word.strip(punctuation) for word in source.lower().split()}
        known.update(str(i) for i, word in enumerate(_COUNTS) if word in words)
    return known


def calculation_body(reply: str, failures: list[Finding]) -> str:
    """Suggest working to recheck, never transfer proof to a prose claim."""
    if len(failures) != 1 or failures[0].kind != "number":
        return ""
    body, _, recap = reply.strip().rpartition("\n\n")
    if not body or "\n" in recap or "=" in recap:
        return ""
    expression = body.translate(str.maketrans("/÷", "**"))
    if any(m.group(4) == failures[0].claim for m in _EQUATION.finditer(expression)):
        return body.rstrip()
    return ""


def itemized_equation(reply: str, failures: list[Finding]) -> str:
    """Suggest only the arithmetic, never the surrounding claims, for rechecking."""
    items, _, last = reply.strip().rpartition("\n")
    if not items or "=" in items or any(f.kind != "number" for f in failures):
        return ""
    expression = last.rpartition(":")[2].strip()
    if not expression or expression.count("=") != 1:
        return ""
    inputs = {m.group() for m in _OPERAND.finditer(expression.partition("=")[0])}
    if any(f.claim not in inputs for f in failures):
        return ""
    # Require the complete line after the label to be an equation, not
    # arbitrary text containing one. The caller rechecks the arithmetic.
    if _EQUATION.fullmatch(expression):
        return expression
    for _, (terms, _, answer) in _chains(expression):
        if expression[: terms[0].start()] in ("", "£", "$", "€") and answer.end() == len(
            expression
        ):
            return expression
    return ""


def linked_working(operations: str, final: str) -> str:
    """Propose equations from an operation-only repair for independent rechecking."""
    lines = operations.strip().splitlines()
    if len(lines) < 2 or "=" in operations:
        return ""
    result = final
    equations = []
    for line in reversed(lines):
        equation = f"{line.strip()} = {result}"
        match = _EQUATION.fullmatch(equation.translate(str.maketrans("/÷", "**")))
        if not match:
            return ""
        equations.append(equation)
        result = match.group(1)
    return "\n".join(reversed(equations))


def calculation_inputs(reply, findings, passages, owner_input):
    """Only repair bare counts in an owner-only answer, never source claims."""
    if not findings or any(f.kind != "number" or not f.claim.isdecimal() for f in findings):
        return set()
    if any(symbol in reply for symbol in "=:") or any(
        span.kind != "Earlier request" or span.partial for span in passages.values()
    ):
        return set()
    return _operands([owner_input, *(span.text for span in passages.values())])


COUNT_OPERATIONS = {
    "add": operator.add,
    "subtract": operator.sub,
    "multiply": operator.mul,
    "divide": lambda a, b: a // b if b and not a % b else None,
    "ceiling_divide": lambda a, b: -(-a // b) if b else None,
}


def proves_count(finding, steps, operands):
    """Replay one bounded derivation. Its result never enters the source corpus."""
    known = operands.copy()
    if not steps or not known or finding.kind != "number":
        return False
    for step in steps:
        a, b = int(step["left"]), int(step["right"])
        if str(a) not in known or str(b) not in known:
            return False
        result = COUNT_OPERATIONS[step["operation"]](a, b)
        if result is None or not 0 <= result < 10**9:
            return False
        known.add(str(result))
    return str(result) == finding.claim


def _chains(sentence: str):
    """Index longer expressions by result so a binary suffix cannot prove them."""
    terms, operators = [], []
    for token in _OPERAND.finditer(sentence):
        if terms:
            gap = sentence[terms[-1].end() : token.start()].strip().rstrip("$€£").strip()
            if gap == "=":
                if len(terms) > 2:
                    yield token.start(), (terms, operators, token)
                terms, operators = [], []
                continue
            if gap in ("+", "-", "−", "*", "×", "/", "÷"):
                operators.append(gap)
            else:
                terms, operators = [], []
        terms.append(token)


def _valid_sum(terms, operators, result, known):
    expression = result.string[max(0, terms[0].start() - 1) : result.end()]
    if len(set(expression).intersection("£€$")) > 1:
        return False
    numbers = [term.group() for term in terms]
    if not all(n in known and n.isdecimal() and len(n) <= 9 for n in numbers):
        return False
    total = int(numbers[0])
    for op, token in zip(operators, numbers[1:], strict=True):
        if op not in ("+", "-", "−"):
            return False
        total += int(token) if op == "+" else -int(token)
    return 0 <= total < 10**9 and str(total) == result.group()


def _calculations(sentence: str, known: set[str], afternoon: set[str]) -> dict[int, bool]:
    """Validate whole-number equations and same-day clock arithmetic.

    Bind support to positions, not values. Only validated results enter
    the caller's set of operands for equations with the same citations.
    """

    def value(token):
        if ":" not in token:
            return int(token)
        hours, minutes = token.split(":")
        return int(hours) * 60 + int(minutes)

    checks = {}
    periods = {
        m.start(): clock for m, clock in clock_readings(sentence) if not m.group()[-1].isdecimal()
    }
    # Multiplicative operators share one grammar. Keep the original glyph
    # and offsets for evaluation and positional claim binding.
    expression = sentence.translate(str.maketrans("/÷", "**"))
    binary = {m.start(4): m for m in _EQUATION.finditer(expression)}
    chains = dict(_chains(sentence))
    for offset in sorted(binary.keys() | chains.keys()):
        if offset in chains:
            terms, operators, answer = chains[offset]
            valid = offset not in periods and _valid_sum(terms, operators, answer, known)
            if valid:
                known.add(answer.group())
            for term in (*terms, answer):
                checks[term.start()] = valid
            continue
        match = binary[offset]
        left, _, right, result = match.groups()
        op = sentence[match.start(2)]
        a, b = value(left), value(right)
        clocks = tuple(":" in token for token in (left, right, result))
        valid = left in known and right in known
        if clocks == (True, True, False) and op in ("-", "−"):
            valid |= left in afternoon and right in afternoon
        if offset in periods:
            valid &= clocks[2] and periods[offset] == divmod(value(result), 60)
        if op in ("×", "*"):
            valid &= not any(clocks) and a * b == value(result)
        elif op in ("/", "÷"):
            valid &= not any(clocks) and b != 0 and a == b * value(result)
        elif op == "+":
            valid &= clocks in ((False, False, False), (True, False, True)) and a + b == value(
                result
            )
        else:
            valid &= clocks in (
                (False, False, False),
                (True, True, False),
                (True, False, True),
            ) and a - b == value(result)
        if valid:
            known.add(result)
            if (
                clocks[2]
                and left in afternoon
                and a < 720
                and offset not in periods
                and 60 <= value(result) < 720
            ):
                afternoon.add(result)
        for group in (1, 3, 4):
            for number in _EXACT_NUMBER_RE.finditer(sentence, *match.span(group)):
                checks[number.start()] = valid
    return checks


def find_findings(
    reply: str,
    *,
    chunks_by_event: dict[int, list[str]],
    known_event_ids: set[int],
    extra_corpus: str = "",
    passages: dict[str, SourceSpan] | None = None,
    owner_input: str = "",
    owner_reports: tuple[str, ...] = (),
    conversation_only: bool = False,
) -> list[Finding]:
    """Every claim in a reply, with whether the pack supports it and from
    which source events. This is the structured verifier: it never writes
    user-facing text and never appends to the answer."""
    reply = reply or ""
    spans = {f"E{k}": texts for k, texts in chunks_by_event.items()}
    spans.update({key: [span.text] for key, span in (passages or {}).items()})
    findings: list[Finding] = []
    counter = 0

    def add(kind: str, claim: str, supported: bool, source_ids: tuple[int, ...] = ()) -> None:
        nonlocal counter
        counter += 1
        findings.append(
            Finding(
                finding_id=f"finding-{counter}",
                kind=kind,
                claim=claim,
                supported=supported,
                source_ids=source_ids,
            )
        )

    # A citation binds the claims in its sentence. Never join two chunks
    # into one quote, or count a neighbouring event as supporting this one.
    operands = {}
    for sentence in re.split(r"(?<=[.!?])\s+|\n", reply):
        cited = set()
        for match in _ID_RE.finditer(sentence):
            number = int(match.group(2))
            if match.group(1) == "P":
                key = f"P{number}"
                add("id", match.group(), key in (passages or {}))
            else:
                key = f"E{number}"
                add("id", match.group(), number in known_event_ids, (number,))
            cited.add(key)
        sentence = _ID_RE.sub("", sentence)
        # A standalone, attributed quotation verifies only what the owner
        # reported. Never add these values to the live or citation corpus.
        if owner_reports and not cited and passages is not None:
            quote = re.fullmatch(r'You said: ["“]([^"”]+)["”][.!?]?', sentence.strip(), re.I)
            if quote and any(
                quote.group(1).rstrip(".!?") == statement.strip().rstrip(".!?")
                for report in owner_reports
                for statement in re.split(r"(?<=[.!?])\s+|\n", report)
            ):
                add("quote", quote.group(1), True)
                continue
        calculations = {}
        if passages is not None and "=" in sentence:
            scope = frozenset(cited)
            if scope not in operands:
                inputs = [
                    span.text
                    for key, span in passages.items()
                    if (not cited or key in cited)
                    and span.kind == "Earlier request"
                    and not span.partial
                ]
                if not cited:
                    # Reports can supply operands, never stand-alone facts about
                    # current state or support for unrelated numbers.
                    inputs.extend((owner_input, *owner_reports))
                afternoon = set()
                operands[scope] = _operands(inputs, afternoon=afternoon), afternoon
            calculations = _calculations(sentence, *operands[scope])
        for kind, pattern, check in (
            ("quote", _EXACT_QUOTE_RE if passages is not None else _QUOTED_RE, _quote_supported),
            ("date", _DATE_RE, _date_supported),
            ("number", _EXACT_NUMBER_RE if passages is not None else _NUMBER_RE, _number_supported),
        ):
            matches = pattern.finditer(sentence)
            if kind == "number" and passages is not None:
                matches = _numeric_claims(sentence, matches)
            for match in matches:
                if kind == "number" and any(
                    d.start() <= match.start() < d.end() for d in _DATE_RE.finditer(sentence)
                ):
                    continue
                value = match.group(1).strip() if kind == "quote" else match.group()
                if not value:
                    continue
                if kind == "number" and match.start() in calculations:
                    add(kind, value, calculations[match.start()])
                    continue
                sources = [
                    key
                    for key in (cited or spans)
                    if any(check(value, text) for text in spans.get(key, ()))
                ]
                # A follow-up need not repeat a noun to use the owner's
                # figures. Do not add them to live or cited sources.
                reported = (
                    conversation_only
                    and not cited
                    and kind in ("date", "number")
                    and any(check(value, report) for report in owner_reports)
                )
                supported = (
                    reported
                    or bool(sources)
                    or (
                        (not cited or passages is None)
                        and bool(extra_corpus)
                        and check(value, extra_corpus)
                    )
                )
                add(
                    kind,
                    match.group(),
                    supported,
                    tuple(sorted(int(k[1:]) for k in sources if k.startswith("E"))),
                )

    return findings


def unsupported(findings: list[Finding]) -> list[Finding]:
    return [finding for finding in findings if not finding.supported]


def verify_reply(
    reply: str,
    *,
    chunks_by_event: dict[int, list[str]],
    known_event_ids: set[int],
    extra_corpus: str = "",
) -> list[Violation]:
    """Every unsupported claim in one reply, in a stable order.

    A thin view over `find_findings` for callers that only need the
    unsupported claims. `extra_corpus` is the conversation itself (the
    user's words and the model's earlier replies): quoting the person you
    are talking to is not a memory claim. Citation ids are checked against
    the pack alone.
    """
    details = {
        "id": "event was not in this turn's retrieved memory",
        "quote": "quoted text not found in the pack",
        "date": "date not found in the pack",
        "number": "number not found in the pack",
    }
    return [
        Violation(kind=finding.kind, span=finding.claim, detail=details[finding.kind])
        for finding in find_findings(
            reply,
            chunks_by_event=chunks_by_event,
            known_event_ids=known_event_ids,
            extra_corpus=extra_corpus,
        )
        if not finding.supported
    ]


def _numeric_claims(sentence, matches):
    # Include attached periods even when the number has no trailing word
    # boundary. Never check hour, minute and period independently.
    claims = {match.start(): match for match in matches}
    claims.update((match.start(), match) for match, _ in clock_readings(sentence))
    end = 0
    for start, match in sorted(claims.items()):
        if start >= end:
            yield match
            end = match.end()


def _ungrouped(value: str) -> str:
    """Remove only canonical thousands grouping, never decimal precision or leading zeros."""
    if "," not in value:
        return value
    whole, dot, fraction = value.partition(".")
    digits = whole.replace(",", "")
    if not digits.isascii() or not digits.isdecimal() or digits.startswith("0"):
        return value
    if dot and not fraction.isdecimal():
        return value
    groups = whole.split(",")
    if not 1 <= len(groups[0]) <= 3 or any(len(g) != 3 for g in groups[1:]):
        return value
    return digits + dot + fraction


def _number_supported(value: str, corpus: str) -> bool:
    if not value[-1].isdecimal() or ":" in value:
        for _, clock in clock_readings(value):
            return clock is not None and any(found == clock for _, found in clock_readings(corpus))
        return False
    normalized = _ungrouped(value)
    return any(_ungrouped(m.group()) == normalized for m in _EXACT_NUMBER_RE.finditer(corpus))


def _quote_supported(quote: str, corpus: str) -> bool:
    normalized = _normalize(quote)
    return bool(normalized) and normalized in _normalize(corpus)


_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}
_ISO_RE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_DMY_RE = re.compile(r"\b(\d{1,2})\s+([A-Za-z]{3})[a-z]*\s+(\d{2,4})\b")
_MDY_RE = re.compile(r"\b([A-Za-z]{3})[a-z]*\s+(\d{1,2}),?\s+(\d{4})\b")
_SLASH_RE = re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b")


def _date_supported(value: str, corpus: str) -> bool:
    """A reply date is supported when the pack holds the same calendar day,
    whatever way the two sides spell it: 2026-11-03, 3 Nov 2026 and
    Nov 3, 2026 are one date. A day/month without a year matches any year —
    the pack's own time is the only one under discussion."""
    wanted = _date_key(value)
    if wanted is None:
        return _normalize(value) in _normalize(corpus)
    return any(_keys_agree(wanted, found) for found in _corpus_date_keys(corpus))


def _date_key(value: str) -> tuple[int | None, int, int] | None:
    match = _ISO_RE.search(value)
    if match:
        return int(match.group(1)), int(match.group(2)), int(match.group(3))
    match = _DMY_RE.search(value)
    if match:
        month = _MONTHS.get(match.group(2).lower()[:3])
        if month:
            year = int(match.group(3))
            return (year + 2000 if year < 100 else year, month, int(match.group(1)))
    match = _MDY_RE.search(value)
    if match:
        month = _MONTHS.get(match.group(1).lower()[:3])
        if month:
            return int(match.group(3)), month, int(match.group(2))
    match = _SLASH_RE.search(value)
    if match:
        day, month = int(match.group(1)), int(match.group(2))
        year = int(match.group(3)) if match.group(3) else None
        if year is not None and year < 100:
            year += 2000
        return year, month, day
    return None


def _corpus_date_keys(corpus: str) -> list[tuple[int | None, int, int]]:
    keys: list[tuple[int | None, int, int]] = []
    for pattern in (_ISO_RE, _DMY_RE, _MDY_RE, _SLASH_RE):
        for match in pattern.finditer(corpus):
            key = _date_key(match.group(0))
            if key is not None:
                keys.append(key)
    return keys


def _keys_agree(wanted: tuple[int | None, int, int], found: tuple[int | None, int, int]) -> bool:
    if (wanted[1], wanted[2]) != (found[1], found[2]):
        return False
    if wanted[0] is None or found[0] is None:
        return True
    return wanted[0] == found[0]


def _normalize(value: str) -> str:
    return " ".join(value.lower().split())
