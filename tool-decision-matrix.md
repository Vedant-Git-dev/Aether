# Tool decision matrix

**FACT.** Paths below are relative to `src/aether/`. Each row inherits the decision and display rules in this legend. The inventory covers the shipped definitions. A deployed MCP inventory is unknown because the review used no configuration, provider discovery or live data (providers/catalog.py:9–10, connectors/mcp_host.py:220–256).

| Column | How to read it |
|---|---|
| Tier | Risk describes effect. The next column gives the default ruling. User regex rules run first, matching aliases and optional canonical parameters. An owner-only tool still checks origin on allow. Availability and the scoped execution fence apply at dispatch (authz/policy.py:174–239, agent/loop.py:3988–4077, connectors/registry.py:589–609). |
| Allowed | In the serving DM, a read returns its content. A successful mutation needs a receipt for confirmation. Otherwise the owner sees an unconfirmed action. In the general loop the model sees a result and supplies the eventual reply or note. An allowed read need not have its own visible chat message (vault/chat_reply.py:311–325, agent/loop.py:2849–2892). |
| Parked | Pending record and review card in the panel. The general fanout may also present chat buttons. The model gets pending status and a wait instruction. Serving bot chat uses the pending template (agent/loop.py:4260–4287, vault/keyed_work.py:381–388, vault/chat_reply.py:319–324). |
| Denied | No handler effect. The model may receive the configured rule reason. An admitted DM can return the refusal directly. Unknown or unoffered actions can fail earlier with a generic response (agent/loop.py:4031–4048, vault/chat_reply.py:260–269,479–505). |
| DM / scheduled | Y means eligible with the relevant feature and lease. S means eligible as a due local scheduled tool. A dash means absent from that serving path. An unprompted *general-loop* turn can propose any visible row, but an owner-only allow is refused and an ask still needs approval (vault/keyed_work.py:97–107,391–468,517–544, agent/loop.py:2709–2733,2806–2819,4053–4075). |
| Writes / undo | Shows the business effect, in addition to audit, trace or approval bookkeeping. “Edit” means a later action can change current state, without restoring the prior history. No shared rollback API is in the registry (connectors/registry.py:585–614). External provider storage and retention are unknown. |

## Native definitions

