# Changelog

All notable changes to Aether are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

- Gemini chat now uses the stable v1 API across SDK versions. Aether continues to check tool arguments locally.

- Telegram on Render now receives messages and button taps through an authenticated webhook. Apply the database migration before starting workers. New approval and feedback buttons survive restarts. Review older pending requests in the panel.
- Aether lists only currently available actions in the chat prompt. Ordinary replies and proposed actions no longer use a separate model review.
- Aether now sends searches to Tavily and reads public pages without asking by default. Set an approval or deny rule to restrict either action. Private addresses remain blocked.

- Run `python -m pytest tests/test_eval_tools.py::test_completion_matrix` to compare scripted tool choices, completed actions and pending reviews offline. The test writes `completion.json` in its pytest temporary directory. These synthetic results leave provider defaults unchanged. Older call lists still score first choices. They cannot establish completion.
- For a worker rollback, stop writers first. Preserve sealed decisions, receipts, unresolved work and previous keys within their retention windows. Keep a reader that understands current states. Review unbound legacy requests and reconcile uncertain sends before any retry. Restore presentation settings separately and never restart a worker that could repeat a claimed send.

- Decision traces and chat explanations now distinguish pending, partial and unconfirmed actions while keeping internal notes and raw tool results private. Replies without a recorded chat receipt stay hidden, including older drafts. Apply the new migration before starting workers. If an audit append fails, the next append or audit check can recover the pending entry without repeating the action. Verification checks the entries still present.

- Uptime monitors can now send `HEAD` requests to `/healthz` and `/health` without receiving a 405 error.

- List and cancel alerts, reminders and scheduled actions from chat or the Alerts page. Cancellation keeps the record and cannot undo work already started. Use a date and UTC offset for new reminders and scheduled actions. After a restart, Aether asks whether to run each missed scheduled action once now. Older jobs without verified permission ask when due. Older alert actions need approval for each match. Missed reminders remain available for review. Upgrade workers together and keep a reader that understands the new states on rollback.

- Aether can read long documents and lists in pages during a request. If a page expires or a record is too large, ask again with a narrower selection.

- Aether automatically requests strict tool inputs on supported Anthropic and OpenAI models and validated function calls on supported Gemini models. Incompatible schemas keep ordinary tool calling and local validation.

- Aether keeps provider reasoning out of visible replies and rejects incomplete decisions about whether to send a message.

- Review suggested preferences and profile details with `/profile` before Aether uses them. Web requests, captures and trusted workspace changes require review unless an approved rule covers the exact action. Request files from the owner chat that should receive them and approve each upload. Older rules without a matching approval need a new review.

- Aether now waits for action results before accepting a final response. If the same authorized action is proposed twice, Aether asks before doing it again. Resuming after a provider outage keeps the remaining tool budget.

