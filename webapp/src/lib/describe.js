// The plain-language layer: no raw tool name, no raw rule id, no raw
// outcome string ever reaches the screen. Ported from the old panel's
// describe functions with the wording made professional — the structure
// and the plain-language guarantees are unchanged.
//
// personName needs the people list; the store bridges it in via
// setPeople() (same failure mode as before: names fall back to handles).

let people = [];

export function setPeople(list) {
  people = list || [];
}

export function personName(platform, handle) {
  if (!handle) return "someone";
  if (handle === "user") return "you";
  const match = people.find((p) => p.handles.some((hd) => hd.handle === handle && (!platform || hd.platform === platform)));
  return match ? match.display_name : handle;
}

export const ACTOR_LABELS = {
  agent: "Aether", scheduler: "Scheduled check", system: "Aether (automatic)", user: "You",
  owner: "You", routine: "Alert", worker: "Background worker",
};

// last-resort rendering for any internal token with no explicit label —
// "poll:unread" → "Poll unread", never the raw string
export function humanize(text) {
  const words = String(text || "").replace(/[_:]+/g, " ").trim();
  return words ? words[0].toUpperCase() + words.slice(1) : "";
}

export const AUDIT_DECISIONS = {
  allow: "Allowed", approve: "Held for approval", require_approval: "Held for approval",
  deny: "Blocked", filtered: "Filtered out", info: "Noted",
  error: "Failed before the gate",
};

export const OUTCOME_LABELS = {
  "parked for approval": "Awaiting your approval",
  "executed after approval": "Completed after your approval",
  "could not run after approval": "Could not run after approval",
  "WhatsApp message queued": "WhatsApp message queued for sending",
  "WhatsApp message canceled": "WhatsApp message canceled before sending",
  "WhatsApp message expired": "WhatsApp message expired before sending",
  "WhatsApp message refused": "WhatsApp message refused",
  "Confirmed WhatsApp chat access": "Confirmed WhatsApp chat access",
  "Deleted WhatsApp history": "Deleted WhatsApp history",
  "WhatsApp message accepted": "WhatsApp accepted the message",
  "WhatsApp message delivered": "WhatsApp confirmed delivery",
  "WhatsApp message read": "WhatsApp marked the message as read",
  "approval expired": "Expired without a decision",
  "Change settings in the panel. Nothing was changed.": "Settings changes require the panel. Nothing changed.",
  "changed from the panel": "You made this change from the panel",
  "stored encrypted — value never recorded": "Saved an app key (value not recorded)",
  "entity note added": "Saved a note about someone",
  "identities merged": "Recognised two accounts as one person",
  "new identity created": "Recorded a new person",
  "error": "The action failed",
  "refused": "The action was declined",
  "unavailable": "The action was unavailable",
  "scheduled action cancelled": "Scheduled action cancelled",
  "action scheduled": "Scheduled for later",
  "source poll": "Routine poll",
  "filtered by contact allowlist": "Sender is not on your contact list",
  "read-only tool, no side effects": "Read-only; nothing was changed",
  "internal tool, touches only Aether's own state": "Only touched Aether's own memory",
  "reaches an external system or is hard to undo": "Requires approval — it changes something outside Aether",
  "unknown tool — held for a human decision": "Unrecognized action — held for your decision",
  "changes who Aether listens to, what it may do, or what it's connected to — the user decides that with one tap":
    "Changes who Aether listens to or what it's connected to — requires your approval",
  "an unrecognized config path can never apply silently — held for the user to look at":
    "An unrecognized setting — held for your review",
  // the background worker's lifecycle rows, as they land on the audit page
  "opportunity claimed as a pending task": "Picked up a piece of background work",
  "task done": "Finished a piece of background work",
  "task failed": "A piece of background work failed",
  "task feedback recorded": "Noted your verdict on background work",
  // the alert path: an alert or reminder the user asked for
  "alert armed": "Alert set",
  "alert paused": "Alert paused",
  "alert resumed": "Alert resumed",
  "alert updated": "Alert updated",
  "alert removed": "Alert stopped",
  "reminder delivered": "Reminder delivered",
  "alert action fired": "Alert action ran",
};

export const TRACE_KINDS = {
  turn: "Conversation",
  alert: "Alert",
  routine: "Alert",
  scheduled: "Scheduled",
  carry_out: "Approved action",
};

// audit outcomes that close an approval's story — the "recently decided"
// strip is carved out of the already-polled audit feed, no extra endpoint
export const DECIDED_OUTCOME = /^(approved|denied) by \w+$/;
export const SETTLED_OUTCOMES = new Set([
  "executed after approval", "could not run after approval", "approval expired",
]);

export function describeRule(rule) {
  if (!rule) return "";
  if (BUILTIN_PLAIN[rule]) return BUILTIN_PLAIN[rule][0];
  if (rule === "config:poll_tools") return "Your regular polls";
  if (rule.startsWith("user:")) {
    const text = describeToolPattern(rule.slice(5));
    return `Your rule: ${text[0].toLowerCase()}${text.slice(1)}`;
  }
  return "";
}

