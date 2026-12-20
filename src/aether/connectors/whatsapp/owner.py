"""Private owner traffic. Only a successfully delivered and sealed prompt can decide a review."""

import base64
import re
import secrets
from datetime import UTC, datetime

from ...authz.approvals import APPROVED, DENIED, PENDING
from ...memory import storage
from ...origin import WhatsAppOrigin
from ...outbound import is_deliverable
from ...tools.model import digest
from ...whatsapp_identity import number
from ..attachments import MAX_ATTACHMENT_BYTES
from ..base import TASK_VERDICTS, InboundMessage, MessagingConnector
from .protocol import OwnerFile, OwnerReply, Receipt
from .store import message_identity

STALE = "That request was already handled, changed or expired. Check the panel."
PANEL = "Please review the full request and decide in the panel."
INSTRUCTIONS = "Reply to this message with Approve or Deny. Reply with Details to read it again."


class OwnerChat(MessagingConnector):
    def wire(self, approvals, on_decision, on_inbound, on_task_decision):
        self._approvals = approvals
        self._on_decision = on_decision
        self._on_inbound = on_inbound
        self._on_task_decision = on_task_decision

    @property
    def identity(self):
        lease, access = self._lease, self.access
        if not (
            self.enabled
            and self.config.messaging.whatsapp.enabled
            and self._can_sync
            and self._bridge
            and lease
            and lease.link_id
            and access
            and access.active
            and self.sync
            and not self.failed.is_set()
        ):
            return None
        b = lease.binding
        if not (
            b.confirmed
            and number(b.account)
            and number(b.owner)
            and b.mode == self.config.messaging.whatsapp.mode
            and access.generation == lease.generation
            and access.permission == b.permission
            and b.account == access.scope.account
            and b.owner == access.scope.owner
        ):
            return None
        return WhatsAppOrigin(
            b.account, b.owner, b.destination, lease.link_id, lease.generation, b.permission
        )

    @property
    def chat_ready(self):
        return self.identity is not None

    @property
    def approval_destination(self):
        identity = self.identity
        return identity.destination if identity else None

    async def receive_owner(self, msg):
        identity = self.identity
        if not identity or (msg.account, msg.author, msg.chat) != (
            identity.account,
            identity.owner,
            identity.chat,
        ):
            return
        quoted = ""
        if msg.reply_id:
            if msg.reply_author != identity.account:
                return
            if msg.body.strip().lower() in {*TASK_VERDICTS, "deny", "details"}:
                await self._respond(identity, msg)
                return
            quoted = self.sync.previous_reply(msg.reply_id)
        text = msg.body
        if identity.owner == identity.account:
            if re.match(r"^/a(?:\s|$)", text):
                text = text[len("/a") :].strip()
            elif not quoted or text.startswith("/"):
                return
            if not text:
                await self._send(identity, "Write /a followed by your request.", msg.message_id)
                return
        if not text.strip() or re.match(
            r"^(?:/a\s+)?(?:/?(?:approved?|deny|details|revise|discard)\b|(?:yes|no)[.!?]?$)",
            text.strip(),
            re.I,
        ):
            return
        ref = self.store.cipher.blind_token(
            "whatsapp.owner",
            message_identity(
                identity.account, identity.chat, identity.owner, str(identity.link_id)
            ),
        ).hex()
        await self._emit_inbound(
            InboundMessage(
                self.name,
                "owner",
                text,
                ref,
                message_id=msg.message_id,
                whatsapp=identity,
                reply_to_id=msg.reply_id or "",
                reply_to_text=quoted,
            )
        )

    async def send_to_user(self, text, *, attachment=None, reply_to=None):
        return await self._send(self.identity, text, reply_to, attachment)

    async def _send(self, identity, text, reply_to=None, attachment=None):
        if (
            not identity
            or identity != self.identity
            or not is_deliverable(text)
            or len(text) > 32000
        ):
            return None
        access = self.access
        operation = "3EB0" + secrets.token_hex(9).upper()
        reply = OwnerReply(
            operation=operation,
            text=text,
            reply_id=reply_to or None,
            filename=(attachment.filename or "file") if attachment else "",
            media_type=(attachment.media_type or "application/octet-stream") if attachment else "",
        )
        if attachment:
            size = len(attachment.data)
            if not 0 < size <= MAX_ATTACHMENT_BYTES:
                return None
            async with self.sync.transfer:
                for offset in range(0, size, 262144):
                    result = await self.sync.request(
                        access,
                        OwnerFile(
                            operation=operation,
                            size=size,
                            offset=offset,
                            chunk=base64.b64encode(
                                attachment.data[offset : offset + 262144]
                            ).decode(),
                        ),
                    )
                    if (
                        not isinstance(result, Receipt)
                        or result.operation != operation
                        or result.outcome != "accepted"
                    ):
                        return None
                return await self._submit(identity, access, reply)
        return await self._submit(identity, access, reply)

    async def _submit(self, identity, access, reply):
        key = message_identity(identity.account, identity.chat, identity.account, reply.operation)
        async with self.store.pool.acquire() as conn, conn.transaction():
            await self.sync.fence(conn, access)
            await storage.forget_message(
                conn, self.store.cipher, self.store.cipher.dedup_mac(b"dedup:" + key.encode())
            )
        if identity != self.identity:
            return None
        result = await self.sync.request(access, reply)
        if (
            isinstance(result, Receipt)
            and result.operation == result.message_id == reply.operation
            and result.outcome in ("accepted", "delivered")
        ):
            return result.message_id
        return None

    async def _bind(self, identity, ref, item, value, *, task=False):
        if not ref or identity != self.identity:
            return
        access = self.access
        record = {
            "namespace": "prompt",
            "ref": ref,
            "link_id": identity.link_id,
            "value": {"destination": identity.destination, "item": item, "task": task, **value},
        }
        async with self.store.pool.acquire() as conn, conn.transaction():
            pending = await storage.pending_whatsapp_item(conn, item, task)
            if pending and (not task or pending.isoformat() == value["revision"]):
                await self.sync.fence(conn, access)
                await storage.bind_whatsapp_prompt(
                    conn, self.store.cipher, record, None if task else item, item if task else None
                )

    def _review(self, approval, identity):
        if (
            not approval
            or approval.status != PENDING
            or approval.expires_at <= datetime.now(UTC)
            or not approval.review
            or approval.review.get("approval_chats", {}).get(self.name) != identity.destination
        ):
            return None
        return {"digest": digest(approval.review), "expiry": approval.expires_at.isoformat()}

    async def present_approval(self, approval_id, text, *, attachment=None):
        identity = self.identity
        if not identity or not self._approvals or not is_deliverable(text):
            return
        approval = await self._approvals.get(approval_id)
        value = self._review(approval, identity)
        if not value:
            return
        full = approval.preview
        if (
            not full
            or len(full) > 30000
            or re.search(r"[\x00-\x08\x0b-\x1f\u202a-\u202e\u2066-\u2069]", full)
        ):
            await self._send(identity, PANEL)
            return
        review = "\n".join("> " + line for line in full.split("\n"))
        prompt = f"Review this request\n\n{review}\n\n{INSTRUCTIONS}"
        if len(prompt) > 32000:
            await self._send(identity, PANEL)
            return
        ref = await self._send(identity, prompt, attachment=attachment)
        await self._bind(identity, ref, approval_id, value)

    async def present_result(self, task_id, text, options=(), *, attachment=None):
        identity = self.identity
        if not identity or not is_deliverable(text):
            return
        choices = [v for v in TASK_VERDICTS if v in options]
        if choices:
            revision = await storage.pending_whatsapp_item(self.store.pool, task_id, True)
            if not revision:
                return
            text += "\n\nReply to this result with " + ", ".join(v.title() for v in choices) + "."
        ref = await self._send(identity, text, attachment=attachment)
        if choices:
            await self._bind(
                identity,
                ref,
                task_id,
                {"choices": choices, "revision": revision.isoformat()},
                task=True,
            )

    async def _respond(self, identity, msg):
        word = msg.body.strip().lower()
        if word not in {*TASK_VERDICTS, "deny", "details"}:
            return
        key = {"namespace": "prompt", "ref": msg.reply_id}
        access = self.access

        async def lookup(conn):
            return await self.store._read(conn, identity.link_id, "whatsapp_prompts", key)

        binding = await lookup(self.store.pool)
        note = STALE
        if binding and binding["destination"] == identity.destination and self.identity == identity:
            item = binding["item"]
            if binding["task"]:
                if word in binding["choices"]:
                    token = storage.whatsapp_token(
                        self.store.cipher, "whatsapp_prompts", identity.link_id, key
                    )
                    async with self.store.pool.acquire() as conn, conn.transaction():
                        pending = await storage.pending_whatsapp_item(conn, item, True)
                        await self.sync.fence(conn, access)
                        taken = (
                            pending
                            and binding["revision"] == pending.isoformat()
                            and await storage.take_whatsapp_task(conn, item, token)
                        )
                    if taken and self.identity == identity:
                        note = await self._decide_task(item, word)
            elif word in ("approve", "deny", "details"):

                async def validate(conn, approval):
                    await self.sync.fence(conn, access)
                    return (
                        await lookup(conn) == binding
                        and self.identity == identity
                        and self._review(approval, identity)
                        == {"digest": binding["digest"], "expiry": binding["expiry"]}
                    )

                if word == "details":
                    approval = await self._approvals.get(item)
                    async with self.store.pool.acquire() as conn, conn.transaction():
                        if await validate(conn, approval):
                            note = approval.preview + "\n\nReply to the original request to decide."
                elif await self._decide(
                    item, APPROVED if word == "approve" else DENIED, validate=validate
                ):
                    return
        if note:
            await self._send(identity, note, msg.message_id)
