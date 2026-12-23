"""Private, live review of panel objectives. Never enqueue rendered brief text."""

import hashlib
import secrets
from datetime import UTC, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field

from ..counters import DailyCounters, today
from ..memory import delegation, handoffs
from ..memory.storage import (
    attention_promises,
    attention_state,
    attention_work,
    event_announced,
    save_attention,
)
from ..memory.timewindow import in_quiet_window, parse_quiet_hours
from ..memory.work import PANEL
from ..scope import AccessChanged, in_model_context, owner_source, use_scope

KINDS = {
    "decision": "Blocked checks",
    "deadline": "Approaching deadlines",
    "promise": "Linked promises",
    "update": "Work updates",
}
MAX_MARKS = 256


class ReviewChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    action: Literal["observe", "adjust", "off", "seen", "dismiss", "snooze", "mute", "restore"]
    version: str = Field(max_length=64)
    target: str = Field(default="", max_length=64)
    daily: bool = False
    interrupt: bool = False
    hour: int = Field(default=9, ge=0, le=23)


def destination_token(binding):
    return hashlib.sha256(binding.encode()).hexdigest()


def choices(store):
    return handoffs.routes(PANEL, store.endpoints() if store.endpoints else {})


def label(kind, state):
    counts = state.get("feedback", {}).get(kind, {})
    return {
        "kind": kind,
        "plain": KINDS[kind],
        "muted": counts.get("muted", False),
        "dismissed": counts.get("dismissed", 0),
        "sent": counts.get("sent", 0),
        "snoozed": counts.get("snoozed", 0),
    }


def describe(state, rev, routes, items, available, timezone):
    endpoint = state.get("endpoint", "")
    linked = bool(endpoint and routes.get(endpoint, ("",))[0] == state["binding"])
    return {
        "version": f"{rev}:{state.get('version', '')}",
        "enabled": bool(state),
        "available": available,
        "timezone": timezone,
        "hour": state.get("hour", 9),
        "daily": bool(linked and state["daily"]),
        "interrupt": bool(linked and state["interrupt"]),
        "disconnected": bool(endpoint and not linked),
        "destinations": [
            {
                "target": destination_token(binding),
                "plain": text,
                "selected": linked and endpoint == name,
            }
            for name, (binding, text) in routes.items()
        ],
        "kinds": [label(k, state) for k in KINDS] if state else [],
        "full": len(state.get("marks", {})) >= MAX_MARKS,
        "items": [
            {k: v for k, v in item.items() if k not in ("priority", "eligible")}
            for item in items
            if not item.get("hidden")
        ],
    }


def change(state, edit, items, routes, now):
    if edit.action == "off":
        state.clear()
        return
    if edit.action == "observe" and not state:
        state.update(marks={}, feedback={}, hour=9, daily=False, interrupt=False)
    elif not state:
        raise AccessChanged
    elif edit.action == "adjust":
        destination = next(
            (
                (name, binding)
                for name, (binding, _) in routes.items()
                if destination_token(binding) == edit.target
            ),
            None,
        )
        if (edit.interrupt or edit.daily) and not destination:
            raise AccessChanged
        endpoint, binding = destination if edit.daily or edit.interrupt else ("", "")
        state.update(
            hour=edit.hour,
            daily=edit.daily,
            interrupt=edit.interrupt,
            endpoint=endpoint,
            binding=binding,
        )
    elif edit.action in ("mute", "restore") and edit.target in KINDS:
        counts = state["feedback"].setdefault(edit.target, {})
        counts["muted"] = edit.action == "mute"
        counts["streak"] = 0
    elif edit.action in ("seen", "dismiss", "snooze"):
        item = next((i for i in items if i["target"] == edit.target and not i.get("hidden")), None)
        if not item or (edit.target not in state["marks"] and len(state["marks"]) >= MAX_MARKS):
            raise AccessChanged
        mark = state["marks"].setdefault(edit.target, {})
        counts = state["feedback"].setdefault(item["kind"], {})
        if edit.action == "snooze":
            mark["until"] = int(now.timestamp()) + 3600
            counts["snoozed"] = counts.get("snoozed", 0) + 1
        else:
            mark["closed"] = True
            if edit.action == "dismiss":
                counts["dismissed"] = counts.get("dismissed", 0) + 1
                counts["streak"] = counts.get("streak", 0) + 1
                if counts["streak"] >= 2:
                    counts["muted"] = True
            else:
                counts["streak"] = 0
    else:
        raise AccessChanged
    state["version"] = secrets.token_hex(12)


