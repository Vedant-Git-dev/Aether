"""The plain-language contract, machine-checked: no raw tool names
(x__y), no raw rule ids (builtin:, user:), no raw event kinds
(poll:unread), no raw ISO timestamps, no JSON blobs and no internal
scoring words ever reach visible text — on any page, including every
expanded trace detail. The dev fixture deliberately carries the
backend's real raw shapes (the _event_line log format, UPPER_SNAKE
composio actions, "approval #N — <tool>" labels) so a leak here fails
loudly instead of shipping.
"""

from __future__ import annotations

import json
import re

import pytest

pytestmark = pytest.mark.e2e

PAGES = [
    "activity",
    "tasks",
    "tasks/work",
    "tasks/review",
    "tasks/scheduled",
    "tasks/background",
    "tasks/responsibilities",
    "memory/controls",
    "memory/profile",
    "memory/people",
    "apps/chats",
    *(
        f"settings/{key}"
        for key in (
            "agent",
            "llm",
            "salience",
            "authz",
            "proactive",
            "messaging",
            "mcp_servers",
            "credentials",
            "profile",
            "workspace",
            "personality",
            "access",
            "workbench",
            "media",
        )
    ),
    "alerts",
    "memory",
    "files",
    "audit",
    "traces",
    "policy",
    "apps",
    "contacts",
    "settings",
]

RAW_PATTERNS = [
    (
        re.compile(
            r"whatsapp\.send|send_whatsapp|@(?:s\.whatsapp\.net|g\.us|lid)\b|group-[0-9a-f]{32}|write-\d+"
        ),
        "WhatsApp internal reference",
    ),
    (re.compile(r"[\U0001F300-\U0001FAFF]"), "pictograph"),
    # composio names are UPPER_SNAKE after the __, so the suffix can't be lowercase-only
    (re.compile(r"\b[a-z][a-z0-9]*__[A-Za-z0-9_]+\b"), "raw tool name"),
    (re.compile(r"\b(builtin|default|user|routine|config):[a-z0-9_-]+", re.I), "raw rule id"),
    (re.compile(r"\bpoll:[a-z_]+\b"), "raw event kind"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}"), "raw ISO timestamp"),
    (re.compile(r"\{[^{}]*\"[a-z_]+\"[^{}]*:"), "JSON blob"),
    (re.compile(r"\bsalience\b", re.I), "internal scoring word"),
    # the fixture's media rows carry real MIME strings and raw media ids —
    # the renderer must speak plain words, never either
    (re.compile(r"\b(image|video|audio|application)/[a-z0-9.+-]+\b", re.I), "raw MIME type"),
    (re.compile(r"\bmedia[ _-]?id\b", re.I), "raw media id"),
    # the panel never dumps an internal id as a label: "Message id:",
    # "Thread id:", "Label ids:", "Unread:" — the Gmail shapes the mail row
    # used to leak
    (
        re.compile(r"\b(message|thread|label|event|trace|task|row)[ _-]?ids?\s*:", re.I),
        "raw id dump",
    ),
    (re.compile(r"\bunread\s*:", re.I), "raw unread flag"),
    # internal verification identities: finding ids and bracketed source
    # tags are bookkeeping, never visible text
    (re.compile(r"\bfinding[-_ ]?\d+\b", re.I), "raw finding id"),
    (re.compile(r"\[E\d+", re.I), "raw source tag"),
    (re.compile(r"\bsource_ids?\b", re.I), "raw source field"),
]


def _scan(text: str, where: str) -> None:
    for pattern, what in RAW_PATTERNS:
        hits = pattern.findall(text)
        assert not hits, f"{where}: {what} visible — {hits[:3]!r}"


def test_no_raw_tokens_on_any_page(page, live_server, token) -> None:
    page.add_init_script(f"localStorage.setItem('aether_token', '{token}')")
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="page-title"]')

    for name in PAGES:
        page.goto(f"{live_server}/#/{name}")
        page.wait_for_selector('[data-testid="page-title"]')
        page.wait_for_timeout(700)  # wait for section data
        _scan(page.locator("body").inner_text(), name)

    # expand every trace so the lazy detail bodies are scanned too
    page.goto(f"{live_server}/#/traces")
    page.wait_for_selector('[data-testid="trace-row"]')
    heads = page.locator('[data-testid="trace-head"]')
    for i in range(heads.count()):
        heads.nth(i).click()
        page.wait_for_timeout(400)
    page.wait_for_selector('[data-testid="trace-row"][data-open="1"] [data-testid="trace-call"]')
    page.wait_for_timeout(400)
    page.get_by_text(
        "I included earlier records that matched your question.", exact=False
    ).first.wait_for()
    _scan(page.locator("body").inner_text(), "traces (all expanded)")


