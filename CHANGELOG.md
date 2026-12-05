# Changelog

All notable changes to Aether are documented here.

## [Unreleased]

### Added

- Credentials can be stored, replaced and removed from the panel. Each save is
  checked against the service that issued the value before anything is written,
  then sealed under the vault's credential key with a fresh approval from the
  paired phone; the page shows which values are held and when each last
  changed, and never shows a value back. A stored bot token brings its chat
  surface up on the next pass without a restart. Update both the server and the
  Android app together.

### Removed

- The "Send a chat message" box on the Live Activity page, in the web panel and
  in the phone app's panel. The server still accepts panel chat over `/ws`; no
  shipped page opens that socket any more.
- The separate finish-setup page, its `/api/setup` routes and the one-time
  chat-setup record. Setup is the Settings page itself: the provider key under
  Credentials, then the model under Model. The credentials section says what a
  save costs the owner and the window it has — approve it on the phone, then
  store within one minute — and that window is the only clock left in setup.
  A save can no longer leave a partly written setup: the model choice is a
  single validated setting. Update the Android app with the server, so it
  authorizes the reply's own scope.

### Changed

- The first-phone enrollment ticket no longer expires. It was good for five
  minutes; it is now good until it is used or replaced, so setup can be
  finished on your own time. Every other guarantee is unchanged: only its
  SHA-256 verifier is stored, it is burned on the first successful pairing, a
  new ticket replaces an open one, and a database that already has a vault
  still refuses. `python -m aether.vault.operator_pair` no longer takes
  `--minutes`, and the pair ticket's lifetime is gone from the vault policy.
- No model is named by default. The model comes from the keys this instance
  holds — chosen from the live catalog under Settings > Model, which pools
  every provider's models — instead of a pre-filled one your keys may not
  reach. Until a model is chosen the field is empty, and the config text says
  so rather than naming one.
- A direct message to the bot is answered from the live settings — the model
  Aether is configured with, and that provider's key out of the sealed store —
  instead of a record written during setup, so rotating a key or changing the
  model changes the reply. The installer reports completion once the model
  choice is saved rather than after a first bot reply.

### Fixed

- The model pickers list what the stored keys actually reach. Behind the
  phone vault the read answered from the saved model alone, so storing a key
  could never fill the dropdown; it now asks each provider for its own list
  inside the read's credential-scoped lease, and a provider that hasn't
  answered in ten seconds is left out with its own note, like one that
  refused.
- Storing or removing a provider key re-reads the model catalog from the
  providers instead of this browser's cached copy of it, so the model picker
  fills with everything the stored keys can reach the moment a key lands.
- The setup wizard starts again. The configuration store no longer pulls the
  provider libraries in at import, so the launcher's own small environment —
  which has none of them — can read a saved setting without them.
- A chat surface's own switch is a setting the page offers again: the catalog
  now knows the per-surface toggles it synthesizes from the live configuration,
  so turning Telegram or Discord on from the panel writes instead of refusing.
- The Settings page reports a stored credential's state from the credential
  store rather than the environment, so "stored" means stored here and survives
  a change or a removal.

### Fixed

- Single Phone Vault requests are delivered as soon as they are ready. Page
  responses share one final authorization check for their headers and first
  body chunk, and Android reuses permission checks for repeated page reads.
- Parallel page reads can share one Phone Vault exchange. After a wake,
  Android briefly waits for follow-up requests before going idle.
  Update both the server and the Android app to use these improvements.
- The panel preserves a pending phone sign-in when the initial signed-out status arrives.
- Android background wakes target the paired phone directly. Priority wakes
  avoid Firebase's throttling for collapsible messages.
- Page reads retry automatically after temporary phone delays or stalled
  responses. Android handles brief vault connection conflicts within the
  running worker, and browser page reads use quiet, priority wakes when
  Android notifications are allowed.
- Render setup requests the UptimeRobot activation email after verifying the
  service, including when setup resumes an existing deployment.
- The panel cancels reads when leaving a page, loads independent Apps and
  Memory sections together, and reuses unchanged page data after a server
  check. Revisiting an unchanged page skips a phone grant.
- Android can move past an abandoned grant while newer panel requests are
  waiting, and a stalled grant response releases the connection sooner.
