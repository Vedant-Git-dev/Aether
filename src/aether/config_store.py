"""Durable panel settings and guided app connections.

Postgres keeps changes across restarts and deployments. There is one
row per setting path in ``config_overrides``, with the value
encrypted and bound to its path through the cipher's AAD (an MCP transport
block can carry env secrets; a blob must never be swappable between rows).

``ConfigManager`` interprets paths for both policy and persistence.
Salience and the event store hold references to the section objects,
so the manager validates first, then mutates
fields and list contents in place. The yaml file (or pydantic defaults,
where no file exists) stays the base: rows merge on top of it at boot, and
reset deletes the row and falls back.

Live-apply per section: personal tuning just takes effect (its consumers
read config on every use), quiet hours reparse, the authz gate and the
approval window rebuild, messaging and mcp server sets diff their live
connections, and llm changes ask the process to restart itself — nobody
restarts Aether by hand. An unwired ref logs and continues: persistence is
still correct, and the next boot merges the same rows.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from typing import Any

import asyncpg
from pydantic import BaseModel, TypeAdapter, ValidationError

from . import restart
from .authz.policy import Policy, PolicyError
from .config import (
    MODEL_BASE,
    MODEL_DEFAULT,
    MODEL_OFF,
    AppConfig,
    AppContacts,
    AuthzRule,
    ContactRule,
    MCPServerConfig,
    Settings,
    is_legacy_composio_server,
)
from .config_validation import REQUIRED_SETTINGS_PATHS, is_missing, owner_id_error
from .connectors import build_messaging_connectors
from .memory.access import LEGACY
from .memory.crypto import Cipher, CryptoError
from .memory.storage import MemoryAccess

log = logging.getLogger("aether.config_store")

_AAD = "config_overrides:value_enc:"
_ASSISTANT_VERSION = "_assistant_defaults_v1"

# the plain-words apply note for a path whose consumers read config on
# every use — no hook needed, the user just deserves to know when it bites
_APPLY_NOTES = {
    "agent.tick_seconds": " — applies from the next tick",
    "agent.max_tool_iterations": " — applies from the next turn",
    "agent.turn_timeout_seconds": " — applies from the next turn",
    "agent.quiet_hours": " — the quiet window is live right away",
    "salience.threshold": " — applies to the next scored event",
    "salience.rate_cap_per_hour": " — applies to the next scored event",
    "memory.enrichment": " — applies to items that arrive after a restart",
    "memory.query_pipeline": " — applies to the next question",
    "memory.summaries": " — applies from the next pass",
    "memory.conclusion_ttl_seconds": " — applies to the next live answer",
    "contacts.mode": " — applies to the next message I see",
    "contacts.allowlist": " — applies to the next message I see",
}


def apply_note(path: str) -> str:
    """The note for one canonical path — the table first, then the per-app
    contacts paths, which share one note (the enforcement reads the config
    on every message and every read)."""
    if path in _APPLY_NOTES:
        return _APPLY_NOTES[path]
    if path.startswith("contacts."):
        return " — applies to the next message I see"
    if path.startswith("proactive."):
        return " — applies from the next cycle"
    if path.startswith("workbench."):
        return " — applies to the next job"
    if path.startswith("media."):
        return " — applies to the next media handled"
    if path.startswith("providers."):
        return " — applies to the next provider poll"
    return ""


_SECTION_NAMES = (
    "llm",
    "agent",
    "salience",
    "memory",
    "messaging",
    "contacts",
    "authz",
    "proactive",
    "workbench",
    "media",
    "providers",
    "mcp_servers",
)


class ConfigError(ValueError):
    """A path or value the vocabulary refuses — plain words, never a crash."""


def _plain_value(value: Any) -> str:
    """A value the way it's said in chat — none/true/false, bare strings."""
    if value is None:
        return "none"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


# what an empty or "off" model knob means, by field — the honest off, not
# a raw blank that reads as "maybe something is set"
_KNOB_EMPTY_TEXT = {
    "image_model": "images stay unseen",
    "audio_model": "only voice transcription, when connected",
    "video_model": "no video model (frames through the image model, when one is set)",
    "salience_model": "the main model skims what matters first",
    "embedding_model": "memory search is off",
}
# what 'default' (and its legacy spelling 'base') means, by field — the
# main model doing that job itself. The embedding seam has no such rung:
# the main model can't embed, so the "main model" word means off there.
_KNOB_BASE_TEXT = {
    "image_model": "the main model reads images",
    "audio_model": "the main model listens to audio",
    "video_model": "the main model watches video",
    "salience_model": "the main model skims what matters first",
}
# what an explicit 'off' means where it differs from empty — only the
# first pass has one: empty means the main model skims, off means the
# skim stops and nothing is brought up on its own
_KNOB_OFF_TEXT = {
    "salience_model": "nothing is brought up on its own",
}


def _llm_knob_text(field: str, value: Any, main_model: str) -> str:
    """The llm model knobs rendered as what they mean, never as raw knob
    words — 'default'/'base' is the main model, 'off'/empty is the honest
    off, so config text can't be misread as 'nothing is set' when
    something is (or vice versa)."""
    if value in (MODEL_BASE, MODEL_DEFAULT):
        if field in _KNOB_BASE_TEXT:
            return f"{value} — {_KNOB_BASE_TEXT[field]} (model {main_model})"
        return f"{value} — {_KNOB_EMPTY_TEXT[field]}"
    if not value or value == MODEL_OFF:
        word = "empty" if not value else "off"
        text = _KNOB_OFF_TEXT.get(field, _KNOB_EMPTY_TEXT[field])
        return f"{word} — {text}"
    return _plain_value(value)


def _plain_entry(entry: Any) -> str:
    """One list entry as it reads in chat."""
    if isinstance(entry, ContactRule):
        return f"{entry.platform}/{entry.handle}"
    if isinstance(entry, AuthzRule):
        text = f"{entry.tool_pattern} → {entry.decision}"
        if entry.param_pattern:
            text += f" (params matching {entry.param_pattern})"
        if entry.note:
            text += f" — {entry.note}"
        return text
    if isinstance(entry, MCPServerConfig):
        state = "on" if entry.enabled else "off"
        return f"{entry.name} ({state}, {len(entry.poll_tools)} poll{'s' if len(entry.poll_tools) != 1 else ''})"
    return str(entry)


def actions_word(count: int) -> str:
    """N action(s) — the executor note, /apps, and the late-ready announce
    all say it, so they share one wording and can never drift apart."""
    return f"{count} action{'s' if count != 1 else ''}"


