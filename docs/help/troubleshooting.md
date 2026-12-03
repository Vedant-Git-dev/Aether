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

If you are setting up for the first time, run `scripts/setup.sh` (or
`scripts\setup.bat`). The wizard collects the database URL, generates the keys and
writes sealed copies to `~/.aether-setup`; see
[the setup wizard](../start/setup-wizard.md). The fixes below are for an existing install.

## Boot stops immediately

### `DATABASE_URL is not set`

Aether persists everything to Postgres; there is no in-memory or SQLite mode. Create a
database and set its URL through the service manager:

```dotenv
DATABASE_URL=postgresql://user:pass@host/dbname?sslmode=require
```

For a local database:

```bash
createdb aether
DATABASE_URL=postgresql://localhost/aether
```

### Startup reports legacy serving inputs

Check the environment names and files reported at startup. Keep old configs and
keys with the isolated source during migration. Start the candidate in a clean
directory using only the bootstrap inputs. [Migration and rollback](../../DEPLOYMENT.md#upgrade-and-rollback)

### `bad authz rule`

A `tool_pattern` or `param_pattern` is not a valid Python regular expression. The error
names the rule. Fix it in the paired panel, or reset the override:

```text
/config reset authz.rules
```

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

Start sign-in again and approve the displayed code on the paired phone. If
the phone has explicitly locked the vault, enable it on the phone before
signing in again.

## Chat replies say the model is unavailable

The process booted, but no LLM provider was built. Check:

- The model provider matches the credential in the paired panel.
- The credential is saved under **Settings > Credentials**.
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

An empty media slot means that medium is off. Set it to `default` to use the main model,
or to a named vision-capable model:

```text
/config set llm.image_model default
```

`llm.*` changes restart Aether in place, so wait a few seconds.

## Memory search is unavailable

Semantic recall needs `GEMINI_API_KEY` and a Gemini embedding model. `off` is the
default. If memory search is on without the key, Aether refuses to start and says so. A
value pointing at another provider is refused with a warning rather than guessed.

Without embeddings, recent events and keyword search still work. Only meaning-based
recall is off.

## A protected panel page takes too long to load

Keep Aether open on the unlocked, connected Android phone and retry the page.
For browser access while Aether is in the background, enable **Keep a vault
connection open in the background when Android allows it** in **Phone vault**,
or configure Firebase wake delivery.
Update the server and Android app together.

On Render Free, the first request after 15 idle minutes can take about a minute
while the service starts. Once it is ready, protected pages still need a grant
from the paired phone. [Render Free service behavior](https://render.com/docs/free)

For a hosted deployment, the browser's Network panel shows **admission**,
**grant**, and **read** under Server Timing for successful protected reads.
Admission includes the session check, grant measures the wait for the phone,
and read covers protected processing and database access. Render logs record
the same durations and whether a grant arrived, including on a timeout.

## Telegram does not send anything

- The bot token and explicit owner allowlist are set in the service manager.
- You have sent the bot at least one direct message since the process started. The
  connector learns its reply chat from the first inbound message.
- No other process is polling the same bot token. Telegram allows one `getUpdates`
  consumer; a second instance logs the conflict.

Approvals are still visible in the web panel while Telegram is unavailable.

## Discord ignores messages

- The bot token is set and `messaging.discord.enabled` is `true`.
- **Message Content** is enabled under the application's privileged intents.
- You are sending a direct message, not a guild channel message.
- You have sent the bot at least one DM since startup.

## An MCP server did not connect

A broken MCP server must never take Aether down, so it logs and the rest boots.

- For stdio, the command exists and is on `PATH`.
- For HTTP, the URL is reachable from the server, not just your laptop.
- Headers reference secrets as `$NAME`, and the secret exists in the encrypted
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

Reset one setting to its YAML or default value:

```text
/config reset agent.tick_seconds
```

Reset everything changed from chat or the panel: review overrides with `/config show`,
then reset them one path at a time. Aether does not have a single "factory reset" because
that would also discard policy and allowlist decisions you made deliberately.

To start a new installation, use a fresh database and enroll the phone. Preserve
the original with its backup and recovery material until its retention window ends.

## Embedding errors mention `models/none`

`llm.embedding_model` treats `none` as a literal model id. The off sentinels are
`off`, `default`, and `base`. Use `off` (or leave it empty) to disable semantic
memory, or a model such as `gemini-embedding-001` to enable it. `none` is sent to
Gemini as a model named `none` and returns 404.
