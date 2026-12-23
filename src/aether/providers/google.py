"""Google: Gmail, Calendar, Drive, and Docs over one shared OAuth connection."""

from __future__ import annotations

import asyncio
import base64
import json
import re
from datetime import UTC, date, datetime, timedelta
from email import policy
from email.errors import MessageError
from email.message import EmailMessage
from email.parser import BytesParser
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..authz.approvals import record_step
from ..tools.model import FieldError, digest, validate_arguments
from ..tools.result import ToolOutcome
from .types import (
    AppDefinition,
    PollDefinition,
    ProviderDefinition,
    ProviderError,
    ProviderHTTPError,
    ToolDefinition,
)

GMAIL_READ = "https://www.googleapis.com/auth/gmail.readonly"
GMAIL_COMPOSE = "https://www.googleapis.com/auth/gmail.compose"
CALENDAR_READ = "https://www.googleapis.com/auth/calendar.readonly"
CALENDAR_EVENTS = "https://www.googleapis.com/auth/calendar.events"
DRIVE_FILE = "https://www.googleapis.com/auth/drive.file"
CALENDAR_API = "https://www.googleapis.com/calendar/v3"
DRIVE_API = "https://www.googleapis.com/drive/v3"
DOCS_API = "https://docs.googleapis.com/v1"

_DRIVE_FILE_FIELDS = (
    "id,name,mimeType,modifiedTime,createdTime,webViewLink,size,parents,"
    "owners(emailAddress,displayName)"
)
_FOLDER_MIME = "application/vnd.google-apps.folder"

_GOOGLE_SETUP_URL = "https://console.cloud.google.com/apis/credentials"
_GOOGLE_SETUP_STEPS = (
    "Open Google Cloud Console and create or select a project.",
    "Enable the Gmail API and Google Calendar API under APIs and Services, then Library.",
    "When you connect Drive, also enable the Google Drive API and Google Picker API.",
    "On the OAuth consent screen, choose External and add the exact Google account "
    "you will sign in with as a test user.",
    "Create credentials, choose OAuth client ID, then Web application.",
    "Add the redirect URI shown here as an authorized redirect URI, and add this "
    "Aether page's origin as an authorized JavaScript origin for the Drive picker.",
    "Paste the client ID and client secret into Aether when asked.",
)


def _ok(data: dict[str, Any]) -> dict[str, Any]:
    return {"successful": True, "data": data}


def _err(message: str) -> dict[str, Any]:
    return {"successful": False, "error": message}


def _header(payload: dict[str, Any], name: str) -> str:
    wanted = name.lower()
    for header in payload.get("headers", []) or []:
        if str(header.get("name", "")).lower() == wanted:
            return str(header.get("value", ""))
    return ""


def _decode_body(data: str) -> str:
    try:
        raw = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    except (ValueError, TypeError):
        return ""
    return raw.decode("utf-8", errors="replace")


class _TextFromHtml(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)

    def text(self) -> str:
        return re.sub(r"\s+", " ", " ".join(self.parts)).strip()


def _plain_text(payload: dict[str, Any]) -> str:
    mime = str(payload.get("mimeType", ""))
    body = payload.get("body") or {}
    data = body.get("data")
    if data:
        text = _decode_body(str(data))
        if mime == "text/html":
            parser = _TextFromHtml()
            parser.feed(text)
            return parser.text()
        return text
    parts = payload.get("parts") or []
    plain = ""
    html = ""
    for part in parts:
        text = _plain_text(part)
        if not text:
            continue
        if str(part.get("mimeType", "")) == "text/html":
            html = html or text
        else:
            plain = plain or text
    return plain or html


def _summary(message: dict[str, Any]) -> dict[str, Any]:
    payload = message.get("payload") or {}
    label_ids = [str(label) for label in (message.get("labelIds") or [])]
    return {
        "id": str(message.get("id", "")),
        "thread_id": str(message.get("threadId", "")),
        "sender": _header(payload, "From"),
        "to": _header(payload, "To"),
        "cc": _header(payload, "Cc"),
        "subject": _header(payload, "Subject"),
        "date": _header(payload, "Date"),
        "snippet": str(message.get("snippet", "")),
        "label_ids": label_ids,
        "unread": "UNREAD" in label_ids,
    }


async def _get_summary(ctx: Any, message_id: str, *, full: bool = False) -> dict[str, Any]:
    """One message's envelope. `full` also fetches the plain-text body —
    the poll needs it (a message is enriched and chunked from its words),
    while a list read stays metadata-only and cheap."""
    data = await ctx.json(
        "GET",
        f"/gmail/v1/users/me/messages/{message_id}",
        params={"format": "full" if full else "metadata"},
    )
    summary = _summary(data)
    if full:
        summary["body"] = _plain_text(data.get("payload") or {})
    return summary


async def _summaries(ctx: Any, ids: list[str], *, full: bool = False) -> list[dict[str, Any]]:
    """Fetch envelopes for a batch, bounded and best effort: one message
    that vanished between the list and the read never sinks the batch."""
    semaphore = asyncio.Semaphore(5)

    async def one(message_id: str) -> dict[str, Any] | None:
        if not message_id:
            return None
        async with semaphore:
            try:
                return await _get_summary(ctx, message_id, full=full)
            except ProviderHTTPError:
                return None

    return [item for item in await asyncio.gather(*(one(i) for i in ids)) if item]


