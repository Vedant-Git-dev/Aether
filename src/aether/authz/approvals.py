"""Pending approvals: tool calls parked for a one-tap human decision.

A REQUIRE_APPROVAL ruling never blocks the agent — the call is stored
(encrypted), the user is notified on whatever surfaces are enabled, and a
decision executes the held call. Approving one call does not approve
future calls; standing trust is expressed as a user rule in config.yaml.
"""

from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg

from ..memory.crypto import Cipher, CryptoError
from ..memory.storage import operation_tokens, retire_whatsapp_prompt
from ..message_catalog import render
from ..tools.model import digest
from ..tools.result import ToolOutcome
from .audit import AuditLog

log = logging.getLogger("aether.authz.approvals")

# status values
PENDING = "pending"
APPROVED = "approved"
DENIED = "denied"
EXPIRED = "expired"
EXECUTED = "executed"
FAILED = "failed"


def _aad(approval_id: int) -> str:
    return f"pending_approvals:params_enc:{approval_id}"


def _sealed_text(cipher: Cipher, blob: Any, aad: str) -> str:
    """A sealed string, empty when the row has none or it no longer opens."""
    if blob:
        try:
            return cipher.decrypt_text(blob, aad=aad)
        except CryptoError:
            log.warning("approval field undecryptable — treated as empty")
    return ""


_AAD_RULES = "pending_approvals:rules_matched_enc:{}"
_AAD_NOTE = "pending_approvals:note_enc:{}"


@dataclass
class Approval:
    id: int
    tool_name: str
    params: dict[str, Any]  # decrypted
    status: str
    created_at: datetime
    expires_at: datetime
    decided_at: datetime | None
    decided_by: str | None
    # why the gate parked this call — carried on the row so the panel can
    # show the reason, not just the ask (empty for rows that predate 007)
    rules_matched: str = ""
    note: str = ""
    definition_digest: str = ""
    review: dict[str, Any] | None = None

    @property
    def preview(self) -> str:
        return (self.review or {}).get("preview", "")

    def seal(self, cipher: Cipher) -> bytes:
        binding = {
            "version": 1,
            "tool": self.tool_name,
            "expires": self.expires_at.isoformat(),
            "rule": self.rules_matched,
            "note": self.note,
            "review": self.review,
            "decision": self.status,
            "by": self.decided_by,
            "at": self.decided_at.isoformat() if self.decided_at else None,
        }
        return cipher.encrypt_json(
            [self.definition_digest, self.params, binding], aad=_aad(self.id)
        )


def _unpack(value: Any) -> tuple[str, dict[str, Any]]:
    if isinstance(value, dict):
        return "", value
    revision, params = value[:2]
    return revision, params


def queued_message(op):
    return ToolOutcome(
        "pending",
        render("results.queued"),
        data={"queued": True},
        operation_id=f"write-{op}",
    )


def already_waiting(approval_id: int) -> ToolOutcome:
    return ToolOutcome.pending(
        f"already waiting for the user (#{approval_id}) — do not propose it again.",
        approval_id,
    )


def write_binding(action: str, account: str, inputs: str, origin: dict, definition: str) -> dict:
    effect = digest([action, account, inputs])
    return {
        "intent": digest([effect, origin]),
        "effect": effect,
        "definition": definition,
        "action": action,
    }


def _review_binding(review: dict) -> dict:
    return {
        **write_binding(
            review["action"],
            review["account"],
            review.get("effect_inputs", review["inputs"]),
            review["origin"],
            review["definition"],
        ),
        "review": digest(review),
    }


_step_writer = ContextVar("write_step", default=None)


@contextmanager
def record_steps(store, *, operation_id=None, approval_id=None):
    async def save(receipt):
        await store.checkpoint(receipt, operation_id=operation_id, approval_id=approval_id)

    token = _step_writer.set(save)
    try:
        yield
    finally:
        _step_writer.reset(token)


async def record_step(receipt: dict) -> None:
    writer = _step_writer.get()
    if writer:
        await writer(receipt)


async def _time_review(conn, origin: dict, approval_id: int, *, claim: bool) -> bool:
    ref = origin.get("reference", {})
    before, after = ("waiting", "executing") if claim else ("running", "waiting")
    if origin.get("kind") == "scheduled":
        return bool(
            await conn.fetchval(
                "UPDATE scheduled_actions SET status=$3,approval_id=$2,operation_id=$5"
                " WHERE id=$1 AND status=$4 AND (approval_id IS NULL OR approval_id=$2) RETURNING id",
                ref["action_id"],
                approval_id,
                after,
                before,
                f"approval-{approval_id}",
            )
        )
    if origin.get("kind") == "alert_action":
        if not await conn.fetchval(
            "SELECT id FROM alerts WHERE id=$1 AND status='active' AND revision::text=$2 FOR UPDATE",
            ref["alert_id"],
            ref.get("revision"),
        ):
            return False
        return bool(
            await conn.fetchval(
                "UPDATE alert_notifications SET child_state=$3,approval_id=$2,operation_id=$6"
                " WHERE alert_id=$1 AND event_id=$5 AND child_state=$4 AND revision::text=$7"
                " AND (approval_id IS NULL OR approval_id=$2) RETURNING id",
                ref["alert_id"],
                approval_id,
                after,
                before,
                ref["event_id"],
                f"approval-{approval_id}",
                ref["revision"],
            )
        )
    return True


