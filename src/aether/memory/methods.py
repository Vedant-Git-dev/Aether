"""Owner-reviewed planning notes, owned by (and forgotten with) one objective.

Only direct progress confirmations enter the compact journal. No event, model
answer, tool receipt or prior method is an input to suggestion generation.
"""

from datetime import UTC, datetime, timedelta

FIELDS = ("purpose", "steps", "checks", "exclusions", "reach")
REVIEW = {"accept_method", "revise_method", "reject_method", "remove_method", "restore_method"}
SCOPE = {
    "local": "Only this objective",
    "matching": "Same conversation and identical success criteria",
}


def confirm(body, edit):
    journal = body.setdefault("confirmed", [])
    if not safe([edit.note]) or any(
        row["note"].casefold() == edit.note.casefold() for row in journal
    ):
        return
    journal.append(
        {"revision": edit.revision + 1, "note": edit.note, "time": datetime.now(UTC).timestamp()}
    )
    del journal[:-8]


def safe(fields):
    from ..workspace.store import looks_like_secret

    return not looks_like_secret("\n".join(fields))


def suggestion(body):
    if body.get("muted") or body.get("method"):
        return None
    cutoff = (datetime.now(UTC) - timedelta(days=30)).timestamp()
    recent = [r for r in body.get("confirmed", []) if r["time"] > cutoff]
    if len(recent) < 2:
        return None
    steps = "\n".join("Verify: " + row["note"] for row in recent[-2:])
    draft = {
        "purpose": body["title"],
        "steps": steps,
        "checks": body.get("success") or "Check the result against the objective.",
        "exclusions": body.get("constraints") or "Do not assume earlier values are current.",
        "reach": "local",
    }
    return draft if safe(draft.values()) else None


def describe(item, body, learning):
    if journal := body.get("confirmed"):
        item["confirmations"] = [
            f"Confirmed in revision {r['revision']}: {r['note']}" for r in journal
        ]
    active = body.get("method")
    if active:
        item["actions"].append("remove_method")
        item["method"] = active
        item["reason"] = (
            "You accepted this planning guide. It grants no permission and schedules nothing."
        )
        if learning:
            item["actions"].append("revise_method")
            if previous := body.get("previous_method"):
                item["previous_method"] = previous
                item["actions"].append("restore_method")
    elif body.get("muted"):
        item["reason"] = "Suggestions dismissed for this objective. Confirmed progress remains."
    elif learning and (draft := suggestion(body)):
        item["suggestion"] = draft
        item["reason"] = (
            "Two distinct results confirmed within 30 days. Review the steps before using them. Nothing is active yet."
        )
        item["actions"].extend(("accept_method", "reject_method"))
    return item


def review(body, edit, learning):
    active = body.get("method")
    action = edit.action
    if action != "remove_method" and not learning:
        raise ValueError
    if action in ("accept_method", "reject_method") and not suggestion(body):
        raise ValueError
    if action in ("revise_method", "remove_method", "restore_method") and not active:
        raise ValueError
    if action in ("remove_method", "reject_method"):
        body.pop("method", None)
        body.pop("previous_method", None)
        body["muted"] = True
        return "Dismissed this method and its versions. Confirmed progress and separate execution records remain."
    if action == "restore_method":
        method = body.get("previous_method")
    else:
        method = {field: getattr(edit, field) for field in FIELDS}
    if (
        not method
        or method == active
        or not safe(method.values())
        or (method["reach"] == "matching" and not body.get("success"))
    ):
        raise ValueError("Review the method and its scope.")
    if active:
        body["previous_method"] = active
    body["method"] = method
    return "Saved the reviewed planning guide. No permissions or schedules changed."


def render(method):
    return (
        f"Purpose: {method['purpose']}\nScope: {SCOPE[method['reach']]}\nSteps: {method['steps']}\n"
        f"Checks: {method['checks']}\nExclusions: {method['exclusions']}"
    )
