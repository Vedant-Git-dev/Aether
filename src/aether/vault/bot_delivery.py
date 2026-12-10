"""Reply to an authenticated sealed DM using its original durable admission."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256

import discord
from telegram.error import TelegramError

from ..alerts.spec import AlertSpec
from ..alerts.temporal import resolve_time
from ..chat.ws import ChatHistory
from ..connectors.base import split_message
from ..memory.deliveries import Deliveries
from ..memory.entities import Sender
from ..memory.events import is_allowlisted
from ..message_catalog import render
from ..secret_store import SecretStore
from ..tools.result import ToolOutcome
from .chat_memory import recall_chat
from .chat_plan import BotTurn
from .chat_reply import reply_to_bot_dm
from .errors import VaultProtocolError
from .keyed_work import TransactionPool, scoped_config
from .lease_work import LeaseWork
from .reminders import ReminderDestinations
from .scope import VaultError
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

        admitted = datetime.fromisoformat(event["admitted_at"])
        occurred = event.get("occurred_at")
        received = datetime.fromisoformat(occurred) if occurred else admitted
        turn = BotTurn(source, owner_id, event["chat_ref"], event["message_id"], received, admitted)

        async with work.transaction() as conn:
            history = ChatHistory.scoped(TransactionPool(conn), work.scope, ver=refs["memory"])
            prior = await history.conversation(turn.history_key, before_job=job.job)
            await history.append(
                source,
                "in",
                event["text"],
                conversation=turn.history_key,
                job=job.job,
                message_id=turn.message_id,
            )

        async def prepare_reminder(conn, spec: AlertSpec, after_seconds: int | None):
            locale = config.agent.locale
            authorization = service.authorization
            if (
                not config.alerts.enabled
                or authorization is None
                or ("scheduler.reminder" not in authorization["use_cases"])
            ):
                return ToolOutcome.unavailable(
                    render("alerts.chat_scheduler_unavailable", locale=locale)
                )
            due = resolve_time(
                spec.remind_at, after_seconds, turn.received_at, config.memory.default_timezone
            )
            if due is None:
                return ToolOutcome.refused(render("alerts.reminder_needs_time", locale=locale))
            if due <= datetime.now(UTC):
                return ToolOutcome.refused(render("alerts.chat_reminder_passed", locale=locale))
            if not spec.title or len(spec.title) > 200 or spec.action is not None:
                return ToolOutcome.refused("Please specify what the reminder should say.")
            channel = spec.channel or source
            destination_owner = None
            if channel == source:
                destination_owner = owner_id
            elif channel != "panel":
                secrets = SecretStore.scoped(
                    TransactionPool(conn), work.scope, ver=refs["credentials"]
                )
                try:
                    _, _, destination_owner = await destinations.route(channel, config, secrets)
                except (VaultProtocolError, VaultError):
                    return ToolOutcome.refused(
                        render("alerts.chat_reminder_destination", locale=locale)
                    )
            return replace(
                spec,
                remind_at=due.isoformat(),
                channel=channel,
                destination_owner=destination_owner,
            )

        delivered = False
        typing = None

        async def pulse():
            delay = destinations.typing_refresh(source)
            while True:
                try:
                    async with asyncio.timeout(delay / 2):
                        work.scope.require("credentials", refs["credentials"])
                        await work.step(lambda: destinations.show_typing(source, token, owner_id))
                except (TimeoutError, OSError, TelegramError, discord.DiscordException):
                    pass
                except (VaultProtocolError, VaultError):
                    return
                await asyncio.sleep(delay)

        async def stop_typing():
            if typing is not None:
                typing.cancel()
                with suppress(asyncio.CancelledError):
                    await typing

        async def chat_recall(conn, query):
            return await recall_chat(service, work, conn, config, turn, query, event["text"])

        def alert_visible(alert) -> bool:
            return alert.spec.destination_owner == owner_id and alert.spec.channel == source

        async def record_intent(text: str, effects=None) -> bool:
            nonlocal delivered
            await stop_typing()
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
                    return False
                if not receipts or not all(receipts):
                    await deliveries.mark_abandoned(record.id, "Delivery could not be confirmed.")
                    return False
                await deliveries.mark_sent(record.id, ",".join(receipts))
                await ChatHistory.scoped(
                    TransactionPool(conn), work.scope, ver=refs["memory"]
                ).append(
                    source,
                    "out",
                    text,
                    conversation=turn.history_key,
                    job=job.job,
                    message_id=turn.message_id,
                    receipts=effects,
                )
                delivered = True
                return True

        if not config.llm.model:
            return await record_intent(render("chat.model_unavailable", locale=config.agent.locale))
        typing = asyncio.create_task(pulse())
        try:
            await reply_to_bot_dm(
                lambda: service,
                config_path,
                event["text"],
                record_intent,
                surface=source,
                lease_work=work,
                dispatch=record_intent,
                turn_envelope=turn,
                history=prior,
                prepare_reminder=prepare_reminder,
                alert_visible=alert_visible,
                chat_recall=chat_recall,
                before_mutation=lambda conn: job.advance(conn, 1),
            )
        finally:
            await stop_typing()
        return delivered

    return reply
