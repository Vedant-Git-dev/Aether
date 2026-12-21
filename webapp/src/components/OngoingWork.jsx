import { useEffect, useState } from "react";
import { api } from "../lib/api.js";
import { describeWork, plainText } from "../lib/describe.js";
import { Button, Card, SectionLabel } from "./ui.jsx";

const DETAILS = {
  objective: "Objective", constraints: "Constraints", success: "Success criteria",
  progress: "Last confirmed progress", next_step: "Next step", blocker: "Waiting for",
  decision: "Last decision", closed_as: "Closed as",
};
const NOTES = {
  progress: "What progress can you confirm?", wait: "What decision or condition is needed?",
  resume: "How was the blocker resolved?", finish: "What result are you accepting?",
};
const WARNINGS = {
  forget: "Remove this objective and clear recent focus? This cannot be undone. Messages, linked records, approvals and execution history remain.",
  cancel: "Stop this objective and keep its history? This does not undo actions or cancel separate jobs or approvals.",
  redirect: "Replace the objective, constraints, success criteria and next step. Confirmed history stays.",
  archive: "Hide from ongoing work and keep the record for inspection.",
  select: "Set the focus in the original conversation or panel. Nothing moves between chats.",
};
const input = "mt-1 w-full rounded border border-line bg-subtle px-3 py-2";

function Editor({ edit, choices, busy, save, close }) {
  const { action, item } = edit;
  const goal = action === "start" || action === "redirect";
  return (
    <form className="grid gap-3 rounded border border-line p-4 text-sm" onSubmit={save}>
      <strong>{describeWork(action)}{item && `: ${plainText(item.title)}`}</strong>
      {WARNINGS[action] && <p>{WARNINGS[action]}</p>}
      {(action === "start" || action === "rename") && <label>Title<input name="title" className={input} maxLength={120} required /></label>}
      {goal && <>
        <label>Objective<textarea name="objective" className={input} maxLength={1200} required /></label>
        <label>Constraints<input name="constraints" className={input} maxLength={600} /></label>
        <label>Success criteria<input name="success" className={input} maxLength={600} /></label>
      </>}
      {NOTES[action] && <label>{NOTES[action]}<textarea name="note" className={input} maxLength={600} required={action !== "resume" || Boolean(item.blocker)} /></label>}
      {(goal || action === "progress" || action === "resume") && <label>Next step<input name="next_step" className={input} maxLength={500} /></label>}
      {action === "link" && <label>Available references<select name="choice" className={input} required>
        <option value="">Choose a promise, background job, approval or file</option>
        {choices.map((c, i) => <option key={i} value={i}>{plainText(c.plain)}</option>)}
      </select></label>}
      <div className="flex gap-2">
        <Button disabled={busy} type="submit" kind={action === "forget" || action === "cancel" ? "deny" : "approve"}>Confirm change</Button>
        <Button disabled={busy} type="button" onClick={close}>Go back</Button>
      </div>
    </form>
  );
}

export default function OngoingWork() {
  const [page, setPage] = useState(null);
  const [edit, setEdit] = useState(null);
  const [choices, setChoices] = useState([]);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [cursor, setCursor] = useState("");
  const path = cursor ? `/api/work?cursor=${cursor}` : "/api/work";
  useEffect(() => {
    let alive = true;
    api(path).then(d => { if (alive) setPage(d); })
      .catch(() => { if (alive) setNote("Could not load saved work."); });
    return () => { alive = false; };
  }, [path]);

  async function begin(action, item) {
    setNote("");
    if (!item && !globalThis.crypto?.randomUUID) {
      setNote("Open the panel over a secure connection to start work.");
      return;
    }
    setEdit({ action, item, id: item?.id || crypto.randomUUID() });
    if (action === "link") {
      setChoices([]);
      try { setChoices((await api("/api/work/choices")).choices); }
      catch { setNote("Could not check the available references."); }
    }
  }

  async function save(event) {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(event.currentTarget));
    if (edit.action === "link") {
      const ref = choices[values.choice];
      delete values.choice;
      values.kind = ref.kind;
      values.reference = ref.id;
    }
    setBusy(true);
    try {
      const result = await api(`/api/work/${edit.id}`, {
        method: "POST", headers: { "content-type": "application/json" },
        body: JSON.stringify({ ...values, action: edit.action, revision: edit.item?.revision || 0, access_revision: page.access_revision }),
      });
      setNote(plainText(result.plain));
    } catch (err) {
      setNote(err.message?.includes("[object Object]") ? "Check the details before trying again." : plainText(err.message || "Could not verify this change."));
    } finally {
      setEdit(null);
      await refresh();
    }
  }

  async function refresh() {
    setBusy(true);
    try { setPage(await api(path)); }
    catch { setPage(null); setNote("Could not check the latest work. Refresh before trying again."); }
    finally { setBusy(false); }
  }

  if (!note && !page?.enabled && !page?.items.length && !cursor) return null;
  return <section className="mb-6" aria-label="Ongoing work">
    <SectionLabel>Ongoing work</SectionLabel>
    <Card className="grid gap-3 p-4 text-sm">
      <p>Saving an objective never schedules actions or approves a request. Linked records stay independent.</p>
      <p role="status">{note}</p>
      {edit && <Editor edit={edit} choices={choices} busy={busy} save={save} close={() => setEdit(null)} />}
      {!edit && <div className="flex flex-wrap gap-2">
        {page?.enabled && <Button disabled={busy} onClick={() => begin("start")}>Start work</Button>}
        <Button disabled={busy} onClick={refresh}>Refresh work</Button>
        {cursor && <Button disabled={busy} onClick={() => setCursor("")}>First page</Button>}
        {page?.cursor && <Button disabled={busy} onClick={() => setCursor(page.cursor)}>Next page</Button>}
      </div>}
      {page?.items.map(item => <details key={item.id} open={item.status !== "archived"} className="border-t border-line pt-3">
        <summary className="cursor-pointer font-medium">{plainText(item.title)} · {describeWork(item.status)}{item.selected && " · Selected"}</summary>
        {Object.entries(DETAILS).map(([field, label]) => item[field] && <p key={field}>{label}: {plainText(item[field])}</p>)}
        {item.links.map((link, i) => <p key={i}>{plainText(link)}</p>)}
        <div className="mt-2 flex flex-wrap gap-2">{item.actions.map(a => <Button key={a} disabled={busy || Boolean(edit)} onClick={() => begin(a, item)}>{describeWork(a)}</Button>)}</div>
      </details>)}
    </Card>
  </section>;
}
