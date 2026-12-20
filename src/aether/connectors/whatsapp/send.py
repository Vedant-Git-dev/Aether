"""One verified conversation and one indivisible WhatsApp message per authorized write."""

import base64
import hashlib
import json
import re
from contextlib import nullcontext, suppress

from ...media.store import sniff_media_type
from ...memory import storage
from ...origin import OriginKind, current_origin
from ...tools.model import FieldError, digest
from ...tools.result import ToolOutcome
from ...whatsapp_identity import contact, number, phone
from ..attachments import MAX_ATTACHMENT_BYTES
from .access import group_key, group_label, verified
from .protocol import (
    Conversation,
    Directory,
    DiscardFile,
    Lookup,
    ProtocolError,
    Receipt,
    Send,
    SendFile,
)
from .store import StaleSession, message_identity
from .transport import PipeTransport

UNAVAILABLE = "Check the WhatsApp connection and the selected conversation."
FILE = "Check access to the file or upload it again and request a new review."
UNSAFE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]")


def supplied_numbers(messages):
    return sorted(
        {
            match.group()
            for m in messages
            if not m.attachments and m.message_id and not m.forwarded
            for match in re.finditer(r"(?<![\w+])\+[1-9][0-9]{6,14}(?!\w)", m.text)
        }
    )


def send_inputs(target):
    return digest(
        [
            target["address"],
            target["fields"].get("body", ""),
            target.get("quote"),
            target.get("file"),
        ]
    )


def operation_account(target):
    return digest(
        [
            target["link"],
            target["conversation"],
            target["aliases"],
        ]
    )


def confirmation(state):
    return ToolOutcome(
        "ok",
        {
            "accepted": "WhatsApp accepted the message.",
            "delivered": "WhatsApp confirmed delivery of the message.",
            "read": "WhatsApp marked the message as read.",
        }[state],
        receipt={state: True},
    )