- The visible Android panel answers vault requests directly, so page loads
  can proceed without waiting for a background wake. Apps and permissions
  loads use one database connection and stop waiting for a missing phone
  grant after 12 seconds.
- The panel times out stalled page reads and recovers from a hosting startup
  page without forcing another phone approval.
- Phone-vault sessions can load Memory, Contacts, Alerts, Decision Traces,
  Authorization, Settings, and Proactive tasks. Update the Android app and the
  server together to pick up the new grant policy.
- The panel loads data for the current page and stops waiting for a phone
  grant after 12 seconds. Scheduled actions offers a retry, and Memory shows
  a failed load instead of continuing to spin.
- Private responses, including unhandled 500s, are sent with `Cache-Control:
  no-store`.
- A status check that arrives after the tab was hidden is discarded, and a
  visible tab rechecks the vault on a bounded interval so a lock is noticed
  without user input. A stalled check times out and clears the private view.
- A response body that finishes parsing after a lock can no longer return
  stale content or save its ETag.
- A route refusal (`category_unavailable`) no longer shows the owner-lock card;
  only a 423 that carries the locked code does. Settings explains when
  phone-approved panel sign-in is unavailable.
- A healthy status recheck no longer empties the activity feed.
- An epoch change remounts page-local state, and Settings clears private
  drafts when the vault stops being available. A delayed status response
  cannot reopen a revoked view.

### Changed

- The Android app carries Aether's mark and the panel's control styling. A
  launcher icon and a theme-aware splash use the mark, the vault and recovery
  dialogs show it beside their titles, notifications use it as their small
  icon with the brass accent, and buttons, fields and checkboxes are drawn
  from the panel's own design tokens in light and dark.
- Android release builds can bundle the maintainer's Firebase configuration
  from `google-services.json`. Independent servers can use a maintainer-operated
  relay for Firebase wake hints after ordinary phone pairing.
- Android recovery uses the phone keyboard, allows screenshots on the first
  recovery words screen, and keeps progress when switching apps. Phone Vault
  keeps a dedicated field for approving the next browser sign-in.

- Deploy with a bootstrap-only environment. Setup no longer creates storage keys, shared
  panel credentials, or build-time configuration. Existing Render services require a
  clean deployment configuration before automated updates.

### Added

- Disposable cutover rehearsal with a one-time Android-approved workstation grant,
  protected legacy key input, and migration count and audit reports.

- Phone-approved panel access: a panel shows a short intent code, the owner
  approves it on the paired phone, and the browser exchanges it once for a
  memory-only session bearer. The legacy deployment header and the query-token
  paths are gone, and the panel keeps no credential in web storage.
- Enrollment and owner controls in the protocol: one single-use ticket installs
  the genesis pairing atomically, signed challenges mint device sessions,
  signed controls lock, enable or retire the vault, and a retired or copied
  configuration cannot re-pair.
- A one-use WebSocket ticket per chat connection, bound to the panel session,
  origin and epoch and read under a short timeout before any message.
- The packaged Android shell loads only its packaged document, reaches only
  the pinned API destinations, serves a strict content policy before any app
  script, keeps file access, cache, debugging and OS backup off, seals its
  credentials under a keystore key, and exposes exactly four bridge methods
  gated by a per-load nonce. A lock is local first and confirmed remotely
  after; owner consent and reenabling require the device credential. Provider
  sign-in opens in the system browser and returns through the app's verified
  return link.
- The Drive file picker reads the server-side list from the granted scope; the
  remote Google Picker scripts and their browser API key are gone.
- The phone saves pending locks before contacting the server, and browser
  sign-out clears local access immediately. The panel can check the receipt
  for an interrupted chat submission before the owner sends again.
- `python -m aether.vault.operator_pair` issues one enrollment ticket and
  prints the four pairing values once.
- The web panel now reads the vault connection state before opening private
  pages: ready, locked, waiting for the phone, offline, loading, unpaired and
  signed out each get their own plain-language card, and Settings stays
  reachable in every state.
- Lock, logout, backgrounding, session expiry and an epoch change drop cached
  lists, in-flight reads, ETags, media object URLs and chat sockets before any
  new request runs.
- Phone layout: bottom navigation with a More button into the full drawer,
  card layouts for tasks, alerts, audit, memory and traces, safe-area padding,
  larger touch targets, and focus restoration for the drawer and detail views.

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
