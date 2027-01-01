---
title: "Troubleshooting"
summary: "Boot failures, panel errors, channel problems, approval surprises, and how to reset."
read_when:
  - Aether will not start
  - A surface is not sending
  - Something was approved but did not run
---

# Troubleshooting

Start with the startup log and `/status`. Both are plain language and neither costs a
model call.

If you are setting up for the first time, run `scripts/install.sh` (or
`scripts\install.ps1`). The wizard collects the database URL, generates the keys and
writes sealed copies to `~/.aether-setup`; see
[the setup wizard](../start/setup-wizard.md). The fixes below are for an existing install.

## Connecting an app opens the wrong Render address

Render may add a suffix to your service name. Compare the hostname in the
redirect URI shown in Apps with the public URL in your Render dashboard.
Aether uses Render's assigned hostname automatically unless you set a custom domain.

On older deployments, set `AETHER_PUBLIC_URL` in Render to the full public URL
including `https://` and no callback path. Save and deploy the change.
Reopen Apps, replace the old redirect URI in the provider's OAuth client with
the exact URI shown, then start a new connection from Aether.

## Boot stops immediately

### `DATABASE_URL is not set`

Aether persists everything to Postgres; there is no in-memory or SQLite mode. Create a
database and put its URL in `.env`:

```dotenv
DATABASE_URL=postgresql://user:pass@host/dbname?sslmode=require
```

For a local database:

```bash
createdb aether
DATABASE_URL=postgresql://localhost/aether
```

### `AETHER_ENCRYPTION_KEY is not set`

Generate one:

```bash
python -c "from aether.memory.crypto import generate_key_b64; print(generate_key_b64())"
```

Put the output in `.env`. For a throwaway dev instance only, you can set
`AETHER_DEV_EPHEMERAL_KEY=1`; the key changes every boot, so encrypted data from the
previous boot is unreadable.

### `AETHER_ENCRYPTION_KEY is invalid`

The value is not valid base64 for 32 bytes. Generate a fresh one. Do not try to repair a
damaged key if it protects data you need; a fresh key cannot read the old rows.

### `bad authz rule`

A `tool_pattern` or `param_pattern` is not a valid Python regular expression. The error
names the rule. Check the rule in `config.yaml`. The panel can show authorization rules but cannot edit them.

### `provider token keyring`

`AETHER_TOKEN_ENCRYPTION_KEY` is malformed, or the previous-key pair is inconsistent.
Both keys must be base64 for 32 bytes. Unset the keyring to boot without direct provider
connections.

### `address already in use`

Another process owns port 8000. Stop it, or start Aether on another port:

```bash
PORT=8010 aether
```

## The panel shows 503 "panel not built"

The server is running, but the Vite build is missing:

```bash
cd webapp
npm ci
npm run build
cd ..
```

The output goes to `src/aether/web/`, which is gitignored. Restart is not required for
the files themselves, but the server only mounts the panel when `index.html` exists at
startup, so restart `aether` after the first build.

On a non-editable install (`pip install .`, including Render), the built panel has to be
inside the wheel. `src/aether/web/` is gitignored and Hatchling respects `.gitignore`, so
`pyproject.toml` lists it under `[tool.hatch.build.targets.wheel] artifacts`. Without that
entry the server boots and `/` still returns 503 even though the source tree contains the
files.

## The panel loads but every page is empty or 401

The browser has no token, or the wrong one.

1. Open **Settings > Access**.
2. Paste the value of `AETHER_TOKEN`.
3. Save.

The token is stored in this browser's local storage. Clearing site data removes it.

## Chat replies say the model is unavailable

The process booted, but no LLM provider was built. Check:

- `llm.provider` in `config.yaml` matches the key you set.
- The key is in `.env`, or pasted under **Settings > Credentials**.
- The model id is one that provider serves.
- For Ollama, the server is running at `OLLAMA_BASE_URL`.

A pasted provider key triggers a restart, because the LLM layer reads provider keys when
it is built. Wait a few seconds after pasting, then send `/status` to confirm the model
is live.

The log line at boot names the provider failure. The panel, audit, approvals, and
settings keep working while the model is down.

A provider that is up but briefly failing is handled without losing the ask. A rate
limit, an overloaded service, or a network blip gets one plain sentence in chat naming
the cause and when the retry comes. The same turn then resumes from where it stopped,
so a tool that already ran is not run twice. After several failed attempts Aether stops
retrying and says so. A rejected or missing key is not retried: the reply names the fix
in **Settings > Model providers**.

## `/status` shows "nothing set" for a medium

An empty media slot means that medium is off. In **Settings > Model providers**, set
the image model to `default` to use the main model, or select a vision-capable model.

`llm.*` changes restart Aether in place, so wait a few seconds.

## Memory search is unavailable

Semantic recall needs `GEMINI_API_KEY` and a Gemini embedding model. `off` is the
default. If memory search is on without the key, Aether refuses to start and says so. A
value pointing at another provider is refused with a warning rather than guessed.

Without embeddings, recent events and keyword search still work. Only meaning-based
recall is off.

## Telegram does not send anything

- The bot token is set in `.env` and `messaging.telegram.enabled` is `true`.
- Set `messaging.telegram.owner_id` to your numeric user ID, restart and send the bot a private message from that account.
- Run one instance per bot. On Render, Aether uses the HTTPS address in
  `RENDER_EXTERNAL_URL` on `onrender.com` to register `/telegram/updates`.
  Keep this path reachable by Telegram. A sleeping service may take time to
  respond to the first message or tap. Other installations use polling.

