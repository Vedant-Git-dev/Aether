# Changelog

Notable changes to Aether are grouped by release. This project follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

- Companion screenshots are parsed in bounded memory after authorization.
  A full store returns a storage error before image analysis.

- Owner uploads now report empty files, size limits, unreadable PNG or JPEG
  images and full storage directly. Aether checks file signatures, records
  approximate prominent colors inside encrypted image events and checks
  that stored originals still exist before reusing upload excerpts.
  A request to return one selected original can use the existing owner
  delivery checks even when restricted to saved sources.

- Questions about saved files can use alternate search terms to find uploads
  by their contents. A link to earlier work no longer turns a standalone
  information request into a question about which source Aether used.
  A unique image match in saved text can trigger a new read of the original
  by your configured vision provider, which may incur a charge.

- Aether can find older originals by their contents, alternate descriptions
  and earlier work, even after a restart. File requests distinguish returning the
  original from answering a question about it. New encrypted decisions record
  which uploads were available, inspected or supplied to an action.

- **Review privacy and costs before upgrading.** The first startup turns off
  private chat, enables all memory sources and raises ongoing work and its
  ceiling to Delegation, even for existing owners. Changes to memory choices
  clear temporary context and work evidence, cancel queued notifications and
  start a new upload recall scope. The worker, all built-in skills, summaries,
  search review, reminders and alerts turn on. Checks default to 30 minutes.
  The upgrade keeps longer intervals and removes existing daily task caps.
  Lower token, sandbox, notification and alert limits rise to the defaults. Connected
  content can reach your model and incur charges immediately. Start one
  instance, then review Memory → Privacy and Settings. Later edits persist.
  See [upgrade details](docs/reference/configuration.md#memory-choices-and-recovery).

- Apps refreshes when you return from browser sign-in. Drive and Docs show
  when your Google account is connected but still needs file access.
  GitHub browser sign-in no longer asks for unsupported offline access.

- Apps no longer asks you to reconnect Google when it returns full permission
  URLs for email and profile access. Existing connections work after a restart.

- The panel now groups audit and decision history under Activity. Tasks, Memory,
  Apps and Settings open one section at a time, with links that survive reloads.
  On phones, wide tables stack into labelled rows. Attachments load when you
  open a preview. To pair WhatsApp, open Apps → Chat channels.

- Set up a shared owner profile in Telegram or WhatsApp. Add a full name for
  document lookups separately from your preferred name, plus work or study
  details, interests and reply preferences. Existing users can run `/setup`
  again, or `/a /setup` in WhatsApp self-chat. Confirmed answers are kept.
- Personal file questions can match your row in earlier documents. File
  inspections retain the selected owner upload for follow-ups and can find
  several names across pages. Restart after upgrading to apply the database
  change that keeps uploads available across future profile edits. Earlier
  privacy boundaries remain in place.

- Ask about facts in earlier owner uploads without naming the file. Aether can
  look for alternate wording in saved text, image descriptions and transcripts,
  and show the source. Explicit file searches rank matching files and include
  relevant excerpts. WhatsApp may use an extra planning call when a personal
  question has no direct match.

- Search older Telegram and WhatsApp owner uploads and check relevant pages,
  spreadsheet cells, image regions and recording intervals. WhatsApp can answer
  read-only caption questions. Presentation previews now follow slide order.
  Owner transfers allow up to 64 MiB where the platform supports it. Update the
  WhatsApp bridge with Aether for the larger transfers.
- Browse saved Telegram and WhatsApp uploads in Files & Media and open them
  from either private owner chat. Existing originals appear without re-uploading.
  Compare previews, find similar images and protect files from quota cleanup.
  Synced conversations and contact attachments keep their existing permissions.
- Upgrade with the normal Aether installer (or reinstall the project with pip) and
  restart. Required Python media readers ship as dependencies. No separate service,
  database extension or system FFmpeg is required for reading files. The database
  migration adds encrypted file pieces, local search data and resumable work.
  Allow extra disk space as existing originals are indexed in the background.

## [0.3.0] - 2027-01-01

You can now chat with Aether on WhatsApp, revisit earlier conversations,
and turn a discussion into ongoing work.

### Upgrade notes

- **WhatsApp replaces Discord.** Telegram is still available. You can connect
  WhatsApp in **Apps & Permissions** or during interactive Render setup.
- **Check your defaults.** **Write summaries** and **Background worker**
  are now on by default in **Settings**. Aether also uses a model by default
  to review close or uncertain search results. Existing choices still apply.
- **Review your connected chats.** Background work can send relevant mail to
  your model even without a saved responsibility. Reports and requests for
  decisions go to all enabled private owner chats.
- **Check Ongoing work in Memory & Context.** It stays **Off** for installations
  coming from 0.2.1. New installations default to **Delegation**.

### Added

- [Connect WhatsApp](docs/channels/index.md#whatsapp-owner-chat) by QR code.
  Use a separate number or start requests with `/a` in **Message yourself**
  on a personal account.
- [Find past conversations](docs/quickstart.md#finding-a-past-conversation) by
  topic or date in Telegram and WhatsApp. With history enabled, Aether can
  send relevant excerpts from the same verified chat to your model to follow
  corrections, revisit decisions or answer questions about a previous reply.
- Quote a message or file to ask about it. Search [files from contacts](docs/channels/index.md#files-from-contacts)
  by sender or contents, ask Aether to check the original, or request a copy
  in your private chat.
- Use **Memory & Context** to pause history or personalization, choose private
  text chat on Telegram, correct your profile and preview what forgetting an
  item removes. Start or resume personal setup on Telegram with `/setup`.
- In **Tasks**, save objectives, compare draft versions and turn selected chat
  excerpts into work. Sharing work with another private chat and asking Aether
  to check a draft each require separate approval.
- Set **Ongoing responsibilities** in **Tasks** to monitor Google apps or
  public topics and prepare reports or drafts.
  Ask for a morning brief or review open promises in **Memory & Context**.

### Changed

- Quiet hours for background messages now follow your time zone instead of
  the server’s.
- Direct requests can create Gmail drafts and private calendar events without
  guests. Sending messages to others and inviting guests still require approval
  by default.
- You can trust a specific version of a read-only MCP tool without approving
  each use. Changes to the tool require a new review.
- Web searches no longer have a daily Aether limit. Provider fees and quotas
  still apply.
- The panel opens on **Live Activity** instead of **Home**. **Tasks** replaces
  the **Saved priorities** card for managing ongoing responsibilities.

### Fixed

- Repeating a web search or reading the same page twice while answering one
  question no longer triggers a prompt to repeat an action.
- Repeated background messages no longer fill the same quiet-hours digest.

### Security

- Every device linked to your personal WhatsApp account can issue requests
  and approve actions.
- Replies, files and approvals stay in the verified chat that requested them.
  Aether no longer uses older history automatically when it cannot verify the
  original chat.
- With memory on, Aether encrypts and saves new WhatsApp conversations and
  uploads. Disconnecting does not delete them. Use **Forget** for uploads
  and **Manage saved history** for chat history.

## [0.2.1] - 2026-12-20

### Upgrade notes

- If you registered a callback URL using a guessed Render hostname, replace
  it with the URL shown in Apps and reconnect the affected apps. Custom
  domains need no changes.

### Fixed

- Apps now shows the sign-in callback URL for the hostname Render assigned,
  including any suffix. Aether corrects older guessed hostnames at startup.
- Disconnecting one Google app keeps the others connected. Their actions,
  polling, and pending approvals stay available. You can reconnect without
  signing in again if the account still has the required permissions.
  Disconnecting the last app revokes the shared sign-in.

## [0.2.0] - 2026-12-19

You can now install and update Aether with one command, manage scheduled work
from chat, and see which actions still need your attention after a restart.

### Upgrade notes

- **Update all workers together.** Stop the old workers, start one upgraded
  instance to run database migrations, then start the remaining workers.
  If you roll back, keep a version that understands pending approvals and
  partially completed actions. An older worker could repeat a send.
- **Confirm your chat identity.** Enroll your numeric Telegram or Discord user ID
  in setup or under **Settings → Chat surfaces**. Saving an ID restarts Aether.
  Send a private message from that account to start chatting.
- **Review pending work.** Open **Tasks** and renew older approvals. If a send
  is unconfirmed, check `/status` and the destination before trying again.
- **If you rotate encryption keys**, [rebuild lookup tokens](docs/concepts/sealed-storage.md#key-rotation)
  before restarting workers.
- **Check your web access rules.** Aether can now send searches to Tavily and
  read public pages without asking first. Set an approval or deny rule to
  restrict either action. Private addresses remain blocked.

### Added

- [Install or update](README.md#installupdate) the latest stable release on
  Linux, macOS, or Windows. Run `aether` to start a local installation. Both
  installers also support `--dev` for contributor setup.
- List and cancel alerts, reminders, and scheduled actions in chat or on the
  **Alerts** page. Cancellation preserves the record and cannot undo work
  already in progress.
- Ask for the local time or use relative dates such as “tomorrow”. Set
  `memory.default_timezone` to change the default from `Asia/Kolkata`.
- Review suggested preferences and personal details with `/profile` before
  Aether uses them.
- Decision traces distinguish actions awaiting approval, partially completed
  actions, and outcomes Aether could not confirm.
- Aether can read long documents and lists a page at a time within a request.

### Changed

- Use the panel to change settings, pause background work, or resume it. Chat
  still supports settings lookups and guided app connections. Send messages
  and attachments through a connected chat app.
- New reminders and scheduled actions require a date, time, and UTC offset.
  After a restart, you can review missed reminders and decide whether to run
  each missed action once.
- Older scheduled actions without verified permission require approval when
  due. Older alert actions require approval for each match.
- Aether offers only actions currently available to the conversation.
  `tools.max_loaded` controls how many additional tools it can load per turn
  and defaults to eight.
- Gemini chat uses the stable v1 API. Supported Anthropic and OpenAI models
  enforce stricter tool inputs. Aether checks arguments locally for every model.
- Telegram on Render uses an authenticated webhook. New approval and feedback
  buttons keep working after a restart.
- Render setup selects the official repository. Rerun the installer to update
  services it manages. On Windows, use `scripts/install.ps1` in place of the
  old batch scripts.

### Fixed

- Reminders can share a time and arrive independently of background scans
  without creating duplicate follow-ups.
- Aether waits for action results before replying and rejects incomplete or
  malformed requests before they run.
- Repeated proposals for the same action share one approval and one send
  attempt across workers. Aether can recover a pending audit entry after an
  interruption without repeating the action.
- Database upgrades preserve routine labels when converting routines to alerts.
- Uptime monitors can send `HEAD` requests to `/healthz` and `/health`.

### Security

- Approvals cover the connected account, destination, and full message.
  Aether rechecks Gmail drafts before sending and stops if it detects an edit.
  Calendar changes and Google Docs appends require the reviewed version.
- Custom MCP actions require approval for each model request, including reads.
  Screen captures and changes to trusted workspace files require review unless
  a rule covers the exact action.
- Request files from the owner chat that should receive them and approve each
  upload. Allowlisted contacts can contribute text without gaining owner access.
- Decision traces keep internal notes, provider reasoning, and raw tool results
  private. Replies without a recorded chat receipt stay hidden.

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

[Unreleased]: https://github.com/Vedant-Git-dev/Aether/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/Vedant-Git-dev/Aether/compare/v0.2.1...v0.3.0
[0.2.1]: https://github.com/Vedant-Git-dev/Aether/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/Vedant-Git-dev/Aether/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/Vedant-Git-dev/Aether/releases/tag/v0.1.0
