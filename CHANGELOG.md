# Changelog

All notable changes to Aether are documented here.

## [Unreleased]

- Compare bot action plans and calls using their execution arguments. An optional activity description could cause Aether to reject an otherwise identical reminder.

- Retry an invalid Telegram action plan once and show why planning stopped in Decision Traces.

- Send Gemini reminder tool declarations with open-ended arguments using JSON Schema. Report request size only when the provider indicates a size limit.

- Report why Telegram or Discord model requests fail in chat, Decision Traces and server logs. Distinguish Gemini responses with no answer from requests Gemini blocks.

- Keep Cloudflare status and controls in Manage vault access and simplify the Android Phone vault. Save and remove credentials under the active vault grant.

- Confirm Telegram and Discord reminders from committed scheduler records. Resolve relative times from the original message and keep delivery tied to the authorized destination.
- Preserve recent conversation history by bot conversation, show typing during active work, and separate model proposals, recorded actions and confirmed chat delivery in decision traces.
- Make semantic search of earlier bot messages opt-in. Keep keyword recall available with embeddings off, and show indexing coverage and access status in Memory.

- Provision and verify a Cloudflare vault Worker from the Local and Render setup wizard, then apply its settings to Aether.

- Simplify Cloudflare vault authorization, remember the verified Worker on Android, and use Lock the vault to stop access and cancel unfinished work. Keep Vault access visible during refreshes and allow screenshots of the app and Phone vault screen.

- Add Cloudflare-backed vault authorization, short execution leases, durable task claims, and owner access controls. See [Cloudflare vault access](docs/concepts/cloudflare-vault-access.md) for setup and release coverage.

- Apply current workspace preferences on the first model request in owner 
  Message. Report explicit saves from committed workspace results
  and keep replaced preferences available in the panel history.

- Record encrypted decision traces for bot conversations, alert matches and
  actions, local scheduled actions, and panel approval decisions.
- Show model turns and tool decisions in order, followed by the context used
  and the message delivered to chat. Thinking text and summaries appear when
  the selected provider and model return them.
- Show recently viewed Alerts, Tasks and Memory results immediately on Android and
  the web while the session is verified and visible. Check for changes in
  the background and clear private results when the app or tab is hidden,
  the vault locks, or access ends.
- Fetch fresh content on supported pages in the same request that verifies
  a retained session on return. Android now clears private content when the
  app is paused, even if the embedded browser still reports it as visible.
- Keep a single resume read in flight for the selected page and load scheduled
  tasks ahead of background work. Recheck cached alerts before enabling edits.
- Keep Android panel sign-in pending through the phone's screen-lock prompt.
- Load Memory items and counts without rebuilding the event index, batch
  relationship-note lookups, and resolve names after Activity and Traces
  render. Load secondary Settings sections as needed and fetch the model
  catalog when a picker is used.

## [0.2.0] - 2026-12-06

Aether 0.2.0 introduces Phone Vault, phone-approved access to the web panel,
and credential management in Settings.

### Upgrade notes

- Update the server and the Android app together to use Phone Vault, protected
  pages, and phone-approved credential changes.
- Deploy with a bootstrap-only environment. Existing Render services need a
  clean deployment configuration before automated updates. A disposable
  cutover rehearsal is available to check migration counts and audit records
  with a one-time phone-approved grant.

### Added

- Pair an Android phone to approve browser sign-ins and manage Phone Vault.
  Browser sessions use short approval codes and keep their credentials in
  memory. Owners can lock, re-enable, or retire the vault from the phone.
  A pending phone lock takes effect locally before the server confirms it.
- Add a packaged Android panel with restricted network access, keystore-backed
  credential storage, and device authentication for owner controls. Provider
  sign-in opens in the system browser and returns through a verified app link.
- Store, replace, and remove provider keys and bot tokens from Settings.
  Aether validates each value with its service before storing it with phone
  approval. Settings shows credential status and last update time while keeping
  values hidden. Stored bot tokens take effect without a restart.
- Show the vault connection state before loading private pages and keep
  Settings accessible when access is unavailable.
- Check whether an interrupted chat submission was received before sending
  it again.
- Add mobile navigation, card layouts, larger touch targets, and improved focus
  handling. Update Android launcher, splash, dialogs, and notification styling
  to match the panel.

### Changed

- Finish setup in Settings by storing a provider key and choosing a model
  from the live catalog. The catalog reflects the models available to the
  stored keys, and the installer finishes once a model is saved.
- Telegram and Discord replies use the current model and stored provider
  credentials, so key rotation and model changes apply to subsequent replies.
- First-phone enrollment tickets remain valid until used or replaced. The
  `python -m aether.vault.operator_pair` command no longer accepts `--minutes`.
- Drive file selection uses the server-side list for the granted scope.
- Android recovery uses the phone keyboard and preserves progress when
  switching apps. Phone Vault has a dedicated field for repeat browser
  sign-ins.
- Android release builds can bundle Firebase configuration, and independent
  servers can use a maintainer-operated relay for background wake hints.

### Fixed

- Restore access to protected panel pages and speed up navigation by batching
  phone grants, reusing unchanged page data, and canceling reads when leaving
  a page. Stalled reads time out and can recover from transient phone or
  hosting delays.
- Deliver background wake hints directly to the paired phone and let the
  visible Android panel handle vault requests immediately.
- Preserve pending browser sign-ins and clear private page data, drafts, and
  pending reads when access ends. Prevent delayed responses from restoring
  access, and send private responses with `Cache-Control: no-store`.
- Refresh the model catalog after credential changes. Providers that fail to
  respond are reported individually, and models from other providers remain
  available.
- Restore Telegram and Discord toggles in Settings, and report credential
  status from the sealed store.
- Restore setup in the standalone launcher environment and request the
  UptimeRobot activation email after verifying a Render deployment, including
  when resuming setup.

### Removed

- Legacy deployment-header and query-token access to the panel.
- The Live Activity chat composer on web and Android. Server-side WebSocket
  chat remains available with a single-use connection ticket.
- The separate finish-setup page, its API routes, and the one-time setup record.
- Google Picker scripts and their browser API key.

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

[Unreleased]: https://github.com/Vedant-Git-dev/Aether/compare/v0.2.0...HEAD
[0.2.0]: https://github.com/Vedant-Git-dev/Aether/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/Vedant-Git-dev/Aether/releases/tag/v0.1.0
