"""Phone-approved panel sign-in in a real browser.

The fixture plays the phone: it shows an intent code, refuses to consent until
asked, and issues a session bearer only for the exact code it approved. These
tests hold the browser to the same rule.
"""

from __future__ import annotations

import base64
import json
import re

import pytest
from playwright.sync_api import expect

pytestmark = pytest.mark.e2e


def _control(page, live_server: str, **body) -> None:
    response = page.request.post(f"{live_server}/__e2e/vault-state", data=json.dumps(body))
    assert response.ok


def _intent16(code: str) -> str:
    raw = base64.urlsafe_b64decode(code + "=" * (-len(code) % 4))
    return base64.urlsafe_b64encode(raw[:16]).rstrip(b"=").decode()


def _approve(page, live_server: str, code: str) -> None:
    response = page.request.post(
        f"{live_server}/api/v1/vault/panel-consent",
        data=json.dumps({"intent": _intent16(code)}),
        headers={"content-type": "application/json"},
    )
    assert response.ok, response.text()


def _start(page, live_server: str) -> str:
    page.goto(f"{live_server}/#/settings")
    page.get_by_role("button", name="Sign in with your phone").click()
    locator = page.get_by_test_id("panel-intent-code")
    expect(locator).to_have_text(re.compile(r"^[A-Za-z0-9_-]{43}$"))
    return locator.inner_text()


def test_initial_signed_out_status_keeps_sign_in_in_progress(page, live_server) -> None:
    _control(page, live_server, auto_consent=False)
    status_path = "**/api/v1/vault/status"
    held = []

    def hold_initial_status(route):
        if route.request.method == "GET":
            held.append(route)
        else:
            route.continue_()

    page.route(status_path, hold_initial_status)
    with page.expect_request(
        lambda request: request.method == "GET" and request.url.endswith("/vault/status")
    ):
        code = _start(page, live_server)
    with page.expect_response(status_path):
        held[0].fulfill(json={"pairing_required": False})
    page.unroute(status_path, hold_initial_status)

    _approve(page, live_server, code)
    expect(page.get_by_role("button", name="Sign out")).to_be_visible()


def test_android_owner_confirmation_keeps_sign_in_in_progress(page, live_server) -> None:
    _control(page, live_server, auto_consent=False)
    page.add_init_script("window.__AETHER_SHELL__ = true")
    code = _start(page, live_server)
    page.evaluate("window.dispatchEvent(new Event('aether-panel-pause'))")
    expect(page.get_by_test_id("panel-intent-code")).to_have_text(code, timeout=2_000)
    page.evaluate("window.dispatchEvent(new Event('aether-panel-resume'))")
    _approve(page, live_server, code)
    expect(page.get_by_role("button", name="Sign out")).to_be_visible()


def test_sign_in_waits_for_the_phone_and_sign_out_ends_the_session(
    page, live_server, token
) -> None:
    _control(page, live_server, auto_consent=False)
    code = _start(page, live_server)
    assert len(code) == 43
    assert page.get_by_role("button", name="Sign out").count() == 0
    assert code not in page.evaluate("JSON.stringify(localStorage)")
    assert code not in page.evaluate("JSON.stringify(sessionStorage)")

    _approve(page, live_server, code)
    page.get_by_role("button", name="Sign out").wait_for()

    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="event-row"]')

    page.goto(f"{live_server}/#/settings")
    page.get_by_role("button", name="Sign out").click()
    sessions = page.request.post(
        f"{live_server}/__e2e/vault-state", data=json.dumps({"sessions": True})
    ).json()["sessions"]
    assert sessions == 0
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="vault-state-signed_out"]')
    assert page.locator('[data-testid="event-row"]').count() == 0


def test_cancel_leaves_the_panel_signed_out(page, live_server, token) -> None:
    _control(page, live_server, auto_consent=False)
    _start(page, live_server)
    page.get_by_role("button", name="Cancel sign-in").click()
    assert page.get_by_test_id("panel-intent-code").count() == 0
    page.wait_for_timeout(2500)
    assert page.get_by_role("button", name="Sign out").count() == 0
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="vault-state-signed_out"]')


def test_signing_in_another_browser_keeps_the_first_session_open(
    page, browser, live_server, token
) -> None:
    _control(page, live_server, auto_consent=False)
    page.add_init_script(
        "window.aether = { postMessage: (msg) => { window.lastPhoneAction = JSON.parse(msg); } };"
    )
    first = _start(page, live_server)
    _approve(page, live_server, first)
    expect(page.get_by_text("This browser is signed in.")).to_be_visible()
    expect(page.get_by_text("To sign in on another browser", exact=False)).to_be_visible()
    expect(page.get_by_test_id("panel-intent-code")).to_have_count(0)
    page.get_by_role("button", name="Open phone vault").click()
    assert page.evaluate("window.lastPhoneAction") == {"method": "pair", "intent": ""}

    other = browser.new_page()
    try:
        second = _start(other, live_server)
        assert first != second
        _approve(other, live_server, second)
        expect(other.get_by_text("This browser is signed in.")).to_be_visible()
        page.goto(f"{live_server}/#/activity")
        page.wait_for_selector('[data-testid="event-row"]')
    finally:
        other.close()


def test_an_approval_opens_only_the_code_that_was_approved(page, live_server, token) -> None:
    _control(page, live_server, auto_consent=False)
    first = _start(page, live_server)
    page.get_by_role("button", name="Cancel sign-in").click()

    second = _start(page, live_server)
    assert second != first
    _approve(page, live_server, first)
    with page.expect_response("**/api/v1/vault/panel-token*") as exchange:
        pass
    assert exchange.value.status == 401
    assert page.get_by_role("button", name="Sign out").count() == 0

    _approve(page, live_server, second)
    page.get_by_role("button", name="Sign out").wait_for()


def test_a_lock_after_sign_in_reports_locked_not_signed_out(page, live_server, token) -> None:
    _control(page, live_server, auto_consent=False)
    code = _start(page, live_server)
    _approve(page, live_server, code)
    page.get_by_role("button", name="Sign out").wait_for()

    _control(page, live_server, state="locked", epoch=9)
    page.goto(f"{live_server}/#/settings")
    page.get_by_role("button", name="Check again").click()
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="vault-state-locked"]')
    assert "Unlock it on your phone" in page.locator("body").inner_text()
