import { useState } from "react";
import { Button, Card, Field } from "./ui.jsx";
import { plainText } from "../lib/describe.js";

export default function ProfileReview({ profile, claims, busy, onSave, onForget }) {
  const [editing, setEditing] = useState(null);
  const [text, setText] = useState("");
  const entries = profile?.entries || [];
  function edit(position, claim, remove = false) {
    setEditing({ position, claim, remove });
    setText("");
  }
  async function save(event) {
    event.preventDefault();
    if (await onSave({ position: editing.position, claim: editing.claim, text: text.trim() })) {
      setEditing(null);
    }
  }
  return (
    <Card className="mb-4 p-5 text-[13px]">
      <h2 className="font-medium">Preferences and facts</h2>
      <p className="my-2 text-ink-3">Your workspace is the standing profile. Instructions for this reply or a particular task take priority. Suggestions and outside claims do not change it.</p>
      {entries.map((item) => (
        <div key={item.position} className="flex flex-wrap items-center gap-2 py-2">
          <div className="min-w-0 flex-1 break-words">
            <p>{plainText(item.plain)}</p>
            <p className="text-ink-3">{plainText(item.source)} · {item.pending ? "Waiting for review" : "In your profile"}</p>
          </div>
          <Button disabled={busy} onClick={() => edit(item.position, null)}>{item.pending ? "Review" : "Edit"}</Button>
          <Button disabled={busy} onClick={() => edit(item.position, null, true)}>{item.pending ? "Dismiss" : "Remove"}</Button>
        </div>
      ))}
      {profile && <Button disabled={busy} onClick={() => edit(null, null)}>Add a standing preference or fact</Button>}
      {claims.map((claim) => (
        <div key={claim.id} className="my-3 border-t border-line pt-3" data-testid={`memory-claim-fact-${claim.id}`}>
          <p className="break-words">{plainText(claim.plain)}</p>
          {claim.sources?.map((source) => (
            <details key={source.id} className="my-2 text-ink-3"><summary>View source</summary>{plainText(source.plain)}</details>
          ))}
          {profile && <Button className="mr-2" disabled={busy} onClick={() => edit(null, claim.id)}>Correct in my profile</Button>}
          {onForget(claim)}
        </div>
      ))}
      {editing && <form onSubmit={save} className="mt-4 space-y-3">
        {editing.claim && <label className="block">Which entry should this replace?
          <select className="block max-w-full bg-card" value={editing.position ?? ""} onChange={(e) => setEditing({ ...editing, position: e.target.value === "" ? null : Number(e.target.value) })}>
            <option value="">Add a separate entry</option>
            {entries.map((entry) => <option key={entry.position} value={entry.position}>{plainText(entry.plain)}</option>)}
          </select>
        </label>}
        {editing.position !== null && <p>{editing.remove ? "Remove" : "Replace"}: {plainText(entries.find((e) => e.position === editing.position)?.plain)}</p>}
        {!editing.remove && <label className="block">Standing entry in your own words
          <Field className="block w-full" value={text} onChange={(e) => setText(e.target.value)} required maxLength={500} />
        </label>}
        <p className="text-ink-3">{editing.remove ? "This stops use of the entry." : "This applies across your verified chats when personalization is on. It does not grant permission to act."} Earlier versions and original sources may remain. Pending replies stop.</p>
        <Button disabled={busy || (!editing.remove && !text.trim())} kind={editing.remove ? "deny" : "approve"}>{editing.remove ? "Confirm removal" : "Save to profile"}</Button>
        <Button type="button" className="ml-2" onClick={() => setEditing(null)}>Cancel</Button>
      </form>}
    </Card>
  );
}
