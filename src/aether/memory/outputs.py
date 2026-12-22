"""Versioned owner outputs inside the sealed objective, never a send queue."""

import hashlib
import hmac

from ..scope import AccessChanged
from .methods import safe
from .storage import OutputUnavailable, output_source

CHAT = ("add_output", "revise_output", "select_output", "request_revision")
PANEL = ("preview_output", "download_output", "remove_output")
ACTIONS = CHAT + PANEL
LABELS = {
    "draft": "Saved draft",
    "artifact": "Generated or edited file",
    "job": "Completed job result",
}
TARGET = {"output", "version"}


def fields(edit):
    if edit.action == "remove_output":
        return {"output"}
    if edit.action == "download_output":
        return TARGET | {"review", "destination"}
    if edit.action == "request_revision":
        return TARGET | {"note"}
    if edit.action not in ("add_output", "revise_output"):
        return TARGET
    target = {"title"} if edit.action == "add_output" else TARGET
    if edit.kind in ("job", "artifact"):
        return target | {"kind", "reference"}
    if not edit.draft.strip() or len(edit.draft.encode()) > 8192 or "\x00" in edit.draft:
        raise OutputUnavailable("Use a nonempty text draft of at most 8 KiB.")
    return target | {"draft"}


def describe(item, body, enabled, rev, *, panel):
    editable = enabled and item["status"] in ("active", "waiting")
    if editable:
        item["actions"].append("add_output")
    if panel and body["home"] == "owner-panel" and editable:
        item["output_sources"] = True
    for output in body.get("outputs", []):
        if not enabled or output.get("access", rev) != rev:
            if panel:
                item.setdefault("outputs", []).append(
                    {"id": output["id"], "plain": "Output unavailable because access changed."}
                )
            continue
        versions = [
            {
                "version": i,
                "parent": v["parent"],
                "reviewed": bool(v.get("reviewed")),
                "plain": LABELS[v["kind"]],
            }
            for i, v in enumerate(output["versions"], 1)
        ]
        item.setdefault("outputs", []).append(
            {
                "id": output["id"],
                "title": output["title"],
                "kind": output["versions"][0]["kind"],
                "selected": output["selected"],
                "request": output.get("request", ""),
                "versions": versions,
                "downloadable": item["status"] in ("active", "waiting", "completed"),
            }
        )
        if not panel and editable and "revise_output" not in item["actions"]:
            item["actions"].extend(CHAT[1:])


async def _read(conn, cipher, version, rev):
    if version["kind"] == "draft":
        data = version["draft"].encode()
        mime = "text/plain"
    else:
        data, mime = await output_source(conn, cipher, version["kind"], version["reference"], rev)
    digest = hashlib.sha256(data).hexdigest()
    if "digest" in version and version["digest"] != digest:
        raise OutputUnavailable("The source changed. Review it as a new version.")
    return data, mime, digest


async def apply(conn, cipher, key, body, status, edit, *, panel):
    action = edit.action
    rev = edit.access_revision
    if not panel and (action not in CHAT or edit.kind):
        raise AccessChanged
    if action in CHAT and status not in ("active", "waiting"):
        raise AccessChanged
    outputs = body.setdefault("outputs", [])
    if action == "add_output":
        if len(outputs) >= 8 or any(
            o.get("access", rev) == rev and o["title"].casefold() == edit.title.casefold()
            for o in outputs
        ):
            raise OutputUnavailable(
                "Use a distinct name. Each objective holds up to eight outputs."
            )
        output = {"id": edit.revision + 1, "title": edit.title, "selected": 0, "versions": []}
        # Only direct panel drafts are independent primary owner records.
        if edit.kind or body["home"] != "owner-panel":
            output["access"] = rev
        outputs.append(output)
    else:
        output = next((o for o in outputs if o["id"] == edit.output), None)
        if not output:
            raise AccessChanged
        if action == "remove_output":
            outputs.remove(output)
            return "Removed all versions. Separate sources, approvals and downloaded copies remain."
        if output.get("access", rev) != rev or edit.version > len(output["versions"]):
            raise AccessChanged
        if edit.version != output["selected"] and action not in ("preview_output", "select_output"):
            raise AccessChanged
    versions = output["versions"]
    if action in ("add_output", "revise_output"):
        if len(versions) >= 8:
            raise OutputUnavailable("All eight versions are kept. Start another output instead.")
        if not safe([edit.title, edit.draft]):
            raise OutputUnavailable("Remove sensitive credentials before saving.")
        kind = edit.kind or "draft"
        if versions and kind != versions[0]["kind"]:
            raise OutputUnavailable("Use the same type of source for each revision.")
        version = {"kind": kind, "parent": output["selected"], "work_revision": edit.revision}
        if edit.kind:
            if body["home"] != "owner-panel":
                raise AccessChanged
            version["reference"] = edit.reference
        else:
            version["draft"] = edit.draft
        _, _, digest = await _read(conn, cipher, version, rev)
        if any(v["digest"] == digest for v in versions):
            raise OutputUnavailable(
                "That content is already saved. Select the earlier version instead."
            )
        version["digest"] = digest
        versions.append(version)
        output["selected"] = len(versions)
        output.pop("request", None)
        return "Saved a new version. Nothing was sent."
    if action == "request_revision":
        if not safe([edit.note]):
            raise OutputUnavailable("Remove credentials from the request.")
        output["request"] = edit.note
        return "Saved the revision request. No job was started."
    version = versions[edit.version - 1]
    data, mime, digest = await _read(conn, cipher, version, rev)
    if action == "select_output":
        if edit.version == output["selected"]:
            raise AccessChanged
        output["selected"] = edit.version
        output.pop("request", None)
        return "Selected this version. All versions remain. Review again before downloading."
    # Not a capability: authentication, access and exact content are checked
    # again at export. Committing the work revision consumes the review once.
    binding = f"{key}:{edit.revision}:{rev}:{edit.output}:{edit.version}:{digest}:owner-panel"
    review = cipher.blind_token("work.download", binding).hex()
    if action == "preview_output":
        return {"data": data, "mime": mime, "review": review}
    if (
        status not in ("active", "waiting", "completed")
        or output.get("request")
        or edit.destination != "owner-panel"
        or not hmac.compare_digest(edit.review, review)
    ):
        raise AccessChanged
    version["reviewed"] = {"destination": edit.destination, "revision": edit.revision}
    return {"data": data, "mime": mime}