export function describeOutcome(outcome) {
  if (!outcome) return "";
  if (outcome === "uncertain") return "Unconfirmed. Check the destination before trying again.";
  if (outcome === "partial") return "Partly complete. Check the remaining work.";
  if (outcome === "pending") return "Waiting for review.";
  if (OUTCOME_LABELS[outcome]) return OUTCOME_LABELS[outcome];
  // "approved by user" is the only shape in practice — decided_by defaults to
  // "user" — but an older row could name a surface, so keep the fallback plain
  const decided = /^(approved|denied) by (\w+)$/.exec(outcome);
  if (decided) {
    const word = decided[1] === "approved" ? "Approved" : "Denied";
    return decided[2] === "user" ? `${word} by you` : `${word} by you via ${appLabel(decided[2])}`;
  }
  // policy.py's fallback reason for a user rule without a note
  const userRule = /^user rule ['"](.+)['"]$/.exec(outcome);
  if (userRule) {
    const text = describeToolPattern(userRule[1]);
    return `Your rule: ${text[0].toLowerCase()}${text.slice(1)}`;
  }
  if (outcome.startsWith("handle linked")) return "Linked an account to someone you know";
  return "See the decision record";
}

const APP_NAMES = {
  gmail: "Email", mail: "Email", email: "Email", outlook: "Email",
  calendar: "Calendar", gcal: "Calendar",
  slack: "Slack", whatsapp: "WhatsApp", whatsapp_upload: "WhatsApp upload", telegram: "Telegram", teams: "Teams",
  github: "GitHub", drive: "Drive", docs: "Docs", linkedin: "LinkedIn",
  filesystem: "Files", fs: "Files",
  phone: "Phone (SMS)", sms: "Phone (SMS)", call: "Phone call",
  memory: "Aether's memory",
};

const VERBS = [
  [/^(send|forward)$/, "Sending"], [/^reply$/, "Replying to"], [/^(post|publish)$/, "Posting"],
  [/^(delete|remove)$/, "Deleting"], [/^cancel$/, "Cancelling"], [/^(pay|transfer)$/, "Paying or transferring"],
  [/^invite$/, "Inviting people to"], [/^book$/, "Booking"], [/^create$/, "Creating"],
  [/^(update|edit|modify)$/, "Changing"], [/^(write|upload)$/, "Writing"], [/^(note|remember|save)$/, "Saving"],
  [/^(read|get|fetch|list|search|find|query|watch)$/, "Reading"],
];

const NOUNS = { email: "email", emails: "email", mail: "email", message: "messages", messages: "messages",
  msg: "messages", chat: "chats", chats: "chats", event: "events", events: "events",
  file: "files", files: "files", issue: "issues", issues: "issues", note: "notes", notes: "notes",
  channel: "channels", channels: "channels", contact: "contacts", contacts: "contacts" };

const DEFAULT_NOUN = { Email: "email", Calendar: "events", Slack: "messages", Telegram: "messages",
  Teams: "messages", GitHub: "issues", Files: "files",
  Drive: "files", Docs: "documents" };

const NATIVE_TOOLS = {
  "whatsapp.send": "Sending a WhatsApp message",
  whatsapp__send: "Sending a WhatsApp message",
  send_whatsapp: "Sending a WhatsApp message",
  memory_search: "Searching memory",
  inspect_work: "Checking saved work",
  change_work: "Updating saved work",
  "drafts__inspect": "Checking saved drafts",
  "responsibilities__add": "Save an ongoing responsibility",
  add_responsibility: "Save an ongoing responsibility",
  "drafts__change": "Changing a saved draft",
  inspect_drafts: "Checking saved drafts",
  change_draft: "Changing a saved draft",
  "work__inspect": "Checking saved work",
  "work__change": "Updating saved work",
  memory_forget: "Forgetting that memory",
  note_entity: "Saving a note about someone",
  entity_merge: "Recognising two accounts as the same person",
  entity_resolve: "Linking an account to a person",
  get_pending_approvals: "Checking what's awaiting your approval",
  schedule_action: "Scheduling an action for later",
  request_screen_capture: "Requesting a screenshot",
  send_chat_message: "Messaging you",
  get_config: "Reading its configuration",
  set_config: "Changing its configuration",
  explain_decision: "Explaining a past decision",
  verify_integrity: "Verifying the audit chain",
  // legacy names still resolve to plain words, never their old vocabulary
  create_routine: "Setting an alert",
  list_routines: "Listing alerts",
  set_routine_enabled: "Pausing or resuming an alert",
  delete_routine: "Removing an alert",
  create_watch: "Setting an alert",
  list_watches: "Listing alerts",
  set_watch_enabled: "Pausing or resuming an alert",
  delete_watch: "Removing an alert",
  watch: "An alert you asked for",
  list_alerts: "Listing alerts",
  create_alert: "Setting an alert",
  offer_alert: "Offering an alert",
  update_alert: "Updating an alert",
  delete_alert: "Removing an alert",
  alert: "An alert you asked for",
  web_fetch: "Reading a web page",
  web_search: "Searching the web",
  proactive_task: "Background work",
  // the provider-safe wire names the model calls now; the legacy names
  // above stay for old traces, approvals and scheduled actions
  "tools__search": "Looking for the right tool",
  "tools__load": "Loading the tools it needs",
  "memory__search": "Searching memory",
  "memory__note": "Saving a note about someone",
  "memory__forget": "Forgetting that memory",
  "approvals__list": "Checking what's awaiting your approval",
  "schedule__create": "Scheduling an action for later",
  "screen__capture": "Requesting a screenshot",
  "media__find": "Finding a stored file",
  "media__view": "Inspecting a stored file",
  "media__share": "Sharing a stored file",
  "media__generate": "Making an image",
  "media__edit": "Editing a stored video",
  "message__send": "Messaging you",
  "message__note": "Messaging you",
  "message__reply": "Answering you",
  "message__notify": "Telling you",
  "message__ask": "Asking you",
  "routines__create": "Setting an alert",
  "routines__list": "Listing alerts",
  "routines__enable": "Pausing or resuming an alert",
  "routines__delete": "Removing an alert",
  "watches__create": "Setting an alert",
  "watches__list": "Listing alerts",
  "watches__enable": "Pausing or resuming an alert",
  "watches__delete": "Removing an alert",
  "alerts__list": "Listing alerts",
  "alerts__create": "Setting an alert",
  "alerts__offer": "Offering an alert",
  "alerts__update": "Updating an alert",
  "alerts__delete": "Removing an alert",
  "traces__explain": "Explaining a past decision",
  "audit__verify": "Verifying the audit chain",
  "config__get": "Reading its configuration",
  "config__set": "Changing its configuration",
  "workspace__read": "Reading its workspace notes",
  "workspace__search": "Searching its workspace notes",
  "workspace__remember": "Writing a workspace note",
  "workspace__rewrite": "Updating its identity file",
  "workspace__promote": "Promoting a workspace note",
  "workspace__finish_setup": "Finishing first-run setup",
  "web__fetch": "Reading a web page",
  "web__search": "Searching the web",
};

const EXTRA_SOURCES = { screen: "Screen", web: "Web", user: "You", agent: "Aether" };

// action idioms the verb/noun tables can't phrase — keyed by the
// provider action, lowercase ("who_am_i" from GMAIL_WHO_AM_I)
const ACTION_IDIOMS = {
  who_am_i: (appName) => `Checking the connected ${appName ? `${appName} ` : ""}account`,
};

// direct provider actions whose name alone would read as the wrong act;
// composio keeps its own older fallback (the backend supplies `plain` for
// every live row, so this only matters for legacy rows)
const PROVIDER_ACTION_IDIOMS = {
  list_messages: (appName) => `Checking ${appName && appName !== "Email" ? appName : "the mail"}`,
  get_message: (appName) => `Reading an email${appName && appName !== "Email" ? ` in ${appName}` : ""}`,
  send_email: (appName) => `Sending an email${appName && appName !== "Email" ? ` from ${appName}` : ""}`,
  create_draft: (appName) => `Drafting an email${appName && appName !== "Email" ? ` in ${appName}` : ""}`,
  send_draft: (appName) => `Sending a draft${appName && appName !== "Email" ? ` from ${appName}` : ""}`,
  get_profile: (appName) => `Checking the connected ${appName ? `${appName} ` : ""}account`,
  list_events: () => "Checking the calendar",
  create_event: () => "Creating the event",
  update_event: () => "Updating the event",
  delete_event: () => "Deleting the event",
  freebusy: () => "Checking availability",
  list_issues: () => "Checking the GitHub issues",
  get_issue: () => "Reading the GitHub issue",
  create_issue: () => "Opening the GitHub issue",
  comment_on_issue: () => "Commenting on the GitHub issue",
  list_pull_requests: () => "Checking the pull requests",
  get_pull_request: () => "Reading the pull request",
  comment_on_pull_request: () => "Commenting on the pull request",
  list_notifications: () => "Checking GitHub notifications",
  search: (appName) => `Searching ${appName || "GitHub"}`,
  list_files: () => "Checking the Drive files",
  get_file: () => "Reading the Drive file",
  create_folder: () => "Creating the Drive folder",
  create_document: () => "Creating the document",
  read_document: () => "Reading the document",
  append_text: () => "Adding to the document",
  create_post: () => "Publishing the LinkedIn post",
};

export function appLabel(source) {
  if (!source) return "";
  const key = String(source).toLowerCase();
  return APP_NAMES[key] || EXTRA_SOURCES[key] || key[0].toUpperCase() + key.slice(1);
}

// a contact rule's platform — "*" is the platform-agnostic entry, never a
// bare asterisk on the screen
export function platformLabel(platform) {
  if (!platform || platform === "*") return "Any platform";
  return appLabel(platform);
}

export function describeTool(name, rule) {
  if (rule === "builtin:mcp-approval" && name) {
    const [server, ...action] = name.split("__");
    const label = humanize(action.join(" ").replace(/[^a-z0-9]+/gi, " ").toLowerCase());
    return `Run “${label}” on ${humanize(server)}? This server action may change data.`;
  }
  if (!name) return "An action";
  if (NATIVE_TOOLS[name]) return NATIVE_TOOLS[name];
  if (name.startsWith("ingest:")) return `Receiving a message on ${appLabel(name.slice(7))}`;
  return describeName(name);
}

const PARAM_LABELS = {
  to: "To", cc: "Cc", recipient: "To", recipients: "To", chat: "Chat", channel: "Channel", handle: "To",
  chat_ref: "To",
  subject: "Subject", title: "Title", body: "Message", text: "Message", message: "Message", content: "Message",
  start: "When", when: "When", run_at: "When", end: "Until", date: "Date", location: "Where",
  attendees: "People", amount: "Amount", note: "Note", query: "Looking for",
  repo: "Repository", number: "Number", state: "State", labels: "Labels",
  assignees: "People", head: "From", base: "Into", draft: "Draft", milestone: "Milestone",
};

export function friendlyValue(value) {
  if (value === null || value === undefined || value === "") return "";
  if (Array.isArray(value)) return value.map(friendlyValue).filter(Boolean).join(", ");
  if (typeof value === "object") return Object.values(value).map(friendlyValue).filter(Boolean).join(" · ");
  const text = String(value);
  if (/^\d{4}-\d{2}-\d{2}T/.test(text)) return new Date(text).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
  return text.length > 280 ? `${text.slice(0, 280)}…` : text;
}

export function paramRows(params) {
  return Object.entries(params || {})
    .filter(([k, v]) => !k.startsWith("_") && !DROP_KEYS.has(k.toLowerCase()))
    .map(([k, v]) => {
      if (isIdKey(k)) return [fieldLabel(k), hasContent(v) ? ID_REFERRAL : ""];
      if (LABEL_KEYS.has(k.toLowerCase())) return ["Labels", renderLabels(v)];
      return [PARAM_LABELS[k.toLowerCase()] || fieldLabel(k), friendlyValue(v)];
    })
    .filter(([, value]) => value !== "");
}

// Gmail's own label tokens, read as words. The noise labels are dropped —
// INBOX says nothing a person wants, and CATEGORY_* collapses to the plain
// word for the bucket.
const LABEL_WORDS = {
  unread: "Unread", important: "Important", starred: "Starred", sent: "Sent",
  draft: "Draft", trash: "Trash", spam: "Spam", inbox: "",
  category_personal: "Personal", category_social: "Social",
  category_promotions: "Promotions", category_updates: "Updates",
  category_forums: "Forums",
};

function labelWord(token) {
  const key = String(token).toLowerCase();
  if (key in LABEL_WORDS) return LABEL_WORDS[key];
  if (key.startsWith("category_")) return "Updates";
  if (key.startsWith("label_")) return humanize(key.slice(6));
  return humanize(key);
}

export function renderLabels(value) {
  const list = Array.isArray(value) ? value : String(value || "").split(/[,\s]+/);
  const words = list.map(labelWord).filter(Boolean);
  return [...new Set(words)].join(", ");
}

// keys that carry nothing a person reads — an "unread" flag is already said
// through the "Unread" label above it
const DROP_KEYS = new Set(["unread", "is_unread", "raw", "internal", "result_cursor"]);
const LABEL_KEYS = new Set(["label_ids", "labels", "labelids"]);

export function quote(text, max = 200) {
  const clean = String(text).replace(/\s+/g, " ").trim();
  return `“${clean.length > max ? `${clean.slice(0, max)}…` : clean}”`;
}

// Collapse every balanced {...} span to an ellipsis — a JSON blob pasted
// into model text never renders. An unterminated "{" stays literal.
function collapseJson(text) {
  const s = String(text);
  let out = "";
  let i = 0;
  const isJsonArray = (at) => {
    let j = at + 1;
    while (j < s.length && /\s/.test(s[j])) j++;
    return s[j] === "{" || s[j] === '"' || s[j] === "[";
  };
  while (i < s.length) {
    const ch = s[i];
    if (ch === "{" || (ch === "[" && isJsonArray(i))) {
      const open = ch;
      const close = ch === "{" ? "}" : "]";
      let depth = 0;
      let j = i;
      for (; j < s.length; j++) {
        if (s[j] === open) depth++;
        else if (s[j] === close) { depth--; if (depth === 0) break; }
      }
      if (depth === 0) { out += "…"; i = j + 1; continue; }
    }
    out += ch;
    i++;
  }
  return out;
}

// Model-authored text (reasoning, replies, errors) can still mention a raw
// tool name or paste a JSON result — transcribe both before it renders.
export function plainText(text, exact = false) {
  const cleaned = collapseJson(text)
    .replace(/\b(?:whatsapp\.send|send_whatsapp)\b/gi, "sending a WhatsApp message")
    .replace(/\b[\w.:-]+@(?:s\.whatsapp\.net|g\.us|lid)\b|\bgroup-[a-f0-9]{32}\b/gi, "WhatsApp chat")
    .replace(/\b(?:write-\d+|poll:[a-z_]+|action_(?:done|failed|denied|partial|pending|uncertain))\b/gi, "an action")
    .replace(/\b(?:image|video|audio|application)\/[a-z0-9.+-]+\b/gi, "file")
    .replace(/\b(?:builtin|default|user|routine|config):[\w-]+/gi, "a permission rule")
    .replace(/\b\d{4}-\d\d-\d\d[T ]\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)?/g, t => readableDate(t) || "a recorded time")
    .replace(/[\p{Extended_Pictographic}\p{Regional_Indicator}\p{Emoji_Modifier}\uFE0F\u200D\u20E3]/gu, "")
    .replace(/\b[a-z][a-z0-9]*__[A-Za-z0-9_]+\b/g, (m) => {
      const plain = describeTool(m);
      return plain[0].toLowerCase() + plain.slice(1);
    })
    .replace(/(\w)[ \t]+\[[ \t,;]*\](?=[.,;!?]|$)/gm, "$1")
    // Keep the reference meaningful, including in older stored notes.
    .replace(/\[[ \t]*[EP]\d+[^\]\n]*\]/g,
      tag => /[,;]/.test(tag.split("|")[0]) ? "the sources" : "the source")
    .replace(/\[finding[-_ ]?\d+\]|\bfinding[-_ ]?\d+\b/gi, "the finding")
    .replace(/\bsource_ids?\b/gi, "sources");
  return exact ? cleaned : cleaned.replace(/[ \t]{2,}/g, " ").trim();
}

