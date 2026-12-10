"""Vault connection states and private-data eviction in a real browser.

The dev fixture supplies an authenticated status endpoint and a test control
for state, epoch and failure modes. These tests hold real responses open so a
late 200 cannot repopulate a locked page, and they check that backgrounding,
session expiry and epoch changes leave no private rows behind.
"""

from __future__ import annotations

import contextlib
import json

import pytest

from .signin import fixture_bearer, sign_in

pytestmark = pytest.mark.e2e


def _set_token(page, live_server: str) -> None:
    sign_in(page, live_server)


def _control(page, live_server: str, **body) -> None:
    response = page.request.post(f"{live_server}/__e2e/vault-state", data=json.dumps(body))
    assert response.ok


def _wake_status(page) -> None:
    page.evaluate("window.dispatchEvent(new Event('online'))")


def _enable_page_resume(page) -> None:
    def status(route):
        response = route.fetch()
        route.fulfill(response=response, headers={**response.headers, "x-aether-page-resume": "1"})

    page.route("**/api/v1/vault/status", status)


def test_loading_holds_private_pages_until_status_arrives(page, live_server, token) -> None:
    held = []

    def status(route):
        if route.request.method == "POST":
            route.continue_()
        else:
            held.append(route)

    page.route("**/api/v1/vault/status", status)
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="vault-state-loading"]')
    assert page.locator('[data-testid="event-row"]').count() == 0

    held[0].fulfill(json={"pairing_required": False})
    page.unroute("**/api/v1/vault/status")
    page.wait_for_selector('[data-testid="vault-state-signed_out"]')
    assert page.locator('[data-testid="event-row"]').count() == 0


def test_locked_is_an_owner_action_not_a_reconnect(page, live_server, token) -> None:
    _set_token(page, live_server)
    _control(page, live_server, state="locked", epoch=4)
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="vault-state-locked"]')
    body = page.locator("body").inner_text()
    assert "Unlock it on your phone" in body
    assert page.locator('[data-testid="event-row"]').count() == 0
    assert page.locator('[data-testid="vault-retry"]').count() == 1

    _control(page, live_server, state="available", epoch=4)
    page.locator('[data-testid="vault-retry"]').click()
    page.wait_for_selector('[data-testid="event-row"]')


def test_offline_clears_and_resumes_without_showing_old_rows(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="event-row"]')

    page.context.set_offline(True)
    page.evaluate("window.dispatchEvent(new Event('offline'))")
    page.wait_for_selector('[data-testid="vault-state-offline"]')
    assert page.locator('[data-testid="event-row"]').count() == 0

    page.context.set_offline(False)
    _wake_status(page)
    page.wait_for_selector('[data-testid="event-row"]')


def test_delayed_and_signed_out_have_distinct_copy(page, live_server, token) -> None:
    _set_token(page, live_server)
    _control(page, live_server, mode="unavailable")
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="vault-state-delayed"]')
    assert "retries on its own" in page.locator("body").inner_text()

    _control(page, live_server, mode="unauthorized")
    page.locator('[data-testid="vault-retry"]').click()
    page.wait_for_selector('[data-testid="vault-state-signed_out"]')
    assert page.locator('a[href="#/settings"]').count() >= 1


def test_host_loading_page_does_not_end_panel_session(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.goto(f"{live_server}/#/activity")
    page.get_by_test_id("event-row").first.wait_for()

    pattern = "**/api/v1/vault/status"
    page.route(
        pattern, lambda route: route.fulfill(status=200, content_type="text/html", body="Starting")
    )
    _wake_status(page)
    page.get_by_test_id("vault-state-delayed").wait_for()
    assert page.get_by_test_id("event-row").count() == 0

    page.unroute(pattern)
    page.get_by_test_id("vault-retry").click()
    page.get_by_test_id("event-row").first.wait_for()


def test_unpaired_server_is_setup_only(page, live_server, token) -> None:
    _set_token(page, live_server)
    _control(page, live_server, mode="unpaired")
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="vault-state-unpaired"]')
    assert page.locator('[data-testid="event-row"]').count() == 0
    assert "paired with your phone" in page.locator("body").inner_text()
    page.goto(f"{live_server}/#/settings")
    page.wait_for_selector('[data-testid="page-title"]:has-text("Settings")')


