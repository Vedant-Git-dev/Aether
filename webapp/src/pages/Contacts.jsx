// Who may reach Aether: one app at a time. Pick a connected app, search its
// people, add a handle, or open the door for everyone. Cross-app rules show
// in every app's list, tagged, because they count everywhere. The same lists
// chat's /config edits — every change lands through the same validated,
// persisted path and in the audit log.
import { useEffect, useMemo, useState } from "react";
import PageHead from "../components/PageHead.jsx";
import { Button, Card, Field, Select } from "../components/ui.jsx";
import EmptyState, { NoToken } from "../components/EmptyState.jsx";
import { useToast } from "../components/Toasts.jsx";
import { useData } from "../store.jsx";
import { api, hasToken, whatsapp } from "../lib/api.js";
import { personName, platformLabel, plainText } from "../lib/describe.js";

// what each app's list governs, in the app's own words
const APP_HINTS = {
  gmail: "While filtering is on, Aether only reads mail from these people — plus mail you sent them, and mail you sent yourself. Everything else is dropped before Aether ever sees it.",
  telegram: "Messages from anyone else are dropped before Aether ever sees them.",
  discord: "Messages from anyone else are dropped before Aether ever sees them.",
};

const appTitle = (key) => platformLabel(key === "gmail" ? "email" : key);