def _plain_validation_error(exc: ValidationError, path: str) -> str:
    """A pydantic refusal restated in plain words — the user never sees
    validator jargon, they see what the setting needed."""
    err = exc.errors()[0]
    got = err.get("input")
    kind = str(err.get("type", ""))
    if kind == "missing":
        need = f"the {err.get('loc', ('value',))[-1]} field is missing"
    elif kind in ("int_parsing", "int_from_float", "int_parsing_size"):
        need = "it needs to be a whole number"
    elif kind.startswith("float"):
        need = "it needs to be a number"
    elif kind.startswith("bool"):
        need = "it needs to be true or false"
    elif kind.startswith("string"):
        need = "it needs to be a word"
    elif kind.startswith("literal"):
        expected = err.get("ctx", {}).get("expected")
        options = (
            ", ".join(str(o) for o in expected)
            if isinstance(expected, (tuple, list))
            else str(expected)
        )
        need = f"it must be one of: {options}"
    else:
        need = str(err.get("msg", "that value doesn't fit"))
    shown = (
        "nothing" if got is None else "that value" if isinstance(got, (dict, list)) else repr(got)
    )
    return f"{path} can't be {shown} — {need}."


def assistant_upgrades(config: AppConfig, overrides: dict[str, Any]) -> dict[str, Any]:
    """Restore assistant features and daily limits while preserving higher budgets."""
    defaults = AppConfig()
    changes: dict[str, Any] = {}
    for path in (
        "memory.enrichment",
        "memory.query_pipeline",
        "memory.query_rerank",
        "memory.summaries",
        "proactive.enabled",
        "proactive.reminders_enabled",
        "alerts.enabled",
        "alerts.compose_wording",
    ):
        section, field = path.split(".")
        if overrides.get(path, getattr(getattr(config, section), field)) is not True:
            changes[path] = True

    for path in (
        "proactive.interval_minutes",
        "proactive.max_tokens_per_day",
        "proactive.max_sandbox_minutes_per_day",
        "proactive.notify_daily_cap",
        "alerts.daily_cap",
    ):
        section, field = path.split(".")
        target = getattr(getattr(defaults, section), field)
        current = overrides.get(path, getattr(getattr(config, section), field))
        if not isinstance(current, (int, float)) or current < target:
            changes[path] = target

    if overrides.get("proactive.max_tasks_per_day", config.proactive.max_tasks_per_day) is not None:
        changes["proactive.max_tasks_per_day"] = None

    skills = overrides.get("proactive.skills", config.proactive.skills)
    if not isinstance(skills, list) or not all(isinstance(name, str) for name in skills):
        skills = config.proactive.skills
    missing = [name for name in defaults.proactive.skills if name not in skills]
    if missing:
        changes["proactive.skills"] = [*skills, *missing]
    return changes


class ConfigOverrides:
    """The durable layer: one row per setting path, the value encrypted and
    bound to that path. The settings.py one-shot upsert shape — the AAD
    already carries the client-chosen path, so there is no id to wait for."""

    def __init__(self, pool: asyncpg.Pool, cipher: Cipher) -> None:
        self._pool = pool
        self._cipher = cipher

    async def upgrade_assistant(self, config: AppConfig) -> None:
        """Claim this data migration and write encrypted settings atomically."""
        async with self._pool.acquire() as conn, conn.transaction():
            store = ConfigOverrides(conn, self._cipher)
            # Remember the old file ceiling only until the operator edits it.
            # The marker also serializes overlapping startups and survives resets.
            aad = _AAD + _ASSISTANT_VERSION
            ceiling = config.continuity_ceiling
            marker = self._cipher.encrypt_json({"value": ceiling}, aad=aad)
            claimed = await conn.fetchval(
                "INSERT INTO config_overrides (path, value_enc) VALUES ($1, $2) "
                "ON CONFLICT DO NOTHING RETURNING path",
                _ASSISTANT_VERSION,
                marker,
            )
            if claimed:
                changes = assistant_upgrades(config, await store.load())
                for path, value in changes.items():
                    await store.upsert(path, value)
                access = MemoryAccess(self._pool, self._cipher)
                rev, current = await access.read(conn)
                target = LEGACY.model_copy(update={"continuity": "delegation"})
                if current != target:
                    async with access.change(target, expected=rev, connection=conn):
                        pass
            else:
                marker = await conn.fetchval(
                    "SELECT value_enc FROM config_overrides WHERE path=$1 FOR UPDATE",
                    _ASSISTANT_VERSION,
                )
                previous = self._cipher.decrypt_json(marker, aad=aad)["value"]
                if previous != ceiling:
                    if previous is not None:
                        await store.upsert(_ASSISTANT_VERSION, None)
                    return
        config.continuity_ceiling = "delegation"

    async def load(self) -> dict[str, Any]:
        """{path: value} for every stored override. A row that can't be
        decrypted (key rotation, drift) is skipped with a warning — boot
        must never crash over a stale row."""
        rows = await self._pool.fetch(
            "SELECT path, value_enc FROM config_overrides WHERE path <> $1", _ASSISTANT_VERSION
        )
        out: dict[str, Any] = {}
        for row in rows:
            try:
                data = self._cipher.decrypt_json(row["value_enc"], aad=_AAD + row["path"])
            except CryptoError:
                log.warning("config override %r can't be decrypted — skipping", row["path"])
                continue
            out[row["path"]] = data.get("value")
        return out

    async def upsert(self, path: str, value: Any) -> None:
        blob = self._cipher.encrypt_json({"value": value}, aad=_AAD + path)
        await self._pool.execute(
            "INSERT INTO config_overrides (path, value_enc, updated_at)"
            " VALUES ($1, $2, now())"
            " ON CONFLICT (path) DO UPDATE SET value_enc = $2, updated_at = now()",
            path,
            blob,
        )

    async def delete(self, path: str) -> None:
        await self._pool.execute("DELETE FROM config_overrides WHERE path = $1", path)

    async def delete_prefixed(self, prefix: str) -> None:
        """Every row under ``prefix.`` — the mcp list's item rows."""
        await self._pool.execute(
            "DELETE FROM config_overrides WHERE starts_with(path, $1::text || '.')",
            prefix,
        )


@dataclass
class _Resolved:
    """One settable path, pinned against both config objects at once: the
    live section (mutated) and the yaml snapshot (the reset target)."""

    root: str  # first path segment — selects the live-apply hook
    container: Any  # the live object holding the field
    field: str
    kind: str  # "scalar" | "list" | "item"
    section_model: type[BaseModel]  # what validates the container's fields
    entry_model: type[BaseModel] | None  # for list kind
    base_container: Any  # the same object on the yaml snapshot (None when absent)
    canonical: str  # the exact path persisted and echoed


_OWNER_PATHS = {"messaging.telegram.owner_id": "telegram"}