def test_healthy_empty_view_is_not_a_vault_state(page, live_server, token) -> None:
    def empty(route):
        route.fulfill(json={"events": []})

    page.route("**/api/events*", empty)
    _set_token(page, live_server)
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="empty-state"]')
    assert "No activity yet." in page.locator('[data-testid="empty-state"]').inner_text()
    assert page.locator('[data-testid^="vault-state-"]').count() == 0


def test_late_200_after_lock_never_renders_private_rows(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="event-row"]')

    held = []

    def events(route):
        held.append(route)

    page.route("**/api/events*", events)
    page.get_by_role("button", name="Refresh the data on this page").click()
    page.wait_for_timeout(300)
    assert held

    _control(page, live_server, state="locked", epoch=5)
    _wake_status(page)
    page.wait_for_selector('[data-testid="vault-state-locked"]')

    held[0].fulfill(
        json={
            "events": [
                {
                    "id": 99,
                    "source": "mail",
                    "kind": "poll:unread",
                    "at": "2026-01-01T00:00:00Z",
                    "salience": 1,
                    "memorable": True,
                    "payload": {"from": "x@example.com", "subject": "Stale private subject"},
                }
            ]
        }
    )
    page.wait_for_timeout(400)
    assert "Stale private subject" not in page.locator("body").inner_text()
    assert page.locator('[data-testid="event-row"]').count() == 0


def test_epoch_change_drops_cached_rows_before_refetch(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="event-row"]')

    held = []

    def events(route):
        held.append(route)

    page.route("**/api/events*", events)
    _control(page, live_server, epoch=9)
    _wake_status(page)
    page.wait_for_timeout(400)
    assert page.locator('[data-testid="event-row"]').count() == 0

    held[-1].fulfill(
        json={
            "events": [
                {
                    "id": 100,
                    "source": "telegram",
                    "kind": "chat_message",
                    "at": "2026-01-01T00:00:00Z",
                    "salience": 1,
                    "memorable": True,
                    "payload": {"text": "after the epoch change", "chat_ref": "@sam"},
                }
            ]
        }
    )
    page.wait_for_selector('[data-testid="event-row"]')
    assert "after the epoch change" in page.locator('[data-testid="event-row"]').first.inner_text()


def test_background_clears_rows_and_return_refetches(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="event-row"]')

    page.evaluate(
        """() => {
            Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
            document.dispatchEvent(new Event('visibilitychange'));
        }"""
    )
    page.wait_for_selector('[data-testid="vault-state-loading"]')
    assert page.locator('[data-testid="event-row"]').count() == 0

    page.evaluate(
        """() => {
            Object.defineProperty(document, 'hidden', { configurable: true, get: () => false });
            document.dispatchEvent(new Event('visibilitychange'));
        }"""
    )
    page.wait_for_selector('[data-testid="event-row"]')


def test_session_expiry_clears_and_shows_signed_out(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="event-row"]')

    _control(page, live_server, mode="unauthorized")
    _wake_status(page)
    page.wait_for_selector('[data-testid="vault-state-signed_out"]')
    assert page.locator('[data-testid="event-row"]').count() == 0


def test_browser_reopens_signed_in_until_sign_out(page, browser, live_server, token) -> None:
    _set_token(page, live_server)
    page.reload()
    page.get_by_role("button", name="Sign out").wait_for()

    context = browser.new_context(storage_state=page.context.storage_state())
    try:
        reopened = context.new_page()
        reopened.goto(f"{live_server}/#/settings")
        with reopened.expect_response("**/api/v1/vault/sign-out") as sign_out:
            reopened.get_by_role("button", name="Sign out").click()
        assert sign_out.value.ok
        reopened.reload()
        reopened.get_by_role("button", name="Sign in with your phone").wait_for()
        assert all(cookie["name"] != "__Host-aether-panel" for cookie in context.cookies())
    finally:
        context.close()


