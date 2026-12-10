// Memory & Context: what Aether remembers, in plain language, and the one
// place it can be made to forget. The backend authors every sentence this
// page shows (the `plain` field); nothing internal — an id, an event kind, a
// raw timestamp — is rendered. The context graph below is unchanged.
import { useEffect, useMemo, useRef, useState } from "react";
import PageHead from "../components/PageHead.jsx";
import { Card, Button, Field, Loading } from "../components/ui.jsx";
import EmptyState, { NoToken } from "../components/EmptyState.jsx";
import PersonCard from "../components/PersonCard.jsx";
import { useData } from "../store.jsx";
import { useNearSection } from "../hooks/useNearSection.js";
import { api, cachedPage, hasToken } from "../lib/api.js";
import { fmtTime } from "../lib/format.js";
import { describeClaimKind, describeMemoryItem } from "../lib/describe.js";

function ForgetControl({ id, busy, onForget }) {
  const [confirming, setConfirming] = useState(false);
  if (!onForget) return null;
  if (!busy && !confirming) {
    return (
      <Button kind="neutral" className="px-2.5 py-1 text-[12px]" onClick={() => setConfirming(true)}>
        Forget
      </Button>
    );
  }
  return (
    <span className="inline-flex items-center gap-2">
      <Button
        kind="deny"
        className="px-2.5 py-1 text-[12px]"
        disabled={busy}
        onClick={() => onForget(id)}
      >
        {busy ? "Forgetting..." : "Forget it"}
      </Button>
      {!busy && (
        <button
          type="button"
          className="text-[12px] text-ink-3 hover:text-ink"
          onClick={() => setConfirming(false)}
        >
          Cancel
        </button>
      )}
    </span>
  );
}

function StatusLine({ overview }) {
  if (!overview) return null;
  const semantic = overview.semantic_search || {};
  const parts = [
    [`${overview.resident_events}`, "remembered items in view"],
    [`${overview.indexed_chunks}`, "searchable pieces"],
    [`${overview.active_facts}`, "things it knows"],
    [`${overview.open_commitments}`, "open promises"],
    [`${overview.active_alerts}`, "active alerts"],
  ];
  return (
    <div className="mb-4 flex flex-wrap items-center gap-x-2 gap-y-1 text-[12px] text-ink-3">
      {parts.map(([count, word], i) => (
        <span key={word} className="inline-flex items-center gap-2">
          {i > 0 && <span aria-hidden="true">·</span>}
          <span className="font-medium text-ink-2 tabular-nums">{count}</span>
          <span>{word}</span>
        </span>
      ))}
      <span aria-hidden="true">·</span>
      <span>{semantic.status ? `${semantic.status}. ${semantic.note}` : semantic.on ? "search by meaning is on" : semantic.note}</span>
      {semantic.status && Number.isInteger(semantic.eligible) && (
        <span>{semantic.indexed} of {semantic.eligible} messages indexed{semantic.failed ? ` · ${semantic.failed} waiting to retry` : ""}</span>
      )}
    </div>
  );
}