async def list_messages(ctx: Any, params: dict[str, Any]) -> Any:
    query = str(params.get("query") or "").strip()
    page_token = str(params.get("page_token") or "").strip()
    try:
        max_results = int(params.get("max_results") or 10)
    except (TypeError, ValueError):
        max_results = 10
    max_results = max(1, min(max_results, 50))
    request_params: dict[str, Any] = {"maxResults": max_results}
    if query:
        request_params["q"] = query
    if page_token:
        request_params["pageToken"] = page_token
    data = await ctx.json("GET", "/gmail/v1/users/me/messages", params=request_params)
    ids = [str(item.get("id", "")) for item in data.get("messages", []) or []]
    summaries = await _summaries(ctx, ids)
    return _ok(
        {
            "messages": summaries,
            "next_page_token": str(data.get("nextPageToken", "")),
        }
    )


async def get_message(ctx: Any, params: dict[str, Any]) -> Any:
    message_id = str(params.get("message_id") or "").strip()
    if not message_id:
        return {"successful": False, "error": "a message id is required"}
    summary = await _get_summary(ctx, message_id, full=True)
    # the same envelope list_messages uses, so the allowlist filter can
    # judge a single read too (and there is no unfiltered side channel)
    return _ok({"messages": [summary]})


def _addresses(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item).strip() for item in value if str(item).strip())
    return str(value or "").strip()


def _raw_message(params: dict[str, Any]) -> str:
    message = EmailMessage()
    message["To"] = _addresses(params.get("to"))
    cc = _addresses(params.get("cc"))
    bcc = _addresses(params.get("bcc"))
    if cc:
        message["Cc"] = cc
    if bcc:
        message["Bcc"] = bcc
    message["Subject"] = str(params.get("subject") or "")
    message.set_content(str(params.get("body") or ""))
    return base64.urlsafe_b64encode(message.as_bytes()).decode("ascii")


async def send_email(ctx: Any, params: dict[str, Any]) -> Any:
    payload: dict[str, Any] = {"raw": _raw_message(params)}
    thread_id = str(params.get("thread_id") or "").strip()
    if thread_id:
        payload["threadId"] = thread_id
    data = await ctx.json("POST", "/gmail/v1/users/me/messages/send", json=payload)
    return _ok(
        {
            "id": data.get("id") if isinstance(data.get("id"), str) else "",
            "thread_id": str(data.get("threadId", "")),
            "label_ids": list(data.get("labelIds", []) or []),
        }
    )


async def create_draft(ctx: Any, params: dict[str, Any]) -> Any:
    message: dict[str, Any] = {"raw": _raw_message(params)}
    thread_id = str(params.get("thread_id") or "").strip()
    if thread_id:
        message["threadId"] = thread_id
    data = await ctx.json("POST", "/gmail/v1/users/me/drafts", json={"message": message})
    returned = data.get("message") or {}
    return _ok(
        {
            "id": data.get("id") if isinstance(data.get("id"), str) else "",
            "message": {
                "id": str(returned.get("id", "")),
                "thread_id": str(returned.get("threadId", "")),
            },
        }
    )


async def _review_draft(ctx, params):
    draft_id = params["draft_id"].strip()
    draft = await ctx.json(
        "GET", f"/gmail/v1/users/me/drafts/{quote(draft_id, safe='')}", params={"format": "raw"}
    )
    try:
        message = draft["message"]
        if draft["id"] != draft_id or not message["id"]:
            raise ValueError
        raw = base64.b64decode(
            message["raw"] + "=" * (-len(message["raw"]) % 4), altchars=b"-_", validate=True
        )
        mail = BytesParser(policy=policy.default).parsebytes(raw)
        details = {}
        for key in ("From", "Sender", "Reply-To", "To", "Cc", "Bcc", "Subject"):
            values = mail.get_all(key, [])
            if values:
                details[key.lower().replace("-", "_")] = ", ".join(map(str, values))
        if not any(details.get(k) for k in ("to", "cc", "bcc")) or mail.defects:
            raise ValueError
        bodies, attachments = [], []
        for part in mail.walk():
            if part.is_multipart():
                continue
            if (
                part.get_content_maintype() == "text"
                and not part.get_filename()
                and not part.is_attachment()
            ):
                bodies.append(part.get_content(errors="strict"))
            else:
                attachments.append(
                    {
                        "name": part.get_filename() or "Unnamed",
                        "type": part.get_content_type(),
                        "bytes": len(part.get_payload(decode=True)),
                    }
                )
        details["body"] = "\n".join(bodies)
        details["attachments"] = attachments
    except (ValueError, LookupError, TypeError, AttributeError, MessageError) as exc:
        raise ProviderError(
            "I couldn't read the complete draft for review. Nothing was sent."
        ) from exc
    return {
        "version": digest([message["id"], message.get("threadId"), message["raw"]]),
        "details": details,
    }


async def send_draft(ctx: Any, params: dict[str, Any]) -> Any:
    draft_id = str(params.get("draft_id") or "").strip()
    if not draft_id:
        return {"successful": False, "error": "a draft id is required"}
    if not getattr(ctx, "target", None):
        return _err("This draft needs a review.")
    try:
        current = await _review_draft(ctx, params)
    except ProviderError as exc:
        raise ProviderError(
            "I couldn't verify the draft. Nothing was sent. Please review it again."
        ) from exc
    if current != ctx.target:
        raise ProviderError("The draft changed. Nothing was sent. Please review it again.")
    data = await ctx.json("POST", "/gmail/v1/users/me/drafts/send", json={"id": draft_id})
    return _ok(
        {
            "id": data.get("id") if isinstance(data.get("id"), str) else "",
            "thread_id": str(data.get("threadId", "")),
        }
    )


async def get_profile(ctx: Any, _params: dict[str, Any]) -> Any:
    data = await ctx.json("GET", "/gmail/v1/users/me/profile")
    return _ok(
        {
            "email_address": str(data.get("emailAddress", "")),
            "messages_total": int(data.get("messagesTotal") or 0),
            "threads_total": int(data.get("threadsTotal") or 0),
            "history_id": str(data.get("historyId", "")),
        }
    )


