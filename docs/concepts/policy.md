---
title: "Authorization and policy"
summary: "How the deterministic gate classifies every tool call, the rule grammar, and how approvals work."
read_when:
  - You are writing authz rules
  - A tool keeps asking for approval
  - You want to know what policy does and does not do
---

# Authorization and policy

Aether's authorization layer is deterministic. The model proposes a tool call; code
classifies it; the result is `allow`, `require_approval`, or `deny`. No language model
is consulted in the decision path.

The implementation is `src/aether/authz/policy.py`. The classifier is a pure function
of the tool name, the call parameters, the call origin, and the effect a provider
declares.

## WhatsApp messages

`whatsapp.send` requires an owner
request or a valid grant and defaults to review. Contacts and group membership
still apply under an allow rule. Only a dedicated number can start a new
conversation. The owner must supply the full international number and approve
the first message once, even under an allow rule. A deny rule still blocks it.

Check the sending account, recipient or group, exact text and attachment.
One approval covers that message only. A change to the destination, context,
file or permissions can cancel it. New drafts need fresh authorization.
A queued message has authorization and is still waiting to send. Acceptance,
delivery and reading are separate outcomes. For an unconfirmed result, check
the conversation before requesting another send. Aether does not automatically
repeat a possibly successful submission.

## Order of evaluation

The first matching rule gives a preliminary decision. The executor also checks
who initiated the call and whether the action requires the panel. When it refuses
a preliminary allow or approval request, the trace keeps both decisions. The
audit records the refusal.

Direct owner requests can establish responsibilities, revise private drafts,
manage objectives and working methods, promote a daily note, finish setup or
reopen an image without a second confirmation. A proposal to check a draft
does not start monitoring it. Deleting a saved draft, taking a screenshot,
rewriting identity and saving a new permanent fact still require review.
Inferred profile information and preferences remain pending until confirmed.

1. **Your rules.** Each rule matches `tool_pattern` against the registered names
   of the tool and optionally matches `param_pattern` against the canonical JSON
   of the parameters. Settings paths are resolved before matching.
2. **Settings changes.** `config.set`, `config__set` and `set_config` identify the
   same operation. Use the panel to change settings. A model cannot change them
   through a rule, a schedule or an approval. Only the owner's guided `/apps`
   connection can enable messaging or add an app server. Rules can still
   require approval for that connection or deny it.
3. **Native tool manifests.** Every native tool declares its own tier in
   `src/aether/tools/manifests/<capability>.<intent>.yaml`: `decision: allow` or
   `approval`, `provenance: none` or `owner`, its risk, whether its schema always rides
   the prompt (`core`), and its prompt-index line. A declared `allow` runs; a declared
   `approval` parks; a tool with no manifest falls through to the legacy ladder below,
   and the boot audit (`tools.manifest_audit`, default `enforce`) refuses to start with
   one, so production never reaches that path.
