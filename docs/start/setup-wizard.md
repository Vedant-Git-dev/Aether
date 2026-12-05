---
title: "Setup wizard and deployment"
summary: "The guided installer, saved setup state, and scripted deployment options."
read_when:
  - You are running scripts/setup.sh or scripts/setup.bat
  - You are deploying to Render
  - You want a non-interactive or scripted install
---

# Setup wizard and deployment

Start with the [Quickstart](../quickstart.md). Run `./scripts/setup.sh` on Linux
or macOS. Run `.\scripts\setup.bat` from PowerShell on Windows. The wizard uses
the arrow keys to select, Enter to accept, Backspace to go back, and Ctrl+C to
cancel.

The installer uses pip in its own Python environment. Local hosting runs on
Linux. The setup script builds the panel and launches the server on
`127.0.0.1:8000`. With Render, the script calls the deployment engine for your
platform. Render builds the repository's Dockerfile on the server. Use a fork
whose default branch contains the intended release for API deployment. To use a
different branch or switch an existing Python service to Docker, use the
[Render deployment instructions](../../DEPLOYMENT.md#switch-an-existing-render-service-to-docker).

If you enable uptime monitoring, setup requests an activation email for the
deployed service's health check. Open the email from UptimeRobot and click
**Activate** on the confirmation page. Rerun setup to request a link for a
saved deployment. If the email does not arrive, use the quick-start link
printed by setup.

On a fresh installation, interactive setup checks the HTTPS address and the
request signer before it issues a short-lived enrollment ticket. Keep the ticket
in the private terminal and enter it in the Android app. Scripted runs keep
tickets out of their output.

Setup requires a Telegram or Discord bot token and numeric owner ID. Scripted
installs use `TELEGRAM_BOT_TOKEN` and `TELEGRAM_INGRESS_OWNERS`, or
`DISCORD_BOT_TOKEN` and `DISCORD_INGRESS_OWNERS`. Supply a numeric ID or a JSON
array of IDs.

After pairing, sign in and finish the model setup in **Settings**. Paste the
provider's API key under **Credentials** (approved on your phone, inside its
one-minute window), then pick the model that key reaches under **Model** and
save it. The installer reports completion once that model choice is saved. A
scripted Render deployment exits with status 3 while setup is pending. Local
setup keeps the service running while it waits.

## Saved setup and retries

The default state directory is `~/.aether-setup` on Linux and macOS, or
`%USERPROFILE%\.aether-setup` on Windows. It contains the setup choices, a
deployment blueprint, and a private `deployment.env` with infrastructure
credentials. Keep that directory private. Retain the same database and signer
when restarting. Run the same setup script to retry after a failed start or
request a fresh ticket while the service is unpaired.

## Scripted setup

| Option | What it does |
| --- | --- |
| `--answers FILE` | Reads TOML or the legacy key-value answers file and disables prompts. |
| `--yes` | Accepts defaults and reads the required infrastructure credentials from the environment. |
| `--origin https://aether.example.org` | Gives scripted local Linux setup the stable HTTPS address of its reverse proxy. |
| `--state-dir DIR` | Uses a separate operator directory for an independent installation. |
| `--dry-run` | Shows the proposed deployment without writing setup state or starting Aether. |
| `--prepare-only` | Saves the settings without starting a local service or deploying to Render. |
| `--force` | Redeploys the saved Render service or revisits local deployment choices. Use the upgrade procedure to change an existing database or signer. |

See the [deployment guide](../../DEPLOYMENT.md) for manual hosting and upgrades.
