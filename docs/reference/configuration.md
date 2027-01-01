---
title: "Configuration reference"
summary: "Every environment variable and config.yaml field, with precedence, panel edits, and validation."
read_when:
  - You are looking up a config key or an environment variable
  - You are checking a value from chat with /config
  - You are rotating an encryption key
---

# Configuration reference

Aether splits configuration in two on purpose:

- **Secrets** go in `.env` (or the encrypted store, if pasted through the panel or chat).
- **Structure and policy** go in `config.yaml`.

Both are read at boot. Changes made in the Settings panel are stored
in Postgres and override the YAML. `config.yaml`, or the built-in defaults when no file
exists, remains the baseline you can reset to.

**On this page**

- [Precedence](#precedence)
- [Environment variables](#environment-variables)
- [`config.yaml`](#configyaml)
- [Checking settings in chat](#checking-settings-in-chat)
- [Validation](#validation)

---

## Precedence

For a **secret**, Aether resolves in this order:

1. A value pasted through the panel or the `/apps` walk, stored encrypted.
2. The process environment.
3. `.env`, re-read on demand.

For a **setting**, the order is:

1. A stored override, including older changes made in chat.
2. `config.yaml`.
3. The built-in default in `src/aether/config.py`.

Reset a setting in the panel to return to the YAML or default value.

---

## Environment variables

### Required

These three are the minimum to boot.

| Name | Purpose |
| --- | --- |
| `DATABASE_URL` | Postgres connection string. Aether runs its migrations on boot. |
| `AETHER_ENCRYPTION_KEY` | Base64 of 32 random bytes. Encrypts content at rest. Losing it loses the data. |
| `AETHER_TOKEN` | Shared token for the API, panel approvals, and companion uploads. |

Boot also refuses to start when `llm.model` is empty, the chosen provider's key
is missing (Ollama excepted), `llm.embedding_model` is on without
`GEMINI_API_KEY`, or an enabled chat surface has no bot token. It prints one
list of every missing value and the fix, rather than running a feature that
would quietly do nothing. A placeholder such as `change-me` or `your_key_here`
counts as missing.

### Content key rotation

| Name | Default | Purpose |
| --- | --- | --- |
| `AETHER_ENCRYPTION_KEY_ID` | `k1` | Short label for the active key, such as `2026-10`. Written into every new sealed value. |
| `AETHER_ENCRYPTION_KEY_PREVIOUS` | unset | Previous content key, only during rotation. Values written under it stay readable. |
| `AETHER_ENCRYPTION_KEY_PREVIOUS_ID` | unset | Label for the previous content key. Required when the previous key is set. |

Content keys carry a version label. A rotation sets the new key as active and the old
one as previous: old rows stay readable, and new writes use the new version.

> [!IMPORTANT]
> Keyed blind indexes (address lookups, dedup tokens) are derived from the active key.
> After a rotation, run the re-tokenize pass before those lookups see old rows again:
>
> ```bash
> python -m aether.memory.seal_migrate --retokenize
> ```

See [sealed storage](../concepts/sealed-storage.md) for the plaintext allowlist and the sealer.

### Core options

| Name | Default | Purpose |
| --- | --- | --- |
| `PORT` | `8000` | HTTP port. `aether` binds `0.0.0.0`. |
| `LOG_LEVEL` | `INFO` | Python logging level. |
| `AETHER_PUBLIC_URL` | empty | This deployment's public address. Required for the GitHub Actions batch queue. |
| `AETHER_DEV_EPHEMERAL_KEY` | unset | Set to `1` for a throwaway instance with a key that changes every boot. **Never for real data.** |
| `AETHER_CONFIG` | `config.yaml` | Path to a different config file. |

### Provider tokens

| Name | Purpose |
| --- | --- |
| `AETHER_TOKEN_ENCRYPTION_KEY` | Base64 key for provider OAuth tokens. Separate from the content key. |
| `AETHER_TOKEN_ENCRYPTION_KEY_ID` | A short label for the active token key, such as `2026-10`. |
| `AETHER_TOKEN_ENCRYPTION_KEY_PREVIOUS` | Previous token key, for rotation. |
| `AETHER_TOKEN_ENCRYPTION_KEY_PREVIOUS_ID` | Label for the previous token key. |

Check token-key rotation with:

```bash
python -m aether.providers.rotate_tokens --check
```

> [!NOTE]
> Without `AETHER_TOKEN_ENCRYPTION_KEY`, direct provider connections stay disabled. The
> rest of Aether still boots.

### LLM providers

Set the key for the provider you use. Several can be set at once, because each model
slot may route to a different provider.

| Name | Purpose |
| --- | --- |
| `ANTHROPIC_API_KEY` | Anthropic |
| `OPENAI_API_KEY` | OpenAI |
| `GEMINI_API_KEY` | Google Gemini, and the free embedding model |
| `NVIDIA_API_KEY` | NVIDIA NIM |
| `NVIDIA_BASE_URL` | Defaults to `https://integrate.api.nvidia.com/v1` |
| `GROQ_API_KEY` | Groq, and voice-note transcription |
| `GROQ_BASE_URL` | Defaults to `https://api.groq.com/openai/v1` |
| `OLLAMA_BASE_URL` | Defaults to `http://localhost:11434/v1` |

Requests to Groq carry no `max_tokens` cap: Groq counts the requested maximum against the
model's tokens-per-minute budget, so Aether lets the model's own ceiling apply instead.
Free-tier Groq models have low per-minute budgets; see [Models](../models/index.md).

### Chat surfaces

| Name | Purpose |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Telegram bot, from BotFather. |

Enable the surface in `config.yaml` as well. A token without the toggle, or the toggle
without the token, logs why it was skipped and boots without it.

### OAuth apps

Only needed for direct provider connections. The `/apps` walk can also collect these one
at a time.

| Name | Purpose |
| --- | --- |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | Google OAuth client for Gmail, Calendar, Drive, and Docs. |
| `GOOGLE_PICKER_API_KEY`, `GOOGLE_PICKER_APP_ID` | Google Picker, used by Drive and Docs. |
| `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET` | GitHub OAuth App. A fine-grained personal token also works. |
| `LINKEDIN_CLIENT_ID`, `LINKEDIN_CLIENT_SECRET` | LinkedIn OAuth app. Tokens last about 60 days. |

### Tools and sandboxes

| Name | Purpose |
| --- | --- |
| `TAVILY_API_KEY` | Web search. Without it, `web_search` refuses in plain words. `web_fetch` still works. |
| `GROQ_API_KEY` | Also Groq as a model provider. Voice-note transcription with `whisper-large-v3`. |
| `MODAL_TOKEN_ID`, `MODAL_TOKEN_SECRET` | Modal sandbox, the default workbench. |
| `VERCEL_TOKEN`, `VERCEL_TEAM_ID`, `VERCEL_PROJECT_ID` | Vercel sandbox, the fallback. |
| `GITHUB_ACTIONS_TOKEN` | GitHub Actions batch queue. Also needs `workbench.actions_repo` and the public URL. |

> [!TIP]
> Most of these can be pasted in the panel under **Settings > Credentials**, where they
> are stored encrypted and never shown back.

---

## `config.yaml`

Every section is optional. A missing file means all defaults, and Aether boots with the
web panel and no external connectors.

**Sections:** [`llm`](#llm) · [`agent`](#agent) · [`memory`](#memory) ·
[`salience`](#salience) · [`mcp_servers`](#mcp_servers) · [`messaging`](#messaging) ·
[`contacts`](#contacts) · [`authz`](#authz) · [`workspace`](#workspace) ·
[`proactive`](#proactive) · [`workbench`](#workbench) · [`media`](#media) ·
[`providers`](#providers)

### Example

A small config that picks a model, sets quiet hours, turns on the background worker, and
requires approval for outbound mail:

```yaml
llm:
  provider: anthropic
  model: claude-opus-5

agent:
  quiet_hours: "23:00-08:00"

proactive:
  enabled: true

authz:
  rules:
    - tool_pattern: "gmail__send_email"
      decision: approve
      note: "Sends leave Aether"
```

### `llm`

| Key | Default | Notes |
| --- | --- | --- |
| `provider` | `anthropic` | `anthropic`, `openai`, `gemini`, `ollama`, `nvidia`, or `groq` |
| `model` | `claude-opus-5` | A bare id, or `provider/model` to override the provider |
| `image_model` | empty | Empty = off, `default` = main model, or a named model |
| `audio_model` | empty | Same as `image_model` |
| `video_model` | empty | Same as `image_model` |
| `salience_model` | empty | `off` disables the first pass, `default` uses the main model |
| `embedding_model` | `off` | A Gemini embedding model adds semantic search and requires `GEMINI_API_KEY`. With `off`, topic matching and keyword search over indexed material still work. The reply model is independent. |
| `max_tokens` | `16000` | Reply ceiling. Do not lower it to save time. |

### `agent`

| Key | Default | Notes |
| --- | --- | --- |
| `tick_seconds` | `30` | How often the loop checks its queue and due polls |
| `max_tool_iterations` | `12` | Tool rounds per turn, including rounds before a resume |
| `max_calls_per_batch` | `16` | Largest proposal Aether accepts in one round |
| `max_parallel_reads` | `4` | Maximum simultaneous reads within a round |
| `max_stalled_rounds` | `1` | Consecutive rounds with no new inputs, outcomes, cursors or evidence before Aether requests a final answer |
| `daily_surface_cap` | `20` | Maximum of today's events included in the prompt context |
| `turn_timeout_seconds` | `600` | One reply's hard ceiling |
| `quiet_hours` | empty | `"23:00-08:00"`, local time, wraps midnight |

At either tool limit, Aether stops executing actions and requests a plain-text
answer from the results so far. If the model proposes another action instead,
Aether discards it. For a direct request still awaiting a reply, Aether can
ask once more for text without rerunning any action. Existing approval and
unconfirmed-result safeguards still apply.

### Owner memory choices

Use **Memory → Privacy** in the signed-in panel. Wait for “Memory choices
saved” before you send a message. The choices are installation-wide, apply
immediately and survive restart. If another session changed them, refresh
before trying again. If the store cannot be read, Aether stops processing
new chat rather than assuming permission. The top-level deployment setting
`continuity_ceiling` limits the **Ongoing work** choices available to the owner.
The first startup with this upgrade sets both the ceiling and the saved
choice to **Delegation**, including on an older database restored without
the upgrade marker. Changing the file ceiling to a different value after
that startup restores control to the file. Later increases to the ceiling
leave the saved choice alone. To increase it manually, select each level
in order and wait for “Memory choices saved”. Each includes the ones above it:

| Ceiling | What the owner can enable |
| --- | --- |
| `"off"` | No new ongoing work. Regular memory, file questions and worker settings are separate. |
| `local` | Saved objectives and versions in Tasks, chat-specific focus, and eligible temporary sources. |
| `learning` | Eligible thread digests and suggested reusable methods for review. |
| `handoff` | A reviewed, expiring reference to selected work in another private chat. |
| `delegation` | Separately approved checks on a draft and optional private work notices. |

The settings below apply independently. Private chat or pausing a required
memory choice suspends ongoing work.

- **Private chat** sends just your current text to the reasoning model on
  Telegram. Commands are treated as text. There are no tools,
  file analysis, profile updates, automatic history, answer traces or retries.
  The connector can still receive attachment bytes. Aether keeps receipt and
  deduplication information, including delivery status, not a copy of your
  question or answer. The transport and model service can retain their own
  copies. Do not use this setting to protect WhatsApp imports: those have
  separate chat access and deletion controls. Turn private chat off to resume.
- **Recent conversation**, **Search history**, **Personalization** and
  **Connected sources** start on for existing capabilities. Pausing any
  one limits replies to text without tools or new chat history, summaries
  or optional background research. Unless private chat is on, recent
  messages from the verified chat can still be used if Recent conversation
  is on. During this conservative fallback, older search and personalization
  cannot be used separately. Pausing personalization also stops saving
  connected events. Disconnecting a direct provider pauses connected sources
  together. Review your links before resuming. Pausing is not erasure and
  does not cancel existing schedules, explicit reminders or external actions.
- **Forget** previews linked claims, summaries and promises for an event.
  Forgetting removes the source from local search, removes dependent summaries,
  ends linked claims and cancels open promises. Forgetting a summary alone
  suppresses its period, not the sources. Forgetting a claim or promise
  leaves an inactive record. Changes clear temporary focus, held notes and
  cached conclusions, stop pending reply retries and retire previous answers
  from automatic conversation history. Review pending actions again. Old
  records can remain in activity, execution receipts, approvals, audit history,
  attachments, manually saved workspace files, backups and other services.
  Review those separately. Nothing already transmitted can be recalled.

#### Memory choices and recovery

Before upgrading, stop all instances, save an encrypted database backup and
keep the matching current and previous keys separately. Record the application
version and last applied migration. Start one compatible instance.

**The first startup overrides earlier privacy and activity choices.** It
turns off private chat and enables recent context, history, personalization,
connected sources and Delegation. If these choices change, Aether clears
temporary context and work evidence, abandons queued or failed deliveries
and starts a new scope for upload recall. It also enables enrichment,
query routing, result review, summaries, all five background skills,
reminders, alerts and model-written alert wording. Relevant content may
reach your configured model and incur charges before you open Settings.

The upgrade raises shorter check intervals to 30 minutes and keeps longer
intervals. It removes existing daily task caps. Lower token, sandbox,
notification and alert limits rise to the defaults below. Higher budgets
and extra skills remain. Aether stores changes as encrypted
overrides without rewriting the file. Use Settings or `/config` to change or
reset them after startup and Memory → Privacy to change memory choices.
Subsequent restarts respect these edits. Keep the database and its encryption
key together.
Startup applies forward migrations and checks
saved choices. If interrupted, restart the same build; do not drop tables or
reset the controls row. No migration assigns a chat to an old transcript,
imports conversations or treats a previous memory edit as permission.

The [support matrix](../concepts/architecture.md#continuity-controls-and-tested-limits)
lists controls and tested limits. Memory & Context offers one additional
choice at a time, up to the configured ceiling. Lowering the deployment limit also lowers the
saved choice at startup. Raising it again does not restore that permission.
Changing the choice removes temporary sources and work notice settings,
stops pending replies and invalidates old links and draft checks. Review any
in-flight action against its receipt before issuing a new request.

- **Inspect or correct:** Open **Memory → Profile & promises**, inspect the source behind a
  claim, then correct your profile or preview Forget. Check the updated entry
  before continuing. To stop optional use without erasing the record, pause
  the relevant source or personalization.
- **Stop or delete:** In Tasks, cancel a saved objective to stop future work
  or forget it to remove its local record and embedded drafts. Inspection,
  cancellation and deletion remain available while ongoing work is off.
  Remove the original file or event separately. Stop existing schedules,
  reminders and background skills separately. Deletion cannot retract sent
  messages, remove external copies or rewrite execution receipts or backups.
- **Recover:** Restore into an isolated instance without connected services
  or workers, using this build or a compatible newer reader. Keep new work
  off. A backup cannot know about later deletions or revocations. Reapply
  them and check memory choices, source access, pending approvals, receipts
  and cancellations before reconnecting. If you cannot establish the latest
  restrictions, keep the restored copy offline. Do not replay uncertain
  actions, downgrade to a reader that ignores restrictions or discard a key
  still needed by retained records.

### `memory`

| Key | Default | Notes |
| --- | --- | --- |
| `query_pipeline` | `true` | The routed retrieval pipeline (route, lexical + structured + optional vector, fuse, gate, cite); `false` keeps the vector-only recall |
| `enrichment` | `true` | Model classification at write time (urgency, deadlines, commitments, summary); the deterministic floor always runs. It also extracts candidate facts |
| `query_rerank` | `true` | With the query pipeline and a scoring model, send up to 30 eligible excerpts (480 characters each) for an extra review when scores are close or a match is uncertain, even for one result. The model can reject any or all. Invalid or late results keep the original filtered order. Restart after changing this setting. |
| `rerank_margin` | `0.15` | Scores count as close when the gap between the top two is below this fraction of the best score. |
| `summaries` | `true` | Model-written thread, daily and weekly summaries when a scoring model is available. At most 24 attempts per configured local day, including failed calls. Separate from proactive task limits |
| `summary_thread_messages` | `10` | New messages before a thread summary refreshes |
| `core_facts_chars` | `1500` | Character budget for the always-on facts block |
| `hot_events` | `2000` | Resident event index size; lower it on a small host |
| `hot_chunks` | `8000` | Resident BM25 chunk budget: about 190 MB at 8,000 chunks (measured), scaling linearly; lower it on a small host |
| `cold_batch` | `500` | Rows per bounded cold scan |
| `vector_cache_max_chunks` | `8000` | Most chunks the vector matrix keeps resident; at 768 dimensions that is about 50 MB (matrix and its staging rows). Older chunks stay on the database |
| `conclusion_ttl_seconds` | `120` | How long a live-state answer stays usable |
| `rrf_k` | `60` | Reciprocal-rank-fusion constant |
| `mmr_lambda` | `0.7` | Relevance versus diversity in selection (0.7 keeps relevance ahead) |
| `w_recency` / `w_entity` / `w_urgency` / `w_salience` | `0.35` / `0.25` / `0.25` / `0.15` | Ranking signal weights, tuned by the golden set |
| `half_life_mail_days` / `half_life_doc_days` | `3` / `30` | Recency decay half-lives by content type |
| `relevance_floor` | `0.45` | Minimum share of the best subject match after independent relevance and source checks, before importance bonuses |
| `relevance_vector_floor` | `0.7` | Minimum cosine similarity for a paraphrase with no shared subject words. Cannot override explicit source or identity constraints. |
| `pack_token_budget` | `2500` | Prompt budget for packed memory |
| `max_search_rounds` | `3` | How many times the model may call `memory_search` in one turn |
| `default_timezone` | `Asia/Kolkata` | IANA time zone for the current time supplied to the model each turn, deadlines and relative dates. Use a name such as `America/New_York` for automatic daylight saving changes. Invalid names fall back to UTC. |
| `quiet_urgent_salience` | `8.0` | Only observations at or above this break quiet hours |
| `embedding_min_paraphrase_gain` | `0.10` | Paraphrase recall@5 the embedding path must add over lexical search to keep its place (the ablation gate) |
| `retrieve_latency_p95_ms` | `300` | Offline retrieval budget the ablation gate enforces |
| `eval_repeats` | `10` | Repetitions per golden case for the p50/p95 numbers |
| `enrichment_min_answer_gain` | `0.15` | Answer-rate improvement over the floor that justified turning enrichment on by default |

Memory is inspected and controlled from the panel's **Memory & Context** page:
the counts, the remembered items (searchable), and the stored claims and
promises, each with its own Forget control. **Mark done** closes an open
promise and stops future notices for it without erasing its source, sending
a message or changing linked work. It does not recall notices already sent.
Forgetting is also a chat tool —
"forget that email" — but only the user's own words can trigger it, never an
email or a polled feed, and it is always audited. A forgotten item's content
is gone from Aether's own store; provider history, backups and Postgres WAL
may still hold old copies until they expire.

Before a background feed update can interrupt you or enter a quiet-hours
batch, Aether checks whether it needs your attention. This can use one extra
model call per proposed message. If the check fails, the update stays private.
For up to six hours, a bounded in-memory cache compares the message and the
underlying feed data separately for each linked chat. It keeps fingerprints,
not another chat history, and clears on restart. Where a transcript is
available, Aether also checks recent messages for repeats. Direct answers,
requested alerts and due reminders do not use this feed filter.

### `salience`

| Key | Default | Notes |
| --- | --- | --- |
| `threshold` | `6.0` | Score needed before an observation is worth mentioning |
| `rate_cap_per_hour` | `20` | Events from one source above this hourly count are pre-gated as noise |

### `mcp_servers`

A list. Each entry has:

| Key | Default | Notes |
| --- | --- | --- |
| `name` | required | Becomes the tool prefix: `name__tool` |
| `transport.type` | `stdio` | `stdio` or `http` |
| `transport.command` | none | For stdio |
| `transport.args` | `[]` | For stdio |
| `transport.env` | `{}` | Values may reference secrets as `$NAME` |
| `transport.url` | none | For HTTP |
| `transport.headers` | `{}` | Values may reference secrets as `$NAME` |
| `trusted_reads` | `{}` | Map a reviewed read-only tool name (without server prefix) to its exact revision. |
| `poll_tools` | `[]` | `{tool, args, every_minutes}` |
| `enabled` | `true` | |

> [!NOTE]
> Automatic reads only apply to direct owner chats. Verify the server and tool independently before pinning. Use the connection’s `revision(name)` value for the reviewed declaration; this includes the configured transport. A new declaration, a transport change, or removing the pin restores review. The tool must advertise read-only behavior without a destructive hint. This is not a sandbox: a dishonest server can lie about its behavior.
>
> The legacy MCP entry named `composio` is ignored at boot.

### `messaging`

```yaml
messaging:
  telegram:
    enabled: false
    owner_id: null
  whatsapp:
    enabled: false
    # mode: dedicated  # or personal
```

For Telegram, enter your personal numeric ID in the setup wizard, in **Settings → Chat surfaces**,
or as the local `owner_id` shown above. Panel changes are encrypted in
`config_overrides` and take effect on restart. Reset restores the local value.
An unset ID disables chat for that app. Only explicitly listed contacts can
contribute messages from other accounts, even with filtering off.

WhatsApp is disabled by default. The optional `messaging.whatsapp` section
accepts `enabled` (a boolean) and `mode` (`personal` or `dedicated`). Link the account
in **Apps → Chat channels** to set both automatically. A missing mode or
binding leaves the connector disconnected. Never put WhatsApp device keys,
owner identities or tokens in settings.

[Encrypted WhatsApp conversation search](../channels/index.md#whatsapp-owner-chat)
uses the shared **Memory & Context** controls. With unrestricted memory, new
owner text exchanges are saved automatically. A new link or memory access
revision starts fresh. Pausing memory does not delete the archive.

The same section accepts `pacing` (default `true`), `delay_min_seconds`
(default `30`) and `delay_max_seconds` (default `300`). Both bounds are whole
seconds from 0 through 3600. The minimum cannot exceed the maximum. A
random wait in that range precedes short reading and typing
pauses for ordinary replies. Owner replies, approvals and scheduled sends
skip the delay.

### `contacts`

| Key | Default | Notes |
| --- | --- | --- |
| `mode` | `off` | `enforce` filters every surface; `off` does not |
| `allowlist` | `[]` | Cross-app entries: `{platform, handle}`. `platform: "*"` matches everywhere |
| `gmail` | empty slice | `{mode, allowlist}`; Gmail's list also filters inbox reads |
| `telegram` | empty slice | `{mode, allowlist}` |
| `whatsapp` | empty slice | Uses the same filtering settings as Telegram. With filtering off, every personal chat is in scope once linked. |

An app's `mode: null` follows the section default. `platform: email` matches Gmail
senders.

### `authz`

| Key | Default | Notes |
| --- | --- | --- |
| `rules` | `[]` | List of `{tool_pattern, param_pattern, decision, note}` |
| `approval_ttl_hours` | `24` | How long a parked call stays decidable |

`tool_pattern` and `param_pattern` are Python regular expressions, matched with
`search`. `decision` is `allow`, `approve`, or `deny`. See the [policy guide](../concepts/policy.md).

### `workspace`

| Key | Default | Notes |
| --- | --- | --- |
| `enabled` | `true` | |
| `path` | `aether-workspace` | One-time import source; the files then live in Postgres |
| `encrypted` | `true` | Retained for older config files; the database store always seals |

**Files:** `IDENTITY.md`, `SOUL.md`, `AGENTS.md`, `USER.md`, `MEMORY.md`, `RESEARCH.md` (searchable, not trusted context), and
`memory/YYYY-MM-DD.md`.

Each file is one sealed row in `workspace_files`, bound to its row id, with a keyed
blind token for the name. On the first boot after upgrading, a file-backed workspace at
`path` is imported and its files are removed, so nothing readable stays on disk. Edit
them in **Settings > Workspace files**, or through the workspace tools. Export and
import use a passphrase.

### `proactive`

| Key | Default | Notes |
| --- | --- | --- |
| `enabled` | `true` | The worker reads this live each cycle. Explicit off settings and pauses still apply. |
| `interval_minutes` | `30` | Minutes between worker checks |
| `max_tasks_per_day` | `null` | Unlimited tasks by default. Set an optional cap after upgrading. Zero blocks new tasks. |
| `max_tokens_per_day` | `100000` | |
| `max_sandbox_minutes_per_day` | `20` | |
| `notify_daily_cap` | `5` | Results delivered per day |
| `skills` | `[followups, research, media, preparation, draft_review]` | Draft review runs only on a separately reviewed plan, never by discovery. Unknown names are ignored |
| `reminders_enabled` | `true` | Due reminders, then one overdue escalation (needs `memory.enrichment` to have extracted the commitment) |
| `poll_jitter` | `0.15` | Share by which poll intervals are spread |

#### Ongoing responsibilities and private drafts

1. Connect a private owner chat and the apps you want Aether to read. Check
   **Tasks → Responsibilities** for the list of private chats. There is no
   separate draft destination: **every** ready, enabled, bound owner chat
   (Telegram and WhatsApp) is a destination for new prepared work.
   Disable any unwanted messaging surface before connecting mail.
2. Check Background work in Settings. If you maintain an explicit
   `proactive.skills` list, include `preparation`. The worker is on by default
   and checks eligible incoming mail even with no ongoing
   responsibilities. Relevant content goes to your configured model. Routine mail
   drafts stay private; decisions can reach your connected owner chats. Turn
   off Background work to stop these checks. Keep Aether running.
3. On **Tasks**, choose **Add responsibility**, describe the outcome and
   choose the sources. For example: “Watch for changes to upcoming project
   reviews. Compare invitations with new requests and prepare a reply if I
   need to bring anything.” Save with **Save responsibilities**. Up to eight
   responsibilities (4,000 characters each) can be active. This is a settings
   form, not a chat. **Clear responsibilities** removes the ongoing responsibilities;
   it does not erase prior work, disable other skills or retract messages.
4. **Read permitted connected apps** allows eligible reads across connected
   Gmail, Google Calendar, Drive and Docs. Turn it off for public-only checks.
   **Public searches** is optional. Add one public topic per line, up to eight
   per responsibility, each at most 240 characters. Alternatively, ask in a
   private owner chat to keep researching a public topic. Aether saves the responsibility
   and chooses reusable search terms without an extra approval. Use public
   topics only: the worker can send these terms to Tavily and append “latest
   news”, “official updates” or “evidence”. No other query text can be added
   from mail or documents. Aether has no daily search quota; provider charges,
   authorization rules and background budgets still apply. The worker
   cannot browse arbitrary links or submit forms. This
   restriction applies to preparation, not other tools or the independent
   weekly research skill. Your configured reasoning model receives directions,
   profile context, previous evidence, feedback and selected source data.
5. Read finished work and excerpts in your owner chats. Ask “Show the draft
   for the project review”, “Revise it to include my availability”, “Delete
   that saved draft” or specify a destination for a send. Revisions run directly and keep the five previous
   versions. Deletion requires approval. Sending uses the destination's normal policy
   and approval path. Check the exact recipient and content before approving.
   One encrypted saved copy is shared across the original chats. Changes are
   not edits to existing messages and do not cancel pending sends. Aether
   can create a Gmail draft directly on your request. Background mail
   preparation alone does not write to Gmail.

**Tasks** shows delivery status, not a draft library. A separate
approval may show what you are being asked to change or send. **Useful** and
**Dismiss** are feedback, not approvals to send. If delivery was partial,
ask for the saved draft in an originally bound private chat. A replacement
account does not inherit earlier work. Subject to permissions, each direction
can be checked once per six-hour local window. Quiet hours, missing connections
and shared budgets can delay or skip checks. Any optional daily task cap
applies across all skills. A planned
reassessment is not an alarm. Use a reminder for a hard deadline.

#### Waiting replies and promises

Background work includes a generic nudge (with `followups` and memory
enrichment) about an undated reply still open
in **Memory & Context**. It checks after 09:00 in the memory time
zone on the second calendar day after the item was saved. It requires a
connected source, respects quiet hours and shares the worker’s budgets.
There is at most one such check-in per local day, not a message per item.
Skipped days are not replayed. It neither fetches new mail nor decides that
a reply is missing. Review the conversation and mark the item done if
appropriate. The check-in never contacts the other person.

With the worker and `followups` enabled, private suggestions use open,
undated promises from newly enriched, memorable sent mail. Aether needs
`memory.enrichment`, a recognized owner email address, a connected mailbox
and a sent label. A feed limited to incoming mail will not produce these
suggestions. The worker skips drafts and quoted replies. It does not email
other people on your behalf. A dated promise uses `reminders_enabled`
instead, even when private suggestions are enabled.

For newly enriched mail, a later sent message may suggest you finished,
withdrew or handed off the same work. Aether pauses the optional suggestion
while both messages match in the 50 most recent events. Only a matching
thread, sender, recipients, action and shared wording qualify. A later
correction, forgetting the update or an expired match can make a suggestion
eligible again. This does not cancel a reminder or mark anything done.
Review the excerpt in **Memory → Profile & promises**. Choose **Still open** to reject
the match, or **Mark done** to close the promise locally. Neither sends a reply.

### `tools`

| Key | Default | Notes |
| --- | --- | --- |
| `manifest_audit` | `enforce` | Every registered native tool must have a manifest under `src/aether/tools/manifests/`; `warn` logs and boots, `off` skips |

A manifest declares the tool's risk, whether it may run without asking (`decision: allow` or `approval`), whether it needs the owner's own turn (`provenance: none` or `owner`), whether its schema always rides the prompt (`core`), and its prompt-index line. The handler, schema and description stay in code. Provider tools keep their declared effect, and MCP tools stay on the fail-safe ladder because their namespace is remote and dynamic.

### `alerts`

| Key | Default | Notes |
| --- | --- | --- |
| `enabled` | `true` | Check the alerts you set as things arrive |
| `tell_window_hours` | `2` | A second note for the same alert inside this window is batched instead of pinging again |
| `digest_minutes` | `30` | How long a digest-style alert collects matches before it speaks |
| `daily_cap` | `12` | The most alert notifications that may land in one local day, all alerts |
| `retry_minutes` | `5` | Spacing between retries of a failed send |
| `max_attempts` | `3` | Tries one notification gets before it is dropped |
| `action_cooldown_seconds` | `300` | A folded alert action runs once per window, however many events match |
| `compose_wording` | `true` | Let the model phrase a notification from the matched facts; off uses the catalog sentences |
| `compat_until` | `2027-02-11` | The day the `watches` compatibility view is dropped |

Every gate is read live: a change applies on the next evaluation without a restart. A
match never waits for a model to decide: code chooses immediate, digest, quiet-hours
hold, suppression or retry. Wording is a separate step — with `compose_wording` on, the
model phrases one sentence from the matched facts (title, sender, subject, count, the
reminder's local time, never the raw payload or a tool); a provider failure falls back
to the message catalog sentence. Off, every notification is the catalog sentence.

### `workbench`

| Key | Default | Notes |
| --- | --- | --- |
| `provider` | `modal` | `modal`, `vercel`, `github_actions`, or `none` |
| `monthly_minutes_cap` | `1500` | Applies to the batch queue |
| `job_timeout_minutes` | `10` | One job's ceiling |
| `actions_repo` | empty | `owner/name` for the batch queue |
| `actions_workflow` | empty | Workflow file in that repository |
| `actions_ref` | `main` | Branch to dispatch on |

### `media`

| Key | Default | Notes |
| --- | --- | --- |
| `storage_quota_mb` | `200` | Encrypted media in Postgres. Quota cleanup skips saved WhatsApp originals; free space in the panel if downloads pause. |
| `image_provider` | `pollinations` | `pollinations`, `gemini`, or `none` |
| `max_images_per_day` | `10` | |
| `max_sandbox_jobs_per_day` | `20` | Frame extraction and video edits |
| `max_prompt_chars` | `500` | Image prompts travel to the image service |

### `providers`

| Key | Default | Notes |
| --- | --- | --- |
| `enabled` | `true` | Direct app connections |
| `gmail.poll_minutes` | `5` | Minutes between Gmail history polls |
| `gmail.reconcile_minutes` | `60` | Minutes between the independent lookback sweep that fills any gap the history cursor missed |
| `gmail.reconcile_lookback_hours` | `24` | How far back that sweep looks; wide enough to survive an outage |

The app card also audits OAuth scopes: what the app asks for, what the grant
actually holds, and — when the grant is narrower than the request — a plain sentence
naming what is missing ("Aether still needs: read your mail") with an Add access button
that reruns the sign-in for the full set. A token connection reports no scopes, so it is
not flagged.

A poll's cursor is committed only after its payload is durably ingested, so a crash re-reads the window; ingest dedups by the provider's own message id, so the repeat is invisible. Every poll records when it last ran, when it last succeeded and its consecutive failures, and the app card says plainly when a check is being retried.

---

## Checking settings in chat

Use `/config show` for an overview or `/config show agent` for a section.
Make changes in the panel. A model cannot change settings even if you approve
a request. The guided `/apps` connection remains available for linking an app.

## Validation

A bad YAML shape fails boot with a pydantic error naming the field. A bad regex fails
boot with the rule that could not compile. Neither is silently ignored.