def test_plain_renderings_against_the_fixture(page, live_server, token) -> None:
    page.add_init_script(f"localStorage.setItem('aether_token', '{token}')")

    page.goto(f"{live_server}/#/traces")
    page.wait_for_selector('[data-testid="trace-row"]')
    heads = page.locator('[data-testid="trace-head"]')
    for i in range(heads.count()):
        heads.nth(i).click()
        page.wait_for_timeout(400)
    page.wait_for_selector('[data-testid="trace-row"][data-open="1"] [data-testid="trace-call"]')
    text = page.locator("body").inner_text()

    # the backend's "approval #N — <raw tool>" label reads plainly
    assert "Approval #1 — Sending" in text
    # the model's own `plain` sentence wins where the loop recorded one
    assert "Emailing Sam the Thursday confirmation" in text
    assert "I checked the sources and resolved the finding." in text
    assert "The WhatsApp message is queued. It hasn't been sent yet." in text
    assert "WhatsApp didn't confirm the message" in text
    assert "write-99" not in text and "Synthetic message" not in text
    # a call without `plain` (legacy row) is backfilled by the real route
    # from the backend vocabulary — "telegram__send_message" never shows
    assert "Sending a message (to @sam)" in text
    # a composio UPPER_SNAKE action reads as the app, never "composio"
    assert "Sending an email" in text
    assert "composio" not in text.lower()
    # a parked call's result is a model instruction — never quoted
    assert "held for approval (#" not in text
    # observations render like live events, not the raw log line
    assert "Also seen: Checked your email" in text
    assert "Because: Checked your email" in text
    assert "I've drafted the reply" not in text
    assert "private-receipt" not in text and "private-replay" not in text
    assert "couldn't confirm" in text
    assert text.count("Sam asked for a confirmation") == 0
    # Model reasoning stays sealed.
    assert "I will run sending email once approved" not in text
    assert "msg-9" not in text
    assert "msg-8" not in text  # a pasted JSON array collapses too
    # decided_by "user" reads as "you"
    assert "decided by you" in text
    # The thread identifier stays sealed.
    assert "Inputs" in text and "Tool calls" in text and "Answer" in text
    assert "Thread id" not in text
    assert "19c2e6fe0b2f1a34" not in text
    assert "Internal" not in text
    assert "Nothing worth sending on this tick." not in text
    assert "finding-7" not in text
    assert "[E99]" not in text

    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="event-row"]')
    page.wait_for_timeout(700)
    text = page.locator("body").inner_text()
    # the chat handle rides under _sender — and resolves to a name
    assert "Chat with Sam on Telegram" in text
    # a stored mail reads as sender, subject, localized time and one clean
    # preview — its Gmail ids, label tokens and unread flag never show, and
    # the snippet is not repeated as the body
    mail = page.get_by_test_id("event-row").filter(has_text="Q3 planning doc from Rahul Sharma")
    assert mail.inner_text().count("Email") == 1
    assert "The Q3 planning doc is ready for your review" in text
    assert "Please add comments by Friday" not in text
    assert "Snippet:" not in text and "Message id:" not in text and "Thread id:" not in text
    assert "Label ids:" not in text and "Unread:" not in text
    assert "CATEGORY_UPDATES" not in text and "INBOX" not in text
    # Only the activity summary reaches the screen.
    event = page.get_by_test_id("event-row").filter(has_text="Checking the connected Email account")
    assert "Aether" in event.inner_text()
    assert "log_abc123" not in text
    assert "log_id" not in text
    assert "successful" not in text
    # a legacy agent event without `plain` is backfilled by the real route
    event = page.get_by_test_id("event-row").filter(has_text="Sent the message (to @sam)")
    assert "Aether" in event.inner_text()
    event = page.get_by_test_id("event-row").filter(has_text="WhatsApp accepted the message")
    assert "Aether" in event.inner_text()
    assert "Synthetic message" not in text
    # shared media reads plainly and renders by its sniffed type — an
    # image, a video player, and a gone blob as the plain note
    assert "Sam shared an image — the-plan.png" in text
    assert "Sam shared a video — site-tour.mp4" in text
    assert "Sam shared a voice note — reminder.oga" in text
    assert "call the plumber before friday" in text
    assert page.get_by_test_id("media-image").count() == 0
    for index, kind in enumerate(("image", "video", "gone")):
        page.get_by_text("Preview attachment").nth(index).click()
        page.get_by_test_id(f"media-{kind}").wait_for()
        assert page.get_by_test_id(f"media-{kind}").count() == 1
    assert page.locator('[data-testid="media-image"]').count() == 1
    assert page.locator('[data-testid="media-video"]').count() == 1
    assert page.locator('[data-testid="media-gone"]').count() == 1
    assert (
        page.locator('[data-testid="media-gone"]').inner_text().strip()
        == "(this file is no longer stored)"
    )

    page.goto(f"{live_server}/#/memory")
    page.get_by_role("link", name="People", exact=True).click()
    page.get_by_text("Relationship — coworker on the infra team", exact=False).first.wait_for()
    assert "Relationship — coworker on the infra team" in page.locator("body").inner_text()

    page.get_by_role("link", name="Items", exact=True).click()
    page.get_by_test_id("memory-item-3").wait_for()
    # the memory inspector: status, the remembered items as plain sentences,
    # the claims with their own Forget, and nothing internal shown
    text = page.locator("body").inner_text()
    assert "Remembered items" in text
    assert "an email from Sam about the Thursday confirmation" in text
    page.get_by_role("link", name="Profile & promises").click()
    page.get_by_test_id("memory-claim-fact-1").wait_for()
    text = page.locator("body").inner_text()
    assert "Claims and promises" in text
    assert "you — favourite tea: masala chai" in text
    assert "search by meaning is on" in text

    claim = page.get_by_test_id("memory-claim-fact-1")
    claim.get_by_text("View source").click()
    assert "an email from Sam" in claim.inner_text()
    claim.get_by_text("Correct in my profile").click()
    page.get_by_label("Standing entry in your own words").fill("Favourite tea: mint")
    page.get_by_role("button", name="Save to profile").click()
    page.get_by_text("Profile updated.").wait_for()
    claim.wait_for(state="detached")
    page.get_by_text("Favourite tea: mint").wait_for()

    promise = page.get_by_test_id("memory-claim-commitment-2")
    assert "I sent Sam the deck." in promise.inner_text()
    promise.get_by_role("button", name="Still open").click()
    page.get_by_text("Kept open. I’ll ignore this update for this promise.").wait_for()
    assert "I sent Sam the deck." not in promise.inner_text()
    promise.get_by_role("button", name="Mark done").click()
    page.get_by_text("Marked done. The original message is unchanged.").wait_for()
    promise.wait_for(state="detached")
    count = page.get_by_text("open promises", exact=True).locator("..")
    assert count.get_by_text("0", exact=True).is_visible()
    page.get_by_role("link", name="Items", exact=True).click()
    page.get_by_test_id("memory-item-3").wait_for()
    assert page.get_by_test_id("memory-item-3").is_visible()
    page.get_by_role("link", name="Profile & promises").click()

    evidence = page.get_by_test_id("memory-claim-evidence-3")
    assert "Partial web excerpt: Service starts at noon." in evidence.inner_text()
    evidence.get_by_role("button", name="Forget", exact=True).click()
    evidence.get_by_role("button", name="Forget it").click()
    evidence.wait_for(state="detached")
    page.get_by_role("link", name="Privacy", exact=True).click()
    local = page.get_by_role("radio", name="Remember work", exact=False)
    learning = page.get_by_role("radio", name="Summarize eligible", exact=False)
    assert learning.is_disabled()
    local.click()
    page.get_by_text("Memory choices saved.").wait_for()
    assert learning.is_enabled()
    page.reload()
    assert local.is_checked()
    page.get_by_role("radio", name="Off", exact=True).click()
    page.get_by_text("Memory choices saved.").wait_for()
    assert learning.is_disabled()
    private = page.get_by_role("checkbox", name="Private chat", exact=False)
    private.click()
    page.get_by_text("Memory choices saved.").wait_for()
    page.reload()
    private.wait_for()
    assert private.is_checked()
    private.click()
    page.get_by_text("Memory choices saved.").wait_for()
    assert not private.is_checked()

    page.get_by_role("link", name="Items", exact=True).click()
    # search narrows the list directly below it
    page.fill('[data-testid="memory-search"]', "plumber")
    page.wait_for_timeout(500)
    assert page.locator('[data-testid="memory-item-4"]').count() == 1
    assert page.locator('[data-testid="memory-item-3"]').count() == 0
    page.fill('[data-testid="memory-search"]', "")
    page.wait_for_timeout(500)

    # the two-step forget: the row is there, the confirm removes it
    assert page.locator('[data-testid="memory-item-3"]').count() == 1
    row = page.locator('[data-testid="memory-item-3"]')
    row.get_by_role("button", name="Forget").click()
    row.get_by_text("Affected claims:", exact=False).wait_for()
    row.get_by_role("button", name="Forget it").click()
    page.wait_for_timeout(500)
    assert page.locator('[data-testid="memory-item-3"]').count() == 0

    page.goto(f"{live_server}/#/audit")
    page.wait_for_selector("table")
    page.wait_for_timeout(500)
    text = page.locator("body").inner_text()
    assert "Read-only; nothing was changed" in text
    assert "Completed after your approval" in text
    assert "Approved by you" in text
    for expected in (
        "queued for sending",
        "expired before sending",
        "canceled before sending",
        "message refused",
        "WhatsApp accepted the message",
        "WhatsApp confirmed delivery",
        "WhatsApp marked the message as read",
    ):
        assert expected in text
    # the background worker's lifecycle row reads plainly — actor, action
    # and outcome all through the vocabulary, never the raw tokens
    assert "Noted your verdict on background work" in text
    actors = page.locator("tbody tr td:nth-child(3)").all_inner_texts()
    assert all(
        a in ("Aether", "You", "Scheduled check", "Routine", "Background worker") for a in actors
    )

    page.goto(f"{live_server}/#/tasks")
    page.get_by_role("link", name="Background", exact=True).click()
    page.wait_for_selector('[data-testid="proactive-row"]')
    page.wait_for_timeout(500)
    text = page.locator("body").inner_text()
    # skill names read through the vocabulary — never the raw tokens
    assert "Following up on something you said" in text
    assert "Background research" in text
    assert "Notes on a file you shared" in text
    assert "followups" not in text.lower()
    assert "media" not in text.lower()
    # a settled row shows its verdict in plain words, and no buttons
    assert "Discarded" in text
    assert "too detailed" in text
    # the staged-approval row offers all three verdicts; the plain row two
    assert page.locator('[data-testid="proactive-approve-2"]').count() == 1
    assert page.locator('[data-testid="proactive-revise-2"]').count() == 1
    assert page.locator('[data-testid="proactive-discard-3"]').count() == 1
    assert page.locator('[data-testid="proactive-revise-3"]').count() == 0
    # the one-tap round trip: the note lands, the row settles, buttons go
    page.click('[data-testid="proactive-approve-2"]')
    page.wait_for_timeout(500)
    settled = page.locator("body").inner_text()
    assert "noted — I'll keep doing things like that." in settled
    assert "Approved" in settled
    assert page.locator('[data-testid="proactive-approve-2"]').count() == 0

    page.goto(f"{live_server}/#/settings")
    page.wait_for_timeout(800)
    text = page.locator("body").inner_text()
    # no changed badges, reset links, or changed-values summary remain
    assert "Changed from config.yaml" not in text
    assert "Back to config.yaml" not in text
    assert "warm and a little informal" not in text

    page.get_by_test_id("settings-nav-llm").click()
    page.locator('[data-settings-section="llm"]').wait_for()
    text = page.locator("body").inner_text()
    # the editable surface renders from the backend's feed: the model
    # group says it restarts, and every control carries its effective value;
    # the provider field itself is gone — every model name now carries its
    # own service in front
    assert "Saving one of these restarts Aether." in text
    assert page.locator('[data-testid="settings-field-llm.provider"]').count() == 0
    page.get_by_test_id("settings-nav-mcp_servers").click()
    page.locator('[data-settings-section="mcp_servers"]').wait_for()
    # the retired composio entry is ignored at boot and by the host, so it
    # must not appear as a live app server in settings either
    assert page.locator('[data-testid="settings-field-mcp_servers.composio.enabled"]').count() == 0
    assert page.locator('[data-testid="settings-field-mcp_servers.mail.enabled"]').count() == 1
    page.get_by_test_id("settings-nav-agent").click()
    page.locator('[data-settings-section="agent"]').wait_for()
    assert page.locator('[data-testid="settings-field-agent.tick_seconds"]').input_value() == "30"

    # single-line fields and selects read centered, not shoved to one edge
    for path in ("agent.tick_seconds", "agent.quiet_hours", "llm.model"):
        page.get_by_test_id(f"settings-nav-{path.split('.')[0]}").click()
        assert (
            page.locator(f'[data-testid="settings-field-{path}"]').evaluate(
                "el => getComputedStyle(el).textAlign"
            )
            == "center"
        )
    page.get_by_test_id("settings-nav-workbench").click()
    page.locator('[data-settings-section="workbench"]').wait_for()
    workbench = page.locator('[data-testid="settings-field-workbench.provider"]')
    assert workbench.evaluate("el => getComputedStyle(el).textAlign") == "center"
    assert workbench.evaluate("el => getComputedStyle(el).textAlignLast") == "center"

    page.get_by_test_id("settings-nav-agent").click()
    page.locator('[data-settings-section="agent"]').wait_for()
    # a number edit round-trips through the config manager; no changed
    # badge or reset link returns — the row stays a plain control
    page.fill('[data-testid="settings-field-agent.tick_seconds"]', "15")
    page.click('[data-testid="settings-save-agent.tick_seconds"]')
    page.wait_for_timeout(500)
    assert page.locator('[data-testid="settings-field-agent.tick_seconds"]').input_value() == "15"
    assert page.locator('[data-testid="settings-reset-agent.tick_seconds"]').count() == 0
    page.fill('[data-testid="settings-field-agent.tick_seconds"]', "30")
    page.click('[data-testid="settings-save-agent.tick_seconds"]')
    page.wait_for_timeout(500)
    assert page.locator('[data-testid="settings-field-agent.tick_seconds"]').input_value() == "30"

    # a bad quiet window refuses in the backend's own plain words, inline
    page.fill('[data-testid="settings-field-agent.quiet_hours"]', "banana")
    page.click('[data-testid="settings-save-agent.quiet_hours"]')
    page.wait_for_selector('[data-testid="settings-error-agent.quiet_hours"]')
    error_text = page.locator('[data-testid="settings-error-agent.quiet_hours"]').inner_text()
    assert "the quiet window reads like 23:00-08:00" in error_text

    page.get_by_test_id("settings-nav-credentials").click()
    page.locator('[data-settings-section="credentials"]').wait_for()
    # a pasted credential flips its badge; the value never reaches the page
    assert (
        page.locator('[data-testid="settings-cred-set-TAVILY_API_KEY"]').inner_text()
        == "not stored"
    )
    page.fill('[data-testid="settings-cred-TAVILY_API_KEY"]', "web-key-9")
    page.click('[data-testid="settings-cred-save-TAVILY_API_KEY"]')
    page.wait_for_timeout(500)
    assert page.locator('[data-testid="settings-cred-set-TAVILY_API_KEY"]').inner_text() == "stored"
    # write-only: cleared from the field, absent from body text
    assert page.locator('[data-testid="settings-cred-TAVILY_API_KEY"]').input_value() == ""
    assert "web-key-9" not in page.locator("body").inner_text()

    page.get_by_test_id("settings-nav-profile").click()
    page.locator('[data-settings-section="profile"]').wait_for()
    # the profile card: confirmed entries attributed plainly, pending ones
    # waiting for one yes — the same flip the chat confirmation makes
    page.wait_for_selector('[data-testid="profile-card"]')
    profile_text = page.locator("body").inner_text()
    assert "What Aether knows about you" in profile_text
    assert "Aether noticed" in profile_text
    assert "you are building a personal assistant you call Aether" in profile_text
    assert page.locator('[data-testid="profile-pending-p-paper"]').count() == 1
    page.click('[data-testid="profile-keep-p-paper"]')
    page.wait_for_timeout(500)
    assert page.locator('[data-testid="profile-pending-p-paper"]').count() == 0
    assert page.locator('[data-testid="profile-confirmed-p-paper"]').count() == 1
    assert "Noted." in page.locator("body").inner_text()

    page.goto(f"{live_server}/#/contacts")
    page.wait_for_selector('[data-testid="contact-row"]')
    page.wait_for_timeout(500)
    text = page.locator("body").inner_text()
    # the dropdown offers only connected apps: Email is configured but not
    # connected, and WhatsApp is not linked
    assert page.locator('[data-testid="contact-app"] option').all_inner_texts() == ["Telegram"]
    # the selected app's own people plus the cross-app rule that counts
    # everywhere — a name over the platform and handle, and the "*" platform
    # reads as "Any platform", never a wildcard
    assert "Sam" in text
    assert "@sam" in text
    assert "sam@example.com" in text
    assert "Any platform" in text
    assert page.locator('[data-testid="contact-row"]').count() == 2
    # the old per-app cards are gone
    assert page.locator('[data-testid="app-card-telegram"]').count() == 0

    # the searchbox filters the list directly below it
    page.fill('[data-testid="contact-search"]', "sam@example")
    assert page.locator('[data-testid="contact-row"]').count() == 1
    page.fill('[data-testid="contact-search"]', "")

    # Everyone opens the selected app to all senders, and survives a reload
    everyone = page.locator('[data-testid="contact-everyone"]')
    assert everyone.get_attribute("aria-pressed") == "false"
    assert "Only the people below" in page.locator('[data-testid="contact-mode-text"]').inner_text()
    everyone.click()
    page.wait_for_timeout(500)
    assert everyone.get_attribute("aria-pressed") == "true"
    assert (
        "Everyone can reach Aether on Telegram right now."
        in page.locator('[data-testid="contact-mode-text"]').inner_text()
    )
    page.reload()
    page.wait_for_selector('[data-testid="contact-mode-text"]')
    assert page.locator('[data-testid="contact-everyone"]').get_attribute("aria-pressed") == "true"
    page.locator('[data-testid="contact-everyone"]').click()
    page.wait_for_timeout(500)
    assert page.locator('[data-testid="contact-everyone"]').get_attribute("aria-pressed") == "false"

    # Add writes the typed name into the selected app's own list
    page.fill('[data-testid="contact-search"]', "@priya")
    page.click('[data-testid="contact-add"]')
    page.wait_for_timeout(500)
    assert page.locator('[data-testid="contact-row"]').count() == 3
    added = page.locator('[data-testid="contact-row"]', has_text="@priya")
    assert added.count() == 1
    added.locator('[data-testid="contact-remove"]').click()
    page.wait_for_timeout(500)
    assert page.locator('[data-testid="contact-row"]').count() == 2

    # a cross-app rule is tagged, and Remove takes it off everywhere
    any_row = page.locator('[data-testid="contact-row"]', has_text="sam@example.com")
    assert "any app" in any_row.inner_text()
    any_row.locator('[data-testid="contact-remove"]').click()
    page.wait_for_timeout(500)
    assert page.locator('[data-testid="contact-row"]').count() == 1