async def poll_new_mail(ctx: Any) -> Any:
    """New mail since the last poll, each message with its body.

    The body is fetched here rather than lazily because ingest dedups on
    the message id and the first write wins: a snippet-only row could
    never be completed afterwards. The page is bounded by maxResults, and
    the cursor the API returns names the last record *in the page*, so a
    burst larger than one page is picked up by the next poll instead of
    being skipped.
    """
    profile = await ctx.json("GET", "/gmail/v1/users/me/profile")
    history_id = str(profile.get("historyId", ""))
    last = await ctx.get_sync("history_id")
    if not last:
        if history_id:
            await ctx.set_sync("history_id", history_id)
        return None
    try:
        data = await ctx.json(
            "GET",
            "/gmail/v1/users/me/history",
            params={
                "startHistoryId": last,
                "historyTypes": "messageAdded",
                "maxResults": 25,
            },
        )
    except ProviderHTTPError as exc:
        if exc.status != 404:
            raise
        if history_id:
            ctx.stage_sync("history_id", history_id)
        recent = await ctx.json(
            "GET",
            "/gmail/v1/users/me/messages",
            params={"maxResults": 5, "q": "newer_than:1d"},
        )
        ids = [str(item.get("id", "")) for item in recent.get("messages", []) or []]
        summaries = await _summaries(ctx, ids, full=True)
        return _ok({"messages": summaries}) if summaries else None
    new_history = str(data.get("historyId") or last)
    ids: list[str] = []
    for entry in data.get("history", []) or []:
        for added in entry.get("messagesAdded", []) or []:
            message = added.get("message") or {}
            message_id = str(message.get("id", ""))
            if message_id and message_id not in ids:
                ids.append(message_id)
    if not ids:
        if new_history:
            ctx.stage_sync("history_id", new_history)
        return None
    summaries = await _summaries(ctx, ids, full=True)
    if new_history:
        # staged, not written: the runtime commits it only after this
        # payload is durably ingested, so a crash re-reads the window
        ctx.stage_sync("history_id", new_history)
    return _ok({"messages": summaries}) if summaries else None


async def poll_reconcile_mail(ctx: Any) -> Any:
    """A lookback sweep independent of the history cursor.

    The history API can miss a message when its cursor moves past a window
    that was never read (an expired cursor, a provider hiccup). This sweep
    asks for the recent inbox by date and skips ids it has already returned,
    so a gap is filled on the next pass. The seen list is a staged cursor:
    it moves only after the payload is ingested, and re-reading is harmless
    because ingest dedups by message id.
    """
    settings = ctx.app_settings
    hours = getattr(settings, "reconcile_lookback_hours", 24)
    data = await ctx.json(
        "GET",
        "/gmail/v1/users/me/messages",
        params={
            "maxResults": 100,
            "q": f"newer_than:{max(1, int(hours))}h",
        },
    )
    ids: list[str] = []
    for item in data.get("messages", []) or []:
        message_id = str(item.get("id", ""))
        if message_id and message_id not in ids:
            ids.append(message_id)
    seen = await _reconcile_seen(ctx)
    fresh = [message_id for message_id in ids if message_id not in seen]
    if not fresh:
        return None
    summaries = await _summaries(ctx, fresh, full=True)
    if summaries:
        merged = fresh + [message_id for message_id in seen if message_id not in fresh]
        ctx.stage_sync("reconcile_ids", json.dumps(merged[:500]))
    return _ok({"messages": summaries}) if summaries else None


async def _reconcile_seen(ctx: Any) -> list[str]:
    raw = await ctx.get_sync("reconcile_ids")
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    return [str(item) for item in parsed] if isinstance(parsed, list) else []


def _calendar_id(params: dict[str, Any]) -> str:
    return str(params.get("calendar_id") or "primary").strip() or "primary"


def _calendar_path(params: dict[str, Any], suffix: str = "") -> str:
    return f"/calendars/{quote(_calendar_id(params), safe='')}{suffix}"


def _event_time(value: str, time_zone: str) -> dict[str, str]:
    item = {"dateTime": value}
    if time_zone:
        item["timeZone"] = time_zone
    return item


def _event_range(
    params: dict[str, Any],
) -> tuple[dict[str, str] | None, dict[str, str] | None]:
    start = str(params.get("start") or "").strip()
    end = str(params.get("end") or "").strip()
    if not start or not end:
        return None, None
    if params.get("all_day"):
        return {"date": start}, {"date": end}
    time_zone = str(params.get("time_zone") or "").strip()
    return _event_time(start, time_zone), _event_time(end, time_zone)


def _calendar_fields(params: dict[str, Any]) -> None:
    if "time_zone" in params:
        try:
            ZoneInfo(params["time_zone"])
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise FieldError("time_zone", "Provide an IANA time zone.") from exc
    if any(not email.strip() or "@" not in email for email in params.get("attendees", [])):
        raise FieldError("attendees", "Provide a list of email addresses.")
    if "event_id" in params and not params.keys() - {
        "calendar_id",
        "event_id",
        "time_zone",
        "all_day",
    }:
        raise FieldError("event_id", "Provide a change.")
    if "start" in params or "end" in params:
        first, last = "start", "end"
    elif "time_min" in params or "time_max" in params:
        first, last = "time_min", "time_max"
        now = datetime.now(UTC)
        params = {first: now.isoformat(), last: (now + timedelta(days=7)).isoformat(), **params}
    else:
        return
    values = []
    for field in (first, last):
        try:
            raw = params[field]
            if params.get("all_day"):
                value = date.fromisoformat(raw)
                if value.isoformat() != raw:
                    raise ValueError
            else:
                value = datetime.fromisoformat(raw)
                if "T" not in raw or value.tzinfo is None:
                    raise ValueError
            values.append(value)
        except (KeyError, ValueError) as exc:
            raise FieldError(field, "Provide a valid date or time with timezone.") from exc
    if len(values) == 2 and values[0] >= values[1]:
        raise FieldError(last, "The end must follow the start.")


