---
title: "Configuration reference"
summary: "Serving bootstrap variables and private settings edited in the paired panel."
read_when:
  - You are looking up a config key or an environment variable
  - You are setting a value from chat with /config
  - You are rotating an encryption key
---

# Configuration reference

The service manager sets infrastructure values for startup. The owner uses the
paired panel to manage private overrides and credentials. Resetting a setting
restores its packaged default.

- [Serving bootstrap](#serving-bootstrap)
- [Setting values from chat](#setting-values-from-chat)
- [Validation](#validation)

## Serving bootstrap

Set `DATABASE_URL` and `AETHER_VAULT_REQUEST_SIGNING_KEY` in the service manager.
Optional settings include the port, pending request wait, ingress quota and the
scoped Telegram, Discord and FCM infrastructure credentials listed in
[.env.example](../../.env.example).

The app starts from packaged defaults. Private overrides and credentials are
sealed in Postgres and opened under an authorized lease. Use the paired panel
to configure them. The examples below show configuration shapes for reference.

### Shared Android wake relay

The Aether maintainer can deploy [the wake relay](../../scripts/wake-relay.gs)
as a Google Apps Script web app. In Project Settings, set the
`FCM_SERVICE_ACCOUNT` script property to the Firebase sender JSON for the
project used by the Android APK. Deploy the web app to run as the owner with
access set to **Anyone**. Keep the credential in Script Properties.

Set the released server's `DEFAULT_WAKE_RELAY_URL` to the web app's HTTPS
`/exec` URL. Then owners can pair the APK with a Render deployment and use
background wakes without setting up Firebase. To test an unpublished relay
with one server, set `AETHER_VAULT_WAKE_RELAY_URL` to its `/exec` URL in that
service's environment. An empty value disables the built-in relay.

The relay receives the paired phone's Firebase registration token or its
legacy wake topic and can send only a fixed, short-lived Firebase data
message. Keep registration tokens private. Update the existing Apps Script
deployment to the current relay script before releasing the Android update.
Browser page reads use quiet, priority wakes by default when Android
notifications are allowed.
Android's **Phone vault requests** notification channel controls these alerts.
The notification contains no page or vault data.
The app still verifies every vault request with the paired server. After a
force stop the owner must open the app once to resume delivery.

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
| `model` | empty | A bare id, or `provider/model` to override the provider. Nothing is named for you: choose one under Settings > Model from the models your keys reach. |
| `image_model` | empty | Empty = off, `default` = main model, or a named model |
| `audio_model` | empty | Same as `image_model` |
| `video_model` | empty | Same as `image_model` |
| `salience_model` | empty | `off` disables the first pass, `default` uses the main model |
| `embedding_model` | `off` | A Gemini model turns memory search on; `off` leaves it off. On requires `GEMINI_API_KEY`. |
| `max_tokens` | `16000` | Reply ceiling. Do not lower it to save time. |

### `agent`

| Key | Default | Notes |
| --- | --- | --- |
| `tick_seconds` | `30` | How often the loop checks its queue and due polls |
| `max_tool_iterations` | `12` | Tool rounds per turn |
| `daily_surface_cap` | `20` | Maximum of today's events included in the prompt context |
| `turn_timeout_seconds` | `600` | One reply's hard ceiling |
| `max_searches_per_day` | `25` | Shared by chat and background work |
| `quiet_hours` | empty | `"23:00-08:00"`, local time, wraps midnight |

### `memory`

| Key | Default | Notes |
| --- | --- | --- |
| `query_pipeline` | `true` | The routed retrieval pipeline (route, lexical + structured + optional vector, fuse, gate, cite); `false` keeps the vector-only recall |
| `enrichment` | `true` | Model classification at write time (urgency, deadlines, commitments, summary); the deterministic floor always runs. It also extracts candidate facts |
| `summaries` | `false` | Opt-in model-written thread, daily and weekly summaries |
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
| `relevance_floor` | `0.45` | Gate: a hit must reach this share of the pool's best fused score |
| `pack_token_budget` | `2500` | Prompt budget for packed memory |
| `max_search_rounds` | `3` | How many times the model may call `memory_search` in one turn |
| `default_timezone` | `Asia/Kolkata` | Deadline rendering and time normalization |
| `quiet_urgent_salience` | `8.0` | Only observations at or above this break quiet hours |
| `embedding_min_paraphrase_gain` | `0.10` | Paraphrase recall@5 the embedding path must add over lexical search to keep its place (the ablation gate) |
| `retrieve_latency_p95_ms` | `300` | Offline retrieval budget the ablation gate enforces |
| `eval_repeats` | `10` | Repetitions per golden case for the p50/p95 numbers |
| `enrichment_min_answer_gain` | `0.15` | Answer-rate improvement over the floor that justified turning enrichment on by default |

Memory is inspected and controlled from the panel's **Memory & Context** page:
the counts, the remembered items (searchable), and the stored claims and
promises, each with its own Forget control. Forgetting is also a chat tool —
"forget that email" — but only the user's own words can trigger it, never an
email or a polled feed, and it is always audited. A forgotten item's content
is gone from Aether's own store; provider history, backups and Postgres WAL
may still hold old copies until they expire.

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
| `poll_tools` | `[]` | `{tool, args, every_minutes}` |
| `enabled` | `true` | |

> [!NOTE]
> The legacy MCP entry named `composio` is ignored at boot.

### `messaging`

```yaml
messaging:
  telegram:
    enabled: false
  discord:
    enabled: false
```

### `contacts`

| Key | Default | Notes |
| --- | --- | --- |
| `mode` | `off` | `enforce` filters every surface; `off` does not |
| `allowlist` | `[]` | Cross-app entries: `{platform, handle}`. `platform: "*"` matches everywhere |
| `gmail` | empty slice | `{mode, allowlist}`; Gmail's list also filters inbox reads |
| `telegram` | empty slice | `{mode, allowlist}` |
| `discord` | empty slice | `{mode, allowlist}` |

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

**Files:** `IDENTITY.md`, `SOUL.md`, `AGENTS.md`, `USER.md`, `MEMORY.md`, and
`memory/YYYY-MM-DD.md`.

Each file is one sealed row in `workspace_files`, bound to its row id, with a keyed
blind token for the name. On the first boot after upgrading, a file-backed workspace at
`path` is imported and its files are removed, so nothing readable stays on disk. Edit
them in **Settings > Workspace files**, or through the workspace tools. Export and
import use a passphrase.

### `proactive`

| Key | Default | Notes |
| --- | --- | --- |
| `enabled` | `false` | The worker reads this live each cycle |
| `interval_minutes` | `30` | |
| `max_tasks_per_day` | `3` | |
| `max_tokens_per_day` | `100000` | |
| `max_sandbox_minutes_per_day` | `20` | |
| `notify_daily_cap` | `5` | Results delivered per day |
| `skills` | `[followups, research, media]` | Unknown names are ignored |
| `reminders_enabled` | `true` | Due reminders, then one overdue escalation (needs `memory.enrichment` to have extracted the commitment) |
| `poll_jitter` | `0.15` | Share by which poll intervals are spread |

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
| `actions_ref` | Built-in repository reference | Set this to the reference that contains the workflow |

### `media`

| Key | Default | Notes |
| --- | --- | --- |
| `storage_quota_mb` | `200` | Encrypted media in Postgres |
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

## Setting values from chat

```text
/config show
/config show agent
/config set agent.tick_seconds 10
/config add contacts.allowlist telegram @friend
/config add authz.rules gmail__send_email approve "sends leave Aether"
/config remove authz.rules gmail__send_email
/config reset agent.tick_seconds
```

One-line writes are deterministic; no model is called. Bare `/config` starts a guided
walk.

| Section | What happens |
| --- | --- |
| `agent.*`, `salience.*`, `proactive.*`, `workbench.*`, `providers.*` | Applies immediately |
| `llm.*` | Restarts the process to load the new provider |
| `contacts`, `authz`, `messaging`, `mcp_servers` | Parks for a one-tap approval |

## Validation

Invalid bootstrap values stop startup. The panel validates changes to private
settings before saving them. Authorization rule patterns must be valid regular expressions.
