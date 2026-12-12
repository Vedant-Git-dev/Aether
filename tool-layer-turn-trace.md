# Three turn traces

**FACT.** Paths are relative to `src/aether/`. The release starts vault ingress, schedules, reminders, provider polling and maintenance workers. It builds small AgentLoop objects to reuse policy and execution. Starting a general AgentLoop polling and model conversation is a different operation. The important difference is which tools are reachable (main.py:136–185,217–247, vault/keyed_work.py:391–484, agent/loop.py:914–926).

## A. An owner sends a messenger DM

```text
Owner -> Telegram private update / Discord owner DM history
      -> authenticate transport identity -> seal and commit ingress receipt
      -> choose oldest eligible item for conversation -> lease and ingest
      -> seal inbound history -> build local schema catalog + bounded history
      -> model interprets -> model checks reply OR proposes selected actions
      -> compare arguments -> validate -> policy -> transactional local handler
      -> commit mutation checkpoint -> reserve outbound delivery -> messenger
      -> store transport receipt and outbound history, trace, settle job
```

| Step | FACT — data, ordering, failure and visible effect | Evidence |
|---|---|---|
| 1. Authenticate | Telegram asks only for messages, sorts updates, requires a nonbot owner, private chat and equal sender/chat IDs. Discord reads the configured owner's DM history, checks author ID, recovers history relative to committed receipts. In neither case can message text establish owner status. | vault/telegram_ingress.py:76–105,165–211, vault/discord_ingress.py:102–153,192–204 |
| 2. Admit | Transport produces an authenticated source token and conversation key. In a transaction, return the existing receipt on duplicate, reserve quota, seal chunks and terminator to the ingress key, verify current manifest, commit the receipt and enqueue work. Lock notice has its own claim. A locked installation can admit encrypted content before it can answer. Quota, pairing or storage failures can prevent admission. | vault/telegram_ingress.py:103–153, vault/discord_ingress.py:41–89, vault/ingress.py:300–344,347–417 |
| 3. Order and recover | SQL selects the oldest eligible arrival per conversation. A null conversation token acts as an ordering barrier. The worker launches at most four drains and retries pending heads on subsequent passes. Queue ID is job ID, receipt token is fingerprint. Storage and lease availability gate decryption. | vault/store.py:907–952, vault/ingress.py:569–606,609–647 |
| 4. Persist | Decrypt and verify the queued delivery, write event with source dedup key, media where present, inbound state and chat-index work. Duplicate events take the already-settled branch. Alert evaluation is inside a nested transaction and failure there is logged. The inbound event and later transcript are separate records. | vault/ingress.py:91–196,197–249,462–567 |
| 5. Establish turn | Recheck numeric owner ID, installation owners, contact allowlist and enabled transport/token. Key the transcript by surface, owner, conversation. Read prior history before this job and append the incoming row under the memory scope. Start typing. Without a configured model send the unavailable response through the delivery path. | vault/bot_delivery.py:35–87,130–155,207–228, vault/chat_plan.py:37–47 |
| 6. Assemble input | Read scoped settings and credentials, build the local registry and aliases, optionally scaffold and read workspace including references. Bound whole prior exchanges by bytes. Interpreter receives the current message, prior exchanges, current time, locale, workspace and local tool definitions serialized as text. There are no callable tools on this request. | vault/chat_reply.py:199–236,368–444, vault/chat_plan.py:92–108 |
| 7. Interpret or act | Retry malformed plan once. Chat or clarification gets a separate no-tools truthfulness check. Unsupported or unverifiable output gets a fixed fallback. For actions select only the named schemas, require set coverage, request a proposal or synthesize it for an adapter without tool support. Iterate sequentially, match name and canonical arguments and accept a matched action only once. Maximum eight planned actions. The planner is the model, so this proves proposal consistency, not user intent. | vault/chat_plan.py:50–89, vault/chat_reply.py:236–325 |
| 8. Commit | Check offered name, origin, strict top-level validation, policy and runtime scope. Use per-turn lock and fenced transaction. A mutation advances the durable job checkpoint in the transaction with its effect. Return a receipt/confirmation when the handler supplies one. Read-only results can be returned as the answer. A decision requiring approval parks in the panel. No external app tools are in this registry. | vault/chat_reply.py:479–526,559–660, vault/keyed_work.py:381–441, agent/loop.py:3988–4077,4260–4287 |
| 9. Deliver | Build answer from handler outcome, receipt, fallback or checked model text. Check scope again. Persist queued intent before sending, split at 1,900 characters, use deterministic per-part nonce for Discord. Record positive transport IDs, then append outbound history. Missing/partial receipts become unconfirmed. No guarantee every part reached the owner. | vault/chat_reply.py:311–325,684–745, vault/bot_delivery.py:158–205, vault/reminders.py:76–103 |
| 10. Restart | At checkpoint two or later, settle from the durable delivery record. A sent receipt finishes the job. A missing or uncertain receipt goes to review without replaying the model or sending again. A committed workspace change can therefore survive without a confirming message. Trace save is best effort. | vault/ingress.py:429–459, vault/chat_reply.py:618–625,737–749 |

**FACT.** The alternate general turn batches incoming records and observations, tracks delivery and retries, assembles working context and recall, supplies terminal tools, and calls the generic loop with an iteration and wall-clock limit. Its distinct calls in a proposal run concurrently and its terminal check happens after the batch. Provider failure may schedule a bounded, in-memory resume. This sequence describes the general runner exercised by tests, not admission through the worker above (agent/loop.py:1457–1717,2497–2628,2693–2733,2806–2859,1333–1424, llm/agent.py:67–165, tests/test_tool_layer.py:52–112).

## B. A background event or a clock fires