def _attendees(value: list[str]) -> list[dict[str, str]]:
    return [{"email": email.strip()} for email in value]


def _event_view(event: dict[str, Any]) -> dict[str, Any]:
    organizer = event.get("organizer") or {}
    return {
        "id": event.get("id") if isinstance(event.get("id"), str) else "",
        "summary": str(event.get("summary", "")),
        "status": str(event.get("status", "")),
        "start": event.get("start") or {},
        "end": event.get("end") or {},
        "location": str(event.get("location", "")),
        "description": str(event.get("description", "")),
        "attendees": event.get("attendees") or [],
        "html_link": str(event.get("htmlLink", "")),
        "organizer": str(organizer.get("email", "")),
        "recurring_event_id": str(event.get("recurringEventId", "")),
    }


async def list_events(ctx: Any, params: dict[str, Any]) -> Any:
    try:
        validate_arguments(_TOOL_CAL_LIST.input_schema, params)
        _calendar_fields(params)
    except FieldError as exc:
        return _err(str(exc))
    now = datetime.now(UTC)
    time_min = str(params.get("time_min") or now.isoformat())
    time_max = str(params.get("time_max") or (now + timedelta(days=7)).isoformat())
    try:
        max_results = int(params.get("max_results") or 20)
    except (TypeError, ValueError):
        max_results = 20
    max_results = max(1, min(max_results, 100))
    request_params: dict[str, Any] = {
        "timeMin": time_min,
        "timeMax": time_max,
        "maxResults": max_results,
        "singleEvents": "true",
        "orderBy": "startTime",
    }
    query = str(params.get("query") or "").strip()
    if query:
        request_params["q"] = query
    page_token = str(params.get("page_token") or "").strip()
    if page_token:
        request_params["pageToken"] = page_token
    time_zone = str(params.get("time_zone") or "").strip()
    if time_zone:
        request_params["timeZone"] = time_zone
    data = await ctx.json("GET", _calendar_path(params, "/events"), params=request_params)
    return _ok(
        {
            "calendar_id": _calendar_id(params),
            "events": [_event_view(event) for event in data.get("items", []) or []],
            "next_page_token": str(data.get("nextPageToken", "")),
        }
    )


async def create_event(ctx: Any, params: dict[str, Any]) -> Any:
    try:
        validate_arguments(_TOOL_CAL_CREATE.input_schema, params)
        _calendar_fields(params)
    except FieldError as exc:
        return _err(str(exc))
    summary = str(params.get("summary") or "").strip()
    if not summary:
        return _err("an event summary is required")
    start, end = _event_range(params)
    if start is None or end is None:
        return _err("a start and end are required")
    body: dict[str, Any] = {"summary": summary, "start": start, "end": end}
    if _calendar_id(params) == "primary" and not params.get("attendees"):
        body["visibility"] = "private"
    for key in ("description", "location", "visibility", "transparency"):
        value = str(params.get(key) or "").strip()
        if value:
            body[key] = value
    if "attendees" in params:
        body["attendees"] = _attendees(params["attendees"])
    data = await ctx.json("POST", _calendar_path(params, "/events"), json=body)
    return _ok({"event": _event_view(data)})


async def _review_event(ctx, params):
    event_id = params["event_id"].strip()
    data = await ctx.json("GET", _calendar_path(params, f"/events/{quote(event_id, safe='')}"))
    version = data.get("etag") if isinstance(data, dict) else None
    if (
        not isinstance(version, str)
        or data.get("id") != event_id
        or not version.startswith('"')
        or not version.endswith('"')
    ):
        raise ProviderError("I couldn't verify the event version. Nothing changed.")
    return {"version": version, "details": {"current_event": _event_view(data)}}


async def update_event(ctx: Any, params: dict[str, Any]) -> Any:
    try:
        validate_arguments(_TOOL_CAL_UPDATE.input_schema, params)
        _calendar_fields(params)
    except FieldError as exc:
        return _err(str(exc))
    event_id = str(params.get("event_id") or "").strip()
    if not event_id:
        return _err("an event id is required")
    patch: dict[str, Any] = {}
    for key in ("summary", "description", "location", "visibility", "transparency"):
        if key in params and params[key] is not None:
            patch[key] = str(params[key])
    if "start" in params or "end" in params:
        start, end = _event_range(params)
        if start is None or end is None:
            return _err("both start and end are needed to change the time")
        patch["start"] = start
        patch["end"] = end
    if "attendees" in params:
        patch["attendees"] = _attendees(params.get("attendees"))
    if not patch:
        return _err("nothing to update")
    data = await ctx.json(
        "PATCH",
        _calendar_path(params, f"/events/{quote(event_id, safe='')}"),
        headers={"If-Match": ctx.target["version"]},
        json=patch,
    )
    return _ok({"event": _event_view(data)})


async def delete_event(ctx: Any, params: dict[str, Any]) -> Any:
    event_id = str(params.get("event_id") or "").strip()
    if not event_id:
        return _err("an event id is required")
    response = await ctx.request(
        "DELETE",
        _calendar_path(params, f"/events/{quote(event_id, safe='')}"),
        headers={"If-Match": ctx.target["version"]},
    )
    if response.status_code != 204:
        return ToolOutcome.uncertain()
    return ToolOutcome.confirmed(
        "The event was deleted.", deleted=event_id, calendar_id=_calendar_id(params)
    )


