"""Deterministic authorization policy — no LLM in the decision path.

Classification is preliminary. The executor enforces provenance and
panel-only settings changes even when a rule would allow the call.

1. user rules in configuration order, matching any registered name and
   optionally the parameters with a canonical settings path
2. settings edits, including the internal app connection walk
3. internal Aether tools (memory, scheduling, capture requests) -> ALLOW
4. Aether's web research (the hardened fetch, the key-gated search) ->
   ALLOW — read-only by construction, external by destination
5. Aether's image generation -> ALLOW — the prompt reaches the image
   provider (a stated, capped channel), but the result is a stored
   file; sending it anywhere still waits for approval
6. risky verbs (send, delete, pay, ...) -> REQUIRE_APPROVAL
7. read-only verbs (list, search, get, ...) -> ALLOW
8. anything else -> REQUIRE_APPROVAL

Direct provider tools carry an explicit effect (read, write, destructive).
The effect is checked right after user rules, before the verb ladders: a
provider's own declaration is more precise than a name, and a missing or
unknown effect still falls through to the fail-safe. Provider reads run;
provider writes and destructive actions park.

The verb ladders (5 and 6) run against the lowercased tool name: a verb is
a verb in either case. Provider tools carry an explicit effect from their
definition. MCP calls always require approval unless denied.

The fail-safe direction matters: an unknown tool can never run silently —
the worst case is an extra approval tap, never an unreviewed action.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from ..config import AuthzRule
from ..tools.model import digest


class Decision(StrEnum):
    ALLOW = "allow"
    REQUIRE_APPROVAL = "require_approval"
    DENY = "deny"


@dataclass(frozen=True)
class Ruling:
    decision: Decision
    matched_rule: str  # "user:<pattern>" | "builtin:walk-connect" | "builtin:config-tune" | "builtin:config-security" | "builtin:provider-read" | "builtin:provider-write" | "builtin:provider-destructive" | "builtin:internal" | "builtin:web-research" | "builtin:media-generation" | "builtin:risky" | "builtin:read-only" | "default:fail-safe"
    reason: str


# Internal tools read and write Aether's own state only; they never reach an
# external system under their own power. send_chat_message and share_media
# are included because they talk solely to the owner's own chat surfaces —
# sharing a stored file back to the owner is the same trust line as any chat
# reply, and anything further out (an email, another person) is a different
# call that parks; verify_integrity because it only reads Aether's own audit
# chain back to the owner, the alert tools because they manage Aether's
# own stored instructions (a delete removes a stored condition, not
# anything external), and the workspace tools because they only read/write
# Aether's own Markdown workspace on disk. edit_video writes only a new row
# in Aether's own encrypted store from a sandbox job under the media
# budget — the file goes nowhere until a separate act sends it. Checked
# before the risky verbs, which is what lets "delete_alert" and
# "workspace_remove" (if ever added) win over the bare "delete"/"remove".
_INTERNAL = re.compile(
    r"^(?!.*__)(memory_\w+|note_entity|schedule_action|request_screen_capture"
    r"|look_at_media|share_media|edit_video|get_pending_approvals|send_chat_message"
    r"|list_alerts|create_alert|offer_alert|update_alert|delete_alert"
    r"|explain_decision|verify_integrity"
    r"|get_config|workspace_\w+)$"
)

# The same internal tools under their provider-safe wire names. Only used
# when the caller says the tool is one of Aether's own (`internal=True`),
# so an MCP server that happens to be named "memory" can never inherit
# this rule. Web research and image generation keep their own rules.
_INTERNAL_WIRE = re.compile(
    r"^(?:tools|memory|approvals|schedule|screen|alerts|traces|audit"
    r"|config|workspace)__[a-z_]+$"
    r"|^(?:message__note|media__(?:find|view|share|edit))$"
)

# An offer is always the user's decision, whatever the turn: the card is
# the point. A direct create does not park here — the tool layer reads the
# turn's provenance, so content that was read can never arm one even if it
# somehow reaches a direct call.
_ALERT_OFFER = re.compile(r"^(?:alerts__offer|offer_alert)$")

# Verbs that reach an external system or are hard to undo. The verb must
# start a word inside the name ("fetch_and_delete" is risky, "resend" and
# "facebook" are not), and risky is checked before read-only so a compound
# name can never sneak a destructive verb past an observation verb.
_RISKY = re.compile(
    r"(^|__|_)(send|reply|forward|post|publish|delete|remove|cancel|pay"
    r"|transfer|invite|book|create)([a-z_]|$)"
)

# Read-only observation. Anchored to the start of the tool's own segment,
# so "getter_sync" reads as a get, but "and_get" inside a compound name
# never grants read-only status on its own.
_READONLY = re.compile(r"(^|__)(list|search|get|read|fetch|find|query)([a-z_]|$)")

# Aether's own web research — the hardened fetch and the key-gated search.
# They reach the public web, so they are not internal, but they only read:
# the fetcher's address rules and byte caps make it observation, not
# action. Explicit rather than riding the verb ladder, because the names
# start with "web_" and the read-only verb anchor would miss them.
_WEB_RESEARCH = re.compile(r"^(?:web_(?:fetch|search)|web__(?:fetch|search))$")

# Aether's image generation. Keyed or keyless, the call is external —
# the prompt reaches the image provider, a stated and capped channel —
# but the output is a stored file, not an act: the image goes nowhere
# until a separate send parks or shares it. Explicit rather than riding
# the verb ladder because "generate" is neither risky nor read-only,
# and the fail-safe default would park every attempt.
_MEDIA_GENERATION = re.compile(r"^(?:generate_image|media__generate)$")


_CONNECT_ROOTS = {"mcp_servers", "messaging"}
_CONFIG_TUNING_ROOTS = {
    "agent",
    "salience",
    "llm",
    "proactive",
    "alerts",
    "workbench",
    "providers",
}
_CONFIG_SECURITY_ROOTS = {"contacts", "authz", "messaging", "mcp_servers"}


class PolicyError(ValueError):
    """A configured rule is unusable (bad regex)."""


def params_blob(params: dict[str, Any]) -> str:
    """Stable serialization of call parameters that a param regex runs
    against — same canonical form the audit digest uses."""
    return json.dumps(
        params, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )


MCP_WARNING = "This server action may change data."

# config vocabulary ("approve") -> internal decision
_DECISIONS = {
    "allow": Decision.ALLOW,
    "approve": Decision.REQUIRE_APPROVAL,
    "deny": Decision.DENY,
}


class Policy:
    """Precompiled rule set; `classify` is a pure function of its inputs."""

    def __init__(self, rules: list[AuthzRule]) -> None:
        self._rules: list[tuple[re.Pattern[str], re.Pattern[str] | None, Decision, str]] = []
        self.revision = digest([rule.model_dump() for rule in rules])
        for rule in rules:
            try:
                tool_re = re.compile(rule.tool_pattern)
                param_re = re.compile(rule.param_pattern) if rule.param_pattern else None
            except re.error as exc:
                raise PolicyError(f"bad regex in authz rule {rule.tool_pattern!r}: {exc}") from exc
            self._rules.append((tool_re, param_re, _DECISIONS[rule.decision], rule.note))

    def permits_reference(self, spec, aliases) -> bool:
        # A retained reference does not carry the original arguments. Never
        # assume an argument-dependent rule or one-time approval still allows it.
        names = (spec.id, *aliases)
        if any(
            params and any(pattern.search(n) for n in names)
            for pattern, params, _, _ in self._rules
        ):
            return False
        return (
            self.classify(
                spec.id, aliases=aliases, native=True, declared=spec.decision, effect=spec.effect
            ).decision
            is Decision.ALLOW
        )

    def classify(
        self,
        tool_name: str,
        params: dict[str, Any] | None = None,
        origin: str | None = None,
        effect: str | None = None,
        *,
        internal: bool = False,
        aliases: tuple[str, ...] = (),
        native: bool = False,
        declared: str | None = None,
        config_root: str | None = None,
        owner_provider: str | None = None,
        pinned_read: bool = False,
    ) -> Ruling:
        params = params or {}
        names = (tool_name, *aliases)
        for tool_re, param_re, decision, note in self._rules:
            if any(tool_re.search(name) for name in names) and (
                param_re is None or param_re.search(params_blob(params))
            ):
                if (
                    (
                        effect == "external"
                        and not (pinned_read and decision is Decision.REQUIRE_APPROVAL)
                    )
                    or "gmail__send_draft" in names
                ) and decision is not Decision.DENY:
                    continue
                return Ruling(
                    decision,
                    f"user:{tool_re.pattern}",
                    note or f"user rule {tool_re.pattern!r}",
                )
        if effect == "external":
            if pinned_read:
                return Ruling(
                    Decision.ALLOW, "builtin:pinned-read", "You trusted this version for reading."
                )
            return Ruling(
                Decision.REQUIRE_APPROVAL,
                "builtin:mcp-approval",
                MCP_WARNING,
            )
        if tool_name in ("config.set", "set_config", "config__set"):
            if str(params.get("path", "")).strip().lower() in {"proactive.enabled", "proactive"}:
                return Ruling(
                    Decision.REQUIRE_APPROVAL,
                    "builtin:config-security",
                    "Changing background access to incoming mail needs your approval.",
                )
            if config_root is None:
                config_root = str(params.get("path", "")).strip().partition(".")[0].lower()
            return self._classify_set_config(config_root, origin)
        if native and declared is not None:
            # a native tool's tier is its manifest's declaration, not a
            # regex over its name. An unmanifested tool falls through to the
            # legacy classifier, and the boot audit (on by default) refuses
            # to start with one, so production never reaches that path.
            if declared == "approval":
                return Ruling(
                    Decision.REQUIRE_APPROVAL,
                    "builtin:manifest-approval",
                    "this tool's declared rule always asks the user first",
                )
            return Ruling(
                Decision.ALLOW,
                "builtin:manifest",
                "this tool's declared rule allows it",
            )
        if effect == "read":
            return Ruling(
                Decision.ALLOW,
                "builtin:provider-read",
                "a read from a connected app — nothing is changed",
            )
        if effect == "write" and (
            owner_provider == "email.create_draft"
            or (
                owner_provider == "calendar.create_event"
                and params.get("calendar_id", "primary") == "primary"
                and not params.get("attendees")
                and params.get("visibility", "private") == "private"
            )
        ):
            return Ruling(
                Decision.ALLOW,
                "builtin:private-write",
                "A private draft or personal event you requested.",
            )
        if effect in ("write", "destructive"):
            return Ruling(
                Decision.REQUIRE_APPROVAL,
                "builtin:provider-write" if effect == "write" else "builtin:provider-destructive",
                "changes something in a connected app — the user decides that with one tap",
            )
        if internal and _ALERT_OFFER.match(tool_name):
            return Ruling(
                Decision.REQUIRE_APPROVAL,
                "builtin:alert-offer",
                "an alert Aether spotted — the user confirms it with one tap",
            )
        if (internal and _INTERNAL_WIRE.match(tool_name)) or _INTERNAL.match(tool_name):
            return Ruling(
                Decision.ALLOW, "builtin:internal", "internal tool, touches only Aether's own state"
            )
        if _WEB_RESEARCH.match(tool_name):
            return Ruling(
                Decision.ALLOW,
                "builtin:web-research",
                "web research — reads a page or search results, nothing is changed",
            )
        if _MEDIA_GENERATION.match(tool_name):
            return Ruling(
                Decision.ALLOW,
                "builtin:media-generation",
                "image generation — the prompt reaches the provider and the "
                "result is a stored file; sharing with others still waits for approval",
            )
        lowered = tool_name.lower()  # a verb is a verb whatever its case
        if _RISKY.search(lowered):
            return Ruling(
                Decision.REQUIRE_APPROVAL,
                "builtin:risky",
                "reaches an external system or is hard to undo",
            )
        if _READONLY.search(lowered):
            return Ruling(Decision.ALLOW, "builtin:read-only", "read-only tool, no side effects")
        return Ruling(
            Decision.REQUIRE_APPROVAL,
            "default:fail-safe",
            "unknown tool — held for a human decision",
        )

    @staticmethod
    def walk_connect(root: str, origin: str | None) -> bool:
        return origin == "walk" and root in _CONNECT_ROOTS

    @staticmethod
    def _classify_set_config(root: str, origin: str | None) -> Ruling:
        if Policy.walk_connect(root, origin):
            return Ruling(
                Decision.ALLOW,
                "builtin:walk-connect",
                "an app connect the user just drove in chat — the pick-and-paste is the approval",
            )
        if root in _CONFIG_TUNING_ROOTS:
            return Ruling(
                Decision.ALLOW,
                "builtin:config-tune",
                "personal tuning — applies right away",
            )
        if root in _CONFIG_SECURITY_ROOTS:
            return Ruling(
                Decision.REQUIRE_APPROVAL,
                "builtin:config-security",
                "changes who Aether listens to, what it may do, or what "
                "it's connected to — the user decides that with one tap",
            )
        return Ruling(
            Decision.REQUIRE_APPROVAL,
            "builtin:config-security",
            "an unrecognized config path can never apply silently — held for the user to look at",
        )
