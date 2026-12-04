"""Request an owner-confirmed UptimeRobot monitor for a deployed health URL."""

from __future__ import annotations

from hashlib import sha256
from time import monotonic
from urllib.parse import urlencode

import httpx
from rich.console import Console

from ..vault.schema import normalize_origin

_AGENT_MONITOR = "https://api.uptimerobot.com/agentic/agent-monitor"


def _counter(nonce: str, difficulty: int) -> int:
    deadline = monotonic() + 20
    threshold = 1 << (256 - difficulty)
    prefix = f"{nonce}|".encode()
    counter = 0
    while True:
        if int.from_bytes(sha256(prefix + str(counter).encode()).digest(), "big") < threshold:
            return counter
        counter += 1
        if counter % 4096 == 0 and monotonic() >= deadline:
            raise TimeoutError


def request_activation(client: httpx.Client, *, url: str, email: str) -> None:
    target = {"url": url, "email": email}
    for attempt in range(2):
        challenge = (
            client.get(f"{_AGENT_MONITOR}/challenge", params=target).raise_for_status().json()
        )
        nonce = challenge["nonce"]
        timestamp = challenge["timestamp"]
        difficulty = challenge["difficulty"]
        signature = challenge["signature"]
        if (
            not isinstance(nonce, str)
            or not nonce
            or type(timestamp) is not int
            or type(difficulty) is not int
            or not 0 <= difficulty <= 256
            or not isinstance(signature, str)
            or not signature
        ):
            raise ValueError("invalid monitor challenge")
        response = client.post(
            _AGENT_MONITOR,
            json={
                **target,
                "nonce": nonce,
                "timestamp": timestamp,
                "counter": _counter(nonce, difficulty),
                "signature": signature,
            },
        )
        if (
            attempt == 0
            and response.status_code == 400
            and response.json().get("code") == "INVALID_PROOF_OF_WORK"
        ):
            continue
        response.raise_for_status()
        if response.json().get("status") != "ok":
            raise ValueError("unexpected monitor response")
        return


def guide_activation(console: Console, client: httpx.Client, origin: str, email: str) -> None:
    url = f"{normalize_origin(origin)}/healthz"
    email = email.strip()
    try:
        request_activation(client, url=url, email=email)
    except (httpx.HTTPError, OSError, KeyError, TypeError, ValueError, AttributeError):
        console.print("Could not request the UptimeRobot activation email.")
    else:
        console.print("UptimeRobot received the request. Check your inbox for the activation link.")
        console.print("Open the link and click Activate to start monitoring.")
    fallback = "https://uptimerobot.com/quick-start?" + urlencode({"url": url, "email": email})
    console.print("If the email does not arrive, open this link to retry:")
    console.print(fallback, markup=False, highlight=False, soft_wrap=True)