def test_whatsapp_review(page, live_server, token):
    page.add_init_script(f"localStorage.setItem('aether_token', '{token}')")
    page.goto(f"{live_server}/#/tasks")
    card = page.get_by_test_id("approval-card").filter(has_text="First message")
    text = card.inner_text()
    for label in (
        "Sending a WhatsApp message",
        "+12025550100",
        "+12025550102",
        "Here is the itinerary.",
        "itinerary.pdf",
        "PDF document",
        "450 bytes",
    ):
        assert label in text
    _scan(text, "WhatsApp review")
    assert card.get_by_test_id("approve").is_visible()


def test_whatsapp_review_requires_exact_display(page, live_server, token):
    page.add_init_script(f"localStorage.setItem('aether_token', '{token}')")

    def replace_body(route):
        response = route.fetch()
        data = response.json()
        review = next(a for a in data["pending"] if a["tool_name"] == "whatsapp__send")
        review["params"]["body"] = 'whatsapp.send {"operation_id":"write-101"}'
        route.fulfill(response=response, json=data)

    page.route("**/api/approvals*", replace_body)
    page.goto(f"{live_server}/#/tasks")
    card = page.get_by_test_id("approval-card").filter(has_text="cannot be displayed exactly")
    _scan(card.inner_text(), "unreadable WhatsApp review")
    assert card.get_by_test_id("approve").count() == 0
    assert card.get_by_test_id("deny").is_visible()


