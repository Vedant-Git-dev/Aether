"""Explicit owner objectives. A reference never grants permission or starts a job."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from ..origin import OriginKind, current_origin
from ..scope import AccessChanged, in_model_context, require_access, scope_key
from . import delegation, handoffs, methods, outputs
from .access import revision
from .focus import Focus
from .lexical import tokenize
from .query import refers_back
from .storage import (
    delete_work,
    method_sources,
    method_tags,
    work_links,
    work_outcomes,
    work_rows,
    write_work,
)

PANEL = "owner-panel"
ACTIONS = {
    "active": (
        "select",
        "rename",
        "redirect",
        "progress",
        "wait",
        "pause",
        "cancel",
        "finish",
        "link",
    ),
    "waiting": ("select", "rename", "redirect", "resume", "pause", "cancel", "link"),
    "paused": ("rename", "resume", "cancel"),
    "completed": ("reopen", "archive"),
    "cancelled": ("archive",),
    "archived": (),
}
STATES = {
    "start": "active",
    "redirect": "active",
    "wait": "waiting",
    "pause": "paused",
    "resume": "active",
    "cancel": "cancelled",
    "finish": "completed",
    "archive": "archived",
    "reopen": "active",
}


class WorkChange(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    action: Literal[
        "start",
        "select",
        "rename",
        "redirect",
        "progress",
        "wait",
        "pause",
        "resume",
        "cancel",
        "finish",
        "archive",
        "reopen",
        "link",
        "forget",
        "accept_method",
        "revise_method",
        "reject_method",
        "remove_method",
        "restore_method",
        "add_output",
        "revise_output",
        "request_revision",
        "select_output",
        "preview_output",
        "download_output",
        "remove_output",
        "propose_checks",
        "delegate",
        "continue_checks",
        "stop_checks",
        "preview_handoff",
        "handoff",
        "revoke_handoff",
    ]
    revision: int = Field(ge=0, lt=2**63)
    access_revision: int = Field(ge=0, lt=2**63)
    title: str = Field(default="", max_length=120)
    objective: str = Field(default="", max_length=1200)
    constraints: str = Field(default="", max_length=600)
    success: str = Field(default="", max_length=600)
    next_step: str = Field(default="", max_length=500)
    note: str = Field(default="", max_length=600)
    kind: Literal["commitment", "approval", "job", "artifact"] | None = None
    reference: int | None = Field(default=None, gt=0, lt=2**63)

    purpose: str = Field(default="", max_length=200)
    steps: str = Field(default="", max_length=1300)
    checks: str = Field(default="", max_length=600)
    exclusions: str = Field(default="", max_length=600)
    reach: Literal["local", "matching"] | None = None

    output: int = Field(default=0, ge=0, lt=2**63)
    version: int = Field(default=0, ge=0, le=8)
    draft: Annotated[str, StringConstraints(strip_whitespace=False, max_length=8192)] = ""
    review: str = Field(default="", pattern="^[0-9a-f]{64}$|^$")
    endpoint: Literal["telegram", "discord", ""] = ""
    destination: Literal["owner-panel", ""] = ""

    required_text: str = Field(default="", max_length=120)
    forbidden_text: str = Field(default="", max_length=120)
    word_limit: int = Field(default=0, ge=0, le=8192)
    hours: int = Field(default=0, ge=0, le=72)
    review_mode: Literal["each", "end", ""] = ""

    def validate_action(self):
        fields = set(self.model_dump(exclude_defaults=True)) - {
            "action",
            "revision",
            "access_revision",
        }
        required = {
            "start": {"title", "objective"},
            "rename": {"title"},
            "redirect": {"objective"},
            "wait": {"note"},
            "progress": {"note"},
            "finish": {"note"},
            "link": {"kind", "reference"},
        }.get(self.action, set())
        if self.action in ("accept_method", "revise_method"):
            required = set(methods.FIELDS)
        if self.action in ("propose_checks", "delegate"):
            required = delegation.validate(self)
        if self.action in outputs.ACTIONS:
            required = outputs.fields(self)
        if self.action in ("preview_handoff", "handoff"):
            required = {"endpoint"}
            if self.output:
                required.update(("output", "version"))
            if self.action == "handoff":
                required.add("review")
        allowed = required.copy()
        if self.action in ("start", "redirect"):
            allowed.update(("constraints", "success", "next_step"))
        if self.action in ("progress", "resume"):
            allowed.update(("note", "next_step"))
        if not required <= fields <= allowed or (self.action == "start") != (self.revision == 0):
            raise ValueError("Check the required details for this change.")


def describe_work(key, revision, status, body, links, enabled):
    actions = list(ACTIONS[status]) if enabled else []
    if body["home"] != PANEL and "link" in actions:
        actions.remove("link")
    if not enabled and status in ("active", "waiting", "paused"):
        actions = ["cancel"]
    source_names = {
        "commitment": "Promise",
        "approval": "Approval",
        "job": "Background job",
        "artifact": "File",
    }
    refs = []
    for kind, item in body["links"]:
        state = links.get((kind, item), "unavailable")
        refs.append(f"{source_names[kind]}: {state.replace('_', ' ')}")
    return dict(
        id=str(key),
        revision=revision,
        status=status,
        closed_as=body.get("closed_as", ""),
        actions=[*actions, "forget"],
        links=refs,
        **{
            k: body.get(k, "")
            for k in (
                "title",
                "objective",
                "constraints",
                "success",
                "next_step",
                "progress",
                "blocker",
                "decision",
            )
        },
    )


class WorkStore:
    """The panel is the owner's management view. Chat always supplies its verified home."""

    def __init__(self, access, *, enabled=False, learning=False, endpoints=None, config=None):
        self.config = config
        self.endpoints = endpoints
        self.access = access
        self.cipher = access.cipher
        self.focus = Focus(access.pool, self.cipher)
        self.enabled = enabled
        self.learning = enabled and learning
        # Single-owner installation. Include prior keys so key rotation doesn't
        # hide a durable objective or require a destructive rebuild.
        self.owners = self.cipher.dedup_tags(b"aether:work:owner")

    def homes(self, home):
        return self.cipher.dedup_tags(b"aether:work:home:" + home.encode())

    def decode(self, row, home):
        body = self.cipher.decrypt_json(
            row["body_enc"], f"work_items:body_enc:{row['id']}:{row['revision']}:{row['status']}"
        )
        if (home and body["home"] != home) or row["scope_token"] not in self.homes(body["home"]):
            raise AccessChanged
        return body

    async def link_operation(self, conn, read, operation):
        """Commit the reference with the reservation, before any external effect.

        Only a verified selection can receive progress. No assistant-authored
        changes, completion transitions or second copy of the receipt.
        """
        key, expected = read.work_revision
        home = scope_key()
        rev, prefs = await self.access.read(conn)
        if (
            not self.enabled
            or not rev
            or rev != revision()
            or not prefs.allows("local")
            or not home
            or home != read.message.scope.key
            or current_origin().kind != OriginKind.OWNER_MESSAGE
            or read.message.message_id not in current_origin().reference.get("message_ids", ())
        ):
            raise AccessChanged
        rows = await work_rows(conn, self.owners, self.homes(home), item=key)
        if (
            not rows
            or rows[0]["revision"] != expected
            or rows[0]["status"] not in ("active", "waiting")
        ):
            raise AccessChanged
        focus = await self.focus.get(home, conn)
        if not focus or focus.selected_at != read.focus.selected_at:
            raise AccessChanged
        body = self.decode(rows[0], home)
        body.pop("handoff", None)
        body["operations"] = [operation, *body.get("operations", [])][:16]
        updated = await write_work(
            conn,
            self.cipher,
            key,
            self.owners[0],
            self.homes(home)[0],
            rows[0]["status"],
            expected,
            body,
        )
        if not updated or self.decode(updated, home) != body:
            raise AccessChanged
        read.work_revision = (key, updated["revision"])

    async def guide(self, row, body):
        """Only an unambiguous accepted version, never a draft or a fuzzy match."""
        if not self.learning or row["status"] != "active":
            return None
        if method := body.get("method"):
            return method, None
        if not body.get("success"):
            return None
        candidates = await method_sources(
            self.access.pool, self.owners, self.homes(body["home"]), method_tags(self.cipher, body)
        )
        if len(candidates) != 1:
            return None
        source = candidates[0]
        other = self.decode(source, body["home"])
        if (
            other.get("success") == body["success"]
            and (method := other.get("method"))
            and method["reach"] == "matching"
        ):
            return method, (source["id"], source["revision"])
        return None

    async def anchor(self, conn, home, state, quote, text):
        """Only a scoped receipt can switch work. Never trust quoted text."""
        target = state.target("") if state.explicit and state.target("") else state.target(quote)
        if not target:
            return ""
        rows = await work_rows(conn, self.owners, self.homes(home), item=UUID(target))
        if not rows or rows[0]["status"] not in ("active", "waiting"):
            return ""
        body = self.decode(rows[0], home)
        if (
            state.explicit
            or quote
            or (refers_back(text) and (not state.anchors or state.anchors[0]["work"] == target))
            or set(tokenize(text)).intersection(tokenize(body["title"] + " " + body["objective"]))
        ):
            state.select(target, explicit=False)
            return target
        return ""

    async def inspect(self, *, home=None, key=None, cursor=None, limit=20, expected=None):
        await require_access()
        if in_model_context() and (not home or home != scope_key()):
            raise AccessChanged
        async with self.access.pool.acquire() as conn, conn.transaction():
            rev, prefs = await self.access.read(conn)
            enabled = bool(self.enabled and rev and prefs.allows("local"))
            if home is not None and (not home or not enabled or revision() != rev):
                raise AccessChanged
            rows = await work_rows(
                conn,
                self.owners,
                self.homes(home) if home else None,
                item=key,
                cursor=cursor,
                limit=limit + 1,
                keys=list(expected) if expected is not None else None,
            )
            if expected is not None and (
                len(rows) != (1 if key else len(expected))
                or any(row["revision"] != expected[row["id"]] for row in rows)
            ):
                raise AccessChanged
            if key and not rows:
                raise LookupError
            pairs = [(r, self.decode(r, home)) for r in rows[:limit]]
            links = await work_links(conn, {tuple(ref) for _, b in pairs for ref in b["links"]})
            items = [
                describe_work(r["id"], r["revision"], r["status"], b, links, enabled)
                for r, b in pairs
            ]
            outcomes = await work_outcomes(
                conn, self.cipher, {op for _, b in pairs for op in b.get("operations", [])}
            )
            endpoints = (
                self.endpoints()
                if self.endpoints and enabled and prefs.allows("handoff") and home is None
                else {}
            )
            learning = enabled and self.learning and prefs.allows("learning")
            checking = enabled and prefs.allows("delegation") and delegation.available(self)
            room = 0
            if checking and any(b.get("delegation", {}).get("state") == "ready" for _, b in pairs):
                from ..counters import DailyCounters
                from ..proactive.budget import Budget

                room = await Budget(DailyCounters(conn), self.config.proactive).exhausted() is None
            for item, (_, body) in zip(items, pairs, strict=True):
                if home is None or learning:
                    methods.describe(item, body, learning)
                outputs.describe(item, body, enabled, rev, panel=home is None)
                delegation.describe(
                    item,
                    body,
                    checking and delegation.binding(self, body["home"]),
                    rev,
                    panel=home is None,
                    room=room,
                )
                if home is None:
                    handoffs.describe(item, body, endpoints, rev)
                item["links"].extend(outcomes[op] for op in body.get("operations", []))
            if enabled:
                selected = await self.focus.selected(conn, {body["home"] for _, body in pairs})
                for item in items:
                    item["selected"] = item["id"] in selected
        await require_access()
        if not await self.access.current(rev):
            raise AccessChanged
        return {
            "items": items,
            "enabled": enabled,
            "access_revision": rev,
            "cursor": items[-1]["id"] if len(rows) > limit else None,
        }

    async def change(self, key: UUID, edit: WorkChange, *, home=None, expected_title=None):
        edit.validate_action()
        await require_access()
        action = edit.action
        if in_model_context() and (
            not home or home != scope_key() or current_origin().kind != OriginKind.APPROVED_CALL
        ):
            raise AccessChanged
        if home is not None and (
            not home
            or revision() != edit.access_revision
            or action in ("forget", "link", *handoffs.ACTIONS, *delegation.PANEL)
        ):
            raise AccessChanged
        if action == "forget":
            async with self.access.change(expected=edit.access_revision, invalidate=True) as conn:
                if not await delete_work(conn, key, edit.revision, self.owners):
                    raise AccessChanged
            return {"plain": "Forgot this work. Separate records and actions were not removed."}
        plain = "Saved the change. No action was scheduled."
        async with self.access.pool.acquire() as conn, conn.transaction():
            rev, prefs = await self.access.read(conn)
            enabled = bool(self.enabled and rev and prefs.allows("local"))
            if (
                rev != edit.access_revision
                or not enabled
                and (
                    home
                    or action
                    not in (
                        "stop_checks",
                        "cancel",
                        "remove_method",
                        "remove_output",
                        "revoke_handoff",
                    )
                )
            ):
                raise AccessChanged
            status = "active"
            if action == "start":
                body = {"home": home or PANEL, "title": edit.title, "links": []}
            else:
                rows = await work_rows(
                    conn, self.owners, self.homes(home) if home else None, item=key
                )
                if not rows:
                    raise LookupError
                row = rows[0]
                body = self.decode(row, home)
                status = row["status"]
                if home is None:
                    edit = delegation.after_checkpoint(body, edit, row["revision"])
                if (
                    row["revision"] != edit.revision
                    or (
                        action not in methods.REVIEW
                        and action not in delegation.ACTIONS
                        and action not in handoffs.ACTIONS
                        and action not in outputs.ACTIONS
                        and action not in ACTIONS[status]
                    )
                    or (expected_title is not None and body["title"] != expected_title)
                ):
                    raise AccessChanged
            if action in delegation.ACTIONS:
                if action != "stop_checks" and not prefs.allows("delegation"):
                    raise AccessChanged
                plain = delegation.apply(self, body, status, edit)
            elif action in handoffs.ACTIONS:
                if action != "revoke_handoff" and not prefs.allows("handoff"):
                    raise AccessChanged
                plain = handoffs.apply(
                    self.cipher, key, body, status, edit, self.endpoints() if self.endpoints else {}
                )
                if action == "preview_handoff":
                    return plain
            elif action in outputs.ACTIONS:
                plain = await outputs.apply(
                    conn, self.cipher, key, body, status, edit, panel=home is None
                )
                if action == "preview_output":
                    return plain
            elif action in methods.REVIEW:
                plain = methods.review(
                    body, edit, self.learning and enabled and prefs.allows("learning")
                )
            elif action in ("start", "redirect"):
                if action == "redirect":
                    for field in ("confirmed", "method", "previous_method", "muted"):
                        body.pop(field, None)
                body.update(
                    objective=edit.objective,
                    constraints=edit.constraints,
                    success=edit.success,
                    next_step=edit.next_step,
                    blocker="",
                )
            elif action == "rename":
                body["title"] = edit.title
            elif action == "wait":
                body["blocker"] = edit.note
                body["waiting_since"] = edit.revision + 1
            elif action == "resume":
                if body.get("blocker") and not edit.note:
                    raise ValueError("Confirm how the blocker was resolved.")
                if edit.note:
                    body["decision"] = edit.note
                body["blocker"] = ""
                if edit.next_step:
                    body["next_step"] = edit.next_step
            elif action in ("progress", "finish"):
                # Only an explicit owner confirmation; never inferred from a job.
                if self.learning and prefs.allows("learning"):
                    methods.confirm(body, edit)
                body.update(progress=edit.note, next_step=edit.next_step)
            elif action == "link":
                ref = (edit.kind, edit.reference)
                if (
                    body["home"] != PANEL
                    or len(body["links"]) >= 32
                    or list(ref) in body["links"]
                    or not await work_links(conn, {ref})
                ):
                    raise ValueError("Choose another available reference.")
                body["links"].append(list(ref))
            delegation.transition(body, edit)
            if action != "handoff":
                body.pop("handoff", None)
            status = STATES.get(action, status)
            if status == "archived":
                body["closed_as"] = row["status"]
            result = await write_work(
                conn,
                self.cipher,
                key,
                self.owners[0],
                self.homes(body["home"])[0],
                status,
                edit.revision,
                body,
            )
            if (
                not result
                or result["revision"] != edit.revision + 1
                or self.decode(result, home) != body
            ):
                raise AccessChanged
            if action in (
                "start",
                "select",
                "redirect",
                "resume",
                "reopen",
                "pause",
                "cancel",
                "finish",
                "archive",
            ):
                async with self.focus.edit(conn, body["home"]) as focus:
                    if action not in ("start", "select"):
                        focus.remove(str(key))
                    if status in ("active", "waiting"):
                        focus.select(str(key))
        if action == "download_output":
            return plain
        return {
            "id": str(key),
            "revision": edit.revision + 1,
            "plain": plain,
        }
