import { useEffect, useState } from "react";
import { api } from "../lib/api.js";
import { appLabel } from "../lib/describe.js";
import { Button, Card } from "./ui.jsx";

export default function Responsibilities() {
  const [settings, setSettings] = useState(null);
  const [items, setItems] = useState([]);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const path = "/api/settings/responsibilities";
  function load(data) {
    setSettings(data);
    setItems(data.items.map(item => ({ ...item, searches: item.searches.join("\n"), pages: item.pages.join("\n") })));
  }
  useEffect(() => {
    let active = true;
    api(path, { cache: "no-store" }).then(data => { if (active) load(data); })
      .catch(() => { if (active) setNote("Could not load your responsibilities."); });
    return () => { active = false; };
  }, []);
  function change(next) { setItems(next); setNote(""); }
  function update(index, patch) {
    change(items.map((item, i) => i === index ? { ...item, ...patch } : item));
  }
  const lines = value => value.split("\n").map(q => q.trim()).filter(Boolean);
  const payload = items.map(({ text, searches, apps, pages, paused }) => ({
    text: text.trim(), searches: lines(searches), apps, pages: lines(pages), paused,
  }));
  const invalid = payload.some(item => !item.text || (!item.apps && !item.searches.length && !item.pages.length)
    || item.pages.length > 8 || item.pages.some(url => !url.startsWith("https://") || url.length > 1024)
    || item.searches.length > 8 || item.searches.some(q => q.length > 240));
  const dirty = settings && JSON.stringify(payload) !== JSON.stringify(settings.items);
  async function save(value) {
    setBusy(true);
    try {
      const data = await api(path, {
        method: "PUT", headers: { "content-type": "application/json" },
        body: JSON.stringify({ items: value }),
      });
      load(data);
      setNote(data.items.length ? "Responsibilities saved." : "Responsibilities cleared. Background mail checks are unchanged.");
    } catch { setNote("Could not save your responsibilities."); }
    finally { setBusy(false); }
  }
  return <Card className="mt-6 p-5 text-sm">
    <strong>Ongoing responsibilities</strong>
    <p className="my-2 text-ink-2">Add up to eight recurring checks. Aether sends your instructions, profile and selected sources to your configured model.</p>
    <details className="mb-3 text-ink-2">
      <summary>Delivery and privacy</summary>
      <p>Background work checks permitted new mail even with an empty list. Routine drafts stay private. Decisions and requested reports go to all connected private owner chats.</p>
      <p>Edits and deletions affect the shared copy. Delivered messages stay in chat, where you can find, revise, delete or send drafts.</p>
    </details>
    {settings && <>
      {!settings.enabled && <p className="mb-3">Checks are off. Review <a href="#/settings/proactive" className="underline">background settings</a> before enabling them.</p>}
      {settings.channels.length ? <p className="mb-3">Private chats: {settings.channels.map(name => appLabel(name)).join(", ")}</p> : <p>Checks wait until a private owner chat is connected.</p>}
      {items.map((item, i) => <fieldset key={i} disabled={busy} className="min-w-0 border-t border-line py-3">
        <label className="block font-medium">Responsibility {i+1}
          <textarea rows={4} maxLength={4000} className="aether-field mt-2 w-full resize-y p-3 text-sm"
            placeholder="What should Aether watch and prepare?" value={item.text} onChange={e => update(i, { text: e.target.value })} />
        </label>
        <label className="my-2 flex gap-2"><input type="checkbox" checked={item.apps} onChange={e => update(i, { apps: e.target.checked })} />Read permitted connected apps</label>
        <label className="block">Public searches (optional)
          <textarea rows={2} className="aether-field mt-2 w-full resize-y p-3 text-sm" value={item.searches} onChange={e => update(i, { searches: e.target.value })} />
        </label>
        <p className="mb-2 text-xs text-ink-3">Use public topics only. Aether may add “latest news”, “official updates” or “evidence” to refine a search. Up to eight topics of 240 characters each.</p>
        <label className="block">Public pages (optional)
          <textarea rows={2} className="aether-field mt-2 w-full resize-y p-3 text-sm" value={item.pages} onChange={e => update(i, { pages: e.target.value })} />
        </label>
        <p className="mb-2 text-xs text-ink-3">One public HTTPS address per line, up to eight. Do not include links with private access tokens.</p>
        <label className="mb-3 flex gap-2"><input type="checkbox" checked={item.paused} onChange={e => update(i, {paused:e.target.checked})} />Pause this responsibility</label>
        <Button onClick={() => change(items.filter((_, n) => i !== n))}>Remove</Button>
      </fieldset>)}
      {invalid && <p className="text-xs">Include a description and at least one source for each responsibility. Check the limits and use public HTTPS addresses.</p>}
      <div className="mt-3 flex flex-wrap gap-2">
        <Button disabled={busy || items.length >= 8} onClick={() => change([...items, {text: "", searches: "", apps: true, pages: "", paused: false}])}>Add responsibility</Button>
        {dirty && <Button kind="primary" disabled={busy || invalid} onClick={() => save(payload)}>Save responsibilities</Button>}
        {settings.items.length > 0 && <Button disabled={busy} onClick={() => { if (window.confirm("Clear all ongoing responsibilities? Background mail checks are unchanged.")) save([]); }}>Clear responsibilities</Button>}
      </div>
      {dirty && <p className="mt-2 text-xs">Changes apply only after saving.</p>}
    </>}
    {note && <p role="status" className="mt-2">{note}</p>}
  </Card>;
}
