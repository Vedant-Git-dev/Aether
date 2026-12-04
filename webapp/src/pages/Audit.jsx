// The tamper-evident log: every policy decision in a hash chain. The chain
// verdict is plain colored text beside the head hash — no banner fills.
import { useState } from "react";
import ListDetail, { useListDetail } from "../components/ListDetail.jsx";
import PageHead from "../components/PageHead.jsx";
import { Card, Field, Loading, Select } from "../components/ui.jsx";
import EmptyState, { NoToken } from "../components/EmptyState.jsx";
import Icon from "../components/Icon.jsx";
import { useToast } from "../components/Toasts.jsx";
import { useIsMobile } from "../hooks/useMediaQuery.js";
import { useData } from "../store.jsx";
import { hasToken } from "../lib/api.js";
import { fmtTime, shortHash } from "../lib/format.js";
import { describeTool, describeOutcome, describeRule, humanize, ACTOR_LABELS, AUDIT_DECISIONS } from "../lib/describe.js";
import { statusColor } from "../lib/status.js";

function AuditFacts({ entry }) {
  return (
    <dl className="mt-2 grid grid-cols-[max-content_minmax(0,1fr)] gap-x-4 gap-y-1 break-words text-[11.5px]">
      <dt className="text-ink-3">Recorded</dt>
      <dd className="text-ink-2">{fmtTime(entry.at)}</dd>
      <dt className="text-ink-3">Who</dt>
      <dd className="text-ink-2">{ACTOR_LABELS[entry.actor] || humanize(entry.actor)}</dd>
      <dt className="text-ink-3">Decision</dt>
      <dd className={statusColor(entry.decision)}>{AUDIT_DECISIONS[entry.decision] || humanize(entry.decision)}</dd>
      <dt className="text-ink-3">Why</dt>
      <dd className="text-ink-2">{describeRule(entry.rules_matched)}</dd>
      <dt className="text-ink-3">Result</dt>
      <dd className="text-ink-2">{describeOutcome(entry.outcome)}</dd>
      <dt className="text-ink-3">Chain</dt>
      <dd className="font-mono text-ink-3">{shortHash(entry.hash)}</dd>
    </dl>
  );
}

function AuditCard({ entry, onShow }) {
  const action = describeTool(entry.tool);
  return (
    <div data-testid="audit-card" className="px-4 py-2">
      <button
        type="button"
        data-detail-id={entry.seq}
        className="block min-h-11 w-full break-words text-left text-[13.5px] font-medium text-ink"
        aria-label={`Show details for audit entry ${entry.seq}, ${action}`}
        onClick={onShow}
      >
        {action}
      </button>
      <AuditFacts entry={entry} />
    </div>
  );
}

