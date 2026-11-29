// Alerts and reminders: what Aether watches for you and when it speaks.
import { useEffect, useState } from "react";
import PageHead from "../components/PageHead.jsx";
import { Button, Card, SectionLabel } from "../components/ui.jsx";
import EmptyState, { NoToken } from "../components/EmptyState.jsx";
import { useToast } from "../components/Toasts.jsx";
import { useIsMobile } from "../hooks/useMediaQuery.js";
import { api, currentGeneration, hasToken, isReady } from "../lib/api.js";
import { useBusyAction } from "../lib/busy.js";
import { fmtTime } from "../lib/format.js";
import { statusColor } from "../lib/status.js";
import { describeAlertStyle } from "../lib/describe.js";

function AlertCard({ row, busy, onToggle, onDelete }) {
  return (
    <div data-testid="alert-row" className="p-4">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="text-[13.5px] font-medium text-ink">{row.title || "Untitled"}</div>
          <div className="mt-0.5 text-[12px] leading-relaxed text-ink-2">
            {row.kind === "reminder" ? row.when : row.condition}
          </div>
        </div>
        <span className={`shrink-0 text-[11.5px] font-medium capitalize ${statusColor(row.status)}`}>
          {row.status}
        </span>
      </div>
      <dl className="mt-2 grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 text-[11.5px]">
        <dt className="text-ink-3">Style</dt>
        <dd className="text-ink-2">{describeAlertStyle(row.style)}</dd>
        <dt className="text-ink-3">Last spoken</dt>
        <dd className="font-mono tabular-nums text-ink-3">
          {row.last_notified_at ? fmtTime(row.last_notified_at) : "—"}
        </dd>
      </dl>
      <div className="mt-3 flex flex-wrap items-center gap-1.5">
        <Button
          kind="neutral"
          data-testid={`alert-toggle-${row.id}`}
          disabled={Boolean(busy[row.id])}
          onClick={() => onToggle(row)}
        >
          {row.status === "active" ? "Pause" : "Resume"}
        </Button>
        <Button
          kind="deny"
          data-testid={`alert-remove-${row.id}`}
          disabled={Boolean(busy[row.id])}
          onClick={() => onDelete(row)}
        >
          Remove
        </Button>
      </div>
    </div>
  );
}

function Rows({ rows, busy, onToggle, onDelete }) {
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
            <td className="px-3 py-2 text-ink">{row.title || "Untitled"}</td>
            <td className="max-w-sm px-3 py-2 text-ink-2">
              {row.kind === "reminder" ? row.when : row.condition}
            </td>
            <td className="px-3 py-2 text-ink-2">{describeAlertStyle(row.style)}</td>
            <td className={`whitespace-nowrap px-3 py-2 font-medium capitalize ${statusColor(row.status)}`}>
              {row.status}
            </td>
            <td className="whitespace-nowrap px-3 py-2 font-mono text-[11px] tabular-nums text-ink-3">
              {row.last_notified_at ? fmtTime(row.last_notified_at) : "—"}
            </td>
            <td className="px-3 py-2">
              <div className="flex flex-wrap items-center gap-1.5">
                <Button
                  kind="neutral"
                  data-testid={`alert-toggle-${row.id}`}
                  disabled={Boolean(busy[row.id])}
                  onClick={() => onToggle(row)}
                >
                  {row.status === "active" ? "Pause" : "Resume"}
                </Button>
                <Button
                  kind="deny"
                  data-testid={`alert-remove-${row.id}`}
                  disabled={Boolean(busy[row.id])}
                  onClick={() => onDelete(row)}
                >
                  Remove
                </Button>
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
  const isMobile = useIsMobile();
  const [rows, setRows] = useState(null);
  const [error, setError] = useState("");
  const [busy, runBusy] = useBusyAction();

  const load = () => {
    if (!isReady()) return;
    api("/api/alerts")
      .then((d) => {
        setRows(d.alerts);
        setError("");
      })
      .catch((e) => setError(e.message));
  };

  useEffect(() => {
    if (!hasToken()) return;
    load();
  }, []);

  const toggle = (row) =>
    runBusy(row.id, "toggle", async () => {
      const generation = currentGeneration();
      try {
        const d = await api(`/api/alerts/${row.id}`, {
          method: "PATCH",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ enabled: row.status !== "active" }),
        });
        toast(d.message);
      } catch (err) {
        if (err.name !== "StaleResponse") toast(err.message, "err");
      } finally {
        if (generation === currentGeneration()) load();
      }
    });

  const remove = (row) =>
    runBusy(row.id, "delete", async () => {
      const generation = currentGeneration();
      try {
        const d = await api(`/api/alerts/${row.id}`, { method: "DELETE" });
        toast(d.message);
      } catch (err) {
        if (err.name !== "StaleResponse") toast(err.message, "err");
      } finally {
        if (generation === currentGeneration()) load();
      }
    });

  const alerts = (rows || []).filter((row) => row.kind !== "reminder");
  const reminders = (rows || []).filter((row) => row.kind === "reminder");

  const section = (list) =>
    isMobile ? (
      <div className="divide-y divide-[var(--aether-hairline)]">
        {list.map((row) => (
          <AlertCard
            key={row.id}
            row={row}
            busy={busy}
            onToggle={toggle}
            onDelete={remove}
          />
        ))}
      </div>
    ) : (
      <Rows rows={list} busy={busy} onToggle={toggle} onDelete={remove} />
    );

  return (
    <div>
      <PageHead
        eyebrow="Standing instructions"
        title="Alerts"
        sub="What Aether tells you about when it happens, and what it reminds you of at a time."
      />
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
          <SectionLabel className="mb-2">Alerts</SectionLabel>
          <Card className={isMobile ? "" : "overflow-x-auto"}>
            {alerts.length === 0 ? (
              <EmptyState title="No alerts." sub="Aether isn't keeping an eye on anything yet." />
            ) : (
              section(alerts)
            )}
          </Card>

          <SectionLabel className="mt-8 mb-2">Reminders</SectionLabel>
          <Card className={isMobile ? "" : "overflow-x-auto"}>
            {reminders.length === 0 ? (
              <EmptyState title="No reminders." sub="A time you asked Aether to remind you of will appear here." />
            ) : (
              section(reminders)
            )}
          </Card>
        </>
      )}
    </div>
  );
}
