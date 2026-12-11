"""Shared sealed storage and lookup layout for migration and rotation."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import asyncpg

from ..memory.allowlist import STORAGE_CATEGORIES
from ..memory.entities import normalize_handle
from ..memory.events import canonical_payload


def _decode(raw: bytes, codec: str) -> Any:
    if codec == "json":
        return json.loads(raw.decode("utf-8"))
    if codec == "text":
        return raw.decode("utf-8")
    return raw


def _quoted(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


@dataclass(frozen=True)
class SealedColumn:
    column: str
    codec: str  # "json" | "text" | "bytes"
    aad: Callable[[asyncpg.Record], str]
    family: str = "content"


@dataclass(frozen=True)
class TokenColumn:
    column: str
    domain: str
    legacy_purpose: str | None
    # the token input, derived from the row's already-opened plaintexts
    derive: Callable[[dict[str, Any], asyncpg.Record], str | bytes]
    # a content dedup tag (scope.dedup) rather than an equality lookup
    dedup: bool = False


@dataclass(frozen=True)
class TableSpec:
    table: str
    pk: str
    cat: str
    columns: tuple[SealedColumn, ...]
    tokens: tuple[TokenColumn, ...] = ()
    key_id_column: str | None = None
    ver: int = 1
    # a companion table whose rows are tombstone inputs that cannot be
    # reconstructed — its presence can stop the job
    tombstone: str | None = None
    extra_keys: tuple[str, ...] = ()


def _plain_aad(table: str, column: str, key: str = "id") -> Callable[[asyncpg.Record], str]:
    return lambda row: f"{table}:{column}:{row[key]}"


def _composite_aad(table: str, column: str, key: str) -> Callable[[asyncpg.Record], str]:
    return lambda row: f"{table}:{column}:{row[key]}"


def _row_spec(
    table: str,
    fields: tuple[tuple[str, str], ...],
    *,
    pk: str = "id",
    legacy_table: str | None = None,
    tokens: tuple[TokenColumn, ...] = (),
) -> TableSpec:
    return TableSpec(
        table,
        pk,
        STORAGE_CATEGORIES[table],
        tuple(
            SealedColumn(column, codec, _plain_aad(legacy_table or table, column, pk))
            for column, codec in fields
        ),
        tokens,
    )


def _event_dedup(meta: dict[str, Any], payload: dict[str, Any]) -> bytes:
    if (key := meta.get("dedup_key")) is not None:
        return b"dedup:" + key.encode("utf-8")
    return canonical_payload(meta["kind"], payload)


def _fact_input(plains: dict[str, Any], row: asyncpg.Record) -> str:
    body = plains["body_enc"]
    subject = " ".join(str(body.get("subject") or "").split()).lower()
    return f"{row['subject_identity_id'] or 0}\x1f{subject}\x1f{body['key']}"


# The migration registry. Every family whose row can be re-sealed from data
# already on the row has a spec; a table without one is refused, never
# guessed at.
SPECS: dict[str, TableSpec] = {
    "events": TableSpec(
        table="events",
        pk="id",
        cat="memory",
        columns=(
            SealedColumn("payload_enc", "json", _plain_aad("events", "payload_enc")),
            SealedColumn("meta_enc", "json", _plain_aad("events", "meta_enc")),
        ),
        tokens=(
            TokenColumn(
                "source_token",
                "event.source",
                "source",
                lambda plains, _: plains["meta_enc"]["source"],
            ),
            TokenColumn(
                "dedup_mac",
                "event.dedup",
                "dedup",
                lambda plains, _: _event_dedup(plains["meta_enc"], plains["payload_enc"]),
                dedup=True,
            ),
        ),
        tombstone="forgotten_events",
    ),
    "workspace_files": TableSpec(
        table="workspace_files",
        pk="id",
        cat="workspace",
        columns=(
            SealedColumn("name_enc", "text", _plain_aad("workspace_files", "name_enc")),
            SealedColumn("content_enc", "text", _plain_aad("workspace_files", "content_enc")),
        ),
        tokens=(
            TokenColumn(
                "name_token",
                "workspace.name",
                "workspace",
                lambda plains, _: plains["name_enc"],
            ),
        ),
    ),
    "media_blobs": TableSpec(
        table="media_blobs",
        pk="id",
        cat="media",
        columns=(
            SealedColumn("bytes_enc", "bytes", lambda row: f"media:bytes_enc:{row['id']}"),
            SealedColumn("meta_enc", "json", _plain_aad("media_blobs", "meta_enc")),
        ),
        tokens=(
            TokenColumn(
                "dedup_mac",
                "media.content",
                "dedup",
                lambda plains, _: plains["bytes_enc"],
                dedup=True,
            ),
            TokenColumn(
                "origin_token",
                "media.origin",
                "source",
                lambda plains, _: plains["meta_enc"]["origin"],
            ),
        ),
        tombstone="forgotten_events",
    ),
    "deliveries": TableSpec(
        table="deliveries",
        pk="id",
        cat="operations",
        columns=(
            SealedColumn("body_enc", "json", _plain_aad("deliveries", "body_enc")),
            SealedColumn("message_id_enc", "text", _plain_aad("deliveries", "message_id_enc")),
            SealedColumn("error_enc", "text", _plain_aad("deliveries", "error_enc")),
        ),
        tokens=(
            TokenColumn(
                "surface_token",
                "delivery.surface",
                "delivery",
                lambda plains, _: plains["body_enc"]["surface"],
            ),
        ),
    ),
    "provider_connections": TableSpec(
        table="provider_connections",
        pk="provider",
        cat="credentials",
        columns=(
            SealedColumn(
                "access_enc",
                "text",
                lambda row: f"provider_connections:access_enc:{row['provider']}",
                "token",
            ),
            SealedColumn(
                "refresh_enc",
                "text",
                lambda row: f"provider_connections:refresh_enc:{row['provider']}",
                "token",
            ),
            SealedColumn(
                "account_label_enc",
                "text",
                _composite_aad("provider_connections", "account_label_enc", "provider"),
            ),
            SealedColumn(
                "account_id_enc",
                "text",
                _composite_aad("provider_connections", "account_id_enc", "provider"),
            ),
            SealedColumn(
                "last_error_enc",
                "text",
                _composite_aad("provider_connections", "last_error_enc", "provider"),
            ),
        ),
        key_id_column="key_id",
    ),
    "provider_oauth_states": TableSpec(
        table="provider_oauth_states",
        pk="state_hash",
        cat="credentials",
        columns=(
            SealedColumn(
                "code_verifier_enc",
                "text",
                lambda row: f"provider_oauth_states:code_verifier_enc:{row['state_hash']}",
                "token",
            ),
        ),
        key_id_column="key_id",
    ),
    "identities": _row_spec("identities", (("profile_enc", "json"),)),
    "identity_handles": _row_spec(
        "identity_handles",
        (("handle_enc", "json"),),
        tokens=(
            TokenColumn(
                "platform_token",
                "identity.platform",
                "platform",
                lambda p, _: p["handle_enc"]["platform"],
            ),
            TokenColumn(
                "normalized_token",
                "identity.handle",
                "handle",
                lambda p, _: normalize_handle(
                    p["handle_enc"]["platform"], p["handle_enc"]["handle"]
                ),
            ),
        ),
    ),
    "entity_notes": _row_spec("entity_notes", (("payload_enc", "json"),)),
    "chat_messages": _row_spec(
        "chat_messages",
        (("payload_enc", "json"),),
        tokens=(
            TokenColumn(
                "surface_token", "chat.surface", "source", lambda p, _: p["payload_enc"]["surface"]
            ),
            TokenColumn(
                "conversation_token",
                "chat.conversation",
                None,
                lambda p, _: p["payload_enc"]["conversation"],
            ),
        ),
    ),
    "memory_chunks": TableSpec(
        "memory_chunks",
        "id",
        "memory",
        (
            SealedColumn("text_enc", "text", _plain_aad("chunks", "text_enc")),
            SealedColumn("embedding_enc", "bytes", _plain_aad("chunks", "embedding_enc")),
            SealedColumn("meta_enc", "json", _plain_aad("memory_chunks", "meta_enc")),
        ),
        (
            TokenColumn(
                "embed_model_token",
                "embed.model",
                "embed_model",
                lambda p, _: p["meta_enc"]["embed_model"],
            ),
        ),
    ),
    "facts": _row_spec(
        "facts",
        (("body_enc", "json"),),
        tokens=(TokenColumn("key_token", "fact.subject", "fact_key", _fact_input),),
    ),
    "summaries": _row_spec(
        "summaries",
        (("body_enc", "json"),),
        tokens=(
            TokenColumn(
                "period_token",
                "summary.period",
                "summary_period",
                lambda p, row: f"{row['kind']}\x1f{p['body_enc']['period']}",
            ),
        ),
    ),
    "commitments": _row_spec("commitments", (("body_enc", "json"),)),
    "commitment_reminders": TableSpec("commitment_reminders", "id", "memory", ()),
    "daily_counters": TableSpec("daily_counters", "day", "operations", ()),
    "workbench_minutes": TableSpec("workbench_minutes", "month", "operations", ()),
    "held_notes": _row_spec("held_notes", (("body_enc", "json"),)),
    "focus": TableSpec(
        "focus",
        "chat_ref_token",
        "memory",
        (
            SealedColumn(
                "state_enc",
                "json",
                lambda row: f"focus:state_enc:{bytes(row['chat_ref_token']).hex()}",
            ),
        ),
        (
            TokenColumn(
                "chat_ref_token",
                "focus.chat",
                "focus",
                lambda plains, _: plains["state_enc"]["lookup_chat"],
            ),
        ),
    ),
    "conclusions": TableSpec(
        "conclusions",
        "key_token",
        "memory",
        (
            SealedColumn(
                "value_enc",
                "json",
                lambda row: f"conclusions:value_enc:{bytes(row['key_token']).hex()}",
            ),
        ),
        (
            TokenColumn(
                "key_token",
                "conclusion.key",
                "conclusion",
                lambda plains, _: plains["value_enc"]["lookup_key"],
            ),
        ),
    ),
    "pending_approvals": _row_spec(
        "pending_approvals",
        (("params_enc", "json"), ("rules_matched_enc", "text"), ("note_enc", "text")),
    ),
    "scheduled_actions": _row_spec(
        "scheduled_actions", (("payload_enc", "json"), ("meta_enc", "json"))
    ),
    "alerts": _row_spec(
        "alerts",
        (("spec_enc", "json"), ("origin_enc", "json")),
        tokens=(
            TokenColumn(
                "scope_token",
                "alert.scope",
                "alert_scope",
                lambda plains, _: str(plains["spec_enc"].get("scope", "")),
            ),
        ),
    ),
    "alert_notifications": _row_spec(
        "alert_notifications",
        (("event_enc", "json"),),
        tokens=(
            TokenColumn(
                "key_token",
                "alert.notification",
                "alert_notification",
                lambda plains, _: (
                    plains["event_enc"].get("dedup_key")
                    or f"{plains['event_enc']['alert_id']}:{plains['event_enc']['event_id']}"
                ),
            ),
        ),
    ),
    "inbound_messages": _row_spec(
        "inbound_messages",
        (("reason_enc", "text"), ("outcome_enc", "text"), ("identity_enc", "json")),
        tokens=(
            TokenColumn(
                "chat_token",
                "inbound.chat",
                "inbound-chat",
                lambda plains, _: plains["identity_enc"]["chat"],
            ),
            TokenColumn(
                "message_token",
                "inbound.message",
                "inbound-message",
                lambda plains, _: plains["identity_enc"]["message"],
            ),
            TokenColumn(
                "key_token",
                "inbound.key",
                "inbound-key",
                lambda plains, _: plains["identity_enc"]["key"],
            ),
        ),
    ),
    "decision_traces": _row_spec("decision_traces", (("label_enc", "text"), ("trace_enc", "json"))),
    "agent_settings": _row_spec("agent_settings", (("personality_enc", "json"),)),
    "config_overrides": _row_spec("config_overrides", (("value_enc", "json"),), pk="path"),
    "connector_cursors": _row_spec("connector_cursors", (("last_seen_enc", "text"),), pk="source"),
    "routines_legacy": _row_spec(
        "routines_legacy",
        (("label_enc", "text"), ("trigger_enc", "json"), ("action_enc", "json")),
        legacy_table="routines",
    ),
    "app_secrets": TableSpec(
        "app_secrets",
        "name",
        "credentials",
        (SealedColumn("value_enc", "text", _plain_aad("app_secrets", "value", "name")),),
    ),
    "oauth_tokens": _row_spec(
        "oauth_tokens",
        (("access_enc", "text"), ("refresh_enc", "text")),
        pk="provider",
    ),
    "processed_updates": TableSpec(
        "processed_updates",
        "id",
        "operations",
        (SealedColumn("identity_enc", "text", _plain_aad("processed_updates", "identity_enc")),),
        (
            TokenColumn(
                "dedup_token",
                "processed.update",
                None,
                lambda plains, _: plains["identity_enc"],
            ),
        ),
    ),
    "workbench_transfers": TableSpec(
        "workbench_transfers",
        "token_hash",
        "operations",
        (
            SealedColumn(
                "payload_enc",
                "json",
                lambda row: f"workbench:transfer:{bytes(row['token_hash']).hex()}",
            ),
        ),
    ),
    "provider_sync_state": TableSpec(
        "provider_sync_state",
        "provider",
        "credentials",
        (
            SealedColumn(
                "value_enc",
                "text",
                lambda row: (
                    f"provider_sync_state:value_enc:{row['provider']}\x1f"
                    f"{row['app']}\x1f{row['key']}"
                ),
            ),
        ),
        extra_keys=("app", "key"),
    ),
    "proactive_tasks": _row_spec(
        "proactive_tasks",
        (
            ("label_enc", "text"),
            ("meta_enc", "json"),
            ("opportunity_enc", "json"),
            ("plan_enc", "json"),
            ("result_enc", "text"),
            ("feedback_note_enc", "text"),
        ),
        tokens=(
            TokenColumn(
                "opportunity_token",
                "proactive.opportunity",
                "opportunity",
                lambda plains, _: (
                    f"{plains['meta_enc']['skill']}\x1f{plains['meta_enc']['opportunity_key']}"
                ),
            ),
            TokenColumn(
                "day_token",
                "proactive.day",
                "day",
                lambda plains, _: plains["meta_enc"]["day"],
            ),
        ),
    ),
}