def test_empty_surface_sections_stay_clean(page, live_server, token) -> None:
    # A service group with nothing in it is one plain line, not a header-only
    # table, a zero badge, or a "0 of 0 on" footer.
    page.add_init_script(f"localStorage.setItem('aether_token', '{token}')")

    def empty_groups(route):
        response = route.fetch()
        data = response.json()
        for group in data.get("groups", []):
            if group.get("key") in ("messaging", "mcp_servers"):
                group["fields"] = []
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(data),
        )

    page.route("**/api/settings/fields", empty_groups)
    page.goto(f"{live_server}/#/settings")
    page.wait_for_timeout(800)

    for key, message in (
        ("mcp_servers", "No app servers are set up yet."),
        ("messaging", "No chat surfaces are connected yet."),
    ):
        page.click(f'[data-testid="settings-nav-{key}"]')
        page.wait_for_timeout(400)
        section = page.locator(f'[data-settings-section="{key}"]')
        text = section.inner_text()
        assert message in text
        assert "SERVICE" not in text
        assert "0 of 0 on" not in text
        assert "0 on" not in text
        assert section.locator(".surface-head").count() == 0
        assert section.locator('[data-testid^="settings-field-"]').count() == 0
        assert (
            page.locator(f'[data-testid="settings-nav-{key}"]').get_attribute("data-active") == "1"
        )


