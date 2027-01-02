"""Private references between past work and files, never independent access grants."""

from contextlib import contextmanager
from contextvars import ContextVar

from ..authz.approvals import EXECUTED
from ..origin import OriginKind, current_origin
from ..scope import current_scope, require_access, whatsapp_history_key
from .access import revision
from .topics import Topic

VERIFIED_INPUT = "Verified file input to a matching completed action."

_allowed = ContextVar("file_history", default=(False, False))


@contextmanager
def file_history(*, history, decisions):
    token = _allowed.set((history, decisions))
    try:
        yield
    finally:
        _allowed.reset(token)


def history_key():
    scope = current_scope()
    if not scope or current_origin().kind != OriginKind.OWNER_MESSAGE:
        return ""
    return whatsapp_history_key() if scope.surface == "whatsapp" else scope.key


async def related_files(work, transcript, traces, approvals):
    """Only return relationship labels. Re-open every referenced upload separately."""
    history, decisions = _allowed.get()
    key = history_key()
    topic = Topic.for_turn(work)
    if not key or not history or not topic.subject:
        return {}
    await require_access()
    links = {}
    if transcript and hasattr(transcript, "discussions"):
        async for turn in transcript.discussions.archive(key, current_scope().surface):
            if turn.files and not turn.clarification and topic.relevance(turn.question):
                for ref in turn.files:
                    links[ref] = "Referenced in a matching earlier exchange."
    inputs = set()
    if decisions and traces:
        async for trace in traces.archive():
            p = trace.payload
            if (
                p.get("file_history") != key
                or p.get("memory_revision") != revision()
                or not p.get("calls")
            ):
                continue
            request = " ".join(m.get("text", "") for m in p.get("trigger", {}).get("messages", ()))
            for call in p["calls"]:
                context = call.get("file_context")
                if not context or not topic.relevance(
                    request + " " + call["name"].replace("_", " ")
                ):
                    continue
                confirmed = call.get("status") == "ok"
                if call.get("status") == "pending" and call.get("approval_id"):
                    approval = await approvals.get(call["approval_id"])
                    confirmed = bool(approval and approval.status == EXECUTED)
                if not confirmed:
                    continue
                inputs.update(context.get("inputs", ()))
                for ref in context["available"]:
                    links.setdefault(ref, "Available during a matching completed action.")
                for ref in context["inspected"]:
                    links[ref] = "Original inspected before a matching completed action."
    for ref in inputs:
        links[ref] = VERIFIED_INPUT
    await require_access()
    return links
