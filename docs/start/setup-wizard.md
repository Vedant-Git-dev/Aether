---
title: "Setup wizard and deployment"
summary: "The keyboard-driven setup wizard, the answers file, and the deploy engine for a local or Render instance."
read_when:
  - You are running scripts/setup.sh or scripts/setup.bat
  - You are deploying to Render
  - You want a non-interactive or scripted install
---

# Setup wizard and deployment

Run `scripts/setup.sh` on Unix or `scripts\setup.bat` on Windows. Setup needs Python 3.12 or newer. It uses pip for Python dependencies and Node to build the panel in a local source checkout. Use the arrow keys to navigate, Enter to accept, Backspace to go back, and Ctrl+C to cancel.

Choose a local or Render service and provide its dedicated Postgres connection and request signer. For Render, choose the service name, region, source and optional uptime monitor. Generate the signer on the operator workstation as described in the deployment guide. [Deployment guide](../../DEPLOYMENT.md)

The wizard saves `answers.toml`, a compatibility `answers.env`, workstation-only `deployment.env`, and a public `render.yaml` blueprint. Keep the operator directory private. Deploy only the serving environment listed in `.env.example`. The panel requests the owner's consent on the paired phone before it opens a session. Set model, connector and workbench credentials in the paired panel.

## Scripted setup

Use `--answers FILE` for a TOML or older `KEY=value` answer file. `--yes` accepts defaults and requires the database and signer through the environment or answers file. `--dry-run` shows the plan. `--state-dir DIR` chooses the operator directory. Re-running a previous deployment requires `--force`. Keep retired key material isolated for the upgrade and rollback window.

For the dashboard route, use the checked-in blueprint and enter the two requested runtime settings. For an existing service, complete the migration and hosting review before deploying the new release. [Migration and rollback](../../DEPLOYMENT.md#upgrade-and-rollback)
