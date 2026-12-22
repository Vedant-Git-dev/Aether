"""Reviewed, version-bound checks. Neither a proposal nor a work resume grants dispatch."""

import hashlib
import time

from ..scope import AccessChanged
from .methods import safe
from .storage import OutputUnavailable

PANEL = ("delegate", "continue_checks")
ACTIONS = (*PANEL, "propose_checks", "stop_checks")
PARAMS = ("required_text", "forbidden_text", "word_limit")
LIMITS = ("output", "version", "hours", "review_mode")
OPEN = ("ready", "review", "paused", "proposed")
MESSAGES = {
    "proposed": "Proposed checks only. Review in Tasks before starting.",
    "ready": "Queued for the next available worker cycle.",
    "paused": "Paused. Continue the checks separately after resuming the objective.",
    "review": "Review this result before continuing.",
    "stopped": "Stopped. Earlier results are historical only.",
    "complete": "All checks passed. Review the results before accepting the work.",
    "mismatch": "The draft did not meet a requirement. Review it before making another plan.",
    "expired": "The time limit passed. Review a new plan to start again.",
    "denied": "Permission or the input changed. Review a new plan.",
    "failed": "The check failed. No result was confirmed.",
    "partial": "The check returned only a partial result. Review before starting again.",
    "uncertain": "The result could not be verified. No automatic retry.",
    "missing": "No measurement was returned. No automatic retry.",
    "pending": "A decision is needed. No action has been authorized.",
    "blocked": "This check is unavailable. Choose a supported plan.",
}


def available(store):
    config = store.config
    return bool(
        store.enabled
        and config
        and config.continuity_ceiling == "delegation"
        and config.proactive.enabled
        and "draft_review" in config.proactive.skills
    )


def binding(store, home):
    if home == "owner-panel":
        return home
    if store.endpoints:
        return next(
            (session for scope, session in store.endpoints().values() if scope.key == home), None
        )
    return None


def source(body, target, rev):
    output = next((o for o in body.get("outputs", ()) if o["id"] == target["output"]), None)
    if (
        not output
        or output.get("request")
        or output.get("access", rev) != rev
        or output["selected"] != target["version"]
    ):
        raise AccessChanged
    version = output["versions"][target["version"] - 1]
    if (
        version["kind"] != "draft"
        or hashlib.sha256(version["draft"].encode()).hexdigest() != version["digest"]
    ):
        raise AccessChanged
    return output, version


def validate(edit):
    checks = {k for k in PARAMS if getattr(edit, k)}
    if (
        not checks
        or (edit.forbidden_text and edit.forbidden_text in edit.required_text)
        or not safe([edit.required_text, edit.forbidden_text])
    ):
        raise ValueError("Choose compatible checks without credentials.")
    return checks.union(LIMITS)


def invalid(store, body, rev, expected):
    plan = body["delegation"]
    if time.time() >= plan["expires"]:
        return "expired"
    if (
        not available(store)
        or plan["revision"] != expected
        or plan["access"] != rev
        or not plan["binding"]
        or plan["binding"] != binding(store, body["home"])
    ):
        return "denied"
    try:
        _, version = source(body, plan, rev)
    except AccessChanged:
        return "denied"
    if version["digest"] != plan["digest"]:
        return "denied"
    return None


def apply(store, body, status, edit):
    plan = body.get("delegation")
    if edit.action == "stop_checks":
        if not plan or plan["state"] not in OPEN:
            raise AccessChanged
        plan["state"] = "stopped"
        return MESSAGES["stopped"]
    if status != "active" or not available(store):
        raise AccessChanged
    if edit.action == "continue_checks":
        if (
            not plan
            or plan["state"] not in ("paused", "review")
            or invalid(store, body, edit.access_revision, edit.revision)
        ):
            raise AccessChanged
        plan.update(state="ready", revision=edit.revision + 1, authorized=edit.revision + 1)
        return "Continued from the last verified check."
    if plan and plan["state"] in ("ready", "paused", "review"):
        raise OutputUnavailable("Stop the previous checks before replacing them.")
    target = {k: getattr(edit, k) for k in validate(edit)}
    _, version = source(body, target, edit.access_revision)
    session = binding(store, body["home"])
    if not session:
        raise AccessChanged
    proposed = edit.action == "propose_checks"
    body["delegation"] = dict(
        **target,
        state="proposed" if proposed else "ready",
        steps=[k for k in PARAMS if k in target],
        results=[],
        binding=session,
        access=edit.access_revision,
        expires=time.time() + edit.hours * 3600,
        authorized=edit.revision + 1,
        revision=edit.revision + 1,
        digest=version["digest"],
    )
    return (
        MESSAGES["proposed"]
        if proposed
        else "Started the reviewed draft checks. Work notices are controlled separately in Tasks."
    )


def after_checkpoint(body, edit, current):
    # Only merge restrictive intent over progress by this very grant. Never
    # apply a delayed control over another owner edit or a replacement plan.
    plan = body.get("delegation")
    if (
        plan
        and edit.action in ("pause", "cancel", "redirect", "stop_checks")
        and plan["authorized"] <= edit.revision < current == plan["revision"]
        and plan["state"] in ("ready", "review")
    ):
        return edit.model_copy(update={"revision": current})
    return edit


def transition(body, edit):
    plan = body.get("delegation")
    if not plan:
        return
    if edit.action == "remove_output" and plan["output"] == edit.output:
        del body["delegation"]
    elif edit.action in ("redirect", "revise_output", "select_output", "request_revision") and (
        edit.action == "redirect" or plan["output"] == edit.output
    ):
        plan["state"] = "stopped"
    elif plan["state"] in ("ready", "review", "paused") and edit.action in ("resume", "pause"):
        plan.update(state="paused", revision=edit.revision + 1)


def describe(item, body, session, rev, *, panel, room):
    enabled = bool(session)
    plan = body.get("delegation")
    if plan and plan["state"] in OPEN:
        item["actions"].append("stop_checks")
    can_start = (
        enabled
        and item["status"] == "active"
        and any(o.get("kind") == "draft" and not o["request"] for o in item.get("outputs", ()))
    )
    if can_start and (not plan or plan["state"] not in ("ready", "paused", "review")):
        item["actions"].append("delegate" if panel else "propose_checks")
    if not plan:
        return
    if plan["access"] != rev or session != plan["binding"]:
        if panel:
            item["delegation"] = {
                "plain": MESSAGES["denied"]
                if session or plan["access"] != rev
                else "Checks unavailable. Check access and background settings."
            }
        return
    state = plan["state"]
    if state in OPEN and state != "proposed" and time.time() >= plan["expires"]:
        state = "expired"

    if panel and can_start and state in ("paused", "review"):
        item["actions"].append("continue_checks")
    plain = MESSAGES[state]
    if state == "ready" and not room:
        plain = "Waiting for daily worker capacity. No check will run after the time limit."
    remaining = len(plan["steps"]) - len(plan["results"]) if state in OPEN else 0
    item["delegation"] = {
        "plain": plain,
        "results": plan["results"],
        "limits": f"{len(plan['results'])} of {len(plan['steps'])} checks verified. Up to {remaining} more worker slots. No model or sandbox cost.",
        "target": {k: plan[k] for k in (*LIMITS, *plan["steps"])},
    }
    if state in OPEN and state != "proposed":
        item["delegation"]["minutes"] = max(0, int((plan["expires"] - time.time()) // 60))
