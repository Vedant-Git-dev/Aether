import { useEffect, useState } from "react";
import { api } from "../lib/api.js";
import { describeNotice, plainText } from "../lib/describe.js";
import { Button, Card, Loading } from "./ui.jsx";

const path = "/api/work/review";

function Delivery({ page, save }) {
  function adjust(event) {
    event.preventDefault();
    const data = new FormData(event.currentTarget);
    save("adjust", data.get("destination"), {
      daily: data.has("daily"), interrupt: data.has("interrupt"), hour: Number(data.get("hour")),
    });
  }
  return <form className="grid gap-2" onSubmit={adjust}>
    <p>Optional notices say why to open Tasks, without titles, counts or draft text. They respect quiet hours and the daily limit. Choose the chat again after a restart or reconnection.</p>
    {page.disconnected && <p role="status">The selected chat is no longer connected. Notices are paused.</p>}
    <label>Private destination <select name="destination" className="bg-subtle" defaultValue={page.destinations.find(d => d.selected)?.target || ""}>
      <option value="">No chat selected</option>
      {page.destinations.map(d => <option value={d.target} key={d.target}>{plainText(d.plain)}</option>)}
    </select></label>
    <label><input type="checkbox" name="daily" defaultChecked={page.daily} /> Daily brief for new changes</label>
    <label>Earliest hour ({plainText(page.timezone.replaceAll("_", " "))}) <select className="bg-subtle" name="hour" defaultValue={page.hour}>
      {Array.from({ length: 24 }, (_, h) => <option key={h} value={h}>{String(h).padStart(2, "0")}:00</option>)}
    </select></label>
    <label><input type="checkbox" name="interrupt" defaultChecked={page.interrupt} /> Notify me when a check needs a decision or is near its time limit</label>
    <div><Button type="submit">Save notice settings</Button></div>
  </form>;
}

export default function WorkReview() {
  const [page, setPage] = useState(null);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const [reload, setReload] = useState(0);
  useEffect(() => {
    let live = true;
    api(path).then(data => { if (live) setPage(data); })
      .catch(() => { if (live) setNote("Could not load work review."); });
    return () => { live = false; };
  }, [reload]);

  async function save(action, target = "", options = {}) {
    if ((options.daily || options.interrupt) && !target) {
      setNote("Choose a verified private chat for notices.");
      return;
    }
    setBusy(true);
    try {
      const data = await api(path, { method: "POST", headers: { "content-type": "application/json" },
        body: JSON.stringify({ version: page.version, action, target, ...options }) });
      setPage(data);
      setNote(action === "off" ? "Review stopped and feedback removed." : "Review updated.");
    } catch {
      setPage(null);
      setNote("Could not confirm this change. Refresh the review queue before trying again.");
    } finally { setBusy(false); }
  }

  if (!page && !note) return <Loading />;
  if (page && !page.available && !page.enabled) {
    return <p>Work review is unavailable. Check <a href="#/memory/controls" className="underline">memory privacy settings</a>.</p>;
  }
  return <Card role="region" aria-label="Work review" className="mb-6 p-4 text-sm">
    <fieldset disabled={busy} className="grid min-w-0 gap-3">
      <div className="flex flex-wrap items-center gap-3">
        <strong>Work review</strong>
        <Button onClick={() => { setPage(null); setNote(""); setReload(n => n + 1); }}>Refresh review queue</Button>
      </div>
      <p role="status">{note}</p>
      {page && !page.enabled && <>
        <p>Review recent objectives created here, linked promises and draft checks privately. No messages until you choose a chat and enable notices.</p>
        <div><Button onClick={() => save("observe")}>Start private review</Button></div>
      </>}
      {page?.enabled && <>
        {!page.available ? <p>Review paused. Check background work and memory access.</p> : <>
          {page.full && <p>Notice history is full. Stop and restart review to clear it. Current changes can appear again.</p>}
          {!page.items.length && <p>No changes to review.</p>}
          {[true, false].map(brief => {
            const items = page.items.filter(i => i.brief === brief);
            return items.length > 0 && <div key={String(brief)}>
              <strong>{brief ? "Today’s brief" : "Review queue"}</strong>
              {items.map(i => <div key={i.target} className="my-2 rounded border border-line p-3 break-words">
                <strong>{plainText(i.title)}</strong>
                <p>{plainText(i.plain)}</p><p>{describeNotice(i)}</p>
                <div className="mt-2 flex flex-wrap gap-2">
                  <Button onClick={() => save("seen", i.target)}>Mark reviewed</Button>
                  <Button onClick={() => save("snooze", i.target)}>Snooze one hour</Button>
                  <Button onClick={() => save("dismiss", i.target)}>Dismiss change</Button>
                </div>
              </div>)}
            </div>;
          })}
          <p>Reviewing or dismissing hides this change without approving anything. Snoozing hides it for an hour. Two consecutive dismissals mute that kind of notice.</p>
          {page.kinds.map(k => <div className="flex flex-wrap items-center gap-2" key={k.kind}>
            <span>{plainText(k.plain)}: {k.sent} announced, {k.snoozed} snoozed, {k.dismissed} dismissed</span>
            <Button onClick={() => save(k.muted ? "restore" : "mute", k.kind)}>{k.muted ? "Unmute" : "Mute"} {plainText(k.plain).toLowerCase()}</Button>
          </div>)}
          <Delivery key={page.version} page={page} save={save} />
        </>}
        <p>Stopping clears review settings, notice history and feedback. Saved work, previous messages, daily counts, alerts and requested reminders remain.</p>
        <div><Button kind="deny" onClick={() => save("off")}>Stop and clear review</Button></div>
      </>}
    </fieldset>
  </Card>;
}
