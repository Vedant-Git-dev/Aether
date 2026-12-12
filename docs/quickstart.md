# Quick start

| Goal | What you need |
| --- | --- |
| [Try the panel](#try-the-panel) with sample data | Git, Python 3.12+, Node.js 22.12+ and npm |
| [Run the setup wizard](#guided-install) | For local use, add Postgres and a model provider or Ollama |
| [Install manually](#manual-setup) | A local checkout and your own configuration |
| [Deploy to Render](../DEPLOYMENT.md) | A Render account and a hosted Postgres database |

These instructions follow the development branch. For a [tagged release](https://github.com/Vedant-Git-dev/Aether/releases),
use the instructions in that version of the repository.

## Try the panel

Explore a scheduled follow-up, review a draft, and inspect an audit record without
connecting any accounts. The demo uses the real panel and in-memory sample data.
It cannot send mail or call a model. Restarting the demo resets the sample records.

**Linux and macOS**

```bash
git clone --branch dev https://github.com/Vedant-Git-dev/Aether.git
cd Aether
bash scripts/install.sh --dev
.venv/bin/python tests/e2e/dev_server.py
```

**Windows PowerShell**

```powershell
git clone --branch dev https://github.com/Vedant-Git-dev/Aether.git
cd Aether
.\scripts\install.ps1 --dev
.\.venv\Scripts\python.exe tests\e2e\dev_server.py
```

The developer installer builds the panel and downloads Chromium if needed.

1. Open [the demo](http://127.0.0.1:8731) and save the sample token `secret` under **Settings > Access**.
2. Open [Tasks](http://127.0.0.1:8731/#/tasks) and find the draft reply to Sam. Select **Revise** to see how feedback works.
3. Open [Audit Log](http://127.0.0.1:8731/#/audit) to compare an allowed read with a message held for approval.
4. Press `Ctrl+C` in the terminal to stop the server.

## Guided install

Have a Postgres connection string ready. You can use an empty [local or Neon database](#2-create-the-database).
Choose a model provider and have its API key handy, or start Ollama locally.

If you tried the demo, stay in the same checkout, activate its existing virtual
environment and run just the installer without `--dev`. For a fresh checkout, run
the full block for your platform.

**Linux and macOS**

```bash
git clone --branch dev https://github.com/Vedant-Git-dev/Aether.git
cd Aether
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
bash scripts/install.sh
```

**Windows PowerShell**

```powershell
git clone --branch dev https://github.com/Vedant-Git-dev/Aether.git
cd Aether
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
.\scripts\install.ps1
```

1. Choose local setup or **Deploy to Render**. Use the arrow keys to navigate, Space to select options, and Enter to confirm.
2. Configure your database and model. Select Telegram or Discord to send messages and review approval requests. See [Channels](channels/index.md) for bot setup.
3. Save the generated panel token. Back up the setup directory securely. Losing the encryption key makes encrypted records unrecoverable.

### Start and verify

Keep the virtual environment active. With the default setup directory, use the
commands below to load the saved values literally, including special characters
in database URLs and passwords.

**Linux and macOS**

```bash
while IFS= read -r entry; do export "$entry"; done < "$HOME/.aether-setup/secrets.env"
AETHER_CONFIG="$HOME/.aether-setup/config.generated.yaml" aether
```

**Windows PowerShell**

```powershell
Get-Content "$HOME\.aether-setup\secrets.env" | ForEach-Object {
    $key, $value = $_ -split '=', 2
    [Environment]::SetEnvironmentVariable($key, $value, 'Process')
}
$env:AETHER_CONFIG = "$HOME\.aether-setup\config.generated.yaml"
aether
```

For Render, wait for the installer to verify the deployment. Open the service URL
or [the local panel](http://localhost:8000). Enter the generated token under
**Settings > Access**. Open **Live Activity** to check that the panel connects.

Send `/status` in your connected Telegram or Discord chat to check the agent.
Then [connect your first app](#first-connectors). For saved answers, generated
files, and release updates, see the [wizard guide](start/setup-wizard.md).

## Manual setup

The following commands use a Linux or macOS shell.

### 1. Clone and install

```bash
git clone --branch dev https://github.com/Vedant-Git-dev/Aether.git
cd Aether
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

Expected: pip finishes with `Successfully installed aether-agent-<version> ...`.

### 2. Create the database

Aether runs its own forward-only migrations at boot, so you only need an empty database.

**Local Postgres**

```bash
createdb aether
```

**Free Neon**

1. Create a project at [neon.tech](https://neon.tech).
2. Copy the connection string. Keep `sslmode=require`.

The URL looks like this:

```text
postgresql://user:password@host/dbname?sslmode=require
```

Aether needs permission to create tables in the `public` schema. It does not need
superuser.

### 3. Generate the encryption key

```bash
python -c "from aether.memory.crypto import generate_key_b64; print(generate_key_b64())"
```

Expected: one base64 line, 44 characters including padding.

> [!WARNING]
> Save this key outside the repository. Every stored message, memory, approval, and
> provider token is encrypted with it. If you lose it, the data is unrecoverable. If you
> leak it alongside a database backup, the encryption no longer helps.

### 4. Write `.env`

```bash
cp .env.example .env
```

The minimum to boot:

```dotenv
DATABASE_URL=postgresql://user:pass@host/dbname?sslmode=require
AETHER_ENCRYPTION_KEY=<the base64 line from step 3>
AETHER_TOKEN=<a long random string>
```

Add one model provider:

```dotenv
ANTHROPIC_API_KEY=sk-ant-...
# or
OPENAI_API_KEY=sk-...
# or
GEMINI_API_KEY=...
# or
NVIDIA_API_KEY=...
# or
GROQ_API_KEY=...
```

> [!IMPORTANT]
> `AETHER_TOKEN` is a shared secret, not a user account. Anyone with it can read and
> change this instance. Use a long random value and do not put it in a URL.

Optional, only if you connect direct apps:

```dotenv
AETHER_TOKEN_ENCRYPTION_KEY=<another base64 32-byte key>
AETHER_TOKEN_ENCRYPTION_KEY_ID=2026-10
```

Without that keyring, Gmail, Calendar, Drive, Docs, GitHub, and LinkedIn connections
stay disabled. The rest of Aether works.

### 5. Write `config.yaml`

```bash
cp config.example.yaml config.yaml
```

The example selects Anthropic and `claude-opus-5`. Change the provider and model if
needed:

```yaml
llm:
  provider: openai
  model: openai/gpt-5.1
```

A bare model id uses `llm.provider`. A value with a slash routes to that provider
directly. The Settings panel's dropdown lists the models each configured key can reach.

### 6. Build the panel

```bash
cd webapp
npm ci
npm run build
cd ..
```

Expected:

```text
vite v8.x building client environment for production...
../src/aether/web/index.html
../src/aether/web/index-*.css
../src/aether/web/index-*.js
built in ...
```

The build output goes to `src/aether/web/`, which is gitignored. Without it, the API
still runs, but `/` returns a plain 503 with the build command.

### 7. Start Aether

```bash
aether
```

Leave the server running. On first boot Aether applies database migrations
and initializes its encrypted workspace. Run the health check in another terminal.

### 8. Check health

```bash
curl http://localhost:8000/healthz
```

Expected:

```json
{"ok":true}
```

`/health` answers the same. Neither endpoint requires the token.

### 9. Open the panel

Open `http://localhost:8000`.

Under **Settings > Access**, paste `AETHER_TOKEN`. The token stays in this browser's
local storage and is sent as the `x-aether-token` header.

### 10. Send the first message

Connect [Telegram or Discord](channels/index.md) and send this in chat.

```text
/status
```

Expected shape:

```text
Right now:
- main model: claude-opus-5
- reading images: nothing set
- listening to audio: nothing set
- watching video: nothing set
- nothing changed from config.yaml
- no approvals waiting
- nothing queued
```

`/status` is deterministic. It does not call a model, spend tokens, or write memory. If
it replies, the loop is running.

Then ask a normal question:

```text
What can you see right now?
```

A reply means the model key works. A plain reply saying the model is unavailable means
the key is missing, wrong, or rejected by the provider. The panel, audit, and settings
still work in that state.

---

## First connectors

Direct apps connect from the **Apps & Permissions** page or the chat walk:

```text
/apps
/apps add gmail
```

The walk gives you the link or the exact values to paste. A pasted value is consumed
before the model sees it and stored encrypted. It is never echoed back.

MCP servers can be added the same way, or declared in `config.yaml`:

```yaml
mcp_servers:
  - name: weather
    transport:
      type: stdio
      command: npx
      args: ["-y", "mcp-weather"]
```

## Optional services

| Capability | Needs |
| --- | --- |
| Web search | `TAVILY_API_KEY`. Without it, `web_search` refuses; `web_fetch` still works. |
| Voice-note transcription | `GROQ_API_KEY`. Without it, voice notes are kept but not transcribed unless an audio model is set. The same key can also serve Groq as a model provider. |
| Background jobs | A key pair for Modal, Vercel, or a GitHub Actions batch queue. |
| Semantic memory | `GEMINI_API_KEY` and `llm.embedding_model`. |
| Image generation | Nothing for Pollinations; `GEMINI_API_KEY` for the Gemini rung. |
| Screen capture | The companion CLI, Wayland, and `grim`. |

## Stopping and restarting

Press `Ctrl+C` to stop a local process. Reactivate the virtual environment in a new shell and repeat the startup commands for your installation. Rows persist, the
scheduler re-arms, a background task that was running is reset to pending, and pending
approvals keep their expiry clock.

> [!NOTE]
> If you change `llm.*` from chat or the panel, Aether restarts itself in place to load
> the new provider. The process does not leave the container.

## Where to go next

- [Configuration](reference/configuration.md): every field and environment variable.
- [Policy](concepts/policy.md): rules and the built-in ladder.
- [Channels](channels/index.md): Telegram, Discord, and screen capture.
- [Models](models/index.md): model slots and provider routing.
- [Troubleshooting](help/troubleshooting.md): when boot fails.
