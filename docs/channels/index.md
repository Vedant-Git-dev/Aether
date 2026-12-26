---
title: "Channels"
summary: "The web panel, Telegram, WhatsApp and Discord surfaces, plus contact filtering and screen capture."
read_when:
  - You are connecting Telegram, WhatsApp or Discord
  - You are setting up contact allowlists
  - You want the screen-capture companion
---

# Channels

Use the web panel to inspect activity, settings, and the audit log. Connect
Telegram, WhatsApp or Discord to chat with Aether and approve or deny proposed actions.

## Web panel

The panel is a React app built into `src/aether/web/` and served by the same process
on `/`. It includes:

| Page | What it shows |
| --- | --- |
| Live Activity | Recent events Aether has seen across connected apps |
| Tasks | Scheduled actions, and background task results |
| Memory & Context | Resolved people and their relationship notes |
| Audit Log | Every authorization decision and the chain badge |
| Decision Traces | What triggered an action, each tool call, and each ruling |
| Authorization & Policies | Your rules and the built-in ladder |
| Apps & Permissions | Connected providers and MCP servers |
| Contacts | The cross-app and per-app allowlists |
| Settings | Models, behavior, credentials, profile, personality, access, workbench, media |

The panel token authenticates the owner for approvals. Use TLS for remote access.
Chat is available only through connected apps. After a restart, refresh Tasks to
review pending requests. Earlier buttons and decision links no longer work.

The panel token is stored in the browser's local storage. It is not a cookie and is not
sent to third parties.

## Enroll a chat owner

In **Settings → Chat surfaces**, enter your personal numeric Telegram or Discord
user ID and choose **Save**. Enable the app and supply its bot token under
**Credentials**. Saving an ID restarts Aether. Send the bot a private message
from that account after startup.

You can also enter these IDs in the setup wizard after choosing chat channels.
Skipping an ID leaves that chat unavailable until you enroll its owner.
Panel changes are encrypted in PostgreSQL. To restore the setup value, empty
the field and choose **Reset**. If setup had no owner, this disables that chat.
Changing the local owner ID and restarting takes precedence over an earlier
panel change made against a different setup ID.

## WhatsApp owner chat

In **Apps & Permissions**, select **Connect** on the WhatsApp card beside
Telegram. Choose an account type and select **Show QR code**. On your phone,
open **Linked devices** in WhatsApp and scan the code. Check the account
before confirming. Only a separate number needs a verification message. Disconnect
from **Configure** to end access. Saved history stays encrypted until you
delete it under **Manage saved history** in the connection options.

