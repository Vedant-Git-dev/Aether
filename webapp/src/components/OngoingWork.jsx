import { useEffect, useState } from "react";
import { CheckEditor, CheckProgress } from "./WorkChecks.jsx";
import { ActiveHandoff, HandoffEditor } from "./WorkHandoff.jsx";
import { OutputEditor, OutputHistory } from "./WorkOutputs.jsx";
import { api } from "../lib/api.js";
import { describeWork, plainText } from "../lib/describe.js";
import { Button, Card, Loading } from "./ui.jsx";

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
  stop_checks: "Stop remaining checks? Verified results stay until the checklist is replaced, the draft is removed or the work is forgotten.",
  continue_checks: "Continue the reviewed checks with the original time and cost limits? Confirmed steps will not repeat.",
  revoke_handoff: "End access now and remove the reference? Nothing already delivered will be erased. The original work remains.",
  remove_output: "Remove every version and revision request? Separate sources, approvals and downloaded copies remain.",
  select_output: "Switch to this version and clear any revision request? History stays. Downloading needs a new review.",
  remove_method: "Remove both versions and stop suggesting a method for this objective? Confirmed progress, approvals and execution records remain.",
  reject_method: "Stop suggesting a method for this objective? Confirmed progress stays.",
  restore_method: "Replace the current method with this previous version, including its scope?",
  forget: "Remove this objective, its outputs and recent focus? This cannot be undone. Messages, linked records, approvals and execution history remain.",
  cancel: "Stop this objective and keep its history? This does not undo actions or cancel separate jobs or approvals.",
  redirect: "Replace the objective, constraints, success criteria and next step. This clears the confirmation list and saved method versions.",
  archive: "Hide from ongoing work and keep the record for inspection.",
  select: "Set the focus in the original conversation or panel. Nothing moves between chats.",
};
const input = "mt-1 w-full rounded border border-line bg-subtle px-3 py-2";

const methodFields = { purpose: ["Purpose", 200], steps: ["Steps", 1300], checks: ["Quality checks", 600], exclusions: ["Exclusions", 600] };

function Method({ value }) {
  return <div className="my-2 whitespace-pre-wrap break-words">
    <p>Scope: {describeWork(value.reach)}</p>
    {Object.entries(methodFields).map(([key, [label]]) => <p key={key}>{label}: {plainText(value[key])}</p>)}
  </div>;
}

