---
title: "Setup wizard and deployment"
summary: "The keyboard-driven setup wizard, the answers file, and the deploy engine for a local or Render instance."
read_when:
  - You are running scripts/install.sh or scripts/install.ps1
  - You are deploying to Render
  - You want a non-interactive or scripted install
---

# Setup wizard and deployment

`scripts/install.sh` (Linux and macOS) and `scripts/install.ps1` (Windows 10/11)
launch the interactive, keyboard-driven setup wizard. The wizard replaces the
old typed prompts: every option is drawn with a circle indicator, arrow keys
move the highlight, Space toggles multi-select rows, and Enter confirms. You never
need to type a menu number or a y/n. Secrets are entered masked.

The wizard collects every answer, generates the encryption material, and
writes its artifacts to `~/.aether-setup` (or the `--state-dir` you choose):

| File | What it is |
| --- | --- |
| `answers.toml` | the answers, in the canonical TOML form |
| `answers.env` | the same answers as `KEY=value`, for the deploy engine |
| `secrets.env` | the secrets (owner-only); back this up |
| `config.generated.yaml` | the non-secret `config.yaml` for the service |
| `render.yaml` | a Render blueprint with the `sync: false` secrets |

Choosing **Deploy to Render** creates the service, waits for its first deploy,
verifies `/healthz` and the panel, and configures an UptimeRobot monitor when
selected. Rerun the same installer for release updates.

The wizard is implemented in `src/aether/setup`:

| Module | What it holds |
| --- | --- |
| `brand.py` | the wordmark, tagline, gradient and timing (change the brand in one place) |
| `capabilities.py` | TTY, color and circle-glyph detection |
| `theme.py` | the rich console and the prompt_toolkit style |
| `prompts.py` | the circle prompts (**single**, **multi**, text and masked input) |
| `catalogs.py` | the choices, read from the repository's own files |
| `plan.py` | the answers dataclass and the TOML / env-file I/O |
| `stages.py` | the ordered question flow |
| `wizard.py` | back-navigation, non-interactive mode and persistence |
| `requirements.py` | the dependency preflight the launchers run (check + install) |
| `whatsapp.py` | optional terminal linking with the deployed service |
| `cli.py` | argument parsing and the entry point |

## Install or update a release

