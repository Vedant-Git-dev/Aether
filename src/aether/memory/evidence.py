"""Only typed observations can supply a passage. Never parse a rendered tool reply."""

import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import unquote, urlsplit

from ..tools.model import digest


@dataclass(frozen=True)
class Passage:
    kind: Literal["workspace", "web"]
    locator: str
    version: str
    coverage: Literal["complete", "partial"]
    excerpt: str | None = None

    @property
    def freshness(self):
        # Workspace references require an exact version match. A web excerpt
        # records a past observation, never a current state or action precondition.
        return "immutable_version" if self.kind == "workspace" else "revalidate"

    @property
    def retention(self):
        return "reference" if self.kind == "workspace" else "excerpt"

    @classmethod
    def workspace(cls, name, text):
        return cls("workspace", name, digest(text), "complete")

    @classmethod
    def public_page(cls, url, text, *, partial):
        from ..workspace.store import looks_like_secret

        try:
            parsed = urlsplit(url)
        except ValueError:
            return None
        if (
            not text.strip()
            or parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
            or len(url) > 512
            or "\ufffd" in text
            or re.search(r"https?://[^\s]*[?@#]", text, re.I)
            or looks_like_secret(unquote(url) + "\n" + text)
        ):
            return None
        # Keep whole paragraphs. Do not split UTF-8 or cut a value in half.
        excerpt = text
        if len(text.encode()) > 4096:
            head = text.encode()[:4096].decode(errors="ignore")
            excerpt = head.rpartition("\n\n")[0]
            partial = True
        if not excerpt.strip():
            return None
        return cls("web", url, digest(text), "partial" if partial else "complete", excerpt)

    def eligible(self, behavior, outcome):
        return (
            self.coverage in ("complete", "partial")
            and bool(self.version and self.locator)
            and not behavior.protected
            and self.retention == behavior.retention
            and outcome.status == "ok"
            and not (outcome.receipt or outcome.operation_id or outcome.cursor)
            and (not outcome.truncated or self.coverage == "partial")
        )
