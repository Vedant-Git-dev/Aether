"""The direct-provider panel walk: Gmail setup, the callback, Drive's file
picker setup, LinkedIn setup, and disconnect.

The dev fixture's provider runtime is the real route surface with in-memory
Gmail, Calendar, Drive, and Docs cards on one Google connection, plus GitHub
and LinkedIn cards. The OAuth browser tab is skipped by landing the callback
directly, which is the same state-only route the provider calls.
"""

from __future__ import annotations

import pytest

pytestmark = pytest.mark.e2e


def _set_token(page, token: str) -> None:
    page.add_init_script(f"localStorage.setItem('aether_token', '{token}')")


def test_direct_apps_use_their_official_icons(page, live_server, token) -> None:
    _set_token(page, token)
    page.goto(f"{live_server}/#/apps")
    page.wait_for_selector('[data-testid="provider-grid"]')

    icons = {
        "gmail": "icon-gmail.png",
        "calendar": "icon-calendar.png",
        "drive": "icon-drive.png",
        "docs": "icon-docs.png",
        "github": "icon-github.png",
        "linkedin": "icon-linkedin.png",
    }
    for key, filename in icons.items():
        src = page.locator(f'[data-testid="provider-{key}"] img').first.get_attribute("src")
        assert filename in (src or "")


def test_github_token_card_connects_and_disconnects(page, live_server, token) -> None:
    _set_token(page, token)
    page.goto(f"{live_server}/#/apps")
    page.wait_for_selector('[data-testid="provider-github"]')

    card = page.locator('[data-testid="provider-github"]')
    assert "Not connected" in card.inner_text()
    assert "Use browser sign-in" in card.inner_text()

    card.get_by_role("button", name="Connect").click()
    card.get_by_placeholder("GitHub fine-grained personal access token").wait_for()
    assert "Fine-grained tokens" in card.inner_text()
    assert "Open the token page" in card.inner_text()
    card.get_by_placeholder("GitHub fine-grained personal access token").fill("github_pat_e2e")
    card.locator('input[type="date"]').fill("2026-12-31")
    card.get_by_role("button", name="Save token").click()

    page.wait_for_selector('[data-testid="provider-github"]:has-text("octocat")')
    card = page.locator('[data-testid="provider-github"]')
    assert "octocat" in card.inner_text()
    assert "Token connection" in card.inner_text()
    assert "Use browser sign-in" in card.inner_text()

    card.get_by_role("button", name="Disconnect").click()
    page.wait_for_selector('[data-testid="provider-github"]:has-text("Not connected")')


def test_returning_from_consent_refreshes_drive_and_docs(page, live_server, token) -> None:
    _set_token(page, token)
    callback = f"{live_server}/api/oauth/google/callback"
    page.goto(f"{callback}?code=mail-calendar&state=e2e")
    cards = [page.get_by_test_id(f"provider-{app}") for app in ("drive", "docs")]
    for card in cards:
        card.get_by_role("button", name="Allow file access").wait_for()
        assert "Account connected" in card.inner_text()
        assert "the files you pick" in card.get_by_test_id("scope-note").inner_text()
    assert page.get_by_test_id("drive-picker").count() == 0

    consent = page.context.new_page()
    consent.goto(f"{callback}?code=e2e&state=e2e")
    consent.close()
    page.bring_to_front()
    # Headless Chromium can keep background tabs focused.
    page.evaluate("window.dispatchEvent(new Event('focus'))")
    for card in cards:
        card.get_by_role("button", name="Disconnect").wait_for()
        assert "3 actions" in card.inner_text()
        assert card.get_by_test_id("scope-note").count() == 0
    page.get_by_test_id("drive-picker").wait_for()


def test_drive_picker_setup_is_saved_from_the_panel(page, live_server, token) -> None:
    _set_token(page, token)
    page.goto(f"{live_server}/#/apps")
    page.wait_for_selector('[data-testid="provider-gmail"]')

    card = page.locator('[data-testid="provider-gmail"]')
    card.get_by_role("button", name="Set up").click()
    form = card.locator("form")
    form.get_by_placeholder("Client ID").fill("client-id.apps.googleusercontent.com")
    form.get_by_placeholder("Client secret").fill("client-secret")
    form.get_by_role("button", name="Save client").click()
    page.wait_for_selector('[data-testid="provider-gmail"]:has-text("Not connected")')

    page.goto(f"{live_server}/api/oauth/google/callback?code=e2e&state=e2e")
    page.wait_for_selector('[data-testid="provider-drive"]:has-text("Connected")')

    picker = page.locator('[data-testid="drive-picker"]')
    picker.get_by_placeholder("Google API key").fill("picker-api-key")
    picker.get_by_placeholder("Google Cloud project number").fill("123456")
    picker.get_by_role("button", name="Save picker setup").click()
    page.wait_for_selector('[data-testid="drive-picker"]:has-text("Choose files")')
    assert "Choose the Google Docs" in picker.inner_text()


