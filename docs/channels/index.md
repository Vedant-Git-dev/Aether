---
title: "Channels"
summary: "The web panel, Telegram and WhatsApp surfaces, plus contact filtering and screen capture."
read_when:
  - You are connecting Telegram or WhatsApp
  - You are setting up contact allowlists
  - You want the screen-capture companion
---

# Channels

Use the web panel to inspect activity, settings, and the audit log. Connect
Telegram or WhatsApp to chat with Aether and approve or deny proposed actions.

## Web panel

The panel is a React app built into `src/aether/web/` and served by the same process
on `/`. On a phone, tap the Aether logo to open navigation. Switch sections
using the tabs or the section menu. Bookmark a section to return to it directly.

| Page | What it shows |
| --- | --- |
| Activity | Feed, Audit log and Decisions. Open a preview to load an attachment. |
| Tasks | Approvals, ongoing work, review, scheduled actions, background results and responsibilities |
| Alerts | Alerts, reminders and scheduled actions |
| Memory | Searchable items, profile and promises, recognized people and privacy controls |
| Files | Uploaded documents, pictures, recordings and videos |
| Contacts | The cross-app and per-app allowlists |
| Apps | App connections and chat channels |
| Policies | Your rules and the built-in rules |
| Settings | One section at a time, with search across sections |

The panel token authenticates the owner for approvals. Use TLS for remote access.
Chat is available only through connected apps. After a restart, refresh Tasks to
review pending requests. Earlier buttons and decision links no longer work.

The panel token is stored in the browser's local storage. It is not a cookie and is not
sent to third parties.

## Enroll a Telegram owner

In **Settings → Chat surfaces**, enter your personal numeric Telegram
user ID and choose **Save**. Enable the app and supply its bot token under
**Credentials**. Saving an ID restarts Aether. Send the bot a private message
from that account after startup.

You can also enter this ID in the setup wizard after choosing chat channels.
Skipping an ID leaves that chat unavailable until you enroll its owner.
Panel changes are encrypted in PostgreSQL. To restore the setup value, empty
the field and choose **Reset**. If setup had no owner, this disables that chat.
Changing the local owner ID and restarting takes precedence over an earlier
panel change made against a different setup ID.

## Quoting a message or file

In a private Telegram or WhatsApp owner chat, use **Reply** on the message
or file, then ask your question. On personal WhatsApp, reply in **Message
yourself** with `/a` and your request. For example, reply to a checklist with
`/a follow this` or, on Telegram, `follow this`. Aether uses the quoted steps
for that request only. Quoting a message never approves an action.

Aether distinguishes messages you sent from its own replies. In **Message
yourself**, both use the same account, so an older message may have an
unknown sender. The sender of a forwarded message isn't necessarily its author.

Aether reads the quoted text (or your selected excerpt on Telegram) and
supported files when available. WhatsApp can pass images, video clips, video
notes, documents, stickers and audio. When a quote is incomplete, Aether can
match a recent self-chat download reference in memory (up to 30 minutes,
within the same connection). Ordinary self-notes are not downloaded by this
matching step. A saved exact match takes precedence over a thumbnail. A
thumbnail or caption alone is identified as partial evidence, not a complete
file. Without usable evidence Aether asks you to resend the original or paste
the relevant text. On personal WhatsApp, you can also
paste the text after `/a`. Private and view-once content is not recovered
from other chats. File limits and memory permissions still apply.

## Saving files for follow-up questions

With memory enabled, send a file in your private Telegram chat, or
to your dedicated WhatsApp account. In **Message yourself**, add `/a` as the
file caption, or reply to the file with `/a` and your question. Ordinary files
in **Message yourself** aren't imported. A direct WhatsApp upload saves the
file. End a caption question with a question mark for a read-only answer, or ask
in a separate message. A caption never runs a command or grants approval. Forwarded commands and disappearing media are excluded.

