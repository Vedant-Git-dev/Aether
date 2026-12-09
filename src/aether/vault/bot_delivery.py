"""Reply to an authenticated sealed DM using its original durable admission."""

from __future__ import annotations

import asyncio
from hashlib import sha256

import discord
from telegram.error import TelegramError

from ..connectors.base import split_message
from ..memory.deliveries import Deliveries
from ..memory.entities import Sender
from ..memory.events import is_allowlisted
from ..secret_store import SecretStore
from .chat_reply import reply_to_bot_dm
from .errors import VaultProtocolError
from .keyed_work import TransactionPool, scoped_config
from .lease_work import LeaseWork
from .reminders import ReminderDestinations
from .service import LeaseService


def sealed_bot_reply(destinations: ReminderDestinations, config_path: str | None):
    async def reply(service: LeaseService, work: LeaseWork, event: dict) -> bool:
        source = event.get("source")
        sender = event.get("sender")
        if source not in destinations.owners or not isinstance(sender, dict):
            return False
        owner = sender.get("provider_id")
        handle = sender.get("handle")
        if (
            not isinstance(owner, str)
            or not owner.isascii()
            or not owner.isdigit()
            or len(owner) > 20
        ):
            return False
        owner_id = int(owner)
        if owner_id not in destinations.owners[source] or not isinstance(handle, str):
            return False
        refs = dict(work.scope.refs)
        ops = refs["operations"]
        job = work.job
        assert job is not None
        async with work.transaction() as conn:
            pool = TransactionPool(conn)
            config = await scoped_config(pool, work.scope, ops, config_path)
            if not is_allowlisted(
                config.contacts, source, Sender(source, handle, (f"id:{owner}",))
            ):
                return False
            secrets = SecretStore.scoped(pool, work.scope, ver=refs["credentials"])
            token = await secrets.get(f"{source.upper()}_BOT_TOKEN")
            if token and not getattr(config.messaging, source).enabled:
                return False
            token = token or destinations.fallback_tokens[source]
            if not token:
                raise VaultProtocolError("category_unavailable")

        delivered = False

        async def record_intent(text: str) -> None:
            nonlocal delivered
            async with work.transaction() as conn:
                deliveries = Deliveries.scoped(TransactionPool(conn), work.scope, ver=ops)
                record = await deliveries.record_queued(source, text, vault_job_id=job.job)
                if record is None:
                    raise VaultProtocolError("bad_scope")
                if job.checkpoint == 1:
                    await job.advance(conn, 1)
            job.checkpoint = 2
            async with work.transaction() as conn:
                deliveries = Deliveries.scoped(TransactionPool(conn), work.scope, ver=ops)
                receipts = []
                try:
                    async with asyncio.timeout(8):
                        for index, part in enumerate(split_message(text, 1900)):
                            work.scope.require("credentials", refs["credentials"])
                            nonce = sha256(job.job + index.to_bytes(4, "big")).hexdigest()[:24]
                            receipts.append(
                                await destinations.send(source, token, owner_id, part, nonce=nonce)
                            )
                except (
                    TimeoutError,
                    OSError,
                    VaultProtocolError,
                    TelegramError,
                    discord.DiscordException,
                ):
                    await deliveries.mark_abandoned(record.id, "Delivery could not be confirmed.")
                    return
                if not receipts or not all(receipts):
                    await deliveries.mark_abandoned(record.id, "Delivery could not be confirmed.")
                    return
                await deliveries.mark_sent(record.id, ",".join(receipts))
                delivered = True

        await reply_to_bot_dm(
            lambda: service,
            config_path,
            event["text"],
            record_intent,
            surface=source,
            lease_work=work,
            dispatch=record_intent,
            before_mutation=lambda conn: job.advance(conn, 1),
        )
        return delivered

    return reply
