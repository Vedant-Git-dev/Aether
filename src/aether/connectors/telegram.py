"""Telegram surface: Render webhooks or local long polling, DMs in, replies
and one-tap approval buttons out.

Only private chats are processed — a personal agent, not a group bot.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import os
import secrets
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters, Update
from telegram.error import Conflict, NetworkError
from telegram.ext import Application, CallbackQueryHandler, MessageHandler, filters

from ..authz.approvals import APPROVED, DENIED
from ..origin import chat_origin
from ..outbound import is_deliverable
from ..scope import plain_delivery, require_access
from .attachments import (
    MAX_ATTACHMENT_BYTES,
    MAX_CONTACT_BYTES,
    actual_size_exceeds_cap,
    reported_size_exceeds_cap,
)
from .base import (
    TASK_VERDICT_LABELS,
    TASK_VERDICTS,
    ApprovalDecider,
    Attachment,
    DecisionCallback,
    FullAskRenderer,
    InboundHandler,
    InboundMessage,
    MessagingConnector,
    TaskDecisionCallback,
    classify_attachment,
    split_message,
)

log = logging.getLogger("aether.connectors.telegram")

_CALLBACK_PREFIX = "aether:"
WEBHOOK_PATH = "/telegram/updates"
# A send opens a fresh TLS connection whenever the pooled one has gone stale
# (httpx keep-alive is ~5s) — on a throttled network that connect fails now
# and then, so sends get a few bounded tries before giving up on this
# surface; the fanout then logs and carries on to the others.
SEND_ATTEMPTS = 3
SEND_BACKOFF_SECONDS = 2.0
# Telegram caps photos at 10 MB and documents at 50 MB — a bigger image
# falls back to a document rather than failing the send, and a bigger
# document is refused honestly instead of bouncing off the API
PHOTO_CAP_BYTES = 10 * 1024 * 1024
DOCUMENT_CAP_BYTES = 50 * 1024 * 1024
# Telegram caps captions at 1024 characters — a text that doesn't fit
# rides as its own message after the file, so no word is silently cut
CAPTION_CAP_CHARS = 1000
# Telegram caps one message at 4096 characters — the full text of an ask
# can outgrow that, so the read button sends it in whole lines rather
# than letting the platform cut it
MESSAGE_CAP_CHARS = 4000


class _RejectedUpload(Exception):
    """Report a local owner upload limit without retaining the rejected bytes."""


class TelegramConnector(MessagingConnector):
    name = "telegram"

    def __init__(
        self,
        *,
        token: str,
        enabled: bool = True,
        approvals: ApprovalDecider | None = None,
        on_decision: DecisionCallback | None = None,
        on_inbound: InboundHandler | None = None,
        on_task_decision: TaskDecisionCallback | None = None,
        render_full: FullAskRenderer | None = None,
        owner_id: int | None = None,
        app_factory: Any = None,
    ) -> None:
        super().__init__(
            enabled=enabled,
            approvals=approvals,
            on_decision=on_decision,
            on_inbound=on_inbound,
            on_task_decision=on_task_decision,
            render_full=render_full,
        )
        self._token = token
        url = os.getenv("RENDER_EXTERNAL_URL", "").rstrip("/")
        host = urlsplit(url).hostname or ""
        self._webhook = (
            url + WEBHOOK_PATH
            if url == f"https://{host}" and host.endswith(".onrender.com")
            else ""
        )
        self._secret = hmac.digest(token.encode(), b"aether:telegram:webhook", "sha256").hex()
        self._bot_id = (
            token.partition(":")[0]
            if ":" in token
            else hmac.digest(token.encode(), b"aether:telegram:card", "sha256").hex()
        )
        self._owner_id = owner_id
        self._cards: dict[str, set[str]] = {}
        self._app_factory = app_factory or self._default_app_factory
        self._app: Any = None
        self._chat_ref: str | None = None
        self._reply_message_id: int | None = None
        # a button tap arms exactly one quoted send — the outcome replying to
        # the card it answers. Prompt replies and proactive alerts never use
        # it; the loop passes an explicit target when one is warranted.
        self._quote_next = False
        self._send_backoff = SEND_BACKOFF_SECONDS

    @staticmethod
    def _default_app_factory(token: str) -> Any:
        return Application.builder().token(token).build()

    # -- lifecycle ------------------------------------------------------------

    async def start(self) -> None:
        if not self._enabled or not self._token:
            log.info(
                "telegram connector not started (enabled=%s, token set=%s)",
                self._enabled,
                bool(self._token),
            )
            return
        app = self._app_factory(self._token)
        # commands ride the private-chat filter too: the loop owns the
        # deterministic vocabulary (/verify) and anything it doesn't handle
        # flows to the model like any other message — dropping /commands
        # here only made Aether look deaf
        app.add_handler(MessageHandler(filters.ChatType.PRIVATE, self._on_message))
        app.add_handler(CallbackQueryHandler(self._on_button))
        app.add_error_handler(self._on_error)
        await app.initialize()
        await app.start()
        if self._webhook:
            await app.bot.set_webhook(
                url=self._webhook,
                secret_token=self._secret,
                allowed_updates=["message", "callback_query"],
            )
        elif app.updater is not None:
            await app.updater.start_polling()
        self._app = app
        self.handoff_session = secrets.token_hex(16)
        log.info("telegram connector started")

    def accepts_webhook(self, secret: str) -> bool:
        return bool(
            self._webhook
            and self._app
            and hmac.compare_digest(secret.encode(), self._secret.encode())
        )

    async def receive_webhook(self, payload: dict) -> None:
        app = self._app
        await app.update_queue.put(Update.de_json(payload, app.bot))

    async def stop(self) -> None:
        self.handoff_session = ""
        self._cards.clear()
        self._chat_ref = None
        app, self._app = self._app, None
        if app is None:
            return
        if not self._webhook and app.updater is not None:
            await app.updater.stop()
        await app.stop()
        await app.shutdown()

    # -- inbound ------------------------------------------------------------------

    async def _on_message(self, update: Update, context: Any) -> None:
        message = update.effective_message
        user = update.effective_user
        if message is None or user is None:
            return
        chat_ref = str(message.chat_id)
        message_id = getattr(message, "message_id", None)
        if not self._owner_id or not user.id or chat_ref != str(user.id) or not message_id:
            return
        origin = chat_origin(self.name, user.id, chat_ref, str(message_id), self._owner_id)
        rejected = ""
        try:
            attachments = await self._collect_attachments(message) if origin else []
        except _RejectedUpload as exc:
            rejected = str(exc)
            attachments = []
        # the user's words live in the caption when the message carries a file
        text = message.text or getattr(message, "caption", None) or ""
        unavailable = rejected or (
            "file" if origin and not attachments and self._replied_file_name(message) else ""
        )
        deferred = not origin and self._replied_file_name(message) is not None
        if not text and not attachments and not unavailable and not deferred:
            return
        handle = f"@{user.username}" if user.username else f"id:{user.id}"
        if origin:
            self._chat_ref = chat_ref
        log.info(
            "telegram inbound: chat=%s message=%s attachments=%d",
            chat_ref,
            message_id,
            len(attachments),
        )
        reply_to = getattr(message, "reply_to_message", None) if origin and not rejected else None
        reply_to_text = ""
        reply_id = str(getattr(getattr(message, "reply_to_message", None), "message_id", "") or "")
        reply_sender = "unknown"
        reply_file = None
        selected = getattr(getattr(message, "quote", None), "text", "") or ""
        if (
            origin
            and not rejected
            and (
                getattr(message, "external_reply", None)
                or (
                    reply_to is not None and str(getattr(reply_to, "chat_id", chat_ref)) != chat_ref
                )
            )
        ):
            unavailable = "message"
        elif reply_to is not None:
            reply_id = str(getattr(reply_to, "message_id", None) or "")
            sender = getattr(getattr(reply_to, "from_user", None), "id", None)
            if sender == self._owner_id:
                reply_sender = "owner"
            elif sender and str(sender) == self._bot_id:
                reply_sender = "Aether"
            reply_to_text = (
                selected
                or getattr(reply_to, "text", None)
                or getattr(reply_to, "caption", None)
                or ""
            )
            name = self._replied_file_name(reply_to)
            if name is not None:
                # A failed quote can still resolve to an authorized saved copy.
                files = await self._collect_attachments(reply_to, MAX_ATTACHMENT_BYTES)
                if files and files[0].data:
                    reply_file = files[0]
                else:
                    unavailable = "file"
                reply_to_text = (
                    f"{reply_to_text} (a message that carried the file '{name}')".strip()
                )
            elif not reply_to_text.strip():
                unavailable = "message"
        elif origin and selected:
            reply_to_text = selected
        await self._emit_inbound(
            InboundMessage(
                surface="telegram",
                actor_id=user.id,
                handle=handle,
                text=text,
                chat_ref=chat_ref,
                reply_to_id=reply_id,
                reply_sender=reply_sender,
                reply_file=reply_file,
                unavailable=unavailable,
                reply_to_text=reply_to_text,
                attachments=tuple(attachments),
                load_files=(lambda: self._collect_attachments(message, MAX_CONTACT_BYTES))
                if deferred
                else None,
                message_id=str(message_id),
                sent_at=getattr(message, "date", None),
                forwarded=bool(getattr(message, "forward_origin", None)),
            )
        )

    @staticmethod
    def _replied_file_name(message: Any) -> str | None:
        """The name of the file the replied-to message carried, from the
        platform's own fields — photos and voice notes have none, so
        they fall back to the same names the shared event uses."""
        document = getattr(message, "document", None)
        if document is not None:
            return getattr(document, "file_name", None) or "file"
        if getattr(message, "photo", None):
            return "photo.jpg"
        for field, fallback in (
            ("video", "video.mp4"),
            ("video_note", "video_note.mp4"),
            ("voice", "voice.ogg"),
            ("animation", "animation.mp4"),
            ("sticker", "sticker.webp"),
        ):
            if getattr(message, field, None) is not None:
                return fallback
        audio = getattr(message, "audio", None)
        if audio is not None:
            return getattr(audio, "file_name", None) or "audio.mp3"
        return None

    async def _collect_attachments(
        self, message: Any, limit: int | None = None
    ) -> list[Attachment]:
        """Photos and files the user sent, downloaded now — the connector is
        the one holding the platform credentials. A file that can't be
        downloaded (oversize, network) is logged and skipped; it must never
        take the surface down."""
        out: list[Attachment] = []
        photos = list(getattr(message, "photo", None) or [])
        if photos:  # sizes ascending — the last is the largest
            data = await self._download(photos[-1], limit)
            if data is not None:
                out.append(Attachment("image", "photo.jpg", "image/jpeg", data))
        animation = getattr(message, "animation", None)
        sticker = getattr(message, "sticker", None)
        if animation or sticker:
            item = animation or sticker
            data = await self._download(item, limit)
            if data:
                name = getattr(item, "file_name", None) or (
                    "animation.mp4" if animation else "sticker.webp"
                )
                mime = getattr(item, "mime_type", None) or (
                    "video/mp4" if animation else "image/webp"
                )
                out.append(Attachment(classify_attachment(name, mime), name, mime, data))
        document = None if animation else getattr(message, "document", None)
        if document is not None:
            name = getattr(document, "file_name", None) or "file"
            media = getattr(document, "mime_type", None) or ""
            data = await self._download(document, limit)
            if data is not None:
                out.append(Attachment(classify_attachment(name, media), name, media, data))
        # voice notes and video notes have their own fields — without these
        # they arrived as empty messages and were silently dropped
        voice = getattr(message, "voice", None)
        if voice is not None:
            data = await self._download(voice, limit)
            if data is not None:
                out.append(Attachment("audio", "voice.ogg", "audio/ogg", data))
        video_note = getattr(message, "video_note", None)
        if video_note is not None:
            data = await self._download(video_note, limit)
            if data is not None:
                out.append(Attachment("video", "video_note.mp4", "video/mp4", data))
        # a video sent as a video (not a note) and a music file ride their
        # own fields too — without these the bytes never arrived at all and
        # a captioned video was answered text-only, as if unsent
        video = getattr(message, "video", None)
        if video is not None:
            data = await self._download(video, limit)
            if data is not None:
                out.append(Attachment("video", "video.mp4", "video/mp4", data))
        audio = getattr(message, "audio", None)
        if audio is not None:
            name = getattr(audio, "file_name", None) or "audio.mp3"
            media = getattr(audio, "mime_type", None) or "audio/mpeg"
            data = await self._download(audio, limit)
            if data is not None:
                out.append(Attachment("audio", name, media, data))
        return out

    async def _download(self, telegram_file: Any, limit: int | None = None) -> bytes | None:
        owner_upload = limit is None
        if owner_upload:
            limit = MAX_ATTACHMENT_BYTES

        def oversize():
            log.warning("Telegram file over the size cap.")
            if owner_upload:
                raise _RejectedUpload("oversize")
            return None

        # the log lines below never carry the filename — a file the user
        # sent is sensitive data, and "which file was too big" is a count,
        # never a name
        if reported_size_exceeds_cap(getattr(telegram_file, "file_size", None), limit):
            return oversize()
        try:
            file = await telegram_file.get_file()
            # getFile's own file_size is Telegram's more authoritative word
            # on the file now that a file_path exists — still just a hint
            # (also Optional per the Bot API), never trusted on its own
            if reported_size_exceeds_cap(getattr(file, "file_size", None), limit):
                return oversize()
            data = bytes(await file.download_as_bytearray())
        except _RejectedUpload:
            raise
        except Exception:
            log.warning("Telegram file could not be downloaded.")
            return None
        # the one check that can't be lied to: whatever either size claimed,
        # a file that's actually too big is never kept in memory
        if actual_size_exceeds_cap(data, limit):
            return oversize()
        if not data and owner_upload:
            raise _RejectedUpload("empty")
        return data or None

    async def _remember_card(self, card: str, item_id: int, buttons: set[str], *, task=False):
        save = getattr(self._approvals, "bind_telegram_card", None)
        if not save:
            self._cards[card] = buttons
            return
        await save(
            item_id,
            {
                "owner": self._owner_id,
                "card": card,
                "buttons": sorted(buttons),
                "bot": self._bot_id,
            },
            task=task,
        )

    async def _bound_card(self, card: str, data: str) -> bool:
        if card in self._cards:
            return data in self._cards[card] and self._chat_ref == str(self._owner_id)
        lookup = getattr(self._approvals, "telegram_card", None)
        raw = data.rpartition(":")[2]
        if not lookup or not raw.isascii() or not raw.isdigit() or int(raw) >= 2**63:
            return False
        binding = await lookup(int(raw), task=data.startswith(_CALLBACK_PREFIX + "task:"))
        return bool(
            binding
            and binding.get("owner") == self._owner_id
            and binding.get("card") == card
            and binding.get("bot") == self._bot_id
            and data in binding.get("buttons", ())
        )

    async def _on_button(self, update: Update, context: Any) -> None:
        query = update.callback_query
        if query is None:
            return
        data = query.data or ""
        if not isinstance(data, str) or not data.startswith(_CALLBACK_PREFIX):
            return
        tapped = getattr(query, "message", None)
        chat = getattr(getattr(tapped, "chat", None), "id", None)
        actor = getattr(getattr(query, "from_user", None), "id", None)
        card = str(getattr(tapped, "message_id", None))
        if not (
            self._owner_id
            and actor == self._owner_id == chat
            and await self._bound_card(card, data)
        ):
            with contextlib.suppress(Exception):
                await query.answer(text="that request could not be found.")
            return
        self._chat_ref = str(chat)
        body = data[len(_CALLBACK_PREFIX) :]
        # a task verdict rides its own namespace — "task:<verb>:<task id>"
        # — so it can never collide with an approval's "<verb>:<approval id>"
        if body.startswith("task:"):
            verb, _, id_part = body[len("task:") :].partition(":")
            if verb not in TASK_VERDICTS or not id_part.isdigit():
                log.warning("odd telegram callback data: %r", data)
                with contextlib.suppress(Exception):
                    await query.answer()
                return
            if tapped is not None:
                # the verdict's carry-out answers the card it was tapped on
                self._reply_message_id = getattr(tapped, "message_id", None)
                self._quote_next = True
            self._cards.pop(card, None)
            note = await self._decide_task(int(id_part), verb)
            with contextlib.suppress(Exception):  # answered whatever happened
                await query.answer(text=note) if note else await query.answer()
            with contextlib.suppress(Exception):
                await query.edit_message_reply_markup(reply_markup=None)
            return
        action, _, id_part = body.partition(":")
        if not id_part.isdigit() or action not in ("approve", "deny", "read"):
            log.warning("odd telegram callback data: %r", data)
            with contextlib.suppress(Exception):
                await query.answer()
            return
        if action in ("approve", "deny") and tapped is not None:
            # the outcome replies to the card it answers, once
            self._reply_message_id = getattr(tapped, "message_id", None)
            self._quote_next = True
        if action == "read":
            # reading never decides — the question and its buttons stay on
            # the message, and the whole ask lands in the chat where the
            # tap happened, in as many messages as its length needs
            text = await self._read_full_text(int(id_part))
            note = None if text is not None else "that request could not be found."
            with contextlib.suppress(Exception):
                await query.answer(text=note) if note else await query.answer()
            if text is not None:
                for part in split_message(text, MESSAGE_CAP_CHARS):
                    await self._send(part, None)  # the chunks carry no buttons of their own
            return
        self._cards.pop(card, None)
        decision = APPROVED if action == "approve" else DENIED

        async def acknowledge(note: str | None = None) -> None:
            with contextlib.suppress(Exception):
                await query.answer(text=note) if note else await query.answer()
            with contextlib.suppress(Exception):
                await query.edit_message_reply_markup(reply_markup=None)

        note = await self._decide_and_explain(int(id_part), decision, on_saved=acknowledge)
        if note:
            await acknowledge(note)

    async def _on_error(self, update: object, context: Any) -> None:
        """One clean line — without a registered handler PTB dumps the whole
        'No error handlers are registered' traceback per failed update."""
        error = getattr(context, "error", None)
        if isinstance(error, Conflict):
            # Telegram allows one getUpdates per bot token: a 409 means
            # another process is polling with the same token (a second
            # instance, or a leftover webhook). Saying so plainly beats a
            # stream of identical errors with no diagnosis attached.
            log.error(
                "telegram: another poller is using this bot token — Telegram "
                "allows one getUpdates at a time, so this instance keeps "
                "losing the race; stop the other process and it recovers"
            )
            return
        log.error("telegram update failed: %s", error or "unknown error")

    # -- outbound --------------------------------------------------------------------

    async def show_typing(self) -> None:
        """Telegram's own "typing…" marker — the surface saying work is
        happening instead of silence. Cosmetic: nothing here may fail the
        turn, and no chat known yet is a no-op, not an error."""
        app = self._app
        if app is None or self._chat_ref is None:
            return
        with contextlib.suppress(Exception):
            await app.bot.send_chat_action(chat_id=int(self._chat_ref), action="typing")

    async def send_to_user(
        self,
        text: str,
        *,
        attachment: Attachment | None = None,
        reply_to: str | None = None,
    ) -> str | None:
        """Send, and answer with the platform message id — what links a
        later "why?" reply back to the trace of this send. A placeholder or
        blank is never sent, whatever a caller passed.

        `reply_to` is the platform message id this send quotes, or None for
        a plain message. The default is no quote: a prompt answer to the
        latest message must not look like a replay."""
        if not is_deliverable(text):
            return None
        ref = await self._send(text, reply_markup=None, attachment=attachment, reply_to=reply_to)
        if attachment and len(attachment.data) > DOCUMENT_CAP_BYTES:
            return None
        return ref

    @property
    def approval_destination(self):
        return [self._owner_id, self._chat_ref]

    async def present_approval(
        self, approval_id: int, text: str, *, attachment: Attachment | None = None
    ) -> None:
        """One plain-language question plus one-tap Approve/Deny — and, when
        the full-text renderer is wired, one more tap that shows everything
        the ask carries without deciding anything. The raw tool name never
        reaches the user — the decision record keeps it."""
        if not is_deliverable(text):
            return
        rows = [
            [
                InlineKeyboardButton(
                    "Approve", callback_data=f"{_CALLBACK_PREFIX}approve:{approval_id}"
                ),
                InlineKeyboardButton("Deny", callback_data=f"{_CALLBACK_PREFIX}deny:{approval_id}"),
            ]
        ]
        if self._render_full is not None:
            rows.append(
                [
                    InlineKeyboardButton(
                        "Read the full text",
                        callback_data=f"{_CALLBACK_PREFIX}read:{approval_id}",
                    )
                ]
            )
        card = await self._send(
            text, reply_markup=InlineKeyboardMarkup(rows), attachment=attachment
        )
        if card:
            await self._remember_card(
                card, approval_id, {b.callback_data for row in rows for b in row}
            )

    async def present_result(
        self,
        task_id: int,
        text: str,
        options: Sequence[str] = (),
        *,
        attachment: Attachment | None = None,
    ) -> None:
        """A finished background task's result plus the one-tap verdicts
        that apply to it. An odd verdict name never reaches the buttons —
        the fixed vocabulary stays fixed."""
        if not is_deliverable(text):
            return
        buttons = [
            InlineKeyboardButton(
                TASK_VERDICT_LABELS[verb], callback_data=f"{_CALLBACK_PREFIX}task:{verb}:{task_id}"
            )
            for verb in TASK_VERDICTS
            if verb in options
        ]
        keyboard = InlineKeyboardMarkup([buttons]) if buttons else None
        card = await self._send(text, reply_markup=keyboard, attachment=attachment)
        if card and buttons:
            await self._remember_card(card, task_id, {b.callback_data for b in buttons}, task=True)

    async def _send(
        self,
        text: str,
        reply_markup: Any,
        attachment: Attachment | None = None,
        reply_to: str | None = None,
    ) -> str | None:
        if not is_deliverable(text):
            # the last gate before the wire: a blank or a bare placeholder
            # never leaves, whatever a caller passed
            return None
        app = self._app
        if app is None or self._chat_ref is None:
            log.info("telegram: nowhere to send yet (started=%s)", app is not None)
            return None
        # a quote only when a caller asked for one (an earlier or delayed
        # question), or for the one outcome that answers a tapped card. The
        # tapped target is consumed once, so the next prompt reply is plain.
        use_tap = (
            not plain_delivery()
            and reply_to is None
            and self._quote_next
            and self._reply_message_id is not None
        )
        target = reply_to if reply_to is not None else (self._reply_message_id if use_tap else None)
        for attempt in range(1, SEND_ATTEMPTS + 1):
            await require_access()
            try:
                kwargs: dict[str, Any] = {}
                if plain_delivery():
                    kwargs["disable_web_page_preview"] = True
                    kwargs["disable_notification"] = True
                if target is not None:
                    # the target can be gone (deleted, or a send long after
                    # the last inbound) — then Telegram sends without the
                    # quote rather than failing the reply
                    kwargs["reply_parameters"] = ReplyParameters(
                        message_id=int(target),
                        allow_sending_without_reply=True,
                    )
                if attachment is None:
                    sent = await app.bot.send_message(
                        chat_id=int(self._chat_ref), text=text, reply_markup=reply_markup, **kwargs
                    )
                else:
                    sent = await self._send_file(app, text, reply_markup, attachment, kwargs)
                if use_tap:
                    self._quote_next = False
                    self._reply_message_id = None
                # getattr so test fakes without a message_id still send fine
                return str(getattr(sent, "message_id", "") or "") or None
            except NetworkError:
                if plain_delivery() or attempt == SEND_ATTEMPTS:
                    raise
                log.warning(
                    "telegram send failed (attempt %d/%d) — retrying", attempt, SEND_ATTEMPTS
                )
                await asyncio.sleep(self._send_backoff * attempt)

    async def _send_file(
        self, app: Any, text: str, reply_markup: Any, attachment: Attachment, kwargs: dict[str, Any]
    ) -> Any:
        """One file out through Telegram. Small images ride as photos,
        everything else as documents — both keep the buttons, and the
        filename is passed so the stored name survives the trip. A file
        Telegram cannot take at all is refused honestly: the words still
        land, with a plain note in place of the file. A text too long
        for a caption follows as its own message instead of being cut."""
        chat_id = int(self._chat_ref)
        size = len(attachment.data)
        if size > DOCUMENT_CAP_BYTES:
            log.info("telegram: attachment over the document cap (%d bytes) — not sent", size)
            return await app.bot.send_message(
                chat_id=chat_id,
                text=f"{text}\n\n(the file is too big for Telegram and was not sent)",
                reply_markup=reply_markup,
                **kwargs,
            )
        caption = text if len(text) <= CAPTION_CAP_CHARS else None
        if attachment.kind == "image" and size <= PHOTO_CAP_BYTES:
            sent = await app.bot.send_photo(
                chat_id=chat_id,
                photo=attachment.data,
                caption=caption,
                reply_markup=reply_markup if caption is not None else None,
                **kwargs,
            )
        else:
            sent = await app.bot.send_document(
                chat_id=chat_id,
                document=attachment.data,
                filename=attachment.filename or "file",
                caption=caption,
                reply_markup=reply_markup if caption is not None else None,
                **kwargs,
            )
        if caption is None and text:
            # the words didn't fit the caption — they follow as their own
            # message, carrying the buttons so the one-tap path stays
            note = await app.bot.send_message(
                chat_id=chat_id, text=text, reply_markup=reply_markup, **kwargs
            )
            if reply_markup is not None:
                return note
        return sent