Use the [install command for your platform](../../README.md#installupdate).
For a local installation, have Git, Python 3.12+, Node.js 22.12+ with npm,
and a dedicated Postgres connection ready. Choose a model provider or run Ollama.

The command downloads the installer from `main`. The installer checks out the
latest published GitHub release in `~/.aether-setup/source` and creates a private
Python environment in `~/.aether-setup/runtime`. Choose local setup and connect
Telegram or WhatsApp for chat and approvals.

After setup, open a new terminal and run `aether`. Open
[the panel](http://localhost:8000), save the generated token under
**Settings > Access**, and send `/status` in chat.

- Linux and macOS use `~/.local/bin/aether`. If needed, the installer adds
  that directory to PATH in your Bash or Zsh startup file.
- Windows PowerShell uses `%LOCALAPPDATA%\Aether\bin\aether.ps1` and adds
  that directory to your user PATH.
- For a separate Linux or macOS install, run `bash scripts/install.sh --release --state-dir DIR`.
  The launcher lives in `DIR/bin`. Add `--dry-run` to preview the release and destination.

Rerun the same command to update the managed checkout and restart Aether.
The installer preserves saved local settings. If your checkout contains commits
newer than the published release, the installer leaves it in place. Updates
resume when a published release includes those commits. If the histories
diverge, the installer stops. For an existing installation without a managed
source directory, run the installer in the original checkout.

## Quick start

For a local install, [prepare the Python environment](../quickstart.md#guided-install) first. From the development checkout, run the installer for your platform.

```bash
./scripts/install.sh
```

```powershell
.\scripts\install.ps1
```

Both derive the repo root from their own location, so they can be run from any
working directory. The wizard opens with a short animated Aether wordmark
(under 2.5 seconds), then asks the questions below.

## Developer setup

Run `./scripts/install.sh --dev` or `scripts\install.ps1 --dev` to prepare a
checkout for development. The installer sets up `.venv`, installs the Python
development dependencies, builds the panel, and prepares Chromium for browser
tests. Combine it with `--dry-run` to preview those steps. See
[CONTRIBUTING.md](../../CONTRIBUTING.md) for activation and test commands.

## Requirements

| System | Needs |
| --- | --- |
| Linux | Python 3.12 or newer; `curl` and `base64` for the deploy step |
| Windows | Windows 10/11, Python 3.12 or newer; Windows PowerShell or PowerShell 7 |

Before asking anything, `scripts/install.sh` / `scripts/install.ps1` run a
preflight (`python -m aether.setup.requirements --mode setup`):

- it checks the Python version and the packages the wizard and its live checks
  need: `rich`, `segno`, `prompt_toolkit`, `httpx`, `asyncpg`, `pydantic`,
  `pydantic-settings`, `pyyaml`, and the provider SDKs (`anthropic`, `openai`,
  `google-genai`);
- missing packages are installed with `pip`; if the system Python refuses pip
  (PEP 668's externally-managed marker), the launcher creates a private
  virtual environment at `~/.aether-setup/venv` (override with
  `AETHER_SETUP_VENV`) and installs them there;
- if Python itself is missing or too old, it prints the exact install command
  for the platform and stops.

On Linux and macOS, Render deployment uses `curl` and `base64`. On Windows,
the wizard calls `install.ps1` directly. PowerShell handles HTTP requests
and Base64 encoding with built-in commands and .NET.

The packages are declared in `pyproject.toml`; running `pip install -e .`
installs them for an existing environment. The wizard never needs jq. A local
target builds the panel with `npm` at the end, so Node.js 22.12+ is needed for a
source checkout (a Render deploy builds it on the service; an installed wheel
already carries it). The wizard uses the network to verify what it can: a
database connection, a model key's model-list call, a Gemini embedding, and the
Telegram bot identity. A check that cannot run reports a plain error
and the fix.

## Keyboard

- **Arrow keys** (`↑`/`↓`) move the highlight between options.
- **Space** toggles a multi-select row; on a single-choice question it
  confirms the highlighted option.
- **Enter** confirms the current question and advances.
- **Esc** or **Backspace** goes back one question, where it makes sense.
- **Ctrl+C** before saving stops without writing answers. While linking WhatsApp it skips linking and leaves the deployment running.

Single-choice rows show `○`, with `●` in green on the option under the cursor.
Multi-select rows show `●` for every toggled option, so several can be green at
once. The row under the cursor is highlighted separately (bold and underlined,
with a cyan pointer), so "where I am" never gets confused with "what I picked".
Each multi-select shows a count of selected items and a hint line:
`↑↓ move · space toggle · enter continue`. Blank lines separate the question,
the options, the count and the hint so the block is easy to scan.

The green is rich's plain `green`, which stays readable on both dark and light
terminal themes. When color is off (a `NO_COLOR` environment, or a non-TTY),
the green is dropped and the `●`/`○` marks still show the state. When the
console font cannot render the circles, the wizard falls back to `(*)` and
`( )` and says so. The wordmark fades violet to pink; change the two colors in
`brand.py` to re-skin it.

## The questions, in order

A question with a default accepts a bare Enter. A required value with no
default must be entered, and a blank, placeholder or invalid answer is re-asked.
The multi-select questions start with nothing selected; use Space to add.

1. **Where to run** - a local instance (default) or deploy to Render.
2. **Database** - `neon` (default, recommended), `existing` (paste a connection
   string), or `render`.
3. **Model provider** - read from `provider: Literal[...]` in
   `src/aether/config.py` (`anthropic`, `openai`, `gemini`, `ollama`, `nvidia`,
   `groq`).
   Then **main model**, read from `config.example.yaml`.
4. **Semantic memory** - on (Gemini embeddings) or off. On requires a Gemini key.
   This is separate from ongoing work. A new database starts at **Delegation**
   unless you lower `continuity_ceiling` before first startup. Existing choices
   are not raised. See [memory controls](../reference/configuration.md#memory-choices-and-recovery).
5. **Optional services** (multi-select) - read from the "Optional services"
   table in `docs/quickstart.md`: web search, voice-note transcription, image
   generation, background jobs. Screen capture is deliberately omitted.
6. **Direct apps** (multi-select) - from the `AppDefinition` blocks in
   `src/aether/providers/*.py`: gmail, calendar, drive, docs, github, linkedin.
7. **Chat channels** (multi-select) - from `src/aether/apps_catalog.py`:
   choose Telegram, WhatsApp or both. At least one is required.
   - **Telegram** asks for a bot token and your numeric user ID. Press Enter to
     defer the ID to **Settings → Chat surfaces**. Chat stays disabled until enrolled.
     Setup stores `telegram_owner_id` (`TELEGRAM_OWNER_ID` in legacy answers) in
     plaintext in the answers and generated config in `~/.aether-setup`.
   - **WhatsApp** asks for `whatsapp_mode` (`WHATSAPP_MODE` in legacy answers):
     `dedicated` (default, a separate number) or `personal` (Message yourself).
     This unofficial client requires no bot token. After an interactive Render
     deployment, choose **Show QR code here** or **Skip for now**. Scan the code
     from **Linked devices → Link a device** on your phone. Check the last four
     digits and choose **Confirm account**. A separate number requires a private
     verification message from your other WhatsApp account. For a personal account,
     review access in **Contacts** before use.

     The QR code comes from the deployed service and refreshes in place. Keep
     your screen private. Zoom out if prompted. Attempts expire after three
     minutes. Rerun the installer to try again; an existing link needs no scan.
     Local installs, `--yes`, `--answers`, redirected output and terminals without
     Unicode or color use **Apps → Chat channels → WhatsApp → Connect** instead.
     See [WhatsApp owner chat](../channels/index.md#whatsapp-owner-chat).
8. **Render details** - only for the Render target: plan, the Render API key,
   service name, region, and uptime monitoring (on asks for an
   alert email). The API key is checked with a workspace read. Choose a service name
   free in your workspace. Render assigns the public hostname and may add a suffix.
9. **Credentials** follow the choices, one masked ask each. A required value is
   re-asked until it is valid; an invalid database, model key, embedding key or
   bot token shows a plain error and the fix.

When a question needs a key, the wizard opens the page that issues it in the
default browser and prints the same link in the hint, so a machine without a
browser still shows it. `AETHER_SETUP_NO_BROWSER=1` turns the automatic open
off.

When the Render target is chosen, the wizard runs the deploy engine
non-interactively from the answers it just wrote. The user runs only
`scripts/install.sh` (or `scripts/install.ps1`); there is no second script.

A non-interactive run (`--answers FILE` or `--yes`) validates every required
answer before writing anything. If any are missing or invalid it lists them all
and exits non-zero.

## Answers file and non-interactive mode

`--answers FILE` reads either the canonical `answers.toml` or the legacy
`KEY=value` file the old scripts used:

```toml
setup_target = "render"
database_mode = "neon"
llm_provider = "openai"
llm_model = "openai/gpt-5.1"
semantic_memory = false
services = ["Web search"]
apps = ["gmail", "calendar"]
channels = ["telegram", "whatsapp"]
whatsapp_mode = "dedicated"
telegram_owner_id = ""
plan = "free"
service_name = "aether"
region = "oregon"
uptime_mode = "email"
alert_email = "you@example.com"
workbench_provider = "none"
image_provider = "none"
```

Secrets (`RENDER_API_KEY`, `DATABASE_URL`, `OPENAI_KEY`, `TELEGRAM_TOKEN`, and
so on) come from the environment or the same file; only the non-secret answers
are written back to `answers.toml`.

```bash
./scripts/install.sh --answers answers.toml
./scripts/install.sh --yes
```

`--yes` accepts every default that has one and never prompts; required values
still have to come from the environment or an answers file. `--answers` fills
what the file provides and defaults the rest, so CI and scripted installs work
without a TTY. If there is no TTY and neither flag is given, the wizard fails
with a message that names both flags.

Secrets may live in the answers file (keep it owner-only) or in the
environment; they are never written back to `answers.toml`. `--dry-run`
collects the answers and prints them without writing anything, and
`--no-animation` skips the intro. The animation also skips cleanly on a
non-TTY and when `NO_COLOR` is set.

## Updating Aether

Rerun `./scripts/install.sh` or `scripts\install.ps1` with the same state directory and Git installed.
The installer checks the latest published GitHub release and reports the version
if it is already current. If the installation is ahead of the latest release,
it waits for a newer release.

- **Render** deploys the exact release commit using the saved Render API key.
  The installer disables push-triggered deploys when it creates or updates a service.
- **Local** updates the checkout, rebuilds the panel, and refreshes the Python
  installation. Activate the same Python environment you use to run Aether, then
  restart Aether after the update completes.

Use `--dry-run` to check for a release without installing it. To set up a separate
instance, use a fresh `--state-dir`.

## Blocker check: what survives a Render restart

This is the one limitation the wizard states before the plan question.

- **Workspace files live only on disk.** `aether-workspace/` (`IDENTITY.md`,
  `SOUL.md`, `AGENTS.md`, `USER.md`, `MEMORY.md`, `memory/YYYY-MM-DD.md`) is a
  filesystem-backed store (`src/aether/workspace/store.py`). There is no
  Postgres mirror. On boot `ensure_scaffold()` recreates *defaults* when the
  directory is missing, so a disk wipe silently resets identity, personality,
  remembered preferences, and daily notes.
- **Everything else lives in Postgres.** Chat history, memory events, media
  blobs, approvals, scheduler rows, encrypted secrets, and settings changed
  from chat or the panel (`config_overrides`) survive a restart. An `llm.*`
  change causes a self-restart, but the override row is already committed.
- **No other durable disk writes.** Logs go to stderr, media is stored in
  Postgres, temp files used by media editing live inside remote sandboxes, and
  `config.yaml`/`.env` are read-only at runtime.

Therefore:

- **Free plan** - the workspace resets on every spin-down, restart, or redeploy.
  Chat/memory/settings still survive in Postgres.
- **Paid plan + persistent disk** - mount a 1 GB disk at
  `/opt/render/project/src/aether-workspace`. The workspace then survives.
- The wizard chooses the disk automatically for `starter` and the blueprint
  never attaches one to `free`, because Render does not allow it.

## Plan limits (checked November 2026)

| | Render Free | Render Starter | Neon Free |
| --- | --- | --- | --- |
| Cost | $0 | about $7/month | $0 |
| CPU / RAM | 0.1 CPU / 512 MB | 0.5 CPU / 512 MB | usage-based |
| Spin-down | after 15 idle minutes | never | 5-minute idle scale-to-zero |
| Disk | ephemeral, no persistent disk | 1 GB disk at $0.25/GB/month | n/a |
| Limits | 750 instance-hours per workspace per month | none of the free limits | 0.5 GB storage, 100 compute-hours/month |
| Database | free Postgres expires after 30 days (14-day grace) | - | does not expire |

A 5-minute uptime check prevents the free instance from idling out, but it does
not stop Render from restarting the service and it does not preserve the local
disk. The monthly 750 hours are just enough for one always-on service.

Sources for these numbers: Render's free-tier documentation and pricing page,
the compute-plans reference, the persistent-disks documentation, Neon's pricing
page, and UptimeRobot's API and pricing pages (links under References).

## Configuration without committing it

`config.yaml` is gitignored and holds no secrets. Aether reads structure from
`config.yaml` or the path in `AETHER_CONFIG` (`src/aether/config.py`); there is
no environment variable that carries YAML directly. The wizard therefore
generates the YAML, base64-encodes it into `AETHER_CONFIG_B64`, and the deploy
engine adds a build step:

```sh
if [ -n "$AETHER_CONFIG_B64" ]; then
  printf %s "$AETHER_CONFIG_B64" | base64 -d > config.yaml
fi
```

The value is non-secret, lives in Render's settings rather than the repository,
and is applied before the build. An empty value means Aether's defaults. The
generated YAML sets `llm.provider`, `llm.model`, `llm.embedding_model`, the
Telegram and WhatsApp toggles and selected account type, `media.image_provider`, `workbench.provider`, and
`providers.enabled`.

Secrets always go through Render environment variables (`sync: false` in the
Blueprint, or a direct API call). Nothing secret is written to the repository or
the Blueprint.

## Render creation

- The wizard's Render path requires a Render API key, so the deploy engine does
  everything through the API: it finds the workspace id (`GET /v1/owners`), finds an existing
  service by name (`GET /v1/services?name=...`), creates it (`POST /v1/services`
  with `runtime: python`, `healthCheckPath: /healthz`, `envSpecificDetails`,
  and the environment variables), reads the real URL
  (`GET /v1/services/{id}`), sets `AETHER_PUBLIC_URL`, triggers a deploy
  (`POST /v1/services/{id}/deploys`), and polls the deploy status. Render starts a
  first deploy on creation. Setup queues a deploy after saving the assigned
  URL so it applies even if you connect apps later. Setup retries the lookup
  if Render hasn't assigned the URL yet. If it still fails, rerun setup.
  You never need to enter the public URL.
- On failure the deploy engine prints the deploy status and recent Render events and
  links to the build log.

## Secrets

- The wizard reads secrets masked (`prompt_toolkit`'s password input) and writes
  them owner-only (`chmod 600` on Linux, Windows access controls for Render deployments). A value is never
  echoed while it is being typed, logged, or committed.
- At the end, the wizard prints `AETHER_TOKEN` once, in full, as the panel
  access token to paste under **Settings > Access**. Every other collected
  secret stays in `secrets.env` (owner-only, `chmod 600`); the wizard does not
  echo them.
- `AETHER_ENCRYPTION_KEY` is 32 random bytes, base64. Losing it makes stored
  data unrecoverable. The wizard says this once and keeps a backup copy in
  `~/.aether-setup/secrets.env`.
- Release updates reuse the existing Render environment, including its encryption key.
- `AETHER_TOKEN` is a 64-character random value. Anyone holding it can control
  the instance, so it is treated as a shared secret, not a user account.
- The token-encryption keyring (`AETHER_TOKEN_ENCRYPTION_KEY` and its id) is always generated, even with no direct app chosen, so apps can be connected later with `/apps`.
- The wizard writes every collected secret to `~/.aether-setup/secrets.env`
  (owner-only), so the deploy engine does not re-ask. Back it up, and do not
  commit it.

## Verification

The deploy engine checks:

1. `https://<service>.onrender.com/healthz` returns `{"ok":true}`.
2. `/` returns HTTP 200 (a 503 means the panel build is missing).
3. `/api/config` accepts `x-aether-token` (the token is live).
4. The Render boot log shows the database-ready line, which means migrations ran.
5. The UptimeRobot monitor exists and reports up (first check can take 5 minutes).

Open the panel and enter the token under **Settings > Access**. Send `/status`
in your connected Telegram or WhatsApp chat to verify the agent loop. Use `/a /status` in Message yourself.

## UptimeRobot

- Free plan: 50 monitors, 5-minute checks, email alerts, 10 API requests/minute.
- With an API key the deploy engine creates or updates a **keyword** monitor on
  `/healthz` expecting `ok`, interval 300 seconds, so the free instance stays
  awake. It stores the key only for the run. Alerts go to the email on the
  UptimeRobot account, so use the address you want to be alerted at.
- Without an API key, the deploy engine uses UptimeRobot's agentic flow: it requests a
  proof-of-work challenge (`/agentic/agent-monitor/challenge`), solves it (the
  Windows script in PowerShell, the Linux script with `python3` when present,
  otherwise it opens the browser deep link), submits the monitor, and asks the
  user to click the activation link in their inbox. No account or monitor
  exists until that click.
- The official CLI (`npm install -g @uptimerobot/cli`, Node 22.12+) is an
  alternative for manual use; it needs an API key.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `Application startup failed. DATABASE_URL is not set.` | The service was created without its environment variables. Open the Render service, **Environment**, and add `DATABASE_URL`, `AETHER_ENCRYPTION_KEY`, `AETHER_TOKEN`, `AETHER_CONFIG_B64`, `PYTHON_VERSION=3.12.11`, and `NODE_VERSION=22.12.0`, then **Save and deploy**. The generated secrets are in `~/.aether-setup/secrets.env`. |
| `/healthz` never turns ok | Check Render logs for `database ready`; a bad `DATABASE_URL` or missing `AETHER_ENCRYPTION_KEY` stops boot. |
| Logs say `trace N undecryptable` or `event N undecryptable` | The row was encrypted with a different `AETHER_ENCRYPTION_KEY` than the one the process is running with. Restore the original key if you have it; otherwise the row is treated as empty. Re-running setup no longer rotates the key. |
| Panel returns 503 `panel not built` | The npm build failed, or the built panel was excluded from the wheel. `src/aether/web/` is gitignored and Hatchling respects `.gitignore`; `pyproject.toml` now pins it with `artifacts = ["src/aether/web/**"]`. Make sure the build command runs `cd webapp && npm ci && npm run build` before `pip install .`, then clear the build cache and redeploy. |
| Embedding 404 `models/none is not found` | The embedding knob used the literal string `none`. Aether's off sentinels are `off`, `default`, and `base`; `none` is treated as a model id. Use `off` to disable or a model such as `gemini-embedding-001` to enable it. The setup wizard writes a model only when memory search is on, and requires a Gemini key then. |
| First build is slow | Normal: `npm ci`, Vite, and `pip install` on a small instance. |
| Free instance asleep | The monitor is the fix; confirm it targets `/healthz` every 5 minutes. |
| Settings reset after restart | Expected on free: `aether-workspace/` is disk-only. Use a paid plan with the disk. |
| OAuth redirect mismatch | Open Apps and register the exact redirect URI shown when connecting the provider. |
| 30 days later the database is gone | The Render free Postgres expired; use Neon or upgrade. |

## References

- Render Blueprints and `render.yaml`: https://render.com/docs/blueprint-spec
- Render API: https://render.com/docs/api and https://api-docs.render.com
- Render web services, port binding, health checks: https://render.com/docs/web-services
- Render native runtimes (Python and Node/npm availability): https://render.com/docs/native-runtimes
- Render Python version pinning: https://render.com/docs/python-version
- Render free limits: https://render.com/docs/free
- Render persistent disks: https://render.com/docs/disks
- Neon free plan: https://neon.tech/pricing
- UptimeRobot API: https://uptimerobot.com/api
- UptimeRobot no-key agent flow: https://uptimerobot.com/quick-monitor-setup/
- UptimeRobot CLI: https://github.com/uptimerobot/uptimerobot-cli