class ConfigManager:
    """Resolve and validate settings against the live configuration."""

    def __init__(self, store: ConfigOverrides, settings: Settings, live: AppConfig) -> None:
        self._store = store
        self.pending_owners: dict[str, int | None] = {}
        self._settings = settings
        self._live = live  # THE shared object — mutated in place, never replaced
        self._base = live.model_copy(deep=True)  # the yaml snapshot reset falls back to
        self._loop: Any = None
        self._surfaces: Any = None
        self._whatsapp = None
        self._contacts_lock = asyncio.Lock()
        self._messaging_lock = asyncio.Lock()
        self._tools: Any = None
        self._host: Any = None
        self._approvals: Any = None
        self._resolver: Any = None
        self._on_task_decision: Any = None

    def wire(
        self,
        *,
        loop: Any = None,
        surfaces: Any = None,
        whatsapp=None,
        tools: Any = None,
        host: Any = None,
        approvals: Any = None,
        resolver: Any = None,
        on_task_decision: Any = None,
    ) -> None:
        """The live actors the apply hooks talk to. Called once after the
        connectors are up; anything left None logs later and the change
        still persists — it merges at the next boot."""
        self._loop = loop
        self._surfaces = surfaces
        self._whatsapp = whatsapp
        self._tools = tools
        self._host = host
        self._approvals = approvals
        self._resolver = resolver
        self._on_task_decision = on_task_decision

    # -- boot -------------------------------------------------------------------

    async def bootstrap(self) -> int:
        """Merge stored rows onto the live config, in place, before any
        consumer is wired. List roots land before their item rows (by path
        depth), so ``mcp_servers`` composes before ``mcp_servers.mail.enabled``
        can flip one of its items. A row the vocabulary no longer
        understands, or whose value no longer validates, is skipped with a
        warning and kept — a schema drift must never crash boot, and a yaml
        revert can still resurrect the row."""
        self._forget_legacy_servers()
        rows = await self._store.load()
        applied = 0
        minimum = "messaging.whatsapp.delay_min_seconds"
        maximum = "messaging.whatsapp.delay_max_seconds"
        if minimum in rows and maximum in rows:
            cfg = self._live.messaging.whatsapp
            try:
                pair = type(cfg).model_validate(
                    {
                        **cfg.model_dump(),
                        "delay_min_seconds": rows[minimum],
                        "delay_max_seconds": rows[maximum],
                    }
                )
            except ValidationError:
                log.warning("Invalid WhatsApp wait range skipped")
            else:
                if pair.delay_min_seconds > cfg.delay_max_seconds:
                    cfg.delay_max_seconds = pair.delay_max_seconds
                cfg.delay_min_seconds = pair.delay_min_seconds
                cfg.delay_max_seconds = pair.delay_max_seconds
                applied += 2
            rows = {k: v for k, v in rows.items() if k not in (minimum, maximum)}
        for path in sorted(rows, key=lambda p: (p.count("."), p)):
            if path == "messaging.whatsapp.mode":
                if rows[path] in ("personal", "dedicated"):
                    self._live.messaging.whatsapp.mode = rows[path]
                    applied += 1
                continue
            if path in _OWNER_PATHS:
                app = _OWNER_PATHS[path]
                saved = rows[path]
                if (
                    isinstance(saved, dict)
                    and saved.get("setup_id") == getattr(self._base.messaging, app).owner_id
                ):
                    value = saved.get("owner_id")
                    if type(value) is int and value > 0:
                        getattr(self._live.messaging, app).owner_id = value
                        applied += 1
                continue
            try:
                resolved = self._resolve(path)
                validated = self._validate_value(resolved, rows[path])
            except ConfigError as exc:
                log.warning("config override %r skipped: %s", path, exc)
                continue
            self._mutate(resolved, validated)
            applied += 1
        # a stored whole-list row can carry the retired hub even though
        # config.yaml no longer does — keep the row, ignore the entry
        self._forget_legacy_servers()
        if applied:
            log.info("boot merged %d config override(s) on top of config.yaml", applied)
        return applied

    def _forget_legacy_servers(self) -> None:
        """The retired app hub is not a user MCP server. Old rows that
        still name it stay in the store (no data migration), but they
        never reach the live config or the yaml fallback."""
        for config in (self._live, self._base):
            config.mcp_servers[:] = [
                server
                for server in config.mcp_servers
                if not is_legacy_composio_server(server.name)
            ]

    # -- reads -------------------------------------------------------------------

    async def show(self, path: str | None = None) -> str:
        """The configuration in plain words: the overview, one section, or
        one setting — with everything changed from config.yaml marked."""
        try:
            return self._render_show(path)
        except ConfigError as exc:
            return str(exc)
        except Exception:
            log.exception("config show failed")
            return "I couldn't read the configuration just now — nothing else is affected."

    async def effective(self) -> dict[str, Any]:
        """Return live sections and the stored overrides for the panel."""
        overrides = await self._store.load()
        return {
            "sections": self._live.model_dump(),
            "overrides": [{"path": p, "value": v} for p, v in sorted(overrides.items())],
        }

    def yaml_value(self, path: str) -> Any:
        """What config.yaml holds at this path — the value a reset returns
        to. The guided walk asks before its "put it back?" question, so a
        user approves a value, not a leap of faith. Raises ConfigError for a
        path the vocabulary doesn't know, same as set(); an app chat added
        was never in yaml, so its base container is None."""
        resolved = self._resolve(path.strip())
        if resolved.base_container is None:
            return None
        if resolved.kind == "list":
            return list(getattr(resolved.base_container, resolved.field))
        return getattr(resolved.base_container, resolved.field)

    # -- writes -------------------------------------------------------------------

    async def set(self, *, op: str, path: str, value: Any = None, source: str = "chat") -> str:
        """One change, end to end: validate → persist → mutate live → apply
        hooks. Never raises — refusals come back as plain words, the same
        words the model relays. For op=set the callers guarantee a value is
        present (`value=None` means an explicit clear); add/remove pass the
        entry tokens or object in `value`; reset ignores it."""
        _, text = await self.set_verdict(op=op, path=path, value=value, source=source)
        return text

    async def set_verdict(
        self,
        *,
        op: str,
        path: str,
        value: Any = None,
        source: str = "chat",
        evidence: dict | None = None,
    ) -> tuple[bool, str]:
        """The same one change with the verdict kept: True plus the
        confirmation when it landed, False plus the plain words when it was
        refused or failed. The panel's edit paths need the verdict (a 400
        vs a refreshed list); chat's callers only ever relay the words."""
        try:
            if evidence is None:
                evidence = {}
            if path.strip().lower().startswith("contacts."):
                async with self._contacts_lock:
                    note = await self._set(op, path.strip(), value, source, evidence)
            else:
                note = await self._set(op, path.strip(), value, source, evidence)
            if path.startswith(
                ("contacts.", "memory.", "messaging.", "providers.", "mcp_servers")
            ) and (access := getattr(self._loop, "memory_access", None)):
                await access.invalidate()
            return True, note
        except ConfigError as exc:
            return False, str(exc)
        except Exception:
            log.warning("config %s %s failed", op, path)
            if evidence.get("persisted"):
                return False, "The setting was saved, but I couldn't confirm activation."
            evidence["persisted"] = None
            return False, "I couldn't confirm whether the setting was saved."

    async def _set(self, op: str, raw_path: str, value: Any, source: str, evidence: dict) -> str:
        if op not in ("set", "add", "remove", "reset"):
            raise ConfigError("the operation is one of set, add, remove, or reset.")
        if not raw_path:
            raise ConfigError("which setting? e.g. agent.tick_seconds.")
        if raw_path in _OWNER_PATHS:
            if source != "panel" or op not in ("set", "reset"):
                raise ConfigError("Only the owner can change chat ownership in Settings.")
            return await self._set_owner(raw_path, op, value)
        resolved = self._resolve(raw_path)
        if op == "reset":
            return await self._reset(resolved, evidence)
        if op == "set":
            return await self._write(resolved, value, source, evidence)
        return await self._mutate_list(resolved, op, value, evidence)

    async def _set_owner(self, path: str, op: str, value: Any) -> str:
        """Keep the connector and loop on the same identity until both restart."""
        app = _OWNER_PATHS[path]
        setup_id = getattr(self._base.messaging, app).owner_id
        if op == "reset":
            await self._store.delete(path)
            owner_id = setup_id
        else:
            text = value.strip() if isinstance(value, str) else ""
            if error := owner_id_error(text):
                raise ConfigError(error)
            owner_id = int(text)
            await self._store.upsert(path, {"setup_id": setup_id, "owner_id": owner_id})
        self.pending_owners[path] = owner_id
        if restart.request():
            return f"Restarting Aether to apply the {app.title()} owner change."
        return f"Restart Aether to apply the {app.title()} owner change."

    async def _write(self, resolved: _Resolved, value: Any, source: str, evidence: dict) -> str:
        """op=set on any path — scalar, list, or item."""
        validated = self._validate_value(resolved, value)
        old_entries = (
            list(getattr(resolved.container, resolved.field)) if resolved.kind == "list" else []
        )
        await self._store.upsert(resolved.canonical, self._persist_value(validated, resolved.kind))
        evidence.update(persisted=True, activation="unverified")
        if resolved.root == "mcp_servers" and resolved.kind == "list":
            # names that left the list take their item rows with them
            await self._forget_gone_mcp_rows(old_entries, validated)
        self._mutate(resolved, validated)
        note = await self._hooks(resolved, evidence) or apply_note(resolved.canonical)
        log.info("config %s set from %s", resolved.canonical, source)
        return self._confirm_set(resolved, validated) + note

    async def _reset(self, resolved: _Resolved, evidence: dict) -> str:
        """Back to config.yaml: delete the row (and, for the mcp list, its
        item rows), restore from the snapshot, re-apply the hooks."""
        path = resolved.canonical
        if path.startswith("messaging.whatsapp.delay_"):
            self._validate_value(resolved, getattr(resolved.base_container, resolved.field))
        await self._store.delete(path)
        evidence.update(persisted=True, activation="unverified")
        if resolved.root == "mcp_servers" and resolved.kind == "list":
            await self._store.delete_prefixed(path)
        if resolved.base_container is None:
            # a chat-added app — the yaml has nothing to fall back to
            note = await self._hooks(resolved, evidence)
            return (
                f"{path} reset — config.yaml doesn't name an app "
                f"{resolved.container.name!r}, so the setting the list carries stands{note}."
            )
        if resolved.kind == "list":
            base_list = [
                e.model_copy(deep=True) for e in getattr(resolved.base_container, resolved.field)
            ]
            getattr(resolved.container, resolved.field)[:] = base_list
            body = f"{path} reset to config.yaml ({len(base_list)} entries)."
        else:
            base_value = getattr(resolved.base_container, resolved.field)
            setattr(resolved.container, resolved.field, base_value)
            body = f"{path} reset to config.yaml ({_plain_value(base_value)})."
        note = await self._hooks(resolved, evidence) or apply_note(path)
        return body + note

    def prepare_change(self, op: str, path: str, value: Any) -> tuple[str, str]:
        resolved = self._resolve(path.strip())
        if op == "set":
            field = resolved.section_model.model_fields[resolved.field]
            TypeAdapter(field.rebuild_annotation()).validate_python(
                value, strict=True, extra="forbid"
            )
            self._validate_value(resolved, value)
        elif op in ("add", "remove"):
            if isinstance(value, dict) and resolved.entry_model:
                if op == "add" or resolved.entry_model is ContactRule:
                    resolved.entry_model.model_validate(value, strict=True, extra="forbid")
                else:
                    key = "name" if resolved.entry_model is MCPServerConfig else "tool_pattern"
                    if set(value) != {key} or not isinstance(value[key], str):
                        raise ConfigError("Provide the entry to remove.")
            elif not isinstance(value, str):
                raise ConfigError("Provide a list entry.")
            self._list_change(resolved, op, value)
        return resolved.canonical, resolved.root

    async def _mutate_list(self, resolved: _Resolved, op: str, value: Any, evidence: dict) -> str:
        """op=add/remove — build the full new list, persist it as the
        list-root row, swap it in. The whole list is what's stored; the
        add/remove split is only the chat-side sugar."""
        new_entries = self._list_change(resolved, op, value)
        await self._store.upsert(resolved.canonical, [e.model_dump() for e in new_entries])
        evidence.update(persisted=True, activation="unverified")
        if resolved.root == "mcp_servers":
            await self._forget_gone_mcp_rows(
                getattr(resolved.container, resolved.field), new_entries
            )
        getattr(resolved.container, resolved.field)[:] = new_entries
        note = await self._hooks(resolved, evidence) or apply_note(resolved.canonical)
        base_count = len(getattr(resolved.base_container, resolved.field))
        return (
            f"{resolved.canonical} updated — {len(new_entries)} entries now "
            f"(config.yaml has {base_count}).{note}"
        )

    def _list_change(self, resolved: _Resolved, op: str, value: Any) -> list[Any]:
        if resolved.kind != "list":
            raise ConfigError(
                f"add/remove work on lists — {resolved.canonical} is a single "
                "setting; use set (or reset to go back to config.yaml)."
            )
        if value is None or value == [] or (isinstance(value, str) and not value.strip()):
            raise ConfigError(
                f"{op} needs a value after {resolved.canonical} — e.g. "
                f"/config {op} contacts.allowlist telegram @friend."
            )
        current = list(getattr(resolved.container, resolved.field))
        if resolved.entry_model is ContactRule:
            new_entries = self._allowlist_change(current, value, op)
        elif resolved.entry_model is AuthzRule:
            new_entries = self._authz_rules_change(current, value, op)
        else:
            new_entries = self._mcp_servers_change(current, value, op)
        return new_entries

    async def _forget_gone_mcp_rows(self, old_entries: list[Any], new_entries: list[Any]) -> None:
        gone = {s.name for s in old_entries} - {s.name for s in new_entries}
        for name in gone:
            await self._store.delete(f"mcp_servers.{name}.enabled")

    # -- list entries ------------------------------------------------------------

    def _allowlist_change(
        self, current: list[ContactRule], value: Any, op: str
    ) -> list[ContactRule]:
        if isinstance(value, dict):
            try:
                entry = ContactRule.model_validate(value)
            except ValidationError as exc:
                raise ConfigError(_plain_validation_error(exc, "the allowlist entry")) from exc
            explicit_platform = True
        elif isinstance(value, str):
            tokens = value.split()
            if len(tokens) == 1:
                entry, explicit_platform = ContactRule(handle=tokens[0]), False
            elif len(tokens) == 2:
                entry, explicit_platform = ContactRule(platform=tokens[0], handle=tokens[1]), True
            else:
                raise ConfigError(
                    "an allowlist entry is a platform and a handle — e.g. telegram @friend."
                )
        else:
            raise ConfigError(
                "an allowlist entry is a platform and a handle — e.g. telegram @friend."
            )
        if not entry.handle.strip():
            raise ConfigError("an allowlist entry needs a handle.")
        if op == "add":
            if any(r.platform == entry.platform and r.handle == entry.handle for r in current):
                raise ConfigError(f"{entry.platform}/{entry.handle} is already on the allowlist.")
            return current + [entry]
        # remove: a bare handle matches any platform; a named platform must match too
        if explicit_platform:
            matches = [
                r for r in current if r.platform == entry.platform and r.handle == entry.handle
            ]
        else:
            matches = [r for r in current if r.handle == entry.handle]
        if not matches:
            raise ConfigError(f"{entry.handle} isn't on the allowlist.")
        if len(matches) > 1:
            listing = ", ".join(f"{r.platform}/{r.handle}" for r in matches)
            raise ConfigError(
                f"{entry.handle} is on the allowlist more than once ({listing}) — "
                "name the platform: remove contacts.allowlist <platform> <handle>."
            )
        return [r for r in current if r is not matches[0]]

    def _authz_rules_change(self, current: list[AuthzRule], value: Any, op: str) -> list[AuthzRule]:
        if op != "add":
            # remove — the value is just the pattern the rule was added with
            pattern = (
                str(value.get("tool_pattern", "")).strip()
                if isinstance(value, dict)
                else str(value).strip()
            )
            matches = [r for r in current if r.tool_pattern == pattern]
            if not matches:
                raise ConfigError(f"no rule for {pattern!r} in authz.rules.")
            return [r for r in current if r.tool_pattern != pattern]
        if isinstance(value, dict):
            try:
                entry = AuthzRule.model_validate(value)
            except ValidationError as exc:
                raise ConfigError(_plain_validation_error(exc, "the authz rule")) from exc
        elif isinstance(value, str):
            tokens = value.split(maxsplit=2)
            if len(tokens) < 2:
                raise ConfigError(
                    "a rule is a tool pattern and a decision — e.g. "
                    "add authz.rules mail__send allow."
                )
            note = tokens[2].strip() if len(tokens) == 3 else ""
            try:
                entry = AuthzRule.model_validate(
                    {"tool_pattern": tokens[0], "decision": tokens[1].lower(), "note": note}
                )
            except ValidationError as exc:
                raise ConfigError(_plain_validation_error(exc, "the authz rule")) from exc
        else:
            raise ConfigError(
                "a rule is a tool pattern and a decision — e.g. add authz.rules mail__send allow."
            )
        # a bad regex is refused before it can persist — the gate must never
        # be handed a rule it can't compile
        try:
            re.compile(entry.tool_pattern)
            if entry.param_pattern:
                re.compile(entry.param_pattern)
        except re.error as exc:
            raise ConfigError(
                f"that rule's pattern {entry.tool_pattern!r} isn't valid regex: {exc}"
            ) from exc
        if any(
            r.tool_pattern == entry.tool_pattern and r.param_pattern == entry.param_pattern
            for r in current
        ):
            raise ConfigError(
                f"a rule for {entry.tool_pattern!r} already exists — remove it "
                "first if you mean to replace it."
            )
        return current + [entry]

    def _mcp_servers_change(
        self, current: list[MCPServerConfig], value: Any, op: str
    ) -> list[MCPServerConfig]:
        if op != "add":
            name = str(value.get("name", "") if isinstance(value, dict) else value).strip()
            if not name:
                raise ConfigError("remove mcp_servers needs the app's name.")
            if not any(s.name == name for s in current):
                raise ConfigError(f"no app named {name!r} in mcp_servers.")
            return [s for s in current if s.name != name]
        if not isinstance(value, dict):
            raise ConfigError(
                "an mcp_servers entry is a JSON object — e.g. "
                'add mcp_servers {"name": "mail", "transport": {"type": "http", "url": "…"}}.'
            )
        try:
            entry = MCPServerConfig.model_validate(value)
        except ValidationError as exc:
            raise ConfigError(_plain_validation_error(exc, "the mcp_servers entry")) from exc
        if is_legacy_composio_server(entry.name):
            raise ConfigError(
                "composio is the retired app hub — apps connect directly now; "
                "add the provider's own app entry instead."
            )
        if any(s.name == entry.name for s in current):
            raise ConfigError(f"an app named {entry.name!r} is already in mcp_servers.")
        return current + [entry]

    # -- validate / mutate --------------------------------------------------------

    def _validate_value(self, resolved: _Resolved, value: Any) -> Any:
        """The validated form of `value` for this path — nothing is touched
        until validation has passed. Scalars and items re-validate the whole
        section copy (validate-then-mutate); lists go through a TypeAdapter."""
        if resolved.canonical in REQUIRED_SETTINGS_PATHS and is_missing(value):
            raise ConfigError(
                f"{resolved.canonical} is required and can't be cleared — save a value instead."
            )
        if resolved.kind == "list":
            if not isinstance(value, list):
                raise ConfigError(
                    f"{resolved.canonical} is a list — pass a JSON array, or use add/remove."
                )
            try:
                entries = TypeAdapter(list[resolved.entry_model]).validate_python(value)  # type: ignore[arg-type]
            except ValidationError as exc:
                raise ConfigError(_plain_validation_error(exc, resolved.canonical)) from exc
            if resolved.root == "authz":
                # same refusal as _authz_rules_change, for the JSON-array path
                for rule in entries:
                    if not isinstance(rule, AuthzRule):
                        continue  # the adapter was built from AuthzRule — anything else is impossible
                    try:
                        re.compile(rule.tool_pattern)
                        if rule.param_pattern:
                            re.compile(rule.param_pattern)
                    except re.error as exc:
                        raise ConfigError(
                            f"that rule's pattern {rule.tool_pattern!r} isn't valid regex: {exc}"
                        ) from exc
            if resolved.root == "mcp_servers":
                # the retired app hub is never a live server — a pasted
                # whole-list value drops it the same way the yaml loader does
                entries = [entry for entry in entries if not is_legacy_composio_server(entry.name)]
            return entries
        try:
            candidate = resolved.section_model.model_validate(
                {**resolved.container.model_dump(), resolved.field: value}
            )
        except ValidationError as exc:
            raise ConfigError(_plain_validation_error(exc, resolved.canonical)) from exc
        return getattr(candidate, resolved.field)

    def _mutate(self, resolved: _Resolved, validated: Any) -> None:
        """Apply the validated value without replacing any section object
        the consumers hold references to: scalars setattr, lists swap their
        contents in place."""
        if resolved.kind == "list":
            getattr(resolved.container, resolved.field)[:] = validated
        else:
            setattr(resolved.container, resolved.field, validated)

    def _persist_value(self, validated: Any, kind: str) -> Any:
        if kind == "list":
            return [e.model_dump() for e in validated]
        return validated

    def _confirm_set(self, resolved: _Resolved, validated: Any) -> str:
        if resolved.kind == "list":
            base = getattr(resolved.base_container, resolved.field)
            return (
                f"{resolved.canonical} set — {len(validated)} entries now "
                f"(config.yaml has {len(base)})."
            )
        base = (
            getattr(resolved.base_container, resolved.field)
            if resolved.base_container is not None
            else None
        )
        marker = f" (config.yaml says {_plain_value(base)})" if validated != base else ""
        return f"{resolved.canonical} set to {_plain_value(validated)}{marker}."

    # -- live-apply hooks -----------------------------------------------------------

    async def _hooks(self, resolved: _Resolved, evidence: dict) -> str:
        """Make the change take effect now, per section. Returns the
        plain-words apply note ("" when there's nothing to say). Unwired
        refs log and continue — the row is already persisted."""
        root = resolved.root
        if (
            root == "contacts"
            and self._whatsapp
            and resolved.canonical.startswith(
                ("contacts.whatsapp.", "contacts.mode", "contacts.allowlist")
            )
        ):
            await self._whatsapp.refresh_scope()
            return ""
        if root == "llm":
            evidence["activation"] = "restart_required"
            if restart.request():
                return " — restarting myself to load it, back in a few seconds"
            return " — it loads on the next boot"
        if root == "agent":
            evidence["activation"] = "next_use"
            if resolved.canonical == "agent.quiet_hours" and self._loop is not None:
                self._loop.reparse_quiet_hours()
                evidence["activation"] = "active"
            return ""
        if root == "authz":
            if self._approvals is not None:
                self._approvals.set_ttl(self._live.authz.approval_ttl_hours)
            if self._loop is not None:
                try:
                    self._loop._policy = Policy(self._live.authz.rules)
                    evidence["activation"] = "active"
                except PolicyError:
                    evidence["activation"] = "failed"
                    return " — the previous rules are still active"
            if resolved.canonical == "authz.approval_ttl_hours":
                hours = self._live.authz.approval_ttl_hours
                return f" — new approvals now wait {hours:g}h before expiring"
            return " — the gate uses the new rules from the next call"
        if root == "messaging":
            if resolved.field != "enabled":
                evidence["activation"] = "next_use"
                return " Applies to newly authorized messages."
            async with self._messaging_lock:
                return await self._apply_messaging(evidence)
        if root == "mcp_servers":
            return await self._apply_mcp(evidence)
        evidence["activation"] = "next_use"
        return ""  # salience and contacts are read on every use

    async def _apply_messaging(self, evidence: dict) -> str:
        """Diff the live connectors against the toggles: stop what went off,
        start what went on (a half-configured platform is named honestly —
        it stays off until the token exists in .env). Runs on every
        messaging write, even a same-value one, so a token that landed after
        boot still starts its platform — that's what 'it starts once one is
        there' promises."""
        if self._surfaces is None or self._loop is None:
            log.info("messaging changed but the fanout isn't wired — applies on the next boot")
            return ""
        fresh = build_messaging_connectors(
            await self._messaging_settings(),
            self._live,
            approvals=self._approvals,
            on_decision=self._loop.execute_decision,
            on_inbound=self._loop.handle_inbound,
            on_task_decision=self._on_task_decision,
            whatsapp=self._whatsapp,
        )
        desired = {c.name: c for c in fresh}
        current = {c.name: c for c in self._surfaces.connectors}
        notes: list[str] = []
        for name in current:
            if name in desired:
                continue
            connector = self._surfaces.remove_connector(name)
            if connector is not None:
                await connector.stop()
            notes.append(f"{name} is stopping")
        for connector in fresh:
            if connector.name in current:
                continue
            try:
                await connector.start()
            except Exception:
                log.exception("%s failed to start", connector.name)
                evidence["activation"] = "failed"
                notes.append(f"{connector.name} couldn't start — check its token")
                continue
            self._surfaces.add_connectors([connector])
            notes.append(f"{connector.name} is starting up")
        if self._live.messaging.telegram.enabled and "telegram" not in desired:
            evidence["activation"] = "failed"
            notes.append("telegram has no token yet — it starts once one is pasted or set")
        if not notes:
            return ""
        return " — " + "; ".join(notes)

    async def _messaging_settings(self) -> Settings:
        """Tokens read fresh through the resolver when one is wired — a key
        added to .env after boot is picked up here without a restart.
        Unwired (tests, early boot) keeps the boot snapshot."""
        if self._resolver is None:
            return self._settings
        token = await self._resolver.resolve("TELEGRAM_BOT_TOKEN")
        values = {"telegram_bot_token": token} if token else {}
        # the resolver is the source here — .env is deliberately not read
        return Settings.without_env_file(**values)

    async def _apply_mcp(self, evidence: dict) -> str:
        """Make the host match the list: stop what left or changed, start
        what's new, drop the stopped apps' actions from the namespace, and
        re-sync so the started ones' actions are callable. The note tells
        the truth per started server — one that has answered is 'connected'
        with its actions counted, one that hasn't gets the promise the
        loop's tick reconcile later fulfills out loud."""
        if self._host is None or self._tools is None:
            log.info("mcp_servers changed but the host isn't wired — applies on the next boot")
            return ""
        diff = await self._host.apply_servers(self._live.mcp_servers)
        for name in diff["stopped"]:
            self._tools.drop_server(name)
        self._tools.sync_mcp_tools()
        if self._loop is not None:
            self._loop.rebuild_poll_targets()
        evidence["activation"] = (
            "active" if all(conn.ready for conn in diff["started"]) else "unverified"
        )
        notes = [self._server_note(conn) for conn in diff["started"]]
        restarted = {c.name for c in diff["started"]}
        if gone := [n for n in diff["stopped"] if n not in restarted]:
            notes.append(
                f"{', '.join(gone)} stopped — their actions are gone until they're on again"
            )
        if not notes:
            return ""
        return " — " + "; ".join(notes)

    def _server_note(self, conn: Any) -> str:
        """One started server, honestly: answered → connected with its
        actions counted; silent so far → still trying, and the announce
        comes unprompted the moment it answers."""
        if conn.ready:
            return (
                f"{conn.name} connected · {actions_word(self._tools.server_action_count(conn.name))}"
                " in my vocabulary"
            )
        return f"{conn.name} hasn't answered yet — still trying, I'll tell you the moment it's up"

    # -- path resolution -----------------------------------------------------------

    def resolve_path(self, path: object) -> tuple[str, str] | None:
        """Return only the canonical path and root, never the mutable settings."""
        if not isinstance(path, str):
            return None
        try:
            resolved = self._resolve(path.strip())
        except ConfigError:
            return None
        return resolved.canonical, resolved.root

    def _resolve(self, path: str) -> _Resolved:
        """Pin one settable path against the live config and the yaml
        snapshot. Unknown paths refuse with a did-you-mean."""
        parts = [p for p in path.split(".") if p.strip()]
        if not parts:
            raise ConfigError("which setting? e.g. agent.tick_seconds.")
        root = parts[0].lower()
        rest = parts[1:]

        if root == "mcp_servers":
            if not rest:
                return _Resolved(
                    root,
                    self._live,
                    "mcp_servers",
                    "list",
                    AppConfig,
                    MCPServerConfig,
                    self._base,
                    "mcp_servers",
                )
            if len(rest) == 2 and rest[1].lower() == "enabled":
                name = rest[0]
                live_item = next((s for s in self._live.mcp_servers if s.name == name), None)
                base_item = next((s for s in self._base.mcp_servers if s.name == name), None)
                if live_item is None:
                    known = (
                        ", ".join(s.name for s in self._live.mcp_servers) or "none are configured"
                    )
                    raise ConfigError(f"no app named {name!r} in mcp_servers ({known}).")
                return _Resolved(
                    root,
                    live_item,
                    "enabled",
                    "item",
                    MCPServerConfig,
                    None,
                    base_item,
                    f"mcp_servers.{name}.enabled",
                )
            raise ConfigError(
                "mcp_servers paths are 'mcp_servers' (the whole list) or "
                "'mcp_servers.<name>.enabled' — e.g. mcp_servers.mail.enabled."
            )

        if root == "messaging":
            platform = rest[0].lower() if rest else ""
            if (
                len(rest) == 2
                and (
                    rest[1].lower() == "enabled"
                    or platform == "whatsapp"
                    and rest[1] in ("pacing", "delay_min_seconds", "delay_max_seconds")
                )
                and platform in type(self._live.messaging).model_fields
            ):
                canonical = f"messaging.{platform}.{rest[1].lower()}"
                return _Resolved(
                    root,
                    getattr(self._live.messaging, platform),
                    rest[1].lower(),
                    "scalar",
                    type(getattr(self._live.messaging, platform)),
                    None,
                    getattr(self._base.messaging, platform),
                    canonical,
                )
            raise ConfigError(
                "messaging paths look like messaging.<platform>.enabled — "
                "e.g. messaging.telegram.enabled."
            )

        if root == "contacts" and len(rest) == 2:
            # the per-app slices: contacts.<app>.mode / contacts.<app>.allowlist
            app = {n.lower(): n for n in type(self._live.contacts).model_fields}.get(
                rest[0].lower()
            )
            if app is None or not isinstance(getattr(self._live.contacts, app), AppContacts):
                raise ConfigError(
                    "contacts paths are contacts.<setting>, or one app's own "
                    "contacts.<app>.mode / contacts.<app>.allowlist — e.g. "
                    "contacts.gmail.allowlist."
                )
            section = getattr(self._live.contacts, app)
            field = {n.lower(): n for n in AppContacts.model_fields}.get(rest[1].lower())
            if field is None:
                raise ConfigError(
                    f"{path.strip()!r} isn't a setting I know{self._suggest(path.strip())}"
                )
            return _Resolved(
                root,
                section,
                field,
                "list" if field == "allowlist" else "scalar",
                AppContacts,
                ContactRule if field == "allowlist" else None,
                getattr(self._base.contacts, app),
                f"contacts.{app}.{field}",
            )

        if len(rest) != 1:
            raise ConfigError(
                f"{path.strip()!r} isn't a setting I know{self._suggest(path.strip())}"
            )
        section = getattr(self._live, root, None)
        if section is None or not isinstance(section, BaseModel):
            raise ConfigError(
                f"{path.strip()!r} isn't a setting I know{self._suggest(path.strip())}"
            )
        field = rest[0].lower()
        actual = {name.lower(): name for name in type(section).model_fields}.get(field)
        if actual is None:
            raise ConfigError(
                f"{path.strip()!r} isn't a setting I know{self._suggest(path.strip())}"
            )
        if (root, actual) == ("contacts", "allowlist"):
            return _Resolved(
                root,
                section,
                actual,
                "list",
                type(section),
                ContactRule,
                getattr(self._base, root),
                f"{root}.{actual}",
            )
        if (root, actual) == ("authz", "rules"):
            return _Resolved(
                root,
                section,
                actual,
                "list",
                type(section),
                AuthzRule,
                getattr(self._base, root),
                f"{root}.{actual}",
            )
        return _Resolved(
            root,
            section,
            actual,
            "scalar",
            type(section),
            None,
            getattr(self._base, root),
            f"{root}.{actual}",
        )

    def _known_paths(self) -> list[str]:
        """Every path the vocabulary accepts right now — the did-you-mean
        pool and the changed-from-yaml walk."""
        paths = ["mcp_servers"] + [f"mcp_servers.{s.name}.enabled" for s in self._live.mcp_servers]
        for section_name, model in (
            ("llm", type(self._live.llm)),
            ("agent", type(self._live.agent)),
            ("salience", type(self._live.salience)),
            ("contacts", type(self._live.contacts)),
            ("authz", type(self._live.authz)),
            ("proactive", type(self._live.proactive)),
            ("workbench", type(self._live.workbench)),
            ("media", type(self._live.media)),
        ):
            for field in model.model_fields:
                if section_name == "contacts" and isinstance(
                    getattr(self._live.contacts, field), AppContacts
                ):
                    # one app's slice is two settings of its own, not a blob
                    paths.extend((f"contacts.{field}.mode", f"contacts.{field}.allowlist"))
                else:
                    paths.append(f"{section_name}.{field}")
        paths.extend(
            f"messaging.{platform}.enabled" for platform in type(self._live.messaging).model_fields
        )
        return paths

    def _suggest(self, path: str) -> str:
        """A did-you-mean from rapidfuzz — near-miss paths get one guess,
        hopeless ones get nothing."""
        try:
            from rapidfuzz import process
        except ImportError:  # pragma: no cover - the dependency is declared
            return ""
        match = process.extractOne(
            path.lower(), [p.lower() for p in self._known_paths()], score_cutoff=70
        )
        if match is None:
            return ""
        return f" — did you mean {match[0]}?"

    # -- rendering ----------------------------------------------------------------

    def _render_show(self, path: str | None) -> str:
        if not path:
            return self._overview()
        key = path.strip().lower()
        if key in _SECTION_NAMES:
            return self._section_show(key)
        return self._one_show(self._resolve(path.strip()))

    def _overview(self) -> str:
        lines = ["my configuration — config.yaml plus whatever you've changed from chat:"]
        for name in _SECTION_NAMES:
            lines.append(self._describe_section(name))
        changed = self._changed_paths()
        if changed:
            parts = []
            for p in changed:
                resolved = self._resolve(p)
                live_v = getattr(resolved.container, resolved.field)
                if resolved.kind == "list":
                    parts.append(f"{p} = {len(live_v)} entries")
                else:
                    parts.append(f"{p} = {_plain_value(live_v)}")
            lines.append("Changed from config.yaml: " + " · ".join(parts))
        else:
            lines.append("Nothing changed from config.yaml yet.")
        lines.append(
            "/config show <section> for one section's settings · /config show <path> for one value"
        )
        return "\n".join(lines)

    def _changed_paths(self) -> list[str]:
        changed = []
        for p in self._known_paths():
            try:
                resolved = self._resolve(p)
            except ConfigError:
                continue
            live_v = getattr(resolved.container, resolved.field)
            if resolved.base_container is None:
                changed.append(p)
                continue
            if live_v != getattr(resolved.base_container, resolved.field):
                changed.append(p)
        return changed

    def _describe_section(self, name: str) -> str:
        """One compact line per section for the overview."""
        live = self._live
        if name == "llm":
            llm = live.llm
            text = f"llm: {llm.provider} · {llm.model}"
            for label, knob in (
                ("images", llm.image_model),
                ("audio", llm.audio_model),
                ("video", llm.video_model),
                ("salience", llm.salience_model),
            ):
                if knob:
                    # 'default' and its legacy spelling 'base' read as the
                    # main model they resolve to — the overview shows the
                    # truth the running process serves with, never a knob
                    # word that looks like nothing
                    resolved = llm.model if knob in (MODEL_BASE, MODEL_DEFAULT) else knob
                    text += f" · {label} {resolved}"
            text += f" · max {_plain_value(llm.max_tokens)} tokens"
            return text
        if name == "agent":
            a = live.agent
            return (
                f"agent: tick {_plain_value(a.tick_seconds)}s · up to {a.max_tool_iterations} "
                f"tool calls a turn · turns capped at {_plain_value(a.turn_timeout_seconds)}s · "
                f"daily cap {a.daily_surface_cap} · "
                f"quiet hours "
                f"{a.quiet_hours or 'off'} (urgent at {_plain_value(a.quiet_urgent_salience)})"
            )
        if name == "salience":
            s = live.salience
            return f"salience: notice at {_plain_value(s.threshold)} · at most {s.rate_cap_per_hour} an hour"
        if name == "messaging":
            m = live.messaging
            onoff = lambda t: "on" if t.enabled else "off"  # noqa: E731
            return f"messaging: telegram {onoff(m.telegram)} · WhatsApp {onoff(m.whatsapp)}"
        if name == "contacts":
            c = live.contacts
            senders = (
                f" · {len(c.allowlist)} allowed senders"
                if c.allowlist
                else " · everyone can reach me"
            )
            apps = [
                f"{app} {s.mode or 'default'} ({len(s.allowlist)})"
                for app in ("gmail", "telegram", "whatsapp")
                if (s := getattr(c, app)) is not None and (s.mode is not None or s.allowlist)
            ]
            own = f" · own lists: {', '.join(apps)}" if apps else ""
            return f"contacts: allowlist {c.mode}{senders}{own}"
        if name == "authz":
            a = live.authz
            plural = "rule" if len(a.rules) == 1 else "rules"
            return f"authz: {len(a.rules)} user {plural} · approvals wait {_plain_value(a.approval_ttl_hours)}h"
        if name == "proactive":
            p = live.proactive
            state = "on" if p.enabled else "off"
            limit = (
                "no daily task limit"
                if p.max_tasks_per_day is None
                else f"at most {p.max_tasks_per_day} tasks a day"
            )
            return (
                f"proactive: background work {state} · every {_plain_value(p.interval_minutes)}min"
                f" · {limit} · skills: "
                f"{', '.join(p.skills) or 'none'}"
            )
        if name == "workbench":
            w = live.workbench
            return (
                f"workbench: {w.provider} first · {w.monthly_minutes_cap} batch minutes a month"
                f" · {w.job_timeout_minutes}min a job"
            )
        if name == "media":
            m = live.media
            return (
                f"media: keeps up to {_plain_value(m.storage_quota_mb)} MB"
                f" · images via {m.image_provider}"
                f" · at most {m.max_images_per_day} images and {m.max_sandbox_jobs_per_day} media jobs a day"
            )
        servers = live.mcp_servers
        if not servers:
            return "mcp_servers: none configured"
        return "mcp_servers: " + ", ".join(_plain_entry(s) for s in servers)

    def _section_show(self, name: str) -> str:
        lines = [f"{name} — config.yaml values with your chat changes marked:"]
        if name == "mcp_servers":
            if not self._live.mcp_servers:
                lines.append("  (no apps configured)")
            for s in self._live.mcp_servers:
                base_s = next((b for b in self._base.mcp_servers if b.name == s.name), None)
                marker = "" if base_s is not None and base_s == s else " (changed from config.yaml)"
                lines.append(f"  {_plain_entry(s)}{marker}")
            return "\n".join(lines)
        if name == "messaging":
            for platform in type(self._live.messaging).model_fields:
                live_v = getattr(self._live.messaging, platform).enabled
                base_v = getattr(self._base.messaging, platform).enabled
                marker = " (changed from config.yaml)" if live_v != base_v else ""
                lines.append(f"  {platform}.enabled = {_plain_value(live_v)}{marker}")
            return "\n".join(lines)
        section_live = getattr(self._live, name)
        section_base = getattr(self._base, name)
        for field in type(section_live).model_fields:
            live_v = getattr(section_live, field)
            base_v = getattr(section_base, field)
            if isinstance(live_v, list):
                lines.append(f"  {field}: {len(live_v)} entries")
                lines.extend(f"    {_plain_entry(e)}" for e in live_v)
            elif isinstance(live_v, AppContacts):
                # one app's own slice: its switch in plain words, its people under it
                marker = " (changed from config.yaml)" if live_v != base_v else ""
                lines.append(f"  {field}: {live_v.mode or 'follows the default'}{marker}")
                lines.extend(f"    {_plain_entry(e)}" for e in live_v.allowlist)
            else:
                marker = " (changed from config.yaml)" if live_v != base_v else ""
                shown = (
                    _llm_knob_text(field, live_v, section_live.model)
                    if name == "llm" and field in _KNOB_EMPTY_TEXT
                    else _plain_value(live_v)
                )
                lines.append(f"  {field} = {shown}{marker}")
        return "\n".join(lines)

    def _one_show(self, resolved: _Resolved) -> str:
        live_v = getattr(resolved.container, resolved.field)
        # the perception knobs say what they mean, not their raw words
        knob = (
            _llm_knob_text(resolved.field, live_v, self._live.llm.model)
            if resolved.canonical.startswith("llm.") and resolved.field in _KNOB_EMPTY_TEXT
            else None
        )
        if knob is not None:
            suffix = (
                " (changed from config.yaml)"
                if resolved.base_container is None
                or live_v != getattr(resolved.base_container, resolved.field)
                else ""
            )
            return f"{resolved.canonical} = {knob}{suffix}"
        if resolved.base_container is None:
            return f"{resolved.canonical} = {_plain_value(live_v)} (not in config.yaml — set from chat)"
        base_v = getattr(resolved.base_container, resolved.field)
        if resolved.kind == "list":
            lines = [f"{resolved.canonical}: {len(live_v)} entries (config.yaml has {len(base_v)})"]
            lines.extend(f"  {_plain_entry(e)}" for e in live_v)
            return "\n".join(lines)
        if live_v != base_v:
            return (
                f"{resolved.canonical} = {_plain_value(live_v)} "
                f"(changed from config.yaml, which says {_plain_value(base_v)})"
            )
        return f"{resolved.canonical} = {_plain_value(live_v)} (config.yaml's value)"