async def collect(conn, store, state, rev, now, connected):
    items = []
    linked = {}

    def add(key, kind, title, plain, priority, eligible=True):
        # Material versions only. Renaming or linking another file isn't progress.
        token = hashlib.sha256(f"{kind}:{key}".encode()).hexdigest()
        mark = state["marks"].get(token, {})
        hidden = bool(mark.get("closed") or mark.get("until", 0) > now.timestamp())
        notice = mark.get("notice")
        items.append(
            {
                "target": token,
                "kind": kind,
                "title": title,
                "plain": plain,
                "priority": priority,
                "eligible": eligible and not state["feedback"].get(kind, {}).get("muted"),
                "hidden": hidden,
                "queue_only": not eligible,
                "notified": notice == "sent",
                "uncertain": notice == "reserved",
                "brief": mark.get("brief") == today(now),
            }
        )

    for row in await attention_work(conn, store):
        key = row["id"]
        body = store.decode(row, PANEL)
        title = body["title"]
        for kind, ref in body["links"]:
            if kind == "commitment":
                linked.setdefault(ref, title)
        if row["status"] == "waiting":
            add(
                f"{key}:{body.get('waiting_since', 0)}",
                "update",
                title,
                "Waiting: " + body["blocker"],
                2,
            )
            continue
        plan = body.get("delegation")
        if (
            not plan
            or not delegation.available(store)
            or plan["access"] != rev
            or plan["binding"] != PANEL
        ):
            continue
        if plan["state"] not in (
            "ready",
            "review",
            "complete",
            "mismatch",
            "failed",
            "uncertain",
            "partial",
            "pending",
            "missing",
            "blocked",
        ):
            continue
        try:
            _, version = delegation.source(body, plan, rev)
        except AccessChanged:
            continue
        if plan["digest"] != version["digest"]:
            continue
        remaining = plan["expires"] - now.timestamp()
        step = f"{key}:{plan['revision']}"
        if plan["state"] == "ready":
            if 0 < remaining <= 7200:
                add(
                    step,
                    "deadline",
                    title,
                    "Checks are still queued with two hours or less left.",
                    1,
                )
        elif plan["state"] == "review" and remaining <= 0:
            continue
        elif plan["state"] == "complete":
            add(step, "update", title, delegation.MESSAGES["complete"], 3)
        else:
            add(step, "decision", title, delegation.MESSAGES[plan["state"]], 0)

    sources = set(connected()) if linked else set()
    for row in await attention_promises(conn, linked):
        event = row["source_event_id"]
        meta = store.cipher.decrypt_json(row["meta_enc"], f"events:meta_enc:{event}")
        if (
            (meta.get("extra") or {}).get("imported")
            or meta.get("source") not in sources
            or not owner_source(meta.get("source"), meta.get("kind"))
            or (meta.get("extra") or {}).get("scope")
        ):
            continue
        promise = store.cipher.decrypt_json(row["body_enc"], f"commitments:body_enc:{row['id']}")
        due = promise.get("due_at")
        text = promise["text"]
        # Existing reminders own dated promises, including held and retrying
        # leads. Event alerts and follow-up skills also outrank a suggestion.
        eligible = not (
            due or row["alerted"] or row["reminded"] or "followups" in store.config.proactive.skills
        )
        if due:
            when = datetime.fromisoformat(due).astimezone(now.tzinfo)
            if when > now + timedelta(days=1):
                continue
            text = f"Due {when:%b %d, %H:%M %Z}: {text}"
        add(
            row["id"],
            "deadline" if due else "promise",
            linked[row["id"]],
            text,
            1 if due else 4,
            eligible,
        )
    return sorted(items, key=lambda i: i["priority"])