New buttons stay linked to the original bot, owner and message across restarts.
Reading the full text leaves the buttons in place. For old cards from before
the upgrade, check pending approvals in the panel. Check the decision there
before retrying a tap that appeared to time out.

## An action is unavailable or Aether asks for more details

With a Tavily key connected, Aether can search automatically for research
and questions that need current public facts. You don't need to say “search
the web” or supply keywords. Queries go to Tavily. Provider fees and quotas still
apply, but Aether has no daily search limit. Ask Aether to use only saved
notes if you don't want an external lookup.

If a search still asks for approval, check the first matching authorization
rule, including broad rules that apply to multiple tools. Search itself needs
no approval by default. A direct owner request can establish an ongoing
responsibility without another approval. Enable Background work for later checks.

Aether can read public HTTP and HTTPS pages automatically, including links
it finds itself. Reading a page uses no Tavily key or search allowance.
Private addresses and redirects to a different destination are blocked.
Your approval and deny rules apply to both searches and page reads.

Aether refreshes action availability for each new message. After connecting
a service, ask again in the same chat. A configured key can still be rejected
by the service when a request runs.

The chat model can ask for missing details directly. If you are unsure whether
an action ran, check the decision record before repeating it.

## An MCP server did not connect

A broken MCP server must never take Aether down, so it logs and the rest boots.

- For stdio, the command exists and is on `PATH`.
- For HTTP, the URL is reachable from the server, not just your laptop.
- Headers reference secrets as `$NAME`, and the secret exists in `.env` or the encrypted
  store.
- The server answers a tool listing. Some servers need a first-run login.

`/apps` shows what is connected. The Apps page shows the same.

## Every action is asking for approval

That is the fail-safe working. Check the Audit page: the `rules_matched` field names the
rule or built-in that parked the call.

- `default:fail-safe` means the tool name matched no rule and no verb. Add a user rule
  for the exact name if you trust it.
- `builtin:risky` means the name contains a verb such as `send`, `create`, or `delete`.
- `builtin:provider-write` means the provider declared the tool as a write.

Rules are evaluated first, so a user rule can loosen the built-ins for the tools you
trust. See [the policy guide](../concepts/policy.md).

## Something was approved but never ran

- The approval may have expired. Its row is marked `expired` and audited.
- The tool may have been removed since the request was parked, for example after
  disconnecting an app. The panel says it could not run and the row is marked failed.
- For a background task, the skill revalidates live state before firing. If the source
  event moved on, the draft is dropped and the task is marked stale.

## The background worker stopped on its own

The anomaly monitor pauses it after three refused runs from one skill, or three discards
in a row. This is deliberate and it survives restarts. Start it again:

```text
/resume
```

The pause reason is in the audit log and in the notification Aether sent.

## `/verify` reports a broken chain

A failed chain means stored audit rows no longer match their own hashes. Possible causes
include a restored partial backup or manual database edits. Aether reports the first
broken sequence number and does not rewrite history. Treat the decision record from that
point on as unreliable.

## Tests skip

- Integration tests skip unless `AETHER_TEST_DATABASE_URL` is set. They truncate every
  table they touch, so never point them at a real database.
- E2E tests skip unless `AETHER_TEST_E2E=1` is set and Chromium is installed:

  ```bash
  playwright install chromium
  AETHER_TEST_E2E=1 python -m pytest tests/e2e -q
  ```

## Resetting

Review overrides with `/config show`, then reset individual settings in the panel.
Aether does not have a single "factory reset" because
that would also discard policy and allowlist decisions you made deliberately.

To start over completely, use a fresh database and a fresh encryption key. The old
database remains readable only with the old key; delete it yourself when you are sure.

## Embedding errors mention `models/none`

`llm.embedding_model` treats `none` as a literal model id. The off sentinels are
`off`, `default`, and `base`. Use `off` (or leave it empty) to disable semantic
memory, or a model such as `gemini-embedding-001` to enable it. `none` is sent to
Gemini as a model named `none` and returns 404.

## WhatsApp is unavailable

Check the latest build if the panel reports a missing bridge. No token or
environment variable is needed. A missing or incompatible bridge affects
WhatsApp only. Rebuild using the [deployment instructions](../../DEPLOYMENT.md#whatsapp-bridge)
on the target system and restart Aether. Check **Apps & Permissions**
separately from the service health check.

If messages stop reaching Aether, check that the service is awake. Open
**Apps → Chat channels → WhatsApp → Configure**. Wait for **On** before sending
a new request. Aether retries if WhatsApp does not start live delivery within
about a minute. If a previous instance stopped abruptly, its connection can
stay reserved for up to three minutes (twenty for an older build). Don't
disconnect just to clear this wait.

Aether reconnects automatically after a dropped connection. During reconnection,
the bridge can hold up to 64 new live messages while it checks chat access.
Commands delivered as offline history never run. Once connected, send a new
`/a /status` in **Message yourself** from your phone or a linked device on a
personal account. If Aether still asks for your main phone, rebuild the bridge
and restart Aether. For a dedicated account, send `/status` from the verified
owner. Check the panel before repeating a request that could send a message
or change data.

If access must end, disconnect in **Apps → Chat channels**. If logout cannot be
confirmed, remove the device in WhatsApp under **Linked devices**. Queued
messages are canceled. Check any unconfirmed sends in the conversation.
Keep the encrypted database and key during rollback. Check schema compatibility
before installing an older version. Do not drop tables to force startup.
