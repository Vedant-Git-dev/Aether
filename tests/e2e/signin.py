"""Drive the phone-approved panel sign-in once for a browser test."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets


def _b64u(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def fixture_bearer(page, live_server: str) -> str:
    """A session bearer obtained exactly the way the panel obtains one, for
    tests that call the API directly with page.request."""
    secret = secrets.token_bytes(32)
    intent = page.request.post(
        f"{live_server}/api/v1/vault/panel-intent",
        data=json.dumps({"challenge_hash": _b64u(hashlib.sha256(secret).digest())}),
        headers={"content-type": "application/json"},
    ).json()["intent"]
    raw = base64.urlsafe_b64decode(intent + "=" * (-len(intent) % 4))
    page.request.post(
        f"{live_server}/api/v1/vault/panel-consent",
        data=json.dumps({"intent": _b64u(raw[:16])}),
        headers={"content-type": "application/json"},
    )
    response = page.request.post(
        f"{live_server}/api/v1/vault/panel-token",
        data=json.dumps({"intent": _b64u(raw[:16]), "secret": _b64u(secret)}),
        headers={"content-type": "application/json"},
    )
    assert response.ok
    return response.json()["token"]


def sign_in(page, live_server: str) -> None:
    page.goto(f"{live_server}/#/settings")
    page.get_by_role("button", name="Sign in with your phone").click()
    # The fixture auto-consents; the panel polls, exchanges and marks itself
    # verified, after which Settings offers to sign out.
    page.get_by_role("button", name="Sign out").wait_for()