export function summarizeResult(result) {
  if (!result) return "";
  let parsed = null;
  try { parsed = JSON.parse(result); } catch { /* plain text */ }
  if (Array.isArray(parsed)) return parsed.length ? `Found ${parsed.length} new item${parsed.length === 1 ? "" : "s"}` : "Nothing new";
  if (parsed && typeof parsed === "object") {
    // composio-style envelopes: unwrap {successful, data, error, log_id},
    // keeping any display_name seen along the way — and never fall through
    // to quoting the raw JSON
    let core = parsed;
    let display = "";
    for (let i = 0; i < 3 && core && typeof core === "object" && !Array.isArray(core); i++) {
      if (typeof core.display_name === "string" && core.display_name) display = core.display_name;
      const keys = Object.keys(core);
      if (!(core.data && typeof core.data === "object")) break;
      if (!keys.every((k) => ["successful", "data", "error", "log_id", "display_name"].includes(k))) break;
      core = core.data;
    }
    if (core && typeof core === "object" && !Array.isArray(core)) {
      const who = core.from || core.sender || core.organizer;
      const what = core.subject || core.title || core.summary || core.text;
      const bits = [who ? `from ${personName("", who)}` : "", what ? quote(what, 140) : ""].filter(Boolean);
      if (bits.length) return plainText(bits.join(" — "));
      const identity = display || core.email || core.name || "";
      if (identity) return plainText(identity);
    }
    return "The call returned data";
  }
  return quote(plainText(result), 140);
}

