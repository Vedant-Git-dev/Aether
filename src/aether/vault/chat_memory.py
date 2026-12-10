"""Index admitted chat with the configured processor under its own vault grant."""

from __future__ import annotations

import asyncio
import math
import os
from typing import TYPE_CHECKING

import httpx

from ..llm.base import ProviderError
from ..llm.embedding_models import EmbeddingRoute, embedding_route
from ..memory.entities import Sender
from ..memory.events import EventStore, is_allowlisted
from ..memory.lexical import LexicalIndex
from ..memory.storage import (
    chat_index_coverage,
    complete_chat_index,
    delay_chat_index,
    due_chat_index,
    has_chat_index,
    recent_chat_index_events,
    replace_chat_index_chunks,
    retained_chat_event_ids,
)
from ..memory.vectors import VectorMemory
from ..secret_store import SecretStore
from .errors import VaultProtocolError
from .runtime import STORAGE_ERRORS
from .scope import VaultError

if TYPE_CHECKING:
    from .lease_work import LeaseWork

_INDEX = "memory.index_chat"
_QUERY = "memory.embed_chat_query"


def permits(service, use_case: str) -> bool:
    authorization = service.authorization
    return authorization is not None and use_case in authorization["use_cases"]


def configured_route(config):
    return embedding_route(
        config.llm.embedding_model,
        custom_name=config.llm.embedding_custom_model,
        custom_url=os.environ.get("AETHER_EMBEDDING_CUSTOM_URL", ""),
        custom_dims=config.llm.embedding_custom_dimensions,
    )


class ChatEmbedder:
    def __init__(self, work: LeaseWork, route: EmbeddingRoute, key: str, *, task: str):
        self.model = route.generation
        self.dims = route.dims
        self._route = route
        self._key = key
        self._work = work
        self._task = task

    async def embed(self, texts, task="document"):
        if task != self._task or (not self._key and self._route.provider != "custom"):
            raise VaultProtocolError("bad_scope")
        from .keyed_work import _embedding_http

        vectors = []
        async with _embedding_http() as client:
            for text in texts:
                self._work.scope.require("credentials", dict(self._work.scope.refs)["credentials"])
                response = await self._work.step(
                    lambda text=text: client.post(
                        self._route.url,
                        json=self._route.body(text, task),
                        headers=self._route.headers(self._key),
                    )
                )
                if not response.is_success:
                    raise ProviderError("Chat embeddings are unavailable.")
                vectors.append(checked_embedding(self._route, response.json()))
        return vectors


def checked_embedding(route: EmbeddingRoute, payload: dict) -> list[float]:
    try:
        values = route.values(payload)
        valid = len(values) == route.dims and all(
            type(value) in (int, float) and math.isfinite(value) for value in values
        )
    except (IndexError, KeyError, TypeError, ValueError, OverflowError):
        valid = False
    if not valid:
        raise ProviderError("Chat embedding dimensions did not match.")
    return values


async def index_chat(service, config_path: str | None) -> int:
    from .keyed_work import TransactionPool, active_refs, scoped_config

    if not permits(service, _INDEX):
        return 0
    refs = active_refs(service, ("credentials", "memory", "operations"))
    memory = refs["memory"]
    indexed = 0
    async with (
        service.work(
            operation="approved_dispatch",
            use_case=_INDEX,
            refs=refs.items(),
            ttl=30,
            writes={("memory", memory): 32},
        ) as work,
        work.transaction() as conn,
    ):
        pool = TransactionPool(conn)
        config = await scoped_config(pool, work.scope, refs["operations"], config_path)
        route = configured_route(config)
        if route is None:
            return 0
        key = await SecretStore.scoped(pool, work.scope, ver=refs["credentials"]).get(
            route.credential
        )
        if not key and route.provider != "custom":
            return 0
        token = work.scope.token("embed.model", route.generation, version=memory)
        rows = await due_chat_index(conn, token)
        events = EventStore.scoped(pool, work.scope, None, config.contacts, ver=memory)
        embedder = ChatEmbedder(work, route, key or "", task="document")
        vectors = VectorMemory.scoped(pool, work.scope, embedder, ver=memory)
        if rows and not (await chat_index_coverage(pool, token))["indexed"]:
            try:
                async with asyncio.timeout(5):
                    await embedder.embed(["Aether embedding compatibility check."], task="document")
            except (ProviderError, TimeoutError, ValueError, httpx.HTTPError):
                for row in rows:
                    await delay_chat_index(conn, row["event_id"])
                return 0
        for row in rows:
            event = await events.get(row["event_id"])
            if event is None:
                continue
            sender = event.payload.get("sender") or {}
            identity = sender.get("provider_id")
            actor = Sender(event.source, sender.get("handle", ""), (f"id:{identity}",))
            if not is_allowlisted(config.contacts, event.source, actor):
                await delay_chat_index(conn, event.id, revoked=True)
                continue
            try:
                async with asyncio.timeout(5), conn.transaction():
                    await replace_chat_index_chunks(conn, event.id, token)
                    await vectors.index_event(
                        event.id,
                        event.source,
                        event.kind,
                        {"text": event.payload["text"]},
                        event.occurred_at,
                    )
                    await complete_chat_index(conn, event.id, token)
                indexed += 1
            except (ProviderError, TimeoutError, ValueError, httpx.HTTPError):
                await delay_chat_index(conn, event.id)
    return indexed


