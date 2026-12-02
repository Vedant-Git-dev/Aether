"""Send opaque Firebase wake hints with a scoped, short-lived access token."""

import asyncio
import json
import re
import time
from secrets import token_bytes

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from .schema import b64u_encode

_OAUTH = "https://oauth2.googleapis.com/token"
_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"


class FcmWakeSender:
    def __init__(self, service_account: str, http: httpx.AsyncClient) -> None:
        account = json.loads(service_account)
        self._email = account["client_email"]
        project = account["project_id"]
        if not isinstance(self._email, str) or not re.fullmatch(r"[a-z0-9-]+", project):
            raise ValueError("Invalid Firebase service account.")
        key = serialization.load_pem_private_key(account["private_key"].encode(), password=None)
        if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
            raise ValueError("Invalid Firebase signing key.")
        self._key = key
        self._endpoint = f"https://fcm.googleapis.com/v1/projects/{project}/messages:send"
        self._http = http
        self._token = ""
        self._expires = 0.0
        self._lock = asyncio.Lock()

    async def _access_token(self) -> str:
        async with self._lock:
            now = int(time.time())
            if time.monotonic() < self._expires:
                return self._token
            header = b64u_encode(b'{"alg":"RS256","typ":"JWT"}')
            claims = b64u_encode(
                json.dumps(
                    {
                        "iss": self._email,
                        "scope": _SCOPE,
                        "aud": _OAUTH,
                        "iat": now,
                        "exp": now + 3600,
                    }
                ).encode()
            )
            body = f"{header}.{claims}"
            signature = self._key.sign(body.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
            reply = await self._http.post(
                _OAUTH,
                data={
                    "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                    "assertion": f"{body}.{b64u_encode(signature)}",
                },
            )
            reply.raise_for_status()
            token = reply.json()
            self._token = token["access_token"]
            self._expires = time.monotonic() + max(0, min(3600, int(token["expires_in"])) - 60)
            return self._token

    async def __call__(self, topic: str) -> None:
        token = await self._access_token()
        reply = await self._http.post(
            self._endpoint,
            headers={"Authorization": f"Bearer {token}"},
            json={
                "message": {
                    "topic": topic,
                    "data": {"wake": b64u_encode(token_bytes(32))},
                    "android": {"ttl": "30s", "collapse_key": "vault"},
                }
            },
        )
        if reply.status_code == 401 and self._token == token:
            self._expires = 0.0
        reply.raise_for_status()