export function describeEvent(e) {
  const p = e.payload || {};
  const app = appLabel(e.source);
  if (e.kind === "chat_message") {
    // the handle lives under _sender (events.py SENDER_KEY), not at the top
    const handle = p.handle || (p._sender && p._sender.handle) || "";
    const platform = (p._sender && p._sender.platform) || e.source;
    const who = handle ? personName(platform, handle) : "someone";
    return { title: who === "you" ? `You wrote on ${app}` : `Chat with ${who} on ${app}`, detail: p.text ? quote(p.text) : "" };
  }
  // the agent's own acts — the payload carries the raw tool name and the
  // raw result text, so this branch never touches paramRows. `plain` is
  // written by the backend on every new row and backfilled at read time
  // for old ones; it is still model-adjacent text, so plainText scrubs it
  if (e.source === "agent" && (p.plain || p.tool)) {
    if (p.plain) return { title: plainText(p.plain), detail: p.detail ? summarizeResult(String(p.detail)) : "" };
    const what = describeTool(p.tool);
    const prefix = e.kind === "action_failed" ? "Failed — " : e.kind === "action_denied" ? "Not run — you denied " : "";
    const title = `${prefix}${what[0].toLowerCase()}${what.slice(1)}`;
    return { title, detail: p.detail ? summarizeResult(String(p.detail)) : "" };
  }
  if (e.kind === "screen_capture") {
    const people = Array.isArray(p.people) && p.people.length ? ` · people: ${p.people.join(", ")}` : "";
    return { title: `Looked at your screen${p.app ? ` — ${p.app}` : ""}`, detail: `${p.summary || p.user_note || ""}${people}` };
  }
  if (e.kind === "shared_image") {
    // the handle lives under _sender like every user-authored event
    const handle = p.handle || (p._sender && p._sender.handle) || "";
    const platform = (p._sender && p._sender.platform) || e.source;
    const who = handle ? personName(platform, handle) : "someone";
    const people = Array.isArray(p.people) && p.people.length ? ` · people: ${p.people.join(", ")}` : "";
    const name = p.filename ? ` — ${p.filename}` : "";
    const detail = `${p.description || p.caption || ""}${people}`;
    return { title: who === "you" ? `You shared an image${name}` : `${who} shared an image${name}`, detail };
  }
  if (e.kind === "shared_video") {
    // same sender shape as every user-authored event
    const handle = p.handle || (p._sender && p._sender.handle) || "";
    const platform = (p._sender && p._sender.platform) || e.source;
    const who = handle ? personName(platform, handle) : "someone";
    const name = p.filename ? ` — ${p.filename}` : "";
    const detail = `${p.description || p.caption || ""}${p.transcript ? (p.description || p.caption ? " · " : "") + p.transcript : ""}`;
    return { title: who === "you" ? `You shared a video${name}` : `${who} shared a video${name}`, detail };
  }
  if (e.kind === "shared_audio") {
    const handle = p.handle || (p._sender && p._sender.handle) || "";
    const platform = (p._sender && p._sender.platform) || e.source;
    const who = handle ? personName(platform, handle) : "someone";
    const name = p.filename ? ` — ${p.filename}` : "";
    // a transcript is spoken words — quoted like chat, never raw
    const words = p.transcript ? quote(p.transcript, 200) : p.description || "";
    return { title: who === "you" ? `You shared a voice note${name}` : `${who} shared a voice note${name}`, detail: words };
  }
  if (e.kind === "shared_doc") {
    const handle = p.handle || (p._sender && p._sender.handle) || "";
    const platform = (p._sender && p._sender.platform) || e.source;
    const who = handle ? personName(platform, handle) : "someone";
    const name = p.filename ? ` — ${p.filename}` : "";
    // file content is arbitrary text — plainText collapses any JSON blob a
    // config file might contain before it renders
    const detail = p.text ? quote(plainText(p.text), 200) : "No readable text was found in it";
    return { title: who === "you" ? `You shared a document${name}` : `${who} shared a document${name}`, detail };
  }
  if (e.kind === "delivery_failed") {
    const where = p.surface ? appLabel(p.surface) : "a chat surface";
    return { title: `A reply didn't reach ${where}`, detail: p.text ? quote(plainText(p.text), 200) : "" };
  }
  if (e.kind.startsWith("poll:")) {
    const noun = DEFAULT_NOUN[app] || "updates";
    const detail = p.result !== undefined ? summarizeResult(p.result)
      : [p.from ? `from ${personName(e.source, p.from)}` : "", p.subject || p.title ? quote(p.subject || p.title, 140) : ""].filter(Boolean).join(" — ");
    const title = app === "Email" || app === "Calendar" ? `Checked your ${app.toLowerCase()}` : `Checked ${app} for new ${noun}`;
    return { title, detail };
  }
  if (e.kind === "mail" || e.kind === "email") return describeMail(e, p);
  const words = e.kind.replace(/[_:]+/g, " ").trim();
  const fields = paramRows(p).map(([k, v]) => `${k} ${v}`).join(" · ");
  return { title: `${words[0].toUpperCase()}${words.slice(1)} on ${app}`, detail: fields };
}