- Repeated proposals for the same request now share one review and one send attempt across workers. After a restart, Aether rechecks approved actions that never started. Check `/status` and the destination before requesting an uncertain action again. When rotating encryption keys, [rebuild the lookup tokens](docs/concepts/sealed-storage.md#key-rotation) before restarting workers.

- Review the connected account and full message before sending. Aether checks Gmail drafts again before sending the original and stops if it detects an edit. Avoid editing during the send because Gmail can still apply a last-moment change. Calendar edits and deletions and Google Docs appends now require the reviewed version.
- Request a fresh review for approvals from older versions. Stop workers before upgrading and restart them together after migration. Keep the upgraded approval reader on rollback so a claimed action cannot run again.

- Scheduled actions awaiting approval stay open. If a change cannot be confirmed, including a custom MCP action without a verifiable receipt, check the destination before trying again. Upgrade workers together so they recognize waiting, partial and uncertain results.

- Aether checks action details before asking for approval and again before running them. If a saved action has broken or missing details, Aether asks you to correct them. Editing an alert now saves its status and content together.

- Custom MCP actions now ask for approval on each model request, including reads. If an action changes, load it again. Request fresh approval for pending actions from older versions. Upgrade all workers together before processing approvals.

- Set a reminder with a local time like `815` or `8:15 AM`. Aether checks the requested time independently of background scans. Separate reminders can share a time, and reminder requests no longer generate follow-up cards or expose chat IDs.

- Enroll your numeric Telegram or Discord user ID in the setup wizard or under **Settings → Chat surfaces**. Saving an owner ID in the panel restarts Aether. Send a private message from that account after startup. Listed contacts can contribute text without gaining owner access.
- Chat and attachment submissions now use connected apps only. Refresh Tasks to review pending approvals after a restart. Older buttons and requests without a matching decision reference no longer work.

### Added

- Ask Aether for the current time or give a relative date like “tomorrow”. Set `memory.default_timezone` to your local time zone if you live outside India.

- Install or update the latest published release with one command on Linux, macOS, or Windows PowerShell. Start a local installation with `aether` in a new terminal.

- Use `--dev` with either installer to set up a contributor checkout with a Python environment, built panel, and Chromium for browser tests.

### Changed

- Set `tools.max_loaded` to control how many additional tools Aether can load per turn. The default remains eight.

- Use the panel for settings changes, including pausing and resuming background work. You can still inspect settings in chat and connect an app through guided setup. Approving an old settings request no longer applies the change.

- Render setup selects Aether’s official source automatically.

- Windows users should switch from the batch installer to `scripts/install.ps1` for setup, development, and Render deployments. Linux and macOS continue to use `scripts/install.sh`. Installer-managed Render services use manual updates.

### Fixed

- Aether stops incomplete tool requests and asks the model to correct malformed arguments before any action runs.

- Deployments can complete the sealed storage upgrade and preserve existing routine labels when converting routines to alerts.

## [0.1.0] - 2026-11-21

First tagged release. Aether is a self-hosted personal agent that checks every
tool call against a policy you wrote, parks anything that changes the world for
one tap, and records the decision in a hash-chained audit log.

### Added

**Trust and control**

- Deterministic authorization: first-match regex rules over tool names and call
  parameters, evaluated in code with no model in the path. Unknown tools fail
  safe and park for approval.
- One-tap approvals on Telegram and Discord with the exact call, plus the same
  pending request and audit record in the web panel. Approvals expire after 24
  hours by default.
- Hash-chained audit log: every record commits to the one before it with
  SHA-256, and `/verify` re-walks the chain and reports the first break.
  Parameter values are never stored, only their digests.
- Contact allowlists, cross-app and per-app for Gmail, Telegram and Discord,
  with non-allowlisted senders dropped at ingestion.
- Changes to contacts, authorization, messaging and MCP always park for
  approval.
- Storage guard: a plaintext allowlist for every column, checked at boot and in
  CI, plus a manifest per native tool declaring its risk, decision and
  provenance before the tool may boot.
- Typed tool outcomes recorded in traces, so each call's status is part of the
  decision record.

**Memory and understanding**

- Deduplicated event memory with cross-platform entity resolution.
- Sealed storage at rest with AAD binding per table, column and row, and key
  rotation that keeps old rows readable.
- Salience scoring on its own model slot, and semantic recall with a
  configurable embedding model.
- A resident vector matrix behind recall: ranking happens in memory, and only
  the cited text and metadata are read by id.
- A Markdown workspace whose inferred profile entries wait for confirmation.
- Attachments (images, PDFs, documents, audio and video frames) become
  encrypted events, with summaries and facts built on top.
- Explicit controls to inspect, search and forget memory.

**Reach**

- Native Gmail, Calendar, Drive, Docs, GitHub and LinkedIn tools, with OAuth,
  scope auditing, and a reauth path when a grant is missing a scope.
- Anthropic, OpenAI, Gemini, Groq, NVIDIA NIM and local Ollama models, with
  prompt cache breakpoints and token-usage accounting where the provider
  supports them.
- At-least-once provider polling with persisted cursors and a Gmail reconcile
  sweep for missed messages.
- Any stdio or HTTP MCP server, including scheduled poll tools.
- Telegram and Discord chat surfaces that carry approvals, a React web panel,
  and WebSocket chat.
- A Wayland screen-vision companion that captures the screen on request.
- Background follow-ups, research and media jobs in a workbench that runs on
  Modal, Vercel, GitHub Actions, or a local fake.
- Image generation, a fixed video-editing operation set (trim, concat, speed,
  mute, extract audio, resize, convert), and voice transcription.
- Alerts and reminders from natural language, with immediate or digest
  delivery, a daily cap, retries and optional model phrasing.

**Operations and setup**

- One asyncio process and Postgres. Forward-only migrations from `001` to `027`
  apply at boot.
- Idle discipline: an idle tick reads nothing, non-urgent work runs in one
  background burst every 15 minutes, provider and scheduler state live in
  memory, and the panel pulls its lists with ETags instead of polling.
- An optional-work budget: the vector backfill pauses when the day's query or
  response allowance is spent, and interactive work never consults it.
- A database outage circuit: after three connection failures the breaker opens,
  calls fail immediately, one notice is sent when it opens and one when it
  closes, incoming messages stay queued, and actions fail closed.
- Three ways to configure: `config.yaml`, the Settings panel, and `/config` in
  chat, with chat changes persisted and resettable to the YAML baseline.
- A setup wizard with an answers file, a deploy engine, a Render blueprint and
  Neon support.
- A model per role: reasoning, salience, embeddings, images, audio and video.

### Changed

- The package version is derived from the git tag through `hatch-vcs`, with a
  `0.0.0` fallback for source trees without `.git`. `pip show aether-agent`
  reports the release that was installed.

### Fixed

- Quiet-hours notes survive a restart in `held_notes` and ship as one batch when
  the window ends; rows are released only after the send.
- A reminder turn that fails no longer consumes the lead. Settlement happens
  after the turn and retries up to three times before giving up.
- Groq sends no token cap, so its per-minute admission works as intended.

[Unreleased]: https://github.com/Vedant-Git-dev/Aether/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/Vedant-Git-dev/Aether/releases/tag/v0.1.0
