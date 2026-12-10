// The expanded trace: what triggered it, every gated call with its ruling,
// the reasoning, the reply, and the result. All plain text, colored only by
// the decision classes.
import { appLabel, personName, describeTool, describeRule, describeObservation, describeRecall, describeTrigger, humanize, plainText, summarizeResult, quote, paramRows, AUDIT_DECISIONS, TRACE_SECTIONS } from "../lib/describe.js";
import { fmtTime } from "../lib/format.js";
import { statusColor } from "../lib/status.js";

const AUTHORIZATION = {
  allow: "Allowed",
  deny: "Rejected",
  require_approval: "Waiting for approval",
  approved: "Approved",
  denied: "Rejected",
  error: "Could not authorize",
};

const EXECUTION = {
  ok: "Completed",
  empty: "No result",
  refused: "Did not run",
  pending: "On hold",
  unavailable: "Unavailable",
  error: "Failed",
};

function CallRow({ c }) {
  return (
    <div data-testid="trace-call" className="aether-inset mt-2.5 px-3 py-2.5">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        {/* the recorded plain sentence (the model's own, or the backend's
            vocabulary) — scrubbed, since model text is untrusted; the raw
            name is only a fallback for rows nothing described */}
        <span className="min-w-0 break-words text-sm text-ink">{c.plain ? plainText(c.plain) : describeTool(c.name)}</span>
        <span className={`shrink-0 text-xs font-medium ${statusColor(c.decision === "error" ? "error" : c.decision)}`}>
          {AUTHORIZATION[c.decision] || AUDIT_DECISIONS[c.decision] || humanize(c.decision)}
        </span>
      </div>
      {EXECUTION[c.status] && <div className="mt-1 text-xs text-ink-3">{c.effect_committed ? "Action recorded" : EXECUTION[c.status]}</div>}
      {c.matched_rule && describeRule(c.matched_rule) ? (
        <div className="mt-1 text-xs text-ink-3">{describeRule(c.matched_rule)}</div>
      ) : null}
      {/* a parked call's result is an instruction to the model ("held for
          approval (#N) — …"), never human text — the Parked line says it */}
      {c.result && !c.approval_id ? (
        <div className={`mt-1 text-xs ${c.is_error ? "text-danger" : "text-ink-3"}`}>
          {c.is_error ? `failed: ${quote(plainText(c.result), 160)}` : summarizeResult(c.result)}
        </div>
      ) : null}
      {c.approval_id ? (
        <div className="mt-1 text-xs text-ink-3">
          Parked as <a href="#/tasks" className="text-accent underline">approval #{c.approval_id}</a>
        </div>
      ) : null}
    </div>
  );
}

function ModelTimeline({ steps, calls }) {
  const shown = new Set(steps.flatMap((step) => step.call_indexes || []));
  return (
    <>
      <div className="surface-head mt-5">Model thinking</div>
      {!steps.length && <p className="mt-1 text-sm text-ink-3">No model used.</p>}
      {steps.map((step, i) => (
        <div key={i} className="mt-3 border-l border-[var(--aether-hairline)] pl-3">
          {step.thinking ? (
            <details>
              <summary className="min-h-11 cursor-pointer py-2.5 text-sm text-ink">
                Turn {i + 1} · {step.thinking_is_summary ? "Reasoning summary" : "Thinking"}
              </summary>
              <p className="mt-2 whitespace-pre-wrap break-words text-sm text-ink-2">{plainText(step.thinking)}</p>
            </details>
          ) : <p className="text-sm text-ink-3">Turn {i + 1} · Thinking unavailable</p>}
          {(step.call_indexes || []).map((index) => calls[index] && <CallRow key={index} c={calls[index]} />)}
        </div>
      ))}
      {calls.some((_, i) => !shown.has(i)) && <div className="surface-head mt-5">Tool calls</div>}
      {calls.map((c, i) => !shown.has(i) && <CallRow key={i} c={c} />)}
    </>
  );
}