// One mail as a person reads it: sender, subject, the date in their own
// timezone, and a single clean preview. The Gmail ids, label tokens and the
// duplicate snippet/message pair never reach the screen.
function describeMail(e, p) {
  const rawFrom = p.from || p.from_name || p.sender || p.address || "";
  const named = /^\s*(.*?)\s*<[^>]+>\s*$/.exec(String(rawFrom));
  const fromName = named ? named[1] : String(rawFrom);
  const who = fromName && fromName.includes("@") ? personName(e.source, fromName) : fromName;
  const subject = p.subject || p.title || "";
  const rawTime = e.at || e.occurred_at || p.date || p.occurred_at || "";
  const parsed = rawTime ? new Date(rawTime) : null;
  const when = parsed && !Number.isNaN(parsed.getTime())
    ? parsed.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })
    : "";
  // one preview: the snippet, else the body — never both
  const preview = p.snippet || p.preview || p.text || p.body || "";
  const title = `Email · ${subject || "no subject"}${who ? ` from ${who}` : ""}`;
  const detail = [when, preview ? quote(plainText(preview), 200) : ""].filter(Boolean).join(" — ");
  return { title, detail };
}

// A trace observation carries the backend's raw log line —
// "2026-10-10 14:47 mail/poll:unread (salience 7): {"from": …}" — which is
// exactly the kind of internal text the panel never shows. Parse the event
// payload back out and describe it like a live event instead.
export function describeObservation(o) {
  let payload = {};
  const m = /\):\s*(\{.*\})\s*$/s.exec(o.line || "");
  if (m) { try { payload = JSON.parse(m[1]); } catch { payload = {}; } }
  const { title, detail } = describeEvent({ source: o.source, kind: o.kind, payload });
  return detail ? `${title} — ${detail}` : title;
}

