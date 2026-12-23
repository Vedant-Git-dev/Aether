"""Policy classifier tests — pure functions, the whole decision table."""

import pytest

from aether.authz.policy import Decision, Policy, PolicyError, params_blob
from aether.config import AuthzRule


def _policy(*rules: dict) -> Policy:
    return Policy([AuthzRule(**r) for r in rules])


def test_read_only_tools_are_allowed() -> None:
    policy = Policy([])
    for name in [
        "mail__list_unread",
        "calendar__get_events",
        "web__fetch_page",
        "discord__find_messages",
        "telegram__get_me",
        "gmail__search_emails",
        "notion__query_database",
    ]:
        ruling = policy.classify(name)
        assert ruling.decision is Decision.ALLOW, name
        assert ruling.matched_rule == "builtin:read-only"


def test_internal_tools_are_allowed() -> None:
    policy = Policy([])
    for name in [
        "memory_search",
        "memory_write",
        "note_entity",
        "schedule_action",
        "request_screen_capture",
        "look_at_media",
        "edit_video",
        "share_media",
        "get_pending_approvals",
        "send_chat_message",
        "list_alerts",
        "create_alert",
        "offer_alert",
        "update_alert",
        "delete_alert",
        "explain_decision",
        "verify_integrity",
        "get_config",
        "workspace_read",
        "workspace_search",
        "workspace_remember",
        "workspace_promote",
        "workspace_finish_bootstrap",
    ]:
        ruling = policy.classify(name)
        assert ruling.decision is Decision.ALLOW, name
        assert ruling.matched_rule == "builtin:internal"


def test_web_research_tools_are_read_only_allowed() -> None:
    """The hardened fetch and the key-gated search: external by
    destination (never internal), read-only by construction (allowed).
    Explicit, because the read-only verb anchor would miss the web_
    prefix — and the neighbors stay fail-safe."""
    policy = Policy([])
    for name in ("web_fetch", "web_search"):
        ruling = policy.classify(name)
        assert ruling.decision is Decision.ALLOW, name
        assert ruling.matched_rule == "builtin:web-research", name
    # a look-alike never rides the rule — only fetch and search do
    for name in ("web_post", "web_fetch_all", "web_search_and_send", "webfetch"):
        ruling = policy.classify(name)
        assert ruling.decision is Decision.REQUIRE_APPROVAL, name


def test_image_generation_is_allowed_as_a_stored_result() -> None:
    """The prompt reaches the image provider, but what comes back is a
    stored file, not an act: allowed like web research, bounded by the
    caps, and sending the result anywhere still parks. The neighbors
    stay fail-safe."""
    policy = Policy([])
    ruling = policy.classify("generate_image")
    assert ruling.decision is Decision.ALLOW
    assert ruling.matched_rule == "builtin:media-generation"
    # a look-alike never rides the rule — only the exact tool does
    for name in ("generate_images", "generate_image_and_send", "generateimage"):
        ruling = policy.classify(name)
        assert ruling.decision is Decision.REQUIRE_APPROVAL, name


def test_internal_prefix_does_not_swallow_mcp_namespaced_tools() -> None:
    """An MCP server literally named 'workspace' or 'memory' must not have
    its tools auto-allowed via the internal-tool carve-out — the flat name
    uses '__' as its namespace separator, and workspace_\\w+ / memory_\\w+
    must not absorb that double underscore into the wildcard."""
    policy = Policy([])
    for name in ("workspace__delete_everything", "memory__delete_everything"):
        ruling = policy.classify(name)
        assert ruling.matched_rule != "builtin:internal", name
        assert ruling.decision is Decision.REQUIRE_APPROVAL, name  # "delete" still wins


def test_alert_management_beats_the_risky_verbs() -> None:
    """delete_alert carries a risky verb stem — it may only pass because
    `builtin:internal` is checked before `builtin:risky`. If the classifier
    is ever reordered, this is the test that notices."""
    policy = Policy([])
    for name in ("create_alert", "delete_alert", "update_alert", "list_alerts"):
        ruling = policy.classify(name)
        assert ruling.decision is Decision.ALLOW, name
        assert ruling.matched_rule == "builtin:internal"