4. **Provider effects.** Direct app tools declare `read`, `write`, or `destructive`.
   Reads run. In owner chat, creating Gmail drafts and private events without
   attendees on the primary calendar also runs directly. Invitations, other
   calendar changes, sends and destructive actions still park by default.
   MCP calls require review except for [pinned reads](../reference/configuration.md#mcp_servers).
5. **Legacy internal names.** For a tool with no manifest — a stored name from before the manifest migration — names that touch only Aether's own state
   are allowed: `memory_*`, `note_entity`, `schedule_action`, `request_screen_capture`,
   `look_at_media`, `share_media`, `edit_video`, `get_pending_approvals`,
   `send_chat_message`, the alert tools, `explain_decision`, `verify_integrity`,
   `get_config`, and `workspace_*`.
6. **Web research.** `web_fetch` and `web_search` are allowed. They only read.
7. **Image generation.** `generate_image` is allowed. The prompt reaches the image
   provider, and the result is a stored file. Returning that file to the requesting private owner chat is
   a separate automatic call. Sending to others still requires review.
8. **Risky verbs.** A name containing `send`, `reply`, `forward`, `post`, `publish`,
   `delete`, `remove`, `cancel`, `pay`, `transfer`, `invite`, `book`, or `create` parks.
   The verb must start a word inside the name, so `resend` and `facebook` do not match.
9. **Read-only verbs.** A name starting a word with `list`, `search`, `get`, `read`,
   `fetch`, `find`, or `query` is allowed. Risky verbs are checked first, so a compound
   name cannot sneak a write past a read.
10. **Fail-safe.** Anything else requires approval.

The fail-safe direction is deliberate: an unknown tool can never run silently. The
worst case is an extra tap, never an unreviewed action.

### Owner-only provenance

A manifest may declare `provenance: owner`. The executor then refuses the call unless
the turn came from your own message or a card you approved, with a plain sentence and a
`builtin:owner-only` audit row. Alert changes, forgetting a memory, config changes and
identity-file rewrites carry it. An unprompted tick, a schedule or an alert action
does not carry owner authority. Settings changes have the additional restriction
described above.

## Rule grammar

```yaml
authz:
  rules:
    - tool_pattern: "regex"
      param_pattern: "optional regex over canonical JSON"
      decision: allow | approve | deny
      note: "shown on the approval card and in the panel"
```

Both patterns use Python `re.search`, not a glob and not a full match. `param_pattern`
runs against compact JSON with sorted keys and no spaces, for example
`{"repo":"owner/name","title":"..."}`. String values are JSON-escaped.

A rule with `decision: deny` refuses the call outright. It does not park, and it cannot
be approved later.

## Naming

| Source | Shape | Example |
| --- | --- | --- |
| Direct app provider | `app__tool` | `gmail__send_email`, `github__create_issue` |
| MCP server | `server__tool` | `weather__get_forecast` |
| Native Aether tool | its own name | `memory_search`, `schedule_action` |

The prefix is the app key or the MCP server name from `config.yaml`.

## Examples

Treat reading as free and sending as one tap:

```yaml
authz:
  rules:
    - tool_pattern: "^gmail__(list_messages|get_message)$"
      decision: allow

    - tool_pattern: "^gmail__(send_email|send_draft)$"
      decision: approve
      note: "Mail leaves Aether"
```

Never post publicly on LinkedIn:

```yaml
    - tool_pattern: "^linkedin__create_post$"
      param_pattern: '"visibility":"PUBLIC"'
      decision: deny
      note: "Public posts need a separate review"
```

Let a specific repository through without a tap:

```yaml
    - tool_pattern: "^github__create_issue$"
      param_pattern: '"repo":"your-org/your-repo"'
      decision: allow
      note: "Issues in the tracker are routine"
```

Silence one noisy MCP tool:

```yaml
    - tool_pattern: "^news__list_headlines$"
      decision: allow
```

## Approvals

A `require_approval` ruling never blocks the agent loop. Aether:

1. Encrypts the call parameters and stores them in `pending_approvals`, bound to the
   row id.
2. Writes an audit row recording the hold, the matched rule, and the parameter digest.
3. Shows the call on every enabled surface: the panel's Attention page, and Telegram
   or Discord with Approve and Deny buttons.

Approving executes exactly that stored call. It does not grant future trust; standing
trust belongs in a rule. Denying writes a denial and runs nothing. Requests expire
after `authz.approval_ttl_hours` (24 by default); expiry is audited as well.

Aether checks that an approved settings call came from the guided connection
before running it. Older requests without that information fail safely. Use the
panel to make the change or start the connection again.

## Background tasks

A background task's result can carry a staged action. Approving the task first asks
the skill to revalidate live state: does the source event still exist, is the
opportunity still open. If not, the approval is retired, the task is marked stale, and
nothing fires. Only a fresh task is carried out.

During detection and planning, a skill receives a read-only executor. A write proposed
in those phases is refused before the policy is asked. This is a code gate, not a
prompt instruction.

## Contact allowlists

Contact filtering is separate from tool authorization. It decides whose messages and
mail the agent may see at all.

```yaml
contacts:
  mode: enforce
  allowlist:
    - {platform: "*", handle: "friend@example.com"}
  gmail:
    mode: enforce
    allowlist:
      - {platform: email, handle: "friend@example.com"}
  telegram:
    mode: enforce
    allowlist:
      - {platform: telegram, handle: "@friend"}
```

- `mode: enforce` drops non-allowlisted senders at ingestion, before storage.
- `mode: off` does not filter.
- An app slice's `mode: null` follows the section default.
- Gmail's list also filters bulk inbox reads. Mail from someone not on the list never
  reaches the model, even when the agent asks for the inbox.
- `platform: "*"` entries count on every platform. `platform: email` matches Gmail.

## What policy does not do

- It does not judge intent or content. It matches names and parameters.
- It does not prevent a connected app from behaving differently than its tool
  description claims.
- It does not replace scoping OAuth grants and bot permissions to the minimum you
  need.