def test_model_fields_are_pickers_over_the_live_catalog(page, live_server, token) -> None:
    # the six model knobs are dropdowns over the fetched catalog: no
    # free-text entry remains, both configured providers list in one
    # dropdown in the provider-prefixed form, and the sentinel words read
    # as what they mean — never as raw knob values on the screen
    page.add_init_script(f"localStorage.setItem('aether_token', '{token}')")
    page.goto(f"{live_server}/#/settings")
    page.get_by_test_id("settings-nav-llm").click()
    page.locator('[data-settings-section="llm"]').wait_for()
    page.wait_for_selector('[data-testid="settings-field-llm.model"]')

    # every model field is the picker's trigger button — the old free-text
    # inputs are gone, and so is the provider field: every model name now
    # carries its own service in front
    for path in (
        "llm.model",
        "llm.image_model",
        "llm.audio_model",
        "llm.video_model",
        "llm.salience_model",
        "llm.embedding_model",
    ):
        trigger = page.locator(f'[data-testid="settings-field-{path}"]')
        assert trigger.evaluate("el => el.tagName") == "BUTTON"
    assert page.locator('[data-testid="settings-field-llm.provider"]').count() == 0

    # unset fields show their meaning, not a blank: a medium with nothing
    # picked is "None (off)", an unset first-pass skim is "Use default"
    assert (
        page.locator('[data-testid="settings-field-llm.image_model"]').inner_text().strip()
        == "None (off)"
    )
    assert (
        page.locator('[data-testid="settings-field-llm.salience_model"]').inner_text().strip()
        == "Use default"
    )

    # the fixture's main model was typed before the dropdown existed — it
    # is kept as saved and said so plainly, never reset to a listed one;
    # the embedding default, a legacy bare id the catalog still serves,
    # reads as itself with no such note
    page.wait_for_selector('[data-testid="settings-model-unknown-llm.model"]')
    assert (
        page.locator('[data-testid="settings-field-llm.model"]').inner_text().strip()
        == "claude-sonnet-5"
    )
    assert (
        "not in the available models — kept as saved"
        in page.locator('[data-testid="settings-model-unknown-llm.model"]').inner_text()
    )
    assert (
        page.locator('[data-testid="settings-field-llm.embedding_model"]').inner_text().strip()
        == "gemini-embedding-001"
    )
    assert page.locator('[data-testid="settings-model-unknown-llm.embedding_model"]').count() == 0

    # opening the main model's picker: both providers' models in one
    # dropdown, grouped under their provider, in the stored display form
    page.click('[data-testid="settings-field-llm.model"]')
    page.wait_for_selector('[data-testid="settings-model-list-llm.model"]')
    model_list = page.locator('[data-testid="settings-model-list-llm.model"]')
    # clicking the box lands in the filter: typing searches immediately
    assert page.locator('[data-testid="settings-model-search-llm.model"]').evaluate(
        "el => el === document.activeElement"
    )
    # a provider that is not up is left out entirely, not shown as a dead
    # group with its error text
    assert "OLLAMA" not in model_list.inner_text()
    assert "couldn't be reached" not in model_list.inner_text()
    assert "ANTHROPIC" in model_list.inner_text()
    assert "GEMINI" in model_list.inner_text()
    assert "NVIDIA" in model_list.inner_text()
    assert (
        model_list.locator('[data-testid="settings-model-option-anthropic/claude-opus-5"]')
        .inner_text()
        .strip()
        == "anthropic/claude-opus-5"
    )
    assert (
        model_list.locator('[data-testid="settings-model-option-gemini/gemini-2.5-flash"]').count()
        == 1
    )
    # NVIDIA's vendor ids pool into the same dropdown, in the prefixed form
    # the registry routes
    assert (
        model_list.locator(
            '[data-testid="settings-model-option-nvidia/meta/llama-3.2-90b-vision-instruct"]'
        ).count()
        == 1
    )
    # the typed value rides in the list too — kept selectable, never dropped
    assert (
        model_list.locator('[data-testid="settings-model-option-unknown-llm.model"]').count() == 1
    )

    # the filter narrows to what matches
    page.fill('[data-testid="settings-model-search-llm.model"]', "gemini-2.5")
    page.wait_for_timeout(200)
    assert (
        model_list.locator('[data-testid="settings-model-option-anthropic/claude-opus-5"]').count()
        == 0
    )
    assert (
        model_list.locator('[data-testid="settings-model-option-gemini/gemini-2.5-flash"]').count()
        == 1
    )
    # and it forgives the way people say a name: spaced and dotted finds
    # the dashed id — no exact typing anywhere
    page.fill('[data-testid="settings-model-search-llm.model"]', "gemini 3.1 flash")
    page.wait_for_timeout(200)
    assert (
        model_list.locator(
            '[data-testid="settings-model-option-gemini/gemini-3.1-flash-lite"]'
        ).count()
        == 1
    )
    assert (
        model_list.locator('[data-testid="settings-model-option-anthropic/claude-opus-5"]').count()
        == 0
    )
    page.fill('[data-testid="settings-model-search-llm.model"]', "")

    # the refresh button refetches the catalog — the fake's held-back model
    # appears, proving the round trip rides all the way to the provider
    page.click('[data-testid="settings-models-refresh-llm.model"]')
    page.wait_for_selector(
        '[data-testid="settings-model-list-llm.model"] '
        '[data-testid="settings-model-option-anthropic/claude-opus-4-1"]'
    )

    # picking a model stores the full prefixed form and saves it — the
    # trigger keeps reading it, no reset link appears, the note is gone
    page.click('[data-testid="settings-model-option-gemini/gemini-2.5-flash"]')
    assert (
        page.locator('[data-testid="settings-field-llm.model"]').inner_text().strip()
        == "gemini/gemini-2.5-flash"
    )
    page.click('[data-testid="settings-save-llm.model"]')
    page.wait_for_timeout(500)
    assert (
        page.locator('[data-testid="settings-field-llm.model"]').inner_text().strip()
        == "gemini/gemini-2.5-flash"
    )
    assert page.locator('[data-testid="settings-reset-llm.model"]').count() == 0
    assert page.locator('[data-testid="settings-model-unknown-llm.model"]').count() == 0

    # a perception knob offers both its meanings, and picking one stores
    # the word behind it — "Use default" for the main model's own eyes
    page.click('[data-testid="settings-field-llm.image_model"]')
    page.wait_for_selector('[data-testid="settings-model-list-llm.image_model"]')
    image_list = page.locator('[data-testid="settings-model-list-llm.image_model"]')
    # the same pooled catalog feeds a capability field — NVIDIA's vision
    # model is offered here without a provider-specific picker
    assert (
        image_list.locator(
            '[data-testid="settings-model-option-nvidia/meta/llama-3.2-90b-vision-instruct"]'
        ).count()
        == 1
    )
    assert (
        image_list.locator('[data-testid="settings-model-option-off"]').inner_text().strip()
        == "None (off)"
    )
    assert (
        image_list.locator('[data-testid="settings-model-option-default"]').inner_text().strip()
        == "Use default"
    )
    page.click('[data-testid="settings-model-option-default"]')
    page.click('[data-testid="settings-save-llm.image_model"]')
    page.wait_for_timeout(500)
    assert (
        page.locator('[data-testid="settings-field-llm.image_model"]').inner_text().strip()
        == "Use default"
    )

    # "None (off)" is pickable the same way and disables the medium
    page.click('[data-testid="settings-field-llm.audio_model"]')
    page.wait_for_selector('[data-testid="settings-model-list-llm.audio_model"]')
    page.click(
        '[data-testid="settings-model-list-llm.audio_model"] [data-testid="settings-model-option-off"]'
    )
    page.click('[data-testid="settings-save-llm.audio_model"]')
    page.wait_for_timeout(500)
    assert (
        page.locator('[data-testid="settings-field-llm.audio_model"]').inner_text().strip()
        == "None (off)"
    )

    # each field offers only the meanings it can really take: the
    # first-pass skim has both its meanings; memory search is a real
    # on/off choice, so it offers off and no default
    page.click('[data-testid="settings-field-llm.salience_model"]')
    page.wait_for_selector('[data-testid="settings-model-list-llm.salience_model"]')
    salience_list = page.locator('[data-testid="settings-model-list-llm.salience_model"]')
    assert salience_list.locator('[data-testid="settings-model-option-default"]').count() == 1
    assert salience_list.locator('[data-testid="settings-model-option-off"]').count() == 1
    # close the open dropdown (its trigger toggles) before the next one —
    # the open list overlays the rows below
    page.click('[data-testid="settings-field-llm.salience_model"]')
    page.wait_for_selector(
        '[data-testid="settings-model-list-llm.salience_model"]', state="detached"
    )
    page.mouse.wheel(0, 120)
    page.click('[data-testid="settings-field-llm.embedding_model"]')
    page.wait_for_selector('[data-testid="settings-model-list-llm.embedding_model"]')
    embedding_list = page.locator('[data-testid="settings-model-list-llm.embedding_model"]')
    assert embedding_list.locator('[data-testid="settings-model-option-off"]').count() == 1
    assert embedding_list.locator('[data-testid="settings-model-option-default"]').count() == 0
    assert (
        embedding_list.locator(
            '[data-testid="settings-model-option-gemini/gemini-embedding-001"]'
        ).count()
        == 1
    )

    # and the open dropdown speaks the same plain language as the rest
    _scan(page.locator("body").inner_text(), "settings (model picker open)")