async def freebusy(ctx: Any, params: dict[str, Any]) -> Any:
    try:
        validate_arguments(_TOOL_CAL_FREEBUSY.input_schema, params)
        _calendar_fields(params)
    except FieldError as exc:
        return _err(str(exc))
    time_min = str(params.get("time_min") or "").strip()
    time_max = str(params.get("time_max") or "").strip()
    if not time_min or not time_max:
        return _err("a start and end time are required")
    calendar_id = _calendar_id(params)
    data = await ctx.json(
        "POST",
        "/freeBusy",
        json={
            "timeMin": time_min,
            "timeMax": time_max,
            "items": [{"id": calendar_id}],
        },
    )
    entry = (data.get("calendars") or {}).get(calendar_id) or {}
    return _ok(
        {
            "calendar_id": calendar_id,
            "busy": entry.get("busy") or [],
            "errors": entry.get("errors") or [],
        }
    )


def _drive_file(data: dict[str, Any]) -> dict[str, Any]:
    owners = [
        str(owner.get("emailAddress") or owner.get("displayName") or "")
        for owner in data.get("owners", []) or []
        if isinstance(owner, dict)
    ]
    return {
        "id": data.get("id") if isinstance(data.get("id"), str) else "",
        "name": str(data.get("name", "")),
        "mime_type": str(data.get("mimeType", "")),
        "modified_time": str(data.get("modifiedTime", "")),
        "created_time": str(data.get("createdTime", "")),
        "web_view_link": str(data.get("webViewLink", "")),
        "size": str(data.get("size", "")),
        "parents": [str(parent) for parent in data.get("parents", []) or []],
        "owners": [owner for owner in owners if owner],
    }


def _document_view(data: dict[str, Any]) -> dict[str, Any]:
    document_id = str(data.get("documentId", ""))
    return {
        "id": document_id,
        "title": str(data.get("title", "")),
        "revision_id": str(data.get("revisionId", "")),
        "url": (
            f"https://docs.google.com/document/d/{quote(document_id, safe='')}/edit"
            if document_id
            else ""
        ),
    }


def _document_element_text(element: dict[str, Any]) -> str:
    paragraph = element.get("paragraph")
    if isinstance(paragraph, dict):
        parts: list[str] = []
        for item in paragraph.get("elements", []) or []:
            run = item.get("textRun") if isinstance(item, dict) else None
            if isinstance(run, dict):
                parts.append(str(run.get("content", "")))
        return "".join(parts)
    table = element.get("table")
    if isinstance(table, dict):
        parts = []
        for row in table.get("tableRows", []) or []:
            if not isinstance(row, dict):
                continue
            for cell in row.get("tableCells", []) or []:
                if not isinstance(cell, dict):
                    continue
                for child in cell.get("content", []) or []:
                    if isinstance(child, dict):
                        parts.append(_document_element_text(child))
        return "".join(parts)
    contents = element.get("tableOfContents")
    if isinstance(contents, dict):
        return "".join(
            _document_element_text(child)
            for child in contents.get("content", []) or []
            if isinstance(child, dict)
        )
    return ""


def _document_text(data: dict[str, Any]) -> str:
    body = data.get("body") or {}
    return "".join(
        _document_element_text(element)
        for element in body.get("content", []) or []
        if isinstance(element, dict)
    )


async def list_files(ctx: Any, params: dict[str, Any]) -> Any:
    try:
        page_size = int(params.get("page_size") or 25)
    except (TypeError, ValueError):
        page_size = 25
    page_size = max(1, min(page_size, 100))
    request_params: dict[str, Any] = {
        "pageSize": page_size,
        "fields": f"files({_DRIVE_FILE_FIELDS}),nextPageToken",
        "orderBy": str(params.get("order_by") or "modifiedTime desc"),
        "spaces": "drive",
        "q": str(params.get("query") or "").strip() or "trashed = false",
    }
    page_token = str(params.get("page_token") or "").strip()
    if page_token:
        request_params["pageToken"] = page_token
    data = await ctx.json("GET", "/files", params=request_params)
    selected: list[dict[str, Any]] = []
    raw = await ctx.get_sync("picker:selected")
    if raw:
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = []
        if isinstance(parsed, list):
            selected = [entry for entry in parsed if isinstance(entry, dict)]
    selected_ids = {str(entry.get("id", "")) for entry in selected if entry.get("id")}
    files = []
    for file in data.get("files", []) or []:
        if not isinstance(file, dict):
            continue
        view = _drive_file(file)
        view["selected"] = view["id"] in selected_ids
        files.append(view)
    return _ok(
        {
            "files": files,
            "selected": selected,
            "next_page_token": str(data.get("nextPageToken", "")),
        }
    )


async def get_file(ctx: Any, params: dict[str, Any]) -> Any:
    file_id = str(params.get("file_id") or "").strip()
    if not file_id:
        return _err("a file id is required")
    data = await ctx.json(
        "GET",
        f"/files/{quote(file_id, safe='')}",
        params={"fields": _DRIVE_FILE_FIELDS},
    )
    return _ok({"file": _drive_file(data)})


async def create_folder(ctx: Any, params: dict[str, Any]) -> Any:
    name = str(params.get("name") or "").strip()
    if not name:
        return _err("a folder name is required")
    body: dict[str, Any] = {"name": name, "mimeType": _FOLDER_MIME}
    parent_id = str(params.get("parent_id") or "").strip()
    if parent_id:
        body["parents"] = [parent_id]
    data = await ctx.json(
        "POST",
        "/files",
        params={"fields": _DRIVE_FILE_FIELDS},
        json=body,
    )
    return _ok({"folder": _drive_file(data)})


