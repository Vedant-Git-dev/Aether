"""The facts layer: durable claims Aether holds, with provenance.

A fact is a small, typed claim about the world — the user's timezone, a
standing rule, a preference, a value observed in a message. It is what "what's
my X" and "how do I like Y" answer from, and it is what the core-facts block
puts in front of the model.

Everything the user wrote or received is sealed here. The row keeps only a
subject identity id, a keyed blind token over (subject, key), the status word
and storage bookkeeping in plaintext; the key, value, valid window, provenance
and confidence live in the sealed body. Equality lookup goes through the token,
so Postgres never reads a plaintext claim.

Consolidation is deterministic and is the whole point of the layer: a candidate
fact is compared with the active claims for its (subject, key) and becomes one
of ADD, IGNORE, SUPERSEDE or DISPUTED. A superseded claim is never overwritten —
its ``valid_until`` is set and its status changes, so the history stays. A fact
arriving from untrusted content cannot establish a reserved claim (identity,
contacts, policy, watches); it is held disputed for owner review.

The store is read whole-active into memory: facts are curated and few, so the
core-facts block ranks them in process rather than asking Postgres to sort a
column it is not allowed to read.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import asyncpg

from ..authz.audit import AuditLog
from ..memory.storage import guard_write
from .crypto import Cipher

log = logging.getLogger("aether.memory.facts")

# status vocabulary (plaintext)
ACTIVE = "active"
SUPERSEDED = "superseded"
DISPUTED = "disputed"
# the owner ended the claim: the row stays for its history, the claim never
# reads back (forget, plan.md section 12.12)
FORGOTTEN = "forgotten"

# consolidation outcomes
ADDED = "added"
IGNORED = "ignored"
SUPERSEDES = "superseded"
DISPUTES = "disputed"
REFUSED = "refused"

# the four shapes a claim can take. A durable claim the user stated (a
# preference, rule, identity, contact or policy) is never silently overwritten
# by a conflicting external claim.
FACT = "fact"
PREFERENCE = "preference"
RULE = "rule"
IDENTITY = "identity"
CONTACT = "contact"
POLICY = "policy"

OWNER_LABELS = frozenset({"user", "me", "i", "owner", "myself"})
TYPES = (FACT, PREFERENCE, RULE, IDENTITY, CONTACT, POLICY)
DURABLE_TYPES = (PREFERENCE, RULE, IDENTITY, CONTACT, POLICY)

# The claim domains untrusted content may not establish on its own: who the
# user is, how to reach them, what Aether may do, and what it should watch for.
# A candidate naming one of these from a non-owner source is held disputed and
# asked about once instead of becoming active.
_RESERVED_WORDS = frozenset(
    {
        "identity",
        "name",
        "email",
        "address",
        "phone",
        "contact",
        "password",
        "passwd",
        "secret",
        "token",
        "apikey",
        "api",
        "policy",
        "permission",
        "watch",
        "alert",
        "reminder",
    }
)
_RESERVED_RE = re.compile(
    r"[^a-z0-9]*(?:" + "|".join(_RESERVED_WORDS) + r")s?[^a-z0-9]*",
    re.IGNORECASE,
)
_VALUE_CAP = 500
_KEY_CAP = 80

# the question asked once about a disputed fact
_QUESTION = (
    "ask once, in your own words, whether {claim} is right — you could not "
    "confirm it from the user directly, so it stays unusable until they say so"
)


def _aad(fact_id: int) -> str:
    return f"facts:body_enc:{fact_id}"


def normalize_key(key: str) -> str:
    """The equality key: lowercased, collapsed, bounded."""
    return " ".join((key or "").split()).lower()[:_KEY_CAP]


def normalize_value(value: str) -> str:
    """The comparison form of a value — not what is stored (the original
    words are kept), only what decides whether two claims agree."""
    return " ".join((value or "").split()).lower()


def is_reserved_key(key: str) -> bool:
    """True when a claim names a domain untrusted content may not establish."""
    return bool(_RESERVED_RE.search(normalize_key(key)))


@dataclass(frozen=True)
class Fact:
    id: int
    subject_identity_id: int | None
    subject: str
    key: str
    value: str
    type: str
    status: str
    valid_from: datetime
    valid_until: datetime | None
    provenance: tuple[int, ...]
    confidence: float
    trusted: bool
    created_at: datetime
    asked: bool = False
    origin: str = "legacy"

    def is_valid(self, now: datetime) -> bool:
        if self.status != ACTIVE:
            return False
        if self.valid_from > now:
            return False
        return self.valid_until is None or self.valid_until > now


@dataclass
class Consolidation:
    """What one candidate fact did."""

    outcome: str
    fact: Fact | None = None

    @property
    def stored(self) -> bool:
        return self.fact is not None


class Facts:
    """The sealed store of durable claims, with deterministic consolidation."""

    def __init__(
        self,
        pool: asyncpg.Pool,
        cipher: Cipher,
        audit: AuditLog | None = None,
        *,
        max_active: int = 500,
    ) -> None:
        self._pool = pool
        self._cipher = cipher
        self._audit = audit
        self._max_active = max_active

    def _token(self, subject_identity_id: int | None, subject: str, key: str) -> bytes:
        """The equality key: the resolved identity when there is one, and the
        normalized subject label otherwise, so two people's same-named key
        never collide."""
        label = " ".join((subject or "").split()).lower()
        return self._cipher.blind_token(
            "fact_key", f"{subject_identity_id or 0}\x1f{label}\x1f{key}"
        )

    # -- consolidation ------------------------------------------------------

    async def consolidate(
        self,
        *,
        subject_identity_id: int | None,
        key: str,
        value: str,
        subject: str = "",
        type: str = FACT,
        provenance: list[int] | tuple[int, ...] = (),
        trusted: bool = True,
        inferred: bool = False,
        confidence: float = 1.0,
        valid_from: datetime | None = None,
        actor: str = "system",
        now: datetime | None = None,
    ) -> Consolidation:
        """Compare one candidate claim with the active facts for its key.

        Provenance is mandatory: a claim that cannot name where it came from
        is refused rather than stored as an orphan belief.
        """
        now = now or datetime.now(UTC)
        clean_key = normalize_key(key)
        clean_value = (value or "").strip()[:_VALUE_CAP]
        value_key = normalize_value(clean_value)
        clean_subject = " ".join((subject or "").split())[:80]
        if not clean_key or not clean_value:
            return Consolidation(REFUSED)
        if not provenance:
            return Consolidation(REFUSED)
        raw_type = str(type or FACT).strip().lower()
        claim_type = raw_type if raw_type in TYPES else FACT
        token = self._token(subject_identity_id, clean_subject, clean_key)
        provenance_ids = tuple(dict.fromkeys(int(event_id) for event_id in provenance))
        # Classifier output is never a direct assertion, including output
        # extracted from the owner's own words. Keep legacy observations
        # inspectable without treating them as a confirmed profile.
        origin = "inference" if inferred else "statement" if trusted else "outside"
        protected = (
            claim_type in DURABLE_TYPES
            or is_reserved_key(clean_key)
            or clean_subject.lower() in OWNER_LABELS
        )
        async with self._pool.acquire() as conn, conn.transaction():
            await guard_write(conn)
            # Serialize even an empty slot across processes. Do not hold the
            # connection during audit (which has its own transaction).
            await conn.execute(
                "SELECT pg_advisory_xact_lock($1)", int.from_bytes(token[:8], signed=True)
            )
            existing = await self._matching(token, conn)
            active = [f for f in existing if f.status == ACTIVE]
            for f in existing:
                if normalize_value(f.value) != value_key:
                    continue
                if f.status in (FORGOTTEN, SUPERSEDED):
                    if not trusted or inferred or set(provenance_ids).intersection(f.provenance):
                        return Consolidation(REFUSED)
                elif not trusted or inferred or (f.status == ACTIVE and f.origin == "statement"):
                    return Consolidation(IGNORED, f)
            # An unscoped conversation can retain an observation for inspection,
            # never a rule or identity. Scoped conversations bypass extraction.
            provisional = (
                inferred and claim_type in (FACT, PREFERENCE) and not is_reserved_key(clean_key)
            )
            disputed = (not trusted or inferred) and (
                bool(active) or (protected and not provisional)
            )
            if not disputed and trusted and not inferred:
                await self._end(conn, [f for f in existing if f.status in (ACTIVE, DISPUTED)], now)
            fact = await self._insert(
                conn,
                subject_identity_id,
                clean_subject,
                clean_key,
                clean_value,
                claim_type,
                DISPUTED if disputed else ACTIVE,
                provenance_ids,
                trusted and not inferred,
                confidence,
                valid_from or now,
                None,
                origin,
            )
            outcome = DISPUTES if disputed else SUPERSEDES if active else ADDED
        await self._audit_outcome(actor, outcome, fact, "")
        return Consolidation(outcome, fact)

    async def _matching(self, token: bytes, conn) -> list[Fact]:
        rows = await conn.fetch(
            "SELECT id, subject_identity_id, status, body_enc, created_at FROM facts"
            " WHERE key_token = $1 ORDER BY id DESC FOR UPDATE",
            token,
        )
        out: list[Fact] = []
        for row in rows:
            fact = self._to_fact(row)
            if fact is not None:
                out.append(fact)
        return out

    async def _insert(
        self,
        conn,
        subject_identity_id: int | None,
        subject: str,
        key: str,
        value: str,
        claim_type: str,
        status: str,
        provenance: tuple[int, ...],
        trusted: bool,
        confidence: float,
        valid_from: datetime,
        valid_until: datetime | None,
        origin: str,
    ) -> Fact:
        body = {
            "origin": origin,
            "subject": subject,
            "key": key,
            "value": value,
            "type": claim_type,
            "valid_from": valid_from.isoformat(),
            "valid_until": valid_until.isoformat() if valid_until else None,
            "provenance": list(provenance),
            "confidence": max(0.0, min(1.0, float(confidence))),
            "trusted": bool(trusted),
            "asked": False,
        }
        token = self._token(subject_identity_id, subject, key)
        row = await conn.fetchrow(
            "INSERT INTO facts (subject_identity_id, key_token, status,"
            " body_enc, key_version) VALUES ($1, $2, $3, $4, $5)"
            " RETURNING id, created_at",
            subject_identity_id,
            token,
            status,
            b"",  # placeholder until the id exists; replaced below, same transaction
            self._cipher.key_id,
        )
        fact_id = row["id"]
        await conn.execute(
            "UPDATE facts SET body_enc = $1 WHERE id = $2",
            self._cipher.encrypt_json(body, aad=_aad(fact_id)),
            fact_id,
        )
        return Fact(
            id=fact_id,
            subject_identity_id=subject_identity_id,
            subject=subject,
            key=key,
            value=value,
            type=claim_type,
            status=status,
            valid_from=valid_from,
            valid_until=valid_until,
            provenance=provenance,
            confidence=body["confidence"],
            trusted=trusted,
            created_at=row["created_at"],
            origin=origin,
        )

    async def _end(self, conn, facts, now):
        if facts:
            await conn.executemany(
                "UPDATE facts SET status='superseded',body_enc=$1,key_version=$2 WHERE id=$3 AND status IN ('active','disputed')",
                [
                    (
                        self._cipher.encrypt_json(_fact_body(f, valid_until=now), _aad(f.id)),
                        self._cipher.key_id,
                        f.id,
                    )
                    for f in facts
                ],
            )

    async def resolve(self, conn, fact_id: int):
        """Close the reviewed slot; the owner's replacement lives only in the workspace."""
        token = await conn.fetchval("SELECT key_token FROM facts WHERE id=$1", fact_id)
        if not token:
            raise ValueError
        rows = await self._matching(token, conn)
        live = [f for f in rows if f.status in (ACTIVE, DISPUTED)]
        if not any(f.id == fact_id for f in live):
            raise ValueError
        await self._end(conn, live, datetime.now(UTC))

    async def review(self, limit):
        rows = await self._pool.fetch(
            "SELECT id, subject_identity_id, status, body_enc, created_at FROM facts WHERE status IN ('active','disputed') ORDER BY id DESC LIMIT $1",
            limit,
        )
        now = datetime.now(UTC)
        return [
            f
            for row in rows
            if (f := self._to_fact(row)) and (f.status == DISPUTED or f.is_valid(now))
        ]

    async def forget(self, fact_id: int) -> bool:
        """End one claim for good: it leaves every read, and the row keeps
        only its provenance history. Nothing user-written is rewritten."""
        fact = await self.get(fact_id)
        if fact is None:
            return False
        result = await self._pool.execute(
            "UPDATE facts SET status = $1, body_enc = $2 WHERE id = $3",
            FORGOTTEN,
            self._cipher.encrypt_json(
                _fact_body(fact, valid_until=datetime.now(UTC)),
                aad=_aad(fact.id),
            ),
            fact.id,
        )
        return result.endswith(" 1")

    async def supersede_for_event(self, event_id: int, *, now: datetime | None = None) -> int:
        """End every active claim whose provenance names one forgotten event.

        The source is gone, so the belief is no longer supported. Superseded,
        never deleted — the claim's own history still explains itself.
        Returns how many claims ended.
        """
        now = now or datetime.now(UTC)
        rows = await self._pool.fetch(
            "SELECT id, subject_identity_id, status, body_enc, created_at FROM facts"
            " WHERE status = $1 ORDER BY id DESC LIMIT $2",
            ACTIVE,
            self._max_active,
        )
        targeted = [
            fact
            for row in rows
            if (fact := self._to_fact(row)) is not None and event_id in fact.provenance
        ]
        if targeted:
            async with self._pool.acquire() as conn, conn.transaction():
                await guard_write(conn)
                await self._end(conn, targeted, now)
        return len(targeted)

    async def _audit_outcome(self, actor: str, outcome: str, fact: Fact | None, note: str) -> None:
        if self._audit is None:
            return
        await self._audit.append(
            actor=actor,
            tool_name="fact",
            decision="info",
            params={
                "outcome": outcome,
                "fact_type": fact.type if fact is not None else "",
                "fact_id": fact.id if fact is not None else 0,
            },
            outcome=note or f"fact {outcome}",
        )

    # -- reads --------------------------------------------------------------

    async def active(self, now: datetime | None = None, limit: int | None = None) -> list[Fact]:
        """Every active fact valid now — the core-facts block's own read."""
        now = now or datetime.now(UTC)
        rows = await self._pool.fetch(
            "SELECT id, subject_identity_id, status, body_enc, created_at FROM facts"
            " WHERE status = $1 ORDER BY id DESC LIMIT $2",
            ACTIVE,
            limit or self._max_active,
        )
        facts = [fact for row in rows if (fact := self._to_fact(row)) is not None]
        return [fact for fact in facts if fact.is_valid(now)]

    async def for_subject(
        self, subject_identity_id: int, *, now: datetime | None = None, limit: int = 50
    ) -> list[Fact]:
        now = now or datetime.now(UTC)
        rows = await self._pool.fetch(
            "SELECT id, subject_identity_id, status, body_enc, created_at FROM facts"
            " WHERE subject_identity_id = $1 AND status = $2 ORDER BY id DESC LIMIT $3",
            subject_identity_id,
            ACTIVE,
            limit,
        )
        facts = [fact for row in rows if (fact := self._to_fact(row)) is not None]
        return [fact for fact in facts if fact.is_valid(now)]

    async def get(self, fact_id: int) -> Fact | None:
        row = await self._pool.fetchrow(
            "SELECT id, subject_identity_id, status, body_enc, created_at FROM facts WHERE id = $1",
            fact_id,
        )
        return self._to_fact(row) if row else None

    # -- the ask-once exchange ----------------------------------------------

    async def pending_questions(self, limit: int = 3, now: datetime | None = None) -> list[Fact]:
        """Disputed claims surfaced once, on a human turn only."""
        now = now or datetime.now(UTC)
        rows = await self._pool.fetch(
            "SELECT id, subject_identity_id, status, body_enc, created_at FROM facts"
            " WHERE status = $1 ORDER BY id DESC LIMIT 200",
            DISPUTED,
        )
        found = [fact for row in rows if (fact := self._to_fact(row)) is not None]
        pending = [fact for fact in found if not fact.asked]
        pending.sort(key=lambda fact: fact.created_at, reverse=True)
        return pending[:limit]

    async def mark_asked(self, fact_ids: list[int]) -> None:
        """Record that the one question was put to the user, so it is not
        repeated — the marker rides the sealed body like every other field."""
        for fact_id in fact_ids:
            fact = await self.get(fact_id)
            if fact is None or fact.asked:
                continue
            await self._pool.execute(
                "UPDATE facts SET body_enc=$1,key_version=$3 WHERE id=$2 AND status='disputed'",
                self._cipher.encrypt_json(
                    {**_fact_body(fact, valid_until=fact.valid_until), "asked": True},
                    aad=_aad(fact.id),
                ),
                fact_id,
                self._cipher.key_id,
            )

    def question_text(self, fact: Fact) -> str:
        """One disputed claim as the words the model should use."""
        claim = f'"{fact.value}" as {fact.key}'
        return _QUESTION.format(claim=claim)

    # -- internals ----------------------------------------------------------

    def _to_fact(self, row: asyncpg.Record) -> Fact | None:
        fact_id = int(row["id"])
        try:
            body = self._cipher.decrypt_json(row["body_enc"], aad=_aad(fact_id))
        except Exception:
            log.warning("fact %s body undecryptable — skipped", fact_id)
            return None
        if not isinstance(body, dict):
            return None
        return Fact(
            id=fact_id,
            subject_identity_id=row["subject_identity_id"],
            subject=str(body.get("subject") or ""),
            key=str(body.get("key") or ""),
            value=str(body.get("value") or ""),
            type=str(body.get("type") or FACT),
            status=row["status"],
            valid_from=_optional_time(body.get("valid_from")) or row["created_at"],
            valid_until=_optional_time(body.get("valid_until")),
            provenance=tuple(int(item) for item in (body.get("provenance") or []) if _is_int(item)),
            confidence=_as_float(body.get("confidence"), 1.0),
            trusted=bool(body.get("trusted", True)),
            created_at=row["created_at"],
            asked=bool(body.get("asked", False)),
            origin=body.get("origin", "legacy"),
        )


def _fact_body(fact: Fact, *, valid_until: datetime | None) -> dict[str, Any]:
    """The sealed body every end-of-life write persists — the same fields the
    insert wrote, with the window closed and nothing reworded."""
    return {
        "subject": fact.subject,
        "key": fact.key,
        "value": fact.value,
        "type": fact.type,
        "valid_from": fact.valid_from.isoformat(),
        "valid_until": valid_until.isoformat() if valid_until else None,
        "provenance": list(fact.provenance),
        "confidence": fact.confidence,
        "trusted": fact.trusted,
        "asked": fact.asked,
        "origin": fact.origin,
    }


def _optional_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _is_int(value: Any) -> bool:
    try:
        int(value)
    except (TypeError, ValueError):
        return False
    return True


def _as_float(value: Any, fallback: float) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return fallback
