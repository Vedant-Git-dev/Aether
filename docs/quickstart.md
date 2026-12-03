# Quick start

This is the long version of the [README](../README.md) installation guide. Pick the path
that fits what you want to do.

| I want to... | Go to |
| --- | --- |
| Look at the panel and the live task state, with no setup | [Path 1: Try the panel](#path-1-try-the-panel-with-no-database) |
| Run Aether with the guided wizard | [Path 2: Set up the agent](#path-2-set-up-the-agent) |
| Configure the service by hand | [Deployment guide](../DEPLOYMENT.md) |

> [!NOTE]
> Aether has no hosted instance. Everything below runs on your machine or in your own
> account.

**On this page**

- [Requirements](#requirements)
- [Path 1: Try the panel with no database](#path-1-try-the-panel-with-no-database)
- [Path 2: Set up the agent](#path-2-set-up-the-agent)
- [Where to go next](#where-to-go-next)

## Requirements

| Component | Version | Needed for |
| --- | --- | --- |
| Python | 3.12 or newer | Everything |
| Postgres | Any recent version; CI runs 18 | Self-hosting |
| Node | 22 or newer | Building the panel |

> [!IMPORTANT]
> Use `python -m venv` throughout. Do not use `uv` with this project.

---

## Path 1: Try the panel with no database

The fixture server is `tests/e2e/dev_server.py`. It is the real FastAPI app, the real
routers, and the real panel, wired to in-memory fakes instead of Postgres. It does not
call a model, run the agent loop, or persist anything.

```bash
git clone https://github.com/Vedant-Git-dev/Aether.git
cd Aether
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
cd webapp && npm ci && npm run build && cd ..
python tests/e2e/dev_server.py
```

You should see:

```text
INFO:     Started server process [12345]
INFO:     Waiting for application startup.
INFO:     Application startup complete.
INFO:     Uvicorn running on http://127.0.0.1:8731 (Press CTRL+C to quit)
```

Open `http://127.0.0.1:8731` and choose **Sign in with your phone**. The local fixture approves the session automatically.

> [!NOTE]
> The fixture data is fake, and nothing survives a restart. This path is for evaluating
> the panel and the live task state, not for connecting real apps
---

## Path 2: Set up the agent

Run `scripts/setup.sh` on Unix or `scripts\setup.bat` on Windows. Give the wizard a
dedicated database connection and a request signer generated on the operator
workstation. Use a clean serving directory and pass the bootstrap values through
your service manager. Start Aether, check `/healthz`, and enroll the phone against
the pinned HTTPS origin. Confirm the recovery phrase and encrypted kit before
configuring private settings in the paired panel. [Setup wizard](start/setup-wizard.md) · [Deployment guide](../DEPLOYMENT.md)

The paired phone approves panel sessions. Use **Settings > Credentials** for
processor or connector credentials, and review the selected processor before
sending it private data.

## Where to go next

- [Configuration](reference/configuration.md): every field and environment variable.
- [Policy](concepts/policy.md): rules and the built-in ladder.
- [Channels](channels/index.md): Telegram, Discord, and screen capture.
- [Models](models/index.md): model slots and provider routing.
- [Troubleshooting](help/troubleshooting.md): when boot fails.