async def create_document(ctx: Any, params: dict[str, Any]) -> Any:
    title = str(params.get("title") or "").strip()
    if not title:
        return _err("a document title is required")
    data = await ctx.json("POST", "/documents", json={"title": title})
    document_id = data.get("documentId")
    if not isinstance(document_id, str) or not document_id.strip():
        return ToolOutcome.uncertain()
    text = str(params.get("text") or "")
    if text:
        receipt = {"document_id": document_id}
        await record_step(receipt)
        try:
            update = await ctx.json(
                "POST",
                f"/documents/{quote(document_id, safe='')}:batchUpdate",
                json={"requests": [{"insertText": {"text": text, "endOfSegmentLocation": {}}}]},
            )
        except ProviderHTTPError as exc:
            if exc.status in (400, 401, 403, 404, 409, 422, 429):
                return ToolOutcome(
                    "partial",
                    "The document was created but the text was rejected.",
                    receipt=receipt,
                )
            return ToolOutcome.uncertain(receipt)
        except Exception:
            return ToolOutcome.uncertain(receipt)
        if (
            not isinstance(update, dict)
            or not isinstance(update.get("replies"), list)
            or not update["replies"]
        ):
            return ToolOutcome.uncertain(receipt)
    return _ok(
        {
            "document": _document_view(data),
            "appended_characters": len(text),
        }
    )


async def read_document(ctx: Any, params: dict[str, Any]) -> Any:
    document_id = str(params.get("document_id") or "").strip()
    if not document_id:
        return _err("a document id is required")
    data = await ctx.json("GET", f"/documents/{quote(document_id, safe='')}")
    document = _document_view(data)
    document["text"] = _document_text(data)
    document["text_length"] = len(document["text"])
    return _ok({"document": document})


async def _review_document(ctx, params):
    doc = params["document_id"].strip()
    data = await ctx.json(
        "GET", f"/documents/{quote(doc, safe='')}", params={"fields": "documentId,revisionId,title"}
    )
    version = data.get("revisionId") if isinstance(data, dict) else None
    if not isinstance(version, str) or data.get("documentId") != doc or not version.strip():
        raise ProviderError("I couldn't verify the document version. Nothing changed.")
    return {"version": version, "details": {"document": data.get("title", "")}}


async def append_text(ctx: Any, params: dict[str, Any]) -> Any:
    document_id = str(params.get("document_id") or "").strip()
    if not document_id:
        return _err("a document id is required")
    text = str(params.get("text") or "")
    if not text:
        return _err("some text is required")
    data = await ctx.json(
        "POST",
        f"/documents/{quote(document_id, safe='')}:batchUpdate",
        json={
            "writeControl": {"requiredRevisionId": ctx.target["version"]},
            "requests": [{"insertText": {"text": text, "endOfSegmentLocation": {}}}],
        },
    )
    if not isinstance(data.get("replies"), list) or not data["replies"]:
        return ToolOutcome.uncertain()
    return _ok(
        {
            "document_id": document_id,
            "appended_characters": len(text),
            "replies": data.get("replies") or [],
        }
    )


_TOOL_LIST = ToolDefinition(
    key="list_messages",
    description=(
        "Search recent mail in Gmail for message IDs and summaries, newest first. Use a Gmail search query "
        "to narrow the list. Returns sender, subject, date, snippet, and message id."
    ),
    effect="read",
    required_scopes=(GMAIL_READ,),
    input_schema={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Gmail search query."},
            "max_results": {
                "type": "integer",
                "minimum": 1,
                "maximum": 50,
                "description": "How many messages to return.",
            },
            "page_token": {"type": "string", "description": "Next-page token."},
        },
        "required": [],
    },
    handler=list_messages,
    background_read=True,
    content_paths=(("messages", "subject"), ("messages", "snippet")),
)

_TOOL_GET = ToolDefinition(
    key="get_message",
    description="Read one full email body using a message ID from the inbox list.",
    effect="read",
    required_scopes=(GMAIL_READ,),
    input_schema={
        "type": "object",
        "properties": {"message_id": {"type": "string"}},
        "required": ["message_id"],
    },
    handler=get_message,
    background_read=True,
    content_paths=(("messages", "subject"), ("messages", "body")),
)

_TOOL_SEND = ToolDefinition(
    key="send_email",
    description="Request sending a new email with recipients, subject and body. For a saved draft, send it by draft ID instead.",
    effect="write",
    required_scopes=(GMAIL_COMPOSE,),
    input_schema={
        "type": "object",
        "properties": {
            "to": {"type": "string", "description": "Recipient address."},
            "cc": {"type": "string", "description": "Optional cc address."},
            "bcc": {"type": "string", "description": "Optional bcc address."},
            "subject": {"type": "string"},
            "body": {"type": "string", "description": "Plain-text body."},
            "thread_id": {"type": "string", "description": "Optional Gmail thread id."},
        },
        "required": ["to", "subject", "body"],
    },
    handler=send_email,
)

_TOOL_DRAFT = ToolDefinition(
    key="create_draft",
    description="Create an email draft in Gmail without sending it.",
    effect="write",
    required_scopes=(GMAIL_COMPOSE,),
    input_schema={
        "type": "object",
        "properties": {
            "to": {"type": "string"},
            "cc": {"type": "string"},
            "bcc": {"type": "string"},
            "subject": {"type": "string"},
            "body": {"type": "string"},
            "thread_id": {"type": "string"},
        },
        "required": ["to", "subject", "body"],
    },
    handler=create_draft,
)

_TOOL_SEND_DRAFT = ToolDefinition(
    key="send_draft",
    description="Request sending an existing draft by draft ID. A pending approval is not a draft ID.",
    effect="write",
    required_scopes=(GMAIL_COMPOSE,),
    input_schema={
        "type": "object",
        "properties": {"draft_id": {"type": "string"}},
        "required": ["draft_id"],
    },
    handler=send_draft,
    review=_review_draft,
)

_TOOL_PROFILE = ToolDefinition(
    key="get_profile",
    description="Read the connected Gmail account's email address and mailbox totals.",
    effect="read",
    required_scopes=(GMAIL_READ,),
    input_schema={"type": "object", "properties": {}, "required": []},
    handler=get_profile,
)

