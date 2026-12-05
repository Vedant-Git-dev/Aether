import pytest

from .signin import sign_in

pytestmark = pytest.mark.e2e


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
