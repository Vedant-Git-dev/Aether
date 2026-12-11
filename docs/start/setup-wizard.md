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
request signer before it issues a one-use enrollment ticket. Keep the ticket
in the private terminal and enter it in the Android app. Scripted runs keep
tickets out of their output.

Setup requires a Telegram or Discord bot token and numeric owner ID. Scripted
installs use `TELEGRAM_BOT_TOKEN` and `TELEGRAM_INGRESS_OWNERS`, or
`DISCORD_BOT_TOKEN` and `DISCORD_INGRESS_OWNERS`. Supply a numeric ID or a JSON
array of IDs.

After pairing and configuring Cloudflare, sign in and finish model setup in
**Settings**. With Cloudflare vault access active, store the provider's API key
under **Credentials**, then pick and save the model under **Model**.
The installer reports completion once that model choice is saved. A scripted
Render deployment exits with status 3 while setup is pending. Local setup
keeps the service running.

## Cloudflare vault access

1. Pair the phone and enable the vault when setup prompts you. Choose **Create a Worker on Workers Free** and confirm pairing in the terminal.
2. If Wrangler opens your browser, sign in to Cloudflare and approve access. For first-time Workers users, Wrangler may ask you to register a free `workers.dev` subdomain. Choose your Workers Free account if you have several. Setup requires Node.js 22.12 or newer and npm.
3. Setup creates the Worker, installs its private bindings in Cloudflare, and verifies a signed reply. It restarts Local Aether or redeploys the saved Render service with the public settings.
4. In Android, open **Manage vault access** from Settings and choose **Authorize Cloudflare**. Verify the fingerprint printed by setup and choose the time and optional task limit.

You can defer Cloudflare and rerun the setup script in the same state directory.
If you already have a Worker for this pairing, choose **Connect an existing
Worker** and enter its HTTPS address and both public keys. For unattended
scheduled work with Local, keep the computer awake and Aether reachable at its
configured HTTPS address.

For scripted setup, supply all three settings as environment variables or
entries in the file passed to `--answers`.

- `AETHER_VAULT_DELEGATE_ORIGIN` is the Worker's HTTPS address without a path or trailing slash.
- `AETHER_VAULT_DELEGATE_SIGNER` is the Worker's public signing key.
- `AETHER_VAULT_DELEGATE_RECIPIENT` is the Worker's public recipient key.

Setup remembers these settings for future runs. The private Worker bindings
stay in Cloudflare. After the restart or redeploy, authorize vault access in
the paired Android app.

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
| `--upgrade` | Applies new setup options to the saved installation and redeploys it. See the [upgrade procedure](../../DEPLOYMENT.md#upgrade-and-rollback). |
| `--force` | Redeploys the saved Render service or revisits local deployment choices. Use the upgrade procedure to change an existing database or signer. |

See the [deployment guide](../../DEPLOYMENT.md) for manual hosting and upgrades.