_TOOL_CAL_LIST = ToolDefinition(
    key="list_events",
    description=(
        "Find calendar events and IDs in a time window by ascending start time. Defaults to the next 7 days on the "
        "primary calendar. Returns start, end, location, attendees, and event id."
    ),
    effect="read",
    required_scopes=(CALENDAR_READ,),
    input_schema={
        "type": "object",
        "properties": {
            "calendar_id": {
                "type": "string",
                "description": "Calendar id; defaults to primary.",
            },
            "time_min": {
                "type": "string",
                "description": "RFC3339 start of the window; defaults to now.",
            },
            "time_max": {
                "type": "string",
                "description": "RFC3339 end of the window; defaults to 7 days out.",
            },
            "query": {"type": "string", "description": "Free-text search."},
            "max_results": {
                "type": "integer",
                "minimum": 1,
                "maximum": 100,
                "description": "How many events to return.",
            },
            "page_token": {"type": "string", "description": "Next-page token."},
            "time_zone": {"type": "string", "description": "IANA time zone."},
        },
        "required": [],
    },
    handler=list_events,
    background_read=True,
    content_paths=(
        ("events", "summary"),
        ("events", "location"),
        ("events", "description"),
        ("events", "start", "dateTime"),
        ("events", "end", "dateTime"),
        ("events", "start", "date"),
        ("events", "end", "date"),
    ),
    validate=_calendar_fields,
)

_TOOL_CAL_CREATE = ToolDefinition(
    key="create_event",
    description="Schedule a meeting or create an event with paired start and end. Personal events on the primary calendar default to private. Inviting others requires approval. Use offsets for times or dates with an exclusive end for all-day events.",
    effect="write",
    required_scopes=(CALENDAR_EVENTS,),
    input_schema={
        "type": "object",
        "properties": {
            "calendar_id": {"type": "string", "description": "Calendar id; defaults to primary."},
            "summary": {"type": "string", "description": "Event title."},
            "start": {
                "type": "string",
                "description": "RFC3339 date-time, or YYYY-MM-DD when all_day is true.",
            },
            "end": {
                "type": "string",
                "description": "RFC3339 date-time, or an exclusive YYYY-MM-DD when all_day is true.",
            },
            "all_day": {"type": "boolean", "description": "Use date-only start and end."},
            "time_zone": {"type": "string", "description": "IANA time zone for the event."},
            "description": {"type": "string"},
            "location": {"type": "string"},
            "attendees": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Email addresses to invite.",
            },
            "visibility": {
                "type": "string",
                "enum": ["default", "public", "private", "confidential"],
                "description": "default, public, private, or confidential.",
            },
            "transparency": {
                "type": "string",
                "enum": ["opaque", "transparent"],
                "description": "opaque (busy) or transparent (free).",
            },
        },
        "required": ["summary", "start", "end"],
    },
    handler=create_event,
    validate=_calendar_fields,
)

_TOOL_CAL_UPDATE = ToolDefinition(
    key="update_event",
    description="Change an existing event by ID with at least one edit. To reschedule, supply both start and end.",
    effect="write",
    required_scopes=(CALENDAR_EVENTS,),
    input_schema={
        "type": "object",
        "properties": {
            "calendar_id": {"type": "string", "description": "Calendar id; defaults to primary."},
            "event_id": {"type": "string"},
            "summary": {"type": "string"},
            "start": {
                "type": "string",
                "description": "RFC3339 date-time, or YYYY-MM-DD when all_day is true.",
            },
            "end": {
                "type": "string",
                "description": "RFC3339 date-time, or an exclusive YYYY-MM-DD when all_day is true.",
            },
            "all_day": {"type": "boolean"},
            "time_zone": {"type": "string"},
            "description": {"type": "string"},
            "location": {"type": "string"},
            "attendees": {"type": "array", "items": {"type": "string"}},
            "visibility": {
                "type": "string",
                "enum": ["default", "public", "private", "confidential"],
            },
            "transparency": {"type": "string", "enum": ["opaque", "transparent"]},
        },
        "required": ["event_id"],
    },
    handler=update_event,
    review=_review_event,
    validate=_calendar_fields,
)

_TOOL_CAL_DELETE = ToolDefinition(
    key="delete_event",
    description="Cancel or delete a calendar event by id. This is permanent.",
    effect="destructive",
    required_scopes=(CALENDAR_EVENTS,),
    input_schema={
        "type": "object",
        "properties": {
            "calendar_id": {"type": "string", "description": "Calendar id; defaults to primary."},
            "event_id": {"type": "string"},
        },
        "required": ["event_id"],
    },
    handler=delete_event,
    review=_review_event,
)

_TOOL_CAL_FREEBUSY = ToolDefinition(
    key="freebusy",
    description="Check availability and free/busy times on a calendar between two times.",
    effect="read",
    required_scopes=(CALENDAR_READ,),
    input_schema={
        "type": "object",
        "properties": {
            "calendar_id": {"type": "string", "description": "Calendar id; defaults to primary."},
            "time_min": {"type": "string", "description": "RFC3339 start of the window."},
            "time_max": {"type": "string", "description": "RFC3339 end of the window."},
        },
        "required": ["time_min", "time_max"],
    },
    handler=freebusy,
    validate=_calendar_fields,
)

_TOOL_DRIVE_LIST = ToolDefinition(
    key="list_files",
    description=(
        "List Google Drive files Aether created or you selected in the Google "
        "Picker. Files picked in Aether's picker are marked selected. Use a "
        "Drive query to narrow the list. Broad Drive search is not available "
        "with this connection."
    ),
    effect="read",
    required_scopes=(DRIVE_FILE,),
    input_schema={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Optional Drive query, such as name contains 'notes'.",
            },
            "page_size": {
                "type": "integer",
                "minimum": 1,
                "maximum": 100,
                "description": "How many files to return.",
            },
            "page_token": {"type": "string", "description": "Next-page token."},
            "order_by": {
                "type": "string",
                "description": "Drive sort order; defaults to modifiedTime desc.",
            },
        },
        "required": [],
    },
    handler=list_files,
    background_read=True,
    content_paths=(("files", "name"), ("files", "description")),
)

