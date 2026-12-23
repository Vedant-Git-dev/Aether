import { useEffect, useState } from "react";
import { api } from "../lib/api.js";
import { describePriority } from "../lib/describe.js";
import { Button, Card } from "./ui.jsx";

export default function Priorities({ onChange }) {
  const [page, setPage] = useState(null);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    let active = true;
    api("/api/tasks/priorities")
      .then(data => { if (active) setPage(data); })
      .catch(() => { if (active) setNote("Could not check your saved priorities."); });
    return () => { active = false; };
  }, [revision]);

  function refresh(message = "") {
    setPage(null);
    setNote(message);
    setRevision(n => n + 1);
  }

  async function complete(item) {
    if (!window.confirm(`Mark this as done?\n\n${describePriority(item)}`)) return;
    setBusy(true);
    try {
      await api(`/api/memory/commitments/${item.id}/complete`, { method: "POST" });
      refresh("Marked done.");
      onChange?.();
    } catch {
      refresh("Could not confirm the change. Check the latest list.");
    } finally { setBusy(false); }
  }

  return <Card role="region" aria-label="Saved priorities" className="mb-6 text-sm">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <strong>Saved priorities</strong>
      <Button disabled={busy} onClick={() => refresh()}>Refresh priorities</Button>
    </div>
    {note && <p role="status">{note}</p>}
    {page?.paused ? <p>Priorities paused by your memory settings.</p> : page && <>
      <p className="mt-1 text-xs text-ink-3">From saved work, not a live inbox or calendar check. <a className="underline" href="#/memory">Review possible updates in Memory</a></p>
      {!page.items.length && <p className="mt-3">No open priorities to show here.</p>}
      <div className="mt-3 grid gap-4 md:grid-cols-2">
        {[false, true].map(waiting => {
          const items = page.items.filter(item => item.waiting === waiting);
          return items.length ? <div key={String(waiting)}>
            <strong>{waiting ? "Waiting on others" : "Your next steps"}</strong>
            {items.map(item => <div key={item.id} className="flex items-center justify-between gap-3 border-b border-line py-2">
              <span className="min-w-0 break-words">{describePriority(item)}</span>
              <Button disabled={busy} onClick={() => complete(item)}>Mark done</Button>
            </div>)}
          </div> : null;
        })}
      </div>
    </>}
  </Card>;
}
