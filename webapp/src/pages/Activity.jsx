import Icon from "../components/Icon.jsx";
import { useEffect, useMemo, useState } from "react";
import MediaBlock from "../components/MediaBlock.jsx";
import { Card, Field, Select, Toggle } from "../components/ui.jsx";
import EmptyState, { NoToken } from "../components/EmptyState.jsx";
import { useData } from "../store.jsx";
import { hasToken } from "../lib/api.js";
import { appLabel, describeEvent } from "../lib/describe.js";

const time = new Intl.DateTimeFormat(undefined, { hour: "numeric", minute: "2-digit" });
const date = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" });

function eventTime(at) {
  const value = new Date(at);
  if (!at || Number.isNaN(value.getTime())) return "—";
  const today = new Date().toDateString() === value.toDateString();
  return today ? time.format(value) : `${date.format(value)}, ${time.format(value)}`;
}

export default function ActivityPage() {
  const { events, ensurePeople } = useData();
  const [source, setSource] = useState("");
  const [search, setSearch] = useState("");
  const [salientOnly, setSalientOnly] = useState(false);

  // one fetch per session — names stop falling back to handles once it lands
  useEffect(() => { ensurePeople(); }, [ensurePeople]);

  const sources = useMemo(
    () => Array.from(new Set(events.map((e) => e.source))).sort(),
    [events],
  );

  const filtered = events.filter((e) => {
    if (source && e.source !== source) return false;
    if (salientOnly && !e.memorable) return false;
    if (search) {
      const { title, detail } = describeEvent(e);
      if (!`${title} ${detail} ${appLabel(e.source)}`.toLowerCase().includes(search.toLowerCase())) return false;
    }
    return true;
  });

  return (
    <div>
      {!hasToken() ? (
        <Card><NoToken /></Card>
      ) : (
        <>
          <div className="mb-5 flex flex-wrap items-center gap-3 sm:gap-4">
            <label className="relative w-full sm:w-auto sm:max-w-md sm:flex-1">
              <Icon name="search" className="absolute left-3 top-2.5 size-5 text-ink-2" />
              <Field type="search" aria-label="Search activity" placeholder="Search activity"
                value={search} onChange={e => setSearch(e.target.value)}
                className="h-10 w-full pl-10 text-sm" />
            </label>
            <Select data-testid="filter-source" aria-label="Filter by app"
              value={source} onChange={e => setSource(e.target.value)} className="h-10 w-32 text-sm sm:w-44">
              <option value="">All apps</option>
              {sources.map(s => <option key={s} value={s}>{appLabel(s)}</option>)}
            </Select>
            <Toggle className="ml-auto flex-row-reverse" label="Important only"
              checked={salientOnly} onChange={e => setSalientOnly(e.target.checked)} />
          </div>
          {events.length === 0 ? (
            <EmptyState title="No activity yet." />
          ) : filtered.length === 0 ? (
            <EmptyState title="No events match these filters." />
          ) : filtered.map(e => {
            const { title, detail } = describeEvent(e);
            const source = appLabel(e.source);
            const icon = { Email: "mail", Calendar: "calendar", Telegram: "chat", WhatsApp: "chat",
              GitHub: "github", Files: "docs", Tasks: "tasks", Alerts: "alerts" }[source] || "activity";
            return (
              <article key={e.id} data-testid="event-row"
                className="aether-row grid grid-cols-[1fr_auto] items-center gap-x-4 gap-y-1 py-4 sm:grid-cols-[8rem_1fr_auto] sm:px-2">
                <div className="flex items-center gap-3 text-sm text-ink-2">
                  <Icon name={icon} className="size-5 shrink-0 text-ink-3" />
                  {source}
                </div>
                <div className="col-span-2 min-w-0 wrap-anywhere sm:col-span-1">
                  <div className="text-[15px] font-medium">{title.startsWith(`${source} · `) ? title.slice(source.length + 3) : title}</div>
                  {detail && <div className="mt-0.5 text-sm text-ink-2">{detail}</div>}
                  {e.payload?.media_id && (
                    <Attachment mediaId={e.payload.media_id} />
                  )}
                </div>
                <time className="col-start-2 row-start-1 text-xs tabular-nums text-ink-2 sm:col-start-3 sm:text-[13px]">
                  {eventTime(e.at)}
                </time>
              </article>
            );
          })}
        </>
      )}
    </div>
  );
}

function Attachment({ mediaId }) {
  const [open, setOpen] = useState(false);
  return (
    <details className="mt-1 text-[13px] text-ink-2" onToggle={e => setOpen(e.currentTarget.open)}>
      <summary className="w-fit list-none underline decoration-line-strong underline-offset-4 hover:text-ink [&::-webkit-details-marker]:hidden">
        Preview attachment
      </summary>
      {open && <MediaBlock mediaId={mediaId} />}
    </details>
  );
}