def test_work_explains_waiting_and_recovers_a_stale_edit(page, live_server, token):
    page.add_init_script(f"localStorage.setItem('aether_token', '{token}')")
    page.goto(f"{live_server}/#/tasks/work")
    work = page.get_by_role("region", name="Ongoing work")
    work.get_by_text("Waiting for: Choose the entrance").wait_for()
    assert "Last confirmed progress: Measured the rooms" in work.inner_text()
    assert "Next step: Send the selected layout" in work.inner_text()
    work.get_by_role("button", name="Review and accept").click()
    assert "Measured the rooms" in work.get_by_label("Steps", exact=True).input_value()
    assert work.get_by_label("Scope", exact=True).input_value() == "local"
    work.get_by_label("Quality checks").fill("Compare the measurements")
    work.get_by_role("button", name="Go back").click()
    work.get_by_role("button", name="Resume").click()
    work.get_by_label("How was the blocker resolved?").fill("North entrance")
    work.get_by_role("button", name="Confirm change").click()
    work.get_by_text("Work or access changed.", exact=False).wait_for()
    work.get_by_role("button", name="Resume").click()
    assert not work.get_by_label("How was the blocker resolved?").input_value()
    _scan(work.inner_text(), "saved work")


def test_output_comparison_and_exact_local_download(page, live_server, token):
    page.add_init_script(f"localStorage.setItem('aether_token', '{token}')")
    page.goto(f"{live_server}/#/tasks/work")
    work = page.get_by_role("region", name="Ongoing work")

    def click(name):
        work.get_by_role("button", name=name, exact=True).click()

    click("Review version 1")
    work.get_by_text("Front entrance", exact=True).wait_for()
    assert not work.get_by_text("Approve and download", exact=False).count()
    click("Review version 2")
    work.get_by_text("North entrance", exact=True).wait_for()
    assert "Front entrance" in work.inner_text()
    _scan(work.inner_text(), "output comparison")
    click("Refresh work")
    work.get_by_text("North entrance", exact=True).wait_for(state="detached")
    assert not work.get_by_text("Front entrance", exact=True).count()
    click("Review version 1")
    work.get_by_text("Front entrance", exact=True).wait_for()
    click("Review version 2")
    click("Save revision")
    assert work.locator("textarea[name=draft]").input_value() == "North entrance"
    click("Go back")
    click("Request changes")
    work.get_by_label("What needs to change?", exact=False).fill("Check access")
    click("Go back")
    click("Select this version")
    assert "History stays" in work.inner_text()
    click("Go back")
    with page.expect_download() as download:
        click("Approve and download version 2 to this browser")
    assert download.value.path().read_bytes() == b"North entrance"
    work.get_by_text("Download requested.", exact=False).wait_for()


