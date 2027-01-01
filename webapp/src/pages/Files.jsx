import { useEffect, useState } from "react";
import { api, fetchMedia, hasToken } from "../lib/api.js";
import { describeFile } from "../lib/describe.js";
import { fmtTime } from "../lib/format.js";
import MediaBlock from "../components/MediaBlock.jsx";
import PageHead from "../components/PageHead.jsx";
import { NoToken } from "../components/EmptyState.jsx";
import { Button, Card, Field, Select } from "../components/ui.jsx";

export default function FilesPage() {
  const [query, setQuery] = useState("");
  const [kind, setKind] = useState("");
  const [similar, setSimilar] = useState(null);
  const [offset, setOffset] = useState(0);
  const [items, setItems] = useState(null);
  const [note, setNote] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [open, setOpen] = useState(null);
  const [selected, setSelected] = useState([]);
  const connected = hasToken();
  useEffect(() => {
    if (!connected) return;
    const controller = new AbortController();
    const params = new URLSearchParams({ q: query, kind, offset });
    if (similar) params.set("similar", similar);
    setItems(null); setNote(""); setSelected([]); setOpen(null);
    const timer = setTimeout(async () => {
      try {
        const rows = await api(`/api/library?${params}`, { signal: controller.signal, cache: "no-store" });
        if (!controller.signal.aborted) setItems(rows);
      } catch {
        if (!controller.signal.aborted) setNote("The file library is unavailable. Check your connection and memory settings.");
      }
    }, 250);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [query, kind, similar, offset, refresh, connected]);

  async function act(file, action) {
    if (action === "remove" && !window.confirm("Remove this stored original and its search data? This cannot be undone.")) return;
    try {
      if (action === "download") {
        const url = URL.createObjectURL(await fetchMedia(`/api/media/${file.id}`));
        const link = document.createElement("a");
        link.href = url; link.download = describeFile(file).title;
        link.click(); setTimeout(() => URL.revokeObjectURL(url), 30000);
        return;
      }
      await api(`/api/library/${file.id}/${action}`, { method: "POST" });
      setRefresh((v) => v + 1);
    } catch {
      setNote("This file is unavailable or still needed. Check saved messages, pending tasks and memory settings.");
    }
  }
  function toggle(id) {
    setSelected((ids) => ids.includes(id) ? ids.filter((entry) => entry !== id) : [...ids, id]);
  }
  const comparing = selected.length > 1;
  return <div>
    <PageHead eyebrow="Library" title="Files & Media" sub="Browse your uploads from Telegram and WhatsApp. You can open them in either chat." />
    {!connected ? <Card><NoToken /></Card> : <>
      <div className="aether-toolbar mb-4 flex flex-wrap items-center gap-2 p-3">
        <Field type="search" placeholder="Search names and document contents" aria-label="Search files" value={query} onChange={(e) => { setQuery(e.target.value); setOffset(0); }} className="min-w-48 flex-1" />
        <Select aria-label="File type" value={kind} onChange={(e) => { setKind(e.target.value); setOffset(0); }}>
          <option value="">All files</option><option value="document">Documents</option>
          <option value="image">Images</option><option value="audio">Recordings</option><option value="video">Videos</option>
        </Select>
        <Button onClick={() => setRefresh(v => v + 1)}>Refresh files</Button>
        {similar && <Button onClick={() => { setSimilar(null); setOffset(0); }}>Exit similar images</Button>}
        {selected.length > 0 && <Button onClick={() => setSelected([])}>Clear selection</Button>}
      </div>
      {note && <p role="alert" className="mb-3 text-ink-2">{note}</p>}
      {!items && !note && <p role="status">Looking for files…</p>}
      {items?.length === 0 && <Card>No files found here.</Card>}
      <div className={comparing ? "grid gap-4 md:grid-cols-2" : "space-y-3"}>
        {items?.map(file => {
          const view = describeFile(file);
          const expanded = open === file.id || (comparing && selected.includes(file.id));
          return <Card key={file.id} className="min-w-0 p-4">
            <div className="flex items-center gap-3">
              <input type="checkbox" aria-label={`Compare ${view.title}`} checked={selected.includes(file.id)} onChange={() => toggle(file.id)} />
              {file.preview && <img className="h-14 w-16 rounded object-cover" alt="" src={`data:image/jpeg;base64,${file.preview}`} />}
              <button className="min-w-0 flex-1 text-left" aria-expanded={expanded} onClick={() => setOpen(open === file.id ? null : file.id)}>
                <span className="block truncate font-medium">{view.title}</span>
                <span className="text-xs text-ink-3">{[view.type, view.source, fmtTime(file.created), view.size, view.state, file.pinned && "Kept"].filter(Boolean).join(" · ")}</span>
              </button>
            </div>
            {expanded && <div className="mt-3 space-y-3">
              {view.parents && <p>Based on {view.parents}</p>}
              {file.kind !== "document" && <MediaBlock mediaId={file.id} />}
              {view.detail && <p className="whitespace-pre-wrap break-words text-sm text-ink-2">{view.detail}</p>}
              <div className="flex flex-wrap gap-2">
                <Button onClick={() => act(file, "download")}>Download original</Button>
                <Button onClick={() => act(file, file.pinned ? "unpin" : "keep")}>{file.pinned ? "Allow cleanup" : "Keep file"}</Button>
                <Button onClick={() => act(file, "analyze")}>Prepare again</Button>
                <Button onClick={() => act(file, "clear")}>Clear search data</Button>
                {file.comparable && <Button onClick={() => { setSimilar(file.id); setQuery(""); setOffset(0); }}>Find similar images</Button>}
                {!file.pinned && <Button onClick={() => act(file, "remove")}>Remove file</Button>}
              </div>
            </div>}
          </Card>;
        })}
      </div>
      <div className="mt-4 flex gap-2">
        {offset > 0 && <Button onClick={() => setOffset(offset - 25)}>Previous files</Button>}
        {items?.length === 25 && <Button onClick={() => setOffset(offset + 25)}>More files</Button>}
      </div>
    </>}
  </div>;
}