async def _finish_time_review(conn, approval_id: int, status: str) -> None:
    state = "done" if status == EXECUTED else status
    await conn.execute(
        "UPDATE scheduled_actions SET status=$2 WHERE approval_id=$1 AND (status IN ('waiting','executing')"
        " OR ($2='done' AND status IN ('uncertain','partial')))",
        approval_id,
        state,
    )
    await conn.execute(
        "UPDATE alert_notifications SET child_state=$2 WHERE approval_id=$1 AND (child_state IN ('waiting','executing')"
        " OR ($2='done' AND child_state IN ('uncertain','partial')))",
        approval_id,
        state,
    )


class Approvals:
    def __init__(
        self,
        pool: asyncpg.Pool,
        cipher: Cipher,
        audit: AuditLog,
        ttl_hours: float = 24.0,
    ) -> None:
        self._pool = pool
        self._cipher = cipher
        self._audit = audit
        self._ttl = timedelta(hours=ttl_hours)

    def set_ttl(self, hours: float) -> None:
        """Live-update the approval window — a chat-made change to
        authz.approval_ttl_hours takes effect on the next parked call."""
        self._ttl = timedelta(hours=hours)

    async def bind_telegram_card(self, item_id: int, binding: dict, *, task: bool) -> None:
        aad = f"telegram_card:{'task' if task else 'approval'}:{item_id}"
        await self._pool.execute(
            "UPDATE proactive_tasks SET telegram_card_enc=$1 WHERE id=$2"
            if task
            else "UPDATE pending_approvals SET telegram_card_enc=$1 WHERE id=$2 AND status='pending'",
            self._cipher.encrypt_json(binding, aad=aad),
            item_id,
        )

    async def telegram_card(self, item_id: int, *, task: bool) -> dict | None:
        blob = await self._pool.fetchval(
            "SELECT telegram_card_enc FROM proactive_tasks WHERE id=$1 AND feedback IS NULL"
            if task
            else "SELECT telegram_card_enc FROM pending_approvals WHERE id=$1 AND status='pending' AND expires_at>now()",
            item_id,
        )
        if not blob:
            return None
        try:
            return self._cipher.decrypt_json(
                blob, aad=f"telegram_card:{'task' if task else 'approval'}:{item_id}"
            )
        except CryptoError:
            return None

    async def _ready(self, conn) -> bool:
        """Serialize the active-key check and reservation with token rebuilds."""
        await conn.execute("LOCK TABLE write_operations IN SHARE ROW EXCLUSIVE MODE")
        return not await conn.fetchval(
            "SELECT EXISTS(SELECT FROM write_operations WHERE key_token <> $1)",
            self._cipher.blind_token("write_key", "write_operations"),
        )

    async def _prior(self, conn, binding: dict) -> ToolOutcome | None:
        if not await self._ready(conn):
            return ToolOutcome.unavailable("Writes are paused until encryption key checks finish.")
        intent, effect, _ = operation_tokens(self._cipher, binding)
        row = await conn.fetchrow(
            "SELECT w.*, a.status AS decision, w.expires_at <= clock_timestamp() AS expired"
            " FROM write_operations w LEFT JOIN pending_approvals a ON a.id=w.approval_id"
            " WHERE intent_token=$1 OR (effect_token=$2 AND w.status IN"
            " ('dispatched','uncertain','partial','pending','queued','typing','canceling') AND $3)"
            " ORDER BY (intent_token=$1) DESC LIMIT 1",
            intent,
            effect,
            "review" not in binding or binding["action"] == "whatsapp.send",
        )
        if not row:
            return None
        if row["expired"]:
            return ToolOutcome(
                "refused", "This request expired. Please request a new review.", code="expired"
            )
        if row["status"] in ("queued", "typing", "canceling"):
            return queued_message(row["id"])
        if row["intent_token"] != intent:
            return ToolOutcome.uncertain()
        try:
            stored = self._cipher.decrypt_json(
                row["binding_enc"], aad=f"write_operations:binding_enc:{row['id']}"
            )
            if (
                stored["intent"] != binding["intent"]
                or stored["definition"] != binding["definition"]
            ):
                return ToolOutcome.uncertain()
            if row["receipt_enc"]:
                if stored.get("review") != binding.get("review"):
                    return ToolOutcome.uncertain()
                record = self._cipher.decrypt_json(
                    row["receipt_enc"], aad=f"write_operations:receipt_enc:{row['id']}"
                )
                return ToolOutcome.from_record(record)
        except CryptoError:
            return ToolOutcome.uncertain()
        if row["status"] == "reserved":
            if row["decision"] in (PENDING, APPROVED) and stored.get("review") == binding.get(
                "review"
            ):
                return already_waiting(row["approval_id"])
            return ToolOutcome.refused("This request needs a fresh review.")
        return ToolOutcome.uncertain()

    async def _reserve(
        self, conn, binding: dict, expires: datetime, approval_id: int | None = None
    ) -> int:
        op = await conn.fetchval("SELECT nextval('write_operations_id_seq')")
        await conn.execute(
            "INSERT INTO write_operations(id,intent_token,effect_token,key_token,key_version,"
            " approval_id,status,expires_at,binding_enc,dispatched_at)"
            " VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,CASE WHEN $6::bigint IS NULL THEN clock_timestamp() END)",
            op,
            *operation_tokens(self._cipher, binding),
            self._cipher.key_id,
            approval_id,
            "reserved" if approval_id else "dispatched",
            expires,
            self._cipher.encrypt_json(
                {**binding, "approval_id": approval_id}, aad=f"write_operations:binding_enc:{op}"
            ),
        )
        # A work edit already carries its own expected revision. It must not
        # invalidate itself, or be attached to a different selected objective.
        from ..memory.recall import current_read

        read = current_read()
        if read and read.work_revision and binding["action"] != "work.change":
            await read.work.link_operation(conn, read, op)
        return op

    async def claim_allowed(self, binding: dict, *, delivery=None) -> int | ToolOutcome:
        async with self._pool.acquire() as conn, conn.transaction():
            prior = await self._prior(conn, binding)
            if prior:
                return prior
            if self._ttl <= timedelta(0):
                return ToolOutcome.refused("The action window has expired.")
            expires = datetime.now(UTC) + self._ttl
            op = await self._reserve(conn, binding, expires)
            if delivery:
                await self._queue(conn, op, {**binding, "approval_id": None}, delivery, expires)
            return op

    async def _queue(self, conn, op, binding, schedule, expires):
        delivery = schedule()
        delivery["expires"] = expires.isoformat()
        wake = datetime.fromisoformat(delivery["start"])
        await conn.execute(
            "UPDATE write_operations SET status='queued', dispatched_at=NULL, wake_at=$2,"
            " context_id=$3, media_id=$4, binding_enc=$5 WHERE id=$1",
            op,
            min(wake, expires),
            delivery["context"].get("version"),
            delivery["params"].get("media_id"),
            self._cipher.encrypt_json(
                {**binding, "delivery": delivery}, aad=f"write_operations:binding_enc:{op}"
            ),
        )

        if delivery["paced"]:
            await self._audit.enqueue(
                conn,
                actor="agent",
                tool_name="whatsapp.send",
                decision="allow" if not binding.get("approval_id") else "info",
                outcome="WhatsApp message queued",
                params={"operation_id": f"write-{op}"},
            )

    async def next_delivery(self, *, op=None, uncertain_after=None):
        if uncertain_after is not None:
            row = await self._pool.fetchrow(
                "SELECT * FROM write_operations WHERE wake_at IS NOT NULL AND id>$1"
                " AND status IN ('uncertain','partial') AND expires_at>now() ORDER BY id LIMIT 1",
                uncertain_after,
            )
        else:
            row = await self._pool.fetchrow(
                "SELECT * FROM write_operations WHERE status IN ('queued','typing','canceling')"
                " AND ($1::bigint IS NULL OR id=$1) ORDER BY wake_at,id LIMIT 1",
                op,
            )
        if row:
            try:
                binding = self._cipher.decrypt_json(
                    row["binding_enc"], aad=f"write_operations:binding_enc:{row['id']}"
                )
            except CryptoError:
                binding = None
            return dict(row), binding

    async def delivery_result(self, op):
        receipt = await self._pool.fetchval(
            "SELECT receipt_enc FROM write_operations WHERE id=$1", op
        )
        if receipt:
            return ToolOutcome.from_record(
                self._cipher.decrypt_json(receipt, aad=f"write_operations:receipt_enc:{op}")
            )
        return ToolOutcome.uncertain()

    async def start_typing(self, op, due):
        return await self._pool.fetchval(
            "UPDATE write_operations SET status='typing',wake_at=least($2,expires_at)"
            " WHERE id=$1 AND status='queued' AND expires_at>clock_timestamp() RETURNING id",
            op,
            due,
        )

    async def dispatch_delivery(self, conn, row, binding):
        op = row["id"]
        if operation_tokens(self._cipher, binding) != (
            row["intent_token"],
            row["effect_token"],
            row["key_token"],
        ):
            return False
        if ref := row["approval_id"]:
            saved = await conn.fetchrow(
                "SELECT * FROM pending_approvals WHERE id=$1 AND status='approved'"
                " AND claimed_at IS NOT NULL AND expires_at>clock_timestamp() FOR UPDATE",
                ref,
            )
            approval = self._to_approval(saved) if saved else None
            if (
                not approval
                or not approval.review
                or digest(approval.review) != binding.get("review")
            ):
                return False
            reference = approval.review["origin"]["reference"]
            if reference.get("task_id") and not await self._task_current(
                conn, reference["task_id"], ref
            ):
                return False
            if reference.get("action_id") and not await conn.fetchval(
                "SELECT id FROM scheduled_actions WHERE id=$1 AND approval_id=$2 AND status='executing' FOR UPDATE",
                reference["action_id"],
                ref,
            ):
                return False
            if reference.get("alert_id") and not await conn.fetchval(
                "SELECT id FROM alerts WHERE id=$1 AND revision::text=$2 AND status='active' FOR UPDATE",
                reference["alert_id"],
                reference.get("revision"),
            ):
                return False
        return await conn.fetchval(
            "UPDATE write_operations SET status='dispatched',dispatched_at=clock_timestamp()"
            " WHERE id=$1 AND status=$2 AND binding_enc=$3 AND expires_at>clock_timestamp()"
            " AND dispatched_at IS NULL RETURNING id",
            op,
            row["status"],
            row["binding_enc"],
        )

    async def finish_delivery(
        self, row, outcome, *, submitted=False, reconcile=False, task_id=None
    ):
        op, ref = row["id"], row["approval_id"]
        allowed = (
            ["uncertain", "partial"]
            if reconcile
            else ["dispatched", "uncertain"]
            if submitted
            else ["queued", "typing", "canceling"]
        )
        key = f"approval-{ref}" if ref else f"write-{op}"
        record = outcome.envelope(key)
        record["operation_id"] = key
        async with self._pool.acquire() as conn, conn.transaction():
            if not await conn.fetchval(
                "UPDATE write_operations SET status=$2,receipt_enc=$3,media_id=NULL,context_id=NULL"
                " WHERE id=$1 AND status=ANY($4::text[]) AND wake_at IS NOT NULL RETURNING id",
                op,
                outcome.status,
                self._cipher.encrypt_json(record, aad=f"write_operations:receipt_enc:{op}"),
                allowed,
            ):
                return False
            if ref:
                status = {"ok": EXECUTED, "partial": "partial", "uncertain": "uncertain"}.get(
                    outcome.status, FAILED
                )
                await conn.execute(
                    "UPDATE pending_approvals SET status=$2,media_id=NULL WHERE id=$1"
                    " AND status IN ('approved','uncertain','partial')",
                    ref,
                    status,
                )
                await _finish_time_review(conn, ref, status)
                await self._settle_task(conn, task_id, ref, status)
            pending = await self._audit.enqueue(
                conn,
                actor="agent",
                tool_name="whatsapp.send",
                decision="info",
                outcome=(
                    "WhatsApp message " + next(iter(outcome.receipt))
                    if outcome.status == "ok"
                    else {
                        "expired": "WhatsApp message expired",
                        "stale": "WhatsApp message canceled",
                    }.get(outcome.code, "WhatsApp message refused")
                    if outcome.status == "refused"
                    else outcome.status
                ),
                params={"operation_id": key, "status": outcome.status, "receipt": outcome.receipt},
            )
        return await self._audit.append(pending_id=pending)

    async def checkpoint(self, receipt: dict, *, operation_id=None, approval_id=None) -> None:
        async with self._pool.acquire() as conn, conn.transaction():
            saved = await self._record(
                conn, ToolOutcome.uncertain(receipt), operation_id, approval_id, checkpoint=True
            )
            if not saved:
                raise ValueError("write no longer active")

    async def _record(self, conn, outcome, operation_id, approval_id, *, checkpoint=False):
        op = operation_id
        if approval_id is not None:
            op = await conn.fetchval(
                "SELECT id FROM write_operations WHERE approval_id=$1", approval_id
            )
        if op is None:
            return False
        ref = f"approval-{approval_id}" if approval_id else f"write-{op}"
        record = outcome.envelope(ref)
        record["operation_id"] = ref
        return await conn.fetchval(
            "UPDATE write_operations SET receipt_enc=$1, status=$2 WHERE id=$3"
            " AND dispatched_at IS NOT NULL AND expires_at>clock_timestamp()"
            " AND status IN ('dispatched','uncertain') RETURNING TRUE",
            self._cipher.encrypt_json(record, aad=f"write_operations:receipt_enc:{op}"),
            "dispatched" if checkpoint else outcome.status,
            op,
        )

    async def finish_allowed(self, op: int, outcome: ToolOutcome, audit_fields: dict) -> int | None:
        async with self._pool.acquire() as conn, conn.transaction():
            await self._record(conn, outcome, op, None)
            pending = await self._audit.enqueue(conn, **audit_fields)
        return await self._audit.append(pending_id=pending)

    async def unresolved_writes(self) -> list[str]:
        rows = await self._pool.fetch(
            "SELECT id,binding_enc FROM write_operations WHERE status IN ('uncertain','partial')"
            " AND expires_at>now() ORDER BY id"
        )
        actions = []
        for row in rows:
            try:
                binding = self._cipher.decrypt_json(
                    row["binding_enc"], aad=f"write_operations:binding_enc:{row['id']}"
                )
                actions.append(binding["action"])
            except CryptoError:
                actions.append("")
        return actions

    async def recover(self) -> tuple[list[int], int]:
        """Only untouched approvals may run. A marker without a final receipt is ambiguous."""
        async with self._pool.acquire() as conn, conn.transaction():
            if not await self._ready(conn):
                return [], 0
            interrupted = await conn.fetch(
                "UPDATE write_operations SET status='uncertain',media_id=NULL WHERE status='dispatched'"
                " RETURNING id,approval_id,wake_at"
            )
            for row in interrupted:
                if row["wake_at"] is not None:
                    await self._audit.enqueue(
                        conn,
                        actor="system",
                        tool_name="whatsapp.send",
                        decision="info",
                        outcome="uncertain",
                        params={"operation_id": f"write-{row['id']}"},
                    )
            reviewed = await conn.fetch(
                "UPDATE pending_approvals SET status='uncertain',media_id=NULL WHERE status='approved'"
                " AND claimed_at IS NOT NULL AND (id=ANY($1::bigint[]) OR NOT EXISTS"
                " (SELECT FROM write_operations WHERE approval_id=pending_approvals.id)) RETURNING *",
                [r["approval_id"] for r in interrupted if r["approval_id"]],
            )
            queued_refs = {r["approval_id"] for r in interrupted if r["wake_at"] is not None}
            failed_reads = []
            for row in reviewed:
                if (self._to_approval(row).review or {}).get("observation") is True:
                    failed_reads.append(row["id"])
                    await _finish_time_review(conn, row["id"], FAILED)
                    continue
                await _finish_time_review(conn, row["id"], "uncertain")
                if row["id"] in queued_refs:
                    review = self._to_approval(row).review or {}
                    task_id = review.get("origin", {}).get("reference", {}).get("task_id")
                    await self._settle_task(conn, task_id, row["id"], "uncertain")
            if failed_reads:
                await conn.execute(
                    "UPDATE pending_approvals SET status='failed' WHERE id=ANY($1::bigint[])",
                    failed_reads,
                )
            candidates = await conn.fetch(
                "SELECT a.*, w.id AS operation FROM pending_approvals a LEFT JOIN write_operations w ON w.approval_id=a.id"
                " WHERE a.status='approved' AND a.claimed_at IS NULL AND a.expires_at>clock_timestamp()"
                " AND (w.id IS NULL OR (w.status='reserved' AND w.dispatched_at IS NULL AND w.expires_at>clock_timestamp()))"
            )
            ready = [
                r["id"]
                for r in candidates
                if r["operation"] or (self._to_approval(r).review or {}).get("observation") is True
            ]
            allowed = sum(r["approval_id"] is None for r in interrupted)
            return ready, len(reviewed) - len(failed_reads) + allowed

    async def create(
        self,
        *,
        tool_name: str,
        params: dict[str, Any],
        actor: str = "agent",
        rules_matched: str = "",
        note: str = "",
        definition_digest: str = "",
        review: dict[str, Any] | None = None,
        media_id: int | None = None,
    ) -> Approval | ToolOutcome:
        """Park a call. The row is written (params encrypted, bound to the
        row id via AAD) and an audit entry records the hold. A referenced
        file stays protected while the review waits for a decision."""
        expires_at = datetime.now(UTC) + self._ttl
        observation = bool(review and "action" in review and review.get("observation") is True)
        binding = (
            _review_binding(review) if review and "action" in review and not observation else None
        )
        async with self._pool.acquire() as conn, conn.transaction():
            if observation:
                # Serialize with reservations/key changes, but never reserve an
                # effect or store an observation as a replayable write receipt.
                if not await self._ready(conn):
                    return ToolOutcome.unavailable("Approval checks are not ready.")
                waiting = await conn.fetch(
                    "SELECT * FROM pending_approvals WHERE status IN ('pending','approved') AND expires_at>clock_timestamp()"
                )
                for row in waiting:
                    prior = self._to_approval(row)
                    if (
                        prior.review == review
                        and prior.definition_digest == definition_digest
                        and prior.params == params
                    ):
                        return already_waiting(prior.id)
            elif binding:
                prior = await self._prior(conn, binding)
                if prior:
                    return prior
            row = await conn.fetchrow(
                "INSERT INTO pending_approvals"
                " (tool_name, params_enc, status, expires_at, media_id, key_version)"
                " VALUES ($1, $2, 'pending', $3, $4, $5) RETURNING id, created_at",
                tool_name,
                b"",  # placeholder until the id exists; replaced below, same transaction
                expires_at,
                media_id,
                self._cipher.key_id,
            )
            approval_id = row["id"]
            if binding or observation:
                if not await _time_review(conn, review["origin"], approval_id, claim=False):
                    await conn.execute("DELETE FROM pending_approvals WHERE id=$1", approval_id)
                    return ToolOutcome.refused("That item is no longer active.")
                if binding:
                    await self._reserve(conn, binding, expires_at, approval_id)
            approval = Approval(
                approval_id,
                tool_name,
                params,
                PENDING,
                row["created_at"],
                expires_at,
                None,
                None,
                rules_matched,
                note,
                definition_digest,
                review,
            )
            blob = approval.seal(self._cipher)
            await conn.execute(
                "UPDATE pending_approvals SET params_enc = $1, rules_matched_enc = $2,"
                " note_enc = $3 WHERE id = $4",
                blob,
                self._cipher.encrypt_text(rules_matched, aad=_AAD_RULES.format(approval_id)),
                self._cipher.encrypt_text(note, aad=_AAD_NOTE.format(approval_id)),
                approval_id,
            )
            # the audit record keeps ids and digests only: the free-text note
            # already lives, sealed, on the approval row itself, and the rule is
            # a policy vocabulary id rather than user content
            pending = await self._audit.enqueue(
                conn,
                actor=actor,
                tool_name=tool_name,
                decision="approve",
                rules_matched=rules_matched,
                params=params,
                outcome="parked for approval",
            )
        await self._audit.append(pending_id=pending)
        return approval

    async def decide(
        self, approval_id: int, decision: str, decided_by: str = "user", *, validate=None
    ) -> Approval | None:
        """Approve or deny a still-pending, unexpired approval. Returns the
        updated Approval, or None if it was already decided or expired."""
        if decision not in (APPROVED, DENIED):
            raise ValueError(f"decision must be '{APPROVED}' or '{DENIED}', got {decision!r}")
        async with self._pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "SELECT * FROM pending_approvals WHERE id = $1 AND status = 'pending' FOR UPDATE",
                approval_id,
            )
            if row is None:
                return None
            approval = self._to_approval(row)
            if decided_by == "whatsapp" and (
                validate is None or not await validate(conn, approval)
            ):
                return None
            approval.status = decision
            approval.decided_by = decided_by
            approval.decided_at = datetime.now(UTC)
            updated = await conn.fetchval(
                "UPDATE pending_approvals SET status=$1, decided_by=$2, decided_at=$3,"
                " media_id=CASE WHEN $6 THEN media_id END, telegram_card_enc=NULL, params_enc=COALESCE($4,params_enc)"
                " WHERE id=$5 AND expires_at > clock_timestamp() RETURNING id",
                decision,
                decided_by,
                approval.decided_at,
                approval.seal(self._cipher) if approval.review else None,
                approval_id,
                decision == APPROVED and (approval.review or {}).get("action") == "whatsapp.send",
            )
            if updated is None:
                return None
            await retire_whatsapp_prompt(conn, approval_id)
            if decision == DENIED:
                await _finish_time_review(conn, approval_id, DENIED)
            params = approval.params
            pending = await self._audit.enqueue(
                conn,
                actor="user",
                tool_name=row["tool_name"],
                decision="allow" if decision == APPROVED else "deny",
                params=params,
                outcome=f"{decision} by {decided_by}",
            )
        await self._audit.append(pending_id=pending)
        log.info("approval %s decided %s by %s", approval_id, decision, decided_by)
        return approval

    async def _settle_task(self, conn, task_id, ref, status):
        if task_id and await self._task_current(conn, task_id, ref, settling=True):
            await conn.execute(
                "UPDATE proactive_tasks SET status=$2,updated_at=now() WHERE id=$1",
                task_id,
                "done" if status == EXECUTED else status,
            )

    async def _task_current(self, conn, task_id, ref, *, settling=False):
        task = await conn.fetchrow(
            "SELECT plan_enc FROM proactive_tasks WHERE id=$1 AND (status='waiting' OR ($2 AND status IN ('uncertain','partial')))"
            " AND ($2 OR feedback IS NULL OR feedback='approved') FOR UPDATE",
            task_id,
            settling,
        )
        if not task or not task["plan_enc"]:
            return False
        try:
            plan = self._cipher.decrypt_json(
                task["plan_enc"], aad=f"proactive_tasks:plan_enc:{task_id}"
            )
            return plan.get("approval_id") == ref
        except CryptoError:
            return False

    async def claim(
        self, approval: Approval, current: dict | None, *, delivery=None
    ) -> bool | int | None:
        """Only the winner may dispatch or report a stale review. A crash never reopens it."""
        async with self._pool.acquire() as conn, conn.transaction():
            if not await self._ready(conn) and approval.review:
                return None
            row = await conn.fetchrow(
                "SELECT * FROM pending_approvals WHERE id=$1 AND status='approved'"
                " AND claimed_at IS NULL FOR UPDATE",
                approval.id,
            )
            if row is None:
                return None
            stored = self._to_approval(row)
            valid = (
                bool(current)
                and stored == approval
                and stored.review == current
                and (
                    stored.decided_by == "user"
                    or stored.decided_by in current.get("approval_chats", current["destinations"])
                )
            )
            operation = await conn.fetchrow(
                "SELECT * FROM write_operations WHERE approval_id=$1 AND status='reserved'"
                " AND dispatched_at IS NULL FOR UPDATE",
                approval.id,
            )
            if valid and current.get("observation") is True:
                valid = operation is None and delivery is None
            elif valid and operation:
                try:
                    binding = self._cipher.decrypt_json(
                        operation["binding_enc"],
                        aad=f"write_operations:binding_enc:{operation['id']}",
                    )
                    valid = (
                        binding == {**_review_binding(current), "approval_id": approval.id}
                        and operation["expires_at"] == stored.expires_at
                    )
                except CryptoError:
                    valid = False
            else:
                valid = False
            task_id = (stored.review or {}).get("origin", {}).get("reference", {}).get("task_id")
            if valid and task_id is not None:
                valid = await self._task_current(conn, task_id, approval.id)
            claimed = await conn.fetchval(
                "UPDATE pending_approvals SET claimed_at=clock_timestamp() WHERE id=$1"
                " RETURNING $2::boolean AND expires_at > claimed_at",
                approval.id,
                valid,
            )
            if claimed and not await _time_review(conn, current["origin"], approval.id, claim=True):
                return False
            if claimed and delivery:
                await self._queue(conn, operation["id"], binding, delivery, stored.expires_at)
                return operation["id"]
            if claimed and operation:
                await conn.execute(
                    "UPDATE write_operations SET status='dispatched', dispatched_at=clock_timestamp()"
                    " WHERE approval_id=$1",
                    approval.id,
                )
            return claimed

    async def finish_review(self, approval_id: int, outcome: ToolOutcome) -> int | None:
        status = {
            "ok": EXECUTED,
            "empty": EXECUTED,
            "pending": "waiting",
            "partial": "partial",
            "uncertain": "uncertain",
        }.get(outcome.status, FAILED)
        async with self._pool.acquire() as conn, conn.transaction():
            await self._record(conn, outcome, None, approval_id)
            await _finish_time_review(conn, approval_id, status)
            tool = await conn.fetchval(
                "UPDATE pending_approvals SET status=$1, media_id=NULL WHERE id=$2"
                " AND status IN ('approved','uncertain') RETURNING tool_name",
                status,
                approval_id,
            )
            if tool:
                pending = await self._audit.enqueue(
                    conn,
                    actor="agent",
                    tool_name=tool,
                    decision="info",
                    outcome="executed after approval"
                    if status == EXECUTED
                    else "could not run after approval"
                    if status == FAILED
                    else outcome.status,
                    params={
                        "approval_id": approval_id,
                        "status": outcome.status,
                        "receipt": outcome.receipt,
                    },
                )

        if tool:
            return await self._audit.append(pending_id=pending)

    async def mark_executed(self, approval_id: int) -> None:
        await self.finish_review(approval_id, ToolOutcome.ok("Executed after approval."))

    async def mark_failed(self, approval_id: int) -> None:
        await self.finish_review(approval_id, ToolOutcome.error("Could not run after approval."))

    async def fail_pending_matching(self, tool_prefix: str, reason: str) -> int:
        """Fail every still-pending approval for one app. Used when a
        provider connection is revoked or needs reconnecting: an approval
        for a tool that no longer exists must not keep offering a run."""
        async with self._pool.acquire() as conn, conn.transaction():
            rows = await conn.fetch(
                "UPDATE pending_approvals SET status = 'failed', media_id = NULL, telegram_card_enc=NULL"
                " WHERE status = 'pending' AND left(tool_name, length($1)) = $1"
                " RETURNING id, tool_name",
                tool_prefix,
            )
            for row in rows:
                await _finish_time_review(conn, row["id"], FAILED)
                pending = await self._audit.enqueue(
                    conn,
                    actor="system",
                    tool_name=row["tool_name"],
                    decision="info",
                    outcome=reason,
                )
        if rows:
            await self._audit.append(pending_id=pending)
        return len(rows)

    async def expire_overdue(self) -> int:
        """Flip pending rows past their TTL to expired; audit each."""
        await self._pool.execute(
            "DELETE FROM write_operations WHERE expires_at <= now() AND status NOT IN ('queued','typing','canceling') AND (wake_at IS NULL OR status <> 'dispatched')"
        )
        async with self._pool.acquire() as conn, conn.transaction():
            rows = await conn.fetch(
                "UPDATE pending_approvals SET status = 'expired', telegram_card_enc=NULL"
                " WHERE (status='pending' OR (status='approved' AND claimed_at IS NULL)) AND expires_at <= now()"
                " RETURNING id, tool_name, params_enc"
            )
            for row in rows:
                await retire_whatsapp_prompt(conn, row["id"])
                await _finish_time_review(conn, row["id"], "expired")
                try:
                    _, params = _unpack(
                        self._cipher.decrypt_json(row["params_enc"], aad=_aad(row["id"]))
                    )
                except CryptoError:
                    log.warning("expired approval %s had undecryptable params", row["id"])
                    params = {}
                pending = await self._audit.enqueue(
                    conn,
                    actor="system",
                    tool_name=row["tool_name"],
                    decision="info",
                    params=params,
                    outcome="approval expired",
                )
        if rows:
            await self._audit.append(pending_id=pending)
        return len(rows)

    async def get(self, approval_id: int) -> Approval | None:
        row = await self._pool.fetchrow(
            "SELECT id, tool_name, status, created_at, expires_at, decided_at,"
            " decided_by, rules_matched_enc, note_enc, params_enc"
            " FROM pending_approvals WHERE id = $1",
            approval_id,
        )
        if row is None:
            return None
        return self._to_approval(row)

    async def find_pending(
        self,
        tool_name: str,
        params: dict[str, Any],
        definition_digest: str = "",
        review: dict | None = None,
    ) -> Approval | None:
        """The still-pending approval for this exact call, if one exists —
        the park path asks the user once per request, never twice."""
        for approval in await self.list_pending():
            if (
                approval.tool_name == tool_name
                and approval.params == params
                and approval.definition_digest == definition_digest
                and approval.review == review
            ):
                return approval
        return None

    async def list_pending(self, limit: int | None = None, offset: int = 0) -> list[Approval]:
        query = (
            "SELECT id, tool_name, status, created_at, expires_at, decided_at,"
            " decided_by, rules_matched_enc, note_enc, params_enc"
            " FROM pending_approvals WHERE status = 'pending' AND expires_at > now()"
            " ORDER BY created_at"
        )
        if limit is None:
            rows = await self._pool.fetch(query)
        else:
            rows = await self._pool.fetch(query + " LIMIT $1 OFFSET $2", limit, max(0, offset))
        return [self._to_approval(row) for row in rows]

    def _to_approval(self, row: asyncpg.Record) -> Approval:
        try:
            value = self._cipher.decrypt_json(row["params_enc"], aad=_aad(row["id"]))
            revision, params = _unpack(value)
        except CryptoError:
            value, revision, params = {}, "", {}
        binding = value[2] if isinstance(value, list) and len(value) == 3 else {}
        approval = Approval(
            id=row["id"],
            tool_name=row["tool_name"],
            params=params,
            status=row["status"],
            definition_digest=revision,
            created_at=row["created_at"],
            expires_at=row["expires_at"],
            decided_at=row["decided_at"],
            decided_by=row["decided_by"],
            rules_matched=_sealed_text(
                self._cipher, row.get("rules_matched_enc"), _AAD_RULES.format(row["id"])
            ),
            note=_sealed_text(self._cipher, row.get("note_enc"), _AAD_NOTE.format(row["id"])),
        )
        if (
            binding.get("version") == 1
            and binding["tool"] == approval.tool_name
            and binding["expires"] == approval.expires_at.isoformat()
            and binding["rule"] == approval.rules_matched
            and binding["note"] == approval.note
            and binding["by"] == approval.decided_by
            and binding["at"] == (approval.decided_at.isoformat() if approval.decided_at else None)
            and (
                approval.status not in (PENDING, APPROVED, DENIED)
                or binding["decision"] == approval.status
            )
        ):
            review = binding["review"]
            if review and "action" in review:
                approval.review = review
        return approval