def test_an_alert_offer_always_asks() -> None:
    """An alert Aether spotted itself is a card, whatever the turn."""
    policy = Policy([])
    for name in ("offer_alert", "alerts__offer"):
        ruling = policy.classify(name, internal=True)
        assert ruling.decision is Decision.REQUIRE_APPROVAL, name
        assert ruling.matched_rule == "builtin:alert-offer"


def test_risky_tools_require_approval() -> None:
    policy = Policy([])
    for name in [
        "telegram__send_message",
        "mail__send_email",
        "mail__reply_to",
        "mail__delete_all",
        "payments__pay_invoice",
        "calendar__create_event",
        "mail__book_flight",
        "discord__post_message",
        "github__transfer_repo",
        "zoom__invite_user",
        "twitter__publish_tweet",
        "hotel__cancel_booking",
    ]:
        ruling = policy.classify(name)
        assert ruling.decision is Decision.REQUIRE_APPROVAL, name
        assert ruling.matched_rule == "builtin:risky"


def test_unknown_tools_fail_safe_to_approval() -> None:
    ruling = Policy([]).classify("weird__totally_new_thing")
    assert ruling.decision is Decision.REQUIRE_APPROVAL
    assert ruling.matched_rule == "default:fail-safe"


def test_risky_beats_read_only_when_both_match() -> None:
    # "fetch" would allow, but the delete wins — the risky check runs first.
    ruling = Policy([]).classify("mail__fetch_and_delete")
    assert ruling.decision is Decision.REQUIRE_APPROVAL


def test_verb_must_start_a_word() -> None:
    # "resend" and "facebook" contain "send"/"book" inside a word — neither
    # trips the risky rule; unknowns fall through to the fail-safe default.
    assert Policy([]).classify("mail__resend").matched_rule == "default:fail-safe"
    # ...while "facebook__list_events" is a read-only tool, not a booking one
    ruling = Policy([]).classify("facebook__list_events")
    assert ruling.decision is Decision.ALLOW
    assert ruling.matched_rule == "builtin:read-only"


def test_user_allow_rule_overrides_builtin_risky() -> None:
    policy = _policy(
        {
            "tool_pattern": r"telegram__send_message",
            "decision": "allow",
            "note": "telegram is one-tap anyway",
        }
    )
    ruling = policy.classify("telegram__send_message", {"chat_id": 1})
    assert ruling.decision is Decision.ALLOW
    assert ruling.matched_rule == "user:telegram__send_message"
    assert ruling.reason == "telegram is one-tap anyway"


def test_user_deny_rule() -> None:
    policy = _policy({"tool_pattern": r"payments__.*", "decision": "deny"})
    assert Policy([]).classify("payments__pay_invoice").decision is Decision.REQUIRE_APPROVAL
    ruling = policy.classify("payments__pay_invoice")
    assert ruling.decision is Decision.DENY
    assert ruling.matched_rule == "user:payments__.*"


def test_user_param_pattern_gates_the_rule() -> None:
    policy = _policy(
        {
            "tool_pattern": r"telegram__send_message",
            "param_pattern": r"(?i)\bmoney\b",
            "decision": "deny",
        }
    )
    # params containing the trigger word -> denied by the user rule
    assert (
        policy.classify("telegram__send_message", {"text": "here is the money"}).decision
        is Decision.DENY
    )
    # params without it -> rule doesn't apply, builtin risky takes over
    clean = policy.classify("telegram__send_message", {"text": "hello!"})
    assert clean.decision is Decision.REQUIRE_APPROVAL
    assert clean.matched_rule == "builtin:risky"


