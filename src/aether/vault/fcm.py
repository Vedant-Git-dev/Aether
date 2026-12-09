"""Send opaque Firebase wake hints with a scoped, short-lived access token."""

import asyncio
import json
import re
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from secrets import token_bytes

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from .schema import (
    NONCE_BYTES,
    b64u_decode,
    b64u_encode,
    normalize_origin,
    validate_fcm_device_token,
)

_OAUTH = "https://oauth2.googleapis.com/token"
_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
WAKE_RELAY_PATH = "/api/v1/vault/wake-relay"
# The release maintainer sets this to the shared Apps Script deployment URL.
DEFAULT_WAKE_RELAY_URL = "https://script.google.com/macros/s/AKfycbxiDhdfuO6zDyzUcS9A2X4Zn3p31ERqmx7KyBvn-K0-ZXzb6Rg864m-ubhbmrHcUBgycw/exec"
_SCRIPT_URL = re.compile(r"https://script\.google\.com/macros/s/[A-Za-z0-9_-]+/exec")


class GoogleWakeSender:
    def __init__(self, url: str, http: httpx.AsyncClient) -> None:
        if not _SCRIPT_URL.fullmatch(url):
            raise ValueError("Invalid Google Apps Script relay URL.")
        self._url = url
        self._http = http

    async def __call__(self, target: str, *, notice: bool = False, direct: bool = False) -> None:
        if direct:
            validate_fcm_device_token(target)
            payload = {"token": target, "notice": True} if notice else {"token": target}
            if not await self._accepted(payload):
                raise ValueError("The shared relay did not accept the wake.")
            return
        b64u_decode(target, field="wake topic", length=NONCE_BYTES)
        if notice and await self._accepted({"topic": target, "notice": True}):
            return
        if not await self._accepted({"topic": target}):
            raise ValueError("The shared relay did not accept the wake.")

    async def _accepted(self, payload: dict[str, str | bool]) -> bool:
        response = await self._http.post(self._url, json=payload, follow_redirects=False)
        if response.status_code in {302, 303} and "location" in response.headers:
            target = httpx.URL(response.headers["location"])
            if (
                target.scheme != "https"
                or target.host != "script.googleusercontent.com"
                or target.port is not None
                or target.userinfo
                or target.path != "/macros/echo"
            ):
                raise ValueError("Unexpected Google Apps Script response URL.")
            response = await self._http.get(target, follow_redirects=False)
        response.raise_for_status()
        if response.status_code == 200:
            result = response.json()
            if result in ({"ok": True}, {"ok": False}):
                return result["ok"]
        raise ValueError("Unexpected response from the shared wake relay.")


class RelayWakeSender:
    def __init__(self, origin: str, http: httpx.AsyncClient) -> None:
        self._url = normalize_origin(origin) + WAKE_RELAY_PATH
        self._http = http

    async def __call__(self, target: str, *, notice: bool = False, direct: bool = False) -> None:
        headers = {"Authorization": f"Bearer {target}"}
        if direct:
            validate_fcm_device_token(target)
            headers["X-Aether-Wake-Target"] = "device"
        else:
            b64u_decode(target, field="wake topic", length=NONCE_BYTES)
        if notice:
            headers["X-Aether-Wake"] = "notice"
        response = await self._http.post(self._url, headers=headers, follow_redirects=False)
        response.raise_for_status()
        if response.status_code != 204:
            raise ValueError("The wake relay returned an unexpected response.")


class WakeRelay:
    """Bound the cost of forwarding opaque wake capabilities, without vault access."""

    def __init__(
        self, send: Callable[..., Awaitable[None]], *, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.send = send
        self._clock = clock
        self._window = -1
        self._total = 0
        self._sources: Counter[str] = Counter()
        self._topics: Counter[str] = Counter()

    def admit(self, source: str, topic: str) -> bool:
        window = int(self._clock()) // 60
        if window != self._window:
            self._window = window
            self._total = 0
            self._sources.clear()
            self._topics.clear()
        if self._total >= 120 or self._sources[source] >= 30 or self._topics[topic] >= 12:
            return False
        self._total += 1
        self._sources[source] += 1
        self._topics[topic] += 1
        return True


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

    async def send_access_expired(self, target: str, notice_id: str) -> None:
        validate_fcm_device_token(target)
        b64u_decode(notice_id, field="notice identifier", length=32)
        token = await self._access_token()
        response = await self._http.post(
            self._endpoint,
            headers={"Authorization": f"Bearer {token}"},
            json={
                "message": {
                    "token": target,
                    "data": {"kind": "vault_access_expired", "notice_id": notice_id},
                    "android": {
                        "ttl": "86400s",
                        "priority": "high",
                        "collapse_key": "vault_access",
                    },
                }
            },
            follow_redirects=False,
        )
        if response.status_code == 401 and self._token == token:
            self._expires = 0.0
        response.raise_for_status()

    async def __call__(self, target: str, *, notice: bool = False, direct: bool = False) -> None:
        if direct:
            validate_fcm_device_token(target)
        token = await self._access_token()
        data = {"wake": b64u_encode(token_bytes(32))}
        android = {"ttl": "30s"}
        if not (direct or notice):
            android["collapse_key"] = "vault"
        if notice:
            data["notice"] = "1"
            android["priority"] = "high"
        reply = await self._http.post(
            self._endpoint,
            headers={"Authorization": f"Bearer {token}"},
            json={
                "message": {
                    "token" if direct else "topic": target,
                    "data": data,
                    "android": android,
                }
            },
        )
        if reply.status_code == 401 and self._token == token:
            self._expires = 0.0
        reply.raise_for_status()