| Tool | Tier | Default / required origin | DM / scheduled | Writes and reversibility | Evidence (FACT) |
|---|---|---|---|---|---|
| alerts.create | write | allow / owner | Y / – | Sealed alert spec and optional reminder. Disable or delete later. | tools/manifests/alerts.create.yaml:2–8, agent/tools.py:1718 |
| alerts.delete | write | allow / owner | Y / – | Remove alert. No automatic restore. | tools/manifests/alerts.delete.yaml:2–8, agent/tools.py:1779 |
| alerts.list | read | allow / none | Y / – | Read alert and schedule state. No business write. | tools/manifests/alerts.list.yaml:2–8, agent/tools.py:1713 |
| alerts.offer | write | approval / none | – / – | Park proposed alert, then create on approval if handler exists. Dismiss while pending. | tools/manifests/alerts.offer.yaml:2–8, agent/tools.py:1727 |
| alerts.update | write | allow / owner | Y / – | Change sealed alert spec. Edit again. | tools/manifests/alerts.update.yaml:2–8, agent/tools.py:1736 |
| approvals.list | read | allow / none | – / – | Read pending rows. | tools/manifests/approvals.list.yaml:2–8, agent/tools.py:1469 |
| audit.verify | read | allow / none | – / – | Verify audit chain. | tools/manifests/audit.verify.yaml:2–8, agent/tools.py:1520 |
| config.get | read | allow / none | – / – | Read settings. | tools/manifests/config.get.yaml:2–8, agent/tools.py:1528 |
| config.set | write | path-specific / owner | – / – | Apply config override. Edit again if authorized. | tools/manifests/config.set.yaml:2–8, agent/tools.py:1532 |
| media.edit | external | allow / none | – / – | Submit edit job and store a new media object. No job undo. | tools/manifests/media.edit.yaml:2–8, agent/tools.py:1297 |
| media.find | read | allow / none | – / – | Resolve stored files. No write. | tools/manifests/media.find.yaml:2–8, agent/tools.py:1185 |
| media.generate | external | allow / none | – / – | Send prompt to image backend and store media. No remote undo. | tools/manifests/media.generate.yaml:2–8, agent/tools.py:1149 |
| media.share | external | allow / none | – / – | Send stored bytes to an owner surface. No reliable recall. | tools/manifests/media.share.yaml:2–8, agent/tools.py:1269 |
| media.view | external | allow / none | – / – | Read stored media, provide it for interpretation. Disclosure cannot be undone. | tools/manifests/media.view.yaml:2–8, agent/tools.py:1225 |
| memory.forget | write | allow / owner | – / – | Remove specified memory. Destructive. | tools/manifests/memory.forget.yaml:2–8, agent/tools.py:1376 |
| memory.note | write | allow / none | – / – | Persist entity note. No paired undo. | tools/manifests/memory.note.yaml:2–8, agent/tools.py:1451 |
| memory.search | read | allow / none | Y / – | Read memory. Serving variant searches this conversation. | tools/manifests/memory.search.yaml:2–8, agent/tools.py:1320 |
| schedule.create | write | allow / none | – / – | Persist timed action payload. Creation does not execute the child action. | tools/manifests/schedule.create.yaml:2–8, agent/tools.py:1480 |
| screen.capture | external | allow / none | – / – | Set in-process request for an owner capture. | tools/manifests/screen.capture.yaml:2–8, agent/tools.py:1511 |
| tools.load | read | allow / none | – / – | Add to turn-local loaded set. Ends with turn. | tools/manifests/tools.load.yaml:2–8, agent/tools.py:1855 |
| tools.search | read | allow / none | – / – | Read registry index. | tools/manifests/tools.search.yaml:2–8, agent/tools.py:1845 |
| traces.explain | read | allow / none | – / – | Read trace history. | tools/manifests/traces.explain.yaml:2–8, agent/tools.py:1787 |
| web.fetch | external | allow / none | – / – | Read public URL. Remote request cannot be recalled. | tools/manifests/web.fetch.yaml:2–8, agent/tools.py:2599 |
| web.search | external | allow / none | – / – | Submit query and consume budget. No undo. | tools/manifests/web.search.yaml:2–8, agent/tools.py:2615 |
| workspace.finish_setup | write | allow / owner | Y / owner gate at firing | Change bootstrap state. No matching undo tool. | tools/manifests/workspace.finish_setup.yaml:2–8, agent/tools.py:1639 |
| workspace.promote | write | allow / none | Y / S | Promote an existing entry to memory. Edit later. | tools/manifests/workspace.promote.yaml:2–8, agent/tools.py:1599 |
| workspace.read | read | allow / none | Y / S | Read workspace file. | tools/manifests/workspace.read.yaml:2–8, agent/tools.py:1543 |
| workspace.remember | write | allow / none | Y / S | Write workspace entry. Supersede later. | tools/manifests/workspace.remember.yaml:2–8, agent/tools.py:1568 |
| workspace.rewrite | write | allow / owner | Y / owner gate at firing | Replace identity or soul file. Edit again if old contents known. | tools/manifests/workspace.rewrite.yaml:2–8, agent/tools.py:1620 |
| workspace.search | read | allow / none | Y / S | Read matching workspace entries. | tools/manifests/workspace.search.yaml:2–8, agent/tools.py:1556 |

**FACT.** In the scoped runtime, workspace contents, alert specs, action payloads and chat memory use scoped stores. IDs, statuses and scheduling metadata need not be secret columns. For features absent from that runtime, the native definition alone does not establish a deployed at-rest guarantee (vault/keyed_work.py:404–441,499–515, vault/bot_delivery.py:77–87, migrations/017_sealed_storage.sql:1–38).

## Direct provider actions

**FACT.** These definitions can register on an active connection with the required auth mode and scopes. None is offered to the serving messenger planner or scheduled local dispatcher. Provider reads in the separate poll worker use its leased credential context. The scope strings and handler for each row are in the cited declaration (providers/runtime.py:152–201, vault/keyed_work.py:517–525,741–787).

