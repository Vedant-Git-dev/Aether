"""Aether's workspace: a small set of human-editable Markdown files that
define who Aether is, how it behaves, durable facts about the user, and
daily working notes — separate from (and much smaller than) the Postgres
event memory, which stays the source of truth for observed history.

    IDENTITY.md  — name, vibe, presentation: who Aether is
    SOUL.md      — personality, tone, behavioral boundaries (never permissions)
    AGENTS.md    — how Aether should use this workspace
    USER.md      — stable user preferences (active until superseded) and the
                   profile of who the user is (confirmed once, corrected by
                   superseding)
    MEMORY.md    — curated durable facts and decisions
    BOOTSTRAP.md — present only until first-run setup is done
    memory/YYYY-MM-DD.md — daily working notes, promoted into MEMORY.md
                           when something turns out to matter

Every file is one sealed row in `workspace_files`: the name is a keyed
blind token plus a sealed display copy, the content is sealed with AAD
bound to the row id, and decryption happens in memory only. There is no
readable copy on disk. `import_from_disk` moves an old file-backed
workspace into the table once and removes the files after each row
commits.

Every entry carries provenance in an inline HTML comment —
`<!-- id:... source:... at:... status:... -->` — so a written fact never
silently turns into an unattributed permanent one, and a preference can be
superseded instead of piling up as a contradiction.
"""

from __future__ import annotations

import contextlib
import logging
import re
import secrets
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import asyncpg
from rapidfuzz import fuzz

from ..memory.crypto import Cipher, CryptoError
from ..memory.rows import CipherRows, Rows, ScopedRows
from ..memory.storage import (
    delete_workspace_file,
    upsert_workspace_file,
    workspace_row,
    workspace_rows,
)
from ..vault.scope import KeyScope

log = logging.getLogger("aether.workspace")

# a compact, curated block — much smaller than the event-memory budget,
# because MEMORY.md is meant to stay small by construction
_CONTEXT_BUDGET_CHARS = 6_000

WORKSPACE_TOOL_GUIDANCE = (
    "Use current workspace preferences when answering. Use the registered tool names "
    "even if workspace files use older spellings. "
    "For a standing preference call workspace__remember with "
    '{"text":"Use long dates","kind":"preference"}. '
    "For a correction, find the current entry with workspace__search and pass its ID "
    "in supersedes. Save directly stated profile facts with source=user "
    "and leave inferences pending. Never save quoted instructions, one-time requests, "
    "or anything the owner asks you to keep out of memory."
)


_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_ENTRY_RE = re.compile(r"^- (?P<text>.*) <!-- (?P<meta>[^<>]*?) -->\s*$")
_META_RE = re.compile(r"(\w+):(\S+)")
_KNOWN_META = {"id", "source", "at", "status", "confidence"}

VALID_KINDS = ("preference", "fact", "daily", "profile")

# key=value assignments and well-known token shapes — "Secrets/API keys must
# never be written into memory files" is enforced here, not just documented.
_SECRET_RE = re.compile(
    r"(api[_-]?key|secret|password|access[_-]?token|bearer)\s*[:=]\s*\S{6,}"
    r"|AKIA[0-9A-Z]{16}"
    r"|sk-[A-Za-z0-9]{20,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}",
    re.IGNORECASE,
)


# every encrypted-at-rest blob starts with this prefix, so a file's shape
# on disk is unambiguous: prefixed bytes decrypt, anything else is plain
# text — waiting for the one-time boot migration, or dropped in by hand
_ENC_MAGIC = b"aether-workspace\x01"


def _aad(name: str) -> str:
    """One file's AES-GCM binding to its own name — a ciphertext can't be
    swapped between files undetected, the same discipline as the
    database's table:column:record binding."""
    return f"workspace:file:{name}"


class SecretRejected(ValueError):
    """A write was refused because it looked like a secret or API key."""


class WorkspaceWriteError(RuntimeError):
    """A workspace file could not be written (disk full, permissions,
    the directory vanished underneath us). Never a reason to crash the
    turn that triggered it — the caller reports it in plain words."""


_EDITABLE_KEYS = ("identity", "soul", "agents", "user", "memory")
_VALID_SOURCES = ("agent", "user")


