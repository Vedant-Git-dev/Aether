<p align="center">
  <img src="webapp/public/aether-mark.svg" width="112" height="112" alt="">
</p>

<h1 align="center">Aether</h1>

<p align="center">
  <strong>A self-hosted AI assistant for email, scheduling, and follow-ups.</strong>
  <br>
  Connect your apps, decide what needs approval, and see what happened.
</p>

<p align="center">
  <a href="https://github.com/Vedant-Git-dev/Aether/actions/workflows/ci.yml"><img src="https://github.com/Vedant-Git-dev/Aether/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.12%2B-blue.svg" alt="Python 3.12+"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT license"></a>
</p>

<p align="center">
  <a href="#installupdate"><strong>Install or update</strong></a> &nbsp;·&nbsp;
  <a href="docs/index.md">Documentation</a> &nbsp;·&nbsp;
  <a href="https://github.com/Vedant-Git-dev/Aether/releases">Releases</a>
</p>

<p align="center">
  <a href="docs/assets/tasks.png"><img src="docs/assets/tasks.png" width="100%" alt="Tasks showing a scheduled follow-up and a draft reply to Sam"></a>
  <br>
  <sub><strong>Tasks</strong> · Review a draft, request a revision, or discard it. Sample data.</sub>
</p>

## What you can do with Aether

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

## Apps and models

### Connected apps

| Connection | What you can do |
| --- | --- |
| Telegram and Discord | Chat, share files, and approve proposed actions |
| Gmail and Google Calendar | Find a time that works and draft a reply |
| Google Drive and Docs | Find files and use documents as context for a draft |
| GitHub | Look up repository details and open issues |
| LinkedIn | Look up a profile and publish a post |
| MCP servers | Add tools and schedule checks over stdio or HTTP |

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

> Check my calendar for Thursday afternoon and email Sam two times that work.

Aether checks each action separately. Under the default rules, it can read your
calendar right away. Before sending the email, it asks you to review the recipient
and message in Telegram or Discord.

<p align="center">
  <a href="docs/assets/approval-flow.png"><img src="docs/assets/approval-flow.png" width="100%" alt="Allowed actions run. Denied actions stop. When asked, you can approve or deny. Expired requests stop. The audit log records each outcome."></a>
</p>

Approval covers only the request you reviewed. Requests expire after **24 hours**
by default. Aether can continue other work while it waits.

### Verify a decision

Open **Decision Traces** to see what triggered a request. In **Audit Log** you
can check which rule applied, whether you approved the action, and how it ended.
Each entry includes the previous entry’s hash. Send `/verify` in chat to check
the chain for inconsistencies.

<p align="center">
  <a href="docs/assets/audit.png"><img src="docs/assets/audit.png" width="100%" alt="Audit log with an allowed email check, a message held for approval, and a verified chain"></a>
  <br>
  <sub><strong>Audit Log</strong> · See why an action ran or waited for approval. Sample data.</sub>
</p>

## Permissions and privacy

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

## Frequently asked questions

### Can I run Aether on a laptop?

Yes. Run Postgres locally or use a hosted database. Aether can use a local
Ollama model if the machine has enough resources for the model you choose.
Scheduled work pauses while the machine sleeps.

### What happens after a restart?

Aether reloads the saved schedules and pending approvals from Postgres. Approval
deadlines continue to count down while the server is offline. If the server stopped mid-reply, you may need to resend your message.

### What does it cost?

Aether is MIT-licensed. Your hosting, model inference, search, and sandbox usage
may incur charges.

## Contributing

Bug reports, documentation improvements, and pull requests are welcome.
To test changes in your checkout, use developer mode.

**Linux/macOS**

```bash
bash scripts/install.sh --dev
source .venv/bin/activate
```

**Windows PowerShell**

```powershell
.\scripts\install.ps1 --dev
.\.venv\Scripts\Activate.ps1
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

---

<p align="center">
  <strong>One approval Aether can’t give itself.</strong><br>
  If Aether saves you time, <a href="https://github.com/Vedant-Git-dev/Aether"><strong>star the repo on GitHub</strong></a> to help others find it.
</p>