export default function MemoryPage() {
  const { updatePeople } = useData();
  const [people, setPeople] = useState(() => cachedPage("/api/memory")?.people ?? null);
  const [error, setError] = useState("");
  const [search, setSearch] = useState("");
  const [overview, setOverview] = useState(() => cachedPage("/api/memory/overview"));
  const [items, setItems] = useState(() => cachedPage("/api/memory/items")?.items ?? null);
  const [freshItems, setFreshItems] = useState("");
  const [claims, setClaims] = useState(() => cachedPage("/api/memory/claims")?.claims ?? null);
  const [claimsFresh, setClaimsFresh] = useState(false);
  const [busy, setBusy] = useState("");
  const peopleSection = useRef(null);
  const claimsSection = useRef(null);
  const peopleNeeded = useNearSection(peopleSection, items !== null, Boolean(search) || people !== null);
  const claimsNeeded = useNearSection(claimsSection, items !== null, claims !== null);
  const itemsPath = search ? `/api/memory/items?q=${encodeURIComponent(search)}` : "/api/memory/items";

  useEffect(() => {
    const controller = new AbortController();
    const fetchItems = () => api(itemsPath, { signal: controller.signal })
      .then((value) => { setItems(value.items); setFreshItems(itemsPath); })
      .catch((err) => { if (err.message) setError(err.message); });
    const timer = search ? setTimeout(fetchItems, 250) : null;
    if (!search) fetchItems();
    return () => { clearTimeout(timer); controller.abort(); };
  }, [itemsPath, search]);

  const showOverview = items !== null;
  useEffect(() => {
    if (!showOverview) return;
    const controller = new AbortController();
    api("/api/memory/overview", { signal: controller.signal })
      .then(setOverview)
      .catch((err) => { if (err.message) setError(err.message); });
    return () => controller.abort();
  }, [showOverview]);

  useEffect(() => {
    if (!peopleNeeded) return;
    const controller = new AbortController();
    api("/api/memory", { signal: controller.signal })
      .then(({ people }) => { setPeople(people); updatePeople(people); })
      .catch((err) => { if (err.message) setError(err.message); });
    return () => controller.abort();
  }, [peopleNeeded, updatePeople]);

  useEffect(() => {
    if (!claimsNeeded) return;
    const controller = new AbortController();
    api("/api/memory/claims", { signal: controller.signal })
      .then(({ claims }) => { setClaims(claims); setClaimsFresh(true); })
      .catch((err) => { if (err.message) setError(err.message); });
    return () => controller.abort();
  }, [claimsNeeded]);

  const handleCount = useMemo(
    () => (people || []).reduce((n, p) => n + p.handles.length, 0),
    [people],
  );

  async function forget(kind, id) {
    setBusy(`${kind}:${id}`);
    setError("");
    try {
      const result = await api("/api/memory/forget", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ kind, id }),
      });
      if (result.overview) setOverview(result.overview);
      if (kind === "event") setItems((rows) => rows.filter((row) => row.id !== id));
      else setClaims((rows) => rows.filter((row) => !(row.id === id && row.kind === kind)));
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy("");
    }
  }

  const visible = (people || []).filter((p) => {
    if (!search) return true;
    const note = p.latest_note ? JSON.stringify(p.latest_note.payload) : "";
    return `${p.display_name} ${note}`.toLowerCase().includes(search.toLowerCase());
  });

  return (
    <div>
      <PageHead
        eyebrow="Context graph"
        title="Memory & Context"
        sub="What Aether remembers, and the people it has resolved across platforms. Forgetting something here removes it for good."
      />
      {!hasToken() ? (
        <Card><NoToken /></Card>
      ) : (
        <>
          <StatusLine overview={overview} />
          {error && (
            <Card className="mb-4 px-4 py-3">
              <p className="text-[13px] text-danger">{error}</p>
            </Card>
          )}

          <Card className="mb-4 p-5">
            <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
              <h2 className="text-[13px] font-medium text-ink">Remembered items</h2>
              <Field
                type="search"
                placeholder="Search memory"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                className="w-full sm:max-w-xs"
                data-testid="memory-search"
              />
            </div>
            {items === null ? (
              <Loading />
            ) : items.length === 0 ? (
              <EmptyState
                title={search ? "Nothing matches." : "Nothing remembered yet."}
                sub={
                  search
                    ? "Try another word, or clear the search."
                    : "Items Aether sees will appear here as it remembers them."
                }
              />
            ) : (
              <ul className="divide-y divide-[var(--aether-hairline)]">
                {items.map((item) => (
                  <li
                    key={item.id}
                    data-testid={`memory-item-${item.id}`}
                    className="flex flex-col items-start gap-2 py-3 sm:flex-row sm:items-center sm:gap-3"
                  >
                    <div className="min-w-0">
                      <p className="break-words text-[13px] text-ink">{describeMemoryItem(item)}</p>
                      <p className="text-[11.5px] text-ink-3">{fmtTime(item.at)}</p>
                    </div>
                    <ForgetControl
                      id={item.id}
                      busy={busy === `event:${item.id}`}
                      onForget={freshItems === itemsPath ? (id) => forget("event", id) : null}
                    />
                  </li>
                ))}
              </ul>
            )}
          </Card>

          <div ref={claimsSection} className="min-h-px" />
          {claims?.length > 0 && (
            <Card className="mb-4 p-5">
              <h2 className="mb-3 text-[13px] font-medium text-ink">Claims and promises</h2>
              <ul className="divide-y divide-[var(--aether-hairline)]">
                {claims.map((claim) => (
                  <li
                    key={`${claim.kind}:${claim.id}`}
                    data-testid={`memory-claim-${claim.kind}-${claim.id}`}
                    className="flex flex-col items-start gap-2 py-3 sm:flex-row sm:items-center sm:gap-3"
                  >
                    <div className="min-w-0">
                      <p className="text-[11px] uppercase tracking-wide text-ink-3">
                        {describeClaimKind(claim.kind)}
                      </p>
                      <p className="break-words text-[13px] text-ink">{claim.plain}</p>
                    </div>
                    <ForgetControl
                      id={claim.id}
                      busy={busy === `${claim.kind}:${claim.id}`}
                      onForget={claimsFresh ? (id) => forget(claim.kind, id) : null}
                    />
                  </li>
                ))}
              </ul>
            </Card>
          )}

          <div ref={peopleSection} className="min-h-px" />
          {people && <div className="mb-4 flex flex-wrap items-center gap-x-2 gap-y-1 text-[12px] text-ink-3">
            <span className="font-medium text-ink-2 tabular-nums">{people.length}</span> recognized
            people
            <span aria-hidden="true">·</span>
            <span className="font-medium text-ink-2 tabular-nums">{handleCount}</span> linked
            identities
            <span aria-hidden="true">·</span>
            <span>encrypted at rest</span>
          </div>}
          {!people ? null : people.length === 0 ? (
            <Card>
              <EmptyState
                title="No one recognized yet."
                sub="Aether links identities across platforms as it observes them — they'll appear here."
              />
            </Card>
          ) : visible.length === 0 ? (
            <Card>
              <EmptyState title="No matching people." sub="Try another name or detail from your context graph." />
            </Card>
          ) : (
            <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
              {visible.map((p) => <PersonCard key={p.id} person={p} />)}
            </div>
          )}
        </>
      )}
    </div>
  );
}
