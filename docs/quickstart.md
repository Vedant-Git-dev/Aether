# Quick start

| Goal | What you need |
| --- | --- |
| [Install the latest release](../README.md#installupdate) | Git, Python 3.12+, Node.js 22.12+ with npm, Postgres, and a model provider or Ollama |
| [Run the wizard from source](#guided-install) | The same prerequisites and a checkout of `main` |
| [Install manually](#manual-setup) | A local checkout and your own configuration |
| [Deploy to Render](../DEPLOYMENT.md) | A Render account and a hosted Postgres database |

For a local release installation, run the [command for your platform](../README.md#installupdate),
complete the wizard, then open a new terminal and run `aether`.
See [release setup and updates](start/setup-wizard.md#install-or-update-a-release) for details.

Standard builds include the [WhatsApp bridge](../DEPLOYMENT.md#whatsapp-bridge)
and may download Go and its dependencies. Scan the WhatsApp QR code in the terminal after an interactive Render deployment. To link later or locally, select
**Connect** on the [WhatsApp card](channels/index.md#whatsapp-owner-chat)
in **Apps → Chat channels**.

## Guided install

Have a Postgres connection string ready. You can use an empty [local or Neon database](#2-create-the-database).
Choose a model provider and have its API key handy, or start Ollama locally.

To run the wizard from source, use the commands for your platform.

**Linux and macOS**

```bash
git clone https://github.com/Vedant-Git-dev/Aether.git
cd Aether
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
bash scripts/install.sh
```

**Windows PowerShell**

```powershell
git clone https://github.com/Vedant-Git-dev/Aether.git
cd Aether
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
.\scripts\install.ps1
```

1. Choose local setup or **Deploy to Render**. Use the arrow keys to navigate, Space to select options, and Enter to confirm.
2. Configure your database and model. Select Telegram, WhatsApp or both to send messages and review approval requests. See [Channels](channels/index.md) for connection steps.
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

Send `/status` in Telegram or to your dedicated WhatsApp number, or `/a /status` in WhatsApp Message yourself, to check the agent.
Then [connect your first app](#first-connectors). For saved answers, generated
files, and release updates, see the [wizard guide](start/setup-wizard.md).

## Your first conversation

In a verified private Telegram or WhatsApp chat, say hello or send `/setup`.
In WhatsApp self-chat, prefix each message with `/a`, including commands such as
`/a /setup`. You can answer together, skip a question or stop at any time.

1. Give the name you prefer and, optionally, your full name as it appears in
   records. Aether can use that name to look for your row in shared documents.
2. Describe your work or studies, organization, projects, interests and goals.
3. Choose a language, tone and level of detail. Include your city, time zone
   or other instructions for replies if useful.

For example, “Call me Jules. My full name is Jules Tan. I run a bookshop
and want help following up with suppliers. Keep replies short.”

Already set up? Send `/setup` again to add missing details, or use
`/profile Full name: Jules Tan` to set or correct a specific field.
In WhatsApp self-chat use `/a /profile Full name: Jules Tan`. Check saved
answers with `/profile` or edit them in **Memory → Profile & promises**. Confirmed
profile details apply across both private owner chats. They change neither
permissions nor schedules. Setup uses your configured reasoning model, which
may be hosted remotely. Keep credentials out of your profile.

If you start with a task, Aether answers first and offers setup once.
Changing the subject or leaving a question unanswered for 15 minutes pauses
setup. Pausing or stopping keeps answers already saved. Setup requires the
workspace and unrestricted memory. Forwarded messages and file captions
cannot provide setup answers.

## Finding a past conversation

In your private Telegram chat, ask “What did we decide about hosting
last week?”, “What command did you give me for the database?” or “What were we
talking about on December 15 between 6 and 7 PM?” Ask for the time if you need
it. For older messages the time may be when Aether recorded the message.

Each week runs from Monday through Sunday in your configured time zone.
Changing weeks doesn't clear your chat or require a new conversation. Aether
keeps a few recent exchanges in context and can look up older excerpts from
that same verified chat when needed. It doesn't send a whole week to the model.
Results are limited; narrow the date or topic for a busy period. Search works
without embeddings. Your [memory choices](reference/configuration.md#owner-memory-choices)
still apply. [WhatsApp conversation search](channels/index.md#whatsapp-owner-chat)
works automatically with memory on. It covers new text exchanges on the same
link, not earlier self-notes.

## Manual setup

The following commands use a Linux or macOS shell.

### 1. Clone and install

```bash
git clone https://github.com/Vedant-Git-dev/Aether.git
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

Connect [Telegram or WhatsApp](channels/index.md) and send this in chat.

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
- [Channels](channels/index.md): Telegram, WhatsApp, and screen capture.
- [Models](models/index.md): model slots and provider routing.
- [Troubleshooting](help/troubleshooting.md): when boot fails.