_TOOL_DRIVE_GET = ToolDefinition(
    key="get_file",
    description="Read metadata for one Google Drive file Aether can access.",
    effect="read",
    required_scopes=(DRIVE_FILE,),
    input_schema={
        "type": "object",
        "properties": {"file_id": {"type": "string"}},
        "required": ["file_id"],
    },
    handler=get_file,
)

_TOOL_DRIVE_FOLDER = ToolDefinition(
    key="create_folder",
    description="Create a Google Drive folder Aether owns.",
    effect="write",
    required_scopes=(DRIVE_FILE,),
    input_schema={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Folder name."},
            "parent_id": {
                "type": "string",
                "description": "Optional parent folder id.",
            },
        },
        "required": ["name"],
    },
    handler=create_folder,
)

_TOOL_DOC_CREATE = ToolDefinition(
    key="create_document",
    description=(
        "Create a Google Doc, optionally with starting text. The new document "
        "is owned by Aether and can be read or appended to later."
    ),
    effect="write",
    required_scopes=(DRIVE_FILE,),
    input_schema={
        "type": "object",
        "properties": {
            "title": {"type": "string", "description": "Document title."},
            "text": {
                "type": "string",
                "description": "Optional text to add when the document is created.",
            },
        },
        "required": ["title"],
    },
    handler=create_document,
)

_TOOL_DOC_READ = ToolDefinition(
    key="read_document",
    description=(
        "Read the full text of a Google Doc Aether created or you selected in the Google Picker."
    ),
    effect="read",
    required_scopes=(DRIVE_FILE,),
    input_schema={
        "type": "object",
        "properties": {"document_id": {"type": "string"}},
        "required": ["document_id"],
    },
    handler=read_document,
    background_read=True,
    content_paths=(("document", "title"), ("document", "text")),
)

_TOOL_DOC_APPEND = ToolDefinition(
    key="append_text",
    description="Append text to the end of a Google Doc Aether can access.",
    effect="write",
    required_scopes=(DRIVE_FILE,),
    input_schema={
        "type": "object",
        "properties": {
            "document_id": {"type": "string"},
            "text": {"type": "string", "description": "Text to add to the end."},
        },
        "required": ["document_id", "text"],
    },
    handler=append_text,
    review=_review_document,
)

GMAIL_APP = AppDefinition(
    key="gmail",
    name="Gmail",
    provider="google",
    scopes=(GMAIL_READ, GMAIL_COMPOSE),
    tools=(
        _TOOL_LIST,
        _TOOL_GET,
        _TOOL_SEND,
        _TOOL_DRAFT,
        _TOOL_SEND_DRAFT,
        _TOOL_PROFILE,
    ),
    polls=(
        PollDefinition(key="new_mail", every_minutes=5.0, handler=poll_new_mail),
        PollDefinition(
            key="reconcile_mail",
            every_minutes=60.0,
            handler=poll_reconcile_mail,
        ),
    ),
)

CALENDAR_APP = AppDefinition(
    key="calendar",
    name="Google Calendar",
    provider="google",
    api_base=CALENDAR_API,
    scopes=(CALENDAR_READ, CALENDAR_EVENTS),
    tools=(
        _TOOL_CAL_LIST,
        _TOOL_CAL_CREATE,
        _TOOL_CAL_UPDATE,
        _TOOL_CAL_DELETE,
        _TOOL_CAL_FREEBUSY,
    ),
)

DRIVE_APP = AppDefinition(
    key="drive",
    name="Google Drive",
    provider="google",
    api_base=DRIVE_API,
    scopes=(DRIVE_FILE,),
    tools=(
        _TOOL_DRIVE_LIST,
        _TOOL_DRIVE_GET,
        _TOOL_DRIVE_FOLDER,
    ),
)

DOCS_APP = AppDefinition(
    key="docs",
    name="Google Docs",
    provider="google",
    api_base=DOCS_API,
    scopes=(DRIVE_FILE,),
    tools=(
        _TOOL_DOC_CREATE,
        _TOOL_DOC_READ,
        _TOOL_DOC_APPEND,
    ),
)

GOOGLE_PROVIDER = ProviderDefinition(
    key="google",
    name="Google",
    auth_modes=("oauth",),
    default_auth_mode="oauth",
    authorization_endpoint="https://accounts.google.com/o/oauth2/v2/auth",
    token_endpoint="https://oauth2.googleapis.com/token",
    revocation_endpoint="https://oauth2.googleapis.com/revoke",
    userinfo_endpoint="https://openidconnect.googleapis.com/v1/userinfo",
    api_base="https://gmail.googleapis.com",
    client_id_name="GOOGLE_CLIENT_ID",
    client_secret_name="GOOGLE_CLIENT_SECRET",
    base_scopes=("openid", "email", "profile"),
    extra_auth_params={"access_type": "offline", "include_granted_scopes": "true"},
    setup_url=_GOOGLE_SETUP_URL,
    setup_steps=_GOOGLE_SETUP_STEPS,
    picker_api_key_name="GOOGLE_PICKER_API_KEY",
    picker_app_id_name="GOOGLE_PICKER_APP_ID",
    picker_scope=DRIVE_FILE,
    apps=(GMAIL_APP, CALENDAR_APP, DRIVE_APP, DOCS_APP),
)

PROVIDERS = [GOOGLE_PROVIDER]