def test_linkedin_setup_callback_note_and_disconnect(page, live_server, token) -> None:
    _set_token(page, token)
    page.goto(f"{live_server}/#/apps")
    page.wait_for_selector('[data-testid="provider-linkedin"]')

    card = page.locator('[data-testid="provider-linkedin"]')
    assert "Setup needed" in card.inner_text()
    assert "60 days" in card.inner_text()
    # setup details are not a default-open menu: the card waits for the click
    assert card.locator("form").count() == 0

    card.get_by_role("button", name="Set up").click()
    form = card.locator("form")
    form.get_by_placeholder("Client ID").fill("linkedin-client-id")
    form.get_by_placeholder("Client secret").fill("linkedin-client-secret")
    form.get_by_role("button", name="Save client").click()
    page.wait_for_selector('[data-testid="provider-linkedin"]:has-text("Not connected")')

    page.goto(f"{live_server}/api/oauth/linkedin/callback?code=e2e&state=e2e")
    page.wait_for_selector('[data-testid="provider-linkedin"]:has-text("Connected")')
    card = page.locator('[data-testid="provider-linkedin"]')
    assert "ada@example.com" in card.inner_text()
    assert "60 days" in card.inner_text()

    card.get_by_role("button", name="Disconnect").click()
    page.wait_for_selector('[data-testid="provider-linkedin"]:has-text("Not connected")')


def test_direct_gmail_setup_callback_and_disconnect(page, live_server, token) -> None:
    _set_token(page, token)
    page.goto(f"{live_server}/#/apps")
    page.wait_for_selector('[data-testid="provider-gmail"]')

    card = page.locator('[data-testid="provider-gmail"]')
    assert "Setup needed" in card.inner_text()
    assert card.locator("form").count() == 0
    calendar = page.locator('[data-testid="provider-calendar"]')
    assert "Google Calendar" in calendar.inner_text()
    assert "Setup needed" in calendar.inner_text()

    card.get_by_role("button", name="Set up").click()
    card.locator("form").wait_for()
    assert "Add this redirect URI exactly" in card.inner_text()
    assert "GOOGLE_CLIENT_ID" not in card.inner_text()  # setup steps are plain
    form = card.locator("form")
    form.get_by_placeholder("Client ID").fill("client-id.apps.googleusercontent.com")
    form.get_by_placeholder("Client secret").fill("client-secret")
    form.get_by_role("button", name="Save client").click()

    page.wait_for_selector('[data-testid="provider-gmail"]:has-text("Not connected")')

    # the browser would land here after consent; the fake runtime stores
    # the connection and the real route redirects back to the panel
    page.goto(f"{live_server}/api/oauth/google/callback?code=e2e&state=e2e")
    page.wait_for_selector('[data-testid="provider-gmail"]:has-text("Connected")')
    card = page.locator('[data-testid="provider-gmail"]')
    assert "me@example.com" in card.inner_text()
    assert "Connected" in page.locator('[data-testid="provider-calendar"]').inner_text()

    card.get_by_role("button", name="Disconnect").click()
    page.wait_for_selector('[data-testid="provider-gmail"]:has-text("Not connected")')
    page.reload()
    card.get_by_role("button", name="Connect", exact=True).wait_for()
    assert "me@example.com" in calendar.inner_text()
    card.get_by_role("button", name="Connect", exact=True).click()
    card.get_by_role("button", name="Disconnect").wait_for()
    assert "me@example.com" in card.inner_text()

    drive = page.get_by_test_id("provider-drive")
    drive.get_by_role("button", name="Disconnect").click()
    drive.get_by_role("button", name="Connect", exact=True).wait_for()
    page.reload()
    drive.get_by_role("button", name="Connect", exact=True).wait_for()
    for sibling in (card, calendar, page.get_by_test_id("provider-docs")):
        assert "me@example.com" in sibling.inner_text()