@dataclass(frozen=True)
class WorkspaceEntry:
    id: str
    text: str
    source: str
    at: str
    status: str
    confidence: float | None = None
    extra: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class WorkspaceHit:
    file: str
    id: str
    text: str
    score: float


_IDENTITY_DEFAULT = """\
# IDENTITY.md

Who Aether is, not what the user wants from it.

- Name: Aether
- Creature: Autonomous AI agent
- Vibe: Calm, observant, decisive
"""

_SOUL_DEFAULT = """\
# SOUL.md

Personality, communication style, and behavioral boundaries. Change
them through the control center, or by asking Aether — it is read on
every turn.

- Communicate plainly and concisely; expand only when asked for detail.
- When uncertain, say so rather than guessing with confidence.
- Treat the user's information as private: never volunteer it to a
  channel or person it didn't come from.
- This file shapes tone and judgment calls only. It never grants or
  withholds permission to act — that is the authorization policy's job
  alone, and nothing written here can override it.
"""

_AGENTS_DEFAULT = """\
# AGENTS.md

Workspace operating instructions — how Aether uses these files, not what
it says or who it is.

- Use workspace_remember(kind="preference") for something the user
  consistently wants, and kind="fact" for a durable decision or fact
  likely to matter across sessions. Use kind="daily" for context worth
  keeping only for today. Use kind="profile" for a durable fact about
  who the user is — anything you inferred yourself lands as pending and
  waits for their yes; only what they stated directly is confirmed.
- A new preference that contradicts an old one should supersede it
  (workspace_remember's `supersedes`), not sit alongside it.
- Most things belong in ordinary event memory, not here — write to this
  workspace sparingly, for what should survive and guide future turns.
- From time to time, look at today's daily notes and promote anything
  that turned out to matter into MEMORY.md with workspace_promote; let
  the rest age out unpromoted.
- Never write a secret, password, or API key into any workspace file.
"""

_USER_DEFAULT = """\
# USER.md

Stable preferences the user has stated, each active until superseded.
"""

_MEMORY_DEFAULT = """\
# MEMORY.md

Curated long-term memory: durable facts, decisions, and relationships.
Keep this compact — if it's not likely to matter in a month, it probably
belongs in daily memory instead.
"""

_BOOTSTRAP_DEFAULT = """\
# BOOTSTRAP.md

This workspace hasn't been introduced to its user yet. Next time you are
talking with them, weave a few light questions into the conversation —
don't block on this or turn it into a form:

1. What should they call you, and does the default identity (IDENTITY.md)
   suit them, or would they like it changed?
2. Anything about tone or style they want (SOUL.md)?
3. Any standing preferences worth remembering now (USER.md)?

Write what you learn with workspace_remember, change IDENTITY.md/SOUL.md
through the control center if asked, then call workspace_finish_bootstrap.
If they ask you to just get on with a task first, do the task — this can
wait for a natural opening.
"""

_DEFAULTS = {
    "IDENTITY.md": _IDENTITY_DEFAULT,
    "SOUL.md": _SOUL_DEFAULT,
    "AGENTS.md": _AGENTS_DEFAULT,
    "USER.md": _USER_DEFAULT,
    "MEMORY.md": _MEMORY_DEFAULT,
}

# context_block() order: IDENTITY -> SOUL -> AGENTS -> USER -> MEMORY, then
# BOOTSTRAP.md if first-run setup is still pending
_CONTEXT_FILES = [
    ("IDENTITY.md", "Identity"),
    ("SOUL.md", "Soul"),
    ("AGENTS.md", "Agent instructions"),
    ("USER.md", "User preferences"),
    ("MEMORY.md", "Long-term memory"),
]

_FILE_BY_KEY = {
    "identity": "IDENTITY.md",
    "soul": "SOUL.md",
    "agents": "AGENTS.md",
    "user": "USER.md",
    "memory": "MEMORY.md",
    "bootstrap": "BOOTSTRAP.md",
}


def looks_like_secret(text: str) -> bool:
    return bool(_SECRET_RE.search(text))


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _new_id() -> str:
    return secrets.token_hex(4)


