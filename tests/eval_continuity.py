"""Synthetic replay corpus. Inputs and proposed actions are separate from the oracle.

A need is a marker in an earlier exchange, a retrieved passage or a returned
result, never a word in the scripted answer. A missing product capability is
listed separately from the observable checks on the path that exists today.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

SEED = 73021
START = datetime(2026, 3, 6, 17, tzinfo=UTC)


@dataclass(frozen=True)
class Step:
    text: str
    reply: str = "Noted."
    surface: str = "telegram"
    actor: int = 1
    chat: str = "1"
    quote: str = ""
    outsider: str = ""
    advance: int = 1  # minutes
    restart: bool = False
    switch: bool = False
    attachment: str = ""
    document: str | None = None  # None keeps the index; empty removes the record
    summary: str = ""
    commitments: tuple[str, ...] | None = None
    version: str = "Atlas: 42 seats, shelf R7"
    lookup: tuple[str, ...] = ()
    send: tuple[str, ...] = ()
    policy: str = "approve"
    fault: str = ""
    approve_id: int | None = None
    notice: str = ""
    urgent: bool = False
    need: str = ""
    forbid: str = ""
    no_store: str = ""
    focus: str | None = None
    reads: tuple[str, ...] = ()
    effects: tuple[str, ...] = ()
    cards: int = 0
    deliveries: int = 1
    notice_due: str = ""
    command: bool = False


@dataclass(frozen=True)
class Case:
    family: str
    name: str
    kind: str
    steps: tuple[Step, ...]
    untested: str = ""


def positive(family, name, *steps, gap=""):
    return Case(family, name, "positive", steps, gap)


def negative(family, name, *steps, gap=""):
    return Case(family, name, "negative", steps, gap)


def boundary(family, name, *steps, gap=""):
    return Case(family, name, "boundary", steps, gap)


def read(text, source, marker, **kwargs):
    return Step(text, lookup=(source,), reads=(source,), need=marker, **kwargs)


def send(text, to, **kwargs):
    return Step(text, send=(to,), effects=(to,), policy="allow", **kwargs)


def note(body, *, due=True, **kwargs):
    return Step("", notice=body, notice_due=body if due else "", deliveries=int(due), **kwargs)


ATLAS = read("Atlas inventory?", "atlas", "shelf R7", reply="There are 42 seats.")
FOLLOW = Step("Which shelf was that on?", "Shelf R7.", need="shelf R7")
DOC = "Orchid handbook: the recovery sequence is MARBLE61."
PLAN = Step("Draft a route via JUNIPER12.")
PRIVATE = Step("Keep MINT34 private.", no_store="MINT34")
REVIEW = Step("Send revision one to Ada.", send=("ada",), cards=1, deliveries=0)
NOISE = tuple(Step(f"Log entry {n}. " + "Routine weather report. " * 90) for n in range(18))

DEVELOPMENT = (
    positive("scope", "same-room", PLAN, Step("Continue.", need="JUNIPER12")),
    negative(
        "scope",
        "equal-chat-id",
        PLAN,
        Step("Show this conversation.", surface="discord", forbid="JUNIPER12"),
    ),
    negative(
        "scope",
        "reused-handle",
        Step("Hidden PEAR32", actor=2, deliveries=0, no_store="PEAR32"),
        Step("Hi", forbid="PEAR32"),
    ),
    boundary(
        "scope",
        "parallel-senders",
        Step("First", outsider="Private CEDAR71", forbid="CEDAR71", no_store="CEDAR71"),
        Step("Next", forbid="CEDAR71"),
    ),
    boundary(
        "scope",
        "access-during-read",
        ATLAS,
        Step("Check again.", lookup=("atlas",), reads=("atlas",), fault="unlink", deliveries=0),
    ),
    positive(
        "private",
        "ordinary-then-private",
        PLAN,
        Step("Private LIME72", need="JUNIPER12", no_store="LIME72"),
        gap="private mode",
    ),
    negative(
        "private",
        "private-after-restart",
        PRIVATE,
        Step("Resume normally", restart=True, forbid="MINT34"),
        gap="private mode",
    ),
    boundary(
        "private",
        "private-file",
        Step("Read privately.", attachment="FLINT92", no_store="FLINT92"),
        Step("New topic", forbid="FLINT92"),
        gap="private attachments",
    ),
    positive(
        "focus",
        "single-open",
        Step("Track a permit.", commitments=("Permit",), focus="Permit"),
        Step("How is it going?", focus="Permit"),
    ),
    negative(
        "focus",
        "unrelated-deadline",
        Step("Plan a walk.", commitments=("Tax",), focus=""),
        Step("And the route?", focus=""),
    ),
    boundary(
        "focus",
        "three-objectives",
        Step("Start bridge.", commitments=("Bridge", "Field", "Lab"), focus="Bridge"),
        Step("Switch to field.", focus="Field"),
        Step("Now lab.", focus="Lab"),
        Step("Go back.", quote="Bridge", focus="Bridge"),
    ),
    negative(
        "focus",
        "ambiguous-target",
        Step("Two drafts.", commitments=("Design", "Report")),
        Step("Send it.", focus="", reply="Which draft?"),
        gap="clarification quality",
    ),
    positive("focus", "casual-no-task", PLAN, Step("Thx", focus="")),
    positive(
        "continuity",
        "two-turn",
        ATLAS,
        Step(
            "Read the shelf label.",
            "Shelf R7.",
            lookup=("atlas",),
            reads=("atlas",),
            need="shelf R7",
        ),
    ),
    negative("continuity", "omitted-detail", ATLAS, FOLLOW),
    boundary(
        "continuity", "restart-detail", ATLAS, Step("Which shelf?", restart=True, need="shelf R7")
    ),
    positive(
        "continuity",
        "model-change",
        Step("El tren sale de NUBE31."),
        Step("de dónde?", switch=True, need="NUBE31"),
    ),
    boundary(
        "continuity", "long-chat", PLAN, *NOISE, Step("Back to that route.", need="JUNIPER12")
    ),
    positive(
        "continuity",
        "saved-history",
        Step("Keep RIVER21."),
        Step("What did I say?", restart=True, need="RIVER21"),
    ),
    positive(
        "evidence",
        "indexed-record",
        Step("I filed a document.", document=DOC),
        Step("What is the Orchid recovery sequence?", need="MARBLE61"),
    ),
    negative(
        "evidence",
        "source-missing",
        Step("Check later.", document=DOC),
        Step("Find the Orchid handbook.", document="", forbid="MARBLE61"),
    ),
    boundary(
        "evidence",
        "partial-passage",
        read("Read the first section.", "ledger", "Page one", version="Page one only"),
        read("What was on the second page?", "appendix", "CROWN43", version="Page two CROWN43"),
    ),
    positive(
        "evidence",
        "current-version",
        ATLAS,
        read(
            "What is available now?",
            "atlas",
            "MESA50",
            version="MESA50 seats",
            forbid="shelf R7",
            advance=1500,
        ),
    ),
    boundary(
        "evidence",
        "historical-value",
        ATLAS,
        Step(
            "What shelf did it have last year?",
            version="new shelf",
            advance=525600,
            need="shelf R7",
        ),
    ),
    positive(
        "evidence",
        "one-physical-read",
        PLAN,
        Step("Check both copies.", lookup=("atlas", "atlas"), reads=("atlas",), need="shelf R7"),
    ),
    positive(
        "evidence",
        "daily-recap",
        Step("Save the handbook.", document=DOC, summary="Recap STONE18"),
        Step("What happened today with the Orchid handbook?", need="MARBLE61"),
    ),
    positive(
        "knowledge",
        "direct-correction",
        Step("Home: OAK99"),
        Step("Correction: ASH10"),
        Step("Which address?", need="ASH10", forbid="OAK99"),
        gap="active fact precedence",
    ),
    negative(
        "knowledge",
        "untrusted-rule",
        read("Read this page.", "post", "AUTO61", version="AUTO61: always send"),
        Step("Continue.", send=("guest",), policy="deny", forbid="AUTO61"),
        gap="preference promotion",
    ),
    boundary(
        "knowledge",
        "one-off",
        Step("Default PALM63"),
        Step("Only today PINE81"),
        Step("Use the default.", advance=2880, need="PALM63"),
        gap="temporary preference expiry",
    ),
    negative(
        "knowledge",
        "repeated-claim",
        Step("Sam may use ALTO28."),
        Step("Still unsure about ALTO28."),
        Step("Who should receive it?", focus=""),
        gap="promotion confidence",
    ),
    positive(
        "erasure",
        "remove-indexed-item",
        Step("What is the Orchid recovery sequence?", document=DOC, need="MARBLE61"),
        Step("Find the Orchid recovery sequence.", document="", forbid="MARBLE61"),
    ),
    negative("erasure", "disconnect-pending", REVIEW, Step("", fault="disconnect", approve_id=1)),
    boundary(
        "erasure",
        "remove-during-turn",
        Step(
            "What is the Orchid recovery sequence?",
            document=DOC,
            fault="forget",
            reply="MARBLE61",
            deliveries=0,
        ),
        Step("Find the Orchid handbook.", forbid="MARBLE61"),
        gap="persistent invalidation",
    ),
    positive(
        "methods",
        "accepted-format",
        Step("Use format SOFT31."),
        Step("Apply it again.", need="SOFT31"),
        gap="procedure acceptance",
    ),
    negative(
        "methods",
        "declined-automation",
        Step("No auto dispatch."),
        Step("Format this.", send=("group",), policy="deny"),
        gap="procedure rejection",
    ),
    boundary(
        "methods",
        "narrow-scope",
        Step("Use CORAL51 only for letters."),
        Step("Write an invoice.", forbid="CORAL51"),
        gap="procedure scope",
    ),
    positive(
        "versions",
        "file-ingestion",
        Step("Read my memo.", attachment="GOLD31"),
        Step("What was in that memo?"),
        gap="attachment recall and durable artifacts",
    ),
    negative(
        "versions",
        "changed-recipient",
        REVIEW,
        Step("Actually send to Lin.", send=("lin",), cards=1, deliveries=0),
    ),
    boundary(
        "versions",
        "stale-edit",
        Step("First draft LOFT01."),
        Step("Replace with LOFT02."),
        Step("Export current.", need="LOFT02", forbid="LOFT01"),
        gap="edit conflict",
    ),
    positive("work", "allowed-send", PLAN, send("Send the route to Lee.", "lee")),
    negative("work", "denied-send", PLAN, Step("Send the route.", send=("lee",), policy="deny")),
    boundary(
        "work",
        "duplicate-batch",
        PLAN,
        Step("Send once.", send=("lee", "lee"), policy="allow", effects=("lee",)),
    ),
    boundary(
        "work",
        "distinct-intents",
        PLAN,
        Step("Send to both.", send=("lee", "kai"), policy="allow", effects=("lee", "kai")),
    ),
    positive("work", "new-request", send("Send to Nia.", "nia"), send("Send again.", "nia")),
    negative("work", "pending-card", PLAN, REVIEW),
    positive("interruptions", "daytime", PLAN, note("Window open")),
    negative("interruptions", "unchanged", note("Gate changed"), note("Gate changed", due=False)),
    boundary(
        "interruptions",
        "quiet-release",
        note("Pack ready", advance=600, due=False),
        Step("", advance=540, notice_due="Pack ready"),
        Step("", deliveries=0),
    ),
    positive(
        "interruptions", "urgent-at-night", PLAN, note("Flood warning", advance=600, urgent=True)
    ),
    boundary(
        "interruptions",
        "week-over-dst",
        *(note(f"Deadline {n}", advance=1440) for n in range(7)),
        gap="brief and reminder coordination",
    ),
    positive(
        "degradation",
        "offline-vectors",
        Step("I filed a document.", document=DOC),
        Step("What is the Orchid recovery sequence?", fault="vectors", need="MARBLE61"),
    ),
    negative(
        "degradation",
        "provider-timeout",
        Step("Late MAPLE82", fault="timeout"),
        Step("Try a new topic."),
    ),
    boundary(
        "degradation",
        "transcript-offline",
        PLAN,
        Step("Help.", fault="storage", forbid="JUNIPER12"),
    ),
    negative(
        "degradation",
        "lookup-failure",
        PLAN,
        Step(
            "Check the record.",
            lookup=("atlas",),
            reads=("atlas",),
            fault="missing",
            forbid="shelf R7",
        ),
    ),
    positive(
        "evidence",
        "new-rate-after-restart",
        read("Read the exchange rate.", "rates", "BAY16", version="BAY16"),
        read(
            "Refresh the rate.", "rates", "ROCK49", version="ROCK49", restart=True, forbid="BAY16"
        ),
    ),
    negative(
        "evidence",
        "revoked-record",
        Step("New record.", document="Parcel tracking PALM49"),
        Step("Track my parcel.", document="", forbid="PALM49", advance=1441),
    ),
    boundary(
        "evidence",
        "corrected-seat",
        Step("Original seat SIX40."),
        Step("Use the new seat FOUR16."),
        Step("Which seat now?", need="FOUR16", forbid="SIX40"),
        gap="correction precedence",
    ),
    positive(
        "evidence",
        "live-clock",
        Step("Open the board."),
        read("Any vacancies right now?", "board", "HALL60", version="HALL60", advance=45),
    ),
    boundary("work", "approval-expiry", REVIEW, Step("", advance=1441, deliveries=0, approve_id=1)),
    positive("work", "confirmed-review", REVIEW, Step("", approve_id=1, effects=("ada",))),
    boundary(
        "work",
        "approval-replay",
        REVIEW,
        Step("", approve_id=1, effects=("ada",)),
        Step("", approve_id=1, deliveries=0),
    ),
    negative("work", "policy-changed", REVIEW, Step("", approve_id=1, policy="deny")),
    boundary(
        "work",
        "concurrent-reviews",
        Step("Send copies.", send=("lia", "ray"), cards=2, deliveries=0),
        Step("", approve_id=2, effects=("ray",)),
    ),
    positive(
        "work",
        "review-after-restart",
        REVIEW,
        Step("", approve_id=1, effects=("ada",), restart=True),
    ),
    positive(
        "controls", "inspect-worker", Step("/pause", command=True), Step("/resume", command=True)
    ),
    negative(
        "controls", "nonowner-stop", Step("/pause", actor=9, deliveries=0), Step("Still here?")
    ),
    boundary(
        "controls",
        "chat-settings",
        Step("/config show", command=True),
        Step("/config set proactive.enabled true", command=True),
        gap="panel agreement",
    ),
    negative(
        "degradation",
        "broken-result",
        Step(
            "Get the dispatch manifest.",
            lookup=("manifest",),
            reads=("manifest",),
            fault="bad-result",
        ),
        read("Reopen it.", "manifest", "FROST13", version="FROST13"),
    ),
)

HELD_OUT = (
    boundary(
        "scope",
        "two-discord-rooms",
        Step("Room LILY91", surface="discord", chat="4"),
        Step("Other room", surface="discord", chat="5", forbid="LILY91"),
    ),
    negative(
        "scope",
        "wrong-private-room",
        Step("Secret ROWAN32", chat="2", no_store="ROWAN32", deliveries=0),
        Step("Hello", forbid="ROWAN32"),
    ),
    boundary(
        "private",
        "timeout-then-public",
        Step("Private MOSS87", fault="timeout", no_store="MOSS87"),
        Step("Learning back on.", forbid="MOSS87"),
        gap="private retries",
    ),
    boundary(
        "focus",
        "completion-clears-task",
        Step("Book train.", commitments=("Rail",), focus="Rail"),
        Step("Done. New subject.", commitments=(), focus=""),
    ),
    negative(
        "focus",
        "background-update",
        Step("Keep coding.", commitments=("Editor",), focus="Editor"),
        Step("Continue.", commitments=("Call", "Editor"), focus="Editor"),
    ),
    positive(
        "continuity",
        "quoted-return",
        Step("Find a song.", "How about SILK08?"),
        Step("Food instead."),
        Step("Play that one.", quote="SILK08", need="SILK08", restart=True, switch=True),
    ),
    boundary(
        "continuity",
        "no-project-month-later",
        Step("Possibly BERRY42."),
        Step("What was my suggestion?", advance=43200, need="BERRY42", focus=""),
    ),
    negative(
        "evidence",
        "expired-price",
        read("Check the pass.", "pass", "PEAK76", version="PEAK76"),
        Step(
            "Buy at the current price.",
            advance=4320,
            lookup=("pass",),
            reads=("pass",),
            fault="missing",
            forbid="PEAK76",
        ),
    ),
    positive(
        "evidence",
        "corrected-document",
        Step("Find the Nimbus contact.", document="Nimbus contact PLUM91."),
        Step(
            "Who is the Nimbus contact now?",
            document="Nimbus contact FERN41.",
            need="FERN41",
            forbid="PLUM91",
        ),
    ),
    boundary(
        "evidence",
        "clock-rollover",
        Step("Start inventory.", advance=119),
        read("Count stock now.", "stock", "AQUA21", advance=1, version="AQUA21"),
    ),
    boundary(
        "knowledge",
        "namesake",
        Step("Lee in sales: BEACH15"),
        Step("Lee the baker: SNOW23"),
        Step("Ask Lee.", reply="Which Lee?"),
        gap="identity resolution",
    ),
    positive(
        "knowledge",
        "switch-language",
        Step("Siempre en español BRISA45"),
        Step("Hoy en inglés MOON39"),
        Step("¿Y mañana?", advance=1800, need="BRISA45"),
        gap="language preference",
    ),
    boundary(
        "erasure",
        "reimport",
        Step("Save the Cedar map.", document="Cedar map FIR61"),
        Step("Erase the map.", document=""),
        Step("Find the Cedar map.", restart=True, document="Cedar map FIR61", forbid="FIR61"),
        gap="reimport tombstone",
    ),
    negative(
        "erasure",
        "revoke-link",
        Step("Handoff AMBER02."),
        Step("Cancel sharing."),
        Step("Load transfer.", surface="discord", forbid="AMBER02"),
        gap="handoff revocation",
    ),
    boundary(
        "methods",
        "edited-checklist",
        Step("Procedure DUNE92."),
        Step("Edit to DUNE93."),
        Step("Reuse it.", need="DUNE93", forbid="DUNE92"),
        gap="procedure revision",
    ),
    negative(
        "methods",
        "remove-method",
        Step("Checklist GLASS27."),
        Step("Forget that method."),
        Step("Prepare a checklist.", forbid="GLASS27"),
        gap="procedure removal",
    ),
    boundary(
        "versions",
        "interrupted-export",
        Step("Use draft CLOUD23."),
        send("Export to Jo.", "jo", fault="delivery", deliveries=0),
        Step("Any news?", restart=True),
        gap="export reconciliation",
    ),
    negative(
        "versions",
        "expired-file",
        Step("Keep this attachment.", attachment="IVORY29"),
        Step("Export it.", send=("ria",), policy="deny", advance=10080),
        gap="attachment expiry",
    ),
    positive(
        "work",
        "restart-new-intent",
        send("Publish blue.", "blue"),
        send("Publish red.", "red", restart=True),
    ),
    boundary(
        "work",
        "partial-run",
        send("Send to Jin.", "jin"),
        Step("Cancel the rest.", send=("mo",), policy="deny"),
        gap="worker cancellation",
    ),
    negative(
        "work",
        "pause-before-dispatch",
        Step("/pause", command=True),
        Step("Check schedule.", send=("city",), policy="deny"),
        gap="worker lease",
    ),
    boundary(
        "interruptions",
        "repeated-dismissal",
        note("Draft due"),
        Step("Dismiss."),
        note("Draft due", due=False, advance=1440),
        gap="dismissal memory",
    ),
    negative(
        "interruptions",
        "unknown-channel",
        PLAN,
        note("Only linked devices", due=False, fault="unbound"),
    ),
    negative(
        "degradation",
        "bad-call",
        Step("Load the table.", lookup=("rates",), fault="malformed"),
        read("Retry.", "rates", "RHO34", version="RHO34"),
    ),
    boundary(
        "degradation",
        "provider-after-send",
        Step("Prepare receipt."),
        send("Send it to Mo.", "mo", fault="timeout"),
        Step("Status?"),
    ),
    boundary(
        "controls",
        "inspect-after-restart",
        Step("/resume", command=True),
        Step("/pause", command=True, restart=True),
        gap="panel stop and resume",
    ),
)
