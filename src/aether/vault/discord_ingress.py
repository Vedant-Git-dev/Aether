"""Capture authenticated owner DMs from Discord's retained message history."""

from __future__ import annotations

import asyncio
import hmac
import logging
from contextlib import suppress
from secrets import token_hex
from typing import TYPE_CHECKING

import discord

from ..connectors.base import split_message
from ..connectors.discord import MESSAGE_CAP_CHARS
from ..message_catalog import render
from .errors import VaultProtocolError
from .ingress import Ingress, SurfaceSetting, TransportDelivery
from .runtime import STORAGE_ERRORS
from .scope import VaultError

if TYPE_CHECKING:
    from .chat_reply import BotReply

log = logging.getLogger("aether.vault.discord")
_POLL_SECONDS = 10
# The setting is asked for again on every pass; the session is rebuilt only
# when the token it was opened with is no longer the one the vault holds.
_RESOLVE_SECONDS = 60
_IDLE_SECONDS = 30


def _source_id(channel, message) -> str:
    return f"discord:{channel.id}:{message.id}"


def _token(secret: bytes, value: str) -> bytes:
    return hmac.digest(secret, value.encode(), "sha256")


async def _capture(channel, ingress, message, secret, reply):
    source_id = _source_id(channel, message)
    token = _token(secret, source_id)
    conversation = _token(secret, f"discord:chat:{channel.id}")
    attachments = [{"filename": item.filename, "length": item.size} for item in message.attachments]
    if any(type(item["length"]) is not int or item["length"] <= 0 for item in attachments):
        raise VaultProtocolError("transient")

    async def body():
        for item in message.attachments:
            data = await item.read()
            if len(data) != item.size:
                raise VaultProtocolError("transient")
            yield data

    async def authenticate():
        return TransportDelivery(
            token,
            {
                "source": "discord",
                "source_id": source_id,
                "sender": {
                    "platform": "discord",
                    "handle": getattr(message.author, "name", None) or str(message.author.id),
                    "provider_id": str(message.author.id),
                },
                "chat_ref": str(channel.id),
                "message_id": str(message.id),
                "text": message.content,
                "occurred_at": message.created_at.isoformat() if message.created_at else None,
                "attachments": attachments,
            },
            sum(item["length"] for item in attachments),
            conversation,
        )

    fresh = reply is not None and message.content and not await ingress.received(token)
    receipt = await ingress.accept(body(), authenticate)

    async def send():
        await channel.send(render("vault.status.locked"), nonce=token_hex(12), enforce_nonce=True)

    try:
        await ingress.notice(receipt, conversation, send)
    except (discord.HTTPException, TimeoutError):
        log.warning("Discord lock notice delivery could not be confirmed.")

    if reply is not None and fresh:

        async def send_reply(text: str) -> None:
            for part in split_message(text, MESSAGE_CAP_CHARS):
                await channel.send(
                    part,
                    allowed_mentions=discord.AllowedMentions.none(),
                    nonce=token_hex(12),
                    enforce_nonce=True,
                )

        await reply(message.content, send_reply)


async def capture_history(
    channel,
    ingress: Ingress,
    owner: int,
    secret: bytes,
    after=None,
    *,
    reply: BotReply | None = None,
):
    def belongs_to_owner(message):
        return message.author.id == owner and not message.author.bot

    if after is None:
        # Recover the checkpoint from encrypted receipts and provider history.
        # This scan holds at most a provider page and reads no attachment bytes.
        async for message in channel.history(limit=None, oldest_first=False):
            if belongs_to_owner(message) and await ingress.received(
                _token(secret, _source_id(channel, message))
            ):
                after = discord.Object(id=message.id)
                break

    async for message in channel.history(limit=None, after=after, oldest_first=True):
        if belongs_to_owner(message):
            await _capture(channel, ingress, message, secret, reply)
        after = discord.Object(id=message.id)
    return after


async def _watch_owner(
    client, ingress: Ingress, owner: int, secret: bytes, reply: BotReply | None
) -> None:
    channel = None
    checkpoint = None
    while True:
        try:
            if channel is None:
                channel = await client.create_dm(discord.Object(id=owner))
            checkpoint = await capture_history(
                channel, ingress, owner, secret, checkpoint, reply=reply
            )
        except discord.NotFound:
            channel = None
            checkpoint = None
            log.warning(
                "A Discord owner conversation is unavailable. Capture coverage is unconfirmed."
            )
        except (discord.DiscordException, VaultProtocolError, *STORAGE_ERRORS):
            log.warning("A Discord owner conversation has incomplete capture. Waiting to retry.")
        await asyncio.sleep(_POLL_SECONDS)


async def watch_discord(
    ingress: Ingress,
    owners: frozenset[int],
    setting: SurfaceSetting,
    secret: bytes,
    *,
    reply: BotReply | None = None,
) -> None:
    """Capture Discord DMs for as long as the surface has a token.

    The setting is asked for on every pass, so a token pasted, replaced or
    removed in the panel takes effect without a restart — but the session is
    only rebuilt when the token actually changes: Discord counts every login,
    and one per pass would spend the day's allowance on nothing."""
    if not owners:
        return
    log.warning("Discord restarted. Coverage of messages during the outage is unconfirmed.")
    session: asyncio.Task[None] | None = None
    token = ""
    while True:
        try:
            enabled, fresh = await setting()
        except (VaultProtocolError, VaultError, *STORAGE_ERRORS):
            log.info("Discord is waiting for vault access to its transport token.")
            enabled, fresh = False, ""
        if not enabled:
            fresh = ""
        if session is not None and (fresh != token or session.done()):
            session.cancel()
            with suppress(asyncio.CancelledError):
                await session
            session = None
        if session is None and fresh:
            token = fresh
            session = asyncio.create_task(_session(ingress, owners, token, secret, reply))
        await asyncio.sleep(_RESOLVE_SECONDS if fresh else _IDLE_SECONDS)


async def _session(
    ingress: Ingress, owners: frozenset[int], token: str, secret: bytes, reply: BotReply | None
) -> None:
    """One Discord session: every owner's DMs, until it is cancelled."""
    try:
        async with discord.Client(intents=discord.Intents.none()) as client:
            await client.login(token)
            bot_secret = _token(secret, f"discord:bot:{client.user.id}")
            async with asyncio.TaskGroup() as workers:
                for owner in sorted(owners):
                    workers.create_task(_watch_owner(client, ingress, owner, bot_secret, reply))
    except (discord.DiscordException, *STORAGE_ERRORS):
        log.warning("Discord is unavailable. Waiting to reconnect.")
