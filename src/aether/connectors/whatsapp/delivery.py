"""Durable WhatsApp timers. Only the link owner stages bytes or submits a message."""

import asyncio
import contextvars
import logging
import random
import secrets
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from math import ceil

from ...authz.approvals import APPROVED, queued_message
from ...authz.policy import Decision
from ...memory import storage
from ...scope import scope_key, use_scope
from ...tools.model import digest
from ...tools.result import ToolOutcome
from .protocol import Conversation, Delivery, Receipt
from .send import confirmation

log = logging.getLogger(__name__)
CANCELED = "The WhatsApp message was canceled. Check the conversation, permissions and file before requesting it again."
UNCERTAIN = "WhatsApp didn't confirm the message. Check the conversation before trying again."


class DeliveryWorker:
    def __init__(self, link, agent, *, clock=lambda: datetime.now(UTC), draw=random.randint):
        self.link = link
        self.agent = agent
        self.ledger = agent._approvals
        self.clock = clock
        self.draw = draw
        self.wake = asyncio.Event()
        self.lock = asyncio.Lock()
        self.task = None
        self.reconnect = False
        self.typing = {}

    def plan(self, name, params, review):
        cfg = self.link.config.messaging.whatsapp
        target = review["whatsapp_send"]
        context = target.get("context", {})
        paced = cfg.pacing and review["origin"]["kind"] != "scheduled"
        return {
            "paced": paced,
            "name": name,
            "params": params,
            "review": review,
            "context": context,
        }

    def schedule(self, plan):
        cfg = self.link.config.messaging.whatsapp
        start = self.clock()
        typing = 0
        if plan["paced"]:
            wait = 0
            if plan["review"]["origin"]["kind"] != "owner_message":
                wait = self.draw(cfg.delay_min_seconds, cfg.delay_max_seconds)
            start += timedelta(seconds=wait + min(8, ceil(plan["context"].get("length", 0) / 20)))
            typing = min(12, ceil(len(plan["params"].get("text", "")) / 12))
        return {
            "start": start.isoformat(),
            "due": (start + timedelta(seconds=typing)).isoformat(),
            **plan,
            "operation": "3EB0" + secrets.token_hex(9).upper(),
        }

    async def enqueue(self, op, plan):
        if not plan["paced"]:
            async with self.lock:
                item = await self.ledger.next_delivery(op=op)
                if item:
                    return await self.process(*item)
            return await self.ledger.delivery_result(op)
        self.start(restored=False)
        return queued_message(op)

    def start(self, *, restored=True):
        self.reconnect |= restored
        self.wake.set()
        if not self.task or self.task.done():
            self.task = asyncio.create_task(self.run(), context=contextvars.Context())

    async def stop(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    async def run(self):
        try:
            while True:
                self.wake.clear()
                try:
                    async with self.lock:
                        if self.reconnect and self.link.chat_ready:
                            self.reconnect = False
                            await self.reconcile()
                        delay = await self.step()
                except Exception:
                    log.warning("WhatsApp delivery checks interrupted")
                    delay = 30
                if delay == 0:
                    continue
                with suppress(TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), timeout=delay)
        finally:
            for op in list(self.typing):
                await self.pause(op)

    async def step(self):
        item = await self.ledger.next_delivery()
        if not item:
            return None
        row, binding = item
        if row["status"] != "canceling" and self.link.config.messaging.whatsapp.enabled:
            delay = (row["wake_at"] - self.clock()).total_seconds()
            if delay > 0:
                return delay
            if not self.link.chat_ready and self.clock() < row["expires_at"]:
                return (row["expires_at"] - self.clock()).total_seconds()
        await self.process(row, binding)
        return 0

    async def disable(self):
        await storage.cancel_whatsapp(self.link.store.pool)
        await self.drain_canceled()

    async def drain_canceled(self):
        async with self.lock:
            while (item := await self.ledger.next_delivery()) and item[0]["status"] == "canceling":
                await self.process(*item)

    async def pause(self, op):
        if pair := self.typing.pop(op, None):
            access, request = pair
            if access is self.link.access:
                with suppress(Exception):
                    await self.link.sync.request(
                        access, request.model_copy(update={"active": False})
                    )

    async def process(self, row, binding):
        op = row["id"]
        if binding is None:
            await self.pause(op)
            outcome = ToolOutcome.refused(
                "The saved WhatsApp message could not be verified. Please request it again."
            )
            await self.ledger.finish_delivery(row, outcome)
            return outcome
        job = binding["delivery"]
        with use_scope(self.agent.review_scope(job["review"])):
            return await self._process_bound(row, binding, job)

    async def _process_bound(self, row, binding, job):
        op = row["id"]
        review = job["review"]
        target = review["whatsapp_send"]
        ref = row["approval_id"]
        approval = await self.ledger.get(ref) if ref else None
        name, params = job["name"], job["params"]
        tool = self.agent._tools.get(name)
        access = self.link.access
        expires = row["expires_at"]
        due = datetime.fromisoformat(job["due"])
        submitted = False

        def valid():
            return (
                access is self.link.access
                and review.get("scope", "") == scope_key()
                and (not scope_key() or self.agent.review_scope(review) is not None)
                and self.link.chat_ready
                and self.clock() < expires
                and self.agent._tools.get(name) is tool
                and self.agent._tools.available(name)
                and all(review.get(k) == v for k, v in self.agent._review_context().items())
            )

        async def dispatch(conn):
            nonlocal submitted
            if self.clock() < due or not valid():
                return False
            submitted = bool(await self.ledger.dispatch_delivery(conn, row, binding))
            return submitted

        async def check():
            if (
                row["status"] == "canceling"
                or not tool
                or tool.spec.id != "whatsapp.send"
                or not await tool.refresh_connection()
                or not valid()
                or job["expires"] != expires.isoformat()
                or binding["approval_id"] != ref
                or binding["definition"] != tool.spec.definition_digest
            ):
                return False
            if ref:
                return (
                    approval
                    and approval.status == APPROVED
                    and approval.review == review
                    and approval.params == params
                    and approval.tool_name == name
                    and await self.agent._current_review(approval, tool, dict(params)) == review
                )
            ruling = self.agent._policy.classify(
                name,
                params,
                native=True,
                declared=tool.spec.decision,
                aliases=self.agent._tools.aliases_for(name),
            )
            ruling = self.agent._whatsapp_ruling(ruling, target, review["origin"], params)
            if ruling.decision != Decision.ALLOW or review["origin"]["kind"] != "owner_message":
                return False
            if digest(params) != review["inputs"]:
                return False
            if self.clock() >= due:
                return True
            ready = await self.agent._tools.prepare(tool, params, reviewing=True)
            return ready.destination == target

        outcome = ToolOutcome("refused", CANCELED, code="stale")
        try:
            if self.clock() >= expires:
                outcome = ToolOutcome(
                    "refused", "The WhatsApp message expired before sending.", code="expired"
                )
            elif await check() and valid():
                if self.clock() < due:
                    if (
                        row["status"] == "queued"
                        and self.clock() >= datetime.fromisoformat(job["start"])
                        and await self.ledger.start_typing(op, due)
                    ):
                        presence = Delivery(
                            **target["conversation"],
                            kind="typing",
                            operation=job["operation"],
                            active=True,
                        )
                        self.typing[op] = (access, presence)
                        with suppress(Exception):
                            await self.link.sync.request(access, presence, valid=valid)
                    return queued_message(op)
                outcome = await self.agent._tools.execute_outcome(
                    name,
                    params,
                    destination=target,
                    valid=valid,
                    operation=job["operation"],
                    dispatch=dispatch,
                )
        except Exception:
            if submitted:
                outcome = ToolOutcome.uncertain()
        finally:
            if self.clock() >= due or row["status"] != "queued" or self.clock() >= expires:
                await self.pause(op)
        if outcome.status == "uncertain":
            outcome = ToolOutcome("uncertain", UNCERTAIN)
        await self.finish(row, job, approval, outcome, submitted=submitted)
        return outcome

    async def finish(self, row, job, approval, outcome, **flags):
        seq = await self.ledger.finish_delivery(
            row, outcome, task_id=job["review"]["origin"]["reference"].get("task_id"), **flags
        )
        if seq is False:
            return
        notify = outcome.is_error or bool(flags.get("reconcile"))
        review = job["review"]
        scope = self.agent.review_scope(review)
        if review.get("scope") and not scope:
            return
        with use_scope(scope):
            if approval:
                await self.agent._delivery_result(approval, outcome, seq, notify=notify)
            elif job["paced"] or flags.get("reconcile"):
                await self.agent._send_write_result(
                    review, outcome.message, quiet_whatsapp=not notify
                )

    async def reconcile(self):
        after = 0
        access = self.link.access
        while item := await self.ledger.next_delivery(uncertain_after=after):
            row, binding = item
            after = row["id"]
            if (
                not binding
                or binding["approval_id"] != row["approval_id"]
                or not row["dispatched_at"]
            ):
                continue
            job = binding["delivery"]
            target = job["review"]["whatsapp_send"]
            chat = Conversation.model_validate(target["conversation"])
            if (
                not self.link.identity
                or self.link.identity.link_id != target["link"]
                or not access.allows(chat, access.generation, access.permission)
            ):
                continue
            request = Delivery(
                **target["conversation"], kind="reconcile", operation=job["operation"]
            )
            try:
                if not await self.link.sync.authorized():
                    return
                result = await self.link.sync.request(access, request)
            except Exception:
                continue
            if (
                isinstance(result, Receipt)
                and result.operation == result.message_id == request.operation
                and result.outcome in ("accepted", "delivered", "read")
            ):
                if target["first"]:
                    async with self.link.store.pool.acquire() as conn, conn.transaction():
                        await self.link.sync.fence(conn, access)
                        await self.link.store.establish(conn, target["link"], chat.chat)
                approval = await self.ledger.get(row["approval_id"]) if row["approval_id"] else None
                await self.finish(row, job, approval, confirmation(result.outcome), reconcile=True)
