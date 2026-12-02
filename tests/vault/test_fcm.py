import json
from base64 import urlsafe_b64decode

import httpx
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

from aether.vault.fcm import FcmWakeSender
from aether.vault.schema import b64u_encode


async def test_fcm_sends_only_an_opaque_wake_and_reuses_the_scoped_access_token():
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
    topic = b64u_encode(bytes(32))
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
        assert len(wake_id) == 43 and wake_id != topic
        assert wire == {
            "message": {
                "topic": topic,
                "data": {"wake": wake_id},
                "android": {"ttl": "30s", "collapse_key": "vault"},
            }
        }
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        sender = FcmWakeSender(account, http)
        await sender(topic)
        await sender(topic)
    assert len(requests) == 3
    assert len(set(wake_ids)) == 2