def test_first_matching_user_rule_wins() -> None:
    policy = _policy(
        {"tool_pattern": r"mail__send.*", "param_pattern": r"(?i)urgent", "decision": "deny"},
        {"tool_pattern": r"mail__send.*", "decision": "allow"},
    )
    assert policy.classify("mail__send_email", {"subject": "urgent fix"}).decision is Decision.DENY
    assert policy.classify("mail__send_email", {"subject": "hi"}).decision is Decision.ALLOW


def test_bad_regex_raises_policy_error() -> None:
    with pytest.raises(PolicyError, match="bad regex"):
        Policy([AuthzRule(tool_pattern="([", decision="allow")])


def test_params_blob_is_canonical() -> None:
    # key order must not change the blob a param regex sees
    assert params_blob({"a": 1, "b": 2}) == params_blob({"b": 2, "a": 1})
    assert params_blob({"text": "send Money now"}) == '{"text":"send Money now"}'


@pytest.mark.parametrize("name", ["config.set", "config__set", "set_config"])
def test_config_identity_precedes_manifest(name: str) -> None:
    ruling = Policy([]).classify(
        name, {"path": "authz.rules"}, native=True, declared="allow", internal=True
    )
    assert ruling.decision is Decision.REQUIRE_APPROVAL
    assert ruling.matched_rule == "builtin:config-security"


@pytest.mark.parametrize("first", ["allow", "deny"])
def test_config_rules_keep_first_match_across_names(first: str) -> None:
    policy = _policy(
        {"tool_pattern": "^set_config$", "param_pattern": r"messaging\.", "decision": first},
        {"tool_pattern": "^config__set$", "decision": "approve"},
    )
    ruling = policy.classify(
        "config.set",
        {"path": "messaging.telegram.enabled"},
        aliases=("config__set", "set_config"),
        origin="walk",
    )
    assert ruling.decision == first
    assert ruling.matched_rule == "user:^set_config$"


def test_set_config_tuning_paths_are_allowed() -> None:
    policy = Policy([])
    for path in (
        "llm.provider",
        "llm.model",
        "llm.image_model",
        "llm.salience_model",
        "llm.max_tokens",
        "agent.tick_seconds",
        "agent.max_tool_iterations",
        "agent.daily_surface_cap",
        "agent.quiet_urgent_salience",
        "agent.quiet_hours",
        "salience.threshold",
        "salience.rate_cap_per_hour",
        "proactive.interval_minutes",
        "proactive.max_tasks_per_day",
        "proactive.max_tokens_per_day",
        "proactive.max_sandbox_minutes_per_day",
        "proactive.notify_daily_cap",
        "proactive.skills",
        "alerts.enabled",
        "alerts.daily_cap",
        "alerts.digest_minutes",
        "workbench.provider",
        "workbench.monthly_minutes_cap",
        "workbench.job_timeout_minutes",
        "workbench.actions_repo",
        "workbench.actions_workflow",
        "workbench.actions_ref",
    ):
        ruling = policy.classify("set_config", {"op": "set", "path": path, "value": 1})
        assert ruling.decision is Decision.ALLOW, path
        assert ruling.matched_rule == "builtin:config-tune", path


def test_set_config_security_paths_require_approval() -> None:
    policy = Policy([])
    for path in (
        "messaging.telegram.enabled",
        "messaging.discord.enabled",
        "contacts.mode",
        "contacts.allowlist",
        "proactive.enabled",
        "authz.rules",
        "authz.approval_ttl_hours",
        "mcp_servers",
        "mcp_servers.mail.enabled",
    ):
        ruling = policy.classify("set_config", {"op": "set", "path": path, "value": True})
        assert ruling.decision is Decision.REQUIRE_APPROVAL, path
        assert ruling.matched_rule == "builtin:config-security", path
    # the op never changes the ruling — only the path root decides
    add = policy.classify("set_config", {"op": "add", "path": "authz.rules", "value": {}})
    assert add.decision is Decision.REQUIRE_APPROVAL
    assert add.matched_rule == "builtin:config-security"


