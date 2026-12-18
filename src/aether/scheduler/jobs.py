"""Durable scheduled calls. Missed or unbound work waits for owner review."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import asyncpg

from ..authz.audit import AuditLog
from ..llm.types import ToolResult
from ..memory.crypto import Cipher
from ..origin import TurnOrigin
from ..tools.result import ToolOutcome

log = logging.getLogger("aether.scheduler")

# status values
PENDING = "pending"
RUNNING = "running"
DONE = "done"
FAILED = "failed"

ActionRunner = Callable[["ScheduledAction"], Awaitable[ToolResult | ToolOutcome | str]]


def _aad(action_id: int) -> str:
    return f"scheduled_actions:payload_enc:{action_id}"


@dataclass
class ScheduledAction:
    id: int
    label: str
    run_at: datetime
    status: str
    payload: dict[str, Any]  # decrypted
    created_at: datetime
    revision: str = ""
    approval_id: int | None = None
    operation_id: str | None = None
    missed: bool = False

    @property
    def ref(self) -> str:
        return f"job-{self.revision}"


class Scheduler:
    """Database-backed store for scheduled actions."""

    def __init__(
        self,
        pool: asyncpg.Pool,
        cipher: Cipher,
        audit: AuditLog,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._clock = clock or (lambda: datetime.now(UTC))
        self._pool = pool
        self._cipher = cipher
        self._audit = audit
        # the earliest pending run time, kept current by create/claim — the
        # 20-second worker asks a datetime instead of the database when
        # nothing can be due
        self._next_due: datetime | None = None
        self._schedule_loaded = False

    async def create(
        self, *, label: str, run_at: datetime, payload: dict[str, Any], actor: str = "agent"
    ) -> ScheduledAction:
        """Persist one action. The row exists the moment this returns —
        a crash between here and fire time loses nothing."""
        if run_at.tzinfo is None:
            raise ValueError("A scheduled time requires a UTC offset.")
        async with self._pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "INSERT INTO scheduled_actions (status, payload_enc, key_version)"
                " VALUES ('pending', $1, $2) RETURNING id, revision, created_at",
                b"",  # placeholder until the id exists; replaced below, same transaction
                self._cipher.key_id,
            )
            action_id = row["id"]
            blob = self._cipher.encrypt_json(payload, aad=_aad(action_id))
            meta_blob = self._cipher.encrypt_json(
                {"label": label, "run_at": run_at.isoformat()},
                aad=f"scheduled_actions:meta_enc:{action_id}",
            )
            await conn.execute(
                "UPDATE scheduled_actions SET payload_enc = $1, meta_enc = $2 WHERE id = $3",
                blob,
                meta_blob,
                action_id,
            )
            pending = await self._audit.enqueue(
                conn,
                actor=actor,
                tool_name="schedule_action",
                decision="info",
                params={"label": label, "run_at": run_at.isoformat()},
                outcome="action scheduled",
            )
        await self._audit.append(pending_id=pending)
        if self._next_due is None or run_at < self._next_due:
            self._next_due = run_at
        return ScheduledAction(
            id=action_id,
            label=label,
            run_at=run_at,
            status=PENDING,
            payload=dict(payload),
            created_at=row["created_at"],
            revision=str(row["revision"]),
        )

    async def get(self, action_id: int) -> ScheduledAction | None:
        row = await self._pool.fetchrow(
            "SELECT id, revision, approval_id, operation_id, meta_enc, status, payload_enc, created_at"
            " FROM scheduled_actions WHERE id = $1",
            action_id,
        )
        return self._to_action(row) if row else None

    async def claim_due(self, limit: int = 20) -> list[ScheduledAction]:
        """Pick the due pending rows in memory, then claim them atomically.
        The run time lives in the sealed meta, so SQL cannot order by it;
        the pending set is small enough to decrypt, and the claim still
        flips status in the same statement that selects the rows. When the
        in-memory schedule says nothing can be due, this costs no query."""
        now = self._clock()
        if self._schedule_loaded and (self._next_due is None or now < self._next_due):
            return []
        rows = await self._pool.fetch(
            "SELECT id, revision, approval_id, operation_id, meta_enc, status, payload_enc, created_at"
            " FROM scheduled_actions WHERE status IN ('pending','review')"
        )
        pending: list[tuple[datetime, int]] = []
        for row in rows:
            action = self._to_action(row)
            pending.append((action.run_at, action.id))
        due = sorted((pair for pair in pending if pair[0] <= now), key=lambda pair: pair[0])
        ids = [action_id for _, action_id in due[:limit]]
        self._schedule_loaded = True
        if not ids:
            self._next_due = min(pending)[0] if pending else None
            return []
        claimed = await self._pool.fetch(
            "WITH due AS (SELECT id,status FROM scheduled_actions WHERE id=ANY($1::bigint[])"
            " AND status IN ('pending','review') FOR UPDATE)"
            " UPDATE scheduled_actions AS job SET status='running' FROM due WHERE job.id=due.id"
            " RETURNING job.*, due.status='review' AS missed",
            ids,
        )
        claimed_ids = {action_id for _, action_id in due[:limit]}
        remaining = [pair for pair in pending if pair[1] not in claimed_ids]
        self._next_due = min(remaining)[0] if remaining else None
        return [self._to_action(r) for r in claimed]

    async def overdue_pending(self) -> list[ScheduledAction]:
        """Return missed jobs for review on startup."""
        now = self._clock()
        rows = await self._pool.fetch(
            "SELECT id, revision, approval_id, operation_id, meta_enc, status, payload_enc, created_at"
            " FROM scheduled_actions WHERE status IN ('pending','review')"
        )
        actions = [self._to_action(row) for row in rows]
        self._schedule_loaded = True
        self._next_due = min((action.run_at for action in actions), default=None)
        actions = [
            action for action in actions if action.run_at <= now and action.status == PENDING
        ]
        actions.sort(key=lambda action: action.run_at)
        for action in actions:
            await self.hold(action.id)
        return actions

    async def hold(self, action_id: int) -> None:
        await self._pool.execute(
            "UPDATE scheduled_actions SET status='review' WHERE id=$1 AND status='pending'",
            action_id,
        )

    async def cancel(self, ref: str, origin: TurnOrigin) -> ToolOutcome:
        if not origin.may_mutate:
            return ToolOutcome.refused("Only the owner can cancel this.")
        async with self._pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT id,status,approval_id FROM scheduled_actions WHERE 'job-'||revision::text=$1 FOR UPDATE",
                ref,
            )
            if not row:
                return ToolOutcome(
                    "refused", "Select a current scheduled action.", code="not_found"
                )
            state = row["status"]
            if state not in ("pending", "waiting", "review", "cancelled"):
                return ToolOutcome.refused(
                    "This action has already started. Check its status.",
                    state=state,
                    underway=state in ("running", "executing"),
                )
            if state != "cancelled":
                await conn.execute(
                    "UPDATE scheduled_actions SET status='cancelled' WHERE id=$1", row["id"]
                )
                pending = await self._audit.enqueue(
                    conn,
                    actor="owner",
                    tool_name="schedule_action",
                    decision="info",
                    params={"job_id": row["id"]},
                    outcome="scheduled action cancelled",
                )
        if state != "cancelled":
            if row["approval_id"]:
                await self._pool.execute(
                    "UPDATE pending_approvals SET status='failed' WHERE id=$1 AND status='pending'",
                    row["approval_id"],
                )
            await self._audit.append(pending_id=pending)
        return ToolOutcome.confirmed(
            "Cancelled.", ref=ref, state="cancelled", changed=state != "cancelled", underway=False
        )

    async def mark(
        self,
        action_id: int,
        status: str,
        result_digest: str = "",
        *,
        operation_id: str | None = None,
        approval_id: int | None = None,
    ) -> None:
        await self._pool.execute(
            "UPDATE scheduled_actions SET status = $1, result_digest = $2,operation_id=$4,approval_id=$5 WHERE id = $3 AND status='running'",
            status,
            result_digest,
            action_id,
            operation_id,
            approval_id,
        )

    async def list(self, limit: int | None = 50, offset: int = 0) -> list[ScheduledAction]:
        """Newest first, any status — the web panel's view."""
        rows = await self._pool.fetch(
            "SELECT id, revision, approval_id, operation_id, meta_enc, status, payload_enc, created_at"
            " FROM scheduled_actions ORDER BY id DESC LIMIT $1 OFFSET $2",
            limit,
            max(0, offset),
        )
        return [self._to_action(r) for r in rows]

    def _to_action(self, row: asyncpg.Record) -> ScheduledAction:
        payload = self._cipher.decrypt_json(row["payload_enc"], aad=_aad(row["id"]))
        label, run_at = "", row["created_at"]
        blob = row.get("meta_enc")
        if blob:
            try:
                meta = self._cipher.decrypt_json(
                    blob, aad=f"scheduled_actions:meta_enc:{row['id']}"
                )
                label = str(meta.get("label", ""))
                run_at = datetime.fromisoformat(str(meta.get("run_at", row["created_at"])))
                if run_at.tzinfo is None:
                    run_at = run_at.replace(tzinfo=UTC)
            except Exception:
                log.warning("scheduled action %s meta undecryptable — treated as empty", row["id"])
        return ScheduledAction(
            id=row["id"],
            label=label,
            run_at=run_at,
            status=row["status"],
            payload=payload,
            revision=str(row["revision"]),
            approval_id=row["approval_id"],
            operation_id=row["operation_id"],
            missed=row.get("missed", False),
            created_at=row["created_at"],
        )