def test_review_and_remove_private_handoff(page, live_server, token):
    page.add_init_script(f"localStorage.setItem('aether_token', '{token}')")
    page.goto(f"{live_server}/#/tasks/work")
    work = page.get_by_role("region", name="Ongoing work")

    def click(label):
        work.get_by_role("button", name=label, exact=True).click()

    click("Prepare handoff")
    work.get_by_label("Private destination").select_option(
        label="Telegram private chat for account 1"
    )
    work.get_by_label("What to share").select_option(label="Objective and Layout notes, version 2")
    click("Review text")
    form = work.locator("form")
    form.get_by_text("North entrance", exact=False).wait_for()
    assert (
        "Front entrance" not in form.inner_text() and "Measured the rooms" not in form.inner_text()
    )
    assert "Nothing is sent" in form.inner_text()
    _scan(work.inner_text(), "handoff review")
    click("Allow for 15 minutes")
    work.get_by_text("Created a private reference.", exact=False).wait_for()
    page.context.grant_permissions(["clipboard-read", "clipboard-write"])
    click("Copy private reference")
    work.get_by_text("Reference copied.", exact=False).wait_for()
    assert page.evaluate("navigator.clipboard.readText() ").startswith("/handoff ")
    assert "/handoff" not in work.inner_text()
    _scan(work.inner_text(), "linked work")
    click("Remove handoff")
    click("Confirm change")
    work.get_by_text("Removed the handoff.", exact=False).wait_for()
    work.get_by_role("button", name="Prepare handoff").wait_for()


def test_review_and_stop_draft_checks(page, live_server, token):
    page.add_init_script(f"localStorage.setItem('aether_token', '{token}')")
    page.goto(f"{live_server}/#/tasks/work")
    work = page.get_by_role("region", name="Ongoing work")

    def click(name):
        work.get_by_role("button", name=name, exact=True).click()

    click("Redirect")
    work.get_by_label("Objective", exact=True).fill("Check entrance notes")
    click("Confirm change")
    click("Plan draft checks")
    work.get_by_label("Draft to check").select_option(label="Layout notes, version 2")
    click("Start reviewed checks")
    work.get_by_text("Choose at least one check before starting.", exact=True).wait_for()
    work.get_by_label("Required text").fill("North")
    work.get_by_label("Maximum words").fill("25")
    click("Start reviewed checks")
    work.get_by_text("0 of 2 checks verified.", exact=False).wait_for()
    assert "Required text: North" in work.inner_text()
    _scan(work.inner_text(), "draft checks")
    click("Stop checks")
    click("Confirm change")
    work.get_by_role("button", name="Plan draft checks").wait_for()
    assert "historical only" in work.inner_text()


