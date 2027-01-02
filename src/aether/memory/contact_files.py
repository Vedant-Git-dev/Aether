"""Resolve media against the original, still-readable contact message."""

from dataclasses import replace

from ..origin import OriginKind, current_origin
from ..scope import current_scope, require_access
from .access import revision
from .lexical import tokenize
from .uploads import file_words, media_excerpt


def _text(event):
    p = event.payload
    if event.source == "gmail":
        return f"{p.get('subject', '')}: {p.get('body') or p.get('snippet', '')}"
    return p.get("text", "")


def _files(event):
    p = event.payload
    if event.source == "whatsapp" and (p.get("media_id") or p.get("media_type")):
        return [p]
    return event.meta.get("files", ())


def _thread(event):
    p, m = event.payload, event.meta
    if event.source == "whatsapp":
        chat = m["conversation"]
        return event.source, chat["account"], chat["chat"], m["author"]
    if event.source == "gmail":
        return event.source, m.get("thread_id") or event.id, m.get("from_address")
    return event.source, p["chat_ref"], m.get("actor")


def _sender(event):
    p = event.payload
    if event.source == "whatsapp":
        return f"{p['author']} in {p['chat']}"
    return p.get("sender") or event.meta.get("from_address") or p["_sender"]["handle"]


def related(event, group):
    """Direct replies are evidence. Neighbors are only possible context."""
    if event.source == "gmail":
        return " ".join(
            "Same mail thread: " + _text(other)[:400] for other in group if other.id != event.id
        )[:1000]
    mid = event.meta.get("message_id")
    reply = event.meta.get("reply_id")
    linked = []
    for other in group:
        if other.id == event.id or not _text(other):
            continue
        if (
            mid
            and other.meta.get("reply_id") == mid
            or reply
            and other.meta.get("message_id") == reply
        ):
            linked.append("Direct reply context: " + _text(other)[:600])
    if linked:
        return " ".join(linked)[:1500]
    i = group.index(event)
    nearby = []
    for j in (i - 1, i + 1):
        if not 0 <= j < len(group):
            continue
        other = group[j]
        if (
            _files(other)
            or other.meta.get("reply_id")
            or not _text(other)
            or abs((event.occurred_at - other.occurred_at).total_seconds()) > 120
        ):
            continue
        # Do not assign a note between two files to either of them.
        k = j + (j - i)
        if (
            0 <= k < len(group)
            and _files(group[k])
            and abs((group[k].occurred_at - other.occurred_at).total_seconds()) <= 120
        ):
            continue
        nearby.append("Nearby, possibly unrelated: " + _text(other)[:500])
    return " ".join(nearby)


class ContactFiles:
    def __init__(self, events, media, surfaces, mail_account=None):
        self.mail_account = mail_account
        self.events = events
        self.media = media
        self.surfaces = surfaces

    async def _messages(self, event_id=None):
        if (
            not current_scope()
            or current_origin().kind != OriginKind.OWNER_MESSAGE
            or not hasattr(self.events, "contact_messages")
        ):
            return []
        await require_access()
        connectors = {c.name: c for c in self.surfaces.ready_connectors}
        wa = self.events.whatsapp
        version = wa.version if wa else None
        account = None
        events = []
        async for event in self.events.contact_messages(event_id):
            m = event.meta
            if event.source != "whatsapp" and (m.get("memory_revision") or 0) != (revision() or 0):
                continue
            if event.source == "gmail":
                if account is None:
                    account = await self.mail_account() if self.mail_account else ""
                if not account or account != m.get("mail_account"):
                    continue
            if event.source == "telegram":
                connector = connectors.get(event.source)
                binding = getattr(connector, "account_binding", None)
                platform = getattr(self.surfaces.messaging, event.source, None)
                if (
                    not binding
                    or list(binding) != m.get("binding")
                    or str(getattr(platform, "owner_id", None)) != m.get("owner")
                ):
                    continue
            events.append(event)
        if any(e.source == "whatsapp" for e in events) and (
            not await wa.authorized() or version != wa.version
        ):
            events = [e for e in events if e.source != "whatsapp"]
        await require_access()
        return events

    async def find(self, match, kind, limit, *, alternatives=(), matched_refs=None):
        groups = {}
        events = sorted(await self._messages(), key=lambda e: (e.occurred_at, e.id), reverse=True)
        for e in events:
            groups.setdefault(_thread(e), []).append(e)
        queries = (match, *alternatives)
        wa_matches = set()
        if match and any(e.source == "whatsapp" for e in events):
            for query in queries:
                wa_matches.update(
                    e.id for e in await self.events.whatsapp.search(query, limit=limit)
                )
        terms = [query.casefold().split() for query in queries]
        focus = set(tokenize(" ".join(queries)))
        hits = []
        for e in events:
            for f in _files(e):
                mime = f.get("media_type", "")
                role = mime.split("/")[0]
                if role not in ("video", "audio", "image"):
                    role = "document"
                if kind and role != kind:
                    continue
                context = related(e, groups[_thread(e)])
                detail = f.get("description") or "Contents not read."
                name = f.get("filename") or "Attachment"
                head = f"{role} {name} from {_sender(e)} on {e.source} ({e.occurred_at:%d %b %Y %H:%M UTC})"
                message = _text(e)
                search = f"{head} {message} {context} {detail}".casefold()
                present = file_words(search, focus)
                matches = [
                    words for words in terms if all(t in search or t in present for t in words)
                ]
                if e.id not in wa_matches and not matches:
                    continue
                mid = f.get("media_id")
                if mid and not await self.media.stored(mid):
                    mid = None
                ref = f"media id {mid}, event id {e.id}" if mid else "Original unavailable"
                score = (len(matches), len(focus & present))
                line = f"{ref}: {head}. Message: {message[:900]} {context} Contents: {media_excerpt(detail, focus, 1600)}"
                hits.append((score, line, e.id, mid))
                if not match and len(hits) >= limit:
                    break
            if not match and len(hits) >= limit:
                break
        selected = sorted(hits, key=lambda item: item[0], reverse=True)[:limit]
        if matched_refs is not None:
            matched_refs.extend((event, mid) for _, _, event, mid in selected if mid)
        return [line for _, line, _, _ in selected]

    async def allowed(self, event_id, media_id):
        return any(
            f.get("media_id") == media_id for e in await self._messages(event_id) for f in _files(e)
        )

    async def open(self, params):
        record, _ = await self.read_original(params)
        return record

    async def read_original(self, params):
        """Check the supplied contact association before reading any file bytes."""
        media_id = params["media_id"]
        event_id = params.get("event_id")
        if event_id is None:
            return await self.media.read_original(media_id)
        if type(event_id) is not int or not 0 < event_id < 2**63:
            return None, "reference"
        for e in await self._messages(event_id):
            for f in _files(e):
                if f.get("media_id") == media_id:
                    record, problem = await self.media.read_original(
                        media_id, event_id=event_id, contact_check=self.allowed
                    )
                    if record:
                        return replace(record, filename=f.get("filename") or record.filename), ""
                    return None, problem
        return None, "reference"
