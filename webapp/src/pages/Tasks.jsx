// The work queue: scheduled actions and what the background worker finished.
import { useEffect, useState } from "react";
import { useData } from "../store.jsx";
import Responsibilities from "../components/Responsibilities.jsx";
import WorkReview from "../components/WorkReview.jsx";
import OngoingWork from "../components/OngoingWork.jsx";
import ApprovalCard from "../components/ApprovalCard.jsx";
import { Button, Card, Select } from "../components/ui.jsx";
import EmptyState, { NoToken } from "../components/EmptyState.jsx";
import { api, hasToken } from "../lib/api.js";
import { useBusyAction } from "../lib/busy.js";
import { fmtTime } from "../lib/format.js";
import {
  describeTool,
  describeSkill,
  describeFeedback,
  plainText,
} from "../lib/describe.js";
import { statusColor } from "../lib/status.js";

const TASK_STATUSES = ["all", "pending", "running", "waiting", "partial", "uncertain", "done", "failed"];

const VERDICTS = {
  approve: { label: "Approve", kind: "approve" },
  revise: { label: "Revise", kind: "neutral" },
  discard: { label: "Discard", kind: "deny" },
};

export default function TasksPage({ tab }) {
  const { approvals, approvalUi, decide } = useData();
  const [tasks, setTasks] = useState(null);
  const [error, setError] = useState("");
  const [filter, setFilter] = useState("all");

  const [proactive, setProactive] = useState(null);
  const [proactiveError, setProactiveError] = useState("");
  const [busy, runBusy] = useBusyAction(); // task id -> the verdict in flight
  const [notes, setNotes] = useState({}); // task id -> the decide path's plain note

  useEffect(() => {
    if (!hasToken()) return;
    let alive = true;
    if (tab === "scheduled") api("/api/tasks")
      .then((d) => alive && setTasks(d.tasks))
      .catch((e) => alive && setError(e.message));
    if (tab === "background") api("/api/proactive/tasks")
      .then((d) => alive && setProactive(d.tasks))
      .catch((e) => alive && setProactiveError(e.message));
    return () => { alive = false; };
  }, [tab]);

  const count = (status) =>
    status === "all" ? (tasks || []).length : (tasks || []).filter((t) => t.status === status).length;

  const visible = (tasks || []).filter((t) => filter === "all" || t.status === filter);

  const decideTask = (id, verdict, reference) =>
    runBusy(id, verdict, async () => {
      try {
        const d = await api(`/api/proactive/tasks/${id}/decide`, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ verdict, reference }),
        });
        // a null note means the carried-out action's own words are the
        // acknowledgment — the refetched row's plain verdict label says it
        setNotes((n) => ({ ...n, [id]: d.note || "" }));
      } catch (err) {
        setNotes((n) => ({ ...n, [id]: err.message }));
      } finally {
        api("/api/proactive/tasks")
          .then((d) => setProactive(d.tasks))
          .catch(() => {}); // the row's own state still tells the truth
      }
    });

  return (
    <div>
      {!hasToken() ? (
        <Card><NoToken /></Card>
      ) : (
        <>
          {tab === "review" && <WorkReview />}
          {tab === "work" && <OngoingWork />}
          {tab === "approvals" && (approvals.length ? (
            <Card>
              {approvals.map(a => (
                <ApprovalCard key={a.id} a={a} ui={approvalUi[a.id] || {}} onDecide={decide} />
              ))}
            </Card>
          ) : <EmptyState title="No pending approvals." />)}
          {tab === "scheduled" && <>
            {tasks?.length > 0 && (
              <Select aria-label="Filter scheduled actions by status" className="mb-4 capitalize"
                value={filter} onChange={e => setFilter(e.target.value)}>
                {TASK_STATUSES.filter(status => count(status)).map(status => (
                  <option key={status} value={status}>{status === "all" ? "All statuses" : status} ({count(status)})</option>
                ))}
              </Select>
            )}
            <Card className="records overflow-x-auto">
              {error ? (
                <EmptyState title="Could not load tasks." sub={error} />
              ) : tasks === null ? (
                <div className="px-4 py-10 text-center text-[13px] text-ink-3">Loading…</div>
              ) : tasks.length === 0 ? (
                <EmptyState
                  title="Nothing scheduled."
                  sub="Actions Aether schedules for later will appear here."
                />
              ) : visible.length === 0 ? (
                <EmptyState title="No tasks in this state." sub="Choose another status." />
              ) : (
                <table className="w-full min-w-[640px] text-sm">
                  <thead>
                    <tr className="border-b border-line text-left text-xs text-ink-3">
                      <th className="px-3 py-2 font-medium">Label</th>
                      <th className="px-3 py-2 font-medium">Run at</th>
                      <th className="px-3 py-2 font-medium">Status</th>
                      <th className="px-3 py-2 font-medium">Created</th>
                    </tr>
                  </thead>
                  <tbody>
                    {visible.map((t) => (
                      <tr
                        key={t.id}
                        className="cursor-default border-b border-line last:border-b-0 hover:bg-subtle"
                      >
                        <td data-label="Label" className="px-3 py-2 text-ink">{plainText(t.label)}
                          {t.payload?.tool && <div className="text-xs text-ink-3">{describeTool(t.payload.tool)}</div>}
                        </td>
                        <td data-label="Run at" className="whitespace-nowrap px-3 py-2 font-mono text-[11px] tabular-nums text-ink-2">{fmtTime(t.run_at)}</td>
                        <td data-label="Status" className={`whitespace-nowrap px-3 py-2 font-medium capitalize ${statusColor(t.status)}`}>{t.status}</td>
                        <td data-label="Created" className="whitespace-nowrap px-3 py-2 font-mono text-[11px] tabular-nums text-ink-3">{fmtTime(t.created_at)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </Card>

          </>}
          {tab === "background" && (
            <Card className="records overflow-x-auto" data-testid="proactive-card">
              {proactiveError ? (
                <EmptyState title="Could not load background work." sub={proactiveError} />
              ) : proactive === null ? (
                <div className="px-4 py-10 text-center text-[13px] text-ink-3">Loading…</div>
              ) : proactive.length === 0 ? (
                <EmptyState
                  title="No background work yet."
                  sub="Results from Aether's background worker will appear here, waiting for your call."
                />
              ) : (
                <table className="w-full min-w-[840px] text-sm">
                  <thead>
                    <tr className="border-b border-line text-left text-xs text-ink-3">
                      <th className="px-3 py-2 font-medium">Task</th>
                      <th className="px-3 py-2 font-medium">Kind</th>
                      <th className="px-3 py-2 font-medium">Status</th>
                      <th className="px-3 py-2 font-medium">Result</th>
                      <th className="px-3 py-2 font-medium">Your call</th>
                      <th className="px-3 py-2 font-medium">Created</th>
                    </tr>
                  </thead>
                  <tbody>
                    {proactive.map((t) => (
                      <tr
                        key={t.id}
                        data-testid="proactive-row"
                        className="border-b border-line last:border-b-0"
                      >
                        <td data-label="Task" className="px-3 py-2 text-ink">{plainText(t.label)}
                          {t.payload?.tool && <div className="text-xs text-ink-3">{describeTool(t.payload.tool)}</div>}
                        </td>
                        <td data-label="Kind" className="px-3 py-2 text-ink-2">{describeSkill(t.skill)}</td>
                        <td data-label="Status" className={`whitespace-nowrap px-3 py-2 font-medium capitalize ${statusColor(t.status)}`}>{t.status}</td>
                        <td data-label="Result" className="max-w-sm whitespace-pre-wrap break-words px-3 py-2 text-xs text-ink-2">
                          {t.skill === "preparation" && t.status === "done" && !t.result ? "No new work to review." : plainText(t.result)}
                          {t.evidence && <details><summary className="cursor-pointer">Source excerpts</summary>{plainText(t.evidence)}</details>}
                        </td>
                        <td data-label="Actions" className="px-3 py-2">
                          {t.feedback ? (
                            <div>
                              <div className={`font-medium ${statusColor(t.feedback)}`}>{describeFeedback(t.feedback)}</div>
                              {t.feedback_note && (
                                <div className="text-xs text-ink-3">{plainText(t.feedback_note)}</div>
                              )}
                            </div>
                          ) : t.options.length > 0 ? (
                            <div className="flex flex-wrap items-center gap-1.5">
                              {t.options.map((v) => (
                                <Button
                                  key={v}
                                  kind={VERDICTS[v].kind}
                                  data-testid={`proactive-${v}-${t.id}`}
                                  disabled={Boolean(busy[t.id])}
                                  onClick={() => decideTask(t.id, v, t.actions?.[v])}
                                >
                                  {t.skill === "preparation" ? (v === "approve" ? "Useful" : "Dismiss") : VERDICTS[v].label}
                                </Button>
                              ))}
                            </div>
                          ) : null}
                          {notes[t.id] && (
                            <div data-testid={`proactive-note-${t.id}`} className="text-xs text-ink-3">
                              {notes[t.id]}
                            </div>
                          )}
                        </td>
                        <td data-label="Created" className="whitespace-nowrap px-3 py-2 font-mono text-[11px] tabular-nums text-ink-3">{fmtTime(t.created_at)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </Card>
          )}
          {tab === "responsibilities" && <Responsibilities />}
        </>
      )}
    </div>
  );
}
