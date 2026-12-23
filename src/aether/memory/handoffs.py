"""One short-lived, reviewed projection. No destination transcript or second work item."""

import hmac
import re
import time
from datetime import UTC, datetime
from urllib.parse import unquote
from uuid import UUID

from ..origin import OriginKind, current_origin
from ..scope import AccessChanged, current_scope
from .access import revision
from .methods import safe
from .storage import OutputUnavailable, current_work, work_rows

ACTIONS = ("preview_handoff", "handoff", "revoke_handoff")
NAMES = {"telegram": "Telegram", "discord": "Discord"}
LIFETIME = 900
MAX_BYTES = 1800


def routes(home, endpoints):
    """Both endpoints must still be enrolled. Never infer a home from a label."""
    source = (
        "owner-panel"
        if home == "owner-panel"
        else next((session for scope, session in endpoints.values() if scope.key == home), None)
    )
    if not source:
        return {}
    return {
        name: (
            f"{source}:{scope.key}:{session}",
            f"{NAMES[name]} private chat for account {scope.owner}",
        )
        for name, (scope, session) in endpoints.items()
        if scope.key != home
    }


def projection(body, rev, output, version):
    text = "Objective: " + body["objective"]
    if output:
        item = next((o for o in body.get("outputs", []) if o["id"] == output), None)
        if (
            not item
            or item.get("access", rev) != rev
            or item["selected"] != version
            or item.get("request")
        ):
            raise AccessChanged
        draft = item["versions"][version - 1]
        if draft["kind"] != "draft":
            raise AccessChanged
        text += "\n\nSelected draft:\n" + draft["draft"]
    decoded = unquote(text)
    if (
        len(text.encode()) > MAX_BYTES
        or not safe([text, decoded])
        or re.search(r"https?://[^\s]*[?@#]", decoded, re.I)
    ):
        raise OutputUnavailable(
            "Use up to 1,800 bytes. Remove credentials and links with private details."
        )
    return text


def active(link, choices, rev, work_revision):
    return bool(
        link
        and link["access"] == rev
        and link["revision"] == work_revision
        and link["expires"] > time.time()
        and link["endpoint"] in choices
        and choices[link["endpoint"]][0] == link["binding"]
    )


def describe(item, body, endpoints, rev):
    choices = routes(body["home"], endpoints) if item["status"] in ("active", "waiting") else {}
    link = body.get("handoff")
    if link:
        item["actions"].append("revoke_handoff")
        if active(link, choices, rev, item["revision"]):
            item["handoff"] = {
                "plain": choices[link["endpoint"]][1],
                "expires": datetime.fromtimestamp(link["expires"], UTC).isoformat(),
                "command": f"/handoff {link['code']}",
                "output": link["output"],
                "version": link["version"],
            }
        else:
            item["handoff"] = {"plain": "This handoff is no longer available."}
    elif choices:
        item["destinations"] = [
            {"endpoint": name, "plain": label} for name, (_, label) in choices.items()
        ]
        item["actions"].append("preview_handoff")


def apply(cipher, key, body, status, edit, endpoints):
    if edit.action == "revoke_handoff":
        if not body.pop("handoff", None):
            raise AccessChanged
        return "Removed the handoff. Previously delivered copies remain."
    choices = routes(body["home"], endpoints)
    if status not in ("active", "waiting") or body.get("handoff") or edit.endpoint not in choices:
        raise AccessChanged
    binding, label = choices[edit.endpoint]
    text = projection(body, edit.access_revision, edit.output, edit.version)
    review = cipher.blind_token(
        "work.handoff",
        f"{key}:{edit.revision}:{edit.access_revision}:{binding}:{edit.output}:{edit.version}:{text}",
    ).hex()
    if edit.action == "preview_handoff":
        return {"plain": label, "text": text, "review": review}
    if not hmac.compare_digest(review, edit.review):
        raise AccessChanged
    destination, session = endpoints[edit.endpoint]
    body["handoff"] = {
        "endpoint": edit.endpoint,
        "binding": binding,
        "access": edit.access_revision,
        "revision": edit.revision + 1,
        "expires": int(time.time()) + LIFETIME,
        "code": cipher.encrypt_bytes(
            UUID(str(key)).bytes, f"handoff:{destination.key}:{session}"
        ).hex(),
        "output": edit.output,
        "version": edit.version,
    }
    return "Created a private reference. Copy it into the chosen chat. Nothing was sent."


async def resolve(store, code):
    """Return only the approved view and a guard for every subsequent disclosure."""
    scope = current_scope()
    if (
        not store.enabled
        or not store.endpoints
        or not scope
        or current_origin().kind != OriginKind.OWNER_MESSAGE
    ):
        raise AccessChanged
    # Authenticate the locator against this live endpoint before reading
    # any work row. The locator cannot by itself prove current consent.
    endpoint = store.endpoints().get(scope.surface)
    if not endpoint or endpoint[0] != scope:
        raise AccessChanged
    key = UUID(
        bytes=store.cipher.decrypt_bytes(bytes.fromhex(code), f"handoff:{scope.key}:{endpoint[1]}")
    )
    async with store.access.pool.acquire() as conn, conn.transaction():
        rev, prefs = await store.access.read(conn)
        if not rev or rev != revision() or not prefs.allows("handoff"):
            raise AccessChanged
        rows = await work_rows(conn, store.owners, None, item=key)
        if not rows or rows[0]["status"] not in ("active", "waiting"):
            raise AccessChanged
        row = rows[0]
        body = store.decode(row, None)
    endpoints = store.endpoints()
    link = body.get("handoff")
    if (
        scope.surface not in endpoints
        or endpoints[scope.surface][0] != scope
        or not active(link, routes(body["home"], endpoints), rev, row["revision"])
        or link["endpoint"] != scope.surface
        or not hmac.compare_digest(link["code"], code)
    ):
        raise AccessChanged
    home = body["home"]
    work_revision = row["revision"]

    async def still_allowed():
        if (
            not store.enabled
            or not store.endpoints
            or not await current_work(store.access.pool, key, work_revision, rev)
        ):
            return False
        return active(link, routes(home, store.endpoints()), rev, work_revision)

    return projection(body, rev, link["output"], link["version"]), still_allowed