// A recalled memory's line is the backend's own plain citation —
// "[related memory — OSY.pdf, page 3] …" or "[related memory — @vedant on
// telegram, 2026-09-30] …". Unwrap it into "where: what", so the where
// stays in front and nothing internal leaks through.
export function describeRecall(r) {
  const m = /^\[related memory — (.*)\]\s*(.*)$/s.exec(r.line || "");
  const where = m ? m[1] : "";
  const text = m ? m[2] : r.line || "";
  return where ? `${where}: ${quote(text, 220)}` : quote(text, 220);
}

// The remembered-items list: the backend authors one plain sentence per item
// (`plain`), so the panel only ever shows that — this is the fallback for a
// row without one, keyed off the item's own shape, never the raw kind token.
export function describeMemoryItem(item) {
  if (!item) return "";
  if (item.plain) return plainText(item.plain);
  const { title } = describeEvent({ source: item.source, kind: item.kind, payload: {} });
  return title;
}

// the kinds of stored claim, as the memory page names them
export const CLAIM_KIND_LABELS = {
  evidence: "Temporary source",
  fact: "Knows",
  commitment: "Promise",
  summary: "Summary",
};

export function describeClaimKind(kind) {
  return CLAIM_KIND_LABELS[kind] || humanize(kind);
}

// How an alert speaks: right away, or collected into a digest. The stored
// token never renders; an unknown one falls back to plain words.
const ALERT_STYLES = {
  immediate: "Right away",
  digest: "Batched",
};

export function describeAlertStyle(style) {
  return ALERT_STYLES[style] || humanize(style);
}

// A legacy trigger is a condition dict ({source, kind, from, contains}) —
// render it as a plain when-clause, never the raw dict or kind token.
export function describeTrigger(trigger) {
  if (!trigger) return "";
  if (typeof trigger === "string") return humanize(trigger);
  const parts = [];
  if (trigger.source && trigger.source !== "*") parts.push(appLabel(trigger.source));
  if (trigger.kind && trigger.kind !== "*") {
    parts.push(
      trigger.kind.startsWith("poll:")
        ? `new ${humanize(trigger.kind.slice(5)).toLowerCase()}`
        : humanize(trigger.kind),
    );
  }
  if (trigger.from && trigger.from !== "*") parts.push(`from ${personName(trigger.source, trigger.from)}`);
  if (trigger.contains) parts.push(`mentioning ${quote(trigger.contains, 60)}`);
  return parts.length ? `When ${parts.join(" · ")}` : "On any event";
}

function cleanPattern(pattern) {
  return pattern.replace(/^\^|\$$/g, "").replace(/\\b/g, "").replace(/\\/g, "");
}