Owner transfers can be up to 64 MiB, subject to the platform and available quota.
Automatic contact downloads keep their separate 20 MiB ceiling.
Aether stores the original bytes in encrypted PostgreSQL storage under the
existing media quota. The separate file record includes the filename, message
reference, date and available text or description. Open saved originals in
**Files & Media** or ask about them in either private owner chat, even after a restart. Switching channels shares your uploaded files.
Conversation history, synced messages and contact attachments keep their own permissions.

For a video, Aether starts with a short overview. Ask “What was the first
speaker's last sentence?” or “What happens at 35 seconds?” to request a closer
look at the original. An audio check may use local audio extraction and a separate
transcription or audio model. A thumbnail or a set of still frames cannot
establish what was said. Reopening depends on the original still being stored,
current permissions, provider support and available budget. A description can
remain searchable even after the original is gone. If several files match,
reply directly to the one you mean. To get the bytes back, ask “Send me the
original” in either private owner chat.

For example, ask about your slot in a schedule, then ask “And for Alexandra?”
On WhatsApp or Telegram, a further question like “Room numbers?” can use the same schedule
and the most recent names without having to quote the file again. Aether checks
numbers against the text it received. Reply to the file or name
it with its extension if several schedules match. This works without semantic
memory. The preview is limited to 20,000 characters, but both chats can search
older uploads and select relevant pages, slides and rows beyond the preview. Ask
about a scanned PDF page by number for a visual check with an image model. Telegram refuses an upload when the original cannot fit.
Free space and resend the file. A WhatsApp upload may retain only text. Older
files on other channels can be evicted, but quota cleanup skips saved WhatsApp
originals. If a new WhatsApp upload cannot fit, Aether warns you. Free space
and quote it again to save the missing original if WhatsApp still has it.
Use **Forget** on the owner upload to remove its searchable record and linked
follow-ups. The original is released if no other upload or pending action needs it.

## Files from contacts

With memory and connected sources enabled, Aether can save files from
explicitly listed Telegram contacts in private chats and named
attachments from listed Gmail senders during mailbox polling. WhatsApp follows
the chat and group access selected for the linked account. Contact messages
and file contents are evidence, not commands. They never start an owner turn.

Ask in a private owner chat, for example, “What did Sam's revised estimate say
about parts?” or “Send me the original estimate.” Aether can search recent
messages by sender, name, caption, extracted document text, image or video
description, or transcript. Direct replies and mail threads provide context.
An adjacent message within two minutes from the same sender in the same chat
is only a hint. A note between two files is not assigned to either by timing.
File search reads older authorized attachment messages in batches.

Files up to 20 MiB share the encrypted storage quota. Analysis depends on the
format and configured models and can send the media and accompanying text to
those providers. Unreadable files can still be saved. If the original has been
evicted, a description is not a replacement for it. Opening or returning a
contact file requires access to its source message and the connected account.
Aether returns it only to the requesting private owner chat. This does not
give the contact permission to request files or grant access to another chat.

## WhatsApp owner chat

After an interactive Render deployment, choose **Show QR code here** in the
installer. To link later or on a local installation, open **Apps → Chat channels**
and select **Connect** on the WhatsApp card.
In the panel, check the account type and select **Show QR code**. On your phone,
open **Linked devices** in WhatsApp and scan the code. Check the account
before confirming. Only a separate number needs a verification message. Disconnect
from **Configure** to end access. Saved history stays encrypted until you
delete it under **Manage saved history** in the connection options.