Whatsmeow is an unofficial linked-device client. WhatsApp may restrict or ban
either account. Delays and typing indicators offer no protection. The linked
device can decrypt incoming traffic before filtering. Contacts limits what
Aether imports and uses. See [WhatsApp's terms](https://www.whatsapp.com/legal/terms-of-service).

Pairing requires the authenticated panel, a short-lived QR code, confirmation
of the masked account and a review of access for personal accounts. A dedicated number
covers every chat and joined group on that number only. Its owner verifies
a different number in private. On a personal account, confirm access in
Contacts. The app setting overrides the global default. Filtering off includes
all chats. Enforced filtering admits exact matches only. A group includes all
participants inside that group without granting access to their private chats.

In Contacts, search for a person or joined group in the same field. Check the
number before adding a person. Names can come from the sender and can be
shared by several people. Aether keeps up to 2,048 available contact names
with the encrypted personal session. WhatsApp may supply only part of your
address book. If only groups appear, select **Refresh contacts**. You can
leave filtering on. When WhatsApp hides a number, the panel shows the last
digits of the account ID instead. If you're unsure who a name refers to,
enter the full phone number. You can also search known chats by number, including numbers
with spaces, parentheses or hyphens. Enter the full number with its country
code to add someone new.

Aether accepts new private messages from the enrolled owner on a dedicated account. On a personal
account, open **Message yourself** on your phone and type `/a` followed by a
space and your request. For example, send `/a /status`. Aether
ignores ordinary self-notes, forwarded commands and commands in groups.

Ask `/a What did Sam say on WhatsApp?` to search accessible saved messages.
If several contacts match, give the full number. The newest messages come
first, even when older messages were imported later. Missing history can
mean WhatsApp hasn't shared that conversation with Aether.

For a follow-up, use `/a` again or reply directly to a recent Aether answer
on your phone. Aether keeps up to eight exchanges in memory for the current
connection. It keeps the question alone when the answer used private history.
Changing access or reconnecting clears this context. After that, use `/a`
and include the name or question again.

Decision Traces show WhatsApp requests, tool calls, rulings and replies just
like Telegram and Discord. Turns that read saved WhatsApp history keep your
request and tool outcomes visible, while omitting recalled messages and the
derived reply. Turns interrupted by an access change stay redacted as
**Private WhatsApp request**.

With WhatsApp enabled, eligible private owner chats on Telegram, Discord and
WhatsApp share the panel’s pending requests. Ordinary replies and private file
reviews stay in the requesting chat. On WhatsApp, reply directly to the original
prompt with **Approve**, **Deny** or **Details**. No prefix is needed. Details
shows the full review without deciding. Only the first valid decision counts.
If a prompt cannot show the full review safely, use the panel.

When you ask Aether to send a message, it skips the initial random wait.
With pacing on, it still allows time for reading and typing. Proactive
replies keep the extra wait and scheduled sends keep their scheduled time.
Check the panel for routine send results. Aether still alerts you in
WhatsApp if a send fails or the outcome is uncertain.

### History and files

Only available history can be imported. Old commands never run. Missing
pages, the 2 MiB initial history limit and resource pressure can leave gaps.
Eligible attachments download automatically, one at a time, up to 20 MiB
each within the shared encrypted file quota. View-once and disappearing
messages are skipped. Your existing model and provider choices apply to
eligible messages and files, including transcription and image analysis.
External providers may receive that content without a separate prompt.

With filtering enforced, removing access stops imports, retrieval and sends
for the affected chat. Disconnect ends access for the account. Encrypted
history becomes usable again only for the same account with renewed access.
Use **Apps & Permissions → WhatsApp → Manage saved history** to delete a
specific chat permanently, even while disconnected. Check the account and
chat before confirming. Other chats keep their own copies of shared files.

## Telegram

1. Create a bot with [BotFather](https://t.me/BotFather) and copy the token.
2. Put it in `.env`:

   ```dotenv
   TELEGRAM_BOT_TOKEN=123456:your-token
   ```

3. Enable it in `config.yaml`:

   ```yaml
   messaging:
     telegram:
       enabled: true
       owner_id: 123456789
   ```

4. Restart Aether.
5. Open a direct chat with the bot and send any message.

Replace the example with your own numeric Telegram user ID before starting.
Only your private chat can receive replies. Without an owner ID, the bot ignores
messages. To recover access, change the ID through trusted local setup, restart
Aether and send a message from the new account.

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
4. Put the token in `.env`:

   ```dotenv
   DISCORD_BOT_TOKEN=your-token
   ```

5. Enable it in `config.yaml`:

   ```yaml
   messaging:
     discord:
       enabled: true
       owner_id: 123456789
   ```

6. Restart Aether, then send the bot a direct message.

Use your own numeric Discord user ID. Send a DM after each restart to establish
your private channel. Discord ignores server messages and bots. To recover access,
replace the ID locally and restart as for Telegram.

Discord supports the same approval and result buttons, plus file attachments.

## Contact filtering

`contacts.*` decides whose messages and mail Aether may see. It is independent of the
approval policy. In connected chats, explicitly listed contacts can contribute
text to memory. They cannot issue commands, approve requests, or receive owner
replies. The owner ID is independent of display names and handles.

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

There is no action API for the screen. The companion captures an image, Aether describes
it with the image model, and stores the description as memory. Any later action
proposed from what it saw goes through the same policy gate as everything else.

Requirements:

- Wayland
- `grim` installed
- an image model configured (`llm.image_model`)

One-shot capture:

```bash
python companion/aether_snap.py --url http://localhost:8000 --token "$AETHER_TOKEN"
```

Daemon mode, which fulfills the agent's capture requests:

```bash
python companion/aether_snap.py --url http://localhost:8000 --token "$AETHER_TOKEN" --poll
```

A note can ride along:

```bash
python companion/aether_snap.py --token "$AETHER_TOKEN" --note "the deployment dashboard"
```

X11, macOS, and Windows capture are not implemented.

## Choosing a surface

- Use the web panel for setup, audit review, and traces.
- Use Telegram or Discord for approvals when you are away from the desk.
- The panel only shows the work and the audit trail
- Enable both if you want redundancy. Approving on one surface settles the request
  everywhere; a second tap is told the request was already decided.