class WhatsAppSend:
    def __init__(self, link, entities):
        self.link = link
        self.entities = entities

    async def connected(self):
        return self.link.chat_ready and not isinstance(self.link._bridge, PipeTransport)

    async def recipient(self, value, access):
        account = access.scope.account
        tel = phone(value)
        if tel:
            return tel, ""
        matches = set()
        for group in self.link.directory.groups:
            label = group_label(account, group)
            if value.casefold() in (
                group.name.casefold(),
                label.casefold(),
                group_key(account, group.jid),
            ):
                matches.add((group.jid, label))
        offset = 0
        while people := await self.entities.list_people(100, offset):
            for person in people:
                if person.display_name.casefold() == value.casefold():
                    for platform, handle in person.handles:
                        if platform == "whatsapp" and (address := contact(handle)):
                            matches.add((address, person.display_name))
            if len(people) < 100:
                break
            offset += len(people)
        if len(matches) != 1:
            raise FieldError(
                "recipient",
                "Choose one person by full international number or use the group's distinguishing label.",
            )
        return matches.pop()

    async def resolve(self, args, access, *, reviewing=False):
        link = self.link
        identity = link.identity
        if not identity or not await self.connected() or not await link.sync.authorized():
            raise FieldError("recipient", UNAVAILABLE)
        link.sync.check(access)
        value = args["recipient"].strip()
        text = args.get("text", "")
        if not value or UNSAFE.search(value) or "\n" in value or "://" in value:
            raise FieldError("recipient", "Choose one person or group.")
        if (not text.strip() and "media_id" not in args) or UNSAFE.search(text):
            raise FieldError("text", "Provide a readable message or a stored file.")
        if "media_id" in args and len(text.encode("utf-16-le")) > 2048:
            raise FieldError("text", "Shorten the caption to fit one file message.")
        address, label = await self.recipient(value, access)
        group = address.endswith("@g.us")
        tel = phone(address)
        jid = tel[1:] + "@s.whatsapp.net" if tel else address
        chat = Conversation(
            account=identity.account, chat=jid, chat_type="group" if group else "direct"
        )
        if jid == identity.owner or not access.allows(
            chat, identity.generation, identity.permission
        ):
            raise FieldError("recipient", UNAVAILABLE)
        first = not group and not await link.store.established(identity.link_id, jid)
        if first:
            if access.scope.mode != "dedicated" or not phone(value):
                raise FieldError(
                    "recipient",
                    "Choose an existing conversation or request a first message by international number from a dedicated account.",
                )
            origin = current_origin()
            if not reviewing and (
                origin.kind != OriginKind.OWNER_MESSAGE
                or tel not in origin.reference.get("supplied_numbers", ())
            ):
                raise FieldError(
                    "recipient", "Provide the full international number in a new owner message."
                )
        directory = await link.sync.request(
            access,
            Lookup(
                account=identity.account,
                numbers=[tel] if tel else [],
                handles=[] if group or tel else [jid],
                groups=group,
            ),
        )
        if not isinstance(directory, Directory) or directory.account != identity.account:
            raise ProtocolError
        aliases = []
        if group:
            if sum(g.name.casefold() == value.casefold() for g in directory.groups) > 1:
                raise FieldError("recipient", "Choose the group by its distinguishing label.")
            if [group_label(identity.account, g) for g in directory.groups if g.jid == jid] != [
                label
            ]:
                raise FieldError("recipient", "Check that the account still belongs to this group.")
        else:
            if tel:
                if jid not in verified(directory):
                    raise FieldError("recipient", "WhatsApp could not verify this number.")
                aliases = sorted(directory.aliases[tel])
            elif jid not in directory.handles or jid not in link.directory.handles:
                raise FieldError("recipient", UNAVAILABLE)
            label = f"{label} {tel or '· ' + group_key(identity.account, jid)[-6:]}".strip()
        fields = {
            "sending_account": number(identity.account),
            "group" if group else "recipient": label,
        }
        if first:
            fields["conversation"] = "First message"
        link.sync.check(access, chat)
        target = {
            "link": identity.link_id,
            "address": group_key(identity.account, jid) if group else tel or jid,
            "conversation": chat.model_dump(),
            "aliases": aliases,
            "first": first,
            "revision": link._lease.binding.mapping_revision,
            "scope": digest(access.scope.model_dump()),
            "fields": fields,
        }
        async with link.sync.pool.acquire() as conn, conn.transaction():
            await link.sync.fence(conn, access)
            context = await link.store.context(conn, identity.link_id, jid)
            target["context"] = context or await link.store.context(
                conn, identity.link_id, jid, advance=0
            )
        if event_id := args.get("reply_to"):
            row = await storage.whatsapp_message(link.store.pool, event_id=event_id)
            extra = link.sync.metadata(row)["extra"] if row else {}
            if extra.get("conversation") != chat.model_dump() or not link.sync.visible(extra):
                raise FieldError("reply_to", "Choose a message in this conversation.")
            event = link.sync.event(row)
            target["quote"] = {
                "reply_id": json.loads(extra["identity"])[-1],
                "participant": extra["author"],
                "version": extra["edited_at"],
            }
            fields["reply_to"] = (
                event.payload["author"] + " — " + (event.payload.get("text") or "Attachment")
            )
        if text:
            fields["body"] = text
        link.sync.check(access, chat)
        return target

    async def attachment(self, media_id, target):
        sync = self.link.sync
        sources = await storage.whatsapp_file_sources(sync.pool, media_id)
        if len(sources) > 1:
            raise FieldError(
                "media_id", "This file has several sources. Upload it again to share it."
            )
        source = sources[0]["event_id"] if sources else None
        record = await sync.media.get(media_id, event_id=source, max_bytes=MAX_ATTACHMENT_BYTES)
        if (
            not record
            or not 0 < record.size <= MAX_ATTACHMENT_BYTES
            or record.size != len(record.data)
            or sniff_media_type(record.data) != record.media_type
            or not record.filename.strip()
            or len(record.filename) > 255
            or re.search(r"[/\\\n]", record.filename)
            or UNSAFE.search(record.filename)
        ):
            raise FieldError("media_id", FILE)
        target["file"] = {
            "digest": hashlib.sha256(record.data).hexdigest(),
            "source": source,
            "filename": record.filename,
            "media_id": media_id,
        }
        target["fields"].update(
            filename=record.filename, file_type=record.media_type, size=f"{record.size} bytes"
        )
        return record

    async def prepare(self, ready, *, reviewing=False):
        access = self.link.access
        try:
            target = await self.resolve(ready.arguments, access, reviewing=reviewing)
            if "media_id" in ready.arguments:
                async with self.link.sync.transfer:
                    await self.attachment(ready.arguments["media_id"], target)
            self.link.sync.check(access)
            ready.destination.update(target)
        except FieldError:
            raise
        except (ProtocolError, StaleSession, OSError, TimeoutError, ValueError):
            raise FieldError("recipient", UNAVAILABLE) from None

    async def __call__(self, args, *, target, valid, op, dispatch):
        link = self.link
        sync = link.sync
        access = link.access
        staged = submitted = False
        try:
            async with sync.transfer if "media_id" in args else nullcontext():
                current = await self.resolve(args, access, reviewing=True)
                file = None
                if "media_id" in args:
                    file = await self.attachment(args["media_id"], current)
                if "context" not in target:
                    current.pop("context")
                if current != target or not valid():
                    return ToolOutcome.refused(
                        "The message or permissions changed. Request a new review."
                    )
                dest = current["conversation"]
                quote = current.get("quote", {})
                request = Send(
                    **dest,
                    operation=op,
                    text=args.get("text", ""),
                    reply_id=quote.get("reply_id"),
                    participant=quote.get("participant"),
                    filename=file.filename if file else "",
                    media_type=file.media_type if file else "",
                    digest=current.get("file", {}).get("digest", ""),
                )
                if file:
                    for offset in range(0, file.size, 262144):
                        part = SendFile(
                            **dest,
                            operation=op,
                            offset=offset,
                            size=file.size,
                            chunk=base64.b64encode(file.data[offset : offset + 262144]).decode(),
                        )
                        staged = True
                        result = await sync.request(access, part, valid=valid)
                        if (
                            not isinstance(result, Receipt)
                            or result.operation != op
                            or result.outcome != "accepted"
                        ):
                            return ToolOutcome.refused(
                                "The file transfer stopped. Nothing was sent."
                            )
                    del file
                    latest = await self.resolve(args, access, reviewing=True)
                    await self.attachment(args["media_id"], latest)
                    if "context" not in target:
                        latest.pop("context")
                    if latest != current:
                        return ToolOutcome.refused(FILE)
                key = message_identity(dest["account"], dest["chat"], dest["account"], op)

                async def before():
                    nonlocal submitted
                    async with sync.pool.acquire() as conn, conn.transaction():
                        await sync.fence(conn, access)
                        if (
                            "context" in target
                            and await link.store.context(conn, target["link"], dest["chat"])
                            != target["context"]
                        ):
                            raise StaleSession
                        await storage.forget_message(
                            conn, sync.cipher, sync.cipher.dedup_mac(b"dedup:" + key.encode())
                        )
                        if not valid() or not await dispatch(conn):
                            raise StaleSession
                    submitted = True

                result = await sync.request(access, request, valid=valid, before=before)
                staged = False
                if isinstance(result, Receipt) and result.operation == op:
                    if result.outcome == "uploaded":
                        return ToolOutcome(
                            "partial",
                            "The file uploaded, but WhatsApp did not confirm the message. Check the conversation before trying again.",
                            receipt={"uploaded": True},
                        )
                    if result.outcome == "refused":
                        return ToolOutcome.refused("WhatsApp refused the message.")
                    if (
                        result.outcome in ("accepted", "delivered", "read")
                        and result.message_id == op
                    ):
                        if current["first"]:
                            async with sync.pool.acquire() as conn, conn.transaction():
                                await sync.fence(conn, access)
                                await link.store.establish(conn, current["link"], dest["chat"])
                        return confirmation(result.outcome)
        except (ProtocolError, StaleSession, ValueError, TimeoutError, OSError):
            if not submitted:
                return ToolOutcome.refused(
                    "Check the recipient and file, then request a new review."
                )
        finally:
            if staged:
                with suppress(ProtocolError, StaleSession, TimeoutError, OSError):
                    await sync.request(access, DiscardFile(operation=op))
        return ToolOutcome.uncertain()
