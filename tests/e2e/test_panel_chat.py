import json

import pytest

from .signin import sign_in

pytestmark = pytest.mark.e2e


def test_chat_retries_same_message_after_lost_receipt(page, live_server):
    submissions = []
    tickets = []

    def socket(route):
        def receive(data):
            frame = json.loads(data)
            if "ticket" in frame:
                tickets.append(frame)
                return
            submissions.append(frame)
            if len(submissions) == 1:
                route.close(code=1011)
            else:
                route.send(json.dumps({"type": "receipt", "id": frame["id"]}))

        route.on_message(receive)

    page.route_web_socket("**/ws", socket)
    sign_in(page, live_server)
    page.goto(f"{live_server}/#/activity")
    page.get_by_text("Send a chat message", exact=True).click()
    page.get_by_label("Message", exact=True).fill("Numbered panel event 17")
    page.get_by_role("button", name="Send message").click()
    page.get_by_text("Message received.", exact=True).wait_for()
    assert submissions == [
        {"id": submissions[0]["id"], "text": "Numbered panel event 17"},
        {"id": submissions[0]["id"], "text": "Numbered panel event 17"},
    ]
    # every attempt carries its own one-use ticket, and no bearer ever rides
    # in a first frame it was not minted for
    assert len(tickets) == 2
    assert all(frame["ticket"] for frame in tickets)
    assert tickets[0]["ticket"] != tickets[1]["ticket"]
    assert "aether_token" not in page.evaluate("JSON.stringify(localStorage)")
    assert "e2e-" not in page.evaluate("JSON.stringify(sessionStorage)")


def test_chat_discards_pending_plaintext_when_the_session_ends(page, live_server):
    submissions = []

    def socket(route):
        def receive(data):
            frame = json.loads(data)
            if "id" in frame:
                submissions.append(frame)
                route.close(code=1008)

        route.on_message(receive)

    page.route_web_socket("**/ws", socket)
    sign_in(page, live_server)
    page.goto(f"{live_server}/#/activity")
    page.get_by_text("Send a chat message", exact=True).click()
    message = page.get_by_label("Message", exact=True)
    message.fill("Private message with an uncertain receipt")
    page.get_by_role("button", name="Send message").click()
    # a 1008 close ends the panel session: the private view is replaced by the
    # signed-out card and the pending draft goes with it
    page.wait_for_selector('[data-testid="vault-state-signed_out"]')
    assert page.get_by_label("Message", exact=True).input_value() == ""
    assert len(submissions) == 1


def test_model_setup_runs_through_the_credential_and_the_model_picker(page, live_server):
    """The whole first-run path in one place: the provider key is pasted and
    stored under the phone's approval, the model is picked from what that key
    reaches, and saving it is the end of setup — no separate setup surface
    exists, and nothing keeps the pasted value."""
    sign_in(page, live_server)

    # the credential section says what a save costs the owner, and how long
    # the window is, before the field that needs it
    note = page.locator("#settings-credentials").inner_text()
    assert "Approve a credential save" in note
    assert "within one minute" in note

    # a provider key is pasted and stored; the value never rides back
    key = "fixture-gemini-key-7"
    badge = page.locator('[data-testid="settings-cred-set-GEMINI_API_KEY"]')
    assert badge.inner_text() == "Not stored"
    page.fill('[data-testid="settings-cred-GEMINI_API_KEY"]', key)
    # storing a key re-reads the model catalog from the providers, not from
    # this browser's cached copy — the key's provider can now answer
    with page.expect_request("**/api/settings/models?refresh=1"):
        page.click('[data-testid="settings-cred-save-GEMINI_API_KEY"]')
    # ":has-text" matches case-insensitively, so the stored badge is named by
    # the stamp it carries rather than by the word "Stored" in "Not stored"
    page.wait_for_selector(
        '[data-testid="settings-cred-set-GEMINI_API_KEY"]:has-text("last updated")'
    )
    assert badge.inner_text().startswith("Stored —")
    assert page.locator('[data-testid="settings-cred-GEMINI_API_KEY"]').input_value() == ""
    assert key not in page.locator("body").inner_text()
    assert key not in page.evaluate("JSON.stringify(localStorage)")
    assert key not in page.evaluate("JSON.stringify(sessionStorage)")

    # the model picker offers what that key reaches, and the choice saves as
    # the provider-prefixed value the wire routes on
    page.click('[data-testid="settings-field-llm.model"]')
    page.click('[data-testid="settings-model-option-gemini/gemini-2.5-flash"]')
    page.click('[data-testid="settings-save-llm.model"]')
    page.wait_for_selector('[data-testid="settings-save-llm.model"]', state="detached")
    assert (
        "gemini/gemini-2.5-flash"
        in page.locator('[data-testid="settings-field-llm.model"]').inner_text()
    )

    # setup is finished by having saved it, and no finish-setup entry is left
    assert page.get_by_role("link", name="Finish setup").count() == 0
