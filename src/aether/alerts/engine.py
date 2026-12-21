"""The deterministic notification path.

An event arrives, code matches it against the armed alerts, and a match
enqueues a sealed candidate. From there the decision to speak is code: quiet
hours hold a low-urgency candidate, a digest-style alert batches, a recent
"told you" folds into the next batch instead of pinging twice, the daily cap
suppresses, and the outbox records sent or failed with a retry time. No
unprompted model turn has to notice anything for a notification to land.

Wording is rendered by code from the candidate's structured fields through
the message catalog. The event's raw text never reaches the sentence, so
content injected into a message cannot become Aether's own words.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from ..config import AppConfig
from ..memory.access import at_revision
from ..memory.timewindow import (
    in_quiet_window,
    local_stamp,
    parse_quiet_hours,
    zone,
)
from ..message_catalog import catalog
from ..origin import TurnOrigin
from ..outbound import is_deliverable
from ..scope import require_access, use_scope
from ..tools.result import ToolOutcome
from .notifications import FAILED, HELD, QUEUED, AlertNotifications, Notification
from .sources import manifest, nearest_alternative
from .spec import (
    DIGEST,
    IMMEDIATE,
    Alert,
    AlertEvent,
    AlertSpec,
    alert_matches,
    event_fields,
    has_criteria,
    normalize_spec,
)
from .store import AlertStore, where_due

log = logging.getLogger("aether.alerts")

Notify = Callable[..., Awaitable[dict[str, str] | None]]
ActionRunner = Callable[[Alert, Any], Awaitable[ToolOutcome]]

# urgency (0-3) on the 0-10 scale the interruption budget already reads
_SALIENCE = {0: 2.0, 1: 4.0, 2: 8.0, 3: 10.0}


def salience_for(urgency: int) -> float:
    return _SALIENCE.get(max(0, min(3, int(urgency))), 2.0)


class AlertEngine:
    """Matching, deciding and delivering — the whole path, one seam."""

    def __init__(
        self,
        *,
        config: AppConfig,
        store: AlertStore,
        notifications: AlertNotifications,
        scheduler: Any = None,
        timezone: str = "UTC",
        clock: Callable[[], datetime] | None = None,
        locale: str = "en",
        source_available: Callable[[str], bool] | None = None,
    ) -> None:
        self._config = config  # THE live object; every gate is read per call
        self._store = store
        self._notifications = notifications
        self._scheduler = scheduler
        self._timezone = timezone
        self._clock = clock or (lambda: datetime.now(UTC))
        self._locale = locale
        self._source_available = source_available
        self._notify: Notify | None = None
        self._run_action: ActionRunner | None = None
        self._wording: Any = None
        self._active: list[Alert] = []
        self._loaded = False
        self._changed = asyncio.Event()
        self._create_lock = asyncio.Lock()
        self._next_due: datetime | None = None

    # -- lifecycle -----------------------------------------------------------

    def attach_notify(self, notify: Notify) -> None:
        """Join the loop's interruption budget after boot builds it."""
        self._notify = notify

    def attach_action_runner(self, run: ActionRunner) -> None:
        """Join the loop's executor — a folded routine still passes the gate."""
        self._run_action = run

    def attach_wording(self, wording: Any) -> None:
        """Join the phrasing seam. Absent or failing, the catalog speaks."""
        self._wording = wording

    async def hold_missed(self) -> None:
        await self._store.hold_missed(self._clock())

    async def refresh(self) -> None:
        self._active = await self._store.list_active()
        self._loaded = True
        self._changed.set()

    async def _ensure_loaded(self) -> None:
        if not self._loaded:
            await self.refresh()

    # -- matching ------------------------------------------------------------

    async def evaluate_event(self, event: Any) -> list[str]:
        """Match one ingested event and queue one candidate per match.

        Returns the titles that matched, so the event's sealed meta can say
        why it mattered. A match never sends words from here; delivery is the
        queue's own job, so a later unprompted turn is not the delivery
        mechanism.
        """
        if not self._config.alerts.enabled:
            return []
        await self._ensure_loaded()
        titles = []
        for alert in self._active:
            if alert.spec.is_reminder or event.id <= alert.last_event_id:
                continue
            if alert_matches(alert.spec, event) and (
                not self._source_available or self._source_available(alert.spec.scope)
            ):
                queued = await self._notifications.enqueue(
                    event_fields(alert.id, event), style=alert.spec.style, alert=alert
                )
                if queued is not None:
                    titles.append(alert.title or self.describe(alert.spec))
                    if alert.spec.action:
                        await self._fire_action(alert, event, queued)
            alert.last_event_id = await self._store.record_event(alert, event.id)
        return titles

    async def _fire_action(self, alert: Alert, event: Any, notification_id: int) -> None:
        if not self._run_action or not await self._notifications.claim_child(
            alert, notification_id, self._clock(), self._config.alerts.action_cooldown_seconds
        ):
            return
        try:
            result = await self._run_action(alert, event)
        except Exception:
            log.exception("alert %s action failed", alert.id)
            result = ToolOutcome.uncertain()
        await self._notifications.finish_child(notification_id, result)
        ran = result.status in ("ok", "empty")
        # the outcome ping is code-rendered, like every other alert sentence;
        # a parked call already has its approval card, so nothing is said here
        if ran and self._notify is not None:
            await self._notify(
                await self._words(self._action_facts(alert, event)) or self.action_note(alert)
            )

    # -- delivery ------------------------------------------------------------

    async def run(self) -> None:
        """One delivery loop. Sleep until the next deadline, edit or background pass."""
        while True:
            self._changed.clear()
            try:
                await self.tick()
                retry = await self._notifications.next_attempt()
                if retry is not None:
                    self._wake_at(retry)
                delay = max(6.0, self._config.db.background_window_minutes * 60)
                if self._next_due is not None:
                    delay = min(delay, max(0.05, (self._next_due - self._clock()).total_seconds()))
            except Exception:
                log.exception("Alert delivery failed, retrying shortly")
                delay = 5.0
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._changed.wait(), timeout=delay)

    def _wake_at(self, moment: datetime) -> None:
        if self._next_due is None or moment < self._next_due:
            self._next_due = moment

    async def tick(self, now: datetime | None = None) -> int:
        """Deliver everything that is due: reminder moments, held batches,
        and failed sends whose retry time arrived. Returns the messages sent."""
        now = now or self._clock()
        await self._ensure_loaded()
        self._next_due = None
        await self._queue_due_reminders(now)
        return await self._deliver_pending(now)

    async def _queue_due_reminders(self, now: datetime) -> None:
        for alert in self._active:
            if alert.status != "active" or not alert.spec.is_reminder:
                continue
            if not where_due(alert, now):
                moment = self._coerce_moment(alert.spec.remind_at)
                if moment is not None:
                    self._wake_at(moment)
                continue
            event = AlertEvent(
                alert_id=alert.id,
                event_id=0,
                source="reminder",
                kind="reminder",
                subject=alert.spec.title,
                summary=alert.spec.title,
                occurred_at=now.isoformat(),
            )
            await self._notifications.enqueue(
                event,
                style=IMMEDIATE,
                alert=alert,
                key=f"reminder:{alert.id}:{alert.spec.remind_at}",
            )

    access = None

    async def _deliver_pending(self, now: datetime) -> int:
        if self.access:
            rev, preferences = await self.access.read()
            with at_revision(rev), use_scope(None, lambda: self.access.current(rev)):
                return await self._deliver_current(now, preferences.connected)
        return await self._deliver_current(now, True)

    async def _deliver_current(self, now: datetime, connected: bool) -> int:
        if self._notify is None:
            return 0
        rows = await self._notifications.pending(now)
        if not rows:
            return 0
        if len(rows) == 50:
            self._changed.set()
        grouped: dict[int, list[Notification]] = {}
        for row in rows:
            grouped.setdefault(row.alert_id, []).append(row)

        cap = self._config.alerts.daily_cap
        day_start, day_end = self._local_day(now)
        used = await self._notifications.sent_between(day_start, day_end)
        sent = 0
        quiet = parse_quiet_hours(self._config.agent.quiet_hours)

        for alert_id, group in grouped.items():
            alert = await self._store.get(alert_id)
            if alert is None or alert.status != "active":
                await self._notifications.mark_suppressed([row.id for row in group], "alert_gone")
                continue
            urgent = max(row.urgent for row in group)
            salience = salience_for(urgent)

            if alert.spec.is_reminder and not where_due(alert, now):
                await self._notifications.mark_suppressed([row.id for row in group], "rescheduled")
                continue
            if used >= cap and not alert.spec.is_reminder:
                await self._notifications.mark_suppressed([row.id for row in group], "daily_cap")
                continue

            if (
                quiet is not None
                and in_quiet_window(quiet, now.astimezone(zone(self._timezone)))
                and salience < self._config.agent.quiet_urgent_salience
            ):
                until = self._quiet_end(now, quiet)
                await self._notifications.mark_held([row.id for row in group], until)
                continue

            wait_until = await self._batch_until(alert, group, now)
            if wait_until is not None:
                await self._notifications.mark_held([row.id for row in group], wait_until)
                continue

            digest = alert.spec.style == DIGEST or len(group) > 1
            text = self._render(alert, group, digest=digest)
            if not alert.spec.is_reminder:
                if not connected:
                    await self._notifications.mark_suppressed(
                        [row.id for row in group], "alert_gone"
                    )
                    continue
                await require_access()
                text = await self._words(self._facts(alert, group, digest=digest)) or text
            ids = [row.id for row in group]
            if not await self._notifications.claim_delivery(alert, ids):
                continue
            await require_access()
            refs = await self._notify(text, urgent=salience, channel=alert.spec.channel)
            if refs and any(refs.get(name) for name in ("telegram", "discord")):
                await self._store.finish_delivery(alert, ids)
                if alert.spec.is_reminder:
                    self._active = [item for item in self._active if item.id != alert.id]
                else:
                    used += len(group)
                sent += 1
                continue
            # nothing landed: retry while the budget allows, then stop
            attempts = max(row.attempts for row in group)
            if attempts + 1 >= self._config.alerts.max_attempts:
                await self._notifications.mark_suppressed(ids, "no_surface")
            else:
                retry = now + timedelta(minutes=self._config.alerts.retry_minutes)
                await self._notifications.mark_failed(ids, next_try_at=retry)
        return sent

    async def _batch_until(
        self, alert: Alert, group: list[Notification], now: datetime
    ) -> datetime | None:
        """When this batch should wait — a digest window, or the tail of a
        recent immediate note for the same alert. None means send now."""
        if alert.spec.is_reminder:
            return None
        if alert.spec.style == DIGEST:
            oldest = min(row.created_at for row in group)
            ready = oldest + timedelta(minutes=self._config.alerts.digest_minutes)
            if now < ready:
                return ready
        last = await self._notifications.last_sent(alert.id)
        if last is not None:
            ready = last + timedelta(hours=self._config.alerts.tell_window_hours)
            if now < ready:
                return ready
        return None

    def _render(self, alert: Alert, group: list[Notification], *, digest: bool) -> str:
        book = catalog(self._locale)
        if alert.spec.is_reminder:
            return book.render(
                "alerts.reminder_note",
                title=alert.title or book.render("alerts.fallback_reminder"),
            )
        title = alert.title or book.render("alerts.fallback_alert")
        if digest:
            lines = [self._detail(row.event) for row in group[:20]]
            return (
                book.render("alerts.digest", title=title, count=len(group))
                + "\n"
                + "\n".join(lines)
            )
        return book.render("alerts.note", title=title, detail=self._detail(group[0].event))

    def _detail(self, event: AlertEvent) -> str:
        source = self._source_label(event.source)
        text = (
            event.subject
            or event.summary
            or event.kind
            or catalog(self._locale).render("alerts.fallback_detail")
        )
        if event.sender:
            return catalog(self._locale).render(
                "alerts.detail_from", source=source, sender=event.sender, detail=text
            )
        return catalog(self._locale).render("alerts.detail", source=source, detail=text)

    def _source_label(self, source: str) -> str:
        scope = manifest().by_key(source)
        if scope is not None:
            return scope.label
        return (source or "Aether").replace("_", " ").capitalize()

    # -- wording -------------------------------------------------------------

    async def _words(self, facts: dict[str, Any]) -> str | None:
        """The model's phrasing, or None when it is absent or unusable.

        Only the words ride this seam. The engine has already decided to
        send; a failure here falls back to the catalog sentence and never
        changes the decision.
        """
        if self._wording is None:
            return None
        try:
            words = await self._wording.compose(facts)
        except Exception:
            log.warning("alert wording failed — using the catalog sentence", exc_info=True)
            return None
        # a blank or placeholder answer is not words a person can read; the
        # catalog sentence takes over rather than sending nothing useful
        return words.strip() if is_deliverable(words) else None

    def _facts(self, alert: Alert, group: list[Notification], *, digest: bool) -> dict[str, Any]:
        """The sealed-down ground truth a phrasing pass is allowed to see."""
        book = catalog(self._locale)
        facts: dict[str, Any] = {
            "kind": "reminder" if alert.spec.is_reminder else "alert",
            "title": alert.title
            or book.render(
                "alerts.fallback_reminder" if alert.spec.is_reminder else "alerts.fallback_alert"
            ),
            "digest": digest,
            "count": len(group),
        }
        if alert.spec.is_reminder:
            facts["when"] = self.when(alert.spec)
            return facts
        facts["source"] = self._source_label(group[0].event.source)
        facts["items"] = [
            {
                "sender": row.event.sender,
                "subject": row.event.subject,
                "summary": row.event.summary,
            }
            for row in group[:20]
        ]
        return facts

    def _action_facts(self, alert: Alert, event: Any) -> dict[str, Any]:
        fields = event_fields(alert.id, event)
        return {
            "kind": "action",
            "title": alert.title or catalog(self._locale).render("alerts.fallback_alert"),
            "source": self._source_label(fields.source),
            "items": [
                {
                    "sender": fields.sender,
                    "subject": fields.subject,
                    "summary": fields.summary,
                }
            ],
            "count": 1,
            "digest": False,
        }

    # -- rendering for tools and the panel ------------------------------------

    def describe(self, spec: AlertSpec) -> str:
        """A condition in plain words, assembled from catalog pieces."""
        book = catalog(self._locale)
        parts: list[str] = []
        scope = manifest().by_key(spec.scope)
        if spec.scope and (scope is not None or spec.scope != "*"):
            parts.append(
                book.render(
                    "alerts.condition_scope",
                    label=scope.label if scope is not None else spec.scope,
                )
            )
        if spec.event:
            parts.append(
                book.render(
                    "alerts.condition_event",
                    event=manifest().label_for_kind(spec.event),
                )
            )
        if spec.sender:
            parts.append(book.render("alerts.condition_sender", sender=spec.sender))
        if spec.contains:
            parts.append(book.render("alerts.condition_contains", words=spec.contains))
        elif spec.description:
            parts.append(book.render("alerts.condition_contains", words=spec.description))
        if not parts:
            return book.render("alerts.condition_scope", label=book.render("alerts.anything"))
        return ", ".join(parts)

    def when(self, spec: AlertSpec) -> str:
        moment = self._coerce_moment(spec.remind_at)
        if moment is None:
            return spec.remind_at
        return local_stamp(moment, self._timezone)

    def confirmation(self, action: str, alert: Alert) -> str:
        """The sentence the stored record earns — never a claim about a
        write that did not happen."""
        book = catalog(self._locale)
        title = alert.title or (
            book.render("alerts.fallback_reminder")
            if alert.spec.is_reminder
            else book.render("alerts.fallback_alert")
        )
        if action == "created":
            if alert.spec.is_reminder:
                return book.render("alerts.set_reminder", title=title, when=self.when(alert.spec))
            return book.render("alerts.set", title=title, condition=self.describe(alert.spec))
        if action == "updated":
            if alert.spec.is_reminder:
                return book.render(
                    "alerts.updated_reminder", title=title, when=self.when(alert.spec)
                )
            return book.render("alerts.updated", title=title, condition=self.describe(alert.spec))
        if action == "paused":
            return book.render("alerts.paused", title=title)
        if action == "resumed":
            return book.render("alerts.resumed", title=title)
        return book.render("alerts.removed", title=title)

    def refusal(self, key: str, **params: Any) -> str:
        return catalog(self._locale).render(key, **params)

    def action_note(self, alert: Alert) -> str:
        """The sentence a folded action's success earns — code, not model."""
        book = catalog(self._locale)
        return book.render(
            "alerts.action_note",
            title=alert.title or book.render("alerts.fallback_alert"),
        )

    async def get(self, alert_id: int) -> Alert | None:
        return await self._store.get(alert_id)

    async def resolve(self, ref: str) -> Alert | None:
        return await self._store.resolve(ref)

    async def cancel(self, ref: str, origin: TurnOrigin) -> ToolOutcome:
        if ref.startswith("job-"):
            if self._scheduler is None:
                return ToolOutcome.unavailable("Scheduled actions are unavailable.")
            return await self._scheduler.cancel(ref, origin)
        result = await self._store.cancel(ref, origin)
        if not result.is_error:
            await self.refresh()
        return result

    async def sections(self) -> ToolOutcome:
        items = []
        try:
            for row in await self._store.list(limit=None):
                spec = row.spec
                items.append(
                    {
                        "kind": spec.kind,
                        "ref": row.ref,
                        "title": row.title,
                        "state": row.status,
                        "condition_or_time": self.when(spec)
                        if spec.is_reminder
                        else self.describe(spec),
                        "permitted_changes": [
                            "cancel",
                            "pause" if row.status == "active" else "resume",
                            "edit",
                            "delete",
                        ]
                        if row.status in ("active", "paused")
                        else ["cancel", "delete"]
                        if row.status == "review"
                        else ["delete"],
                        "action_review": bool(spec.action and not spec.target_revision),
                    }
                )
            if self._scheduler:
                for job in await self._scheduler.list(limit=None):
                    items.append(
                        {
                            "kind": "job",
                            "ref": job.ref,
                            "title": job.label,
                            "state": job.status,
                            "condition_or_time": local_stamp(job.run_at, self._timezone),
                            "permitted_changes": ["cancel"]
                            if job.status in ("pending", "waiting", "review")
                            else [],
                        }
                    )
        except Exception:
            log.exception("Could not load all time-based work")
            return ToolOutcome(
                "partial",
                "Some items could not be loaded.",
                {"items": items},
                code="incomplete_read",
            )
        if not items:
            return ToolOutcome.empty(self.refusal("alerts.list_empty"), items=[])
        return ToolOutcome.ok("Current alerts, reminders and scheduled actions.", items=items)

    # -- mutations -----------------------------------------------------------

    def prepare(self, spec: AlertSpec) -> AlertSpec | ToolOutcome:
        """Validate a spec against the manifest and the clock.

        Returns the normalized spec, or the catalog sentence explaining why
        it cannot be armed — an unsupported scope with the nearest working
        alternative, a reminder with no usable moment, or an alert with no
        condition.
        """
        spec = normalize_spec(spec)
        if spec.is_reminder:
            if (
                spec.scope
                or spec.event
                or spec.sender
                or spec.contains
                or spec.action
                or spec.style != IMMEDIATE
            ):
                return ToolOutcome.refused("A reminder only needs a title and time.")
            moment = self._reminder_time(spec.remind_at)
            if moment is None or moment <= self._clock():
                return ToolOutcome.refused(self.refusal("alerts.reminder_needs_time"))
            spec = replace(spec, remind_at=moment.isoformat(), style=IMMEDIATE)
            return spec
        if spec.remind_at:
            return ToolOutcome.refused("Use a reminder for a time.")
        if spec.scope:
            scope = manifest().by_key(spec.scope)
            if (
                scope
                and scope.supports_events
                and self._source_available
                and not self._source_available(spec.scope)
            ):
                return ToolOutcome.unavailable(f"Connect {scope.label} before setting this alert.")
            if scope and spec.event and spec.event not in scope.event_kinds:
                return ToolOutcome.refused("Choose an event from the selected source.")
            if scope is None:
                return ToolOutcome.refused(self.refusal("alerts.scope_unknown", scope=spec.scope))
            if not scope.supports_events:
                text = self.refusal("alerts.scope_unsupported", label=scope.label)
                alternative = nearest_alternative(spec.scope)
                if alternative is not None and (
                    not self._source_available or self._source_available(alternative.key)
                ):
                    text += self.refusal("alerts.scope_alternative", label=alternative.label)
                else:
                    text += self.refusal("alerts.scope_no_alternative", label=scope.label)
                return ToolOutcome.refused(text)
        if not self._config.alerts.enabled:
            return ToolOutcome.unavailable("Enable alerts before setting a watch.")
        if not spec.scope or not has_criteria(spec):
            return ToolOutcome.refused(self.refusal("alerts.needs_condition"))
        return spec

    async def create(self, spec: AlertSpec, origin: TurnOrigin) -> ToolOutcome:
        ready = self.prepare(spec)
        if isinstance(ready, ToolOutcome):
            return ready
        async with self._create_lock:
            made = await self._store.create(spec=ready, origin=origin)
            if made is None:
                return ToolOutcome.refused(self.refusal("alerts.refused"))
            await self.refresh()
        return ToolOutcome.confirmed(
            self.confirmation("created", made),
            alert_id=made.id,
            ref=made.ref,
            kind=made.spec.kind,
            state=made.status,
            condition_or_time=self.when(made.spec)
            if made.spec.is_reminder
            else self.describe(made.spec),
        )

    async def update(
        self,
        alert_id: int,
        spec: AlertSpec,
        origin: TurnOrigin,
        *,
        enabled: bool | None = None,
        revision: str | None = None,
        changed_fields: list[str] | None = None,
    ) -> ToolOutcome:
        if await self._store.get(alert_id) is None:
            return ToolOutcome.refused(self.refusal("alerts.not_found"))
        ready = self.prepare(spec)
        if isinstance(ready, ToolOutcome):
            return ready
        updated = await self._store.update(
            alert_id, spec=ready, origin=origin, enabled=enabled, revision=revision
        )
        if updated is None:
            return ToolOutcome.refused(self.refusal("alerts.refused"))
        await self.refresh()
        return ToolOutcome.confirmed(
            self.confirmation("updated", updated),
            alert_id=updated.id,
            ref=updated.ref,
            state=updated.status,
            changed_fields=changed_fields or [],
        )

    async def set_enabled(
        self, alert_id: int, enabled: bool, origin: TurnOrigin, *, revision: str | None = None
    ) -> ToolOutcome:
        if await self._store.get(alert_id) is None:
            return ToolOutcome.refused(self.refusal("alerts.not_found"))
        changed = await self._store.set_enabled(alert_id, enabled, origin=origin, revision=revision)
        if changed is None:
            return ToolOutcome.refused(self.refusal("alerts.refused"))
        await self.refresh()
        return ToolOutcome.confirmed(
            self.confirmation("resumed" if enabled else "paused", changed), alert_id=changed.id
        )

    async def remove(
        self, alert_id: int, origin: TurnOrigin, *, revision: str | None = None
    ) -> ToolOutcome:
        existing = await self._store.get(alert_id)
        if existing is None:
            return ToolOutcome.refused(self.refusal("alerts.not_found"))
        removed = await self._store.delete(alert_id, origin=origin, revision=revision)
        if not removed:
            return ToolOutcome.refused(self.refusal("alerts.refused"))
        await self.refresh()
        return ToolOutcome.confirmed(
            self.confirmation("removed", existing),
            alert_id=existing.id,
            ref=existing.ref,
            removed_kind=existing.spec.kind,
        )

    # -- clock helpers -------------------------------------------------------

    def _local_day(self, now: datetime) -> tuple[datetime, datetime]:
        local = now.astimezone(zone(self._timezone))
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        return start.astimezone(UTC), end.astimezone(UTC)

    def _reminder_time(self, value: str) -> datetime | None:
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            return None
        return moment.astimezone(UTC) if moment.tzinfo else None

    def _coerce_moment(self, value: str) -> datetime | None:
        raw = (value or "").strip()
        if not raw:
            return None
        try:
            moment = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=zone(self._timezone))
        return moment.astimezone(UTC)

    def _quiet_end(self, now: datetime, window: tuple[int, int]) -> datetime:
        local = now.astimezone(zone(self._timezone))
        hour, minute = divmod(window[1], 60)
        end = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if end <= local:
            end += timedelta(days=1)
        return end.astimezone(UTC)


def notification_statuses() -> tuple[str, ...]:
    """The vocabulary the panel renders — no free text in the column."""
    return (QUEUED, HELD, FAILED)