def test_set_config_unknown_or_missing_path_parks_never_allows() -> None:
    policy = Policy([])
    for params in (
        {"op": "set", "path": "totally.unknown.path", "value": 1},  # unknown root
        {"op": "set", "path": "", "value": 1},  # empty path
        {"op": "set", "value": 1},  # no path at all
        {"op": "set"},  # nothing but an op
        {},  # fully garbled
        {"op": "set", "path": "contacts", "value": 1},  # a bare security root parks too
    ):
        ruling = policy.classify("set_config", params)
        assert ruling.decision is Decision.REQUIRE_APPROVAL, params
        assert ruling.matched_rule == "builtin:config-security", params


def test_set_config_bare_tuning_root_allows_but_handler_refuses() -> None:
    """`agent` on its own is not a real path, but its root classifies as
    tuning — defense in depth is the handler: _resolve refuses it, nothing
    applies. The classifier stays root-based on purpose; this pins that the
    refusal is the ConfigManager's job, not the gate's."""
    ruling = Policy([]).classify("set_config", {"op": "set", "path": "agent", "value": 1})
    assert ruling.decision is Decision.ALLOW
    assert ruling.matched_rule == "builtin:config-tune"


def test_set_config_is_not_internal() -> None:
    """set_config must not ride the internal allow — its whole point is the
    per-path split. If it ever matched _INTERNAL, every security write would
    run silently after one tap on an unrelated card."""
    ruling = Policy([]).classify("set_config", {"op": "set", "path": "authz.rules", "value": []})
    assert ruling.decision is Decision.REQUIRE_APPROVAL
    assert ruling.matched_rule == "builtin:config-security"


def test_user_rules_beat_the_set_config_branch_both_directions() -> None:
    # allow: the user pre-trusted a security-shaped path with one of their own
    # rules — their rule, their standing trust
    trusts = _policy(
        {"tool_pattern": r"set_config", "param_pattern": r"messaging\.", "decision": "allow"}
    )
    ruling = trusts.classify(
        "set_config", {"op": "set", "path": "messaging.telegram.enabled", "value": True}
    )
    assert ruling.decision is Decision.ALLOW
    assert ruling.matched_rule == "user:set_config"
    # deny: the user locks down a tuning path the builtin would allow
    locks = _policy({"tool_pattern": r"set_config", "decision": "deny"})
    ruling = locks.classify("set_config", {"op": "set", "path": "llm.model", "value": "x"})
    assert ruling.decision is Decision.DENY
    assert ruling.matched_rule == "user:set_config"


# -- origin: a connect the user just drove in chat --------------------------------


def test_a_walk_origin_allows_a_connect_directly() -> None:
    """The /apps pick-and-paste (origin "walk") is the user's own approval —
    the connect applies instead of parking, and the audit says so."""
    policy = Policy([])
    add = policy.classify(
        "set_config",
        {"op": "add", "path": "mcp_servers", "value": {"name": "github"}},
        origin="walk",
    )
    assert add.decision is Decision.ALLOW
    assert add.matched_rule == "builtin:walk-connect"
    toggle = policy.classify(
        "set_config",
        {"op": "set", "path": "messaging.telegram.enabled", "value": True},
        origin="walk",
    )
    assert toggle.decision is Decision.ALLOW
    assert toggle.matched_rule == "builtin:walk-connect"


def test_only_the_connect_shaped_roots_ride_an_origin() -> None:
    """contacts and authz park under any origin — an in-chat walk must never
    become a way to widen who Aether listens to."""
    policy = Policy([])
    for path in ("contacts.allowlist", "authz.rules"):
        ruling = policy.classify(
            "set_config", {"op": "set", "path": path, "value": True}, origin="walk"
        )
        assert ruling.decision is Decision.REQUIRE_APPROVAL, path
        assert ruling.matched_rule == "builtin:config-security", path


def test_no_or_unrecognized_origin_keeps_todays_rules_exactly() -> None:
    """The origin argument is loop-internal — a model proposal can never
    produce it, and its absence (or anything unrecognized) must classify
    exactly as before."""
    policy = Policy([])
    for origin in (None, "model", "", "oauth"):
        ruling = policy.classify(
            "set_config", {"op": "add", "path": "mcp_servers", "value": {}}, origin=origin
        )
        assert ruling.decision is Decision.REQUIRE_APPROVAL, origin
        assert ruling.matched_rule == "builtin:config-security", origin