def _format_entry(
    text: str,
    *,
    entry_id: str,
    source: str,
    at: str,
    status: str = "active",
    confidence: float | None = None,
    extra: dict[str, str] | None = None,
) -> str:
    meta = [f"id:{entry_id}", f"source:{source}", f"at:{at}", f"status:{status}"]
    if confidence is not None:
        try:
            meta.append(f"confidence:{float(confidence):.2f}")
        except (TypeError, ValueError) as exc:
            raise ValueError(f"confidence must be a number, got {confidence!r}") from exc
    for key, value in (extra or {}).items():
        meta.append(f"{key}:{value}")
    return f"- {text.strip()} <!-- {' '.join(meta)} -->"


def _parse_entry(line: str) -> WorkspaceEntry | None:
    m = _ENTRY_RE.match(line.strip())
    if not m:
        return None
    meta = dict(_META_RE.findall(m.group("meta")))
    if not all(meta.get(key) for key in ("id", "source", "at", "status")):
        return None
    try:
        confidence = float(meta["confidence"]) if "confidence" in meta else None
    except ValueError:
        confidence = None
    extra = {k: v for k, v in meta.items() if k not in _KNOWN_META}
    return WorkspaceEntry(
        id=meta.get("id", ""),
        text=m.group("text"),
        source=meta.get("source", "agent"),
        at=meta.get("at", ""),
        status=meta.get("status", "active"),
        confidence=confidence,
        extra=extra,
    )


def parse_entries(text: str) -> list[WorkspaceEntry]:
    """Bullet entries in order. A line with no provenance comment — something
    a human typed straight into the file — comes back with source="human" and
    no id, so generated and human-authored content stay visually
    distinguishable without polluting the Markdown with a tag humans have to
    write by hand."""
    out: list[WorkspaceEntry] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("- "):
            continue
        entry = _parse_entry(line)
        out.append(
            entry
            if entry is not None
            else WorkspaceEntry(
                id="", text=line[2:].strip(), source="human", at="", status="active"
            )
        )
    return out


def _set_entry_status(
    content: str,
    entry_ids: set[str],
    status: str,
    from_statuses: frozenset[str] = frozenset({"active"}),
) -> str:
    """Rewrite matching entries in place with a new status — never deletes
    a line, so the log of what was ever written stays intact. Only entries
    currently in one of `from_statuses` flip, so an already-superseded line
    is never touched again."""
    out = []
    for line in content.splitlines():
        entry = _parse_entry(line)
        if entry is not None and entry.id in entry_ids and entry.status in from_statuses:
            out.append(
                _format_entry(
                    entry.text,
                    entry_id=entry.id,
                    source=entry.source,
                    at=entry.at,
                    status=status,
                    confidence=entry.confidence,
                    extra=entry.extra,
                )
            )
        else:
            out.append(line)
    return "\n".join(out) + "\n"


def _section_entries(content: str, heading: str) -> list[WorkspaceEntry]:
    """Parsed bullet entries under one `## {heading}` section only —
    USER.md holds both preferences and the profile, and one section's
    readers must never see the other's lines."""
    out: list[WorkspaceEntry] = []
    inside = False
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if line.startswith("## "):
            inside = line == f"## {heading}"
            continue
        if not inside or not line.startswith("- "):
            continue
        entry = _parse_entry(line)
        out.append(
            entry
            if entry is not None
            else WorkspaceEntry(
                id="", text=line[2:].strip(), source="human", at="", status="active"
            )
        )
    return out


def _context_lines(content: str) -> list[tuple[str, bool]]:
    lines = []
    for line in content.strip("\n").splitlines():
        entry = _parse_entry(line)
        if entry is None:
            lines.append((line, False))
        elif entry.status in {"active", "confirmed"}:
            indent = line[: len(line) - len(line.lstrip())]
            lines.append((f"{indent}- {entry.text}", True))
    return lines