export default function ContactsPage() {
  const toast = useToast();
  const { ensurePeople, people } = useData();
  const [state, setState] = useState(null); // {mode, allowlist, apps}
  const [error, setError] = useState("");
  const [selectedApp, setSelectedApp] = useState("");
  const [query, setQuery] = useState("");
  const [groups, setGroups] = useState([]);
  const [contacts, setContacts] = useState([]);
  const [contactRefresh, setContactRefresh] = useState(0);
  const [loadingContacts, setLoadingContacts] = useState(false);
  const [browsing, setBrowsing] = useState(false);
  const [resultLimit, setResultLimit] = useState(50);
  const [busy, setBusy] = useState(false);

  // the dropdown offers only apps that are actually connected
  const connectedApps = (state?.apps || []).filter((app) => app.connected);
  const app = connectedApps.find((a) => a.key === selectedApp) || connectedApps[0];

  // cross-app rules count on every app, so they appear in every app's list
  // and carry their own Remove path
  const wildcard = (state?.allowlist || []).filter(entry => entry.platform !== "whatsapp").map((entry) => ({ ...entry, list: "any" }));
  const wa = app?.key === "whatsapp";
  const dedicated = wa && app.account_mode === "dedicated";
  const directory = useMemo(() => {
    const names = new Map();
    if (!wa || dedicated) return names;
    for (const person of people) {
      for (const { platform, handle } of person.handles) {
        if (platform !== "whatsapp") continue;
        const number = handle.replace(/^(\d+)@s\.whatsapp\.net$/, "+$1").replace(/[ ().-]/g, "");
        if (/^\+[1-9]\d{6,14}$/.test(number) || /^\d+@lid$/.test(handle)) {
          names.set(number, plainText(person.display_name));
        }
      }
    }
    for (const item of [...contacts, ...groups]) {
      names.set(item.handle, plainText(item.label) || names.get(item.handle) || "WhatsApp contact");
    }
    return names;
  }, [wa, dedicated, people, contacts, groups]);
  const label = entry => {
    if (!wa) return personName(entry.platform, entry.handle);
    if (directory.get(entry.handle)) return directory.get(entry.handle);
    if (entry.handle.startsWith("group-")) return "Group unavailable";
    if (entry.handle.endsWith("@lid")) return "Verified account ending in " + entry.handle.split("@")[0].slice(-4);
    return plainText(entry.handle);
  };
  const entries = wa ? app.allowlist : app ? [...app.allowlist, ...wildcard] : [];
  const needle = query.trim().toLowerCase();
  const phoneQuery = /^[+0-9 ().-]+$/.test(needle) ? needle.replace(/[^0-9]/g, "") : "";
  const matchesNumber = handle => phoneQuery && handle.startsWith("+") &&
    handle.replace(/[^0-9]/g, "").includes(phoneQuery);
  const addressLabel = handle => {
    if (handle.startsWith("group-")) return "Group";
    if (handle.endsWith("@lid")) return "Account ending in " + handle.split("@")[0].slice(-4);
    return handle;
  };
  const visible = entries.filter((entry) => {
    if (!needle || (wa && matchesNumber(entry.handle))) return true;
    return [label(entry), entry.handle, platformLabel(entry.platform)]
      .some((value) => value.toLowerCase().includes(needle));
  });
  const listed = new Set(entries.map(e => e.handle));
  const suggestions = wa && (needle || browsing) ? Array.from(directory, ([handle, name]) => ({ handle, name }))
    .filter(({ handle, name }) => !listed.has(handle) && (name.toLowerCase().includes(needle)
      || matchesNumber(handle)))
    .sort((a, b) => a.name.localeCompare(b.name)) : [];
  const canAdd = needle && (!wa || /^\+[1-9]\d{6,14}$/.test(needle.replace(/[ ().-]/g, "")));
  const everyone = app ? (app.mode ?? state.mode) === "off" : false;
  const title = app ? appTitle(app.key) : "";

  useEffect(() => {
    if (!hasToken()) return;
    ensurePeople(); // names win over handles wherever Aether knows the person
    let alive = true;
    api("/api/contacts")
      .then((d) => alive && setState(d))
      .catch((e) => alive && setError(e.message));
    return () => { alive = false; };
  }, []);

  useEffect(() => {
    let active = true;
    setGroups([]);
    setBrowsing(false);
    if (wa && !dedicated) {
      whatsapp("/groups").then(data => active && setGroups(data))
        .catch(() => active && toast("Joined groups are unavailable.", "err"));
    }
    return () => { active = false; };
  }, [wa, dedicated, app?.generation, app?.confirm_scope]);

  useEffect(() => {
    setContacts([]);
    if (!wa || dedicated) return;
    let active = true;
    setLoadingContacts(true);
    let timer;
    const load = (attempt = 0) => whatsapp("/contacts").then(data => {
      if (!active) return;
      setContacts(data);
      setLoadingContacts(false);
      if (attempt < 2) timer = setTimeout(() => load(attempt + 1), 5000 * (attempt + 1));
    }).catch(() => {
      if (!active) return;
      setLoadingContacts(false);
      toast("WhatsApp names are unavailable. You can still enter a number.", "err");
    });
    load();
    return () => { active = false; clearTimeout(timer); };
  }, [wa, dedicated, app?.generation, app?.confirm_scope, contactRefresh]);

  // every write answers with the fresh state, so the page updates in one
  // round-trip — refusals arrive as plain words and only toast
  const write = async (path, opts, okMsg) => {
    setBusy(true);
    try {
      setState(await api(path, opts));
      if (okMsg) toast(okMsg, "ok");
    } catch (err) {
      toast(err.message, "err");
    } finally {
      setBusy(false);
    }
  };

  const jsonOpts = (method, body) => ({
    method,
    headers: { "content-type": "application/json" },
    body: JSON.stringify(body),
  });

  const add = (who = query.trim()) => {
    if (!app) return;
    if (!who) { toast("Type the person's handle first.", "err"); return; }
    write(
      `/api/contacts/apps/${app.key}/allowlist`,
      jsonOpts("POST", { platform: app.key, handle: who }),
      wa ? "Updated WhatsApp access." : `${personName(app.key, who)} can now reach Aether on ${title}.`,
    );
    setQuery("");
    setBrowsing(false);
  };

  const removeEntry = (entry) => {
    // an "any" entry lives in the cross-app bucket — removing it takes it
    // off everywhere, not just this app
    const path = entry.list === "any"
      ? "/api/contacts/allowlist"
      : `/api/contacts/apps/${app.key}/allowlist`;
    write(
      path,
      jsonOpts("DELETE", { platform: entry.platform, handle: entry.handle }),
      wa ? "Updated WhatsApp access." : entry.list === "any"
        ? `${personName(entry.platform, entry.handle)} can no longer reach Aether anywhere.`
        : `${personName(entry.platform, entry.handle)} can no longer reach Aether on ${title}.`,
    );
  };

  const toggleEveryone = () => {
    if (!app) return;
    write(
      `/api/contacts/apps/${app.key}/mode`,
      jsonOpts("PUT", { mode: everyone ? "enforce" : "off" }),
      everyone
        ? `Only the people on the ${title} list can reach Aether now.`
        : `Everyone can reach Aether on ${title} now.`,
    );
  };

  return (
    <div>
      <PageHead
        eyebrow="Privacy"
        title="Contacts"
        sub="Who Aether sees and remembers messages from — one list per app. Pick an app, search its people, or add someone new. The same lists chat's /config edits; changes apply to the next message."
      />
      {!hasToken() ? (
        <Card><NoToken /></Card>
      ) : error ? (
        <Card><EmptyState title="The contact list isn't available." sub={error} /></Card>
      ) : !state ? (
        <div className="py-2 text-sm text-ink-3">Loading…</div>
      ) : !app ? (
        <Card>
          <EmptyState
            title="No app is connected yet."
            sub="Connect an app from Apps, then come back here to choose who can reach Aether on it."
          />
        </Card>
      ) : (
        <Card className="p-5">
          <div className="flex flex-col gap-2 sm:flex-row sm:items-center">
            <Select
              data-testid="contact-app"
              aria-label="App"
              value={app.key}
              disabled={busy}
              onChange={(e) => { setSelectedApp(e.target.value); setQuery(""); }}
              className="sm:w-44"
            >
              {connectedApps.map((a) => (
                <option key={a.key} value={a.key}>{appTitle(a.key)}</option>
              ))}
            </Select>
            {!dedicated && <>
            <Field
              data-testid="contact-search"
              type="text"
              aria-label="Search or add a name"
              placeholder={wa ? "Search people and groups or enter a number with country code" : "Search or add a name"}
              value={query}
              disabled={busy}
              onChange={(e) => { setQuery(e.target.value); setResultLimit(50); }}
              onFocus={() => wa && setBrowsing(true)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && canAdd) add();
                if (e.key === "Escape" && wa) { setQuery(""); setBrowsing(false); }
              }}
              className="min-w-0 flex-1"
            />
            <div className="flex gap-2">
              <Button
                kind="primary"
                data-testid="contact-add"
                disabled={busy || !canAdd}
                onClick={() => add()}
              >
                Add
              </Button>
              <Button
                kind={everyone ? "on" : "neutral"}
                data-testid="contact-everyone"
                aria-pressed={everyone}
                disabled={busy}
                onClick={toggleEveryone}
              >
                Everyone
              </Button>
            </div>
            </>}
          </div>
          {dedicated ? <p className="mt-3 text-sm">All chats and joined groups on this separate number are in scope.</p> : <>
          {wa && <div className="mt-3 space-y-2 text-sm">
            <p>Personal account · {app.account}. Groups include all participants inside the group only.</p>
            {!contacts.length && <div className="flex flex-wrap items-center gap-2 text-ink-2">
              {loadingContacts ? "Looking for contacts…" : <>
                No WhatsApp contacts available yet. You can still enter a full number.
                <Button onClick={() => setContactRefresh(n => n + 1)}>Refresh contacts</Button>
              </>}
            </div>}
            {contacts.length > 0 && needle && !suggestions.length && !visible.length && <p className="text-ink-2">
              No matching WhatsApp contacts or groups yet. Try the full number with country code.
            </p>}
            {suggestions.length > 0 && <ul aria-label="People and groups" className="max-h-56 overflow-y-auto divide-y divide-line rounded-lg border border-line">
              {suggestions.slice(0, resultLimit).map(({ handle, name }) => (
                <li key={handle}>
                  <button type="button" disabled={busy} onClick={() => add(handle)}
                    className="flex w-full items-center justify-between gap-3 px-3 py-2 text-left text-[13px] hover:bg-white/5">
                    <span className="min-w-0 flex-1 truncate">{name}</span>
                    <span className="shrink-0 text-ink-2">{addressLabel(handle)}</span>
                    <span className="text-accent">Add</span>
                  </button>
                </li>
              ))}
              {suggestions.length > resultLimit && <li className="p-2">
                <Button onClick={() => setResultLimit(n => n + 50)}>Show more</Button>
              </li>}
            </ul>}
            {app.confirm_scope && <>
              <p>Access is paused. Review the list and filtering setting before applying them to this account.</p>
              <Button disabled={busy} onClick={() => write("/api/whatsapp/access", jsonOpts("POST", { generation: app.generation }))}>Confirm chat access</Button>
            </>}
          </div>}
          <p className="mt-3 text-[12px] text-ink-2" data-testid="contact-mode-text">
            {wa ? (everyone ? "Filtering is off. All chats are in scope." : "Filtering is on. Only the chats below are in scope.") : everyone
              ? `Everyone can reach Aether on ${title} right now.`
              : `Only the people below can reach Aether on ${title}.`}
          </p>
          {APP_HINTS[app.key] ? (
            <p className="mt-1 text-[11.5px] leading-relaxed text-ink-3">{APP_HINTS[app.key]}</p>
          ) : null}

          {visible.length ? (
            <ul className="mt-3 divide-y divide-line border-t border-line">
              {visible.map((entry) => (
                <li
                  key={`${entry.list}/${entry.platform}/${entry.handle}`}
                  data-testid="contact-row"
                  className="flex items-center justify-between gap-3 py-2.5"
                >
                  <div className="min-w-0">
                    <div className="truncate text-[13px] text-ink">
                      {label(entry)}
                      {entry.list === "any" ? (
                        <span className="ml-2 text-[11.5px] text-ink-3">any app</span>
                      ) : null}
                    </div>
                    <div className="truncate text-[11.5px] text-ink-3">
                      {wa ? (entry.handle.startsWith("group-") ? "WhatsApp group" : directory.has(entry.handle) ? addressLabel(entry.handle) : "WhatsApp") : platformLabel(entry.platform) + " · " + entry.handle}
                    </div>
                  </div>
                  <Button data-testid="contact-remove" disabled={busy} onClick={() => removeEntry(entry)}>
                    Remove
                  </Button>
                </li>
              ))}
            </ul>
          ) : needle ? (
            <p className="mt-3 border-t border-line pt-3 text-[12.5px] text-ink-3">
              {wa ? "No matching chats on your list." : "No one on this list matches that search. Add still puts the typed name on it."}
            </p>
          ) : (
            <div className="mt-3 border-t border-line pt-3">
              <EmptyState
                title="No one is on this app's list yet."
                sub={everyone
                  ? "Everyone can still reach Aether here; this list is ready for when filtering comes back on."
                  : `While filtering is on, anyone not added here is dropped before Aether ever sees them on ${title}.`}
              />
            </div>
          )}
          </>}
        </Card>
      )}
    </div>
  );
}