class Attention:
    def __init__(self, store, send, *, connected, clock=lambda: datetime.now(UTC)):
        self.connected = connected
        self.store = store
        self.config = store.config
        self.send = send
        self.clock = clock

    def available(self, rev, prefs):
        return bool(
            self.store.enabled
            and rev
            and prefs.allows("delegation")
            and self.config.continuity_ceiling == "delegation"
            and self.config.proactive.enabled
        )

    async def quiet_suggestion(self, event_id):
        """Only optional suggestions yield to alert delivery or review mode.

        A confirmed action, an approval or an explicit reminder is never a
        suggestion. Leave routine findings in Tasks while review is enabled.
        """
        access = self.store.access
        async with access.pool.acquire() as conn, conn.transaction():
            rev, prefs = await access.read(conn)
            if not prefs.allows("delegation"):
                return prefs.restricted
            return (
                not self.available(rev, prefs)
                or bool(await attention_state(conn, self.store.cipher, rev))
                or await event_announced(conn, event_id)
            )

    async def review(self, edit=None):
        if in_model_context():
            raise AccessChanged
        store = self.store
        async with store.access.pool.acquire() as conn, conn.transaction():
            rev, prefs = await store.access.read(conn)
            state = await attention_state(conn, store.cipher, rev)
            available = self.available(rev, prefs)
            zone = self.config.memory.default_timezone
            now = (
                self.clock().astimezone(ZoneInfo(zone))
                if available and (not edit or edit.action != "off")
                else self.clock()
            )
            routes = choices(store) if available and (not edit or edit.action != "off") else {}
            items = (
                await collect(conn, store, state, rev, now, self.connected)
                if available
                and state
                and (not edit or edit.action in ("seen", "dismiss", "snooze"))
                else []
            )
            if edit:
                if edit.version != f"{rev}:{state.get('version', '')}" or (
                    not available and edit.action != "off"
                ):
                    raise AccessChanged
                change(state, edit, items, routes, now)
                await save_attention(conn, store.cipher, rev, state)
                items = await collect(conn, store, state, rev, now, self.connected) if state else []
            result = describe(state, rev, routes, items, available, zone)
        if not await store.access.current(rev) or (
            available and not self.available(rev, prefs) and (not edit or edit.action != "off")
        ):
            raise AccessChanged
        return result

    def ready(self, state, now):
        quiet = self.config.agent.quiet_hours
        window = parse_quiet_hours(quiet)
        return bool(
            state.get("endpoint")
            and (not quiet or window)
            and not in_quiet_window(window, now)
            and choices(self.store).get(state["endpoint"], ("",))[0] == state["binding"]
        )

    async def tick(self):
        store = self.store
        async with store.access.pool.acquire() as conn, conn.transaction():
            rev, prefs = await store.access.read(conn)
            if not self.available(rev, prefs):
                return
            state = await attention_state(conn, store.cipher, rev)
            if not state.get("endpoint") or self.config.proactive.notify_daily_cap <= 0:
                return
            now = self.clock().astimezone(ZoneInfo(self.config.memory.default_timezone))
            if not self.ready(state, now):
                return
            day = today(now)
            daily = state["daily"] and now.hour >= state["hour"] and state.get("last") != day
            if not daily and not state["interrupt"]:
                return
            if (
                await DailyCounters(conn).value(day, "notifications")
                >= self.config.proactive.notify_daily_cap
            ):
                return
            items = await collect(conn, store, state, rev, now, self.connected)
            batch = [
                i
                for i in items
                if i["eligible"]
                and not i["hidden"]
                and not i["notified"]
                and not i["uncertain"]
                and (daily or i["priority"] < 2)
            ]
            # Never evict receipts or let a long queue starve the top decision.
            room = MAX_MARKS - len(state["marks"])
            selected = []
            for item in batch:
                if item["target"] not in state["marks"]:
                    if not room:
                        continue
                    room -= 1
                selected.append(item)
            batch = selected
            if not batch:
                return
            if not await DailyCounters(conn).reserve(
                day, "notifications", self.config.proactive.notify_daily_cap
            ):
                return
            if daily:
                state["last"] = day
            claim = secrets.token_hex(12)
            for i in batch:
                state["marks"].setdefault(i["target"], {}).update(notice="reserved", claim=claim)
            await save_attention(conn, store.cipher, rev, state)
            endpoint = state["endpoint"]
            scope = store.endpoints()[endpoint][0]

        async def current():
            async with store.access.pool.acquire() as conn, conn.transaction():
                live, preferences = await store.access.read(conn)
                if live != rev or not self.available(live, preferences):
                    return False
                latest = await attention_state(conn, store.cipher, rev)
                moment = self.clock().astimezone(ZoneInfo(self.config.memory.default_timezone))
                if (
                    latest.get("version") != state["version"]
                    or today(moment) != day
                    or self.config.proactive.notify_daily_cap <= 0
                ):
                    return False
                if (
                    await DailyCounters(conn).value(day, "notifications")
                    > self.config.proactive.notify_daily_cap
                ):
                    return False
                active = {
                    i["target"]
                    for i in await collect(conn, store, latest, rev, moment, self.connected)
                    if i["eligible"] and not i["hidden"]
                }
                return all(i["target"] in active for i in batch) and self.ready(latest, moment)

        # One receipt path only. A crash or missing acknowledgement leaves a
        # reservation for inspection, never an automatic second external send.
        reason = (
            "Your private daily brief is ready."
            if daily
            else (
                "A draft check needs a decision."
                if batch[0]["kind"] == "decision"
                else "A check is nearing its time limit."
            )
        )
        if daily and batch[0]["priority"] < 2:
            reason += " A decision or deadline needs attention."
        with use_scope(scope, current):
            refs = await self.send(
                reason + " Open Tasks to review, snooze or mute notices.",
                only={endpoint},
                record=False,
                private_recall=True,
            )
        if not refs or not refs.get(endpoint):
            return
        async with store.access.pool.acquire() as conn, conn.transaction():
            if (await store.access.read(conn))[0] != rev:
                return
            latest = await attention_state(conn, store.cipher, rev)
            for i in batch:
                mark = latest.get("marks", {}).get(i["target"], {})
                if mark.get("claim") != claim:
                    continue
                mark.pop("claim")
                mark["notice"] = "sent"
                if daily:
                    mark["brief"] = day
                counts = latest["feedback"].setdefault(i["kind"], {})
                counts["sent"] = counts.get("sent", 0) + 1
            await save_attention(conn, store.cipher, rev, latest)