export default function AuditPage() {
  const { audit, auditStatus } = useData();
  const toast = useToast();
  const isMobile = useIsMobile();
  const detail = useListDetail();
  const [decisionFilter, setDecisionFilter] = useState("");
  const [search, setSearch] = useState("");

  const chain = audit.chain;
  const entries = audit.entries || [];

  const rows = entries.filter((e) => {
    if (decisionFilter && e.decision !== decisionFilter) return false;
    if (search && !`${describeTool(e.tool)} ${describeOutcome(e.outcome)} ${describeRule(e.rules_matched)}`
      .toLowerCase().includes(search.toLowerCase())) return false;
    return true;
  });

  const selected = entries.find((entry) => entry.seq === detail.selected);
  if (selected) {
    return (
      <ListDetail title={describeTool(selected.tool)} backLabel="Back to audit log" onBack={detail.close}>
        <p className="mt-2 text-sm text-ink-2">Audit entry {selected.seq}</p>
        <AuditFacts entry={selected} />
      </ListDetail>
    );
  }

  return (
    <div>
      <PageHead
        eyebrow="Verifiability"
        title="Audit Log"
        sub="Every decision Aether's policy made, in a tamper-evident hash chain."
      />
      {!hasToken() ? (
        <Card><NoToken /></Card>
      ) : (
        <>
          {chain && (
            <Card className="mb-4 flex flex-wrap items-center gap-x-4 gap-y-2 p-4">
              <span className="flex items-center gap-2.5">
                <span className="aether-inset grid h-8 w-8 shrink-0 place-items-center rounded-lg">
                  <Icon
                    name="shield"
                    className={`h-4 w-4 ${chain.ok ? "text-success" : "text-danger"}`}
                  />
                </span>
                <span className={`text-[13px] font-medium ${chain.ok ? "text-success" : "text-danger"}`}>
                  {chain.ok ? "Chain integrity verified" : "Chain integrity broken"}
                </span>
              </span>
              <span className="text-[12px] text-ink-2">
                {chain.ok
                  ? `All ${chain.entries} record${chain.entries === 1 ? "" : "s"} are valid.`
                  : `Broken at #${chain.first_bad_seq}: ${chain.problem || "mismatch"}`}
              </span>
              <span className="ml-auto flex items-center gap-1.5 text-[11.5px] text-ink-3">
                head hash <code className="font-mono text-ink-2">{shortHash(chain.head_hash)}</code>
              </span>
            </Card>
          )}

          <div className="aether-toolbar mb-4 flex flex-wrap items-center gap-2 px-3 py-2.5">
            <Select
              value={decisionFilter}
              onChange={(e) => setDecisionFilter(e.target.value)}
              className="min-w-0 flex-1 sm:min-w-[172px] sm:flex-none"
            >
              <option value="">All decisions</option>
              <option value="allow">Allowed</option>
              <option value="approve">Held for approval</option>
              <option value="deny">Blocked</option>
              <option value="filtered">Filtered out</option>
              <option value="info">Noted</option>
            </Select>
            <Field
              type="search"
              placeholder="Search actions"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              className="min-w-0 flex-1 sm:max-w-xs"
            />
          </div>

          <Card className={isMobile ? "" : "overflow-x-auto"}>
            {!auditStatus.loaded ? (
              <Loading label="Reading the audit log…" />
            ) : auditStatus.error && entries.length === 0 ? (
              <EmptyState title="Could not load the audit log." sub={auditStatus.error} />
            ) : entries.length === 0 ? (
              <EmptyState
                title="No entries yet."
                sub="Actions will appear here as Aether's policy evaluates them."
              />
            ) : rows.length === 0 ? (
              <EmptyState title="No entries match these filters." />
            ) : isMobile ? (
              <div ref={detail.list} className="divide-y divide-[var(--aether-hairline)]">
                {rows.map((e) => (
                  <AuditCard
                    key={e.seq}
                    entry={e}
                    onShow={() => detail.open(e.seq)}
                  />
                ))}
              </div>
            ) : (
              <table className="w-full min-w-[1040px] text-sm">
                <thead>
                  <tr className="border-b border-line text-left text-xs text-ink-3">
                    <th className="px-3 py-2 font-medium">Seq</th>
                    <th className="px-3 py-2 font-medium">Time</th>
                    <th className="px-3 py-2 font-medium">Who</th>
                    <th className="px-3 py-2 font-medium">Action</th>
                    <th className="px-3 py-2 font-medium">Decision</th>
                    <th className="px-3 py-2 font-medium">Why</th>
                    <th className="px-3 py-2 font-medium">Result</th>
                    <th className="px-3 py-2 font-medium">Chain</th>
                  </tr>
                </thead>
                <tbody>
                  {rows.map((e) => (
                    <tr
                      key={e.seq}
                      onClick={() => toast(`#${e.seq} · ${describeTool(e.tool)}`)}
                      className="cursor-default border-b border-line last:border-b-0 hover:bg-subtle"
                    >
                      <td className="whitespace-nowrap px-3 py-2 font-mono text-[11px] text-ink-3">#{e.seq}</td>
                      <td className="whitespace-nowrap px-3 py-2 font-mono text-[11px] text-ink-3">{fmtTime(e.at)}</td>
                      <td className="whitespace-nowrap px-3 py-2 text-ink-2">{ACTOR_LABELS[e.actor] || humanize(e.actor)}</td>
                      <td className="px-3 py-2 text-ink">{describeTool(e.tool)}</td>
                      <td className={`whitespace-nowrap px-3 py-2 font-medium ${statusColor(e.decision)}`}>
                        {AUDIT_DECISIONS[e.decision] || humanize(e.decision)}
                      </td>
                      <td className="px-3 py-2 text-xs text-ink-3">{describeRule(e.rules_matched)}</td>
                      <td className="px-3 py-2 text-xs text-ink-2">{describeOutcome(e.outcome)}</td>
                      <td className="whitespace-nowrap px-3 py-2 font-mono text-[11px] text-ink-3">{shortHash(e.hash)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </Card>
        </>
      )}
    </div>
  );
}