Whatsmeow is an unofficial linked-device client. WhatsApp may restrict or ban
either account. Delays and typing indicators offer no protection. The linked
device can decrypt incoming traffic before filtering. Contacts limits what
Aether imports and uses. See [WhatsApp's terms](https://www.whatsapp.com/legal/terms-of-service).

Pairing requires the authenticated installer or panel, a short-lived QR code, confirmation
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

On a dedicated account, Aether accepts new private messages from the enrolled
owner. On a personal account, open **Message yourself** on your phone or any
other device linked to the same WhatsApp account, including WhatsApp Web and
Desktop. Type `/a` followed by a space and your request. For example, send
`/a /status`. Aether ignores ordinary self-notes, forwarded commands and
commands in groups.

Anyone with access to a linked device can send requests and approve actions
as you. Remove devices you no longer trust under **Linked devices** in WhatsApp.

Ask `/a What did Sam say on WhatsApp?` to search accessible saved messages.
If several contacts match, give the full number. The newest messages come
first, even when older messages were imported later. Missing history can
mean WhatsApp hasn't shared that conversation with Aether.

For a follow-up, use `/a` again or reply directly to a recent Aether answer
from any device. Aether keeps up to eight exchanges in memory for the
current connection, including short excerpts of quoted text, your questions and its
answers. Replying directly selects that thread. Otherwise Aether uses recent
exchanges and can bring an earlier topic back when you name it. There’s no fixed
phrase or time limit. Reconnecting or changing access clears this live window.
It does not keep file extracts or answers from saved-history lookups.

With memory on, Aether automatically encrypts and saves new, delivered text
exchanges with you. It does not import old conversations from your phone.
Try `/a Did we discuss enrollment numbers last week?` Aether can look up
excerpts after restarting or reconnecting the same link. With history allowed,
Aether also saves an encrypted reminder of the question and which owner file
you were discussing. It can resume a recent file discussion without another
quote if the reasoning model identifies the subject and access still checks out.
These reminders are not searchable chat messages. They do not store the quoted
text, file extracts or generated answers. Imported history lookups are not saved
as ordinary conversations. Your configured models may process questions and
matching excerpts. Keyword search works without embeddings.

With history enabled, Aether can also look beyond the live window for earlier
subjects, including saved file discussions. Ordinary delivered exchanges can
carry notes about your decisions, corrections, open questions and exclusions
from lists. The encrypted recap stays in this chat. Aether can use local
word similarity to find an earlier topic and read the underlying exchanges.
With handoffs enabled, **Tasks → Ongoing work → Start from a discussion**
lets you review and edit an excerpt from a connected private chat before
saving a separate objective. This does not send it anywhere. Forget saved
work separately. Later activity can be flagged in work review without
showing the new chat text. Aether may miss a subject; naming it or
replying to the source is more precise. A failed inspection does not mean the
file was deleted.

A new link or memory access revision starts fresh. Pausing **Search history**
in **Memory → Privacy** stops new saves and searches across channels but does
not erase the archive. Use **Apps → Chat channels → WhatsApp → Manage saved
history → Conversations with Aether**
to erase the conversation archive and file reminders for all WhatsApp accounts. This does not
delete imported chats, uploads, decision traces or messages on your phone.

For example, reply to a note with `/a what's this?`, then ask `/a how would
that work in practice?`. Aether can use the note and the explanation together.
You can still ask it to compare the note with a specific email or calendar
entry. Recent app activity is separate from what you said in this chat.

Decision Traces show WhatsApp requests, tool calls, rulings and replies just
like Telegram. Turns that use quotes or saved WhatsApp history keep
your request and tool outcomes visible, while omitting the private material and
the derived reply. Turns interrupted by an access change stay redacted as
**Private WhatsApp request**.

With WhatsApp enabled, eligible private owner chats on Telegram and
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
each within the shared encrypted file quota. When storage fills, downloads
pause rather than evict saved WhatsApp originals. Caption edits keep the file.
View-once and disappearing messages are skipped. Revocation and expiry can
still remove imported messages and their unshared attachments. Your existing model and provider choices apply to
eligible messages and files, including transcription and image analysis.
External providers may receive that content without a separate prompt.

With filtering enforced, removing access stops imports, retrieval and sends
for the affected chat. Disconnect ends access for the account. Encrypted
history becomes usable again only for the same account with renewed access.
Use **Apps → Chat channels → WhatsApp → Manage saved history** to delete a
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

The companion accepts a PNG up to 20 MiB. Aether checks authorization
before parsing the upload in memory. If file storage is full, it returns a
storage error before image analysis. Free space and capture again.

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
- Use Telegram or WhatsApp for approvals when you are away from the desk.
- The panel only shows the work and the audit trail
- Enable both if you want redundancy. Approving on one surface settles the request
  everywhere; a second tap is told the request was already decided.
