import { useCallback, useEffect, useState } from "react";
import { api } from "../lib/api.js";
import { Button, Field } from "./ui.jsx";

const GOOGLE_APPS = "application/vnd.google-apps.";

function kind(mime) {
  if (!mime) return "File";
  if (mime.startsWith(GOOGLE_APPS)) {
    const name = mime.slice(GOOGLE_APPS.length);
    return name.charAt(0).toUpperCase() + name.slice(1);
  }
  if (mime === "application/pdf") return "PDF";
  if (mime.startsWith("image/")) return "Image";
  return "File";
}

// Choosing Drive files without any remote script: the server lists the files
// this connection may already read and the panel sends back only the ids the
// owner picked. Nothing here loads a third-party picker or browser token.
export default function DrivePicker({ onSelected }) {
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [files, setFiles] = useState(null);
  const [chosen, setChosen] = useState(() => new Set());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [status, setStatus] = useState("");

  const load = useCallback(async () => {
    setBusy(true);
    setError("");
    try {
      const result = await api("/api/providers/drive/files", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ query, limit: 25 }),
      });
      setFiles(result.files || []);
    } catch (err) {
      setError(err.message);
      setFiles([]);
    } finally {
      setBusy(false);
    }
  }, [query]);

  useEffect(() => {
    if (open) load();
  }, [open, load]);

  function toggle(id) {
    setChosen((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  async function addSelected() {
    const picked = (files || [])
      .filter((file) => chosen.has(file.id))
      .map((file) => ({ id: file.id, name: file.name, mime_type: file.mime_type }));
    if (!picked.length) return;
    setBusy(true);
    setError("");
    try {
      const result = await api("/api/providers/drive/picked", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ files: picked }),
      });
      setStatus(`Added ${result.count} file${result.count === 1 ? "" : "s"}.`);
      setChosen(new Set());
      setOpen(false);
      onSelected?.();
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex flex-col gap-2">
      <div className="flex flex-wrap items-center gap-2">
        <Button type="button" onClick={() => setOpen((value) => !value)} disabled={busy}>
          {open ? "Close file list" : "Choose files"}
        </Button>
        {status ? (
          <span role="status" className="text-xs text-ink-3">
            {status}
          </span>
        ) : null}
      </div>
      {open ? (
        <div className="aether-inset flex flex-col gap-2 p-3">
          <div className="flex flex-wrap items-end gap-2">
            <label className="flex flex-1 flex-col gap-1 text-xs">
              Search by name
              <Field
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="name contains 'notes'"
              />
            </label>
            <Button type="button" kind="neutral" onClick={load} disabled={busy}>
              Search
            </Button>
          </div>
          {error ? (
            <p role="status" className="text-xs text-warning">
              {error}
            </p>
          ) : null}
          <p className="text-xs text-ink-3">
            Only files Aether can already see appear here.
          </p>
          {files === null ? (
            <p className="text-xs text-ink-3">Reading the file list.</p>
          ) : files.length === 0 ? (
            <p className="text-xs text-ink-3">
              No files are visible. Aether can list files it created or that you already gave it access to.
            </p>
          ) : (
            <ul className="flex flex-col gap-1">
              {files.map((file) => (
                <li key={file.id}>
                  <label className="flex min-h-11 items-center gap-2 text-sm">
                    <input
                      type="checkbox"
                      checked={chosen.has(file.id)}
                      onChange={() => toggle(file.id)}
                    />
                    <span className="flex-1">{file.name || "Untitled"}</span>
                    <span className="text-xs text-ink-3">{kind(file.mime_type)}</span>
                  </label>
                </li>
              ))}
            </ul>
          )}
          <div className="flex items-center gap-2">
            <Button
              type="button"
              kind="primary"
              onClick={addSelected}
              disabled={busy || chosen.size === 0}
            >
              Add selected files
            </Button>
            <Button type="button" onClick={() => setOpen(false)} disabled={busy}>
              Cancel
            </Button>
          </div>
        </div>
      ) : null}
    </div>
  );
}