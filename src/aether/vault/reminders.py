"""Dispatch sealed reminders with a durable intent and a destination receipt."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from hashlib import sha256

import discord
from telegram import Bot
from telegram.error import TelegramError

from ..alerts.store import AlertStore, where_due
from ..authz.audit import AuditLog
from ..memory.deliveries import Deliveries
from ..message_catalog import render
from ..secret_store import SecretStore
from .errors import VaultProtocolError
from .keyed_work import TransactionPool, active_refs, scoped_config
from .runtime import STORAGE_ERRORS
from .scope import VaultError

_SURFACES = ("telegram", "discord")


class ReminderDestinations:
    def __init__(self, owners: dict, fallback_tokens: dict) -> None:
        self.owners = owners
        self.fallback_tokens = fallback_tokens

    async def route(
        self, channel: str, config, secrets: SecretStore | None, *, owner: int | None = None
    ) -> tuple[str, str, int]:
        explicit = channel.lower().strip()
        enabled = [
            name
            for name in _SURFACES
            if getattr(config.messaging, name).enabled and self.owners[name]
        ]
        if not explicit and len(enabled) == 1:
            explicit = enabled[0]
        if explicit in {"", "panel"}:
            return "panel", "", 0
        if explicit not in _SURFACES:
            raise VaultProtocolError("category_unavailable")
        owners = self.owners[explicit]
        if (
            (owner not in owners)
            if owner is not None
            else (explicit not in enabled or len(owners) != 1)
        ):
            raise VaultProtocolError("category_unavailable")
        assert secrets is not None
        token = await secrets.get(f"{explicit.upper()}_BOT_TOKEN")
        if token and explicit not in enabled:
            raise VaultProtocolError("category_unavailable")
        token = token or self.fallback_tokens[explicit]
        if not token:
            raise VaultProtocolError("category_unavailable")
        return explicit, token, owner if owner is not None else next(iter(self.owners[explicit]))

    async def show_typing(self, surface: str, token: str, owner: int) -> None:
        if surface == "telegram":
            async with Bot(token) as bot:
                await bot.send_chat_action(chat_id=owner, action="typing")
        elif surface == "discord":
            async with discord.Client(intents=discord.Intents.none()) as client:
                await client.login(token)
                channel = await client.create_dm(discord.Object(id=owner))
                await channel.typing()

    def typing_refresh(self, surface: str) -> int:
        # Bot API status lasts five seconds. Discord expires it after ten seconds.
        return {"telegram": 4, "discord": 8}[surface]

    async def send(
        self,
        surface: str,
        token: str,
        owner: int,
        text: str,
        *,
        nonce: str,
    ) -> str:
        if surface == "telegram":
            async with Bot(token) as bot:
                message = await bot.send_message(chat_id=owner, text=text)
        elif surface == "discord":
            async with discord.Client(intents=discord.Intents.none()) as client:
                await client.login(token)
                channel = await client.create_dm(discord.Object(id=owner))
                message = await channel.send(
                    text,
                    allowed_mentions=discord.AllowedMentions.none(),
                    nonce=nonce,
                    enforce_nonce=True,
                )
        else:
            raise VaultProtocolError("bad_scope")
        receipt = message.id if surface == "discord" else message.message_id
        if receipt <= 0:
            raise VaultProtocolError("transient")
        return str(receipt)


async def run_reminder(
    service, row, destinations: ReminderDestinations, config_path: str | None
) -> None:
    item = service.installation
    fingerprint = sha256(row["spec_enc"]).digest()
    job = sha256(item.vault_id + row["spec_enc"]).digest()[:16]
    requires_channel = row["channel"] not in {"", "panel"} or (
        not row["channel"] and any(destinations.owners.values())
    )
    categories = ("credentials", "operations") if requires_channel else ("operations",)
    refs = active_refs(service, categories)
    ops = refs["operations"]

    async with service.work(
        operation="scheduled",
        use_case="scheduler.reminder",
        refs=refs.items(),
        ttl=30,
        writes={("operations", ops): 8},
        job_id=job,
        job_fingerprint=fingerprint,
    ) as work:
        async with work.transaction() as conn:
            pool = TransactionPool(conn)
            if not await conn.fetchval(
                "SELECT 1 FROM alerts WHERE id = $1 AND status = 'active' AND spec_enc = $2 FOR UPDATE",
                row["id"],
                row["spec_enc"],
            ):
                await work.job.advance(conn, work.job.checkpoint, finished=True)
                return
            alerts = AlertStore.scoped(
                pool, work.scope, AuditLog.scoped(pool, work.scope, ver=ops), ver=ops
            )
            deliveries = Deliveries.scoped(pool, work.scope, ver=ops)
            alert = await alerts.get(row["id"])
            if not where_due(alert, datetime.now(UTC)):
                raise VaultProtocolError("conflict")
            if work.job.checkpoint:
                # A crash or deadline may have interrupted a provider after acceptance.
                delivery = await conn.fetchval(
                    "SELECT id FROM deliveries WHERE vault_job_id = $1", job
                )
                if delivery is not None:
                    await deliveries.mark_abandoned(delivery, "Delivery could not be confirmed.")
                await work.job.review(conn)
                return
            config = await scoped_config(pool, work.scope, ops, config_path)
            if not config.alerts.enabled:
                raise VaultProtocolError("category_unavailable")
            credential_store = (
                SecretStore.scoped(pool, work.scope, ver=refs["credentials"])
                if "credentials" in refs
                else None
            )
            surface, token, owner = await destinations.route(
                alert.channel, config, credential_store, owner=alert.spec.destination_owner
            )
            text = render(
                "alerts.reminder_note", title=alert.title or render("alerts.fallback_reminder")
            )
            delivery = await deliveries.record_queued(surface, text, vault_job_id=job)
            if delivery is None:
                raise VaultProtocolError("bad_scope")
            if surface == "panel":
                await deliveries.mark_sent(delivery.id, str(delivery.id))
                await alerts.settle_reminder(alert, datetime.now(UTC))
                await work.job.advance(conn, 0, finished=True)
                return
            await work.job.advance(conn, 0)

        async with work.transaction() as conn:
            pool = TransactionPool(conn)
            if not await conn.fetchval(
                "SELECT 1 FROM alerts WHERE id = $1 AND status = 'active' AND spec_enc = $2 FOR UPDATE",
                alert.id,
                row["spec_enc"],
            ):
                await work.job.review(conn)
                return
            work.scope.require("credentials", refs["credentials"])
            try:
                async with asyncio.timeout(8):
                    receipt = await destinations.send(
                        surface, token, owner, text, nonce=job[:12].hex()
                    )
            except (
                TimeoutError,
                OSError,
                VaultProtocolError,
                discord.DiscordException,
                TelegramError,
            ):
                receipt = ""
            deliveries = Deliveries.scoped(pool, work.scope, ver=ops)
            if not receipt:
                await deliveries.mark_abandoned(delivery.id, "Delivery could not be confirmed.")
                await work.job.review(conn)
                return
            await deliveries.mark_sent(delivery.id, receipt)
            alerts = AlertStore.scoped(
                pool, work.scope, AuditLog.scoped(pool, work.scope, ver=ops), ver=ops
            )
            await alerts.settle_reminder(alert, datetime.now(UTC))
            await work.job.advance(conn, 1, finished=True)


async def watch_reminders(
    runtime, pool, destinations: ReminderDestinations, config_path: str | None
) -> None:
    while True:
        try:
            service = runtime.serving()
            rows = await pool.fetch(
                "SELECT a.id, a.channel, a.spec_enc FROM alerts a LEFT JOIN vault_job j"
                " ON j.vault_id = $1 AND j.job_id = substring(sha256($1 || a.spec_enc),1,16)"
                " WHERE a.status = 'active' AND a.reminder_bucket <= $2"
                " AND (j.phase IS NULL OR j.phase IN ('waiting','claimed','running'))"
                " ORDER BY a.reminder_bucket, a.id LIMIT 8",
                service.installation.vault_id,
                int(datetime.now(UTC).timestamp()) // 60,
            )
            for row in rows:
                work = asyncio.create_task(run_reminder(service, row, destinations, config_path))
                try:
                    await work
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                    break
                except (VaultError, VaultProtocolError, *STORAGE_ERRORS):
                    break
        except (VaultProtocolError, *STORAGE_ERRORS):
            pass
        await runtime.wait_for_scheduled_work(20)