def test_browser_offline_sign_out_survives_reload(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.route("**/api/v1/vault/sign-out", lambda route: route.abort())
    page.get_by_role("button", name="Sign out").click()
    page.reload()
    page.get_by_role("button", name="Sign in with your phone").wait_for()


def test_browser_revoked_session_returns_to_sign_in_on_reload(page, live_server, token) -> None:
    _set_token(page, live_server)
    _control(page, live_server, mode="unauthorized")
    page.reload()
    page.get_by_role("button", name="Sign in with your phone").wait_for()


def test_a_denied_browser_session_is_not_restored(page, live_server, token) -> None:
    _set_token(page, live_server)
    _control(page, live_server, mode="unauthorized")
    _wake_status(page)
    page.get_by_role("button", name="Sign in with your phone").wait_for()
    _control(page, live_server, mode="status")
    page.reload()
    page.get_by_role("button", name="Sign in with your phone").wait_for()


def test_android_shell_restores_then_forgets_a_denied_session(page, live_server, token) -> None:
    page.add_init_script(
        """window.__AETHER_SHELL__ = true;
        window.aetherSession = {
          postMessage(raw) {
            const request = JSON.parse(raw);
            if (request.method === "remember") localStorage.setItem("test-session", request.token);
            if (request.method === "forget") localStorage.removeItem("test-session");
            if (request.method === "restore") {
              const data = localStorage.getItem("test-session") || "";
              queueMicrotask(() => this.onmessage?.({ data }));
            }
          }
        };"""
    )
    _set_token(page, live_server)
    page.reload()
    page.get_by_role("button", name="Sign out").wait_for()
    _control(page, live_server, mode="unauthorized")
    _wake_status(page)
    page.get_by_role("button", name="Sign in with your phone").wait_for()
    assert page.evaluate('localStorage.getItem("test-session")') is None
    _control(page, live_server, mode="status")
    page.reload()
    page.get_by_role("button", name="Sign in with your phone").wait_for()


def test_lock_revokes_media_object_urls(page, live_server, token) -> None:
    page.add_init_script(
        """window.__revoked = 0;
        const original = URL.revokeObjectURL.bind(URL);
        URL.revokeObjectURL = (url) => { window.__revoked += 1; return original(url); };"""
    )
    _set_token(page, live_server)
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="media-image"]')

    _control(page, live_server, state="locked", epoch=6)
    _wake_status(page)
    page.wait_for_selector('[data-testid="vault-state-locked"]')
    assert page.locator('[data-testid="media-image"]').count() == 0
    assert page.evaluate("window.__revoked") > 0


def test_lock_clears_etags_before_the_next_read(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="event-row"]')

    seen = []

    def events(route):
        seen.append({key.lower(): value for key, value in route.request.headers.items()})
        route.continue_()

    page.route("**/api/events*", events)
    _control(page, live_server, state="locked", epoch=8)
    _wake_status(page)
    page.wait_for_selector('[data-testid="vault-state-locked"]')

    _control(page, live_server, state="available", epoch=8)
    page.locator('[data-testid="vault-retry"]').click()
    page.wait_for_selector('[data-testid="event-row"]')
    assert seen
    assert all(headers["if-none-match"] == '"aether-page-cache-v1"' for headers in seen)


def test_returning_to_a_page_reuses_the_validated_response(page, live_server, token) -> None:
    _set_token(page, live_server)
    etag = '"activity-revision"'
    seen = []

    def events(route):
        conditional = route.request.headers.get("if-none-match")
        seen.append(conditional)
        if conditional == etag:
            route.fulfill(status=304, headers={"etag": etag})
        else:
            response = route.fetch()
            assert response.ok
            route.fulfill(response=response, headers={**response.headers, "etag": etag})

    page.route("**/api/events?limit=100", events)
    page.goto(f"{live_server}/#/activity")
    page.get_by_test_id("event-row").first.wait_for()
    page.evaluate("location.hash = '#/contacts'")
    page.locator('[data-testid="page-title"]:text-is("Contacts")').wait_for()
    with page.expect_response(lambda response: response.status == 304):
        page.evaluate("location.hash = '#/activity'")
    page.get_by_test_id("event-row").first.wait_for()
    assert seen == ['"aether-page-cache-v1"', etag]


