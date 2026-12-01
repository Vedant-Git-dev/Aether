"""Responsive panel checks at the widths the plan names.

Playwright cannot reproduce a real phone's keyboard or safe-area insets, so
these tests cover layout, targets, navigation and the plain-language scan at
phone widths; the physical-device checklist remains an owner gate.
"""

from __future__ import annotations

import pytest

from .signin import sign_in
from .test_plain_language import PAGES, _scan

pytestmark = pytest.mark.e2e

ROUTES = [
    "activity",
    "tasks",
    "alerts",
    "memory",
    "audit",
    "traces",
    "policy",
    "apps",
    "contacts",
    "settings",
]

VIEWPORTS = [
    (320, 568),
    (390, 844),
    (768, 1024),
    (1280, 800),
    (844, 390),  # landscape phone
]


def _set_token(page, live_server: str) -> None:
    sign_in(page, live_server)


def _no_overflow(page) -> None:
    overflow = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 1, f"horizontal overflow of {overflow}px"


def _open(page, live_server: str, route: str) -> None:
    page.goto(f"{live_server}/#/{route}")
    page.wait_for_selector('[data-testid="page-title"]')
    page.wait_for_timeout(150)


def test_required_widths_have_no_horizontal_overflow(page, live_server, token) -> None:
    _set_token(page, live_server)
    for width, height in VIEWPORTS:
        page.set_viewport_size({"width": width, "height": height})
        for route in ROUTES:
            _open(page, live_server, route)
            _no_overflow(page)