async def watch_chat_index(runtime, config_path: str | None):
    while True:
        try:
            service = runtime.serving()
            if await has_chat_index(runtime.store.pool):
                await index_chat(service, config_path)
        except* (VaultError, VaultProtocolError, *STORAGE_ERRORS):
            pass
        await asyncio.sleep(20)


async def recall_chat(service, work, conn, config, turn, query: str, admitted_text: str) -> str:
    from .keyed_work import TransactionPool, active_refs

    refs = dict(work.scope.refs)
    memory = refs["memory"]
    pool = TransactionPool(conn)
    rows = await recent_chat_index_events(conn, min(config.memory.hot_events, 512))
    store = EventStore.scoped(pool, work.scope, None, config.contacts, ver=memory)
    lexical = LexicalIndex()
    allowed = {}
    for row in rows:
        event = store._to_event(row)
        payload = event.payload
        if (
            event.source != turn.surface
            or payload.get("chat_ref") != turn.conversation
            or payload.get("message_id") == turn.message_id
            or (
                turn.surface != "web"
                and (payload.get("sender") or {}).get("provider_id") != str(turn.owner)
            )
        ):
            continue
        allowed[event.id] = event
        lexical.add_chunk(
            chunk_id=event.id,
            event_id=event.id,
            ordinal=0,
            source=event.source,
            kind=event.kind,
            filename="",
            location="",
            occurred_at=event.occurred_at,
            text=payload.get("text", ""),
        )
    keyword = lexical.search(query, limit=5)
    semantic = []
    route = configured_route(config)
    if route is not None and allowed and permits(service, _QUERY):
        try:
            async with asyncio.timeout(4):
                credential = active_refs(service, ("credentials",))["credentials"]
                async with service.work(
                    operation="approved_dispatch",
                    use_case=_QUERY,
                    refs=[("credentials", credential)],
                    ttl=10,
                    grant_wait=2,
                ) as dispatch:
                    secret = SecretStore.scoped(pool, dispatch.scope, ver=credential)
                    key = await secret.get(route.credential)
                    if key or route.provider == "custom":
                        embedder = ChatEmbedder(dispatch, route, key or "", task="query")
                        query_vector = (await embedder.embed([admitted_text], task="query"))[0]
                        vectors = VectorMemory.scoped(pool, work.scope, embedder, ver=memory)
                        semantic = await vectors.search_vector(
                            query_vector,
                            limit=5,
                            event_ids=allowed.keys(),
                        )
        except* (
            TimeoutError,
            ProviderError,
            ValueError,
            httpx.HTTPError,
            VaultProtocolError,
            VaultError,
        ):
            pass
    scores = {}
    for hits in (keyword, semantic):
        seen = set()
        for rank, hit in enumerate(hits, start=1):
            if hit.event_id not in seen:
                scores[hit.event_id] = scores.get(hit.event_id, 0) + 1 / (60 + rank)
                seen.add(hit.event_id)
    if scores:
        surviving = await retained_chat_event_ids(conn, scores)
        scores = {event_id: scores[event_id] for event_id in surviving}
    if not scores:
        return "I couldn't find a matching earlier message in this conversation."
    lines = []
    from ..memory.timewindow import local_stamp

    for event_id in sorted(scores, key=scores.get, reverse=True)[:3]:
        event = allowed[event_id]
        at = local_stamp(event.occurred_at, config.memory.default_timezone)
        text = " ".join(event.payload["text"].split())[:350]
        lines.append(f"{at} · You wrote: “{text}”")
    return "\n".join(lines)
