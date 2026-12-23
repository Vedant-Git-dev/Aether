import { useEffect, useState } from "react";
import { plainText, readableDate } from "../lib/describe.js";
import { Button } from "./ui.jsx";

export function HandoffEditor({ edit, input }) {
  const { item, preview } = edit;
  if (preview) return <>
    <p>Allow {plainText(preview.plain)} to open only the following text for 15 minutes?</p>
    <div className="whitespace-pre-wrap break-words rounded border border-line p-3">{plainText(preview.text, true)}</div>
    <p>Nothing is sent until you paste the reference in that chat. Questions use the current model. No actions or edits are allowed. Changes to this work end access. Remove the handoff in Tasks at any time.</p>
    <p>Only share original text. Your messaging service and model provider may keep copies even after access ends.</p>
  </>;
  return <>
    <label>Private destination<select className={input} name="endpoint" required>
      <option value="">Choose a verified chat</option>
      {item.destinations.map(d => <option key={d.endpoint} value={d.endpoint}>{plainText(d.plain)}</option>)}
    </select></label>
    <label>What to share<select className={input} name="included">
      <option value="">Objective only</option>
      {item.outputs?.filter(o => o.kind === "draft" && !o.request).map(o =>
        <option value={o.id} key={o.id}>Objective and {plainText(o.title)}, version {o.selected}</option>)}
    </select></label>
    <p>No title, conversation, files, jobs, other versions or permissions travel. Review the exact text before making a reference.</p>
  </>;
}

export function ActiveHandoff({ item, disabled, setNote }) {
  const link = item.handoff;
  const [expired, setExpired] = useState(false);
  useEffect(() => {
    if (!link.expires) return;
    const timer = setTimeout(() => setExpired(true), Math.max(0, Date.parse(link.expires) - Date.now()));
    return () => clearTimeout(timer);
  }, [link.expires]);
  if (expired || !link.command) return <p>This handoff ended. Remove it before making another.</p>;
  const draft = item.outputs?.find(o => o.id === link.output);
  async function copy() {
    try {
      await navigator.clipboard.writeText(link.command);
      setNote("Reference copied. Paste it only into the chosen private chat.");
    } catch { setNote("Could not copy the reference. Allow clipboard access over a secure connection."); }
  }
  return <div className="my-3 grid gap-2 rounded border border-line p-3">
    <strong>{plainText(link.plain)} · Ends {readableDate(link.expires)}</strong>
    <p>{draft ? `Objective and ${plainText(draft.title)}, version ${link.version}` : "Objective only"}. Paste the reference to read, or add a question after it for a suggestion. Each request needs the reference.</p>
    <p>To return, remove the handoff and select this work in its original conversation. Changing the work also ends access.</p>
    <Button disabled={disabled} onClick={copy}>Copy private reference</Button>
  </div>;
}