async def process_due(scheduler: Scheduler, run: ActionRunner) -> int:
    """Claim and run everything due. Failures are recorded per action and
    never raised — one broken action can't stop the others."""
    ran = 0
    for action in await scheduler.claim_due():
        outcome = None
        try:
            result = await run(action)
            outcome = (
                result.outcome if isinstance(result, ToolResult) else ToolOutcome.coerce(result)
            )
            status = {
                "ok": DONE,
                "empty": DONE,
                "pending": "waiting",
                "uncertain": "uncertain",
                "partial": "partial",
            }.get(outcome.status, FAILED)
            text = outcome.message
        except Exception as exc:
            log.warning("scheduled action %d raised", action.id)
            status, text = FAILED, str(exc)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        links = {}
        if outcome and (outcome.operation_id or outcome.pending_ref):
            links = {
                "operation_id": outcome.operation_id,
                "approval_id": outcome.pending_ref
                if isinstance(outcome.pending_ref, int)
                else None,
            }
        await scheduler.mark(action.id, status, digest, **links)
        ran += 1
    return ran


class SchedulerWorker:
    """Background loop: re-arm on boot, then claim due rows every interval."""

    def __init__(self, scheduler: Scheduler, run: ActionRunner, interval: float = 20.0) -> None:
        self._scheduler = scheduler
        self._run = run
        self._interval = interval
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self.run_forever(), name="scheduler-worker")

    async def stop(self) -> None:
        self._stop.set()
        task, self._task = self._task, None
        if task is not None:
            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)

    async def run_forever(self) -> None:
        await self._scheduler.overdue_pending()
        while not self._stop.is_set():
            try:
                await process_due(self._scheduler, self._run)
            except Exception:
                log.exception("scheduler pass failed — retrying next interval")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval)
        log.info("scheduler worker stopped (utc now: %s)", datetime.now(UTC).isoformat())