| Tool | Declared effect | Default | DM / scheduled | External business write / reversal | Evidence (FACT) |
|---|---|---|---|---|---|
| email.list_messages | read | allow | – / – | Read only | providers/google.py:764–787 |
| email.get_message | read | allow | – / – | Read only | providers/google.py:789–800 |
| email.send_email | write | approval | – / – | send email on connected account. No Aether undo. | providers/google.py:802–820 |
| email.create_draft | write | approval | – / – | create draft on connected account. No Aether undo. | providers/google.py:822–840 |
| email.send_draft | write | approval | – / – | send draft on connected account. No Aether undo. | providers/google.py:842–853 |
| email.get_profile | read | allow | – / – | Read only | providers/google.py:855–862 |
| calendar.list_events | read | allow | – / – | Read only | providers/google.py:864–900 |
| calendar.create_event | write | approval | – / – | create event on connected account. No Aether undo. | providers/google.py:902–941 |
| calendar.update_event | write | approval | – / – | update event on connected account. No Aether undo. | providers/google.py:943–973 |
| calendar.delete_event | destructive | approval | – / – | delete event on connected account. No Aether undo. | providers/google.py:975–989 |
| calendar.freebusy | read | allow | – / – | Read only | providers/google.py:991–1006 |
| drive.list_files | read | allow | – / – | Read only | providers/google.py:1008–1039 |
| drive.get_file | read | allow | – / – | Read only | providers/google.py:1041–1052 |
| drive.create_folder | write | approval | – / – | create folder on connected account. No Aether undo. | providers/google.py:1054–1071 |
| docs.create_document | write | approval | – / – | create document on connected account. No Aether undo. | providers/google.py:1073–1093 |
| docs.read_document | read | allow | – / – | Read only | providers/google.py:1095–1108 |
| docs.append_text | write | approval | – / – | append text on connected account. No Aether undo. | providers/google.py:1110–1124 |
| github.list_issues | read | allow | – / – | Read only | providers/github.py:407–458 |
| github.get_issue | read | allow | – / – | Read only | providers/github.py:460–473 |
| github.create_issue | write | approval | – / – | create issue on connected account. No Aether undo. | providers/github.py:475–503 |
| github.comment_on_issue | write | approval | – / – | comment on issue on connected account. No Aether undo. | providers/github.py:505–519 |
| github.list_pull_requests | read | allow | – / – | Read only | providers/github.py:521–563 |
| github.get_pull_request | read | allow | – / – | Read only | providers/github.py:565–578 |
| github.comment_on_pull_request | write | approval | – / – | comment on pull request on connected account. No Aether undo. | providers/github.py:580–594 |
| github.list_notifications | read | allow | – / – | Read only | providers/github.py:596–635 |
| github.search | read | allow | – / – | Read only | providers/github.py:637–672 |
| linkedin.get_profile | read | allow | – / – | Read only | providers/linkedin.py:105–112 |
| linkedin.create_post | write | approval | – / – | create post on connected account. No Aether undo. | providers/linkedin.py:114–137 |

## Turn controls and discovered tools

| Tool | Decision | Where it can run | Effect and user-visible result | Evidence (FACT) |
|---|---|---|---|---|
| message__send | Offered outcome, bypasses classifier | Solicited and proactive general loop | Reply or owner notification, subject to delivery and quiet-hours handling. No generic undo or intermediate approval card. | agent/outcomes.py:90–119,145–188, agent/loop.py:2734–2751,2850–2888 |
| message__ask | Offered outcome, bypasses classifier | Both general turn types | Owner question with options. A rejected outcome records refusal. No generic undo. | agent/outcomes.py:120–157,203–223, agent/loop.py:2734–2751 |
| Each discovered server.action | Name-derived risk and policy; configured regex can override | General registry when granted, healthy and loaded; absent from serving DM and scheduled local registry | Read-like names may run, risky and unknown names normally park. Service determines writes, retention and reversibility: unknown. | connectors/registry.py:101–130,251–292,589–613, authz/policy.py:196–211,240–276 |

**FACT.** The exact approval registry differs even from the DM registry. It builds the local agent without the alert tools or conversational recall callback. A parked DM alert therefore cannot be carried out through the current panel dispatcher (vault/keyed_work.py:397–428,442–467,1774–1776).

### Storage and eligibility details shared by the rows

| Row family | FACT — local storage boundary |
|---|---|
| Workspace writes | Serving writes use Workspace.scoped with the workspace key and transactional connection. File contents are private. A scheduler allowlist entry still needs its declared origin: workspace.rewrite is eligible by name, but an unattended ALLOW without an owner origin is refused; user approval can instead park an eligible call (workspace/store.py:455–469,796–821, tools/manifests/workspace.rewrite.yaml:2–8, agent/loop.py:4053–4077, vault/keyed_work.py:517–540). |
| Alert writes | Spec and origin are sealed; scope token, channel, status, key version and reminder bucket are separate columns. Delete removes the record. Only qualifying origin may mutate (alerts/store.py:97–138,278–319). |
| Schedule / config / memory note / media | Scheduler seals scheduled payload and label. Config overrides use a scoped store with sealed content. Entity-note body has a row-bound seal. MediaStore has a scoped media representation. Availability of these representations does not establish that every historical installation is encrypted identically (scheduler/jobs.py:79–141, config_store.py:244–288, memory/entity_rows.py:121–126, media/store.py:146–165). |
| Bookkeeping | Outcome and reads can still write operations audit/trace rows. Daily counters, quota consumption, ingress tokens and job/delivery states are bookkeeping separate from encrypted business content (authz/audit.py:268–362, agent/traces.py:100–138, counters.py:1–52, vault/store.py:836–850,898–952). |
| External writes | A provider effect describes action on the connected account. There is no connector-independent way to retract sent mail or posted content. External storage, vendor retention and vendor-specific manual reversal remain unknown within this offline review (providers/types.py:35–46, providers/runtime.py:184–201,811–866, connectors/registry.py:589–614). |
