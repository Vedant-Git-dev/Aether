import json
from base64 import urlsafe_b64decode

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from fastapi import FastAPI

from aether.vault.fcm import (
    WAKE_RELAY_PATH,
    FcmWakeSender,
    GoogleWakeSender,
    RelayWakeSender,
    WakeRelay,
)
from aether.vault.http import router
from aether.vault.schema import b64u_encode


@pytest.mark.parametrize("direct", [False, True])
async def test_fcm_sends_only_an_opaque_wake_and_reuses_the_scoped_access_token(direct):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    account = json.dumps(
        {
            "client_email": "sender@example.test",
            "project_id": "test-project",
            "private_key": key.private_bytes(
                Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()
            ).decode(),
        }
    )
    target = "synthetic:registration-token-with-no-device" if direct else b64u_encode(bytes(32))
    requests = []
    wake_ids = []

    def handle(request):
        requests.append(request)
        if request.url.host == "oauth2.googleapis.com":
            from urllib.parse import parse_qs

            assertion = parse_qs(request.content.decode())["assertion"][0]
            payload = assertion.split(".")[1]
            claims = json.loads(urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
            assert claims["scope"] == "https://www.googleapis.com/auth/firebase.messaging"
            return httpx.Response(200, json={"access_token": "test-token", "expires_in": 3600})
        assert request.url == "https://fcm.googleapis.com/v1/projects/test-project/messages:send"
        assert request.headers["authorization"] == "Bearer test-token"
        wire = json.loads(request.content)
        wake_id = wire["message"]["data"]["wake"]
        wake_ids.append(wake_id)
        assert len(wake_id) == 43 and wake_id != target
        android = (
            {"ttl": "30s", "priority": "high"}
            if direct
            else {"ttl": "30s", "collapse_key": "vault"}
        )
        assert wire == {
            "message": {
                "token" if direct else "topic": target,
                "data": {"wake": wake_id, **({"notice": "1"} if direct else {})},
                "android": android,
            }
        }
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        sender = FcmWakeSender(account, http)
        await sender(target, direct=direct, notice=direct)
        await sender(target, direct=direct, notice=direct)
    assert len(requests) == 3
    assert len(set(wake_ids)) == 2


async def test_independent_server_can_relay_only_fixed_wakes_and_relay_is_opt_in():
    app = FastAPI()
    app.include_router(router)
    topic = b64u_encode(bytes(32))
    headers = {"Authorization": f"Bearer {topic}"}
    wakes = []

    async def send(capability):
        wakes.append(capability)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://wake.example.test"
    ) as http:
        assert (await http.post(WAKE_RELAY_PATH, headers=headers)).status_code == 503
        app.state.wake_relay = WakeRelay(send, clock=lambda: 0)
        assert (
            await http.post(WAKE_RELAY_PATH, headers={"Authorization": "Bearer x"})
        ).status_code == 401
        assert (await http.post(WAKE_RELAY_PATH, params={"token": topic})).status_code == 401
        assert not wakes

        caller = RelayWakeSender("https://wake.example.test", http)
        for _ in range(12):
            await caller(topic)
        response = await http.post(WAKE_RELAY_PATH, headers=headers)
        assert response.status_code == 429
        assert wakes == [topic] * 12


async def test_wake_relay_caller_never_follows_redirects_with_a_capability():
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(307, headers={"location": "https://elsewhere.example.test/"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), follow_redirects=True
    ) as http:
        caller = RelayWakeSender("https://wake.example.test", http)
        with pytest.raises(httpx.HTTPStatusError) as caught:
            await caller(b64u_encode(bytes(32)))
    assert caught.value.response.status_code == 307
    assert len(requests) == 1
    assert requests[0].content == b""


@pytest.mark.parametrize("notice", [False, True])
@pytest.mark.parametrize("direct", [False, True])
async def test_google_relay_reads_the_content_service_redirect_without_resending_the_target(
    notice, direct
):
    url = "https://script.google.com/macros/s/test-deployment/exec"
    redirect = "https://script.googleusercontent.com/macros/echo?user_content_key=temporary"
    target = "synthetic:registration-token-with-no-device" if direct else b64u_encode(bytes(32))
    requests = []

    def handle(request):
        requests.append(request)
        if request.url == url:
            assert request.method == "POST"
            expected = {
                "token" if direct else "topic": target,
                **({"notice": True} if notice else {}),
            }
            assert json.loads(request.content) == expected
            return httpx.Response(302, headers={"location": redirect})
        assert request.url == redirect
        assert request.method == "GET"
        assert request.content == b""
        assert "authorization" not in request.headers
        return httpx.Response(200, json={"ok": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        await GoogleWakeSender(url, http)(target, notice=notice, direct=direct)
    assert len(requests) == 2


@pytest.mark.parametrize(
    "target",
    [
        "https://example.test/macros/echo",
        "https://script.googleusercontent.com:8443/macros/echo",
        "https://script.googleusercontent.com/other",
    ],
)
async def test_google_relay_rejects_unexpected_redirects(target):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(302, headers={"location": target})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), follow_redirects=True
    ) as http:
        sender = GoogleWakeSender("https://script.google.com/macros/s/test/exec", http)
        with pytest.raises(ValueError, match="Unexpected Google Apps Script response URL"):
            await sender(b64u_encode(bytes(32)))
    assert len(requests) == 1


async def test_google_relay_requires_an_acknowledgment_from_the_script():
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json={"ok": False}))
    ) as http:
        sender = GoogleWakeSender("https://script.google.com/macros/s/test/exec", http)
        with pytest.raises(ValueError, match="did not accept"):
            await sender(b64u_encode(bytes(32)))


async def test_google_relay_falls_back_when_an_old_script_rejects_priority():
    topic = b64u_encode(bytes(32))
    calls = []

    def handle(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": len(calls) == 2})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        sender = GoogleWakeSender("https://script.google.com/macros/s/test/exec", http)
        await sender(topic, notice=True)
    assert calls == [{"topic": topic, "notice": True}, {"topic": topic}]
