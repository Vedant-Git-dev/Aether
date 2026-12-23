import { useEffect, useState } from "react";
import { api } from "../lib/api.js";
import { describeWork, plainText } from "../lib/describe.js";
import { Button } from "./ui.jsx";

export function OutputEditor({ edit, choices, input }) {
  const kind = edit.output?.kind;
  const [source, setSource] = useState(!kind || kind === "draft" ? "draft" : "");
  return <>
    {!kind && <label>Output name<input name="title" className={input} required maxLength={120} /></label>}
    <p>Each objective keeps up to eight outputs with eight versions each. A new version clears the change request. Original files and job results can expire.</p>
    {edit.item.output_sources && kind !== "draft" && <label>Source
      <select className={input} name="choice" required value={source} onChange={e => setSource(e.target.value)}>
        {!kind ? <option value="draft">Original text</option> : <option value="">Choose a replacement</option>}
        {choices.map((c, i) => (!kind || kind === c.kind) && <option key={i} value={i}>{plainText(c.plain)}</option>)}
      </select>
    </label>}
    {source === "draft" && <label>Draft text (up to 8 KiB). Leave out credentials and private source material.
      <textarea name="draft" className={input} rows={6} maxLength={8192} required defaultValue={edit.text || ""} />
    </label>}
  </>;
}

function Preview({ value }) {
  const [url, setUrl] = useState("");
  useEffect(() => {
    if (!value.blob) return;
    const link = URL.createObjectURL(value.blob);
    setUrl(link);
    return () => URL.revokeObjectURL(link);
  }, [value]);
  if (value.text !== undefined) return <div className="whitespace-pre-wrap break-words">{value.text}
    {value.filtered && <p>Some details are hidden. This preview cannot be used for export.</p>}
  </div>;
  if (!url) return null;
  return value.blob.type.startsWith("image/") ? <img src={url} alt="Output preview" /> : <video controls src={url} />;
}

export function OutputHistory({ item, output, access, begin, disabled, refresh, setNote }) {
  const [open, setOpen] = useState({});
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const editable = item.actions.includes("add_output");
  const selected = output.selected;
  const blocked = disabled || busy;
  function edit(action, version) {
    return <Button disabled={blocked} onClick={() => begin(action, item, output, version, open[version]?.text)}>{describeWork(action)}</Button>;
  }
  async function read(version, download = false) {
    setError("");
    setBusy(true);
    try {
      const params = { revision: item.revision, access_revision: access, output: output.id, version };
      const action = download ? { action: "download_output", destination: "owner-panel", review: open[version].review } : { action: "preview_output" };
      const { blob, review } = await api(`/api/work/${item.id}`, {
        method: "POST", headers: { "content-type": "application/json" }, binary: true,
        body: JSON.stringify({ ...params, ...action }),
      });
      if (download) {
        const link = document.createElement("a");
        link.href = URL.createObjectURL(blob);
        link.download = `output-${version}.${blob.type.startsWith("text/") ? "txt" : blob.type.split("/")[1]}`;
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 1000);
        setNote("Download requested. Check your browser before trying again.");
        await refresh();
      } else {
        const value = { review };
        if (blob.type.startsWith("text/")) {
          const raw = new TextDecoder("utf-8", { ignoreBOM: true }).decode(await blob.arrayBuffer());
          value.text = plainText(raw, true);
          value.filtered = value.text !== raw;
        } else value.blob = blob;
        setOpen({ ...open, [version]: value });
      }
    } catch (err) {
      setOpen({});
      setError(plainText(err.message || "Could not check this version. Refresh work before retrying."));
    } finally { setBusy(false); }
  }
  return <section className="my-3 grid gap-2 rounded border border-line p-3">
    <strong>{plainText(output.title || output.plain)}</strong>
    {error && <p role="alert">{error}</p>}
    {output.request && <p>Changes requested: {plainText(output.request)}</p>}
    {output.versions && <div className="grid gap-3 sm:grid-cols-2">
      {output.versions.map(({ version, plain, parent, reviewed }) => <div className="grid content-start gap-2" key={version}>
        <p>Version {version}{version === selected && " · Selected"} · {plainText(plain)}{parent > 0 && ` · Based on version ${parent}`}{reviewed && " · Previously reviewed"}</p>
        {open[version] ? <>
          <Preview value={open[version]} />
          <Button disabled={blocked} onClick={() => setOpen({ ...open, [version]: null })}>Close preview</Button>
          {editable && version !== selected && edit("select_output", version)}
          {version === selected && !open[version].filtered && <>
            {editable && output.kind === "draft" && edit("revise_output", version)}
            {output.downloadable && !output.request && <Button disabled={blocked} onClick={() => read(version, true)}>Approve and download version {version} to this browser</Button>}
          </>}
        </> : <Button disabled={blocked} onClick={() => read(version)}>Review version {version}</Button>}
      </div>)}
    </div>}
    <div className="flex flex-wrap gap-2">
      {editable && selected && output.kind !== "draft" && edit("revise_output", selected)}
      {editable && selected && edit("request_revision", selected)}
      {edit("remove_output")}
    </div>
  </section>;
}