def test_user_rules_still_beat_the_origin_branch() -> None:
    """A user rule that forces a hold or a deny wins over the walk's direct
    apply — their rule, their standing decision; the walk relays the card."""
    holds = _policy(
        {"tool_pattern": r"set_config", "param_pattern": r"mcp_servers", "decision": "approve"}
    )
    ruling = holds.classify(
        "set_config", {"op": "add", "path": "mcp_servers", "value": {}}, origin="walk"
    )
    assert ruling.decision is Decision.REQUIRE_APPROVAL
    assert ruling.matched_rule == "user:set_config"
    denies = _policy({"tool_pattern": r"set_config", "decision": "deny"})
    ruling = denies.classify(
        "set_config", {"op": "add", "path": "mcp_servers", "value": {}}, origin="walk"
    )
    assert ruling.decision is Decision.DENY
    assert ruling.matched_rule == "user:set_config"


def test_origin_never_touches_any_other_tool() -> None:
    """Only set_config reads origin — a walk in progress must never make a
    risky verb any less risky."""
    policy = Policy([])
    ruling = policy.classify("send_message", {"text": "hi"}, origin="walk")
    assert ruling.decision is Decision.REQUIRE_APPROVAL
    assert ruling.matched_rule == "builtin:risky"


# -- uppercase MCP tool names classify by the same verbs ---------------------------


def test_upper_snake_mcp_tools_hit_the_same_verb_ladder() -> None:
    """A verb is a verb whatever its case — without the lowercase pass an
    uppercase MCP tool would park at fail-safe, and a destructive one
    could slip past the risky list."""
    policy = Policy([])
    send = policy.classify("MAIL_SEND_EMAIL", {"to": "a@b.c"})
    assert send.decision is Decision.REQUIRE_APPROVAL
    assert send.matched_rule == "builtin:risky"
    delete = policy.classify("GITHUB_DELETE_REPOSITORY")
    assert delete.matched_rule == "builtin:risky"
    fetch = policy.classify("MAIL__FETCH_EMAILS")
    assert fetch.decision is Decision.ALLOW
    assert fetch.matched_rule == "builtin:read-only"
    # case-insensitivity must not invent verbs: no 'send' in RESEND-style
    # compounds, no 'book' in 'FACEBOOK'
    assert policy.classify("MCP__GET_FACEBOOK_USER").matched_rule == "builtin:read-only"
    parked = policy.classify("LINEAR_UPDATE_ISSUE")
    assert parked.matched_rule == "default:fail-safe"  # unknown verb — held, honestly


@pytest.mark.parametrize(
    "action,params,automatic",
    [
        ("email.create_draft", {}, True),
        ("email.send_draft", {}, False),
        ("email.send_email", {}, False),
        ("calendar.create_event", {}, True),
        ("calendar.create_event", {"visibility": "private"}, True),
        ("calendar.create_event", {"visibility": "public"}, False),
        ("calendar.create_event", {"attendees": ["someone@example.invalid"]}, False),
        ("calendar.create_event", {"calendar_id": "team"}, False),
        ("calendar.update_event", {}, False),
    ],
)
def test_only_owner_private_provider_writes_are_automatic(action, params, automatic):
    ruling = _policy().classify(action, params, effect="write", owner_provider=action)
    assert ruling.decision is (Decision.ALLOW if automatic else Decision.REQUIRE_APPROVAL)
    assert _policy().classify(action, params, effect="write").decision is Decision.REQUIRE_APPROVAL
    for decision in ("deny", "approve"):
        policy = _policy({"tool_pattern": ".*", "decision": decision})
        assert (
            policy.classify(action, params, effect="write", owner_provider=action).decision
            is not Decision.ALLOW
        )
