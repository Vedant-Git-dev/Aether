"""One local, bounded skill step. Claim, reservation, receipt and checkpoint
share a transaction. Never put a remote or independently effectful skill here.
"""

from ..counters import today
from ..memory import delegation as plans
from ..memory.access import revision
from ..memory.storage import claim_delegated, write_work
from ..scope import AccessChanged
from ..skills.draft_review import DraftReviewSkill
from .store import Opportunity, ProactiveTask
from .worker import RunOutcome


def reconcile(task, outcome):
    if not isinstance(outcome, RunOutcome):
        return "missing", None
    if outcome.refused:
        return "denied", None
    if outcome.failed:
        return "failed", None
    if outcome.approval_id is not None:
        return "pending", None
    if outcome.unresolved is not None:
        if outcome.unresolved in (
            "expired",
            "partial",
            "pending",
            "blocked",
            "missing",
            "denied",
            "failed",
        ):
            return outcome.unresolved, None
        return "uncertain", None
    if outcome.measurement is None:
        return "missing", None
    method = task.plan["method"]
    draft = task.opportunity["draft"]
    value = task.opportunity["value"]
    expected = len(draft.split()) if method == "word_limit" else draft.count(value)
    if (
        outcome.measurement != (task.opportunity_key, expected)
        or type(outcome.measurement[1]) is not int
    ):
        return "uncertain", None
    if method == "word_limit":
        passed = expected <= value
        report = f"{expected} words, limit {value}."
    else:
        required = method == "required_text"
        passed = bool(expected) == required
        report = f"{'Required' if required else 'Excluded'} text: {expected} matches."
    return ("ready" if passed else "mismatch"), report


async def execute(row, body, rev, day):
    plan = body["delegation"]
    index = len(plan["results"])
    method = plan["steps"][index]
    _, version = plans.source(body, plan, rev)
    skill = DraftReviewSkill()
    opportunity = Opportunity(
        f"{row['id']}:{row['revision']}:{index}",
        skill.name,
        skill.description,
        detail={"method": method, "value": plan[method], "draft": version["draft"]},
    )
    if not await skill.revalidate(opportunity, None, None):
        return "blocked", None
    step = await skill.plan(opportunity, None, None)
    if step != {"method": method}:
        return "blocked", None
    task = ProactiveTask(
        id=row["revision"],
        skill=skill.name,
        label=skill.description,
        status="running",
        opportunity_key=opportunity.key,
        opportunity=opportunity.detail,
        plan=step,
        result=None,
        feedback=None,
        feedback_note=None,
        provider=None,
        day=day,
        created_at=row["updated_at"],
        updated_at=row["updated_at"],
        memory_revision=rev,
    )
    return reconcile(task, await skill.run(task, None, None))


async def _check(store, budget, row, body, rev, conn):
    expected = row["revision"]
    if reason := plans.invalid(store, body, rev, expected):
        return reason, 0
    day = today()
    if not await budget.reserve_task(conn, day):
        return None, 0
    if plans.invalid(store, body, rev, expected) or day != today():
        raise AccessChanged  # also rolls back the unused slot
    try:
        reason, result = await execute(row, body, rev, day)
    except Exception:
        # Don't store diagnostic text, which can contain private input.
        return "failed", 1
    if changed := plans.invalid(store, body, rev, expected):
        return changed, 1
    if result:
        plan = body["delegation"]
        plan["results"].append(result)
        if reason == "ready":
            if len(plan["results"]) == len(plan["steps"]):
                reason = "complete"
            elif plan["review_mode"] == "each":
                reason = "review"
    return reason, 1


async def advance(store, budget):
    if not plans.available(store):
        return 0
    async with store.access.pool.acquire() as conn, conn.transaction():
        rev, prefs = await store.access.read(conn)
        if not rev or rev != revision() or not prefs.allows("delegation"):
            return 0
        row = await claim_delegated(conn, store.owners)
        if not row:
            return 0
        body = store.decode(row, None)
        plan = body.get("delegation")
        expected = row["revision"]
        ran = 0
        if plan and row["status"] == "active" and plan["state"] == "ready":
            reason, ran = await _check(store, budget, row, body, rev, conn)
            if reason is None:
                return 0
            plan.update(state=reason, revision=expected + 1)
        saved = await write_work(
            conn,
            store.cipher,
            row["id"],
            store.owners[0],
            store.homes(body["home"])[0],
            row["status"],
            expected,
            body,
        )
        if not saved or store.decode(saved, None) != body:
            raise AccessChanged
        return ran
