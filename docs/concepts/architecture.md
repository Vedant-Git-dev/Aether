---
title: "Architecture"
summary: "One asyncio process: boot order, components, data flow, persistence, encryption, and failure behavior."
read_when:
  - You want to understand how Aether is wired
  - You are changing the agent loop, memory, or the policy gate
---

# Architecture

Aether is **one asyncio process**. The API, the web panel, the agent loop, the scheduler,
the background worker, and the connectors share a single event loop and one Postgres
pool. There is no queue broker, no separate worker service, and no cache tier.

**On this page**

- [Boot order](#boot-order)
- [Components](#components)
- [Data flow](#data-flow)
- [Persistence](#persistence)
- [Encryption](#encryption)
- [Concurrency and restart behavior](#concurrency-and-restart-behavior)
- [Failure behavior](#failure-behavior)
- [Where to start reading](#where-to-start-reading)

---

## Boot order

`src/aether/main.py` wires the process in this order:

1. Validate settings. Refuse to boot without a database URL or an encryption key.
2. Build the content cipher and the provider-token keyring.
3. Open the Postgres pool and apply forward-only migrations.
4. Build the secret resolver, then the model catalog.
5. Merge stored config overrides onto `config.yaml`.
6. Compile the policy. A bad regex stops boot.
7. Build counters, web tools, the workbench ladder, and media helpers.
8. Build the audit log, event store, approvals, and agent settings.
9. Start the MCP host and populate the tool registry.
10. Build direct provider connections and register their tools.
11. Build the LLM provider registry and the perception seams.
12. Build the workspace, chat hub, agent loop, and native tools.
13. Build the background worker and its skills.
14. Start messaging connectors.
15. Start the agent loop, the scheduler worker, and the background worker.

> [!NOTE]
> A missing **optional** component logs why and the rest keeps starting. A missing
> **core** component stops boot with the reason.

---

## Components

| Component | Lives in | Responsibility |
| --- | --- | --- |
| [Agent loop](#agent-loop) | `src/aether/agent/` | The turn engine |
| [Authorization](#authorization) | `src/aether/authz/` | Policy, approvals, audit |
| [Connectors and providers](#connectors-and-providers) | `src/aether/connectors/`, `src/aether/providers/` | MCP, tool registry, direct apps |
| [Memory](#memory) | `src/aether/memory/`, `src/aether/workspace/` | Events, entities, retrieval, workspace |
| [Media](#media) | `src/aether/media/` | Media store, generation, transcription |
| [Background work](#background-work) | `src/aether/proactive/`, `src/aether/skills/`, `src/aether/workbench/` | Opportunities, skills, sandboxes |
| [Alerts and scheduling](#alerts-and-scheduling) | `src/aether/alerts/`, `src/aether/scheduler/` | Event alerts, reminders, scheduled actions |

### Agent loop

`src/aether/agent/loop.py` is the turn engine. It drains inbound messages, runs polls,
handles commands before ingest, calls the model, and executes proposed tools through the
policy gate. A turn has a hard timeout (`agent.turn_timeout_seconds`). Chat commands are
answered before any model call.

Native tools live in `src/aether/agent/tools.py`; each one's policy is declared in
its own manifest under `src/aether/tools/manifests/` (risk, allow or ask, owner-only
provenance, whether its schema always rides the prompt, and its index line). The handler,
schema and description stay in code, and the boot audit refuses an unmanifested tool.

Permission and execution behavior are separate. A reviewed lookup can be live-only
or allow reuse during one answer. The executor checks the current policy and
connection before reusing a complete result. Reuse matches the prepared request,
account, definition and audience, not the activity sentence or alias. A refresh,
expiry, failed lookup or incomplete page is not a cache hit. Page cursors remain
local to the answer. Changes and unreviewed remote operations use duplicate
protection and the existing receipt checks. A read that needs approval still
requires a single-use review, not a write receipt. Passive planning also requires
an explicit manifest declaration and the worker's existing restrictions.

With ongoing work enabled, the encrypted temporary-source store can keep
references to versioned workspace files
and whole paragraphs from explicitly public, direct HTTPS plain-text responses.
A reference does not copy the file. A web excerpt is historical, not proof of
current state. Excerpts are limited to 4 KiB each and labelled when incomplete.
Copies expire within 24 hours, with limits of three per exchange, 16 per source,
64 per conversation and 512 per installation. Sealed bodies and exchange links
share a 2 MiB limit or the configured storage quota if smaller. Memory & Context
can inspect or remove a temporary copy without deleting the original. Changes to
the workspace file remove its references. A later turn may reuse eligible
material in the same scope. A WhatsApp reconnect ends temporary source access.

Ongoing work uses a shared reader for chat and permitted memory searches. It checks the selected objective, a verified reply, compatible
active work and recent exchanges before ranking older material in the same
conversation. The search window covers up to 64 transcript rows; earlier owner
requests can supply context, but assistant replies are not evidence. A missing
or disabled query pipeline narrows the search rather than widening the audience.
WhatsApp uses the shared work reader but retains its own private dialogue window.

Workspace context, objective details, earlier requests, facts and passages share
the configured retrieval budget. Search results still have the usual per-turn
and byte limits. A complete, unexpired web observation can answer an exact
historical lookup without another request. A current question or explicit refresh
needs a fresh read. A conflicting version, incomplete source or ambiguous target
can require clarification before acting. Source references are checked again
on retry and before delivery. These checks neither grant permission nor change
which operations need approval.

#### Continuity controls and tested limits

**Availability:** The default deployment ceiling permits all four levels.
The assistant upgrade sets new and existing installations to Delegation once,
including installations with a lower ceiling. Later owner edits persist. The owner can change levels in **Memory &
Context**. Lowering the ceiling withdraws higher levels at restart. See
[memory choices](../reference/configuration.md#memory-choices-and-recovery)
for upgrade and recovery instructions. The checks below use disposable
PostgreSQL, synthetic sources and model doubles, not a human quality review.
No choice approves a tool, adds a linked account or increases a budget.

| Capability | Control and limit | Regression test |
| --- | --- | --- |
| Existing private text | Select Private chat before sending on Telegram. Turn it off to resume normal chat. | `test_private_mode_before_commands_attachments_and_timeout` |
| Existing corrections | Review a claim in Memory & Context; edit or remove its standing profile entry. A local exception is not a standing change. | `test_owner_correction_reaches_next_turn_without_relearning_exception` |
| ongoing work | Turn off ongoing work to stop scoped continuity. Forget individual temporary sources in Memory & Context. Web passages expire within 24 hours; up to 4 KiB each, three per exchange, 64 per chat, 512 total or 2 MiB, whichever binds first. | `test_recover_omitted_passage_without_project` |
| versions | Review, select or remove versions in Tasks. Up to eight outputs with eight versions each; text drafts up to 8 KiB. Export is a separate, single-use review. | `test_review_binds_content_version_destination_and_consumes_once` |
| methods | Review or remove in Tasks. Reduce to ongoing work to stop learning. Only eligible new thread messages feed automatic digests. | `test_owner_review_is_sealed_bounded_and_reversible` |
| handoff | Revoke in Tasks or reduce to methods. One verified private destination, 15 minutes, at most 1,800 bytes of objective and optional text. No transcript or authority transfer. | `test_verified_handoff_is_transient_and_returns_to_original_work` |
| draft checks | Start or stop in Tasks. One to three local checks on one reviewed version, lasting at most 72 hours. No general autonomous execution. | `test_owner_control_wins_over_worker_checkpoint` |
| attention | Review privately in Tasks. Briefs and interruptions require separate choices. Mute, snooze or stop review. Reduce to handoff to withdraw all new background work. | `test_withdrawing_delegation_stops_checks_and_notices_until_new_review` |

On Linux x86-64 with Python 3.14, the fixed offline replay matched 78 of
94 scenarios (22 of 26 held out), versus 68 of 94 on the frozen baseline.
The vector-only fallback matched 77 of 94 versus 67. With summaries and
vectors simulated, warm time to the first model request was under 1 ms at
the 95th percentile in two local runs (10 warmups, 100 samples each). This
excludes startup, network and real provider time. The replay does not wire
in the encrypted controls: its weakest group, private chat, matched 0 of 4.
The separate database tests cover private ingestion and withdrawal. The
seven-day worker simulation produced seven briefs, seven decision notices
and fourteen requested reminders without duplicate delivery. These are
regression observations, not evidence of answer quality or live performance.

#### Source support and recovery

Searchable means an authorized search can use the existing record. A reference
points to a separately controlled record; a live check needs the original source.
These are upper bounds, not permission to collect. Objective links, temporary
sources and ongoing work require the relevant owner choices.

| Source | Supported use and limits |
| --- | --- |
| Telegram | Searchable scoped owner requests. Delivered replies can anchor a follow-up, not prove a claim. Private interactions, unbound history and forwarded instructions are excluded from new work recording. |
| WhatsApp | Private owner search under the current link and permissions. Opted-in work follows the verified enrollment. Handoffs and temporary sources are session-bound. No general import of private dialogue into work. |
| Owner notes, facts, commitments, summaries and saved objectives | Searchable within their existing permissions. Objectives reference promises, jobs, approvals and files; a summary is not independent proof. |
| Workspace files | Searchable; an exact version can be referenced until edited or removed. No second file copy. |
| Connected mail, calendars, documents, feeds and other indexed events | Searchable where already imported and allowed. Current state needs a live check. Unindexed connector responses, remote tools and searches are live only. |
| Web | Search results are live only. Eligible public plain text can supply a time-limited historical excerpt. Signed links, credentials and unreviewed results are excluded. |
| Attachments, images, audio and screen captures | Existing permitted descriptions and extracted text can be searchable. Original files use their native references and lifetimes. No new generic capture of private media or raw screen or audio data. |
| Drafts, generated media, reports and workbench outputs | Reference only where the original store provides a link. Otherwise reopen through the original app. |
| Settings, available tools, account permissions and volatile values | Live only for current answers and actions. Secrets are excluded. |
| Alerts, reminders, scheduled and background runs, approvals, actions and deliveries | Check the authoritative status or receipt. No replay from trace text, model notes, tool arguments or temporary page cursors. |

For a selected objective the scoped reader keeps up to 16 recent operation
references. It checks decisions and receipts together when reopening work,
including after a restart. Missing or expired records cannot confirm success.
An action can succeed even if the answer never arrives. An unanswered question
is not consent, and a receipt never finishes the objective by itself. An
interrupted write without confirmation needs review, not an automatic resend.
Forgetting the objective removes the links, not the execution records.

Reply **Why did you use this?** to a recent answer or open
its decision trace to see which sources were included and why. This describes
available context, not private reasoning. Use Memory & Context to remove a
temporary source. A failed scoped answer is not resent from a saved copy that
might now be out of date.

Conversation focus no longer defaults to the first open promise. A unique
named match, or a continuation of a still-visible match, can supply the
reference. A delivery in a different chat is not a valid reply target.

For brief messages and short English labels a local word table can suggest
a topic when there is no exact match. This is a search hint, not an item
identifier or send target. The hint is dropped on a tie, a missing label or
an expired continuation. Word associations can be wrong. This fallback uses
about 1 MiB of static data, not personal embeddings, a runtime download or a
provider call. It works independently of vector search. The packaged
`focus_words.LICENSE` credits the source; `scripts/build_focus_words.py`
reproduces the table. Without it, exact matching remains available.

**Saved objectives** require ongoing work. Ordinary questions do not create
objectives. Use Tasks or request a change in the original private chat. The panel is the owner's management view;
a chat can only inspect its own work. A revision conflict requires a fresh
review. The sealed working set holds up to five recent objectives and eight
reply references per conversation. Automatic selection expires after a day;
an older reply must still match a delivered reference and an eligible item.

A matching project name can switch away from a previous
selection. A verified reply stays with its original work. A comparison can
include up to three matching active or waiting objectives from the same
conversation, with up to four recent linked owner messages from the last
day. Aether asks for a narrower choice if the comparison does not fit.
Follow-up work inspections for a named project, comparison or quoted reply
stay within those records at the same revisions. A general request can still
list other work in this conversation. An empty follow-up search means no
additional records were found, not that the earlier context is absent.
Aether checks all included revisions before delivery. A comparison does not
select a project, apply a method or attach an action to any of them.

The work record is not a queue. References to promises, background jobs,
approvals and files neither copy their contents nor extend their lifetime.
Saving or finishing work never schedules or authorizes an action. Cancelling
keeps the record and does not reverse effects. Forgetting removes the record,
clears temporary context and stops pending reply retries; separate messages,
linked records, approvals, receipts and backups may remain. The authenticated
panel can inspect, cancel and forget existing work even with collection off.

**Output review** is part of ongoing work. Tasks
keeps up to eight named outputs per objective and eight versions per output.
An original text draft (up to 8 KiB of UTF-8) lives inside the encrypted work
record. On a panel objective the owner may instead reference an accessible
generated or edited image or video (up to 16 MiB), or a completed text job
(up to 64 KiB sealed). The picker checks the latest 30 records of each type.
Files and job results stay in their original stores. A missing, changed or
unconfirmed source blocks review and export. Chat can propose a draft or
revision for owner approval in the original conversation. It sees names and
revision requests, not stored draft bodies. Chat outputs and references become
unavailable when memory access changes.

Open versions side by side in Tasks. Selecting an older version preserves
history; the next revision branches from that selection. Requesting changes
blocks downloads until a replacement or another selection, without starting a
job. Review the selected version and approve a download to this browser only.
The server rechecks the exact bytes, destination, source access and objective
revision. A review cannot be reused after a change or download. If interrupted,
check the browser before reviewing again. No recipient or external send is
authorized. Removing an output deletes its versions and request, not original
sources, separate approvals, backups or downloaded copies. Forgetting the
objective also removes its outputs. Removing outputs remains available while
collection is off.

**Private handoffs** require the handoff choice or higher. Open an
active or waiting objective in Tasks and choose **Prepare handoff**. Start a
private conversation on each enrolled chat first. Choose another verified
owner chat, review the objective alone or with one selected text draft (1,800
UTF-8 bytes total), and allow access for 15 minutes. Only include original
text you intend to share. A pending revision request blocks sharing that draft.
Titles, other versions, progress, chat history, imported messages, files, job
results, approvals and tools are not included.

Copy the reference over a secure connection and paste it in the chosen private
Telegram or WhatsApp chat. In WhatsApp Message yourself, prefix the
reference with `/a ` as for other requests. Nothing is pushed to other chats. The reference
alone displays the reviewed text without a model call. Append a question to
ask the current model for a suggestion. Use the reference each time, without
quoting, forwarding or attaching files. This does not move conversation focus,
create a new profile or save edits. Review and save revisions in Tasks.

Tasks shows the destination, scope and expiry. Choose **Remove handoff** to
end access, then **Select** to return to the original work. Editing the work,
changing memory access, unlinking or restarting also ends access. The sealed
reference stays in the objective until removed or replaced by a work change.
The receiving chat cannot list linked objectives. Aether keeps an inbound
receipt, not a searchable exchange, model trace or queued answer. Revocation
cannot retract text already transmitted, including copies kept by the clipboard,
messaging service, device notifications or model provider.

Tool results are typed (`src/aether/tools/result.py`): `ok`, `empty`, `refused`,
`pending`, `unavailable` or `error`, plus the plain sentence the model reads. Code
branches on the status; the model never sees a token, and the trace records it beside
the ruling.

Native tools live in `src/aether/agent/tools.py`:

- memory search and entity notes
- alerts, reminders and scheduling
- screen-capture requests
- media lookup and sharing
- image generation and video edits
- config reads and writes
- workspace reads and writes
- web fetch and search
- traces and audit verification

### Authorization

| File | Role |
| --- | --- |
| `src/aether/authz/policy.py` | Classifies each call |
| `src/aether/authz/approvals.py` | Parks calls and carries out a fresh decision |
| `src/aether/authz/audit.py` | Appends a hash-chained record and verifies the chain |

### Connectors and providers

`src/aether/connectors/mcp_host.py` runs MCP servers over stdio or HTTP and exposes their
tools. `registry.py` is the single flat namespace the model sees. Native tools, direct
provider tools, and MCP tools all route through it.

`src/aether/providers/` holds the direct app integrations: Google (Gmail, Calendar,
Drive, Docs), GitHub, and LinkedIn. Each declares its tools, their effect (`read`,
`write`, or `destructive`), its OAuth scopes, and its poll. Tokens live in their own
encrypted store under a separate keyring.

### Memory

| File | Role |
| --- | --- |
| `events.py` | Deduplicated events with encryption and an audit trail |
| `entities.py` | Resolves people across handles |
| `vectors.py` | Stores embeddings for semantic recall |
| `salience.py` | Scores what is worth mentioning |
| `context.py` | Assembles the prompt context |
| `views.py` | Structured views read off the resident index |
| `focus.py` | One sealed working set per chat |
| `conversation.py` | Selects a recent or recovered subject before retrieval |
| `chat/discussions.py` | Indexes delivered pairs for private, bounded topic recovery |
| `memory/topic_state.py` | Stores sealed source-linked topics and computes local semantic matches |
| `memory/coordinator.py` | Allocates room for references, complete update blocks and recent dialogue |
| `memory/topic_review.py` | Revalidates opt-in work previews and exposes only change versions to work review |
| `memory/discussions.py` | Validates annotations and reconstructs discussion state from available sources |
| `recall.py` | Scoped objective, conversation and source lookup for owner turns |
| `work.py` | Owner-confirmed objectives and revision checks, independent of job execution |
| `conclusions.py` | Caches state-of-now answers with `as_of` and `valid_until` |
| `deliveries.py` | Records every outbound send attempt |
| `held_notes.py` | Keeps unprompted notes held for quiet hours until they are sent |

All of these live in `src/aether/memory/`.

#### Write-time enrichment

Enrichment runs inside `events.py`:

- **Deterministic floor.** `enrich.py` raises urgency on its own words (ASAP, urgent,
  "within N hours", "by EOD", deadline) before anything is written, so an urgent mail is
  never invisible while a classifier is queued or absent.
- **Model enrichment.** With `memory.enrichment` on, one cheap model turn adds urgency,
  `needs_reply`, action type, deadline phrases, commitments, and a one-line summary. The
  deterministic `normalize_deadline` turns the phrases into absolute instants against
  the event's own time and `memory.default_timezone`.
- **Identity linking.** Every address is linked to an identity through the blind index,
  and an owner address renders "(your other address)".

The enrichment lands in the same sealed `meta_enc`, and the resident index decodes it
once, at load. `views.py` reads the structured views off that index:

- `pending_attention`: urgency descending, deadline ascending, then recency
- open commitments, ordered by due time
- an entity timeline, using the index's `by_entity` map

#### Private conversation boundaries

`scope.py` separates who can see a conversation from who may authorize an
operation (`origin.py`). The receiving connector verifies the owner and private
conversation. A display name, message text, quoted instruction or saved
approval cannot establish that identity. Telegram uses the configured
owner, private destination and bot credential binding. WhatsApp additionally
checks its account, linked device, live generation and permission revision.

| Input or destination | Visibility |
| --- | --- |
| Transcript, recent attachment, focus, query rewrite, state answer and retry history | Same verified owner conversation only. Legacy rows without a binding are not assigned to a chat. |
| Chat events, files, search chunks, activity details and pending requests | Filter before model use, including direct lookups and the vector-only fallback. Shared summary and enrichment jobs skip private chat input. |
| Workspace, approved profile and connected owner sources | Existing owner-wide inputs, not a copy of other chats. Anonymous jobs do not inherit an owner message or a chat transcript. |
| WhatsApp private recall | Owner transcript scoped to the enrolled link under shared memory controls. Imported messages remain on the native authorized path. No shared index, focus or provider retry history. |
| Replies, approval cards, delayed sends and quiet-hour notes | Check the original destination again before sending. Owner-wide notifications can still go to verified owner endpoints. |

The automatic upgrade adds nullable keyed tokens to `chat_messages` and
`memory_chunks`. Payloads stay encrypted. Older private rows remain available
for owner inspection where supported; credentials rotated to a different
binding start with fresh conversation context. Do not downgrade to an older
reader that ignores these boundaries. Isolation does not erase stored records,
undo completed actions or retract data already sent to a provider.

#### Owner uploads

A confirmed owner upload uses the encrypted media store and a scoped file event.
The panel and both private owner channels can open stored owner uploads.
Cross-channel search uses file content and separate file references, excluding
the original request and chat history. Within WhatsApp, direct replies follow the
owner, account, chat and enrolled link, not the rotating socket generation or
permission counter. The current live guard still verifies access. Memory revision
changes that affect access prevent reuse of older context. Profile-only edits
retain the earliest eligible owner upload revision in the memory access row.
A privacy change or invalidation resets that boundary. Upgrades begin at the
current revision because the reason for earlier changes is unknown. Telegram keeps its existing
account-bound scope. The same bytes in the same file scope reuse the blob.

Conversation retrieval checks up to 16 recent visible uploads in the resident
event index, rebuilt from PostgreSQL at startup. The current message or selected
reply takes precedence over filename, prior exchange and content matches. Both
chats can search older scoped uploads through encrypted passage indexes. Explicit
comparisons share a bounded evidence budget across their selected files.

A personal question can resolve a single label in extracted text, including
visible image text and saved transcripts. Search considers the entire saved
transcript before selecting bounded excerpts. The request planner can supply up
to three alternate labels. WhatsApp can resolve a return request alongside
conversation selection or ask the planner about the current message alone.
Search phrases are leads only. An explicit delivery request lets the model
propose returning a file to the requester through the normal authorization
and destination checks. A correction alone can prompt a new lookup.

Targeted file searches check the encrypted upload archive in pages. They
combine filename and content matches with optional embeddings from all
eligible upload chunks, including those outside the in-memory vector cache.
Equivalent phrases share one embedding batch. If embeddings are unavailable,
word and filename searches still work. Contact originals remain bound to
their authorized source messages.

For standalone content questions the planner keeps the owner's subject alongside
alternate labels, even when the request also concerns commitments or priorities.
An inferred recent file is reconsidered for a named subject. Explicit quotes
and comparisons keep their original bindings. On a miss, an unconstrained
query can retry individual subject words shared with the planner. These
partial matches are leads for verification and cannot trigger an automatic
image read. A related exchange alone cannot turn a standalone information
request into a question about past sources.
If the initial search finds one owner image and no competing file, a complete
subject or alternate label in its saved excerpt can trigger a fresh visual read.
This uses the existing permission checks and sends the original, the question
and the local date to the configured vision provider. It can incur a model
charge. A filename or similarity score alone cannot trigger this automatic read.

When permitted, a search for earlier work can follow references from the
current conversation's archived exchanges and encrypted decision records.
New action records distinguish files present before a tool round, files
inspected in earlier rounds and validated file inputs. An approval must
have executed to count as a completed action. These references cannot
reopen a deleted or inaccessible file. A file appearing alongside a
decision does not establish that its contents were used. Older decisions
without references cannot establish that connection retroactively.
A separate model check can reject unsupported attribution in a reply or
attachment note. A neutral caption goes through validation and policy again.
The owner must request delivery in the current message. A text reply cannot
stand in for a successful attachment receipt.
The model is asked to cite the file, preserve exact values and clarify conflicts.
For a personal lookup, the file selector can use a confirmed full name or an
older multi-part Name entry. It searches for the field and the name together
and favors same-line matches in either name order. The name alone cannot
select a document. Repeating a question can reopen file search after an earlier
miss. Within a turn, file search passes trusted owner references directly to
inspection. Contact attachments retain their separate message checks. A
successful read of one resolved owner file can carry its reference into a
follow-up. Passage ranking favors coverage of distinct terms across pages.

Unrecognized image text, missing transcripts and discarded originals can still
limit answers.

WhatsApp exchanges keep the source message references, not raw files or
file-derived answers. Telegram keeps the references alongside the delivered
reply in its encrypted transcript. They are only read in the same chat and
older replies without them remain usable. Follow-ups recheck file access,
then use the latest
matching row selection when the requested column changes. Overlapping excerpts
favor distinct matches across the document. The answer verifier can use file
text present in the current model input, not the filename or earlier caption.

#### Conversation-aware search

Aether resolves the current subject before searching other apps. A new file or
explicit reply takes priority. Short follow-ups can reuse an earlier file even
when the question shares no words with its description. The model receives the
file type separately from the saved analysis. If that source is gone, Aether
asks for it rather than selecting a different file. Conversation references
are not new instructions, approval targets or evidence of current facts.

Telegram rebuilds subjects from up to 20 encrypted transcript rows
in the same verified chat. Successful replies carry the exchange, subject and
reply references. A failed delivery does not advance the subject. WhatsApp
uses an eight-exchange private window. When history is permitted, semantic
selection can refill it from encrypted text exchanges and file references after
a reconnect. Exact WhatsApp source references are checked against PostgreSQL
in the current upload scope, even outside the recent index. A missing source
cannot contribute its archived question. A failed selector cannot silently
choose an archived thread.

With history allowed, a delivered pair can update one encrypted record in
`discussion_topics` before the chat window rolls over. Each source receives
an opaque topic token. The projection holds an extractive owner recap, current
statements, source positions and search terms. It is bound to the chat, topic
and latest delivery. Losing or changing either half invalidates the projection;
a late refresh cannot restore it. File episodes retain source positions and terms from owner questions, not
file extracts. New Telegram uploads carry a keyed message lookup
token, separate from deduplication. Matching rechecks the decrypted scope,
message and permission revision. Earlier files keep their recent lookup path. A failed projection never rolls back an otherwise valid delivery.

Background maintenance revisits up to 32 unindexed deliveries per pass and
computes semantic hints from the bundled English word vectors for recent
recaps, locally, without a provider call. Matching combines word overlap,
vector proximity and recency. It scans encrypted topic pages under a time
budget, not an unlimited prompt or a guaranteed exhaustive search. Other
languages can use text matches and the configured reasoning model. Separately,
a local background task indexes up to 2,048 recent
outgoing rows for the active chat. It keeps row IDs, flags and process-local
hashes, not plaintext or model-generated profiles. On a cold start or missed
update the next eligible turn refreshes the index. Word overlap, recent subjects
and saved file links nominate candidates. The index is not a source: Aether
reopens encrypted pairs, checks scope and filters missing uploads before model
selection. This is bounded retrieval, not exhaustive semantic search. Explicit
discussion search reads matching ordinary pairs only, not file turns. It uses
the same owner-only guard as conversation search and never runs in a background
job or bypasses the scoped work reader. Date filters belong to transcript search.

The ordinary reply can include an optional discussion update. Aether keeps
only verbatim owner excerpts for decisions, constraints, preferences, corrections,
relationships and open questions. A correction can supersede only numbered
statements from that subject; unrelated claims remain. It validates result labels against the delivered text,
recognizes simple lists even without an update, and binds exclusions and
question resolutions to the prior exchange and displayed positions. At read
time it folds the selected episodes in order. A newer list has its own numbering.
Labels are context, not verified facts, a permission change or a monitoring
request. Proposals are not shown in tool traces. File discussions use source
references instead of ordinary annotations. The model uses the existing
interfaces: select focus with the resolver, recall via discussion search,
request paired excerpts with `episodes`, propose updates on delivery, and
reopen evidence with the authorized file or document reader. No model gets
direct database writes or access to another private chat.

With handoff consent the authenticated owner can review a bounded text-only
recap in Tasks. Confirmation rechecks the chat session, topic version and
access revision. Saving creates a separate editable panel objective; deletion
of the transcript invalidates its source link but not this owner-approved copy.
Sharing requires its own short-lived reviewed handoff. The attention queue
can compare version numbers for linked work, not read the private thread or
silently update the objective. Redirecting the objective removes the link.

Without a new file or direct reply, the configured reasoning model resolves
references before lexical matching. It gets the current message and up to eight
candidate subjects with bounded requests, delivered reply excerpts, file types
and matching words, not file extracts. A list in a reply identifies what to
filter or exclude, not proof of authenticity or availability. A direct reply
can supply the missing object of the last clarification without restarting the
earlier request. No previous turn is permission to act.

The selector has no tools. After a ten-second timeout it can retry once
with shorter candidates and the same numbering for up to five seconds. It can continue a subject,
compare two, start a new one, request file inspection or flag ambiguity. Invalid
choices cannot open an arbitrary file. For an unambiguous local detail check,
Aether binds the read to the selected original, runs the normal policy and audit
checks, and supplies the result once. An unavailable, mismatched or unreadable
reference is not proof that the original was deleted. If the selector is unavailable, local
matching can still use the live window, not restored WhatsApp pairs.

The ordinary prompt adjusts dialogue to the available message slots and estimated
token budget, with space for short
excerpts of older owner messages on the selected subject. Newer corrections
take precedence. A local file follow-up skips general background search. When
more evidence is needed, prior owner wording can narrow automatic retrieval;
explicit searches remain available. Subject links do not enter the shared
rewrite cache. Topic snapshots follow source deletion automatically.

With `memory.query_pipeline` enabled, keyword and optional semantic retrieval
share that topic. For each turn Aether considers up to 100 recent in-memory
records and directly matching indexed records. It can follow one link through
a shared project, repository, issue key or document URL. A shared person needs
a matching topic term as well. Matches retain their sources and timestamps;
they suggest context, not a confirmed relationship or proof of current status.
No separate graph database, persistent relationship rows or extra model call
are needed to select these links. This cannot find information the connectors
have not supplied. A fresh check still uses a connected app when available.

#### Weekly conversation sessions

The ordinary owner chat path groups eligible `chat_messages` by the Monday
of their local calendar week (`memory.default_timezone`). This is a logical
view, not an expiry policy. Changing the time zone changes the grouping.
Incoming Telegram rows use the platform send time when available;
older rows and outgoing replies use recording time. There is no weekly job,
summary, duplicate transcript or model call at the boundary.

The recent window crosses weeks: up to four exchanges (one for a greeting),
eight messages and roughly 6,000 characters, reduced when other inputs need
space. A long last exchange is excerpted. The current request and explicit
quote stay separate. Automatic memory retrieval, the optional scoped work
allocator and the separate WhatsApp path keep their own rules.

With unrestricted memory, verified WhatsApp owner turns automatically use
`chat_messages`. The archive key binds the account, owner, private chat, link
and memory revision. The live guard still checks the current generation and
permission. Ordinary delivered text pairs are saved together. Quoted turns,
file results and imported WhatsApp lookups are excluded. Optional normalized
question embeddings are sealed in the request, never in the global index.
Discussion questions and short continuations can retrieve earlier excerpts
before the answer. When history access is permitted, up to eight recent saved
pairs can fill gaps in the live window for semantic selection across reconnects.
Only selected exchanges enter the answering dialogue. Restored exchanges never
restore command or approval targets. A delivered file turn stores only a
bounded question or upload marker, subject and clarification state, and scoped
source references in one encrypted outgoing row with empty searchable text.
Restoring it never restores quoted text, the generated answer or delivery IDs.
Explicit conversation search uses the same
filters as Telegram. The generic recent-message reader excludes
WhatsApp. Deleting the owner archive covers all links including retired ones.

Independently, WhatsApp keeps up to eight delivered exchanges in the current connection. Each includes the request and reply IDs, bounded
text, quote attribution and separate labels for available app background and
successful reads. A direct reply follows the linked exchanges. Otherwise the
window favors the latest three exchanges and the start of the selected topic,
falling back to topic overlap and recency. It drops whole older exchanges to fit the prompt.
Reconnecting, permission changes and owner history invalidation clear the live
window. Edits and revocations in other chats invalidate in-flight reads without
erasing that window.

When a WhatsApp turn has a quote or prior conversation but no active file
inspection tool or identified need for an outside lookup, the first offer lets
the model answer, clarify or request the full tools. The last option starts a
normal proposal round with the same history, preferences and time. A routing
proposal cannot run an action. Both calls count toward usage and share the
turn timeout. No extra model call is needed for a direct answer.

On an owner turn, `memory_search` accepts `source` (`auto`, `memory` or
`conversation`). Automatic lookup routes chat questions to the transcript and
can fall back to it after a general memory miss. Explicit chat filters never
fall back to unrestricted results. Supply a topic, a double-quoted phrase,
or just `start` or `end`. Date bounds include both calendar days; timestamp
ranges include the start and exclude the end. Offset-free times are local.
“Last week” means the previous Monday through Sunday, not a rolling seven days.

`chat/ws.py` streams time-filtered rows in batches within the verified chat.
`chat/search.py` ranks by term matches, exact wording and, when available,
semantic matches to already indexed incoming messages. Replies are searched
locally by wording, not sent to an embedding service. Chronological and date-only
lookups can stop early; undated topic searches may scan the entire scoped archive.
Results include up to five matching exchanges by default (maximum ten), with
one linked counterpart inside the same window, in about 4,000 characters.
An orphaned reply is not a search result. Excerpts are references, not permission
to act or confirmation of a current fact. Forgetting a verified exchange removes
both sides from the transcript. Older unbound history remains excluded.

#### Query-time retrieval

Retrieval is one pipeline, controlled by `memory.query_pipeline`. It is **on by
default** since the golden-set evaluation cleared it (see `docs/evaluation.md`);
setting it `false` falls back to the previous vector-only recall.

1. **Route** (`query.py`). Rules route the question first.
   - A resolved reference ("send it", "send then", "the sender", "the assignment") reads
     the focus object and skips search.
   - Attention, commitment, person, document, fact, and open-recall routes carry
     `{time_range, entities, source, doc_ref, urgency_min}`.
   - Short or anaphoric questions are rewritten into at most three keyword queries,
     cached by normalized message and focus hash.
2. **Search lexically** (`lexical.py`). An in-memory BM25 index (k1 1.2, b 0.75) over the
   same sealed chunks, with field boosts (subject and filename x3, sender name x2,
   context header x1), an exact-phrase boost, and typo tolerance over the token
   vocabulary. It never writes. A listener on the one chunk writer keeps it current, and
   a restart rebuilds it from the sealed rows. The resident set is bounded by
   `memory.hot_chunks`; older chunks remain reachable through the vector path, which
   scans the sealed rows.
3. **Fuse and select** (`retrieve.py`). Combine lists by reciprocal rank (k 60).
   Check the requested source, period, filename, page, media type and subject
   before applying bounded recency, entity, urgency and salience bonuses.
   A paraphrase without shared subject words must clear a separate similarity
   threshold. With `memory.query_rerank` on, a scoring model can reject all
   results or reorder close or uncertain matches. Only surviving matches can
   bring in related app records, one hop at most. A topic-specific recap must
   trace entirely to direct matches. Ranking has at most six seconds,
   less when scoped recall needs time to finish. Timeouts, invalid rankings
   and missing models leave the original order intact. The new
   order supplies relevance scores for MMR (lambda 0.7), followed by a per-event
   cap and neighbour expansion. Nothing clearing the gate returns an explicit
   "no relevant memory" block the model must say out loud.
4. **Verify** (`verify.py`). Checks the finished reply: cited ids must exist in the pack,
   quoted text must appear in the cited chunk, and dates and numbers are checked. One
   regeneration with feedback runs first. Then a deterministic repair marks an
   unsourced quote and adds a single hedge for unchecked details.

The pack cites every chunk as `[E123 | mail | from Name <addr> | date]`, carries the
owner's own addresses, stays inside `memory.pack_token_budget`, and states plainly when
semantic search is unavailable instead of silently narrowing.

`memory_search` is the same pipeline as a model tool, capped at `memory.max_search_rounds`
calls per turn. The golden set in `tests/eval_golden.py` runs offline in CI and gates on
recall@5, MRR, route accuracy, abstain precision and recall, and claim support.

#### Inspection and forgetting

`control.py` owns the owner's read of memory and the only way anything leaves it.

- `MemoryControl.overview/items/claims` feed the panel's **Memory & Context** page:
  resident counts, the newest remembered items (searchable through the same lexical
  index retrieval uses), and the active claims, open promises and newest summaries.
  Every sentence is authored by the backend; no id, event kind or raw timestamp is
  rendered.
- `MemoryControl.forget_event` deletes one event's sealed row and its chunks, drops it
  from the resident and lexical indexes in the same breath, cancels the commitments it
  produced, supersedes the claims it supported, and writes a tombstone in
  `forgotten_events` (keyed blind tokens) so the next poll cannot store the same
  message again. `forget_fact`, `forget_commitment` and `forget_summary` end one claim,
  promise or summary. Every action is audited as `memory.forget`.
- The chat tool `memory_forget` rides the same control. Its provenance gate is the
  alert boundary exactly: only the user's own words (`forget_origin` in the loop) may
  ask for it, so an instruction inside an email can never delete memory.
- A forgotten item is gone from Aether's own store. Provider history, backups and WAL
  may still hold old copies until they expire, and the tombstone is permanent — there
  is no un-forget.

#### The evaluation

`tests/eval_ablation.py` runs the golden set as two arms: lexical plus structured, then
lexical plus structured plus the optional vector signal, split by question shape, with
p50/p95 latency, peak index memory and an unsupported-claim rate. The embedding
decision rule lives in `memory.embedding_min_paraphrase_gain` and is enforced by
`tests/test_eval_ablation.py`: the vector arm must raise paraphrase recall@5 by the
configured margin without breaking `memory.retrieve_latency_p95_ms`. The measured
numbers and the decisions they justify live in `docs/evaluation.md`. The vector path
stays behind `llm.embedding_model`; it is removed only on a clear negative.

#### Deliveries

`deliveries.py` records every outbound send attempt (queued, sent, failed, abandoned).
The body, message id, and error are sealed. A failed send is a code concern, not a model
one: the loop re-delivers the exact words once by code, then abandons the row. The
failure is recorded as an event for the panel, but it is filtered out of the model's
observations, so a delivery hiccup can never trigger a turn or read as a fresh request.

`inbound.py` carries the one-terminal-outcome ledger: each message the user sends is
`received`, then `answered` (with the outbound message id), `failed` or `expired`. A
blank or placeholder model reply makes the inbound `failed` and the user hears one short
notice — it is never left looking unanswered for a later tick to pick up. A message still
`received` past ten minutes is never auto-answered; it gets at most one "still want
this?" check. Only keyed blind tokens and the status word are plaintext; the failure
reason and the outbound id are sealed.

A delivered message or approval card settles the incoming message even if the
model adds no text. When the model proposes a final reply on its own after a
pending, partial or unconfirmed result, the loop records the refusal and stops
without requesting another completion. Only the existing approval card or the
status notice reaches the owner, never an unsupported claim of success. A reply
proposed alongside another action must still wait for the other results.

Any string leaving for a person passes one outbound guard first (`outbound.py`): blank,
whitespace-only and bare placeholders (`[empty]`, `<empty>`, `None`, ...) are refused at
the channel layer and never stored, traced or recalled.

With local continuity available and enabled, up to four recent owner messages
from the last day can supply context in the same conversation even without
matching words. They share the existing context budget. This does not broaden
a tool search or automatically select an objective.
A quoted reply or selected objective narrows that scope. An earlier
standalone draft can supply wording only while its delivery reference and
access revision still match. A previous report can be quoted but does not
verify live state or authorize action. Reports can supply inputs to explicit
equations without verifying the same figures elsewhere in a reply.
For a conversational follow-up without a live request or external results,
visible owner figures and dates can support uncited details even if the
request shares no keywords. Clock readings are checked as whole values.
The model is asked to respect audience restrictions, but this is not a
redaction filter. Review drafts before sharing them.
When checking a reported time, Aether compares the whole clock reading,
including AM or PM. Equivalent 12-hour and 24-hour times can match, but a
count alone cannot confirm a time. When a conversion is unsupported the
existing repair step can keep the owner’s wording instead. This checks a
reported time, not the date or whether an external deadline is still active.

Whole-number calculations (including exact division) and
same-day clock differences can be checked against visible owner inputs.
For sums and differences with multiple whole numbers, every input must
be supported and the entire expression must balance.
Verified intermediate results may feed later equations with the same
citations, not unrelated claims. If a separate closing line repeats a
calculated value without support, the agent can omit that line and
recheck the remaining working before delivery. If an itemized answer repeats
reported amounts, the agent can return just the checked equation rather
than present those amounts as current facts. This does not verify a live balance.
If a repair gives only successive operations, the next input and original
final value can supply proposed results. Every equation must still pass
the same source and arithmetic checks before delivery.
For a concise count without a displayed equation, the existing answer repair
step can supply bounded arithmetic, including rounding a division up. The
check applies only to that occurrence in the unchanged answer, not to live
lookups or external sources. It does not validate units, choice of operands
or the meaning of a number.

#### Workspace

`src/aether/workspace/` is a separate, smaller Markdown layer for identity, tone,
preferences, and curated memory. It is not the event store.

**Personal introduction.** The private chat loop owns [setup](../quickstart.md#your-first-conversation),
not a model tool. Old pending `BOOTSTRAP.md` rows count as unoffered. The encrypted
row now tracks progress, skips, conversation binding, memory revision and expiry;
it is never part of model context or search. A delivered question is armed by its
receipt. A missing row means finished or declined. Only an explicit restart can
reopen it. A paused introduction uses the ordinary request planner to recognize a
request to resume. No background job revisits it.

Both Telegram and WhatsApp support setup in a verified private owner chat.
Existing users can reopen it explicitly to add missing details. The encrypted
profile keeps preferred and full names separate and can store occupation,
organization, focus, projects, interests, location, time zone, language, tone
and standing instructions.

During first contact or an active question, a bounded, tool-free reasoning call
interprets the current text and proposes conversational wording. It sees the
missing field names, not inbox data or past messages. A task still goes through
normal planning and authorization. Direct answers must be exact spans of the
owner's message, pass the profile checks and fill missing fields. If some
fields are exact and others are paraphrased, one retry within the original
deadline can correct only the paraphrased fields. Misinterpretation
is possible; check **Memory & Context**. Progress and new entries commit together
under the workspace lock and profile revision guard. Replies and setup answers
handled at ingress bypass ordinary event and transcript storage. No app connection,
permission, schedule or memory setting changes as a result.

[Dots](https://developers.openai.com/codex/dots/getting-started) and
[Duet](https://support.claude.com/en/articles/17631495-getting-started-with-claude-duet)
inspired the task-first introduction and reuse of existing preferences. Aether
doesn't scan connected apps to build the profile.

To try a synthetic conversation with Gemini, export `GEMINI_API_KEY` (optionally
`G1` through `G4`). Create a fresh `aether_scratch_intro_live` database, run
`python tests/eval_introduction.py`, then drop that scratch database even on failure.
Use a new scratch database for `--alternate`. Only the model is remote. This check
uses fake delivery and a new loop for every message, not a real messaging account.

**Correcting standing knowledge.** Open Memory & Context to see profile entries,
suggestions and recent claims with their available source descriptions. Edit or
remove an entry, dismiss a suggestion, or correct a claim in your own words.
When replacing an existing preference, select that entry. Refresh after a
conflicting edit. These controls remain available while personalization is paused.
In a verified, unrestricted owner chat that supports profile edits, send
`/profile Tone: concise` to set or replace the named preference. Use the same
label and a colon followed by a space. For free-form entries or ambiguous
matches, use the panel. A request for one reply is not a profile edit.

Current instructions take priority over selected work constraints, which take
priority over profile defaults. Only the owner can confirm suggestions. Extracted
claims, including those from previously trusted sources, do not supply instructions,
identity or permission. Older claims without a verified origin need review. General
notes written by the agent are searchable data, not automatic profile instructions.
No extra model call or automatic learning from old conversations is enabled.

A correction closes the old value and records its replacement in the encrypted
workspace. Original sources, superseded entries, execution records and copies
already sent may remain. Remove the source separately to forget it. Exact retired
entries are blocked on restore; review older exports before importing them.
Corrections stop queued answers and withdraw earlier generated replies from
context because those replies may reflect the old profile. They do not cancel
work or rewrite confirmed progress. Source-backed briefs are assembled on demand.

### Thread summaries and reviewed methods

The summary worker checks the latest 400 records. A thread refresh uses at most
80 eligible original records, not its last summary. It compares source IDs with
the newest covered event, then replaces the encrypted summary only if the
version it read is still current. Forgetting a source removes dependent
summaries. Forgetting just a summary suppresses regeneration for that period.
Recent thread summaries and their source labels appear in **Memory & Context**.
Use the original records for exact values, not a summary.

**Learning from saved work** requires the learning choice or higher. It keeps up to eight distinct confirmed results per objective,
linked to their original work revisions. Two within 30 days can suggest a
checklist in **Tasks**. Drafts are calculated on demand, not stored separately.
Dismissal mutes the suggestion for that objective. Redirecting it clears the
checklist history and method versions. Nothing rewrites the workspace.

The owner can edit purpose, steps, checks, exclusions and scope before
accepting, restore the previous version, or remove both. The default scope is
one objective. Broader reuse requires identical, nonempty success criteria in
the same conversation. Only a single matching active or completed objective qualifies. A scoped
keyed token limits lookup to explicitly shared guides. A selected active objective's own
method takes precedence. Current instructions and constraints override methods.
A method is planning context, never evidence, a tool grant, a job or permission
to act. Forgetting the work also removes its guide, not external copies, prior
approval records or execution history.

### Media

`media_blobs` remains the original catalogue. Above 1 MiB new originals use sealed
pieces and an authenticated manifest. Earlier single-envelope originals remain
readable. Panel downloads support single byte ranges. Connectors and providers
still accept whole files and enforce their own transfer limits.

Leased PostgreSQL jobs build encrypted previews, passage locations and search
data after intake. Missing Python readers fail startup. Decoding uses short-lived
subprocesses with time and output limits, plus Linux memory and CPU limits.
The worker uses the existing background budget; no extra service, model call or
system multimedia installation is needed. The media quota counts original bytes,
not indexes, database overhead or backups. Allow disk headroom. Pinning blocks
quota eviction, not deliberate forgetting. Removing an original cascades to its
pieces, source links, analysis and jobs. Clearing library search data leaves the
original and separate conversation memory intact.

The **Files & Media** panel includes Telegram and WhatsApp owner uploads.
Mirrored chat attachments and contact files remain excluded. Search document
contents, select multiple files to compare previews,
download originals, look for visually similar images, keep files or repeat local
processing. Edited media remembers its input originals. Similarity is perceptual,
not identity recognition. Visual sampling can miss events; use a timestamp for a
closer check. Numeric summaries cover literal numeric cells including subtotals;
formulas are preserved but not executed.

`src/aether/media/` keeps shared and generated media encrypted in Postgres under a quota
with least-recently-used eviction. Quota checks serialize writers and exclude
WhatsApp owner uploads and referenced imported WhatsApp attachments. Telegram owner intake checks PNG and JPEG data in the isolated
decoder before storage. It records coarse prominent colors in the sealed event.
An upload that cannot fit stops before model perception. Upload selection checks
original IDs in one batch so deleted files cannot supply saved excerpts.
WhatsApp owner uploads commit the event and original together. A full store can leave a
text-only event, repairable by quoting the same file after space is available.
Forgetting the upload removes its linked file reminders and releases unshared,
unprotected bytes. The media service also runs image generation, fixed-operation video
editing, frame extraction, and Groq transcription.

A quoted or selected upload takes precedence over automatic work and app recall.
The reasoning model sees the type, source reference, caption and a bounded
excerpt. Video intake asks for a short overview rather than a transcript.
For a read-only question requiring a closer look or spoken evidence, the
selector can request inspection regardless of wording or language. With selected originals and an available viewer, the loop runs the ordinary authorized
read before answering, under the same timeout and audit checks. The answer
model gets the result as untrusted evidence. Other file requests can still
use the authorized inspection tool. For these detail-only follow-ups, the tool gate
limits inspection to the selected file IDs and excludes unrelated searches,
even if inspection fails. Sharing a video does not establish ownership
or why it was recorded. Speech questions can use a separate audio track extracted
locally from the recording. No track or no clear
words is not a quote. If the independent check cannot run, the video model may
still inspect the original. Sampled frames provide no speech evidence. A
successful inspection supplies evidence to the answer checker for that turn;
it does not turn a model observation into an owner-confirmed fact.

### Background work

`src/aether/proactive/` detects opportunities, claims them, budgets tokens and sandbox
time, runs skills, stores results, and records verdicts. `src/aether/skills/` holds the
discovery skills for follow-ups, research, media and preparation. The separate
draft review skill checks only approved versions. The worker is on by default;
pauses, quiet hours, budgets, source permissions and approvals still apply.

Private follow-ups use the existing enrichment reading, not a search for
first-person phrases. A promise must be supported by the new words in sent
mail from one recognized owner address. The classifier interprets conditions
and corrections within the message; open status is tracked separately.
The worker checks the latest 50 memorable events for encrypted references
to undated promises. It rechecks the source, connection, evidence and open
status on recovery and before notification. Quiet hours defer detection;
private suggestions are not copied into a later digest. A suggestion cannot
supply a reply address. Unbound older tasks do not resume as outbound work.

For new sent mail with a thread, the same classification turn can identify
an action and a possible completion, cancellation or handoff. It receives no
earlier mail. Aether reconstructs a possible match from the latest 50 events,
including ordinary replies. It checks the two most recent eligible messages
sent by the owner in that thread, their order, different message IDs, matching
sender and recipients, the same action and an object named verbatim in both.
Ambiguous or missing evidence leaves the suggestion eligible. Both messages
must remain available. The match can pause only a private suggestion; it
cannot close the promise, alter a deadline or authorize work. Memory & Context
shows the later wording. **Still open** drops the inference from the later
message's encrypted metadata, not the message. No historical backfill.

Before dispatch, including after a restart, each skill rechecks its source.
Research requires the same confirmed topic, including changes beyond the
200-character query. Document jobs require the same permitted, memorable,
uncaptioned file and the same excerpt. These checks do not grant permission
to use a tool or replace the approval check.

The same package carries commitment reminders. `path.py` reports which
urgency-scaled lead is due, and the agent writes the reminder in its own words.
The reminder turn uses the selected due items, not the general attention
view, conversation history or recent events. It can write a notice or ask a
question, not search for more information or carry out a task. The loop
keeps at most ten leads in one prompt; additional leads stay pending for
later cycles. Before sending a generated reminder it checks the batch again.
If a task was closed, the lead has changed or quiet hours now exclude part
of the batch, the old draft is withheld. The next cycle checks the remaining
items afresh. A delivery receipt covers a notice, not completion of the tasks.
Event alerts live in `src/aether/alerts/`; see
[Alerts and scheduling](#alerts-and-scheduling).

`src/aether/workbench/` routes sandbox jobs across Modal, Vercel, and a GitHub Actions
batch queue. Routing is code; the model is not consulted.

#### Delegated draft checks

With delegation enabled and `draft_review` in the worker's skills, open an
active objective in Tasks and choose **Plan draft checks**. Pick one selected text draft and
version, set a time limit of 1–72 hours, and choose one to three requirements:
include an exact phrase, exclude an exact phrase, or stay within a word count.
Phrases are case-sensitive, trimmed at the edges, and counted without overlap.
Words are separated by whitespace. A reviewed suggestion from the original
private chat only fills in the plan. Only **Start reviewed checks** in Tasks
authorizes the worker. Other methods and inputs are not supported.

The worker checks one requirement per cycle in that order. It stops at a
mismatch, an unverified result, the deadline, or the end of the list. Each
attempt counts toward any optional daily task cap, at most three per plan. A full daily
budget waits without extending the deadline. No model, sandbox, network call,
notification or approval is available to this skill. A local measurement is
verified against the selected bytes. The reservation and result commit together
in the encrypted work revision and daily counters. An interrupted transaction
can repeat local computation, not a committed charge or result. The readiness
flag is a lookup hint, not permission. This is not a retry mechanism for
external actions.

Refresh Tasks to inspect results and remaining limits. Choose review after
each check to require **Continue checks** between steps. **Pause** suspends
the work; **Resume** alone never restarts checks. Continue separately without
renewing the deadline. **Stop checks** withdraws the plan. Redirecting,
changing the input or otherwise editing work ends pending checks. A check
already committing may appear in the history. Turning off the background
worker pauses all checks and other worker tasks. Changes to memory access or
the original chat session require fresh review. Panel-originated plans can
survive a restart. Replacing a checklist, removing its draft or forgetting
the work removes the saved results; daily totals and separate records remain.
Passing checks never completes the objective or authorizes a download.

#### Private work review

Private review requires the delegation choice,
active memory permissions and the background worker. **Start private review**
in Tasks shows a queue without sending anything. Refresh to see current
changes. It covers the 32 most recently updated active or waiting objectives
created in Tasks and up to 64 linked open promises from available owner-wide
sources. It excludes chat objectives, imported chats and handoffs. Marking a
change reviewed or dismissing it hides that version without approving any
work. Snooze hides it for an hour. A second consecutive dismissal mutes the
category until unmuted. Muting only affects optional work notices.

Choose one verified private chat and save notice settings separately. At the
first eligible worker cycle from the selected local hour, the optional daily
brief groups new changes, including waiting work and completed checks.
Separate interruptions are limited to checks needing a decision or queued
with at most two hours left. A simultaneous brief includes those changes
instead of announcing them twice. The chat receives a reason to open Tasks,
not work titles, draft text, promises or counts. Details are rebuilt from
current sources in Tasks; resolved or unavailable entries disappear. There is
no model call, new polling service or delivery time guarantee.

Quiet hours, the shared daily worker notice limit and source access apply again
at release. No rendered brief is stored for retry. A missing receipt leaves an
unconfirmed entry, not an automatic resend. A reconnect or restart requires
choosing the destination again. Dated promises and changes already covered by
an alert or follow-up skill appear only in the queue. Optional worker follow-up
suggestions stay in Tasks during review. Separately requested alerts, reminders,
approvals and schedules are independent. Ordinary unsolicited notes also have a
short repeat check (128 fingerprints per process for up to two days); this is
not a guarantee of exactly-once delivery by an external service.

Turning off the worker pauses notices. **Stop and clear review** or a memory
access revision clears the sealed settings, feedback and up to 256 change
markers (64 KiB total) in the existing memory controls. When full, new notices
stop until cleared. Restarting review can show current work again. Saved work,
prior messages, daily counts and other operational records remain. Clearing
review does not cancel delegated checks; stop them separately.

### Alerts and scheduling

`src/aether/alerts/` is one model with two shapes: an **Alert** matches an inbound
event (a source, a sender, some words, an optional folded action) and a **Reminder**
fires at a time. Matching is pure code over a sealed spec; nothing in the decision is a
model call.

A separate delivery loop wakes at the next reminder or retry. Bare times such
as `815` mean the next 08:15 in the configured time zone. Explicit reminders use
the catalog sentence, respect quiet hours and skip digest batching and the event
alert cap. Chat requests for reminders are excluded from inferred commitments
and proactive follow-ups.

Delivery is deterministic. A match enqueues a sealed candidate in
`alert_notifications`, and code decides whether it is sent now, batched into a digest,
held through quiet hours, suppressed as already told or over the daily cap, or retried
after a surface failure — then the outbox records the outcome. No unprompted model turn
is needed for a notification to land. Wording is its own step: the model may phrase one
sentence from the candidate's structured fields (never the raw payload, never a tool),
and any failure falls back to the message catalog sentence. The decision to speak never
depends on that call.

Provenance is structural: the harness stamps each turn with a `TurnOrigin`
(`src/aether/origin.py`), and only the owner's own message or an approved card may
create, change or remove an alert or forget a memory. The message reference is sealed on
the row. An email can therefore never arm one, however it is worded.

`src/aether/scheduler/` persists scheduled actions and re-arms them at boot. The
`alerts` page and `/api/alerts` expose the same records for pause and removal; the old
`watches` table is a read-only compatibility view until `alerts.compat_until`.

Provider connections audit their own grants: the app card compares the scopes the app
asks for with the scopes the connection holds, names any gap in plain words, and offers
the reconnect that requests the rest. No scope URL reaches the panel.

Provider polling is at-least-once. A poll stages its cursor instead of writing it, and
the loop commits it only after the payload is durably ingested; a crash re-reads the
window, and dedup by the provider's own id makes the repeat invisible. Gmail runs two
independent schedules: the history sweep every few minutes, and a lookback reconcile
sweep hourly that fills any gap the cursor missed. Each poll records when it ran, when
it last succeeded and its consecutive failures, and the Apps card says in plain words
when a check is being retried.

---

## Data flow

### From ongoing responsibilities to a private draft

[Ongoing responsibilities](../reference/configuration.md#ongoing-responsibilities-and-private-drafts)
are encrypted separately from chat personality. They do not enable the
separate ongoing-work feature. The production background worker schedules
preparation alongside existing skills. Each responsibility gets a fingerprint
of its instructions, profile context, source choices, tool definitions and
connected accounts. Claim keys include the local six-hour window. The worker
favors less recently checked directions and revalidates access before reading
and delivering. No new process, table or model credentials are required.

The reasoning model selects reads dynamically from the eligible registry.
Only opted-in, allowed read operations are offered. The executor checks again,
including exact membership in the list of public topics and their permitted
refinements. Private content cannot expand the list. Provider definitions project visible
source fields for verification. Changed or filtered mail cannot contribute its
original text. A second, tool-free turn checks proposed work against those
excerpts and can correct or withhold it. Every citation must occur literally
in an eligible read. This is not a guarantee of truth: search snippets can
be incomplete and both turns can make mistakes.

The encrypted task plan holds the observation fingerprint, open question,
optional reassessment time, quotes and any usable output. Later checks compare
fresh observations with the most recent successful check. Identical reads
normally stay silent; a due question allows reassessment. Failed checks do not
replace a successful baseline. Previous evidence and owner feedback inform
later investigations but cannot authorize actions. A restart can recover
queued work and past findings; it does not resume a model mid-generation.

Private delivery uses the original owner account and chat keys, checking each
endpoint separately and recording individual confirmations. A lost chat does
not trigger a group broadcast. The shared version in encrypted task storage
is read by current scope and memory revision. The index contains summaries,
not draft bodies. A revision keeps the previous five versions. Changes lock the row and
check its revision so a delayed decision cannot overwrite later work. Deletion retains
only a tombstone and the observation fingerprint in the plan. Delivery history,
chat messages and separately queued approvals are independent records.

With `GEMINI_API_KEY` exported, run `python tests/eval_preparation.py` for
three simulated days plus conflicting public reports, and add `--drafts` for
private retrieval and approval requests. Only the model is remote. These
checks exercise synthetic reads, not real app authentication or delivery.
Separate database tests exercise the worker, restart, scope and approved edits.

### Personal brief and follow-through

Ask “Give me my morning brief” for a synthesis of open obligations, replies
owed to you, and relevant calendar and mail when available. “Use only saved
tasks and promises” withholds external tools for that turn. Asking to write a draft here keeps changes to
other apps off the table while allowing requested reads. In **Memory & Context**,
use **Mark done** to close the local item without changing its source. Review
possible completion evidence in **Memory** before deciding.

On a new direct text request, the configured reasoning model makes one extra
small planning call before retrieval. It sees the current request, not inbox
content. The validated plan selects context and limits tool discovery for the
whole turn, including retries. The default is read-only. A change needs a destination outside the reply,
a matching quote from the owner, and normal authorization.
Malformed plans fall back to saved context. This adds latency and model usage;
the model can misinterpret requests. Forwarded messages, isolated chats and
background ticks do not take this planning path.

Chat, Tasks and the optional waiting check share `Views.priorities`, not a
second planner database. Within the newest 50 open records, decryption and
source visibility precede ranking. Overdue and due-today items come first,
then urgent items. Up to six are shown, reserving space for a waiting reply.
The panel requires an authenticated, current memory revision and a visible
owner-wide source; it omits chat-local and unavailable sources. Chat follows
its own scope. The retrieval budget goes to commitments before other event
hits; the same source is not repeated as a flagged event. The background
worker rechecks eligibility before a generic notice and claims a local-day
key through its existing store. No second notification scheduler is needed.

**Design references.** [OpenAI Dots](https://openai.com/index/bringing-dots-to-more-people-in-chatgpt/),
[Claude Duet](https://claude.com/product/claude-duet) and the
[Gemini agent](https://blog.google/innovation-and-ai/products/gemini-app/new-gemini-agent)
describe continuous assistance, proactive review and cross-app execution.
These are public interaction patterns, not specifications of proprietary
internals. Aether already has a durable worker, encrypted memory, scoped
retrieval and approval gates. The gap was connecting them at the point of
decision: a live check could displace saved priorities, while an undated
reply could disappear behind deadlines. There is still no universal remote
browser takeover or always-on cloud runtime; the host must stay running.

**Live exercise.** With a Gemini key exported as `GEMINI_API_KEY`, run
`python tests/eval_personal.py` (append `--alternate` for paraphrases or
case names such as `brief docs` for a subset).
Optional `G1` through `G4` distribute independent cases. Only the model is
remote. Each trial uses synthetic events, isolated state, local Google tool
handlers and simulated approvals. The checks cover reply content and tool
behavior, not every possible wording, timing, real provider integration or
cross-session durability. Rerun because model answers can vary.

```mermaid
sequenceDiagram
    participant S as Surface
    participant L as Agent loop
    participant P as Policy
    participant T as Tool registry
    participant A as Audit
    participant D as Postgres

    S->>L: inbound message or event
    L->>D: store event, build context
    L->>L: model turn
    L->>P: classify proposed call
    alt allowed
        P-->>L: allow
        L->>T: execute
        T-->>L: result
    else needs approval
        P-->>L: require approval
        L->>D: store encrypted call
        L->>S: approval card
        S->>L: approve
        L->>T: execute stored call
    end
    L->>A: append decision
    A->>D: hash-chained row
    L->>S: reply
```

---

## Persistence

Migrations live in `src/aether/migrations/` and run in filename order. The runner
records each version in `schema_migrations`.

| Table group | Tables |
| --- | --- |
| Memory | `events`, `identities`, `identity_handles`, `entity_notes`, `memory_chunks`, `chat_messages` |
| Structured memory | `discussion_topics`, `commitments`, `alerts`, `alert_notifications`, `commitment_reminders`, `facts`, `summaries`, `focus`, `work_items`, `conclusions`, `deliveries` |
| Trust | `audit_log`, `pending_approvals`, `decision_traces` |
| Automation | `scheduled_actions`, `routines_legacy`, `proactive_tasks`, `daily_counters` |
| Configuration | `config_overrides`, `app_secrets` |
| Providers | `provider_connections`, `oauth_tokens`, `provider_oauth_states`, `provider_sync_state` |
| Media and workbench | `media_blobs`, `workbench_transfers`, `workbench_minutes` |
| Delivery | `processed_updates`, `inbound_messages`, `held_notes` |

Content columns are AES-256-GCM ciphertext bound to their row and column with additional
authenticated data. Plain columns carry routing metadata: ids, statuses, timestamps,
provider names, and local-day counters.

## Encryption

`src/aether/memory/crypto.py` derives a key from the base64 value in
`AETHER_ENCRYPTION_KEY`. Each encrypted value is bound to its table, column, and row id,
so a ciphertext moved to another row fails to decrypt rather than silently decoding.

Provider OAuth tokens use a separate keyring (`providers/crypto.py`). This lets you
rotate the token key without re-encrypting message history. The rotation tool is
`python -m aether.providers.rotate_tokens`.

See the [configuration reference](../reference/configuration.md#content-key-rotation) for the key
variables and rotation steps.

## Concurrency and restart behavior

- One process owns the agent loop. Turns are serialized; tool calls within a turn may
  run concurrently.
- The scheduler and background worker are separate asyncio tasks.
- Rows are written at each state transition, so a crash leaves a row that says where the
  work stopped.
- On boot, scheduled actions re-arm, running background tasks return to pending, and
  approvals keep their original expiry.
- A chat-made `llm.*` change arms an in-process restart. The server loop builds a fresh
  app without the container restarting.

## Failure behavior

| Failure | Behavior |
| --- | --- |
| MCP server fails | Logged; the rest boots |
| Provider key missing | That provider's tools are absent; the rest boots |
| LLM key missing | Chat, salience, and vision off; panel and audit work |
| Telegram conflict | Logged; the other surfaces keep working |
| Sandbox dispatch fails | Ladder falls through to the next provider |
| Sandbox job fails | Real failed result; no retry |
| Embedding call fails | Memory search says so plainly |
| Worker keeps failing | Pauses itself and sends one message |

## Where to start reading

| If you want to understand... | Read |
| --- | --- |
| Wiring | `src/aether/main.py` |
| The turn | `src/aether/agent/loop.py` |
| The gate | `src/aether/authz/policy.py` |
| Tool dispatch | `src/aether/connectors/registry.py` |
| Storage | `src/aether/memory/events.py` |
| Expected behavior of each | `tests/` |
