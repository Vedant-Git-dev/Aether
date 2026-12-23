import { useEffect, useState } from "react";
import { useData } from "../store.jsx";
import { api, hasToken } from "../lib/api.js";
import { plainText, appLabel, describeSkill } from "../lib/describe.js";
import { fmtTime } from "../lib/format.js";
import { Button, Card, SectionLabel } from "../components/ui.jsx";
import { NoToken } from "../components/EmptyState.jsx";
import ApprovalCard from "../components/ApprovalCard.jsx";
import Priorities from "../components/Priorities.jsx";

function Directions() {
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
  return <Card className="p-5 text-sm">
    <strong>Ongoing responsibilities</strong>
    <p className="my-2 text-ink-2">Tell Aether once what to keep checking and what to prepare. It revisits each responsibility until you pause or remove it. You can save up to eight. Your configured model receives your instructions, profile and selected sources. When Background work is on, Aether checks permitted new mail even if this list is empty. Routine mail drafts stay private. Decisions and requested reports go to all connected private owner chats. Edits and deletions apply to the shared saved copy, not to messages already delivered. Ask there to find, revise, delete or send a draft.</p>
    {settings && <>
      {!settings.enabled && <p className="mb-3">Checks are off. Review <a href="#/settings" className="underline">background settings</a> before enabling them.</p>}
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

export default function Home() {
  const { approvals, approvalUi, decide } = useData();
  const [rows, setRows] = useState(null);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    if (!hasToken()) return;
    let active = true;
    api("/api/proactive/tasks", { cache: "no-store" }).then(data => { if (active) setRows(data.tasks); })
      .catch(() => { if (active) { setRows(null); setNote("Could not load background work."); } });
    return () => { active = false; };
  }, [revision]);
  if (!hasToken()) return <Card><NoToken /></Card>;

  async function feedback(row, verdict) {
    setBusy(true);
    try {
      const response = await api(`/api/proactive/tasks/${row.id}/decide`, {
        method: "POST", headers: { "content-type": "application/json" },
        body: JSON.stringify({ verdict, reference: row.actions[verdict] }),
      });
      setNote(plainText(response.note || "Feedback recorded."));
    } catch { setNote("Could not confirm your feedback. Check the latest results."); }
    finally { setBusy(false); setRevision(n => n + 1); }
  }

  const prepared = rows?.filter(t => t.skill === "preparation" && t.status === "done" && t.result && t.options.length && !t.feedback);
  const active = rows?.filter(t => ["running", "pending", "waiting"].includes(t.status));
  const latest = rows?.find(t => t.skill === "preparation");
  return <div className="mx-auto max-w-6xl">
    <div className="mb-6 flex flex-wrap items-center justify-between gap-3 border-b border-line pb-5">
      <h2 className="text-2xl font-semibold tracking-tight">Your day</h2>
      <Button disabled={busy} onClick={() => { setNote(""); setRevision(n => n + 1); }}>Refresh work</Button>
    </div>
    <div className="grid gap-6 lg:grid-cols-[minmax(0,2fr)_minmax(18rem,1fr)]">
      <div className="min-w-0">
        {approvals.length > 0 && <>
          <SectionLabel className="mb-2">Needs your decision</SectionLabel>
          <Card className="mb-6">{approvals.map(a => <ApprovalCard key={a.id} a={a} ui={approvalUi[a.id] || {}} onDecide={decide} />)}</Card>
        </>}
        <SectionLabel className="mb-2">Private deliveries</SectionLabel>
        {note && <p role="status" className="mb-3 text-sm">{note}</p>}
        {latest?.status === "failed" && <p className="mb-3 text-sm">The last check did not finish. <a className="underline" href="#/tasks">Review Tasks</a></p>}
        {prepared?.length === 0 && latest?.status !== "failed" && <Card className="mb-6 p-5 text-sm text-ink-2">No new work to review. Check delivery history in <a href="#/tasks" className="underline">Tasks</a>.</Card>}
        {prepared?.map(row => <Card key={row.id} className="mb-5 p-5 text-sm">
          <div className="mb-3 text-xs text-ink-3">Prepared {fmtTime(row.created_at)}</div>
          <p>{plainText(row.result)}</p>
          <div className="mt-4 flex flex-wrap items-center gap-2">
            {row.options.map(v => <Button key={v} disabled={busy} onClick={() => feedback(row, v)}>{v === "approve" ? "Useful" : "Dismiss"}</Button>)}
            <span className="text-xs text-ink-3">Feedback only. Nothing will be sent.</span>
          </div>
        </Card>)}
        <Priorities key={revision} />
      </div>
      <aside className="min-w-0 space-y-5">
        <Card className="p-5 text-sm"><strong>In progress</strong>
          {active?.length === 0 && <p className="mt-2 text-ink-2">No background work in progress.</p>}
          {active?.map(row => <p className="mt-2" key={row.id}>{describeSkill(row.skill)} · {row.status === "waiting" ? "Waiting" : row.status === "pending" ? "Queued" : "Working"}</p>)}
          {latest && <p className="mt-3 text-xs text-ink-3">Last check started {fmtTime(latest.created_at)}</p>}
          <a className="mt-3 inline-block underline" href="#/tasks">All tasks and results</a>
        </Card>
        <Directions />
      </aside>
    </div>
  </div>;
}