def test_private_review_and_notice_controls(page, live_server, token):
    page.add_init_script(f"localStorage.setItem('aether_token', '{token}')")
    page.goto(f"{live_server}/#/tasks/review")
    review = page.get_by_role("region", name="Work review")

    def click(name):
        review.get_by_role("button", name=name, exact=True).click()

    click("Start private review")
    review.get_by_text("Waiting: Choose the layout").wait_for()
    daily = review.get_by_label("Daily brief for new changes")
    assert not daily.is_checked()
    daily.check()
    click("Save notice settings")
    review.get_by_text("Choose a verified private chat for notices.").wait_for()
    review.get_by_label("Private destination").select_option(
        label="Telegram private chat for account 1"
    )
    click("Save notice settings")
    review.get_by_text("Review updated.").wait_for()
    click("Mute work updates")
    click("Unmute work updates")
    click("Snooze one hour")
    review.get_by_text("No changes to review.").wait_for()
    assert daily.is_checked()
    _scan(review.inner_text(), "work review")
    click("Stop and clear review")
    review.get_by_text("Review stopped and feedback removed.").wait_for()


def test_activity_replaces_home(page, live_server, token):
    page.add_init_script(f"localStorage.setItem('aether_token', '{token}')")
    for url in (live_server, f"{live_server}/#/home"):
        page.goto(url)
        assert page.get_by_test_id("page-title").inner_text() == "Live Activity"
        assert not page.locator('a[href="#/home"]').count()


def test_tasks_manage_responsibilities_and_show_private_delivery(page, live_server, token):
    page.add_init_script(f"localStorage.setItem('aether_token', '{token}')")
    page.goto(f"{live_server}/#/tasks/responsibilities")
    page.get_by_text("Ongoing responsibilities", exact=True).wait_for()
    assert not page.get_by_role("region", name="Saved priorities").count()
    page.get_by_role("button", name="Add responsibility").click()
    page.get_by_label("Responsibility 1").fill("Monitor the river crossing.")
    page.get_by_text("Private chats: Telegram, WhatsApp").wait_for()
    page.get_by_label("Read permitted connected apps").uncheck()
    page.get_by_label("Public searches (optional)").fill("river bulletin")
    page.get_by_label("Public pages (optional)").fill("https://example.invalid/status")
    page.get_by_label("Pause this responsibility").check()
    page.get_by_role("button", name="Add responsibility").click()
    page.get_by_label("Responsibility 2").fill("Review my incoming invitations.")
    page.get_by_role("button", name="Save responsibilities").click()
    page.get_by_text("Responsibilities saved.").wait_for()
    page.reload()
    assert page.get_by_label("Public searches (optional)").first.input_value() == "river bulletin"
    assert page.get_by_label("Pause this responsibility").first.is_checked()
    assert (
        page.get_by_label("Public pages (optional)").first.input_value()
        == "https://example.invalid/status"
    )
    assert page.get_by_label("Responsibility 2").input_value() == "Review my incoming invitations."
    assert not page.get_by_label("Read permitted connected apps").first.is_checked()
    page.on("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name="Clear responsibilities").click()
    page.get_by_text("Responsibilities cleared. Background mail checks are unchanged.").wait_for()
    page.get_by_role("link", name="Background", exact=True).click()
    page.get_by_text(
        "Prepared work delivered to all connected private chats.", exact=False
    ).first.wait_for()
    assert "library" not in page.locator("body").inner_text()
    delivery = page.get_by_role("row").filter(has_text="Prepared work delivered")
    useful = delivery.get_by_role("button", name="Useful", exact=True)
    useful.click()
    useful.wait_for(state="detached")


def test_discussion_preview_is_editable_and_never_saves_on_open(page, live_server, token):
    page.add_init_script(f"localStorage.setItem('aether_token', '{token}')")
    changes = []

    def work(route):
        reply = route.fetch()
        route.fulfill(response=reply, json={**reply.json(), "can_review_topics": True})

    def submit(route):
        if route.request.method != "POST":
            return route.fallback()
        changes.append(route.request.post_data_json)
        route.fulfill(
            status=409,
            json={"detail": "Work or access changed. Refresh and review before trying again."},
        )

    page.route("**/api/work", work)
    page.route("**/api/work/*", submit)
    page.route(
        "**/api/work/topics",
        lambda route: route.fulfill(
            json={
                "choices": [
                    {"plain": "Telegram", "text": "Arrange the meeting", "review": "a" * 64}
                ],
                "access_revision": 1,
            }
        ),
    )
    page.goto(f"{live_server}/#/tasks/work")
    region = page.get_by_role("region", name="Ongoing work")
    region.get_by_role("button", name="Start from a discussion").click()
    region.get_by_role("button", name="Review as work").click()
    assert region.get_by_label("Objective", exact=True).input_value() == "Arrange the meeting"
    region.get_by_label("Title", exact=True).fill("Planning")
    region.get_by_label("Objective", exact=True).fill("Choose a date")
    assert not changes
    _scan(region.inner_text(), "topic review")
    region.get_by_role("button", name="Confirm change").click()
    region.get_by_text("Work or access changed.", exact=False).wait_for()
    assert (
        len(changes) == 1
        and changes[0]["objective"] == "Choose a date"
        and changes[0]["topic_review"] == "a" * 64
    )
    assert "Arrange the meeting" not in region.inner_text()


def test_files_show_plain_names_and_comparison(page, live_server, token):
    page.add_init_script(f"localStorage.setItem('aether_token', '{token}')")
    page.goto(f"{live_server}/#/files")
    page.get_by_text("the-plan.png", exact=True).first.wait_for()
    page.get_by_role("checkbox", name="Compare the-plan.png").check()
    page.get_by_role("checkbox", name="Compare site-tour.mp4").check()
    page.get_by_text("Download original", exact=True).first.wait_for()
    assert page.get_by_text("Download original", exact=True).count() == 2
    _scan(page.locator("body").inner_text(), "Files")
