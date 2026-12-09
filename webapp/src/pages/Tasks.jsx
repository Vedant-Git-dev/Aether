// The work queue: scheduled actions and what the background worker finished.
import { useEffect, useState } from "react";
import ListDetail, { useListDetail } from "../components/ListDetail.jsx";
import PageHead from "../components/PageHead.jsx";
import { Button, Card, SectionLabel } from "../components/ui.jsx";
import EmptyState, { NoToken } from "../components/EmptyState.jsx";
import { useToast } from "../components/Toasts.jsx";
import { useIsMobile } from "../hooks/useMediaQuery.js";
import { api, cachedPage, currentGeneration, hasToken, isReady } from "../lib/api.js";
import { useBusyAction } from "../lib/busy.js";
import { fmtTime } from "../lib/format.js";
import {
  describeTool,
  describeSkill,
  describeFeedback,
  plainText,
} from "../lib/describe.js";
import { statusColor } from "../lib/status.js";

const TASK_STATUSES = ["all", "pending", "running", "done", "failed"];

const VERDICTS = {
  approve: { label: "Approve", kind: "approve" },
  revise: { label: "Revise", kind: "neutral" },
  discard: { label: "Discard", kind: "deny" },
};

function TaskFacts({ task }) {
  return (
    <dl className="mt-2 grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 text-[12px]">
      <dt className="text-ink-3">Runs</dt>
      <dd className="font-mono tabular-nums text-ink-2">{fmtTime(task.run_at)}</dd>
      <dt className="text-ink-3">Status</dt>
      <dd className={`font-medium capitalize ${statusColor(task.status)}`}>{task.status}</dd>
      <dt className="text-ink-3">Created</dt>
      <dd className="font-mono tabular-nums text-ink-3">{fmtTime(task.created_at)}</dd>
    </dl>
  );
}

function TaskCard({ task, onShow }) {
  return (
    <div data-testid="task-row" className="px-4 py-2">
      <button
        type="button"
        data-detail-id={task.id}
        aria-label={`Show details for ${task.label}`}
        className="block min-h-11 w-full break-words text-left text-[13.5px] font-medium text-ink"
        onClick={onShow}
      >
        {task.label}
      </button>
      <TaskFacts task={task} />
    </div>
  );
}

function ProactiveCard({ task, actionsReady, note, onDecide }) {
  return (
    <div data-testid="proactive-row" className="p-4">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="text-[13.5px] font-medium text-ink">{task.label}</div>
          <div className="mt-0.5 text-[11.5px] text-ink-3">{describeSkill(task.skill)}</div>
        </div>
        <span className={`shrink-0 text-[11.5px] font-medium capitalize ${statusColor(task.status)}`}>
          {task.status}
        </span>
      </div>
      <p className="mt-2 text-[12.5px] leading-relaxed text-ink-2">{plainText(task.result)}</p>
      <div className="mt-3 flex flex-wrap items-center gap-1.5">
        {task.feedback ? (
          <div>
            <div className={`text-[12px] font-medium ${statusColor(task.feedback)}`}>
              {describeFeedback(task.feedback)}
            </div>
            {task.feedback_note && (
              <div className="text-[11.5px] text-ink-3">{plainText(task.feedback_note)}</div>
            )}
          </div>
        ) : task.options.length > 0 ? (
          task.options.map((v) => (
            <Button
              key={v}
              kind={VERDICTS[v].kind}
              data-testid={`proactive-${v}-${task.id}`}
              disabled={!actionsReady}
              onClick={() => onDecide(task.id, v)}
            >
              {VERDICTS[v].label}
            </Button>
          ))
        ) : null}
      </div>
      {note && (
        <div data-testid={`proactive-note-${task.id}`} className="mt-2 text-[11.5px] text-ink-3">
          {note}
        </div>
      )}
      <div className="mt-2 font-mono text-[10.5px] tabular-nums text-ink-3">
        {fmtTime(task.created_at)}
      </div>
    </div>
  );
}