export default function TraceDetail({ t }) {
  const p = t.payload || {};
  const hasModelSteps = Array.isArray(p.model_steps);
  const hasChatOutput = Array.isArray(p.chat_output);
  const contextCalls = hasModelSteps ? p.model_steps.slice(0, -1).flatMap((step) =>
    (step.call_indexes || []).map((index) => p.calls?.[index])
      .filter((call) => call?.result && call.status === "ok"),
  ) : [];

  return (
    <div>
      {t.kind === "turn" && p.trigger && (
        <>
          <div className="surface-head">Inputs</div>
          {(p.trigger.messages || []).map((m, i) => (
            <div data-testid="trace-line" key={`m${i}`} className="text-sm text-ink-2">
              <span className="text-ink-3">{appLabel(m.surface) || "chat"} · </span>
              {personName(m.surface, m.handle)} said: {quote(plainText(m.text), 220)}
            </div>
          ))}
          {(p.trigger.observations || []).map((o, i) => (
            <div data-testid="trace-line" key={`o${i}`} className="mt-1 text-xs text-ink-3">
              Also seen: {describeObservation(o)}
            </div>
          ))}
        </>
      )}

      {(t.kind === "alert" || t.kind === "routine") && (p.alert || p.routine) && (
        <>
          <div data-testid="trace-line" className="text-sm text-ink-2">
            Alert "{p.alert?.title || p.routine?.label}" matched
            {p.routine?.trigger ? (
              <span className="text-ink-3"> — {describeTrigger(p.routine.trigger)}</span>
            ) : null}
          </div>
          {p.event && (
            <div data-testid="trace-line" className="mt-1 text-xs text-ink-3">
              Because: {describeObservation(p.event)}
            </div>
          )}
        </>
      )}

      {t.kind === "scheduled" && p.action && (
        <div data-testid="trace-line" className="text-sm text-ink-2">
          Scheduled action "{p.action.label}"
          <span className="text-ink-3"> — due {fmtTime(p.action.run_at)}</span>
        </div>
      )}

      {t.kind === "carry_out" && (
        <>
          <div data-testid="trace-line" className="text-sm text-ink-2">
            Carrying out approval #{p.approval_id}: {describeTool(p.tool)}
            {p.decided_by ? <span className="text-ink-3"> — decided by {p.decided_by === "user" ? "you" : appLabel(p.decided_by)}</span> : null}
          </div>
          {paramRows(p.params).length > 0 && (
            <dl className="mt-2 grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 text-sm">
              {paramRows(p.params).map(([k, v]) => (
                <div key={k} className="contents">
                  <dt className="text-ink-3">{k}</dt>
                  <dd className="text-ink-2">{v}</dd>
                </div>
              ))}
            </dl>
          )}
        </>
      )}

      {hasModelSteps ? <ModelTimeline steps={p.model_steps} calls={p.calls || []} /> : (
        <>
          {(p.calls || []).length > 0 && <div className="surface-head mt-5">Tool calls</div>}
          {(p.calls || []).map((c, i) => <CallRow key={i} c={c} />)}
        </>
      )}

      {!hasModelSteps && Array.isArray(p.reasoning) && p.reasoning.length > 0 && (
        <>
          <div className="surface-head mt-5">Reasoning</div>
          {/* the loop can repeat a line across steps — collapse consecutive dupes */}
          {p.reasoning.filter((r, i) => i === 0 || r !== p.reasoning[i - 1]).map((r, i) => (
            <div key={i} className="mt-1 text-xs text-ink-2">{plainText(r)}</div>
          ))}
        </>
      )}
      {((p.trigger?.recalled || []).length > 0 || hasModelSteps) && (
        <details className="mt-5">
          <summary className="min-h-11 cursor-pointer py-2.5 text-sm text-ink">Context supplied to the model</summary>
          {(p.trigger?.recalled || []).length === 0 && contextCalls.length === 0 && <p className="mt-1 text-sm text-ink-3">No additional context recorded.</p>}
          {(p.trigger?.recalled || []).map((r, i) => (
            <div data-testid="trace-line" key={i} className="mt-1 break-words text-sm text-ink-2">
              Kept in mind: {describeRecall(r)}
            </div>
          ))}
          {contextCalls.map((call, i) => (
            <p key={i} className="mt-1 break-words text-sm text-ink-2">
              {summarizeResult(call.result)}
            </p>
          ))}
        </details>
      )}

      {!hasChatOutput && (p.reply || (p.result !== undefined && t.kind !== "turn")) && (
        <div className="surface-head mt-4">Answer</div>
      )}
      {!hasChatOutput && p.reply && (
        <div className="mt-1 text-sm text-ink-2">{plainText(p.reply)}</div>
      )}

      {p.usage ? (
        <div className="mt-3 text-xs text-ink-3">
          {p.usage.input_tokens + p.usage.output_tokens} tokens
          {p.usage.cache_read_tokens
            ? ` · ${p.usage.cache_read_tokens} served from cache`
            : ""}
        </div>
      ) : null}

      {(p.internal || p.internal_notes) && (
        <>
          <div className="surface-head mt-5">{TRACE_SECTIONS.internal}</div>
          {p.internal && (
            <div className="mt-1 text-xs text-ink-3">{plainText(p.internal)}</div>
          )}
          {p.internal_notes && (
            <div className="mt-1 text-xs text-ink-3">{plainText(p.internal_notes)}</div>
          )}
        </>
      )}

      {p.result !== undefined && t.kind !== "turn" && (
        <div className={`mt-3 text-xs ${p.is_error ? "text-danger" : "text-ink-3"}`}>
          {p.is_error ? `failed: ${quote(plainText(String(p.result)), 200)}` : summarizeResult(String(p.result))}
        </div>
      )}

      {p.error && (
        <div className="mt-2 text-xs text-danger">What stopped it: {plainText(p.error)}</div>
      )}
      {hasChatOutput && (
        <>
          <div className="surface-head mt-5">{p.delivery ? "Chat delivery" : "Chat output"}</div>
          {p.chat_output.length === 0 && <p className="mt-1 text-sm text-ink-3">{p.delivery === "unconfirmed" ? "Delivery could not be confirmed." : "No chat message sent."}</p>}
          {p.chat_output.map((message, i) => (
            <p key={i} className="mt-1 whitespace-pre-wrap break-words text-sm text-ink-2">{plainText(message)}</p>
          ))}
        </>
      )}
    </div>
  );
}