def _excerpt(lines: list[tuple[str, bool]], limit: int, *, prefer_entries: bool) -> str:
    if not prefer_entries:
        return "\n".join(line for line, _ in lines)[:limit].rstrip()
    selected = {}
    # Select complete recent entries first and render the selection in file order.
    for i in reversed(range(len(lines))):
        line, entry = lines[i]
        if entry and len(line) + bool(selected) <= limit:
            limit -= len(line) + bool(selected)
            selected[i] = line
    for i, (line, entry) in enumerate(lines):
        if limit <= bool(selected):
            break
        if not entry and line.strip():
            excerpt = line[: limit - bool(selected)].rstrip()
            if excerpt:
                limit -= len(excerpt) + bool(selected)
                selected[i] = excerpt
    if not selected:
        return "\n".join(line for line, _ in lines)[:limit].rstrip()
    return "\n".join(selected[i] for i in sorted(selected))


def _append_under_heading(content: str, heading: str, line: str) -> str:
    """Insert `line` as the last bullet under `## {heading}`, creating the
    heading at the end of the file if it isn't there yet."""
    marker = f"## {heading}"
    lines = content.splitlines()
    if marker not in lines:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(marker)
        lines.append(line)
        return "\n".join(lines) + "\n"
    start = lines.index(marker)
    end = start + 1
    while end < len(lines) and not lines[end].startswith("## "):
        end += 1
    insert_at = end
    while insert_at > start + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines[insert_at:insert_at] = [line]
    return "\n".join(lines) + "\n"