def test_held_mutation_does_not_report_success_after_lock(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.goto(f"{live_server}/#/alerts")
    page.wait_for_selector('[data-testid="alert-row"]')

    held = []

    def mutation(route):
        held.append(route)

    page.route("**/api/alerts/1", mutation)
    page.locator('[data-testid="alert-toggle-1"]').click()
    page.wait_for_timeout(300)
    assert held

    _control(page, live_server, state="locked", epoch=10)
    _wake_status(page)
    page.wait_for_selector('[data-testid="vault-state-locked"]')
    with contextlib.suppress(Exception):
        held[0].fulfill(json={"message": "Paused."})
    page.wait_for_timeout(300)
    assert "Paused." not in page.locator("body").inner_text()
    assert page.locator('[data-testid="alert-toggle-1"]').count() == 0


def test_private_responses_are_no_store(page, live_server, token) -> None:
    bearer = fixture_bearer(page, live_server)
    for path in ("/api/approvals", "/api/media/1"):
        response = page.request.get(
            f"{live_server}{path}", headers={"authorization": f"Bearer {bearer}"}
        )
        assert response.ok
        assert response.headers["cache-control"] == "no-store"
    rejected = page.request.get(f"{live_server}/api/approvals")
    assert rejected.status == 401
    assert rejected.headers["cache-control"] == "no-store"


def test_a_healthy_recheck_keeps_the_feed(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="event-row"]')

    reads = []
    page.route("**/api/events*", lambda route: (reads.append(route), route.continue_()))
    with page.expect_response("**/api/v1/vault/status"):
        _wake_status(page)
    page.wait_for_timeout(300)
    assert page.locator('[data-testid="event-row"]').count() > 0
    assert not reads


def test_idle_foreground_rechecks_a_lock(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.clock.install()
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="event-row"]')

    _control(page, live_server, state="locked", epoch=5)
    page.clock.fast_forward(11_000)
    page.wait_for_selector('[data-testid="vault-state-locked"]')


def test_a_status_that_lands_after_background_is_ignored(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.goto(f"{live_server}/#/activity")
    page.wait_for_selector('[data-testid="event-row"]')

    held = []
    page.route("**/api/v1/vault/status", lambda route: held.append(route))
    _wake_status(page)
    page.wait_for_timeout(300)
    assert held

    page.evaluate(
        """() => {
            Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
            document.dispatchEvent(new Event('visibilitychange'));
        }"""
    )
    page.wait_for_selector('[data-testid="vault-state-loading"]')
    with contextlib.suppress(Exception):
        held[0].fulfill(json={"state": "available", "epoch": 1})
    page.wait_for_timeout(500)
    assert page.locator('[data-testid="event-row"]').count() == 0


def test_an_epoch_change_remounts_page_local_state(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.goto(f"{live_server}/#/alerts")
    page.wait_for_selector('[data-testid="alert-row"]')

    calls = []
    page.route("**/api/alerts", lambda route: (calls.append(1), route.continue_()))
    _control(page, live_server, epoch=9)
    _wake_status(page)
    page.wait_for_timeout(600)
    assert calls, "the alerts page kept its old rows instead of loading again"


def test_a_route_refusal_is_not_an_owner_lock(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.route(
        "**/api/alerts",
        lambda route: route.fulfill(status=423, json={"code": "category_unavailable"}),
    )
    page.goto(f"{live_server}/#/alerts")
    page.wait_for_selector('[data-testid="empty-state"]')
    body = page.locator("body").inner_text()
    assert "Could not load alerts." in body
    assert "not available for this connection" in body
    assert page.locator('[data-testid="vault-state-locked"]').count() == 0


def test_memory_displays_a_failed_initial_load(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.route(
        "**/api/memory",
        lambda route: route.fulfill(status=423, json={"code": "category_unavailable"}),
    )
    page.goto(f"{live_server}/#/memory")
    page.get_by_text("This page is not available for this connection.").wait_for()
    assert page.get_by_text("Loading", exact=True).count() == 0


@pytest.mark.parametrize("stalled", [False, True], ids=["expired-grant", "stalled-response"])
def test_tasks_retry_without_loading_unrelated_feeds(page, live_server, token, stalled) -> None:
    _set_token(page, live_server)
    if stalled:
        page.add_init_script("""
            const originalTimeout = AbortSignal.timeout.bind(AbortSignal);
            AbortSignal.timeout = (ms) => originalTimeout(ms === 20_000 ? 500 : ms);
        """)
    attempted = []
    unrelated = []

    def tasks(route):
        attempted.append(1)
        if len(attempted) == 1:
            if not stalled:
                route.fulfill(status=410, json={"code": "expired_request"})
        else:
            route.fulfill(json={"tasks": []})

    page.route("**/api/tasks", tasks)
    page.route(
        "**/api/proactive/tasks",
        lambda route: route.fulfill(status=423, json={"code": "category_unavailable"}),
    )
    page.route(
        "**/api/audit?*", lambda route: (unrelated.append(route.request.url), route.continue_())
    )
    page.goto(f"{live_server}/#/tasks")
    page.get_by_text("Nothing scheduled.", exact=True).wait_for()
    assert page.get_by_text("Your phone took too long to respond.", exact=False).count() == 0
    assert page.get_by_text("This request took too long.", exact=False).count() == 0
    assert len(attempted) == 2
    assert not unrelated


def test_a_route_lock_still_shows_the_lock_card(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.route(
        "**/api/alerts",
        lambda route: route.fulfill(status=423, json={"code": "locked"}),
    )
    page.goto(f"{live_server}/#/alerts")
    page.wait_for_selector('[data-testid="vault-state-locked"]')


def test_a_body_that_lands_after_lock_is_discarded(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.add_init_script(
        """const native = window.fetch;
        window.fetch = async (...args) => {
          const res = await native(...args);
          if (String(args[0]).includes('/api/alerts/1')) {
            const json = res.json.bind(res);
            res.json = () => new Promise((resolve) => {
              setTimeout(() => json().then(resolve), 400);
            });
          }
          return res;
        };"""
    )
    page.goto(f"{live_server}/#/alerts")
    page.wait_for_selector('[data-testid="alert-row"]')
    page.locator('[data-testid="alert-toggle-1"]').click()
    page.wait_for_timeout(150)

    _control(page, live_server, state="locked", epoch=11)
    _wake_status(page)
    page.wait_for_selector('[data-testid="vault-state-locked"]')
    page.wait_for_timeout(800)
    assert "Paused." not in page.locator("body").inner_text()


@pytest.mark.parametrize(
    ("status", "code", "state"),
    [(401, "unauthorized", "signed_out"), (423, "locked", "locked")],
)
def test_old_status_cannot_reopen_revoked_pages(page, live_server, token, status, code, state):
    _set_token(page, live_server)
    page.goto(f"{live_server}/#/alerts")
    page.get_by_test_id("alert-row").first.wait_for()

    pending = []
    followups = []
    page.route("**/api/v1/vault/status", lambda route: pending.append(route))
    page.route("**/api/alerts", lambda route: (followups.append(route), route.continue_()))
    page.route("**/api/alerts/1", lambda route: route.fulfill(status=status, json={"code": code}))
    with page.expect_request("**/api/v1/vault/status"):
        _wake_status(page)

    page.get_by_test_id("alert-toggle-1").click()
    page.get_by_test_id(f"vault-state-{state}").wait_for()
    assert pending
    with contextlib.suppress(Exception):
        pending[0].fulfill(json={"state": "available", "epoch": 1})
    page.wait_for_timeout(300)
    assert page.get_by_test_id(f"vault-state-{state}").is_visible()
    assert page.get_by_test_id("alert-row").count() == 0
    assert not followups


def test_stalled_foreground_status_clears_private_rows(page, live_server, token):
    _set_token(page, live_server)
    page.goto(f"{live_server}/#/activity")
    page.get_by_test_id("event-row").first.wait_for()
    page.route("**/api/v1/vault/status", lambda route: None)
    _wake_status(page)
    page.get_by_test_id("vault-state-delayed").wait_for(timeout=8_000)
    assert page.get_by_test_id("event-row").count() == 0


def test_tasks_revisit_waits_for_fresh_rows_and_discards_hidden_response(page, live_server):
    sign_in(page, live_server)
    page.goto(f"{live_server}/#/tasks")
    row = page.get_by_text("follow up with sam re: thursday", exact=True).first
    row.wait_for()
    page.get_by_test_id("page-title").wait_for()

    page.goto(f"{live_server}/#/settings")
    held = []
    page.route("**/api/tasks", lambda route: held.append(route))
    with page.expect_request("**/api/tasks"):
        page.goto(f"{live_server}/#/tasks")
    assert row.count() == 0
    page.evaluate(
        """() => {
            Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
            document.dispatchEvent(new Event('visibilitychange'));
        }"""
    )
    page.get_by_test_id("vault-state-loading").wait_for()
    with contextlib.suppress(Exception):
        held[0].fulfill(json={"tasks": []})
    assert row.count() == 0


@pytest.mark.parametrize("epoch_header", [True, False])
@pytest.mark.parametrize("name", ["tasks", "alerts"])
def test_resume_read_supports_new_and_old_servers(page, live_server, epoch_header, name):
    _enable_page_resume(page)
    sign_in(page, live_server)
    page.goto(f"{live_server}/#/{name}")
    row = (
        page.get_by_text("follow up with sam re: thursday", exact=True).first
        if name == "tasks"
        else page.get_by_test_id("alert-row").first
    )
    row.wait_for()

    path = f"/api/{name}"
    combined = f"{path}?_panel_resume=1"
    held = []
    page.route(f"**{combined}", lambda route: held.append(route))
    page.evaluate(
        """() => {
            window.benchmarkHidden = true;
            Object.defineProperty(document, 'hidden', { configurable: true, get: () => window.benchmarkHidden });
            document.dispatchEvent(new Event('visibilitychange'));
            window.dispatchEvent(new Event('aether-panel-pause'));
            window.dispatchEvent(new Event('pagehide'));
        }"""
    )
    page.get_by_test_id("vault-state-loading").wait_for()
    assert row.count() == 0
    requests = []
    page.on("request", lambda request: requests.append(request.url.removeprefix(live_server)))
    if name == "tasks":
        page.route("**/api/proactive/tasks", lambda route: None)
    with page.expect_request(f"**{combined}"):
        page.evaluate(
            """() => {
                window.benchmarkHidden = false;
                window.dispatchEvent(new Event('aether-panel-resume'));
                window.dispatchEvent(new Event('pageshow'));
                document.dispatchEvent(new Event('visibilitychange'));
                window.dispatchEvent(new Event('online'));
            }"""
        )
    assert row.count() == 0
    assert requests == [combined]
    response = held[0].fetch()
    headers = (
        {**response.headers, "x-aether-vault-epoch": "1"} if epoch_header else response.headers
    )
    held[0].fulfill(response=response, headers=headers)
    row.wait_for()
    primary = [
        request for request in requests if request.startswith(path) or request.endswith("/status")
    ]
    assert primary == ([combined] if epoch_header else [combined, "/api/v1/vault/status", path])
    if name == "tasks":
        assert page.get_by_test_id("proactive-row").count() == 0


@pytest.mark.parametrize("populated", [True, False])
def test_alerts_revisit_uses_verified_rows_and_revalidates(page, live_server, populated):
    etag = '"fixture-alerts"'
    calls = []
    first_rows = page.get_by_test_id("alert-row").first
    empty = page.get_by_text("Nothing set.", exact=True)

    def alerts(route):
        calls.append(route)
        if len(calls) == 1:
            if populated:
                response = route.fetch()
                route.fulfill(response=response, headers={**response.headers, "etag": etag})
            else:
                route.fulfill(json={"alerts": []}, headers={"etag": etag})

    sign_in(page, live_server)
    page.route("**/api/alerts", alerts)
    page.goto(f"{live_server}/#/alerts")
    initial = first_rows if populated else empty
    initial.wait_for()
    page.goto(f"{live_server}/#/settings")
    with page.expect_request("**/api/alerts") as revalidation:
        page.go_back()
    assert revalidation.value.headers["if-none-match"] == etag
    initial.wait_for()
    if populated:
        assert page.get_by_test_id("alert-toggle-1").is_disabled()
        assert page.get_by_test_id("alert-remove-1").is_disabled()
        calls[1].fulfill(status=304, headers={"etag": etag})
        page.wait_for_selector('[data-testid="alert-toggle-1"]:enabled')
    else:
        response = calls[1].fetch()
        calls[1].fulfill(response=response, headers={**response.headers, "etag": '"updated"'})
        first_rows.wait_for()
        assert empty.count() == 0
    assert len(calls) == 2


def test_alerts_revalidation_discards_read_started_before_a_mutation(page, live_server):
    sign_in(page, live_server)
    page.goto(f"{live_server}/#/alerts")
    first = page.get_by_test_id("alert-remove-1")
    first.wait_for()
    writes = []
    page.route("**/api/alerts/1", lambda route: writes.append(route))
    first.click()
    page.goto(f"{live_server}/#/settings")
    reads = []
    page.route(
        "**/api/alerts", lambda route: reads.append(route) if not reads else route.continue_()
    )
    with page.expect_request("**/api/alerts"):
        page.go_back()
    assert first.count() == 0
    old = reads[0].fetch()
    response = writes[0].fetch()
    assert response.ok
    writes[0].fulfill(response=response)
    page.get_by_text("Removed.", exact=True).wait_for()
    with page.expect_request("**/api/alerts"):
        reads[0].fulfill(response=old)
    page.get_by_test_id("alert-remove-2").wait_for()
    page.wait_for_selector('[data-testid="alert-remove-1"]', state="detached")


@pytest.mark.parametrize("leave_page", [True, False])
def test_late_combined_alerts_read_is_discarded(page, live_server, leave_page):
    _enable_page_resume(page)
    sign_in(page, live_server)
    page.goto(f"{live_server}/#/alerts")
    row = page.get_by_test_id("alert-row").first
    row.wait_for()
    held = []
    page.route("**/api/alerts?_panel_resume=1", lambda route: held.append(route))
    with page.expect_request("**/api/alerts?_panel_resume=1"):
        page.evaluate(
            """() => {
                window.dispatchEvent(new Event('aether-panel-pause'));
                window.dispatchEvent(new Event('aether-panel-resume'));
            }"""
        )
    page.get_by_text("Loading alerts", exact=True).wait_for()
    assert row.count() == 0
    if leave_page:
        page.route(
            "**/api/tasks?_panel_resume=1",
            lambda route: route.fulfill(json={"tasks": []}, headers={"x-aether-vault-epoch": "1"}),
        )
        page.goto(f"{live_server}/#/tasks")
        page.get_by_text("Nothing scheduled.", exact=True).wait_for()
    else:
        page.evaluate("window.dispatchEvent(new Event('aether-panel-pause'))")
        page.get_by_test_id("vault-state-loading").wait_for()
    with contextlib.suppress(Exception):
        held[0].fulfill(json={"alerts": [], "tasks": []}, headers={"x-aether-vault-epoch": "1"})
    assert row.count() == 0
    assert page.get_by_text("Nothing set.", exact=True).count() == 0


@pytest.mark.parametrize("stalled", [False, True], ids=["expired-grant", "stalled-response"])
def test_resume_timeout_retries_combined_read_without_status_fallback(page, live_server, stalled):
    if stalled:
        page.add_init_script("""
            const originalTimeout = AbortSignal.timeout.bind(AbortSignal);
            AbortSignal.timeout = (ms) => originalTimeout(ms === 16_000 ? 500 : ms);
        """)
    _enable_page_resume(page)
    sign_in(page, live_server)
    page.goto(f"{live_server}/#/tasks")
    page.get_by_text("follow up with sam re: thursday", exact=True).first.wait_for()
    combined = "/api/tasks?_panel_resume=1"
    attempts = []
    requests = []

    def tasks(route):
        attempts.append(route)
        if len(attempts) == 1:
            if not stalled:
                route.fulfill(status=410, json={"code": "expired_request"})
        else:
            route.fulfill(json={"tasks": []}, headers={"x-aether-vault-epoch": "1"})

    page.route(f"**{combined}", tasks)
    page.on("request", lambda request: requests.append(request.url.removeprefix(live_server)))
    page.evaluate(
        """() => {
            window.dispatchEvent(new Event('aether-panel-pause'));
            window.dispatchEvent(new Event('aether-panel-resume'));
        }"""
    )
    page.get_by_test_id("vault-state-delayed").wait_for()
    assert requests == [combined]
    page.get_by_test_id("vault-retry").click()
    page.get_by_text("Nothing scheduled.", exact=True).wait_for()
    assert [request for request in requests if request != "/api/proactive/tasks"] == [
        combined,
        combined,
    ]


def test_fresh_browser_recovers_cookie_then_loads_alerts_once(page, live_server):
    _enable_page_resume(page)
    sign_in(page, live_server)
    page.goto(f"{live_server}/#/alerts")
    page.get_by_test_id("alert-row").first.wait_for()
    requests = []
    page.on(
        "request",
        lambda request: requests.append((request.method, request.url.removeprefix(live_server))),
    )
    page.reload()
    page.get_by_test_id("alert-row").first.wait_for()
    assert [(method, path) for method, path in requests if path.startswith("/api/")] == [
        ("POST", "/api/v1/vault/status"),
        ("GET", "/api/alerts"),
    ]


def test_vault_access_is_reachable_from_the_shell_and_can_cancel_waiting_work(page, live_server):
    sign_in(page, live_server)
    state = {"waiting": 2, "state": "exhausted"}
    requests = []

    def status(route):
        requests.append(route.request.method)
        route.fulfill(
            json={
                **state,
                "server_time": 1800,
                "expires_at": 2400,
                "last_verified": 1800,
                "remaining": 0,
                "used": 4,
                "covered": ["Private panel work"],
                "waiting_reasons": [["Waiting for more tasks", 2]] if state["waiting"] else [],
            }
        )

    def cancel(route):
        requests.append(route.request.method)
        assert route.request.headers.get("authorization", "").startswith("Bearer ")
        state["waiting"] = 0
        route.fulfill(json={"cancelled": 2})

    page.route("**/api/v1/vault/delegate/status", status)
    page.route("**/api/v1/vault/delegate/cancel-waiting", cancel)
    page.goto(f"{live_server}/#/tasks")
    page.get_by_role("link", name="Vault access").click()
    page.get_by_role("heading", name="Vault access").wait_for()
    page.get_by_text("Cloudflare vault access has no tasks left for new work.").wait_for()
    page.get_by_text("Waiting for more tasks (2)").wait_for()
    page.get_by_role("button", name="Cancel waiting jobs").click()
    page.get_by_text("Waiting jobs cancelled.").wait_for()
    page.get_by_role("button", name="Cancel waiting jobs").wait_for(state="detached")
    assert requests == ["GET", "POST", "GET"]


def test_vault_access_keeps_status_during_refresh_and_hides_stopped_grant(page, live_server):
    sign_in(page, live_server)
    state = {"state": "active"}

    def status(route):
        if state["state"] == "offline":
            route.fulfill(status=503)
            return
        route.fulfill(
            json={
                **state,
                "server_time": 1800,
                "expires_at": 2400,
                "last_verified": 1800,
                "remaining": None,
                "used": 0,
                "covered": ["Private panel work"],
                "waiting": 0,
            }
        )

    page.evaluate(
        """window.vaultActions = [];
        window.aether = { postMessage: (request) => window.vaultActions.push(JSON.parse(request)) };"""
    )
    page.route("**/api/v1/vault/delegate/status", status)
    page.goto(f"{live_server}/#/vault")
    active = page.get_by_text("Cloudflare vault access is active.")
    active.wait_for()
    page.get_by_text("No task limit").wait_for()
    for label in ("Access ends", "Tasks used", "Tasks left", "Last checked", "Jobs waiting"):
        assert page.get_by_text(label, exact=True).is_visible()
    for label in ("Time left", "Covered work", "Private panel work"):
        assert not page.get_by_text(label, exact=True).is_visible()
    page.get_by_role("button", name="Authorize Cloudflare").click()
    assert page.get_by_role("button", name="Approve a credential save").count() == 0
    page.get_by_role("button", name="Confirm account sign-in").click()
    page.get_by_role("button", name="Open phone vault").click()
    assert page.evaluate("window.vaultActions") == [
        {"method": "authorizeCloudflare"},
        {"method": "confirmAccountSignIn"},
        {"method": "pair", "intent": ""},
    ]
    state["state"] = "offline"
    check = page.get_by_role("button", name="Check vault access")
    check.click()
    page.get_by_text("Unable to confirm vault access. Showing the last status.").wait_for()
    assert active.is_visible()
    state["state"] = "revoked"
    page.evaluate("""() => {
      window.dispatchEvent(new Event('aether-panel-pause'));
      window.dispatchEvent(new Event('aether-panel-resume'));
    }""")
    page.get_by_text("Cloudflare vault access was stopped.").wait_for()
    for label in ("Access ends", "No task limit", "Tasks used", "Tasks left"):
        assert not page.get_by_text(label, exact=True).is_visible()
    assert page.get_by_text("Last checked").is_visible()
    assert page.get_by_text("Jobs waiting").is_visible()
    assert page.get_by_text("choose Lock the vault", exact=False).is_visible()
