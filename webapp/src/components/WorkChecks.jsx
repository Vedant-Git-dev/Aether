import { plainText } from "../lib/describe.js";

export function CheckEditor({ item, input }) {
  const target = item.delegation?.target;
  return <>
    <p>Check just this version and report the results here. No sending, model calls or sandbox use. This replaces the previous checklist and its results, and ends any handoff.</p>
    <label>Draft to check<select name="included" className={input} required defaultValue={target?.output || ""}>
      <option value="">Select one draft</option>
      {item.outputs.filter(o => o.kind === "draft" && !o.request).map(o =>
        <option key={o.id} value={o.id}>{plainText(o.title)}, version {o.selected}</option>)}
    </select></label>
    <p>Choose at least one check. Text matches exactly, including case. Words are separated by whitespace. One worker slot per check, at most three. Stop at the first unmet requirement or the time limit.</p>
    <label>Required text<input className={input} name="required_text" maxLength={120} defaultValue={plainText(target?.required_text || "", true)} /></label>
    <label>Excluded text<input className={input} name="forbidden_text" maxLength={120} defaultValue={plainText(target?.forbidden_text || "", true)} /></label>
    <label>Maximum words<input className={input} name="word_limit" type="number" min={1} max={8192} defaultValue={target?.word_limit} /></label>
    <label>Time limit in hours<input className={input} name="hours" type="number" min={1} max={72} defaultValue={target?.hours || 24} required /></label>
    <label>When to review<select name="review_mode" className={input} defaultValue={target?.review_mode || "each"}>
      <option value="each">After each check</option><option value="end">At the end</option>
    </select></label>
  </>;
}

export function CheckProgress({ item }) {
  const { plain, target, results, minutes, limits } = item.delegation;
  const output = item.outputs?.find(o => o.id === target?.output);
  return <div className="my-2 rounded border border-line p-3 break-words">
    <strong>Draft checks</strong>
    <p>{plainText(plain)}</p>
    {target && <>
      <p>{plainText(output?.title || "Draft")}, version {target.version}. Review {target.review_mode === "each" ? "after each check" : "at the end"}.</p>
      {target.required_text && <p>Required text: {plainText(target.required_text, true)}</p>}
      {target.forbidden_text && <p>Excluded text: {plainText(target.forbidden_text, true)}</p>}
      {target.word_limit && <p>Maximum words: {target.word_limit}</p>}
      <p>{plainText(limits)}</p>
      {minutes !== undefined && <p>Time left at last refresh: {minutes === 0 ? "less than one minute" : `${minutes} minute${minutes === 1 ? "" : "s"}`}.</p>}
      {results.map((line, i) => <p key={i}>{plainText(line)}</p>)}
    </>}
    <p>Refresh work for updates. Other edits stop pending checks. Turn off the background worker in Settings to pause all checks and other worker tasks.</p>
  </div>;
}