function describeName(name) {
  const wildcard = /[.*+?\[\]]/;
  let [app, action] = name.includes("__") ? name.split("__") : ["", name];
  const direct = app !== "composio";
  // composio actions are UPPER_SNAKE with the toolkit as the first word —
  // composio__GMAIL_SEND_EMAIL reads as gmail, never as "composio" (mirrors
  // _action_words in src/aether/agent/tools.py)
  if (!direct && action) {
    const [toolkit, ...rest] = action.toLowerCase().split("_");
    app = toolkit;
    action = rest.join("_");
  }
  const appName = app && !wildcard.test(app) ? (APP_NAMES[app.toLowerCase()] || app[0].toUpperCase() + app.slice(1)) : "";
  if (!action || wildcard.test(action) && !/[a-z]{3,}/i.test(action.replace(/[.*+?\[\]]/g, ""))) {
    return appName ? `Anything in ${appName}` : "Any action";
  }
  const idiom = ACTION_IDIOMS[action.toLowerCase()]
    || (direct ? PROVIDER_ACTION_IDIOMS[action.toLowerCase()] : null);
  if (idiom) return idiom(appName);
  const words = action.replace(/[.*+?\[\]]/g, " ").toLowerCase().split(/[_\s]+/).filter(Boolean);
  const verbHit = words.map((w) => VERBS.find(([re]) => re.test(w))).find(Boolean);
  const noun = words.map((w) => NOUNS[w]).find(Boolean) || (appName && DEFAULT_NOUN[appName]) || "";
  if (!verbHit) {
    const phrase = words.join(" ");
    return appName ? `${phrase[0].toUpperCase()}${phrase.slice(1)} in ${appName}` : `${phrase[0].toUpperCase()}${phrase.slice(1)}`;
  }
  const verb = verbHit[1];
  const object = noun || "anything";
  const redundant = (appName === "Email" && noun === "email") || (appName === "Files" && noun === "files");
  return appName && !redundant ? `${verb} ${object} on ${appName}` : `${verb} ${object}`;
}

export function describeToolPattern(pattern) {
  const cleaned = cleanPattern(pattern).replace(/^\((.*)\)$/, "$1");
  const group = /^([^()|]*)\(([^()]+)\)([^()|]*)$/.exec(cleaned);
  const parts = group ? group[2].split("|").map((alt) => group[1] + alt + group[3]) : cleaned.split("|");
  return parts.map((part) => describeName(part.replace(/[()]/g, "")))
    .map((text, i) => (i ? text[0].toLowerCase() + text.slice(1) : text)).join(" or ");
}

// The background worker's own words — the raw skill names ("followups",
// "research", "media") and verdict words ("approved", "revised",
// "discarded") never reach the screen.
export const SKILL_LABELS = {
  followups: "Following up on something you said",
  research: "Background research",
  preparation: "Checking mail and ongoing responsibilities",
  media: "Notes on a file you shared",
};

export function describeSkill(name) {
  return SKILL_LABELS[name] || humanize(name);
}

export const FEEDBACK_LABELS = {
  approved: "Approved",
  revised: "Sent back for changes",
  discarded: "Discarded",
};

export function describeFeedback(feedback) {
  if (!feedback) return "";
  return FEEDBACK_LABELS[feedback] || humanize(feedback);
}

// who first wrote a profile entry — "human" is one typed straight into the
// workspace file by hand, past the confirmation flow
export const PROFILE_SOURCES = {
  agent: "Aether noticed",
  user: "You said",
  human: "You wrote",
};

export function describeProfileSource(source) {
  return PROFILE_SOURCES[source] || humanize(source);
}

export const DECISION_LABELS = {
  allow: "Runs automatically",
  approve: "Requires approval",
  require_approval: "Requires approval",
  deny: "Never allowed",
};

export const BUILTIN_PLAIN = {
  "builtin:expired-page": ["Page unavailable", "The previous read no longer grants access to this page. Request a fresh read."],
  "builtin:mcp-approval": ["Connected server action", "This server action may change data and needs your approval each time."],
  "builtin:panel-only": ["Settings changes", "Only you can change settings in the panel. Approving a chat request cannot change them."],
  "builtin:config-tune": ["Chat-driven settings change", "A settings change made in chat (agent behavior, memory importance or provider settings) — it applies immediately."],
  "builtin:config-security": ["A security-sensitive settings change", "A change to your contacts, authorization, messaging or app servers — it always waits for your approval."],
  "builtin:internal": ["Aether's own records", "Remembering people and details, setting reminders, and requesting a screenshot only touch Aether's own memory."],
  "builtin:manifest": ["A tool that may run without asking", "This tool's own declared rule allows it."],
  "builtin:manifest-approval": ["A tool that always asks", "This tool's own declared rule always asks you before it runs."],
  "builtin:owner-only": ["Only your own words", "This tool runs only from your own message or a card you approved."],
  "builtin:risky": ["Anything that reaches the outside world", "Sending, replying, posting, deleting, cancelling, paying, booking, inviting or creating something always waits for your approval."],
  "builtin:read-only": ["Read-only actions", "Reading, searching and listing your mail, chats and calendar — nothing is changed."],
  "builtin:web-research": ["Web research", "Reading a web page or running a web search — nothing is changed, and what comes back is only information."],
  "builtin:walk-connect": ["Connecting an app from the /apps walk", "You completed the connect walk for this app in chat — the walk itself serves as your approval."],
  "builtin:oauth-consent": ["Connecting an app by signing in", "The sign-in you completed on the provider's own screen serves as your approval."],
  "default:fail-safe": ["Unrecognized actions", "An action Aether does not recognize is held for your approval before it runs."],
};

// --- the approval card: rendered from the request's own shape -------------
//
// Nothing in this section knows any particular kind of request. Labels
// come from the request's own keys, formats from what the content itself
// is, and the summary from the request's own fields — a request shape
// nobody has seen yet renders the same way, with no code change.

// the request's own key, read as a label — underscores become spaces and
// the first letter comes up. Whatever a future request calls its fields,
// they label themselves; there is no mapping to keep in sync.
export function fieldLabel(key) {
  const words = String(key).replace(/_+/g, " ").trim();
  return words ? words[0].toUpperCase() + words.slice(1) : "(empty)";
}

// a timestamp-shaped string reads as the date it names — a raw ISO value
// never reaches the screen (the same shape friendlyValue transcribes)
export function readableDate(text) {
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/.test(String(text))) return "";
  const when = new Date(text);
  return Number.isNaN(when.getTime())
    ? ""
    : when.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });
}