function Editor({ edit, choices, busy, save, close }) {
  const { action, item } = edit;
  const method = item?.method || item?.suggestion;
  const goal = action === "start" || action === "redirect";
  return (
    <form className="grid gap-3 rounded border border-line p-4 text-sm" onSubmit={save}>
      <strong>{describeWork(action)}{item && `: ${plainText(item.title)}`}</strong>
      {(action === "preview_handoff" || action === "handoff") && <HandoffEditor edit={edit} input={input} />}
      {action === "delegate" && <CheckEditor item={item} input={input} />}
      {action === "restore_method" && <Method value={item.previous_method} />}
      {(action === "accept_method" || action === "revise_method") && <>
        <p>Review every field. This guides planning only. It never grants access or schedules actions. The current request takes priority.</p>
        {Object.entries(methodFields).map(([key, [label, max]]) => <label key={key}>{label}<textarea aria-label={label} name={key} className={input} maxLength={max} defaultValue={plainText(method[key])} required /></label>)}
        <label>Scope<select aria-label="Scope" name="reach" className={input} defaultValue={method.reach}>
          <option value="local">Only this objective</option>
          {item.success && <option value="matching">Same conversation and identical success criteria</option>}
        </select></label>
        {item.success && <p>Success criteria: {plainText(item.success)}</p>}
      </>}
      {edit.output && <p>{plainText(edit.output.title || edit.output.plain)}{edit.version && ` · Version ${edit.version}`}</p>}
      {(action === "add_output" || action === "revise_output") && <OutputEditor edit={edit} choices={choices} input={input} />}
      {action === "request_revision" && <label>What needs to change? This saves a request, not a background job.<textarea className={input} name="note" required maxLength={600} /></label>}
      {WARNINGS[action] && <p>{WARNINGS[action]}</p>}
      {(action === "start" || action === "rename") && <label>Title<input name="title" className={input} maxLength={120} required /></label>}
      {edit.topic && <p>Review your words from {plainText(edit.topic.plain)}. Saving makes a separate copy of the edited objective. It stays until you forget this work. If work review is active, the queue can flag later activity without reading your chat.</p>}
      {goal && <>
        <label>Objective<textarea aria-label="Objective" name="objective" defaultValue={plainText(edit.topic?.text || "")} className={input} maxLength={1200} required /></label>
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
        <Button disabled={busy} type="submit" kind={action === "forget" || action === "cancel" ? "deny" : "approve"}>{action === "delegate" ? "Start reviewed checks" : action === "preview_handoff" ? "Review text" : action === "handoff" ? "Allow for 15 minutes" : "Confirm change"}</Button>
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
  const [previewEpoch, clearPreviews] = useState(0);
  const [cursor, setCursor] = useState("");
  const path = cursor ? `/api/work?cursor=${cursor}` : "/api/work";
  useEffect(() => {
    let alive = true;
    api(path).then(d => { if (alive) setPage(d); })
      .catch(() => { if (alive) setNote("Could not load saved work."); });
    return () => { alive = false; };
  }, [path]);

  const [topics, setTopics] = useState(null);
  async function reviewTopics() {
    setBusy(true);
    setNote("");
    try {
      const result = await api("/api/work/topics");
      if (result.access_revision !== page.access_revision) throw new Error();
      setTopics(result.choices);
    } catch { setNote("Could not verify your discussions. Refresh work and try again."); }
    finally { setBusy(false); }
  }

  async function begin(action, item, output, version, text, topic) {
    setTopics(null);
    setNote("");
    if (!item && !globalThis.crypto?.randomUUID) {
      setNote("Open the panel over a secure connection to start work.");
      return;
    }
    setEdit({ action, item, output, version, text, topic, id: item?.id || crypto.randomUUID() });
    const sources = item?.output_sources && (action === "add_output" || (action === "revise_output" && output.kind !== "draft"));
    if (action === "link" || sources) {
      setChoices([]);
      setBusy(true);
      try { setChoices((await api("/api/work/choices" + (sources ? "?outputs=true" : ""))).choices); }
      catch { setNote("Could not check the available references."); }
      finally { setBusy(false); }
    }
  }

  async function save(event) {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(event.currentTarget));
    if (edit.topic) values.topic_review = edit.topic.review;
    if (edit.action === "delegate") {
      values.hours = Number(values.hours);
      values.word_limit = Number(values.word_limit);
      if (!values.required_text.trim() && !values.forbidden_text.trim() && !values.word_limit) {
        setNote("Choose at least one check before starting.");
        return;
      }
    }
    if (values.included !== undefined) {
      if (values.included) {
        const output = edit.item.outputs.find(o => String(o.id) === values.included);
        values.output = output.id;
        values.version = output.selected;
      }
      delete values.included;
    }
    if (edit.preview) Object.assign(values, edit.target, { review: edit.preview.review });
    if (edit.output) values.output = edit.output.id;
    if (edit.version) values.version = edit.version;
    if (values.choice === "draft") delete values.choice;
    if (values.choice !== undefined) {
      const ref = choices[values.choice];
      if (!ref) { setNote("Choose an available reference first."); return; }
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
      if (edit.action === "preview_handoff") {
        if (plainText(result.text, true) !== result.text) throw new Error("Some text would be hidden. Review the work before sharing.");
        setEdit({ ...edit, action: "handoff", preview: result, target: values });
        setBusy(false);
        return;
      }
      setNote(plainText(result.plain));
    } catch (err) {
      setNote(err.message?.includes("[object Object]") ? "Check the details before trying again." : plainText(err.message || "Could not verify this change."));
    }
    setEdit(null);
    await refresh();
  }

  async function refresh() {
    setTopics(null);
    clearPreviews(n => n + 1);
    setBusy(true);
    try { setPage(await api(path)); }
    catch { setPage(null); setNote("Could not check the latest work. Refresh before trying again."); }
    finally { setBusy(false); }
  }

  if (!page && !note) return <Loading />;
  if (!note && !page?.enabled && !page?.items.length && !cursor) {
    return <p>Ongoing work is off. Check <a href="#/memory/controls" className="underline">memory privacy settings</a>.</p>;
  }
  return <section className="mb-6" aria-label="Ongoing work">
    <Card className="grid gap-3 p-4 text-sm">
      <p>Saving an objective never schedules actions or approves a request. Linked records stay independent.</p>
      <p role="status">{note}</p>
      {edit && <Editor edit={edit} choices={choices} busy={busy} save={save} close={() => setEdit(null)} />}
      {!edit && <div className="flex flex-wrap gap-2">
        {page?.enabled && <Button disabled={busy} onClick={() => begin("start")}>Start work</Button>}
        {page?.can_review_topics && <Button disabled={busy} onClick={() => topics ? setTopics(null) : reviewTopics()}>{topics ? "Close discussions" : "Start from a discussion"}</Button>}
        <Button disabled={busy} onClick={refresh}>Refresh work</Button>
        {cursor && <Button disabled={busy} onClick={() => setCursor("")}>First page</Button>}
        {page?.cursor && <Button disabled={busy} onClick={() => setCursor(page.cursor)}>Next page</Button>}
      </div>}
      {topics && !edit && <div className="grid gap-3">
        {topics.length === 0 && <p>No eligible discussions from connected private chats yet.</p>}
        {topics.map(topic => <div className="rounded border border-line p-3" key={topic.review}>
          <strong>{plainText(topic.plain)}</strong>
          <p className="my-2 whitespace-pre-wrap break-words">{plainText(topic.text)}</p>
          <Button disabled={busy} onClick={() => begin("start", null, null, null, null, topic)}>Review as work</Button>
        </div>)}
      </div>}
      {page?.items.map((item, index) => <details key={item.id} open={index === 0 && item.status !== "archived"} className="border-t border-line pt-3">
        <summary className="cursor-pointer font-medium">{plainText(item.title)} · {describeWork(item.status)}{item.selected && " · Selected"}</summary>
        {Object.entries(DETAILS).map(([field, label]) => item[field] && <p key={field}>{label}: {plainText(item[field])}</p>)}
        {item.confirmations?.map(line => <p key={line}>{plainText(line)}</p>)}
        {item.reason && <p className="mt-2">{plainText(item.reason)}</p>}
        {(item.method || item.suggestion) && <Method value={item.method || item.suggestion} />}
        {item.delegation && <CheckProgress item={item} />}
        {item.handoff && <ActiveHandoff key={item.revision} item={item} setNote={setNote} disabled={busy || Boolean(edit)} />}
        {item.outputs?.map(output => <OutputHistory key={`${output.id}-${item.revision}-${page.access_revision}-${previewEpoch}`}
          item={item} output={output} access={page.access_revision} begin={begin} disabled={busy || Boolean(edit)}
          refresh={refresh} setNote={setNote} />)}
        {item.links.map((link, i) => <p key={i}>{plainText(link)}</p>)}
        <div className="mt-2 flex flex-wrap gap-2">{item.actions.map(a => <Button key={a} disabled={busy || Boolean(edit)} onClick={() => begin(a, item)}>{describeWork(a)}</Button>)}</div>
      </details>)}
    </Card>
  </section>;
}