```text
Google mail poll -> scoped credential + cursor -> filter -> sealed events -> commit cursor
Ingress event -> matching stored alert -> queue notification / run stored action through policy
Timed local action -> lease + lock pending row -> current registry/policy -> settle or trace failure
Due reminder -> check active sealed spec -> reserve delivery -> panel or transport -> sent / review
General runner, when used: observations -> context + model -> allowed action / card / owner note / silence
```

| Trigger | FACT — what runs and what the owner sees | Evidence |
|---|---|---|
| New mail | Every five-minute bucket can request a deterministic leased job, conditional on authorization and a ready connection. Poll Google, filter result through the mail allowlist, audit, split messages into events with dedup keys, commit poll state after ingest. The poll worker constructs a local agent without model providers. Its in-memory wake is not a direct message to the owner. | vault/keyed_work.py:468–484,741–808, agent/loop.py:2295–2363 |
| Alert match | For sealed ingress, load event and alert store and attach a local action runner. Matcher evaluates conditions and tracks progress, creates notifications or calls the action runner. The stored action is executed under an alert origin and reclassified. A trace describes the event and disposition. A match, a queued notification and successful external delivery are three distinct states. | vault/ingress.py:204–247, alerts/engine.py:118–184,212–281, agent/loop.py:1112–1163 |
| Scheduled action | Hash action identity and pending source, obtain scheduler lease and transaction, read current config and rebuild local registry. Reject non-tool or out-of-scope payloads; defer disabled workspace, lock pending action before running. Reclassify the child call. Advance job checkpoint with the result or persist failure trace. No model request or chat reply is needed. | vault/keyed_work.py:487–555, agent/loop.py:4529–4563, scheduler/jobs.py:1–32 |
| Reminder | Derive job and fingerprint from sealed spec. Lock active exact row, check due time, access and target; reserve delivery and advance before external send. Panel delivery settles locally. For messenger recheck spec and credential, wait up to eight seconds. Receipt settles alert and delivery. Timeout or missing receipt marks abandoned/review. A prior checkpoint takes recovery path rather than sending again. | vault/reminders.py:106–210, vault/bot_delivery.py:89–128 |
| General proactive turn | When the general loop is driven, a tick gathers observations; wait briefly for enrichment, assemble attention, recall, closed history and only the new event. Origin is unprompted. Typed send/ask ends the batch. Free text can pass separate triage, or remain internal. Quiet hours, notification budget and fanout affect what arrives. | agent/loop.py:1006–1102,1255–1310,1457–1717,2516–2620,2806–2819,2850–2888,3159–3201 |

**GUESS.** A mail item entering through the polling worker may miss the event-alert evaluation performed on sealed messenger ingress. The poll worker constructs an EventStore and consumes it on a local agent, whereas the ingress destination explicitly attaches and invokes the alert engine. A scratch-DB test should assert the same alert fires exactly once through both entry points (vault/keyed_work.py:762–786, memory/events.py:523–536, vault/ingress.py:204–242).

## C. The owner decides an approval later

```text
Agent -> policy asks -> seal proposed arguments and rule on pending row
Panel -> authenticated session -> display sanitized fields -> POST decision + row ID
Private route -> fenced transaction -> conditional pending/unexpired UPDATE
    deny -> record decision and acknowledgment
    approve -> decrypt original params -> current local registry -> execute -> mark outcome
Route -> check session -> return decision status; trace records execution status separately
```

1. **FACT.** Search the turn and pending rows for the same tool and parameters. Park a new row with 24-hour constructor default, row-bound encrypted params/rule/note and an audit entry. The model's display sentence is removed from execution arguments. Card preview and full rendering derive from parameters, but reference fields and sensitive representation may be omitted or transformed. The decision is bound to the row ID, not to a digest of the displayed card (agent/loop.py:3985–3996,4195–4287, agent/tools.py:590–609,667–733, authz/approvals.py:71–110,112–179,329–338).
2. **FACT.** In serving mode the surface is panel-only. Pending API returns sanitized params, rule and expiry; the component renders a preview and expanded fields. The authenticated panel session must be active, available and installation-bound, with origin checks. Session is rechecked inside the write transaction and when returning the response. The route accepts approve/deny against an ID. It does not accept replacement tool arguments (vault/keyed_work.py:381–388,881–898,1099–1121,1735–1759,1774–1776,1794–1799, api/routes.py:78–82,262–294, webapp/src/components/ApprovalCard.jsx:203–237 [repository root]).
3. **FACT.** The first update matching pending and unexpired wins. Duplicate, conflicting or late taps see an already-settled/expired response. This also works after restart when access to the operations key returns. A pending row stores no initiating chat/user columns in its creation query. Authority here is the installation's panel session (authz/approvals.py:128–149,193–228,286–328, api/routes.py:279–294).
4. **FACT.** Denial records an outcome. Approval copies stored params, installs an approved-call origin and dispatches directly into the newly built registry. No new model proposal, reclassification, schema fingerprint or target account binding. Unavailable handler or exception marks failure. On success mark executed after handler returns. The route returns the original decision object's status. A successful HTTP decision therefore does not certify successful execution (agent/loop.py:4291–4348,4370–4436, api/routes.py:285–294).
5. **FACT.** Old chat connectors implement button callbacks, but release Telegram subscribes only to messages and release Discord reads DM history. The old Telegram callback parses prefix, verb and numeric ID and takes the tapped chat as reply destination; Discord view invokes the decision callback with ID and decision. Neither callback body proves the tapper is the owner or binds that ID to its originally presented chat. Do not treat these as equivalent to the current panel authentication. Reachability through another deployment is unknown (connectors/telegram.py:303–362, connectors/discord.py:64–97, connectors/base.py:198–224, vault/telegram_ingress.py:85–98, vault/discord_ingress.py:102–153, main.py:147–185).