// a string that is itself a serialized object or list unpacks into one —
// raw JSON never reaches the screen, but nothing is dropped either
export function structuredValue(value) {
  if (typeof value !== "string") return null;
  const s = value.trim();
  if (!(s.startsWith("{") || s.startsWith("["))) return null;
  try {
    const parsed = JSON.parse(s);
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch {
    return null;
  }
}

// ```-fenced spans split a text into code and prose; the language tag on
// the opening fence is dropped. An unclosed fence makes the rest code —
// the text is never swallowed by a missing marker.
export function splitFences(text) {
  const segments = [];
  let rest = String(text);
  while (rest) {
    const open = rest.indexOf("```");
    if (open === -1) {
      segments.push({ code: false, text: rest });
      break;
    }
    if (open > 0) segments.push({ code: false, text: rest.slice(0, open) });
    const after = rest.slice(open + 3);
    const close = after.indexOf("```");
    const block = close === -1 ? after : after.slice(0, close);
    const nl = block.indexOf("\n");
    // the block's first line is the info string ("bash") when it spans
    // lines — drop it; a single-line block is the code itself
    segments.push({ code: true, text: nl === -1 ? block : block.slice(nl + 1) });
    if (close === -1) break;
    rest = after.slice(close + 3);
  }
  return segments.filter((s) => s.text !== "");
}

// whole-value shape detectors — a value's display comes from what the
// value itself is, never from the field that carried it
export function isUrl(text) {
  return /^https?:\/\/\S+$/i.test(String(text));
}

export function isPath(text) {
  const s = String(text);
  if (!s || /\s/.test(s)) return false;
  if (/^[A-Za-z]:[\\/]/.test(s)) return true;
  if (s.startsWith("/") || s.startsWith("~/") || /^\.{1,2}\//.test(s)) return true;
  return s.includes("/") && !s.includes("://") && !/[?#]/.test(s);
}

export function isDiff(text) {
  const s = String(text);
  return s.startsWith("diff --git ") || (/^--- /m.test(s) && /^\+\+\+ /m.test(s));
}

// a field whose key names an internal reference — "thread_id", "media_id",
// a plain "id" — carries a token that points at a record elsewhere, not
// words a decision can be made from. This is the one value rule keyed to
// the field rather than the content: an opaque token is indistinguishable
// from any other string until its key names it. The card points at the
// decision record's exact copy instead of printing the token.
export function isIdKey(key) {
  const k = String(key);
  return k === "id" || k.endsWith("_id");
}

// true when a value carries anything — an empty id is still just "(empty)"
export function hasContent(value) {
  if (value === null || value === undefined || value === "") return false;
  if (Array.isArray(value)) return value.length > 0;
  if (typeof value === "object") return Object.keys(value).length > 0;
  return true;
}

export const ID_REFERRAL = "(kept in the decision record)";

export function describeResult(result, limit) {
  if (result.status === "uncertain") return "Unconfirmed. Check the destination before trying again.";
  if (result.status === "partial") return "Partly complete. Check the remaining work.";
  if (result.status === "pending") return "Waiting for review.";
  const summary = summarizeResult(String(result.result));
  if (result.plain_result) return summary;
  return result.is_error ? `Failed — ${summary.slice(0, limit)}` : summary;
}

const WORK_ACTIONS = {
  delegate: "Plan draft checks", continue_checks: "Continue checks", stop_checks: "Stop checks", propose_checks: "Suggest draft checks",
  preview_handoff: "Prepare handoff", handoff: "Review handoff", revoke_handoff: "Remove handoff",
  start: "Start work", select: "Select", rename: "Rename", redirect: "Redirect",
  progress: "Confirm progress", wait: "Mark waiting", pause: "Pause", resume: "Resume",
  cancel: "Cancel work", finish: "Accept and finish", reopen: "Reopen", archive: "Archive",
  add_output: "Add output", revise_output: "Save revision", request_revision: "Request changes",
  select_output: "Select this version", remove_output: "Remove output",
  link: "Link a reference", forget: "Forget work",
  accept_method: "Review and accept", revise_method: "Edit method", restore_method: "Restore previous method",
  remove_method: "Remove method", reject_method: "Dismiss suggestion",
  local: "Only this objective", matching: "Same conversation and identical success criteria",
};

export function describeWork(action) {
  return WORK_ACTIONS[action] || humanize(action);
}

export function describeNotice(item) {
  if (item.uncertain) return "Delivery unconfirmed. No automatic retry.";
  if (item.notified) return "Notice delivered.";
  if (item.queue_only) return "Listed here only. Separate alerts and reminders keep their own settings.";
  return "Not yet announced.";
}

export function describeFile(file) {
  const types = { image: "Image", audio: "Recording", video: "Video", document: "Document" };
  const sources = {
    telegram: "Telegram", whatsapp_upload: "WhatsApp", generated: "Created by Aether",
    edit: "Edited by Aether", screen: "Screen capture", workbench: "Work result",
  };
  return {
    title: plainText(file.title) || "Untitled file",
    source: sources[file.origin] || "Saved file",
    type: types[file.kind] || "File",
    state: file.working ? "Preparing for search" : file.prepared ? "Ready" : "Original only",
    detail: plainText(file.plain || ""),
    parents: file.parents.map((name) => plainText(name)).filter(Boolean).join(", "),
    size: new Intl.NumberFormat(undefined, { style: "unit", unit: "kilobyte", maximumFractionDigits: 1 }).format(file.size / 1000),
  };
}
