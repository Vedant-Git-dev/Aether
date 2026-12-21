"""Browser E2E smoke tests against the real frontend + real FastAPI routes,
backed by the in-memory dev fixture (tests/e2e/dev_server.py) instead of
Postgres. Opt-in: set AETHER_TEST_E2E=1 and run `playwright install
chromium` once first — see CONTRIBUTING.md.

These replace manual screenshot-driven verification with something that
fails loudly and repeatably: real navigation, a real approve round-trip
against the fake backend, real filtering of real DOM rows, and a real
reload to prove persistence. Selectors are data-testid based — the panel
is a React app now (source in webapp/), and every interactive element it
exposes for these tests carries a stable testid.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.e2e


def _set_token(page, token: str) -> None:
    page.add_init_script(f"localStorage.setItem('aether_token', '{token}')")


def test_every_nav_route_loads(page, live_server, token) -> None:
    _set_token(page, token)
    # boot the SPA on a real page first, then hop routes
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="page-title"]')

    routes = {
        "activity": "Live Activity",
        "tasks": "Tasks",
        "alerts": "Alerts",
        "memory": "Memory & Context",
        "audit": "Audit Log",
        "traces": "Decision Traces",
        "policy": "Authorization & Policies",
        "apps": "Apps & Permissions",
        "settings": "Settings",
    }
    for path, title in routes.items():
        page.goto(f"{live_server}/#/{path}")
        page.wait_for_selector(f'[data-testid="page-title"]:has-text("{title}")')
    assert page.locator('[data-testid="toast"]').count() == 0  # no error toasts along the way


def test_apps_page_hides_settings_and_the_legacy_hub(page, live_server, token) -> None:
    _set_token(page, token)
    page.goto(f"{live_server}/#/apps")
    page.wait_for_selector('[data-testid="provider-grid"]')
    page.wait_for_selector('[data-testid="integration-s-mail"]')

    # screen vision and the contact allowlist are features, not apps —
    # they belong on their own settings surfaces, not this page
    assert page.locator('[data-testid="integration-screen-vision"]').count() == 0
    assert page.locator('[data-testid="integration-contacts"]').count() == 0
    # the old app hub is gone even if its config entry is still present
    assert page.locator('[data-testid="integration-s-composio"]').count() == 0

    assert page.locator('[data-testid="integration-c-telegram"]').count() == 1
    assert page.locator('[data-testid="integration-c-discord"]').count() == 0
    assert page.locator('[data-testid="available-discord"]').count() == 1
    text = page.locator("body").inner_text().upper()
    assert "CHAT CHANNELS" in text
    assert (
        page.locator('[data-testid="integration-c-telegram"] + [data-testid="whatsapp"]').count()
        == 1
    )
    assert "APPS AETHER ACTS THROUGH" in text
    assert "AVAILABLE CHAT SURFACES" in text


def test_proactive_task_decision_reaches_the_fake_backend(page, live_server, token) -> None:
    _set_token(page, token)
    page.goto(f"{live_server}/#/tasks")
    page.wait_for_selector('[data-testid="proactive-row"]')
    assert page.locator('[data-testid="proactive-approve-2"]').count() == 1

    page.locator('[data-testid="proactive-approve-2"]').click()
    page.wait_for_timeout(500)

    # the verdict button is gone once decided
    assert page.locator('[data-testid="proactive-approve-2"]').count() == 0


def test_activity_source_filter_actually_filters(page, live_server, token) -> None:
    _set_token(page, token)
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="event-row"]')
    assert page.locator('[data-testid="event-row"]').count() == 9

    page.select_option('[data-testid="filter-source"]', "mail")
    rows = page.locator('[data-testid="event-row"]')
    assert rows.count() == 2
    assert "EMAIL" in rows.first.inner_text().upper()  # the mail source is labelled "Email"

    page.select_option('[data-testid="filter-source"]', "")
    assert page.locator('[data-testid="event-row"]').count() == 9


def test_personality_text_survives_a_full_reload(page, live_server, token) -> None:
    _set_token(page, token)
    page.goto(f"{live_server}/#/settings")
    page.wait_for_selector('[data-testid="personality-input"]')

    text = "Be extremely terse. Never use emoji."
    page.fill('[data-testid="personality-input"]', text)
    page.click('[data-testid="personality-save"]')
    page.wait_for_selector('[data-testid="personality-status"]:has-text("Saved")')

    page.reload()
    page.wait_for_selector('[data-testid="personality-input"]')
    assert page.input_value('[data-testid="personality-input"]') == text


def test_trace_row_expands_to_show_its_detail(page, live_server, token) -> None:
    _set_token(page, token)
    page.goto(f"{live_server}/#/traces")
    page.wait_for_selector('[data-testid="trace-row"]')
    assert page.locator('[data-testid="trace-row"]').count() == 4  # one per kind in the dev fixture

    # expand the turn trace — the detail lazy-fetches /api/traces/1
    page.locator('[data-testid="trace-head"]', has_text="can you confirm thursday at 4?").click()
    # wait for real detail rows — the Loading… text stands in while the fetch is in flight
    page.wait_for_selector('[data-testid="trace-row"][data-open="1"] [data-testid="trace-line"]')
    detail = page.locator('[data-testid="trace-row"][data-open="1"]')
    assert "can you confirm thursday at 4?" in detail.inner_text()
    assert "approval #1" in detail.inner_text()
    assert detail.locator('[data-testid="trace-call"]').count() == 4

    # clicking again collapses it
    page.locator('[data-testid="trace-row"][data-open="1"] [data-testid="trace-head"]').click()
    assert page.locator('[data-testid="trace-row"][data-open="1"]').count() == 0


def test_no_token_shows_the_honest_empty_state_not_a_crash(page, live_server) -> None:
    page.goto(f"{live_server}/#/tasks")
    page.wait_for_selector("text=No API token set")
    assert page.locator('[data-testid="proactive-row"]').count() == 0


def test_reviewed_approval_reaches_only_its_card(page, live_server, token):
    _set_token(page, token)
    page.goto(f"{live_server}/#/tasks")
    page.wait_for_selector('[data-testid="proactive-row"]')
    card = page.get_by_test_id("approval-card").filter(has_text="Works for me.")
    card.wait_for(state="visible")
    assert (
        "I missed “Thursday reply”, scheduled for 2026-12-17 18:00 IST. It has not run. Run it once now?"
        in card.inner_text()
    )
    with page.expect_response("**/api/approvals/1/decide") as result:
        card.get_by_test_id("deny").click()
    assert result.value.json() == {"ok": True, "status": "denied"}
    card.wait_for(state="detached")
    assert page.get_by_test_id("approval-card").filter(has_text="confirmed for 4pm").count() == 1


def test_owner_ids_round_trip_in_settings(page, live_server, token):
    _set_token(page, token)
    page.goto(f"{live_server}/#/settings")
    page.get_by_test_id("settings-field-agent.tick_seconds").wait_for()
    for app, value in [("telegram", "123456789"), ("discord", "987654321012345679")]:
        path = f"messaging.{app}.owner_id"
        field = page.get_by_test_id(f"settings-field-{path}")
        assert field.count() == 1
        assert field.get_attribute("placeholder") == f"Enter {app.title()} owner ID"
        assert field.evaluate("el => getComputedStyle(el).borderTopColor") != "rgba(0, 0, 0, 0)"
        field.fill(value)
        with page.expect_response(f"**/api/settings/fields/{path}") as result:
            page.get_by_test_id(f"settings-save-{path}").click()
        assert result.value.ok
        page.reload()
        assert field.input_value() == value


def test_cancel_each_kind(page, live_server, token):
    from playwright.sync_api import expect

    _set_token(page, token)
    page.goto(f"{live_server}/#/alerts")
    for title in ("Landlord", "Send the invoice", "follow up with sam re: thursday"):
        row = page.get_by_test_id("alert-row").filter(has_text=title)
        row.get_by_role("button", name="Cancel", exact=True).click()
        expect(row).to_contain_text("cancelled", ignore_case=True)
    page.reload()
    expect(page.get_by_test_id("alert-row").filter(has_text="cancelled")).to_have_count(3)


@pytest.mark.parametrize("personal", [True, False])
def test_link_whatsapp(page, live_server, token, personal):
    _set_token(page, token)
    page.goto(f"{live_server}/#/apps")
    card = page.get_by_test_id("whatsapp")
    if personal:
        card.get_by_role("switch", name="Connect WhatsApp").click()
    else:
        card.get_by_text("Connect", exact=True).click()
    copy = page.get_by_text("We recommend a separate number for Aether.", exact=True)
    assert copy.count() == 1
    card.get_by_text("Personal account" if personal else "Separate number", exact=True).click()
    assert copy.count() == 0
    if not personal:
        card.locator("input").fill("+12025550101")
    card.get_by_text("Show QR code").click()
    card.locator("svg[role=img]").wait_for()
    card.get_by_text("Confirm account").click()
    if personal:
        card.get_by_text("Message yourself", exact=False).wait_for()
        assert card.locator("strong").count() == 0
    else:
        card.locator("strong").wait_for()
    card.get_by_text("Disconnect").wait_for()
    page.reload()
    card.get_by_text("Configure").click()
    card.get_by_text("Disconnect").wait_for()
    if personal:
        page.route("**/api/whatsapp/contacts*", lambda route: route.fulfill(json=[]), times=1)
    page.goto(f"{live_server}/#/contacts")
    page.get_by_test_id("contact-app").select_option("whatsapp")
    if personal:
        field = page.get_by_test_id("contact-search")
        field.focus()
        choices = page.get_by_role("list", name="People and groups")
        choices.get_by_text("Friends (1 of 2)", exact=True).wait_for()
        page.get_by_role("button", name="Refresh contacts").click()
        field.fill("saM")
        choices.get_by_text("+12025550102").wait_for()
        assert choices.get_by_role("button").count() == 2
        field.fill("555-0109")
        choices.get_by_text("+12025550109").wait_for()
        field.fill("(202) 555-0103")
        assert choices.get_by_role("button").count() == 1
        field.press("Enter")
        assert page.get_by_test_id("contact-row").count() == 0
        choices.get_by_text("+12025550103").click()
        page.get_by_test_id("contact-row").filter(has_text="+12025550103").wait_for()
        field.fill("+1 (202) 555-0103")
        assert page.get_by_test_id("contact-row").count() == 1
        field.fill("sam")
        assert page.get_by_test_id("contact-row").filter(has_text="Sam").count() == 1
        field.fill("alex")
        choices.get_by_text("Account ending in 2345").wait_for()
        assert "@lid" not in page.locator("body").inner_text()
        choices.get_by_text("Alex Hill").click()
        page.get_by_test_id("contact-row").filter(has_text="Alex Hill").wait_for()
        assert "@lid" not in page.locator("body").inner_text()
        field.fill("friends")
        choices.get_by_text("Friends (1 of 2)", exact=True).click()
        page.get_by_test_id("contact-row").filter(has_text="Friends (1 of 2)").wait_for()
        page.get_by_text("Confirm chat access").click()
        page.get_by_test_id("contact-row").filter(has_text="Friends").first.wait_for()
        assert "@g.us" not in page.locator("body").inner_text()
    else:
        page.get_by_text("All chats and joined groups", exact=False).wait_for()
    page.goto(f"{live_server}/#/apps")
    card.get_by_text("Configure").click()
    card.get_by_text("Disconnect").click()
    card.get_by_text("Connect", exact=True).wait_for()

    if personal:
        card.get_by_text("Connect", exact=True).click()
        card.get_by_text("Manage saved history").click()
        card.get_by_text("Delete history", exact=True).click()
        card.get_by_text("Delete permanently", exact=True).click()
        card.get_by_text("No saved WhatsApp history.").wait_for()
