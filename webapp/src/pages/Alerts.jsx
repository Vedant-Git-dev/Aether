// Alerts and reminders: what Aether watches for you and when it speaks.
import { useEffect, useState } from "react";
import { Button, Card, SectionLabel } from "../components/ui.jsx";
import EmptyState, { NoToken } from "../components/EmptyState.jsx";
import { useToast } from "../components/Toasts.jsx";
import { api, hasToken } from "../lib/api.js";
import { useBusyAction } from "../lib/busy.js";
import { fmtTime } from "../lib/format.js";
import { statusColor } from "../lib/status.js";
import { describeAlertStyle } from "../lib/describe.js";

function Rows({ rows, busy, onToggle, onDelete, onCancel }) {
  return (
    <table className="w-full min-w-[760px] text-sm">
      <thead>
        <tr className="border-b border-line text-left text-xs text-ink-3">
          <th className="px-3 py-2 font-medium">Name</th>
          <th className="px-3 py-2 font-medium">When it speaks</th>
          <th className="px-3 py-2 font-medium">Style</th>
          <th className="px-3 py-2 font-medium">State</th>
          <th className="px-3 py-2 font-medium">Last spoken</th>
          <th className="px-3 py-2 font-medium">Your call</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((row) => (
          <tr key={row.id} data-testid="alert-row" className="border-b border-line last:border-b-0">
            <td data-label="Name" className="px-3 py-2 text-ink">{row.title || "Untitled"}</td>
            <td data-label="When it speaks" className="max-w-sm px-3 py-2 text-ink-2">
              {row.kind === "job" ? fmtTime(row.when) : row.kind === "reminder" ? row.when : row.condition}
            </td>
            <td data-label="Style" className="px-3 py-2 text-ink-2">{row.kind === "job" ? "—" : describeAlertStyle(row.style)}</td>
            <td data-label="State" className={`whitespace-nowrap px-3 py-2 font-medium capitalize ${statusColor(row.status)}`}>
              {row.status === "review" ? "Needs review" : row.status}
              {row.action_review && <div className="normal-case">Action needs review</div>}
            </td>
            <td data-label="Last spoken" className="whitespace-nowrap px-3 py-2 font-mono text-[11px] tabular-nums text-ink-3">
              {row.last_notified_at ? fmtTime(row.last_notified_at) : "—"}
            </td>
            <td data-label="Actions" className="px-3 py-2">
              <div className="flex flex-wrap items-center gap-1.5">
                {["pending", "waiting", "review", "active", "paused"].includes(row.status) && (
                  <Button kind="deny" disabled={Boolean(busy[row.ref])} onClick={() => onCancel(row)}>
                    Cancel
                  </Button>
                )}
                {["active", "paused"].includes(row.status) && <Button
                  kind="neutral"
                  disabled={Boolean(busy[row.ref])}
                  onClick={() => onToggle(row)}
                >
                  {row.status === "active" ? "Pause" : "Resume"}
                </Button>}
                {row.kind !== "job" && <Button kind="deny" disabled={Boolean(busy[row.ref])} onClick={() => onDelete(row)}>
                  Remove
                </Button>}
              </div>
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

export default function AlertsPage() {
  const toast = useToast();
  const [rows, setRows] = useState(null);
  const [offsets, setOffsets] = useState([0]);
  const [end, setEnd] = useState(null);
  const [next, setNext] = useState(null);
  const [revision, setRevision] = useState(0);
  const offset = offsets.at(-1);
  const [error, setError] = useState("");
  const [busy, runBusy] = useBusyAction();

  useEffect(() => {
    if (!hasToken()) return;
    let active = true;
    api(`/api/alerts?offset=${offset}`)
      .then(page => {
        if (!active) return;
        if (offset && !page.alerts.length) {
          setEnd(offset);
          setOffsets(previous => previous.slice(0, -1));
          return;
        }
        setRows(page.alerts);
        setNext(page.next_offset);
        setError("");
      })
      .catch(err => { if (active) setError(err.message); });
    return () => { active = false; };
  }, [offset, revision]);

  function navigate(pages) {
    setRows(null);
    setOffsets(pages);
    window.scrollTo(0, 0);
  }

  const cancel = (row) =>
    runBusy(row.ref, "cancel", async () => {
      try {
        const result = await api("/api/alerts/cancel", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ ref: row.ref }),
        });
        toast(result.message);
      } catch (err) {
        toast(err.message, "err");
      } finally {
        setRevision(n => n + 1);
      }
    });

  const toggle = (row) =>
    runBusy(row.ref, "toggle", async () => {
      try {
        const d = await api(`/api/alerts/${row.id}`, {
          method: "PATCH",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ ref: row.ref, enabled: row.status !== "active" }),
        });
        toast(d.message);
      } catch (err) {
        toast(err.message, "err");
      } finally {
        setRevision(n => n + 1);
      }
    });

  const remove = (row) =>
    runBusy(row.ref, "delete", async () => {
      if (!window.confirm(`Permanently remove ${row.title}?`)) return;
      try {
        const d = await api(`/api/alerts/${row.id}?ref=${encodeURIComponent(row.ref)}`, { method: "DELETE" });
        toast(d.message);
      } catch (err) {
        toast(err.message, "err");
      } finally {
        setRevision(n => n + 1);
      }
    });

  const alerts = (rows || []).filter((row) => row.kind === "alert");
  const jobs = (rows || []).filter((row) => row.kind === "job");
  const reminders = (rows || []).filter((row) => row.kind === "reminder");

  return (
    <div>
      {!hasToken() ? (
        <Card><NoToken /></Card>
      ) : error ? (
        <Card><EmptyState title="Could not load alerts." sub={error} /></Card>
      ) : rows === null ? (
        <Card><div className="px-4 py-10 text-center text-[13px] text-ink-3">Loading…</div></Card>
      ) : rows.length === 0 ? (
        <Card>
          <EmptyState
            title="Nothing set."
            sub="Ask Aether in chat to tell you when something happens, or to remind you at a time."
          />
        </Card>
      ) : (
        <>
          {[[alerts, "Alerts"], [reminders, "Reminders"], [jobs, "Scheduled actions"]].map(([group, label]) =>
            group.length > 0 && (
              <section key={label} className="mb-6">
                <SectionLabel className="mb-2">{label}</SectionLabel>
                <Card className="records overflow-x-auto">
                  <Rows rows={group} busy={busy} onToggle={toggle} onDelete={remove} onCancel={cancel} />
                </Card>
              </section>
            )
          )}
          <div className="flex justify-end gap-2">
            {offset > 0 && <Button onClick={() => navigate(offsets.slice(0, -1))}>Previous</Button>}
            {next != null && next !== end && <Button onClick={() => navigate([...offsets, next])}>Next</Button>}
          </div>
        </>
      )}
    </div>
  );
}
