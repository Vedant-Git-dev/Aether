"""FastAPI app factory + startup wiring."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, restart
from .agent import AgentLoop, CaptureRequestBox, SurfaceFanout, register_native_tools
from .agent.settings import AgentSettings
from .agent.tools import describe_full
from .agent.traces import Traces
from .alerts.engine import AlertEngine
from .alerts.migrate import routines_to_alerts
from .alerts.notifications import AlertNotifications
from .alerts.store import AlertStore
from .alerts.wording import AlertWording
from .api import router as api_router
from .authz.approvals import Approvals
from .authz.audit import AuditLog
from .authz.policy import Policy, PolicyError
from .chat import ChatHistory
from .config import (
    MODEL_BASE,
    MODEL_DEFAULT,
    MODEL_OFF,
    AppConfig,
    Settings,
    load_config,
)
from .config_store import ConfigManager, ConfigOverrides
from .config_validation import format_startup_problems, startup_problems
from .connectors import build_messaging_connectors
from .connectors.attachments import AttachmentProcessor
from .connectors.mail_allowlist import MailAllowlist
from .connectors.mcp_host import MCPHost
from .connectors.registry import ToolRegistry
from .connectors.screenvision import ScreenVision
from .connectors.telegram import WEBHOOK_PATH, TelegramConnector
from .connectors.whatsapp import WhatsAppConnector
from .counters import DailyCounters
from .db_resilience import CircuitBreaker
from .llm.base import ProviderError
from .llm.embeddings import GeminiEmbedder
from .llm.model_list import ModelCatalog, is_sentinel
from .llm.registry import ProviderRegistry, settings_with_resolved_keys
from .logging_setup import configure_logging
from .media.editing import MediaEditor
from .media.frames import LocalFrames
from .media.generate import ImageGenerator
from .media.library import maintain
from .media.reader import verify_readers
from .media.store import MediaStore
from .media.voice import GroqTranscriber
from .memory.budget import DailyBudget
from .memory.commitments import Commitments
from .memory.conclusions import Conclusions
from .memory.context import ContextBuilder
from .memory.control import MemoryControl
from .memory.crypto import Cipher, CryptoError, generate_key_b64
from .memory.db import create_pool, run_migrations
from .memory.deliveries import Deliveries
from .memory.enrich import Enricher, LLMClassifier
from .memory.entities import Entities, LLMSamePersonJudge
from .memory.events import EventStore
from .memory.facts import Facts
from .memory.focus import Focus
from .memory.held_notes import DbHeldNotes
from .memory.inbound import DbInboundStates
from .memory.indexes import MemoryIndex
from .memory.lexical import LexicalIndex
from .memory.pipeline import QueryPipeline, retrieval_config_from
from .memory.retrieve import listwise_reranker
from .memory.salience import LLMJudge, Salience
from .memory.seal_migrate import seal_for_cutover
from .memory.storage import MemoryAccess, StorageGuardError, enforce_schema
from .memory.summaries import LLMSummarizer, Summaries, SummaryJob
from .memory.vectors import VectorMemory
from .memory.views import Views
from .memory.work import WorkStore
from .proactive import (
    Budget,
    CommitmentReminders,
    ProactivePath,
    ProactiveStore,
    ProactiveWorker,
)
from .proactive.attention import Attention
from .providers.catalog import PROVIDERS
from .providers.crypto import TokenKeyError, TokenKeyring
from .providers.oauth import OAuthEngine
from .providers.runtime import ProviderRuntime
from .providers.store import ProviderStore
from .scheduler import Scheduler, SchedulerWorker
from .secret_env import EnvResolver
from .secret_store import SecretStore
from .skills import build_skills
from .tools.grants import BackendHealth
from .tools.manifest import audit_native_manifests
from .web import WebTools, build_client
from .workbench import Workbench, ordered
from .workbench import run as run_workbench
from .workbench.base import JobLimits, JobResult, JobSpec
from .workbench.github_actions import GitHubActionsWorkbench
from .workbench.minutes import MinuteMeter
from .workbench.modal import ModalWorkbench
from .workbench.transfers import TransferStore
from .workbench.vercel import VercelWorkbench
from .workspace import Workspace, WorkspaceWriteError

log = logging.getLogger("aether.main")

WEB_DIR = Path(__file__).parent / "web"


class StartupError(RuntimeError):
    """Fatal misconfiguration — boot refuses to continue."""


def _build_cipher(settings: Settings) -> Cipher:
    if settings.encryption_key:
        try:
            return Cipher.from_b64(
                settings.encryption_key,
                key_id=settings.encryption_key_id or "k1",
                previous_b64=settings.encryption_key_previous,
                previous_id=settings.encryption_key_previous_id,
            )
        except CryptoError as exc:
            raise StartupError(f"AETHER_ENCRYPTION_KEY is invalid: {exc}") from exc
    if settings.dev_ephemeral_key:
        log.warning(
            "AETHER_ENCRYPTION_KEY not set — using an EPHEMERAL key. "
            "Encrypted data will be unreadable after a restart. "
            "Set AETHER_DEV_EPHEMERAL_KEY=0 and configure a real key for anything real."
        )
        return Cipher.from_b64(generate_key_b64(), key_id="dev")
    raise StartupError(
        "AETHER_ENCRYPTION_KEY is not set. Generate one with:\n"
        '  python -c "from aether.memory.crypto import generate_key_b64; print(generate_key_b64())"\n'
        "(or set AETHER_DEV_EPHEMERAL_KEY=1 for a throwaway dev instance)"
    )


def create_app(
    settings: Settings | None = None,
    config_path: str | None = None,
) -> FastAPI:
    configure_logging()
    settings = settings or Settings()
    config: AppConfig = load_config(config_path)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # --- fail-fast validation -----------------------------------------
        # Values that cannot be pasted after boot are checked before the
        # database is touched. One plain list, every problem at once.
        problems = startup_problems(settings, config, require_keys=False)
        if problems:
            raise StartupError(format_startup_problems(problems))
        verify_readers()
        cipher = _build_cipher(settings)
        try:
            token_keyring = TokenKeyring.from_values(
                active_key_b64=settings.token_encryption_key,
                active_id=settings.token_encryption_key_id,
                previous_key_b64=settings.token_encryption_key_previous,
                previous_id=settings.token_encryption_key_previous_id,
            )
        except TokenKeyError as exc:
            raise StartupError(f"provider token keyring: {exc}") from exc
        if token_keyring is None:
            log.warning(
                "AETHER_TOKEN_ENCRYPTION_KEY not set — direct provider connections are disabled"
            )

        # --- database ------------------------------------------------------
        # one breaker for the one pool: an outage fails fast instead of
        # retrying through every loop on every tick
        breaker = CircuitBreaker()
        pool = await create_pool(settings.database_url, breaker=breaker)

        # a deploy seals and cuts over in one boot: the sealer runs between
        # the expand migration and the drop migration, so nobody has to
        # remember a manual step. A failure stops the boot instead of
        # letting the cutover erase unsealed content.
        async def _seal_before_migration(version: str) -> None:
            if version != "018_sealed_cutover":
                return
            try:
                await seal_for_cutover(pool, cipher)
            except RuntimeError as exc:
                raise StartupError(str(exc)) from exc

        applied = await run_migrations(pool, before=_seal_before_migration)
        await MemoryAccess(pool, cipher).initialize_install(applied, config.continuity_ceiling)
        log.info("database ready (migrations applied this boot: %s)", applied or "none")
        # the storage guard: refuse to run on a schema that still stores
        # user-derived content in plain columns. Warns during the migration
        # window; flips to enforce when the ledger is empty.
        try:
            await enforce_schema(pool, config.memory.schema_audit)
        except StorageGuardError as exc:
            raise StartupError(str(exc)) from exc

        # --- secrets by name ------------------------------------------------
        # keys pasted in the /apps walk (consumed before ingest) live
        # encrypted like everything else; the resolver is how every act
        # reads a key — by name, fresh — so a key added after boot needs no
        # restart.
        secret_store = SecretStore(pool, cipher)
        env_resolver = EnvResolver(secrets=secret_store)
        app.state.secrets = secret_store
        app.state.resolver = env_resolver
        # the same truth for the chat wire: a provider key pasted in the
        # panel is in the encrypted store, not .env, so boot asks the
        # resolver before building the LLM layer — otherwise the model
        # dropdown lists that key's models while every turn still says no
        # provider is configured.
        llm_settings = await settings_with_resolved_keys(settings, env_resolver)
        # The key-dependent half of the required set: the chosen provider's
        # key, the Gemini key when memory search is on, and each enabled
        # surface's bot token. A key pasted in the panel counts exactly like
        # one in .env. One plain list; boot refuses rather than running a
        # feature that would quietly do nothing.
        key_problems = startup_problems(llm_settings, config)
        if key_problems:
            raise StartupError(format_startup_problems(key_problems))
        # the Settings page's model dropdowns ask this for the models each
        # configured key can reach — fetched live per provider, cached by
        # key, so a pasted key lists its models without a restart
        app.state.model_catalog = ModelCatalog(
            env_resolver,
            base_urls={
                "nvidia": settings.nvidia_base_url,
                "groq": settings.groq_base_url,
            },
        )

        # --- chat-made config: rows merge onto the live config, in place ----
        # Before anything reads a section — an authz or allowlist override
        # must already be in effect when the first Policy and store are built.
        overrides = ConfigOverrides(pool, cipher)
        await overrides.upgrade_assistant(config)
        config_manager = ConfigManager(overrides, settings, config)
        await config_manager.bootstrap()
        app.state.config_manager = config_manager

        try:
            policy = Policy(config.authz.rules)
        except PolicyError as exc:
            raise StartupError(f"bad authz rule: {exc}") from exc

        app.state.cipher = cipher
        app.state.settings = settings
        app.state.config = config

        # --- daily counters + the web tools ---------------------------------
        # counts only (search totals, the proactive budgets later) and
        # the hardened fetch/search pair — both live on the resolver, so
        # a key pasted after boot connects without a restart.
        counters = DailyCounters(pool)
        app.state.counters = counters
        web_client = build_client()
        web_tools = WebTools(
            resolver=env_resolver, counters=counters, config=config, client=web_client
        )
        app.state.web = web_tools

        # --- the workbench: where a job runs when it must not run here ----
        # every provider is inert without its keys, so the ladder is safe
        # to build unconditionally — each provider answers for itself.
        # The batch queue additionally needs its own repository named and
        # this instance's public address (the one-time URLs it hands a
        # runner have to point somewhere); without them it stays
        # unconstructed and the ladder simply never sees it.
        transfers = TransferStore(pool, cipher)
        app.state.transfers = transfers
        sandboxes: list[Workbench] = [
            ModalWorkbench(resolver=env_resolver),
            VercelWorkbench(resolver=env_resolver),
        ]
        actions = None
        if (
            config.workbench.actions_repo
            and config.workbench.actions_workflow
            and settings.public_url
        ):
            actions = GitHubActionsWorkbench(
                resolver=env_resolver,
                transfers=transfers,
                public_url=settings.public_url,
                repo=config.workbench.actions_repo,
                workflow=config.workbench.actions_workflow,
                ref=config.workbench.actions_ref,
                monthly_minutes_cap=config.workbench.monthly_minutes_cap,
                minutes=MinuteMeter(pool),
            )
            sandboxes.append(actions)
        ladder = ordered(sandboxes, config.workbench.provider)

        async def _run_job(spec: JobSpec) -> JobResult:
            """One job through the routing ladder, with the configured job
            timeout as a ceiling every spec is clamped to — a skill may
            ask for less, never more."""
            limits = JobLimits(
                timeout_seconds=min(
                    spec.limits.timeout_seconds, config.workbench.job_timeout_minutes * 60
                ),
                max_output_bytes=spec.limits.max_output_bytes,
            )
            return await run_workbench(replace(spec, limits=limits), ladder)

        # Perception is local. Video editing still uses the workbench.
        frame_watcher = LocalFrames()

        # --- vector memory: free embeddings make recall semantic ----------
        # best effort, same as the providers — without a key the layer is a
        # quiet no-op and memory search reports the failure plainly. The
        # seam speaks Gemini only: a value pointing at another provider
        # says so and leaves the layer off rather than guessing.
        embedder = None
        knob = config.llm.embedding_model
        if knob and knob not in (MODEL_BASE, MODEL_DEFAULT, MODEL_OFF):
            provider, sep, embed_model = knob.partition("/")
            if not sep:  # a bare id — the embedding seam has only ever spoken Gemini
                provider, embed_model = "gemini", knob
            if provider != "gemini":
                log.warning(
                    "embedding model set to a %s model — memory search needs "
                    "Gemini, so it stays off",
                    provider,
                )
            elif llm_settings.gemini_api_key:
                try:
                    embedder = GeminiEmbedder.build(llm_settings.gemini_api_key, embed_model)
                except ProviderError as exc:
                    log.warning(
                        "embedding model unavailable (%s) — memory search is "
                        "unavailable until the key is set",
                        exc,
                    )
        # optional background work pauses once the day's measured use reaches
        # the configured daily totals; interactive work never consults it
        budget = DailyBudget(
            getattr(pool, "meter", None),
            max_queries=config.db.daily_query_budget,
            max_bytes=int(config.db.daily_response_budget_mb * 1024 * 1024),
        )
        vectors = VectorMemory(pool, cipher, embedder, budget=budget)
        # the resident vector matrix: recall ranks in process, so this is the
        # one full read of memory_chunks for the process's lifetime. It reads
        # ids and sealed vectors only; text stays on disk until a hit cites it
        await vectors.load_cache(max_chunks=config.memory.vector_cache_max_chunks)

        # --- memory + authz ------------------------------------------------
        audit = AuditLog(pool)
        # the resident event index: filtering and ordering cannot read the
        # sealed columns in SQL, so the hot set is decrypted once at boot
        # and kept current by every ingest and salience write
        memory_index = MemoryIndex()
        await memory_index.rebuild(pool, cipher, hot_limit=config.memory.hot_events)
        app.state.memory_index = memory_index
        # the lexical half of retrieval: an in-memory BM25 index over the
        # same sealed chunks, rebuilt at boot and kept current by the one
        # chunk writer. It is what answers a name, a filename or "slide 3"
        # when the embedding path cannot
        lexical = LexicalIndex(
            hot_chunks=config.memory.hot_chunks,
            cold_batch=config.memory.cold_batch,
        )
        await lexical.rebuild(pool, cipher)
        app.state.lexical_index = lexical

        def _chunk_listener(chunk: dict[str, Any]) -> None:
            if chunk.get("action") == "remove":
                lexical.remove_event(int(chunk["event_id"]))
                return
            lexical.add_chunk(
                chunk_id=int(chunk["chunk_id"]),
                event_id=int(chunk["event_id"]),
                ordinal=int(chunk.get("ordinal") or 0),
                source=str(chunk.get("source", "")),
                kind=str(chunk.get("kind", "")),
                filename=str(chunk.get("filename", "")),
                location=str(chunk.get("location", "")),
                occurred_at=chunk.get("occurred_at") or datetime.now(UTC),
                text=str(chunk.get("text", "")),
                scope=chunk.get("scope", ""),
            )

        vectors.add_chunk_listener(_chunk_listener)
        events = EventStore(
            pool,
            cipher,
            audit,
            config.contacts,
            indexer=vectors,
            index=memory_index,
            cold_batch=config.memory.cold_batch,
        )
        approvals = Approvals(pool, cipher, audit, config.authz.approval_ttl_hours)
        agent_settings = AgentSettings(pool, cipher)
        app.state.audit = audit
        app.state.events = events
        app.state.approvals = approvals
        app.state.agent_settings = agent_settings

        # --- connectors: MCP host + the flat tool namespace -----------------
        host = MCPHost(config.mcp_servers, resolver=env_resolver)
        host.start()
        app.state.mcp_host = host
        tools = ToolRegistry(
            health=BackendHealth(host.is_healthy), max_loaded=config.tools.max_loaded
        )
        tools.attach_mcp(host)
        # the gmail allowlist rides every bulk read the namespace executes
        mail_filter = MailAllowlist(config.contacts, audit)
        tools.attach_mail_filter(mail_filter)
        log.info("mcp tools in the namespace: %d", tools.sync_mcp_tools())
        app.state.tools = tools

        # --- direct provider connections -----------------------------------
        # Tokens live in their own encrypted store, under a keyring separate
        # from the content key. Without that keyring the runtime still exists
        # so the panel can say why, but it exposes no actions and stores
        # nothing.
        provider_http = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0))
        provider_store = (
            ProviderStore(pool, token_keyring, cipher) if token_keyring is not None else None
        )
        provider_oauth = (
            OAuthEngine(
                store=provider_store,
                resolver=env_resolver,
                http=provider_http,
                audit=audit,
            )
            if provider_store is not None
            else None
        )
        provider_runtime = ProviderRuntime(
            definitions=PROVIDERS,
            store=provider_store,
            oauth=provider_oauth,
            http=provider_http,
            registry=tools,
            audit=audit,
            resolver=env_resolver,
            config=config,
            public_base_url=settings.public_url,
            port=settings.port,
            secrets=secret_store,
            approvals=approvals,
        )
        if config.providers.enabled and provider_store is not None:
            try:
                log.info(
                    "provider tools in the namespace: %d", await provider_runtime.register_tools()
                )
            except Exception:
                log.exception("provider tool registration failed — continuing")
        app.state.provider_store = provider_store
        app.state.provider_runtime = provider_runtime

        # --- encrypted media storage ----------------------------------------
        # shared files, screen captures, and later generated images become
        # AES-GCM blobs bound to their row, kept under a quota with
        # least-recently-use eviction; references from pending approvals
        # and undelivered results survive the broom. Wired here because
        # the perception layers below store into it.
        media_store = MediaStore(pool, cipher, config.media)
        app.state.media_store = media_store

        # whether any sandbox on the ladder could take an edit job —
        # asked before any bytes travel, because editing has no
        # degraded fallback to fall back to
        async def _ffmpeg_capable() -> bool:
            for sandbox in ladder:
                if await sandbox.available() and sandbox.has_ffmpeg:
                    return True
            return False

        # the edit job's runner — same ladder, same media job budget
        editor = MediaEditor(_run_job, counters, config.media, media_store, _ffmpeg_capable)
        app.state.media_editor = editor

        # the image-maker's runner — keyless Pollinations by default, the
        # AI Studio key as the quality rung; every made image is a stored
        # file, capped per day
        image_generator = ImageGenerator(env_resolver, counters, config, media_store)
        app.state.image_generator = image_generator

        # --- llm providers (best effort: the agent boots without keys) ----
        try:
            providers = ProviderRegistry.from_config(llm_settings, config.llm)
        except ProviderError as exc:
            providers = None
            log.warning(
                "LLM provider unavailable (%s) — chat replies, salience judging, "
                "and screen vision stay off until the keys are configured",
                exc,
            )
        app.state.providers = providers
        app.state.screen_vision = (
            ScreenVision(providers, events, media=media_store) if providers else None
        )
        # shared chat files ride the same rails — the loop's drain calls it
        # (the transcriber resolves GROQ_API_KEY fresh per note, so a paste
        # applies without a restart and an unset key just leaves notes kept)
        app.state.attachments = (
            AttachmentProcessor(
                providers,
                events,
                indexer=vectors,
                media=media_store,
                voice=GroqTranscriber(env_resolver),
                frames=frame_watcher,
            )
            if providers
            else None
        )

        judge_provider = providers.for_role("salience") if providers else None
        # turning the first pass off must not also stop person-merging:
        # the same-person judge falls back to the main model, so only the
        # skim goes dark
        identity_provider = judge_provider or (
            providers.for_role("reasoning") if providers else None
        )
        entities = Entities(pool, cipher, audit, LLMSamePersonJudge(identity_provider))
        salience = Salience(events, LLMJudge(judge_provider), config.salience)
        # write-time enrichment. The store is built before this
        # point — it needs nothing from the model — so the two are joined
        # here: addresses are linked to identities unconditionally (the
        # rendering rules depend on it and it costs no model call), and the
        # classifier rides memory.enrichment, on by default after the
        # evaluation. Without a judge provider the enricher is None and the
        # deterministic floor is all there is.
        commitments = Commitments(pool, cipher, audit)
        facts = Facts(pool, cipher, audit)
        alerts_store = AlertStore(pool, cipher, audit)
        alert_notifications = AlertNotifications(pool, cipher)
        commitment_reminders = CommitmentReminders(pool)
        app.state.alerts_store = alerts_store
        app.state.alert_notifications = alert_notifications
        app.state.commitment_reminders = commitment_reminders
        app.state.facts = facts
        enricher = (
            Enricher(
                LLMClassifier(judge_provider),
                sent_classifier=LLMClassifier(judge_provider, sent_mail=True),
                timezone=config.memory.default_timezone,
            )
            if judge_provider is not None
            else None
        )
        events.attach_enrichment(
            entities=entities,
            commitments=commitments,
            enricher=enricher,
            facts=facts,
            enrichment=config.memory.enrichment,
        )
        app.state.commitments = commitments
        # The job reads the live switch on each pass, including after an
        # initially disabled installation enables summaries without restarting.
        summaries = Summaries(pool, cipher)
        summarizer = LLMSummarizer(judge_provider) if judge_provider is not None else None
        app.state.summaries = summaries
        # the structured views (attention, commitments, entity timeline), the
        # per-chat focus object, the live-state conclusions cache and the
        # outbound delivery record
        views = Views(
            memory_index,
            commitments,
            facts=facts,
            pool=pool,
            cipher=cipher,
            timezone=config.memory.default_timezone,
            cold_batch=config.memory.cold_batch,
            core_facts_chars=config.memory.core_facts_chars,
        )
        focus = Focus(pool, cipher)
        conclusions = Conclusions(pool, cipher, ttl_seconds=config.memory.conclusion_ttl_seconds)
        deliveries = Deliveries(pool, cipher, audit)
        inbound_states = DbInboundStates(pool, cipher)
        app.state.views = views
        app.state.focus = focus
        app.state.conclusions = conclusions
        app.state.deliveries = deliveries
        app.state.inbound_states = inbound_states
        context = ContextBuilder(events, entities, approvals, config.agent, facts=facts)
        scheduler = Scheduler(pool, cipher, audit)
        app.state.entities = entities
        app.state.scheduler = scheduler
        # the routed query pipeline — routing, lexical + vector fusion, the
        # relevance gate and packing. Built here, gated per turn by
        # memory.query_pipeline, with the old vector recall as fallback.
        query_pipeline = QueryPipeline(
            lexical=lexical,
            index=memory_index,
            views=views,
            vectors=vectors,
            summaries=summaries,
            cfg=retrieval_config_from(config.memory),
            reranker=listwise_reranker(judge_provider) if judge_provider is not None else None,
            timezone=config.memory.default_timezone,
        )
        app.state.query_pipeline = query_pipeline
        # the summary generator runs off the loop's tick, one due summary per
        # pass, never in front of a reply
        summary_job = SummaryJob(
            events=events,
            summaries=summaries,
            summarizer=summarizer,
            counters=counters,
            learning=config.continuity_ceiling in ("learning", "handoff", "delegation"),
            memory=config.memory,
            timezone=config.memory.default_timezone,
        )
        app.state.summary_job = summary_job
        # memory inspection and the one way anything is forgotten. Built here
        # because it needs the stores above and the live config object (the
        # panel's flag reads go through it), and held on app.state so the
        # routes and the chat tool share one owner.
        memory_control = MemoryControl(
            pool=pool,
            cipher=cipher,
            audit=audit,
            events=events,
            index=memory_index,
            lexical=lexical,
            vectors=vectors,
            facts=facts,
            commitments=commitments,
            summaries=summaries,
            alerts=alerts_store,
            memory=config.memory,
            embedding_model=config.llm.embedding_model or "",
        )
        app.state.memory_control = memory_control
        app.state.work = WorkStore(
            memory_control.access,
            config=config,
            enabled=config.continuity_ceiling in ("local", "learning", "handoff", "delegation"),
            learning=config.continuity_ceiling in ("learning", "handoff", "delegation"),
        )
        events.learn_threads = app.state.work.learning
        events.access = memory_control.access
        vectors.access = events.access
        await events.access.reconcile_ceiling(config.continuity_ceiling)
        await events.access.evidence.cleanup()
        # the proactive worker's task rows — the same audit chain as
        # everything else; the worker and its skills land later in boot
        proactive_store = ProactiveStore(pool, cipher, audit)
        app.state.proactive_store = proactive_store
        traces = Traces(pool, cipher)
        app.state.traces = traces

        # --- workspace: the human-editable Markdown identity/memory layer ---
        # an enhancement layer, not core plumbing: a workspace that can't be
        # set up (bad permissions, a full disk) degrades to "no workspace"
        # rather than taking the whole boot down with it. Encrypted at rest
        # by default — except under the throwaway dev key, which changes
        # every boot and would eat the files on the next restart.
        workspace: Workspace | None = None
        if config.workspace.enabled:
            candidate = Workspace(pool, cipher=cipher)
            try:
                moved = 0
                if await candidate.is_empty():
                    # the one-time move off disk; rows commit before a file
                    # is removed, so a failure never destroys the old copy
                    moved = await candidate.import_from_disk(config.workspace.path)
                first_run = await candidate.ensure_scaffold()
            except WorkspaceWriteError as exc:
                log.warning("workspace unavailable (%s) — continuing without it", exc)
            else:
                workspace = candidate
                if moved:
                    await audit.append(
                        actor="system",
                        tool_name="workspace",
                        decision="allow",
                        outcome=f"moved {moved} workspace file(s) into sealed storage",
                    )
                log.info("workspace ready (first run: %s)", first_run)
        app.state.workspace = workspace

        # --- chat + the agent ------------------------------------------------
        chat_history = ChatHistory(pool, cipher, embedder=embedder)
        capture_box = CaptureRequestBox()
        app.state.chat_history = chat_history
        app.state.capture_box = capture_box

        surfaces = SurfaceFanout(history=chat_history, deliveries=deliveries)
        app.state.surfaces = surfaces
        agent = AgentLoop(
            providers=providers,
            planner=providers.for_role("reasoning") if providers else None,
            tools=tools,
            policy=policy,
            approvals=approvals,
            audit=audit,
            events=events,
            salience=salience,
            context=context,
            scheduler=scheduler,
            surfaces=surfaces,
            capture_box=capture_box,
            config=config,
            host=host,
            traces=traces,
            agent_settings=agent_settings,
            config_manager=config_manager,
            workspace=workspace,
            resolver=env_resolver,
            secret_store=secret_store,
            settings=settings,
            provider_runtime=provider_runtime,
            transcript=chat_history,
            attachments=app.state.attachments,
            vectors=vectors,
            mail_filter=mail_filter,
            media=media_store,
            entities=entities,
            views=views,
            focus=focus,
            work=app.state.work,
            conclusions=conclusions,
            deliveries=deliveries,
            inbound_states=inbound_states,
            held_notes=DbHeldNotes(pool, cipher),
            query_pipeline=query_pipeline,
            summary_job=summary_job,
            counters=counters,
            db_breaker=breaker,
        )
        app.state.agent = agent

        # --- alerts: deterministic matching and delivery --------------------
        # Built after the loop because delivery rides the surfaces and a
        # folded routine action runs through the loop's gate. Matching is
        # attached to the event store, so every ingest path — chat, mail
        # poll, attachment — produces its candidates on the tracked
        # enrichment task, never in front of a reply.
        alert_engine = AlertEngine(
            config=config,
            store=alerts_store,
            notifications=alert_notifications,
            scheduler=scheduler,
            source_available=lambda scope: (
                bool(surfaces.ready_connectors)
                if scope == "chat"
                else (
                    scope == "mail"
                    and config.providers.enabled
                    and "gmail" in tools.connected_apps()
                    and max(
                        config.providers.gmail.poll_minutes,
                        config.providers.gmail.reconcile_minutes,
                    )
                    > 0
                )
            ),
            timezone=config.memory.default_timezone,
            locale=config.agent.locale,
        )
        if config.alerts.compose_wording and providers is not None:
            # phrasing only: the provider writes the sentence from the facts
            # the engine matched, and a failure falls back to the catalog
            wording_provider = providers.for_role("reasoning")
            if wording_provider is not None:
                alert_engine.attach_wording(AlertWording(wording_provider))
        alert_engine.access = memory_control.access
        agent.attach_alerts(alert_engine)
        events.attach_proactive(alert_engine)
        try:
            await routines_to_alerts(pool, cipher, alerts_store)
            await alert_engine.hold_missed()
            await alert_engine.refresh()
        except Exception:
            log.warning("could not load alerts at boot — the first event will retry", exc_info=True)
        app.state.alerts = alert_engine

        # --- commitment reminders: the clock-driven lead -------------------
        proactive_path = ProactivePath(
            config=config,
            commitments=commitments,
            reminders=commitment_reminders,
            timezone=config.memory.default_timezone,
        )
        agent.attach_proactive_path(proactive_path)
        try:
            await proactive_path.refresh()
        except Exception:
            log.warning(
                "could not load reminder ledger at boot — the first tick will retry", exc_info=True
            )
        app.state.proactive_path = proactive_path

        app.state.whatsapp = WhatsAppConnector(config, pool, cipher)
        native = register_native_tools(
            mail_account=provider_runtime.mail_account,
            attachment_processor=app.state.attachments,
            whatsapp=app.state.whatsapp,
            registry=tools,
            schedule_lead_seconds=config.tools.schedule_lead_seconds,
            search_results=config.tools.search_results,
            locale=config.agent.locale,
            events=events,
            entities=entities,
            approvals=approvals,
            scheduler=scheduler,
            surfaces=surfaces,
            capture_box=capture_box,
            traces=traces,
            audit=audit,
            config_manager=config_manager,
            workspace=workspace,
            vectors=vectors,
            relevance_vector_floor=config.memory.relevance_vector_floor,
            pipeline=query_pipeline,
            transcript=chat_history,
            timezone=config.memory.default_timezone,
            web=web_tools,
            media=media_store,
            providers=providers,
            editor=editor,
            generator=image_generator,
            alerts=alert_engine,
            memory_control=memory_control,
            work=app.state.work,
            drafts=proactive_store,
            directions=agent_settings,
        )
        await tools.refresh_connections()
        log.info("native tools registered: %d", native)
        violations = audit_native_manifests(tools.native_names())
        if violations:
            detail = "; ".join(violations[:8])
            if config.tools.manifest_audit == "enforce":
                raise StartupError(f"tool manifest audit failed: {detail}")
            if config.tools.manifest_audit == "warn":
                log.warning("tool manifest audit: %s", detail)

        # the background worker — on by default and self-gating on
        # proactive.enabled every cycle, so it always spins and /resume
        # never needs a restart. Its own pause (the anomaly monitor, a
        # /pause) persists through the config store, and its notifications
        # ride the loop's interruption budget. The skills come from the
        # registry; each run goes through the workbench ladder and the
        # agent's own tool gate, so nothing bypasses policy or audit.
        # Built before the connectors: a task's Approve button reaches it
        # through on_task_decision, and its results reach the user through
        # the loop's own present fanout.
        async def _pause_proactive() -> None:
            await config_manager.set(
                op="set", path="proactive.enabled", value=False, source="worker"
            )

        async def _notify_proactive(text: str) -> None:
            await agent.note_to_user(text)

        async def _waiting_review():
            if not config.proactive.enabled or not config.memory.enrichment:
                return None
            return await views.waiting_review(connected=tools.connected_apps())

        app.state.attention = Attention(
            app.state.work, surfaces.send_to_user, connected=tools.connected_apps
        )
        from .skills.preparation import PreparationSkill

        preparation = PreparationSkill(
            channels=surfaces.draft_channels,
            config=config,
            settings=agent_settings,
            provider=providers.for_role("reasoning") if providers else None,
            registry=tools,
            store=proactive_store,
            workspace=workspace,
        )
        proactive_worker = ProactiveWorker(
            attention=app.state.attention,
            store=proactive_store,
            work=app.state.work,
            budget=Budget(counters, config.proactive),
            config=config,
            skills=build_skills(
                connected=tools.connected_apps, waiting=_waiting_review, preparation=preparation
            ),
            events=events,
            workspace=workspace,
            workbench=_run_job,
            executor=agent.execute_tool,
            registry=tools,
            notify=_notify_proactive,
            deliver_draft=surfaces.deliver_draft,
            pause=_pause_proactive,
            approvals=approvals,
            carry_out=agent.decide,
            present=agent.present_result,
            media=media_store,
        )
        # the panel's verdict buttons reach the worker's own decide path —
        # the same one the chat surfaces' buttons take
        app.state.proactive_worker = proactive_worker
        agent.on_new_mail = proactive_worker.new_mail

        app.state.whatsapp.attach_memory(events, media_store, app.state.attachments, budget=budget)
        connectors = build_messaging_connectors(
            settings,
            config,
            approvals=approvals,
            on_decision=agent.execute_decision,
            on_inbound=agent.handle_inbound,
            on_task_decision=proactive_worker.decide_task,
            whatsapp=app.state.whatsapp,
            render_full=describe_full,
        )
        surfaces.add_connectors(connectors)
        for connector in connectors:
            await connector.start()

        # the manager can now live-apply a chat-made change: swap the policy,
        # diff the connectors, diff the mcp host, re-parse quiet hours, or
        # arm a self-restart for an llm.* change
        config_manager.wire(
            loop=agent,
            surfaces=surfaces,
            tools=tools,
            host=host,
            approvals=approvals,
            resolver=env_resolver,
            on_task_decision=proactive_worker.decide_task,
            whatsapp=app.state.whatsapp,
        )

        worker = SchedulerWorker(scheduler, agent.execute_scheduled)

        await agent.recover_writes()
        agent.start()
        worker.start()
        proactive_worker.start()
        log.info(
            "aether running — panel%s, agent loop + scheduler live",
            "".join(f", {c.name}" for c in connectors),
        )

        import asyncio

        indexing = asyncio.create_task(maintain(media_store, events, budget))
        try:
            yield
        finally:
            indexing.cancel()
            await asyncio.gather(indexing, return_exceptions=True)

        await proactive_worker.stop()
        await worker.stop()
        if actions is not None:
            await actions.aclose()
        await agent.stop()
        for connector in surfaces.connectors:
            await connector.stop()
        if app.state.whatsapp not in surfaces.connectors:
            await app.state.whatsapp.stop()
        await host.stop()
        await web_client.aclose()
        await provider_http.aclose()
        await pool.close()
        log.info("aether stopped")

    app = FastAPI(title="Aether", version=__version__, lifespan=lifespan)
    app.include_router(api_router)
    # the panel is a Vite build artifact (source lives in webapp/) — serve it
    # when present, and say so plainly when it isn't, so a fresh checkout
    # boots without the mount crashing on a directory it doesn't have
    panel_built = (WEB_DIR / "index.html").is_file()
    if panel_built:
        app.mount("/assets", StaticFiles(directory=WEB_DIR), name="web-assets")

    @app.post(WEBHOOK_PATH, include_in_schema=False)
    async def telegram_update(request: Request) -> Response:
        secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        for connector in app.state.surfaces.connectors:
            if isinstance(connector, TelegramConnector) and connector.accepts_webhook(secret):
                await connector.receive_webhook(await request.json())
                return Response(status_code=200)
        return Response(status_code=403)

    @app.head("/healthz")
    @app.head("/health")
    @app.get("/healthz")
    @app.get("/health")
    async def healthz() -> dict:
        """Plain 200 — this is the endpoint the external uptime pinger hits."""
        return {"ok": True}

    @app.get("/v1/models")
    async def list_models() -> dict:
        """The OpenAI-compatible models answer. Local capability probes ask
        this right after /health to check whether an OpenAI-style server
        lives on the port; before this route the honest answer was a 404,
        the only error line in an otherwise clean log. Model ids are not
        secrets — the same reasoning that leaves /health unguarded."""
        llm = config.llm
        # the sentinel words name meanings, never models — "default" is the
        # main model, which is already listed
        ids = {llm.model} | {
            m
            for m in (llm.image_model, llm.audio_model, llm.video_model, llm.salience_model)
            if m and not is_sentinel(m)
        }
        return {
            "object": "list",
            "data": [
                {"id": m, "object": "model", "created": 0, "owned_by": llm.provider}
                for m in sorted(ids)
            ],
        }

    @app.get("/")
    async def index() -> Response:
        if not panel_built:
            return PlainTextResponse(
                "panel not built — run: cd webapp && npm install && npm run build",
                status_code=503,
            )
        return FileResponse(WEB_DIR / "index.html")

    return app


def main() -> None:
    """Console entry point (`aether` / `uv run aether`). A serve loop, not a
    single run: a chat-made llm.* change arms restart.request(), which flips
    this server's should_exit once the current turn has had time to land its
    words; the loop then serves a fresh app (fresh lifespan, fresh boot
    merge) without the process ever leaving the container — nobody restarts
    Aether by hand. A real SIGINT/SIGTERM never arms a restart, so the loop
    exits."""
    import os

    import uvicorn

    port = int(os.environ.get("PORT", "8000"))
    while True:
        server = uvicorn.Server(
            uvicorn.Config(create_app(), host="0.0.0.0", port=port, log_level="info")
        )
        restart.register(server)
        server.run()
        if not restart.take_pending():
            break