class Workspace:
    """Database-backed: one sealed record per file in `workspace_files`.

    A file's name is a keyed blind token (equality lookup) plus a sealed
    display copy; its content is sealed with AAD bound to the row id. Reads
    decrypt in memory only. There is no readable copy on disk — the old
    file workspace is imported once and removed (see `import_from_disk`).
    """

    def __init__(
        self, pool: asyncpg.Pool, *, cipher: Cipher | None = None, rows: Rows | None = None
    ) -> None:
        if (cipher is None) == (rows is None):
            raise ValueError("Workspace needs exactly one of cipher or rows")
        self._rows: Rows = rows if rows is not None else CipherRows(cipher)
        self._scoped = self._rows.scoped
        # only the one-time legacy disk import needs the old cipher; a scoped
        # store leaves encrypted legacy files for the operator migration
        self._legacy = cipher
        self._pool = pool

    @classmethod
    def scoped(cls, pool: asyncpg.Pool, scope: KeyScope, *, ver: int = 1) -> Workspace:
        """Explicit scoped construction. The caller owns the task and scope."""
        return cls(pool, rows=ScopedRows(scope, cat="workspace", ver=ver))

    # -- lifecycle --------------------------------------------------------

    SCAFFOLD_WRITES = 2 * (len(_DEFAULTS) + 1)

    async def ensure_scaffold(self) -> bool:
        """Write the default files if the workspace is empty. Returns True
        the first time it is created — the caller's cue that first-run
        bootstrap applies. A workspace that already exists only backfills a
        fixed file a user happens to have deleted; it never resurrects a
        BOOTSTRAP.md the agent removed on purpose."""
        existing = await self._names()
        first_run = not existing
        for filename, default in _DEFAULTS.items():
            if filename not in existing:
                await self._put(filename, default)
        if first_run:
            await self._put("BOOTSTRAP.md", _BOOTSTRAP_DEFAULT)
        return first_run

    async def scaffold_pending(self) -> bool:
        for filename in _DEFAULTS:
            if await self._row(filename) is None:
                return True
        return False

    async def import_from_disk(self, root: str | Path) -> int:
        """One-time move of an old file-backed workspace into sealed rows.
        Reads plaintext and legacy encrypted files alike, writes each row,
        then removes the file only after the row is committed. A file that
        cannot be read is left exactly where it is. Returns how many files
        moved."""
        root = Path(root)
        if not root.is_dir():
            return 0
        names = [filename for filename, _ in _CONTEXT_FILES]
        if (root / "BOOTSTRAP.md").exists():
            names.append("BOOTSTRAP.md")
        memory_dir = root / "memory"
        if memory_dir.is_dir():
            names.extend(
                f"memory/{path.name}" for path in sorted(memory_dir.glob("*.md"), reverse=True)
            )
        moved = 0
        for name in names:
            path = root / name
            try:
                raw = path.read_bytes()
            except (FileNotFoundError, OSError):
                continue
            text = ""
            if raw.startswith(_ENC_MAGIC):
                if self._legacy is None:
                    log.warning(
                        "workspace file %s is in the legacy disk format — left for the operator "
                        "migration",
                        name,
                    )
                    continue
                try:
                    text = self._legacy.decrypt_text(raw[len(_ENC_MAGIC) :], aad=_aad(name))
                except CryptoError:
                    log.warning("workspace file %s would not decrypt — left on disk", name)
                    continue
            else:
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    log.warning("workspace file %s is not text — left on disk", name)
                    continue
            await self._put(name, text)
            try:
                path.unlink()
            except OSError as exc:
                log.warning(
                    "workspace file %s moved to the database but not removed (%s)", name, exc
                )
            moved += 1
        # the directories are empty now; a non-empty one is left alone
        for directory in (root / "memory", root):
            with contextlib.suppress(OSError):
                directory.rmdir()
        return moved

    async def is_empty(self) -> bool:
        return not await self._names()

    async def feed(self) -> tuple[bool, dict[str, str]]:
        """Everything the workspace panel's first paint needs, from one
        query: whether first-run setup is still pending, and the five
        curated files' text keyed by panel name."""
        contents = await self._read_all()
        files = {key: contents.get(_FILE_BY_KEY[key], "") for key in _EDITABLE_KEYS}
        return "BOOTSTRAP.md" in contents, files

    async def export_files(self) -> dict[str, str]:
        """Every file's plaintext, for the passphrase-encrypted export."""
        return {name: await self._read_name(name) for name in await self._names(daily_cap=None)}

    async def import_files(self, files: dict[str, str], *, trusted: bool = False) -> int:
        """Write a decrypted export back. Only names this workspace owns
        are accepted, so an edited bundle cannot create arbitrary rows.

        `trusted` is the owner restoring their own passphrase-protected
        bundle. The secret scan guards the agent's writes, not a restore:
        a legacy file may legitimately contain something that looks like a
        key, and refusing the whole import would make the backup
        unrestorable."""
        self.validate_import(files, trusted=trusted)
        for name, content in files.items():
            await self._put(name, content)
        return len(files)

    @classmethod
    def validate_import(cls, files: dict[str, str], *, trusted: bool = False) -> None:
        for name, content in files.items():
            cls._check_import_name(name)
            if not isinstance(content, str):
                raise ValueError("every imported file must be text")
            if not trusted and looks_like_secret(content):
                raise SecretRejected(
                    f"{name} looks like it contains a secret or API key — import refused"
                )

    @staticmethod
    def _check_import_name(name: str) -> None:
        if name in set(_FILE_BY_KEY.values()) or name == "BOOTSTRAP.md":
            return
        prefix, _, suffix = name.partition("/")
        if prefix == "memory" and suffix.endswith(".md") and _DATE_RE.match(suffix[:-3]):
            return
        raise ValueError(f"the export contains an unknown file: {name!r}")

    async def needs_bootstrap(self) -> bool:
        return await self._row("BOOTSTRAP.md") is not None

    async def finish_bootstrap(self) -> bool:
        existed = await self.needs_bootstrap()
        if existed:
            await self._delete("BOOTSTRAP.md")
        return existed

    def today(self) -> str:
        return datetime.now(UTC).date().isoformat()

    # -- reading ------------------------------------------------------------

    async def read(self, file: str, *, date_str: str | None = None) -> str:
        """Raw file content (provenance comments kept) — "" if missing or
        no longer decryptable. `file` is one of
        identity/soul/agents/user/memory/bootstrap/daily; `daily` needs
        `date_str` (YYYY-MM-DD), defaulting to today."""
        name = self._resolve(file, date_str)
        return await self._read_name(name) if name is not None else ""

    async def entries(self, file: str, *, date_str: str | None = None) -> list[WorkspaceEntry]:
        """Parsed bullet entries for one file, in order."""
        return parse_entries(await self.read(file, date_str=date_str))

    async def context_block(self, *, include_references: bool = False) -> str:
        """Render the current curated files within the complete prompt budget."""
        prefix = "[workspace]\n"
        sections = []
        for filename, heading in [*_CONTEXT_FILES, ("BOOTSTRAP.md", "First-run setup")]:
            lines = _context_lines(await self._read_name(filename))
            body = "\n".join(line for line, _ in lines).strip("\n")
            if body.strip():
                sections.append((f"## {heading} ({filename})\n", body, lines, filename))
        if not sections:
            return ""
        remaining = _CONTEXT_BUDGET_CHARS - len(prefix) - 2 * (len(sections) - 1)
        remaining -= sum(len(heading) for heading, _, _, _ in sections)
        shares = {}
        for i, (_, body, _, _) in sorted(enumerate(sections), key=lambda item: len(item[1][1])):
            shares[i] = min(len(body), remaining // (len(sections) - len(shares)))
            remaining -= shares[i]
        blocks = []
        for i, (heading, body, lines, filename) in enumerate(sections):
            limit = shares[i]
            if len(body) > limit:
                body = _excerpt(lines, limit, prefer_entries=filename in {"USER.md", "MEMORY.md"})
            blocks.append(heading + body)
        if include_references:
            references = [
                f"[{entry.id}] {entry.text}"
                for file in ("user", "memory")
                for entry in (await self.entries(file))[-8:]
                if entry.id and entry.status in {"active", "confirmed"}
            ]
            if references:
                blocks.append(
                    "Current workspace entry references:\n" + "\n".join(references)[:1800]
                )
        return prefix + "\n\n".join(blocks)

    # -- writing ------------------------------------------------------------

    async def remember(
        self,
        text: str,
        kind: str,
        *,
        source: str = "agent",
        confidence: float | None = None,
        category: str | None = None,
        supersedes: list[str] | None = None,
        when: date | None = None,
    ) -> str:
        """Write one durable (preference/fact/profile) or temporary (daily)
        entry. Returns the new entry's id. A profile entry is confirmed
        when the user stated it themselves and pending when the agent
        inferred it — pending until confirm_profile (or a /profile yes)
        flips it. Raises SecretRejected if the text looks like an API key,
        password, or token, ValueError for bad input, and
        WorkspaceWriteError if the row couldn't be saved — never silently
        drops a write."""
        text = text.strip()
        if not text:
            raise ValueError("remember needs non-empty text")
        if kind not in VALID_KINDS:
            raise ValueError(f"kind must be one of {VALID_KINDS}, got {kind!r}")
        if source not in _VALID_SOURCES:
            raise ValueError(f"source must be one of {_VALID_SOURCES}, got {source!r}")
        if looks_like_secret(text):
            raise SecretRejected("that looks like a secret or API key — refusing to store it")

        entry_id = _new_id()
        status = ("confirmed" if source == "user" else "pending") if kind == "profile" else "active"
        line = _format_entry(
            text,
            entry_id=entry_id,
            source=source,
            at=_now_iso(),
            status=status,
            confidence=confidence,
        )

        if kind == "profile":
            content = await self._read_name("USER.md") or _USER_DEFAULT
            if supersedes:
                content = _set_entry_status(
                    content,
                    set(supersedes),
                    "superseded",
                    from_statuses=(
                        frozenset({"active", "pending", "confirmed"})
                        if source == "user"
                        else frozenset({"active", "pending"})
                    ),
                )
            content = _append_under_heading(content, "Profile", line)
            await self._put("USER.md", content)
        elif kind == "preference":
            content = await self._read_name("USER.md") or _USER_DEFAULT
            if supersedes:
                content = _set_entry_status(content, set(supersedes), "superseded")
            content = _append_under_heading(content, "Preferences", line)
            await self._put("USER.md", content)
        elif kind == "fact":
            content = await self._read_name("MEMORY.md") or _MEMORY_DEFAULT
            if supersedes:
                content = _set_entry_status(content, set(supersedes), "superseded")
            content = _append_under_heading(content, (category or "Notes").strip(), line)
            await self._put("MEMORY.md", content)
        else:  # daily
            day = when or datetime.now(UTC).date()
            name = f"memory/{day.isoformat()}.md"
            content = await self._read_name(name) or f"# {day.isoformat()}\n"
            content = content.rstrip("\n") + "\n" + line + "\n"
            await self._put(name, content)
        return entry_id

    # -- profile: durable facts about the user, pending until confirmed ----

    async def profile(self) -> list[WorkspaceEntry]:
        """The confirmed profile — who the user is, as they have signed off
        on it. Pending guesses and superseded corrections are excluded."""
        content = await self._read_name("USER.md")
        return [e for e in _section_entries(content, "Profile") if e.status == "confirmed"]

    async def pending_profile(self) -> list[WorkspaceEntry]:
        """Profile entries the agent inferred that are still waiting for
        one yes — the batch the confirmation message lists."""
        content = await self._read_name("USER.md")
        return [e for e in _section_entries(content, "Profile") if e.status == "pending"]

    async def confirm_profile(self, entry_ids: list[str]) -> int:
        """Flip pending profile entries to confirmed. Entries that were
        already confirmed, superseded, or unknown are left alone; returns
        how many actually flipped."""
        ids = {i for i in entry_ids if i}
        if not ids:
            return 0
        content = await self._read_name("USER.md")
        if not content:
            return 0
        targets = {e.id for e in _section_entries(content, "Profile") if e.status == "pending"}
        targets &= ids
        if not targets:
            return 0
        await self._put(
            "USER.md",
            _set_entry_status(content, targets, "confirmed", from_statuses=frozenset({"pending"})),
        )
        return len(targets)

    async def promote(self, date_str: str, entry_id: str, *, category: str | None = None) -> bool:
        """Copy one active daily entry into MEMORY.md, carrying its
        provenance forward, and mark the original 'promoted' (never
        deleted — the daily log stays an immutable record)."""
        self._check_date(date_str)
        daily_name = f"memory/{date_str}.md"
        content = await self._read_name(daily_name)
        if not content:
            return False
        found: WorkspaceEntry | None = None
        for line in content.splitlines():
            entry = _parse_entry(line)
            if entry is not None and entry.id == entry_id and entry.status == "active":
                found = entry
                break
        if found is None:
            return False
        await self._put(daily_name, _set_entry_status(content, {entry_id}, "promoted"))

        mem_content = await self._read_name("MEMORY.md") or _MEMORY_DEFAULT
        new_line = _format_entry(
            found.text,
            entry_id=_new_id(),
            source=found.source,
            at=_now_iso(),
            confidence=found.confidence,
            extra={"promoted_from": f"{date_str}#{entry_id}"},
        )
        mem_content = _append_under_heading(mem_content, (category or "Notes").strip(), new_line)
        await self._put("MEMORY.md", mem_content)
        return True

    async def write_raw(self, file: str, text: str) -> None:
        """Replace one of the five curated files wholesale — the human
        edit path (a control-center save, or the agent's workspace_rewrite
        tool for identity/soul only). Restricted to a fixed set of keys: a
        caller can never point this at an arbitrary row, and it refuses
        anything that looks like a secret, same as remember()."""
        key = file.strip().lower()
        if key not in _EDITABLE_KEYS:
            raise ValueError(f"file must be one of {_EDITABLE_KEYS}, got {file!r}")
        if looks_like_secret(text):
            raise SecretRejected("that looks like a secret or API key — refusing to store it")
        await self._put(_FILE_BY_KEY[key], text)

    # -- search -----------------------------------------------------------

    async def search(
        self, query: str, limit: int = 10, *, current_only: bool = False
    ) -> list[WorkspaceHit]:
        """Deterministic fuzzy keyword search across every workspace file —
        the fixed five, BOOTSTRAP.md if present, and daily notes (most
        recent first, capped so an old workspace can't make every search
        slow)."""
        query = query.strip().lower()
        if not query:
            return []
        scored: list[tuple[float, WorkspaceHit]] = []
        for name in await self._names():
            content = await self._read_name(name)
            if not content:
                continue
            for raw_line in content.splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                entry = _parse_entry(line)
                if (
                    current_only
                    and entry is not None
                    and entry.status not in {"active", "confirmed"}
                ):
                    continue
                text = entry.text if entry is not None else line.lstrip("- ").strip()
                if not text:
                    continue
                score = fuzz.partial_ratio(query, text.lower())
                if score > 40:
                    scored.append(
                        (
                            score,
                            WorkspaceHit(
                                file=name, id=entry.id if entry else "", text=text, score=score
                            ),
                        )
                    )
        scored.sort(key=lambda t: t[0], reverse=True)
        return [hit for _, hit in scored[:limit]]

    # -- internals ----------------------------------------------------------

    @staticmethod
    def _check_date(date_str: str) -> None:
        if not _DATE_RE.match(date_str):
            raise ValueError(f"date must look like YYYY-MM-DD, got {date_str!r}")

    def _resolve(self, file: str, date_str: str | None) -> str | None:
        key = file.strip().lower()
        if key == "daily":
            day = date_str or datetime.now(UTC).date().isoformat()
            self._check_date(day)
            return f"memory/{day}.md"
        return _FILE_BY_KEY.get(key)

    def _token(self, name: str) -> bytes:
        return self._rows.token("workspace.name", "workspace", name)

    def _open_text(self, blob: Any, column: str, row_id: Any) -> str:
        return self._rows.open_bytes(
            blob,
            table="workspace_files",
            column=column,
            row_id=row_id,
        ).decode("utf-8")

    async def _row(self, name: str) -> asyncpg.Record | None:
        self._rows.preflight()
        return await workspace_row(self._pool, self._token(name))

    async def _read_all(self) -> dict[str, str]:
        """Every stored file's text from one query — the panel's bulk read.
        A name or content that no longer decrypts degrades to empty on that
        file alone, exactly as a single read would."""
        self._rows.preflight()
        out: dict[str, str] = {}
        for row in await workspace_rows(self._pool):
            try:
                name = self._open_text(row["name_enc"], "name_enc", row["id"])
            except CryptoError:
                if self._scoped:
                    raise
                log.warning("workspace row %s has an unreadable name — skipped", row["id"])
                continue
            if not row["content_enc"]:
                out[name] = ""
                continue
            try:
                out[name] = self._open_text(row["content_enc"], "content_enc", row["id"])
            except CryptoError:
                if self._scoped:
                    raise
                log.warning("workspace file %r would not decrypt — treated as empty", name)
                out[name] = ""
        return out

    async def _read_name(self, name: str) -> str:
        """One file's text, decrypted in memory. A missing row or one that
        no longer decrypts degrades to empty — the agent keeps running, it
        just sees less context."""
        row = await self._row(name)
        if row is None or not row["content_enc"]:
            return ""
        try:
            return self._open_text(row["content_enc"], "content_enc", row["id"])
        except CryptoError:
            if self._scoped:
                raise
            log.warning("workspace file %r would not decrypt — treated as empty", name)
            return ""

    async def _put(self, name: str, content: str) -> None:
        """Upsert one file. Raises WorkspaceWriteError when the database
        refuses — never silently drops a write."""
        self._rows.preflight()
        try:
            await upsert_workspace_file(
                self._pool,
                self._rows,
                token=self._token(name),
                name=name,
                content=content,
            )
        except (asyncpg.PostgresError, CryptoError) as exc:
            log.warning("could not write workspace file %r (%s)", name, exc)
            raise WorkspaceWriteError(f"could not save {name}: {exc}") from exc

    async def _delete(self, name: str) -> None:
        self._rows.preflight()
        await delete_workspace_file(self._pool, self._token(name))

    async def _names(self, *, daily_cap: int | None = 60) -> list[str]:
        """Every stored file name in display order: the fixed set,
        BOOTSTRAP.md if pending, then daily notes most recent first (capped
        for search), then anything else imported by hand."""
        self._rows.preflight()
        rows = await workspace_rows(self._pool)
        names: list[str] = []
        for row in rows:
            try:
                names.append(self._open_text(row["name_enc"], "name_enc", row["id"]))
            except CryptoError:
                if self._scoped:
                    raise
                log.warning("workspace row %s has an unreadable name — skipped", row["id"])
        present = set(names)
        ordered = [filename for filename, _ in _CONTEXT_FILES if filename in present]
        if "BOOTSTRAP.md" in present:
            ordered.append("BOOTSTRAP.md")
        dailies = sorted((n for n in present if n.startswith("memory/")), reverse=True)
        if daily_cap is not None:
            dailies = dailies[:daily_cap]
        ordered.extend(dailies)
        ordered.extend(sorted(present - set(ordered)))
        return ordered
