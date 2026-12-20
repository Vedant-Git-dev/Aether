# Deploying Aether

The reference deployment runs on two free tiers — **Neon** (Postgres) and
**Render** (web service) — and stays awake with a lightweight external
uptime ping. One web service hosts the API, web chat, agent loop, scheduler
and connectors. Free instances can sleep or restart.

Run the installer for your platform and choose **Deploy to Render**.

```bash
./scripts/install.sh
```

```powershell
.\scripts\install.ps1
```

Rerun the same command to update to the latest stable release. The installer
uses your saved Render API key and disables deploys on Git pushes. See the
[setup wizard guide](docs/start/setup-wizard.md) for local setup and updates.

## What you need

- A [Neon](https://neon.tech) account (free tier)
- A [Render](https://render.com) account (free tier)
- An uptime pinger account ([UptimeRobot](https://uptimerobot.com) or
  [cron-job.org](https://cron-job.org) — both free)

## 1. The database (Neon)

The setup wizard asks for this first. Choose **neon** and paste the connection
string; the wizard keeps it in `~/.aether-setup/secrets.env`. The manual steps:

1. Create a Neon project. In the dashboard, copy the **connection string**
   — it looks like `postgresql://user:pass@host/dbname?sslmode=require`.
   Keep the `sslmode=require` part.
2. That's it. Aether runs its own migrations on boot
   (`schema_migrations` tracks them); there is nothing to apply by hand.

## 2. Secrets

The wizard generates the encryption key and the API token for you and writes
them to `~/.aether-setup/secrets.env` (owner-only). It also generates the
token-encryption keyring used by direct apps. Doing it by hand, generate the
AES-256-GCM key that encrypts every memory, note, and message at rest:

```bash
python -c "from aether.memory.crypto import generate_key_b64; print(generate_key_b64())"
```

You'll fill three values in Render's dashboard in the next step:

| Value | What |
|---|---|
| `DATABASE_URL` | the Neon connection string |
| `AETHER_ENCRYPTION_KEY` | the base64 key you just generated |
| `AETHER_TOKEN` | any long random string — it guards the API, the web chat, and companion uploads |

Plus the API key for whichever LLM provider you picked in `config.yaml`
(`ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, or `GEMINI_API_KEY`), and any
messaging bot tokens you want.

**Losing the encryption key means losing the memories** — the data is
unrecoverable without it. Save it somewhere that isn't the Render
dashboard alone.

## 3. The web service (Render)

With the wizard's answers and your Render API key, the installer creates the
web service, sets its environment variables, and waits for the initial deploy.

Check `https://<your-app>.onrender.com/healthz` and enter `AETHER_TOKEN` under
**Settings > Access** in the panel.

The installer writes your selected settings to
`~/.aether-setup/config.generated.yaml` and sends them to Render as
`AETHER_CONFIG_B64`. Secrets go into their own Render environment variables.

## 4. Keeping it awake (the part free-tier guides skip)

The wizard's uptime question controls this: `api` or `email` make the deploy
engine create the UptimeRobot monitor for you, `manual` prints the steps, and
`skip` does nothing. Render free services **spin down after 15 idle minutes**
and are capped at **750 instance-hours/month** — just about enough for one
service running 24/7. The fix for the first is an external pinger:

1. Create a monitor (UptimeRobot) or cron job (cron-job.org) for
   `https://<your-app>.onrender.com/healthz` every **10 minutes**.
2. Confirm the external monitor receives HTTP 200 at the configured interval.
   Both `/healthz` and `/health` accept `HEAD` and `GET`. For a keyword monitor,
   use `GET` and check for `"ok":true`. These endpoints check only the web server.
   Render's internal health probes can keep appearing in the logs even when
   external checks have stopped.

Even when the instance does restart or spin down, nothing is lost:
**scheduled actions are persisted the moment they're created** and
re-armed on boot, the MCP polls catch up on their next tick, and chat
history lives in Postgres.

## 5. Connecting your apps

Most of this moved into chat: send `/apps` and the walk hands you the
exact link and the numbered steps for each app, and keys paste right into
the conversation — consumed before the agent ever sees them (no LLM, no
memory, no trace), stored encrypted, never echoed back. The dashboard env
vars and `.env` still work for every key — the walk checks for them
first, so nothing needs a redeploy to add an app.

**The one real setup left is Google**, because its apps (gmail, calendar)
sign in with OAuth through a client **you** own — bring your own client,
once per provider, not once per app:

1. `https://console.cloud.google.com/apis/library` — in one project,
   enable **Gmail API**, **Calendar API**, and each matching **"MCP API"**.
2. `https://console.cloud.google.com/apis/credentials/consent` — create
   an **External** consent screen and **publish it to Production**.
3. `https://console.cloud.google.com/apis/credentials` — create an OAuth
   client (**Web application**) with redirect URI
   `https://<your-app>.onrender.com/oauth/callback`
   (locally: whatever public URL you're reachable at — set
   `AETHER_PUBLIC_URL` and the walk stops asking for it).

Paste the client ID and secret into the walk when it asks; every Google
app after is just a consent link it sends you — and a second one that
needs more permissions asks for both sets in one re-approval, so the
first keeps working.

Honest caveats, because it's your own client, not a verified one:

- Google shows an **"unverified app"** warning on first sign-in —
  expected. Click through it once (Advanced → proceed). Verification is
  for apps serving the public; yours serves you.
- In **Testing** status, refresh tokens die after **7 days** and only
  100 users can ever grant — step 2's publish to Production fixes both.
- **Gmail's scope is "restricted"**, which for a public app means an
  annual security assessment. For a personal deploy the unverified
  click-through is the whole cost. That's the BYOA trade: no central
  gateway sees your mail, because there is no central gateway.

The manual paths, for the record:

- **MCP servers** (`config.yaml → mcp_servers`): anything with an HTTP
  transport works from anywhere — the remote servers Google publishes
  for Calendar/Gmail are the easiest start. `stdio` servers need their
  binary present on the host, which the Render Python runtime generally
  won't have (no Node for `npx …`, for example) — run stdio servers on
  your own machine and expose them over HTTP, or stick to remote ones on
  the hosted instance. Locally, stdio servers work as configured.
- **Telegram / Discord**: paste the bot token into `/apps` and the walk
  flips the toggle itself (or put the tokens in the dashboard env vars and
  flip the matching `enabled: true` in `config.yaml`). Both use outbound
  connections, so neither needs a public webhook URL.
- **The companion** (`companion/aether_snap.py`) runs on **your machine**,
  not on Render — it needs your screen. It has its own token flag:
  `python companion/aether_snap.py --url https://<your-app>.onrender.com \
  --token <AETHER_TOKEN> --poll`.
- **Ollama** runs on your machine only — there is no free tier that can
  host it, so an Ollama-backed Aether is a local run, not a Render one.

## 6. Verifying the deploy

- `/healthz` → `{"ok": true}`
- Web chat: send "what do you remember?" — a reasoned reply means the
  provider config is right.
- Propose something risky in chat ("reply to that email") → an approval
  card appears on the panel and on your chat surfaces; the audit panel
  shows the `approve` row and the chain badge stays green.
- Schedule something for two minutes out, restart the service from the
  dashboard, watch it fire after boot — the re-arm line is in the logs.

## WhatsApp bridge

Live access is disabled. Both Render blueprints and the release installers
set `AETHER_BUILD_WHATSAPP=auto` during wheel installation. They try to build
one native Whatsmeow child for Linux, macOS or Windows on x64 or arm64.
The build uses Go 1.27.5 or downloads the matching compiler and verifies its
SHA-256. It checks the module locks and compiles without cgo. If unavailable,
Aether installs without the child. Plain pip installs omit it by default.

For a reproducible build that fails if the bridge is missing, run from the
checkout on the target host in a virtual environment.

```bash
(cd webapp && npm ci && npm run build)
AETHER_BUILD_WHATSAPP=required python -m pip install --upgrade .
```

On PowerShell set `$env:AETHER_BUILD_WHATSAPP = 'required'` before the pip
command. Keep the executable, notice and corresponding source archive
together. See the [rebuild and license instructions](bridge/whatsapp/NOTICE.md).
The executable includes GPL and MPL dependencies. Distribution review
must cover the complete package and its Python interface before publication.

The Python supervisor communicates over private pipes without a second
service, public port or persistent local disk. Disabled installations launch
no child. The child uses one Go execution thread at a time and a 32 MiB soft
memory target. Allow for Python indexes, file copies and parser processes too.
Combined capacity on a 512 MB, 0.1 CPU host remains unverified. Check storage,
compute and bandwidth before enabling imports. A sleeping service cannot
receive commands over an outbound connection. A successful health check
does not establish channel readiness or complete history.

## Costs, honestly

| Thing | Free tier | Watch out for |
|---|---|---|
| Neon Postgres | [Check current allowances](https://neon.com/docs/introduction/plans) | Encrypted files share storage with messages and indexes. Frequent queries can keep compute active. |
| Render web service | 750 instance-hrs/month | 15-min spin-down without the ping |
| UptimeRobot / cron-job.org | 5-min intervals free | 10-minute ping is fine |
| LLM provider | pay-per-token | a quiet day with nothing new costs zero tokens — quiet ticks make no LLM call |

If any of that becomes uncomfortable, the same process runs anywhere that
hosts a Python web service — only the Render specifics above change.
