---
title: "Channels"
summary: "The web panel, Telegram, and Discord surfaces, plus contact filtering and screen capture."
read_when:
  - You are connecting Telegram or Discord
  - You are setting up contact allowlists
  - You want the screen-capture companion
---

# Channels

Aether has one web surface and two native chat connectors. All three carry
approvals. The web panel is always available, even when no other surface is
configured.

## Web panel and chat

The panel is a React app built into `src/aether/web/` and served by the same process
on `/`. It includes:

| Page | What it shows |
| --- | --- |
| Live Activity | Recent events Aether has seen across connected apps |
| Tasks | Approvals waiting for you, scheduled actions, and background task results |
| Memory & Context | Resolved people and their relationship notes |
| Audit Log | Every authorization decision and the chain badge |
| Decision Traces | What triggered an action, each tool call, and each ruling |
| Authorization & Policies | Your rules and the built-in ladder |
| Apps & Permissions | Connected providers and MCP servers |
| Contacts | The cross-app and per-app allowlists |
| Settings | Models, behavior, credentials, profile, personality, access, workbench, media |

The panel requests phone consent once and restores the approved session when
you refresh the browser or reopen the Android app. The browser uses a secure,
HTTP-only cookie and Android uses encrypted app storage. Signing out, locking
the vault, or revoking access ends the approval. Chat uses a short-lived
one-use WebSocket ticket. Serve the panel over HTTPS.

## Telegram

1. Create a bot with [BotFather](https://t.me/BotFather) and copy the token.
2. Set `TELEGRAM_BOT_TOKEN`, `TELEGRAM_INGRESS_OWNERS` and
   `AETHER_VAULT_INGRESS_IDENTITY_KEY` in the service manager. Use a JSON array
   of explicit owner IDs.
3. Restart Aether and send a direct message from an approved owner account.

Telegram supports:

- plain conversation,
- Approve and Deny buttons on approvals,
- Read the full text on a parked call,
- Approve, Revise, and Discard on background results,
- file, photo, video, and voice-note attachments,
- reply-to context, so "send it back" resolves to the file you replied to.

A prompt answer to the latest message is sent as a plain message, never a quoted reply.
A quote is used only when it helps: you replied to a specific message, the answer is
about an earlier message or a newer one arrived while it was being prepared, the answer
took longer than about ninety seconds, several pending questions were answered together,
or an approval outcome answers the card you tapped. Proactive alerts never quote you.

Only one process may call `getUpdates` for a bot token at a time. A second instance
logs the conflict and does not take the surface down; the first one keeps it.

## Discord

1. Create an application at the [Discord Developer Portal](https://discord.com/developers/applications).
2. Add a bot and copy its token.
3. Enable the **Message Content** privileged intent for the application.
4. Set `DISCORD_BOT_TOKEN`, `DISCORD_INGRESS_OWNERS` and
   `AETHER_VAULT_INGRESS_IDENTITY_KEY` in the service manager. Use a JSON array
   of explicit owner IDs.
5. Restart Aether, then send the bot a direct message from an approved account.

Discord only answers direct messages. It ignores guild channels and other bots. As with
Telegram, the first DM gives the connector a channel to reply to. Until then,
approvals stay on the web panel.

Discord supports the same approval and result buttons, plus file attachments.

## Contact filtering

`contacts.*` decides whose messages and mail Aether may see. It is independent of the
approval policy.

```yaml
contacts:
  mode: enforce
  allowlist:
    - {platform: "*", handle: "friend@example.com"}
  telegram:
    mode: enforce
    allowlist:
      - {platform: telegram, handle: "@friend"}
  discord:
    mode: enforce
    allowlist:
      - {platform: discord, handle: "friend"}
  gmail:
    mode: enforce
    allowlist:
      - {platform: email, handle: "friend@example.com"}
```

With `enforce`, a non-allowlisted sender is dropped at ingestion: their message is not
stored, not shown to the model, and does not wake a turn. Gmail's list also filters bulk
inbox reads.

The Contacts page in the panel edits the same values.

## Screen capture

The legacy screen-capture companion depends on shared-token authentication.
The phone-vault release does not accept that credential. Use an authorized
panel upload to send a screenshot.

## Choosing a surface

When a Telegram or Discord reply fails, open its entry in **Decision Traces** and
read **What stopped it**. In the server log, the matching `Bot model request failed`
line gives the failure category and the number of model calls that returned a usable
turn before the error. For Gemini, `response_empty` means the response had no
candidates, and `response_blocked` means Gemini also supplied a block reason.

- Use the web panel for setup, audit review, and traces.
- Use Telegram or Discord for approvals when you are away from the desk.
- The panel only shows the work and the audit trail
- Enable both if you want redundancy. Approving on one surface settles the request
  everywhere; a second tap is told the request was already decided.