def test_mobile_bottom_nav_reaches_every_route(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.set_viewport_size({"width": 390, "height": 844})
    _open(page, live_server, "activity")
    assert page.locator('[data-testid="bottom-nav"]').is_visible()

    for route, title in (
        ("activity", "Live Activity"),
        ("tasks", "Tasks"),
        ("alerts", "Alerts"),
        ("memory", "Memory & Context"),
    ):
        page.locator(f'[data-testid="bottom-nav-{route}"]').click()
        page.wait_for_selector(f'[data-testid="page-title"]:has-text("{title}")')
        _no_overflow(page)

    page.locator('[data-testid="bottom-nav-more"]').click()
    page.wait_for_selector("#aether-nav-drawer")
    page.locator('#aether-nav-drawer a[href="#/audit"]').click()
    page.wait_for_selector('[data-testid="page-title"]:has-text("Audit Log")')
    assert not page.locator("#aether-nav-drawer").is_visible()


def test_desktop_keeps_the_sidebar_and_hides_the_bottom_nav(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.set_viewport_size({"width": 1280, "height": 800})
    _open(page, live_server, "activity")
    assert page.locator("#aether-nav-drawer").is_visible()
    assert page.locator('[data-testid="bottom-nav"]').is_hidden()


def test_touch_targets_are_at_least_44_pixels(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.set_viewport_size({"width": 390, "height": 844})
    for route in ROUTES:
        _open(page, live_server, route)
        small = page.evaluate(
            """() => {
                const selector = 'button, input, select, textarea, summary, ' +
                  '[role="switch"], [role="button"], ' +
                  '[data-testid^="bottom-nav-"], [data-testid="nav-menu"]';
                const out = [];
                for (const el of document.querySelectorAll(selector)) {
                  if (el.type === 'checkbox' || el.type === 'radio') continue;
                  const style = getComputedStyle(el);
                  if (style.display === 'none' || style.visibility === 'hidden') continue;
                  const target = (el.matches('input, select, textarea') && el.closest('label')) || el;
                  const rect = target.getBoundingClientRect();
                  if (rect.width <= 0 || rect.height <= 0) continue;
                  if (rect.width < 44 || rect.height < 44) {
                    out.push({
                      tag: el.tagName.toLowerCase(),
                      label: (el.getAttribute('aria-label') || el.innerText || '').trim().slice(0, 40),
                      width: Math.round(rect.width),
                      height: Math.round(rect.height),
                    });
                  }
                }
                return out;
            }"""
        )
        assert small == [], f"{route}: targets below 44px — {small[:5]}"


def test_mobile_cards_keep_the_desktop_actions(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.set_viewport_size({"width": 390, "height": 844})

    _open(page, live_server, "tasks")
    assert page.locator('[data-testid="proactive-row"]').count() == 3
    assert page.locator('[data-testid="proactive-approve-2"]').is_visible()
    assert page.locator('[data-testid="task-row"]').count() == 1

    _open(page, live_server, "alerts")
    assert page.locator('[data-testid="alert-row"]').count() == 2
    assert page.locator('[data-testid="alert-toggle-1"]').is_visible()
    assert page.locator('[data-testid="alert-remove-1"]').is_visible()

    _open(page, live_server, "audit")
    assert page.locator('[data-testid="audit-card"]').count() == 5
    assert "Chain" in page.locator('[data-testid="audit-card"]').first.inner_text()

    _open(page, live_server, "memory")
    assert page.locator('[data-testid="memory-item-3"]').is_visible()
    assert page.get_by_role("button", name="Forget").first.is_visible()

    _open(page, live_server, "traces")
    page.locator('[data-testid="trace-head"]').first.click()
    page.wait_for_selector('[data-testid="trace-row"][data-open="1"]')


def test_plain_language_at_phone_widths(page, live_server, token) -> None:
    _set_token(page, live_server)
    for width in (320, 390):
        page.set_viewport_size({"width": width, "height": 844})
        for route in PAGES:
            _open(page, live_server, route)
            _scan(page.locator("body").inner_text(), f"{route} at {width}px")

        _open(page, live_server, "traces")
        heads = page.locator('[data-testid="trace-head"]')
        for index in range(heads.count()):
            heads.nth(index).click()
            page.wait_for_timeout(200)
        _scan(page.locator("body").inner_text(), f"expanded traces at {width}px")


def test_bottom_nav_does_not_cover_the_last_action(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.set_viewport_size({"width": 320, "height": 568})
    _open(page, live_server, "tasks")
    button = page.locator('[data-testid="proactive-approve-2"]')
    button.scroll_into_view_if_needed()
    page.wait_for_timeout(100)
    clear = page.evaluate(
        """() => {
            const button = document.querySelector('[data-testid="proactive-approve-2"]');
            const nav = document.querySelector('[data-testid="bottom-nav"]');
            if (!button || !nav) return false;
            return button.getBoundingClientRect().bottom <= nav.getBoundingClientRect().top + 1;
        }"""
    )
    assert clear


def test_drawer_moves_focus_in_and_restores_the_opener(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.set_viewport_size({"width": 390, "height": 844})
    _open(page, live_server, "activity")
    page.locator('[data-testid="bottom-nav-more"]').focus()
    page.keyboard.press("Enter")
    page.wait_for_selector("#aether-nav-drawer")
    inside = page.evaluate(
        "() => document.querySelector('#aether-nav-drawer')?.contains(document.activeElement)"
    )
    assert inside
    page.keyboard.press("Shift+Tab")
    assert page.locator("#aether-nav-drawer a").last.evaluate(
        "(link) => link === document.activeElement"
    )
    page.keyboard.press("Tab")
    assert page.locator("#aether-nav-drawer a").first.evaluate(
        "(link) => link === document.activeElement"
    )
    page.keyboard.press("Escape")
    page.wait_for_timeout(100)
    focused = page.evaluate("() => document.activeElement?.getAttribute('data-testid')")
    assert focused == "bottom-nav-more"


def test_landscape_and_zoom_keep_the_shell_usable(page, live_server, token) -> None:
    _set_token(page, live_server)
    page.set_viewport_size({"width": 844, "height": 390})
    _open(page, live_server, "activity")
    assert page.locator('[data-testid="bottom-nav"]').is_visible()
    _no_overflow(page)

    page.evaluate("() => { document.body.style.zoom = '1.5'; }")
    page.wait_for_timeout(150)
    _no_overflow(page)
    assert page.locator('[data-testid="bottom-nav"]').is_visible()


@pytest.mark.parametrize(
    ("route", "card", "back_label"),
    [
        ("tasks", "task-row", "Back to scheduled actions"),
        ("audit", "audit-card", "Back to audit log"),
    ],
)
def test_mobile_detail_returns_focus_to_its_card(page, live_server, token, route, card, back_label):
    _set_token(page, live_server)
    page.set_viewport_size({"width": 390, "height": 844})
    _open(page, live_server, route)
    opener = page.get_by_test_id(card).first.get_by_role("button")
    opener.focus()
    page.keyboard.press("Enter")
    back = page.get_by_role("button", name=back_label)
    back.wait_for()
    assert page.locator("#list-detail-title").evaluate(
        "(element) => element === document.activeElement"
    )
    assert page.get_by_test_id(card).count() == 0
    back.click()
    assert opener.evaluate("(element) => element === document.activeElement")
