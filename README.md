<div align="center">

<img src="webapp/public/aether-mark.svg" alt="" width="80">

# Aether

**A self-hosted personal AI agent for your day to day work**

[![CI](https://github.com/Vedant-Git-dev/Aether/actions/workflows/ci.yml/badge.svg)](https://github.com/Vedant-Git-dev/Aether/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)](pyproject.toml)
[![MIT license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

  [**Install**](#installupdate) · [**Documentation**](docs/index.md) · [**Releases**](https://github.com/Vedant-Git-dev/Aether/releases)

</div>

![Aether’s Tasks page showing a scheduled follow-up and a draft reply you can approve, revise, or discard](docs/assets/tasks.png)

## What you can do

- **Pick up a conversation across apps.** Search past messages and attachments, link
  accounts to the same person, and ask what you promised to follow up on.
- **Delegate background work.** Schedule a reminder or ask for research. Review the
  results in Tasks and send a draft back for revision.
- **Decide what runs automatically.** Write rules to allow, block, or require approval
  for specific actions. Open Decision Traces to see what triggered a request and Audit
  Log to check the record.
- **Choose where the model runs.** Use Ollama locally or connect Anthropic, OpenAI,
  Gemini, NVIDIA NIM, or Groq. You can choose separate models for images, audio, and video.

Aether connects directly to Gmail, Google Calendar, Drive, Docs, GitHub, and LinkedIn.
Extend it with Model Context Protocol (MCP) servers over HTTP or stdio.

## Install/Update

### Linux/macOS

```bash
curl -fsSL https://raw.githubusercontent.com/Vedant-Git-dev/Aether/main/scripts/install.sh | bash
```

### Windows PowerShell

```powershell
irm https://raw.githubusercontent.com/Vedant-Git-dev/Aether/main/scripts/install.ps1 | iex
```

## Integrations

| Connection | What it brings to Aether |
| --- | --- |
| Telegram and Discord | Chat, attachments, approval cards, and background results |
| Gmail and Google Calendar | Email threads, availability, and meeting coordination |
| Google Drive and Docs | Files and documents for research and writing |
| GitHub | Repository context and issue creation |
| LinkedIn | Profile lookup and post creation |
| MCP servers | Additional tools and scheduled checks over stdio or HTTP |

Direct integrations require provider credentials and permission to access the
account. Open **Apps & Permissions** to review connections. Use **Contacts** to
limit which senders Aether ingests from supported channels.

### Models and media

You can use one provider for several jobs or choose a model for each. For
example, run the main conversation through Ollama and configure a separate model
for images. Optional services can still send data off the machine.

| Capability | Configuration |
| --- | --- |
| Conversation and tool use | Anthropic, OpenAI, Gemini, NVIDIA NIM, Groq, or Ollama |
| Search memory by meaning | Gemini embeddings |
| Voice notes | An audio model or Groq transcription |
| Web research | Tavily for search, direct fetching for known pages |

See [model configuration](docs/models/index.md), [channel setup](docs/channels/index.md),
and [sandbox routing](docs/tools/workbench.md) for credentials and limits.

## How approvals work

Aether evaluates each proposed tool call separately. A request to check a
calendar and email someone can therefore produce two different decisions.

```mermaid
flowchart LR
    A[Proposed action] --> B{Policy}
    B -->|Allow| C[Execute]
    B -->|Ask| D{Your decision}
    B -->|Deny| E[Stop]
    D -->|Approve| C
    D -->|Deny or expire| E
    C --> F[Audit log]
    E --> F
```

Approval applies to the stored request. It grants no permission for future
messages. Requests expire after 24 hours by default. While a request waits,
Aether can continue handling other work.

### Inspect the result

**Decision Traces** explains how a request unfolded. **Audit Log** records the
decision and outcome, including whether you approved the action. Each entry
incorporates the previous entry’s hash. The verification check recomputes that
chain and reports the first inconsistency.

![Sample audit log showing an allowed mail check, a message held for approval, and a verified chain](docs/assets/audit.png)

## Before you connect an account

Aether runs as a single-owner service. Its authorization code checks proposed actions
against your rules first. The built-in policy allows direct app reads and holds writes
and deletions for approval. An explicit allow rule can change that behavior.

You control the server and database. A hosted model can still receive prompts,
context, tool results, and files. Stored content is encrypted with a server-held key.
Back up the key separately from the database.

[Authorization rules](docs/concepts/policy.md) · [Data storage](docs/concepts/sealed-storage.md) · [Security limits](docs/start/why-aether.md) · [Report a vulnerability](SECURITY.md)

## Architecture

The FastAPI server, agent loop, scheduler, connectors, and background worker share
one Python process and one Postgres connection pool. The server also serves the
built React panel. A basic deployment needs no separate queue or cache service.

| Component | Responsibility |
| --- | --- |
| [Agent loop](src/aether/agent/) | Handle commands, gather context, and propose actions |
| [Authorization](src/aether/authz/) | Evaluate rules, manage pending requests, and verify the audit chain |
| [Providers](src/aether/providers/) and [connectors](src/aether/connectors/) | Connect accounts, register tools, and exchange messages |
| [Memory](src/aether/memory/) and [workspace](src/aether/workspace/) | Store events, link identities, and retain preferences |
| [Scheduler](src/aether/scheduler/) and [background worker](src/aether/proactive/) | Run scheduled actions and background jobs within configured budgets |
| [API](src/aether/api/) and [panel](webapp/src/) | Expose activity, tasks, settings, and decision history |

For startup order, persistence, and failure handling, read the
[architecture walkthrough](docs/concepts/architecture.md).

## FAQ

**Can I run Aether on a laptop?**

Yes. Run Postgres locally or use a hosted database. Aether can use a local
Ollama model if the machine has enough resources for the model you choose.
Scheduled work pauses while the machine sleeps.

**What happens after a restart?**

Aether reloads the saved schedules and pending approvals from Postgres. Approval
deadlines continue to count down while the server is offline. An interrupted
model conversation turn may need to be sent again.

**What does it cost?**

Aether is MIT-licensed. Your hosting, model inference, search, and sandbox usage
may incur charges.

## Contributing

Bug reports, documentation improvements, and pull requests are welcome. 

Setup Environment using:

```bash
bash scripts/install.sh --dev
source .venv/bin/activate
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for the scratch database setup and
Chromium tests. Please report sensitive issues through [SECURITY.md](SECURITY.md).

## Project resources

| Goal | Guide |
| --- | --- |
| Configure chat, models, or app access | [Channels](docs/channels/index.md) · [Models](docs/models/index.md) · [Configuration](docs/reference/configuration.md) |
| Understand the runtime | [Architecture](docs/concepts/architecture.md) · [Background jobs](docs/tools/workbench.md) |
| Plan an upgrade | [Changelog](CHANGELOG.md) · [Setup and updates](docs/start/setup-wizard.md) |
| Contribute a change | [Development and tests](CONTRIBUTING.md) · [Code of conduct](CODE_OF_CONDUCT.md) |

Aether is available under the [MIT License](LICENSE).
