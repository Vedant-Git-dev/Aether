"""The proactive task store — rows in Postgres, written at the moment
anything is decided about a task, never held only in memory.

The lifecycle is one row per opportunity, ever (the unique index is the
dedup): ``pending`` the instant a cycle claims it, ``running`` while the
skill plans and runs, ``done`` or ``failed`` after — so a crash anywhere
leaves a row that says exactly where the work stopped, and the boot re-arm
turns ``running`` back into ``pending`` to try again. Feedback (approved,
revised, discarded — the user's one-tap verdict, with an optional note)
stays on the same row: selection bias is derived from it, never stored
separately.

Everything with content is AES-GCM encrypted and bound to its row through
the cipher's AAD — the opportunity detail, the plan, the result, the
feedback note — the same pattern every other store uses. The plain columns
are routing metadata: skill, label, status, which provider ran it, which
local day it was claimed on.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import asyncpg

from ..authz.audit import AuditLog
from ..memory.access import revision
from ..memory.crypto import Cipher
from ..memory.storage import guard_write

log = logging.getLogger("aether.proactive")

# status values — the row's one word for where the work stopped
PENDING = "pending"
RUNNING = "running"
DONE = "done"
FAILED = "failed"

# the one-tap feedback values (the notification buttons land here)
APPROVED = "approved"
REVISED = "revised"
DISCARDED = "discarded"

# Every row the panel or the worker reads, named explicitly. `SELECT *`
# would silently start fetching future sealed columns the caller never uses.
_TASK_COLUMNS = (
    "id, skill, status, label_enc, meta_enc, opportunity_enc, plan_enc,"
    " result_enc, feedback, feedback_note_enc, provider, media_id,"
    " created_at, updated_at"
)


def _aad(column: str, task_id: int) -> str:
    return f"proactive_tasks:{column}:{task_id}"


@dataclass
class Opportunity:
    """One thing a skill found worth doing. The key is the stable identity
    the store dedups on — derived deterministically from the skill and its
    source identifiers (a thread id, an event id, a file id), so the same
    thread can never become two tasks across cycles. The detail is what
    the plan step re-reads: a few plain fields, never the full content."""

    key: str
    skill: str
    label: str
    score: float = 0.0  # the skill's own 0-10 worth-doing estimate
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class ProactiveTask:
    id: int
    skill: str
    label: str
    status: str
    opportunity_key: str
    opportunity: dict[str, Any]  # decrypted detail; {} when the blob is empty
    plan: dict[str, Any] | None  # decrypted, once the skill planned
    result: str | None  # decrypted, once the task settled
    feedback: str | None
    feedback_note: str | None
    provider: str | None
    day: str
    created_at: datetime
    updated_at: datetime
    # the stored-media reference a result carries, when the run produced
    # a file worth sending — written by the build that owns the column
    media_id: int | None = None
    memory_revision: int = 0


class ProactiveStore:
    """proactive_tasks rows. Every transition is a single UPDATE, so a
    crash between steps can only ever leave a row that says the truth."""

    def __init__(self, pool: asyncpg.Pool, cipher: Cipher, audit: AuditLog) -> None:
        self._pool = pool
        self._cipher = cipher
        self._audit = audit

    async def claim(
        self,
        *,
        skill: str,
        key: str,
        label: str,
        opportunity: dict[str, Any],
        day: str,
        actor: str = "worker",
    ) -> ProactiveTask | None:
        """Take an opportunity: insert a pending row, or return None when
        the key was already taken — the dedup, enforced by the unique
        index, not by a read-then-write race."""
        async with self._pool.acquire() as conn, conn.transaction():
            await guard_write(conn)
            row = await conn.fetchrow(
                "INSERT INTO proactive_tasks"
                " (skill, status, opportunity_enc, label_enc, meta_enc,"
                "  opportunity_token, day_token, key_version)"
                " VALUES ($1, 'pending', $2, $3, $4, $5, $6, $7)"
                " ON CONFLICT (skill, opportunity_token)"
                " WHERE opportunity_token IS NOT NULL DO NOTHING"
                " RETURNING id, created_at",
                skill,
                b"",  # placeholders until the id exists; replaced below, same transaction
                b"",
                b"",
                self._cipher.blind_token("opportunity", f"{skill}\x1f{key}"),
                self._cipher.blind_token("day", day),
                self._cipher.key_id,
            )
            if row is None:
                return None
            blob = self._cipher.encrypt_json(opportunity, aad=_aad("opportunity_enc", row["id"]))
            await conn.execute(
                "UPDATE proactive_tasks SET opportunity_enc = $1, label_enc = $2,"
                " meta_enc = $3 WHERE id = $4",
                blob,
                self._cipher.encrypt_text(label, aad=_aad("label_enc", row["id"])),
                self._cipher.encrypt_json(
                    {
                        "skill": skill,
                        "opportunity_key": key,
                        "day": day,
                        "memory_revision": revision() or 0,
                    },
                    aad=_aad("meta_enc", row["id"]),
                ),
                row["id"],
            )
        await self._audit.append(
            actor=actor,
            tool_name="proactive_task",
            decision="info",
            params={"skill": skill, "label": label, "key": key},
            outcome="opportunity claimed as a pending task",
        )
        return ProactiveTask(
            id=row["id"],
            skill=skill,
            label=label,
            status=PENDING,
            opportunity_key=key,
            memory_revision=revision() or 0,
            opportunity=dict(opportunity),
            plan=None,
            result=None,
            feedback=None,
            feedback_note=None,
            provider=None,
            day=day,
            created_at=row["created_at"],
            updated_at=row["created_at"],
        )

    async def pending(self) -> list[ProactiveTask]:
        """The queue — claimed but not yet settled, oldest first. After a
        crash these are the re-armed rows; during a cycle they are the ones
        about to run."""
        rows = await self._pool.fetch(
            f"SELECT {_TASK_COLUMNS} FROM proactive_tasks WHERE status = 'pending' ORDER BY id"
        )
        return [self._to_task(r) for r in rows]

    async def requeue_running(self) -> int:
        """Boot re-arm: rows a crashed boot left 'running' go back to
        pending, so the next cycle retries them instead of stranding them
        (their keys are taken, so detection can never re-claim them)."""
        rows = await self._pool.fetch(
            "UPDATE proactive_tasks SET status = 'pending', updated_at = now()"
            " WHERE status = 'running' RETURNING id"
        )
        return len(rows)

    async def mark_running(self, task_id: int) -> None:
        await self._mark(task_id, RUNNING)

    async def set_plan(self, task_id: int, plan: dict[str, Any]) -> None:
        """Store what the skill decided to do — encrypted, on the row,
        before the run starts, so a crash mid-run leaves the plan readable."""
        async with self._pool.acquire() as conn, conn.transaction():
            await guard_write(conn)
            await conn.execute(
                "UPDATE proactive_tasks SET plan_enc = $1, updated_at = now() WHERE id = $2",
                self._cipher.encrypt_json(plan, aad=_aad("plan_enc", task_id)),
                task_id,
            )

    async def finish(
        self,
        task_id: int,
        result: str,
        provider: str = "",
        actor: str = "worker",
        *,
        status: str = DONE,
    ) -> None:
        if status not in (DONE, "waiting", "partial", "uncertain"):
            raise ValueError("invalid task outcome")
        async with self._pool.acquire() as conn, conn.transaction():
            await guard_write(conn)
            await conn.execute(
                "UPDATE proactive_tasks SET status = $4, result_enc = $1,"
                " provider = $2, updated_at = now() WHERE id = $3",
                self._cipher.encrypt_text(result, aad=_aad("result_enc", task_id)),
                provider or None,
                task_id,
                status,
            )
        await self._audit.append(
            actor=actor,
            tool_name="proactive_task",
            decision="info",
            params={"task_id": task_id},
            outcome=f"task {status}",
        )

    async def fail(self, task_id: int, error: str, actor: str = "worker") -> None:
        """A run that didn't produce a result — a crash, a refusal, a
        provider that couldn't take the job. The error text is stored the
        same way a result is, so the row always says what happened."""
        await self._pool.execute(
            "UPDATE proactive_tasks SET status = 'failed', result_enc = $1,"
            " updated_at = now() WHERE id = $2",
            self._cipher.encrypt_text(error, aad=_aad("result_enc", task_id)),
            task_id,
        )
        await self._audit.append(
            actor=actor,
            tool_name="proactive_task",
            decision="info",
            params={"task_id": task_id},
            outcome="task failed",
        )

    async def link_approval(self, task_id: int, approval_id: int) -> None:
        """Remember which parked action this task's Approve button carries
        out. The link lands in the plan blob — the row's own 'what the
        skill decided' — so it is encrypted and row-bound like everything
        else, and no new column names an approval on a task row."""
        row = await self._pool.fetchrow(
            "SELECT plan_enc FROM proactive_tasks WHERE id = $1", task_id
        )
        if row is None:
            return
        plan: dict[str, Any] = {}
        if row["plan_enc"]:
            plan = self._cipher.decrypt_json(row["plan_enc"], aad=_aad("plan_enc", task_id))
        plan["approval_id"] = approval_id
        async with self._pool.acquire() as conn, conn.transaction():
            await guard_write(conn)
            await conn.execute(
                "UPDATE proactive_tasks SET plan_enc = $1, updated_at = now() WHERE id = $2",
                self._cipher.encrypt_json(plan, aad=_aad("plan_enc", task_id)),
                task_id,
            )

    async def record_feedback(
        self, task_id: int, feedback: str, note: str = "", actor: str = "owner"
    ) -> None:
        """The one-tap verdict on a finished task — approved, revised, or
        discarded, with an optional reason. The reason is encrypted; the
        verdict itself is plain, the same trade the status column makes."""
        if feedback not in (APPROVED, REVISED, DISCARDED):
            raise ValueError(f"unknown feedback {feedback!r}")
        note_blob = (
            self._cipher.encrypt_text(note, aad=_aad("feedback_note_enc", task_id))
            if note
            else None
        )
        updated = await self._pool.fetchval(
            "UPDATE proactive_tasks SET feedback = $1, feedback_note_enc = $2, telegram_card_enc=NULL,"
            " updated_at = now() WHERE id = $3"
            " AND (status <> 'waiting' OR feedback IS NULL OR feedback = 'approved') RETURNING id",
            feedback,
            note_blob,
            task_id,
        )
        if updated is None:
            return
        await self._audit.append(
            actor=actor,
            tool_name="proactive_task",
            decision="info",
            params={"task_id": task_id, "feedback": feedback},
            outcome="task feedback recorded",
        )

    async def feedback_weights(self, days: int = 30) -> dict[str, float]:
        """Per-skill selection bias, derived — never stored. Each approval
        in the window boosts a skill's scores by 15%, each discard decays
        them by the same, clamped to a quarter and to double, so no amount
        of feedback can silence a skill forever or crown one absolutely.
        The arithmetic is deliberately this simple: it is a deterministic
        tie-breaker, not a learned model."""
        rows = await self._pool.fetch(
            "SELECT skill, feedback, COUNT(*) AS n FROM proactive_tasks"
            " WHERE feedback IS NOT NULL"
            " AND updated_at >= now() - make_interval(days => $1)"
            " GROUP BY skill, feedback",
            days,
        )
        deltas: dict[str, float] = {}
        for row in rows:
            sign = 1 if row["feedback"] == APPROVED else (-1 if row["feedback"] == DISCARDED else 0)
            deltas[row["skill"]] = deltas.get(row["skill"], 0.0) + sign * int(row["n"])
        return {skill: min(2.0, max(0.25, 1.0 + 0.15 * delta)) for skill, delta in deltas.items()}

    async def get(self, task_id: int) -> ProactiveTask | None:
        row = await self._pool.fetchrow(
            f"SELECT {_TASK_COLUMNS} FROM proactive_tasks WHERE id = $1", task_id
        )
        return self._to_task(row) if row else None

    @staticmethod
    def is_draft(task: ProactiveTask | None, chat: str) -> bool:
        return bool(
            chat
            and task
            and task.skill == "preparation"
            and task.status == DONE
            and task.memory_revision == (revision() or 0)
            and task.plan
            and chat in task.plan.get("chats", [])
            and task.plan.get("deliverable")
        )

    async def saved_drafts(self, chat: str, before: int | None = None) -> list[ProactiveTask]:
        # The endpoint belongs inside the sealed plan, never a plaintext index.
        found = []
        while len(found) < 6:
            rows = await self._pool.fetch(
                f"SELECT {_TASK_COLUMNS} FROM proactive_tasks WHERE skill='preparation' AND status='done'"
                " AND ($1::bigint IS NULL OR id < $1) ORDER BY id DESC LIMIT 50",
                before,
            )
            for row in rows:
                task = self._to_task(row)
                if self.is_draft(task, chat):
                    found.append(task)
            if len(rows) < 50:
                break
            before = rows[-1]["id"]
        return found[:6]

    async def take_decision_notice(self, task_id: int) -> ProactiveTask | None:
        """Reserve one decision before fan-out. Never replay an uncertain send."""
        async with self._pool.acquire() as conn, conn.transaction():
            await guard_write(conn)
            row = await conn.fetchrow(
                f"SELECT {_TASK_COLUMNS} FROM proactive_tasks WHERE id=$1 FOR UPDATE", task_id
            )
            if not row:
                return None
            task = self._to_task(row)
            plan = task.plan or {}
            if (
                task.skill != "preparation"
                or task.status != DONE
                or task.feedback
                or task.memory_revision != (revision() or 0)
                or plan.get("draft_revision") != 1
                or not plan.get("decision")
                or not plan.pop("decision_pending", False)
            ):
                return None
            await conn.execute(
                "UPDATE proactive_tasks SET plan_enc=$1 WHERE id=$2",
                self._cipher.encrypt_json(plan, aad=_aad("plan_enc", task_id)),
                task_id,
            )
            return task

    async def mark_delivered(self, task_id: int, chat: str) -> bool:
        return await self._update_draft(task_id, chat, None, None)

    async def edit_draft(
        self, task_id: int, chat: str, expected: int, replacement: str | None
    ) -> bool:
        if expected < 1 or (replacement is not None and not 1 <= len(replacement.strip()) <= 8000):
            return False
        return await self._update_draft(task_id, chat, expected, replacement)

    async def _update_draft(self, task_id, chat, expected, replacement) -> bool:
        async with self._pool.acquire() as conn, conn.transaction():
            await guard_write(conn)
            row = await conn.fetchrow(
                f"SELECT {_TASK_COLUMNS} FROM proactive_tasks WHERE id=$1 FOR UPDATE", task_id
            )
            if not row:
                return False
            task = self._to_task(row)
            if not self.is_draft(task, chat):
                return False
            plan = task.plan
            if expected is None:
                delivered = plan.setdefault("delivered", [])
                if chat not in delivered:
                    delivered.append(chat)
            elif plan.get("draft_revision") != expected:
                return False
            elif replacement is None:
                # Retain the fingerprint so an unchanged source cannot recreate the deleted text.
                plan = {"snapshot": plan.get("snapshot"), "deleted": True}
            else:
                plan.pop("decision_pending", None)
                history = plan.setdefault("history", {})
                history[str(expected)] = plan["deliverable"]
                history.pop(str(expected - 5), None)
                plan.update(deliverable=replacement.strip(), draft_revision=expected + 1)
            await conn.execute(
                "UPDATE proactive_tasks SET plan_enc=$1,updated_at=now() WHERE id=$2",
                self._cipher.encrypt_json(plan, aad=_aad("plan_enc", task_id)),
                task_id,
            )
            return True

    async def recent_checks(self, skill: str, limit: int = 100) -> list[ProactiveTask]:
        # Other skills cannot displace this history from the panel's first page.
        rows = await self._pool.fetch(
            f"SELECT {_TASK_COLUMNS} FROM proactive_tasks WHERE skill = $1 AND status='done' ORDER BY id DESC LIMIT $2",
            skill,
            limit,
        )
        return [self._to_task(r) for r in rows]

    async def list(self, limit: int = 50, offset: int = 0) -> list[ProactiveTask]:
        """Newest first, any status — the panel's view."""
        rows = await self._pool.fetch(
            f"SELECT {_TASK_COLUMNS} FROM proactive_tasks ORDER BY id DESC LIMIT $1 OFFSET $2",
            limit,
            max(0, offset),
        )
        return [self._to_task(r) for r in rows]

    async def _mark(self, task_id: int, status: str) -> None:
        await self._pool.execute(
            "UPDATE proactive_tasks SET status = $1, updated_at = now() WHERE id = $2",
            status,
            task_id,
        )

    def _to_task(self, row: asyncpg.Record) -> ProactiveTask:
        task_id = row["id"]

        def dec(column: str, *, json: bool = False) -> Any:
            blob = row[column]
            if not blob:
                return {} if json else None
            aad = _aad(column, task_id)
            return (
                self._cipher.decrypt_json(blob, aad=aad)
                if json
                else self._cipher.decrypt_text(blob, aad=aad)
            )

        label = ""
        try:
            sealed_label = dec("label_enc")
            if sealed_label:
                label = str(sealed_label)
        except Exception:
            log.warning("task %s label undecryptable — treated as empty", task_id)

        meta: dict[str, Any] = {}
        try:
            meta = dec("meta_enc", json=True) or {}
        except Exception:
            log.warning("task %s meta undecryptable — treated as empty", task_id)

        return ProactiveTask(
            id=task_id,
            skill=row["skill"],
            label=label,
            status=row["status"],
            opportunity_key=str(meta.get("opportunity_key", "")),
            memory_revision=meta.get("memory_revision", 0),
            opportunity=dec("opportunity_enc", json=True),
            plan=dec("plan_enc", json=True),
            result=dec("result_enc"),
            feedback=row["feedback"],
            feedback_note=dec("feedback_note_enc"),
            provider=row["provider"],
            day=str(meta.get("day", "")),
            # the stored-media reference a result carries — None unless
            # the build that owns the column (I) wrote one
            media_id=row["media_id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
