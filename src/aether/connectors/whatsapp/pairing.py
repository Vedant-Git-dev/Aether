"""Short-lived, tab-bound ownership challenges. No chat content enters Aether."""

import asyncio
import hmac
import secrets
import time
from contextlib import suppress

from ...whatsapp_identity import number, phone
from .protocol import Binding, Enrollment, Frame, PairUpdate, ProtocolError


class PairError(Exception):
    pass


def masked(account):
    return "Ending in " + number(account)[-4:] if number(account) else None


class Pairing:
    def __init__(self, connector):
        self.connector = connector
        self.attempt = None
        self.lock = asyncio.Lock()
        self.cooldown = 0

    async def start(self, mode, owner):
        async with self.lock:
            if self.attempt or time.monotonic() < self.cooldown:
                raise PairError(
                    "A link attempt is already in progress or cooling down. Try again later."
                )
            if (
                mode not in ("dedicated", "personal")
                or not isinstance(owner, str)
                or (mode == "dedicated" and not phone(owner))
            ):
                raise PairError(
                    "Choose an account type and enter the other number with its country code for a separate account."
                )
            if not self.connector.pairing_available:
                raise PairError("Reinstall Aether to connect WhatsApp.")
            generation = await self.connector.store.reserve()
            attempt = Attempt(
                self.connector, generation, mode, phone(owner) if mode == "dedicated" else ""
            )
            self.attempt = attempt
            try:
                async with asyncio.timeout(8):
                    await attempt.bridge.start()
                    await attempt.exchange("begin")
                self.timer = asyncio.create_task(self._expire(attempt))
                return {"attempt": attempt.id, "secret": attempt.secret, **attempt.view()}
            except BaseException:
                await self.clear()
                raise

    async def _expire(self, attempt):
        await asyncio.sleep(max(0, attempt.deadline - time.monotonic()))
        async with self.lock:
            if self.attempt is attempt:
                await self.clear()

    async def clear(self, *, linked=False):
        attempt, self.attempt = self.attempt, None
        if not attempt:
            return
        timer = getattr(self, "timer", None)
        if timer and timer is not asyncio.current_task():
            timer.cancel()
        try:
            await attempt.bridge.close()
        finally:
            if not linked:
                with suppress(Exception):
                    await self.connector.store.purge(attempt.generation)

    async def step(self, attempt_id, secret, action):
        async with self.lock:
            a = self.attempt
            if (
                not a
                or attempt_id != a.id
                or not secret.isascii()
                or not hmac.compare_digest(secret, a.secret)
            ):
                raise PairError("This link attempt is unavailable. Start again.")
            if action == "cancel":
                await self.clear()
                return {"cancelled": True}
            if action == "confirm" and (not a.account or a.code):
                raise PairError("This confirmation is no longer available.")
            try:
                if action == "confirm" and a.mode == "personal":
                    await a.exchange("confirm")
                elif action == "confirm":
                    a.code = secrets.token_hex(8)
                    await a.exchange("challenge")
                else:
                    await a.exchange("check" if a.code else "observe")
                if a.failures >= 5:
                    self.cooldown = time.monotonic() + 60
                    raise PairError("Too many incorrect codes. Try again in a minute.")
                if a.device:
                    binding = Binding(
                        mode=a.mode,
                        challenge_id=a.challenge_id,
                        account=a.account,
                        owner=a.owner,
                        destination=a.owner,
                        mapping_revision=0,
                        permission=0,
                        confirmed=a.mode == "dedicated",
                    )
                    await self.connector.store.activate(a.generation, binding, a.device)
                    await self.clear(linked=True)
                    settings = self.connector.config.messaging.whatsapp
                    settings.mode = a.mode
                    settings.enabled = True
                    return {"linked": True}
                return a.view()
            except BaseException:
                await self.clear()
                raise


class Attempt:
    def __init__(self, connector, generation, mode, owner):
        self.id = secrets.token_hex(16)
        self.secret = secrets.token_urlsafe(32)
        self.deadline = time.monotonic() + 180
        self.mode, self.tel, self.generation = mode, owner, generation
        self.bridge = connector._transport()
        self.serial = self.failures = 0
        self.challenge_id = None
        self.account = self.owner = self.code = self.device = self.qr = ""

    def view(self):
        return {
            "mode": self.mode,
            "qr": self.qr,
            "account": masked(self.account),
            "challenge": self.code,
        }

    async def exchange(self, kind):
        self.serial += 1
        frame = Frame(
            version=1,
            id=self.serial,
            generation=self.generation,
            permission=0,
            payload=Enrollment(
                kind=kind,
                mode=self.mode,
                owner=self.tel,
                code=self.code if kind == "challenge" else "",
            ),
        )
        if time.monotonic() >= self.deadline:
            raise PairError("This link attempt expired. Start again.")
        async with asyncio.timeout(8):
            response = await self.bridge.exchange(frame)
        frame.match(response)
        result = response.payload
        if time.monotonic() >= self.deadline:
            raise PairError("This link attempt expired. Start again.")
        if not isinstance(result, PairUpdate):
            raise ProtocolError
        if self.mode == "personal" and (
            result.proof
            or result.owner != result.account
            or bool(result.device) != (kind == "confirm")
        ):
            raise ProtocolError
        if not result.account:
            if self.account or not result.qr:
                raise ProtocolError
            self.qr = result.qr
            return
        if not number(result.account) or (self.account and self.account != result.account):
            raise ProtocolError
        self.account, self.qr = result.account, ""
        if self.mode == "dedicated":
            if number(result.owner) != self.tel or result.owner == self.account:
                raise PairError("Use a different verified WhatsApp number for the owner.")
            self.owner = result.owner
        else:
            self.owner = self.account
            self.device = result.device
            return
        proof = result.proof
        if proof and kind == "check":
            if (
                proof.fresh
                and not proof.forwarded
                and not proof.edited
                and proof.author == proof.chat == self.owner
                and proof.device == "external"
                and proof.code.isascii()
                and hmac.compare_digest(proof.code, self.code)
                and result.device
            ):
                self.device = result.device
                self.challenge_id = proof.message_id
            else:
                self.failures += 1