export default function TasksPage() {
  const toast = useToast();
  const isMobile = useIsMobile();
  const detail = useListDetail();
  const [tasks, setTasks] = useState(() => cachedPage("/api/tasks")?.tasks ?? null);
  const [error, setError] = useState("");
  const [filter, setFilter] = useState("all");

  const [proactive, setProactive] = useState(null);
  const [proactiveError, setProactiveError] = useState("");
  const [scheduledAttempt, retryScheduled] = useState(0);
  const [proactiveAttempt, retryProactive] = useState(0);
  const [proactiveFresh, setProactiveFresh] = useState(false);
  const [busy, runBusy] = useBusyAction();
  const [notes, setNotes] = useState({});
  const scheduledSettled = tasks !== null || Boolean(error);
  const actionsReady = proactiveFresh && !Object.values(busy).some(Boolean);

  useEffect(() => {
    if (!hasToken()) return;
    const controller = new AbortController();
    setError("");
    api("/api/tasks", { signal: controller.signal })
      .then((d) => setTasks(d.tasks))
      .catch((e) => { if (e.message) setError(e.message); });
    return () => controller.abort();
  }, [scheduledAttempt]);

  useEffect(() => {
    if (!hasToken() || !scheduledSettled) return;
    const controller = new AbortController();
    setProactiveError("");
    api("/api/proactive/tasks", { signal: controller.signal })
      .then((d) => {
        setProactive(d.tasks);
        setProactiveFresh(true);
      })
      .catch((e) => { if (e.message) setProactiveError(e.message); });
    return () => controller.abort();
  }, [scheduledSettled, proactiveAttempt]);

  const count = (status) =>
    status === "all" ? (tasks || []).length : (tasks || []).filter((t) => t.status === status).length;

  const visible = (tasks || []).filter((t) => filter === "all" || t.status === filter);

  const decideTask = (id, verdict) => {
    if (!actionsReady) return;
    setProactiveFresh(false);
    return runBusy(id, verdict, async () => {
      const generation = currentGeneration();
      try {
        const d = await api(`/api/proactive/tasks/${id}/decide`, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ verdict }),
        });
        setNotes((n) => ({ ...n, [id]: d.note || "" }));
      } catch (err) {
        if (err.name !== "StaleResponse") setNotes((n) => ({ ...n, [id]: err.message }));
      } finally {
        if (generation === currentGeneration() && isReady()) {
          retryProactive((attempt) => attempt + 1);
        }
      }
    });
  };

  const taskTable = () => (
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
            onClick={() => toast(`${t.label}: ${describeTool(t.payload && t.payload.tool).toLowerCase()}`)}
            className="cursor-default border-b border-line last:border-b-0 hover:bg-subtle"
          >
            <td className="px-3 py-2 text-ink">{t.label}</td>
            <td className="whitespace-nowrap px-3 py-2 font-mono text-[11px] tabular-nums text-ink-2">{fmtTime(t.run_at)}</td>
            <td className={`whitespace-nowrap px-3 py-2 font-medium capitalize ${statusColor(t.status)}`}>{t.status}</td>
            <td className="whitespace-nowrap px-3 py-2 font-mono text-[11px] tabular-nums text-ink-3">{fmtTime(t.created_at)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );

  const proactiveTable = () => (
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
            <td className="px-3 py-2 text-ink">{t.label}</td>
            <td className="px-3 py-2 text-ink-2">{describeSkill(t.skill)}</td>
            <td className={`whitespace-nowrap px-3 py-2 font-medium capitalize ${statusColor(t.status)}`}>{t.status}</td>
            <td className="max-w-sm px-3 py-2 text-xs text-ink-2">{plainText(t.result)}</td>
            <td className="px-3 py-2">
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
                      disabled={!actionsReady}
                      onClick={() => decideTask(t.id, v)}
                    >
                      {VERDICTS[v].label}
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
            <td className="whitespace-nowrap px-3 py-2 font-mono text-[11px] tabular-nums text-ink-3">{fmtTime(t.created_at)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  );

  const selected = tasks?.find((task) => task.id === detail.selected);
  if (selected) {
    return (
      <ListDetail title={selected.label} backLabel="Back to scheduled actions" onBack={detail.close}>
        <p className="mt-2 text-sm text-ink-2">{describeTool(selected.payload?.tool)}</p>
        <TaskFacts task={selected} />
      </ListDetail>
    );
  }

  return (
    <div>
      <PageHead
        eyebrow="Work queue"
        title="Tasks"
        sub="Actions Aether has scheduled and what the background worker finished."
      />
      {!hasToken() ? (
        <Card><NoToken /></Card>
      ) : (
        <>
          <SectionLabel className="mb-2">Scheduled actions</SectionLabel>
          <div className="aether-toolbar mb-4 inline-flex flex-wrap gap-1 p-1">
            {TASK_STATUSES.map((status) => (
              <button
                key={status}
                type="button"
                data-active={filter === status ? "1" : "0"}
                onClick={() => setFilter(status)}
                className="aether-tab capitalize"
              >
                {status}
                <span className="text-[11px] tabular-nums text-ink-3">
                  ({count(status)})
                </span>
              </button>
            ))}
          </div>
          <Card className={isMobile ? "" : "overflow-x-auto"}>
            {error && tasks === null ? (
              <div>
                <EmptyState title="Could not load tasks." sub={error} />
                <div className="px-4 pb-4 text-center">
                  <Button onClick={() => retryScheduled((attempt) => attempt + 1)}>Try again</Button>
                </div>
              </div>
            ) : tasks === null ? (
              <div className="px-4 py-10 text-center text-[13px] text-ink-3">Loading…</div>
            ) : tasks.length === 0 ? (
              <EmptyState
                title="Nothing scheduled."
                sub="Actions Aether schedules for later will appear here."
              />
            ) : visible.length === 0 ? (
              <EmptyState title="No tasks in this state." sub="Try a different tab above." />
            ) : isMobile ? (
              <div ref={detail.list} className="divide-y divide-[var(--aether-hairline)]">
                {visible.map((t) => (
                  <TaskCard
                    key={t.id}
                    task={t}
                    onShow={() => detail.open(t.id)}
                  />
                ))}
              </div>
            ) : (
              taskTable()
            )}
          </Card>

          <SectionLabel className="mt-8 mb-2">Background work</SectionLabel>
          <Card className={isMobile ? "" : "overflow-x-auto"} data-testid="proactive-card">
            {proactiveError ? (
              <EmptyState title="Could not load background work." sub={proactiveError} />
            ) : proactive === null ? (
              <div className="px-4 py-10 text-center text-[13px] text-ink-3">Loading…</div>
            ) : proactive.length === 0 ? (
              <EmptyState
                title="No background work yet."
                sub="Results from Aether's background worker will appear here, waiting for your call."
              />
            ) : isMobile ? (
              <div className="divide-y divide-[var(--aether-hairline)]">
                {proactive.map((t) => (
                  <ProactiveCard
                    key={t.id}
                    task={t}
                    actionsReady={actionsReady}
                    note={notes[t.id]}
                    onDecide={decideTask}
                  />
                ))}
              </div>
            ) : (
              proactiveTable()
            )}
          </Card>
        </>
      )}
    </div>
  );
}
