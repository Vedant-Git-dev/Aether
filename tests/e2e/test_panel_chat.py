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


def test_finish_setup_uses_a_bot_and_verifies_the_dm_reply(page, live_server):
    ready = False
    submissions = []

    def setup(route):
        if route.request.method == "GET":
            route.fulfill(json={"ready": ready, "channels": ["telegram", "discord"]})
        else:
            submissions.append(route.request.post_data_json)
            route.fulfill(json={"saved": True})

    page.route("**/api/setup/chat", setup)
    page.route(
        "**/api/setup/models",
        lambda route: route.fulfill(json={"models": ["vendor/fast-chat", "vendor/long-chat"]}),
    )
    sign_in(page, live_server)
    page.get_by_role("link", name="Finish setup").click()
    channel = page.get_by_label("Chat channel")
    channel.wait_for()
    assert channel.locator("option").all_text_contents() == [
        "Choose a chat channel",
        "Telegram",
        "Discord",
    ]
    channel.select_option("discord")
    page.get_by_label("Model provider").select_option("groq")
    page.get_by_label("API key").fill("fixture-credential")
    page.get_by_role("button", name="Load available models").click()
    page.get_by_role("button", name="pick a model").click()
    search = page.get_by_placeholder("filter models")
    search.fill("long chat")
    assert page.get_by_role("button", name="groq/vendor/fast-chat").count() == 0
    search.press("ArrowDown")
    page.keyboard.press("Enter")
    page.get_by_role("button", name="Save model").click()
    page.get_by_text("Send a new direct message to your Discord bot.", exact=False).wait_for()
    assert submissions == [
        {
            "channel": "discord",
            "provider": "groq",
            "key": "fixture-credential",
            "model": "vendor/long-chat",
        }
    ]
    ready = True
    page.get_by_text("Your bot replied. Setup is complete.").wait_for()
