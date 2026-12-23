// Memory & Context: what Aether remembers, in plain language, and the one
// place it can be made to forget. The backend authors every sentence this
// page shows (the `plain` field); nothing internal — an id, an event kind, a
// raw timestamp — is rendered. The context graph below is unchanged.
import { useEffect, useMemo, useState } from "react";
import ProfileReview from "../components/ProfileReview.jsx";
import PageHead from "../components/PageHead.jsx";
import { Card, Button, Field, Loading } from "../components/ui.jsx";
import EmptyState, { NoToken } from "../components/EmptyState.jsx";
import PersonCard from "../components/PersonCard.jsx";
import { useData } from "../store.jsx";
import { api, hasToken } from "../lib/api.js";
import { fmtTime } from "../lib/format.js";
import { describeClaimKind, describeMemoryItem, plainText } from "../lib/describe.js";

const choices = [
  ["private", "Private chat", "Use only your current text. No saved chat, attachments, tools or automatic retries."],
  ["recent", "Recent conversation", "Use recent messages from the same verified chat."],
  ["history", "Search history", "Look up older messages and events."],
  ["personalization", "Personalization", "Use your profile and learn from connected events."],
  ["connected", "Connected sources", "Accept and use events from linked feeds. WhatsApp history has separate controls."],
];

const workLevels = [
  ["off", "Off"],
  ["local", "Remember work and temporary sources in each verified chat"],
  ["learning", "Summarize eligible threads and suggest methods for review"],
  ["handoff", "Allow reviewed links to another verified chat"],
  ["delegation", "Allow separately approved draft checks and optional work notices"],
];

function WorkChoices({ state, onChange, busy }) {
  const limit = workLevels.findIndex(([key]) => key === state.ceiling);
  const current = workLevels.findIndex(([key]) => key === state.preferences.continuity);
  if (limit <= 0 || current < 0) return null;
  const paused = choices.some(([key]) => key === "private" ? state.preferences[key] : !state.preferences[key]);
  return (
    <fieldset className="mt-3" disabled={busy}>
      <legend className="font-medium">Ongoing work</legend>
      <p className="my-2 text-ink-3">Each choice includes the ones above it. Applies across your verified chats, without sharing their history. Lowering this choice stops later features but keeps saved work for review and deletion in Tasks.</p>
      {paused && <p>Paused by your memory choices.</p>}
      {workLevels.slice(0, limit + 1).map(([key, title], index) => (
        <label key={key} className="flex items-start gap-3 py-2">
          <input type="radio" name="work-level" className="mt-1" checked={current === index}
            disabled={index > current + 1 || (paused && index > current)}
            onChange={() => onChange("continuity", key)} />
          {title}
        </label>
      ))}
      <p className="mt-2 text-ink-3">Changing this choice clears temporary sources, stops checks and turns off work notices. Review links and pending actions again.</p>
    </fieldset>
  );
}

function MemoryChoices({ state, onChange, busy }) {
  if (!state) return null;
  return (
    <Card className="mb-4 p-5 text-[13px]">
      <h2 className="font-medium">What Aether can use</h2>
      <p className="my-2 text-ink-3">Wait for confirmation before sending a message. Private chat is for Telegram and Discord. Your messaging service and model provider may keep copies.</p>
      {choices.map(([key, title, detail]) => (
        <label key={key} className="flex items-start gap-3 py-2">
          <input type="checkbox" className="mt-1" checked={state.preferences[key]} disabled={busy}
            onChange={(event) => onChange(key, event.target.checked)} />
          <span>{title}<span className="block text-ink-3">{detail}</span></span>
        </label>
      ))}
      <WorkChoices state={state} onChange={onChange} busy={busy} />
      <p className="mt-2 text-ink-3">Pausing a source limits chat to text without tools. Private chat overrides all other choices. Pausing does not erase records or stop schedules. Changes and forgetting clear temporary context and held replies, stop pending retries and require fresh reviews.</p>
      <p className="mt-2 text-ink-3">Receipts, past approvals, audit records, inactive claims, cancelled promises and activity history can remain. Forgetting does not undo actions or delete external copies.</p>
    </Card>
  );
}

function ForgetControl({ kind, id, busy, onForget }) {
  const [preview, setPreview] = useState("");
  const [error, setError] = useState("");
  async function review() {
    setError("");
    try {
      const result = await api("/api/memory/preview", {
        method: "POST", headers: { "content-type": "application/json" },
        body: JSON.stringify({ kind, id }),
      });
      setPreview(plainText(result.plain));
      setConfirming(true);
    } catch {
      setError("Could not check what would change. Try again.");
    }
  }
  const [confirming, setConfirming] = useState(false);
  if (!busy && !confirming) {
    return (
      <span>
      {error && <span role="alert">{error}</span>}
      <Button kind="neutral" className="px-2.5 py-1 text-[12px]" onClick={review}>
        Forget
      </Button>
      </span>
    );
  }
  return (
    <span className="inline-flex flex-wrap items-center gap-2">
      <span role="status" className="text-[12px]">{preview}</span>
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
      <span>{semantic.on ? "search by meaning is on" : semantic.note}</span>
    </div>
  );
}

export default function MemoryPage() {
  const { people, updatePeople, ensurePeople } = useData();
  const [error, setError] = useState("");
  const [search, setSearch] = useState("");
  const [loaded, setLoaded] = useState(false);
  const [overview, setOverview] = useState(null);
  const [items, setItems] = useState([]);
  const [claims, setClaims] = useState([]);
  const [busy, setBusy] = useState("");
  const [controls, setControls] = useState(null);
  const [status, setStatus] = useState("");

  const [profile, setProfile] = useState(null);
  const otherClaims = claims.filter((claim) => claim.kind !== "fact");

  async function saveProfile(edit) {
    setBusy("profile");
    setStatus("");
    setError("");
    try {
      const result = await api("/api/memory/profile", {
        method: "PUT", headers: { "content-type": "application/json" },
        body: JSON.stringify({ expected: profile.expected, version: profile.version, ...edit }),
      });
      setProfile(result);
      setControls(await api("/api/memory/controls"));
      setClaims((await api("/api/memory/claims")).claims);
      setOverview(await api("/api/memory/overview"));
      setStatus("Profile updated.");
      return true;
    } catch (e) {
      setError(e.message);
      return false;
    } finally {
      setBusy("");
    }
  }

  async function change(key, value) {
    setBusy("controls");
    setError("");
    setStatus("");
    try {
      const result = await api("/api/memory/controls", {
        method: "PUT", headers: { "content-type": "application/json" },
        body: JSON.stringify({ ...controls, preferences: { ...controls.preferences, [key]: value } }),
      });
      setControls(result);
      setProfile(await api("/api/memory/profile"));
      setClaims((await api("/api/memory/claims")).claims);
      setStatus(result.preferences[key] === value ? "Memory choices saved." : "Memory changed. Review your choices.");
    } catch {
      setError("Could not confirm your memory choices. Refresh and check before chatting.");
    } finally {
      setBusy("");
    }
  }

  useEffect(() => {
    if (!hasToken() || loaded) return;
    let alive = true;
    // this page always shows the current graph — it refetches on every visit
    api("/api/memory")
      .then((d) => { if (alive) { updatePeople(d.people); setLoaded(true); } })
      .catch((e) => alive && setError(e.message));
    // but describe() only needs people once per session
    ensurePeople();
    return () => { alive = false; };
  }, [loaded, updatePeople, ensurePeople]);

  useEffect(() => {
    if (!hasToken()) return;
    let alive = true;
    Promise.all([
      api("/api/memory/overview"),
      api("/api/memory/items"),
      api("/api/memory/claims"),
      api("/api/memory/controls"),
      api("/api/memory/profile"),
    ])
      .then(([o, i, c, choices, profile]) => {
        if (alive) setProfile(profile);
        if (alive) setControls(choices);
        if (!alive) return;
        setOverview(o);
        setItems(i.items || []);
        setClaims(c.claims || []);
      })
      .catch((e) => alive && setError(e.message));
    return () => { alive = false; };
  }, [loaded]);

  useEffect(() => {
    if (!hasToken() || !loaded) return;
    let alive = true;
    const timer = setTimeout(() => {
      api(`/api/memory/items?q=${encodeURIComponent(search)}`)
        .then((d) => alive && setItems(d.items || []))
        .catch((e) => alive && setError(e.message));
    }, 250);
    return () => { alive = false; clearTimeout(timer); };
  }, [search, loaded]);

  const handleCount = useMemo(
    () => people.reduce((n, p) => n + p.handles.length, 0),
    [people],
  );

  async function keepOpen({ id, update }) {
    setBusy(`keep:${id}`);
    setError("");
    setStatus("");
    try {
      await api(`/api/memory/commitments/${id}/keep/${update.id}`, { method: "POST" });
      setClaims((rows) => rows.map((row) =>
        row.kind === "commitment" && row.id === id && row.update?.id === update.id
          ? { ...row, update: null } : row,
      ));
      setStatus("Kept open. I’ll ignore this update for this promise.");
    } catch {
      setError("Could not confirm that change. Refresh and review the promise.");
    } finally {
      setBusy("");
    }
  }

  async function complete(id) {
    setBusy(`complete:${id}`);
    setError("");
    setStatus("");
    try {
      const result = await api(`/api/memory/commitments/${id}/complete`, { method: "POST" });
      setOverview(result.overview);
      setClaims((rows) => rows.filter((row) => row.kind !== "commitment" || row.id !== id));
      setStatus("Marked done. The original message is unchanged.");
    } catch {
      setError("Could not confirm completion. Refresh and check the open promises.");
    } finally {
      setBusy("");
    }
  }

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
      setStatus("Forgot the selected item.");
      setControls(await api("/api/memory/controls"));
      setProfile(await api("/api/memory/profile"));
      if (kind === "event") setClaims((await api("/api/memory/claims")).claims);
      if (kind === "event") setItems((rows) => rows.filter((row) => row.id !== id));
      else setClaims((rows) => rows.filter((row) => !(row.id === id && row.kind === kind)));
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy("");
    }
  }

  const visible = people.filter((p) => {
    if (!search) return true;
    const note = p.latest_note ? JSON.stringify(p.latest_note.payload) : "";
    return `${p.display_name} ${note}`.toLowerCase().includes(search.toLowerCase());
  });

  return (
    <div>
      <PageHead
        eyebrow="Context graph"
        title="Memory & Context"
        sub="What Aether remembers, and the people it has resolved across platforms."
      />
      {!hasToken() ? (
        <Card><NoToken /></Card>
      ) : !loaded ? (
        <Card><Loading /></Card>
      ) : (
        <>
          <StatusLine overview={overview} />
          <MemoryChoices state={controls} onChange={change} busy={Boolean(busy)} />
          <p role="status" className="mb-3 text-[13px]">{status}</p>
          {error && (
            <Card className="mb-4 px-4 py-3">
              <p className="text-[13px] text-danger">{plainText(error)}</p>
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
                className="w-full max-w-xs"
                data-testid="memory-search"
              />
            </div>
            {items.length === 0 ? (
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
                    className="flex items-center justify-between gap-3 py-2.5"
                  >
                    <div className="min-w-0">
                      <p className="truncate text-[13px] text-ink">{describeMemoryItem(item)}</p>
                      <p className="text-[11.5px] text-ink-3">{fmtTime(item.at)}</p>
                    </div>
                    <ForgetControl
                      kind="event"
                      id={item.id}
                      busy={busy === `event:${item.id}`}
                      onForget={(id) => forget("event", id)}
                    />
                  </li>
                ))}
              </ul>
            )}
          </Card>

          <ProfileReview key={`${profile?.expected}:${profile?.version}`} profile={profile}
            claims={claims.filter((claim) => claim.kind === "fact")} busy={Boolean(busy)} onSave={saveProfile}
            onForget={(claim) => <ForgetControl kind="fact" id={claim.id} busy={busy === `fact:${claim.id}`} onForget={(id) => forget("fact", id)} />} />
          {otherClaims.length > 0 && (
            <Card className="mb-4 p-5">
              <h2 className="mb-3 text-[13px] font-medium text-ink">Claims and promises</h2>
              <ul className="divide-y divide-[var(--aether-hairline)]">
                {otherClaims.map((claim) => (
                  <li
                    key={`${claim.kind}:${claim.id}`}
                    data-testid={`memory-claim-${claim.kind}-${claim.id}`}
                    className="flex items-center justify-between gap-3 py-2.5"
                  >
                    <div className="min-w-0">
                      <p className="text-[11px] uppercase tracking-wide text-ink-3">
                        {describeClaimKind(claim.kind)}
                      </p>
                      <p className="whitespace-pre-wrap break-words text-[13px] text-ink">{plainText(claim.plain)}</p>
                      {claim.kind === "commitment" && claim.update && (
                        <div className="mt-2 text-[12px] text-ink-3">
                          <p>Private suggestion paused. In a later message you wrote:</p>
                          <blockquote className="my-1 whitespace-pre-wrap break-words text-ink">{plainText(claim.update.plain)}</blockquote>
                          <Button kind="neutral" disabled={Boolean(busy)} onClick={() => keepOpen(claim)}>Still open</Button>
                        </div>
                      )}
                      {claim.sources?.length > 0 && <details><summary>Original items behind this summary</summary>
                        {claim.sources.map(source => <p key={source.id}>{plainText(source.plain)}</p>)}
                      </details>}
                      {claim.kind === "evidence" && <p className="text-[12px] text-ink-3">Expires within a day. Forgetting removes all links to this copy, not the original.</p>}
                    </div>
                    {claim.kind === "commitment" && (
                      <Button
                        kind="neutral"
                        className="ml-auto shrink-0 px-2.5 py-1 text-[12px]"
                        disabled={Boolean(busy)}
                        onClick={() => complete(claim.id)}
                      >
                        Mark done
                      </Button>
                    )}
                    <ForgetControl
                      kind={claim.kind}
                      id={claim.id}
                      busy={busy === `${claim.kind}:${claim.id}`}
                      onForget={(id) => forget(claim.kind, id)}
                    />
                  </li>
                ))}
              </ul>
            </Card>
          )}

          <div className="mb-4 flex flex-wrap items-center gap-x-2 gap-y-1 text-[12px] text-ink-3">
            <span className="font-medium text-ink-2 tabular-nums">{people.length}</span> recognized
            people
            <span aria-hidden="true">·</span>
            <span className="font-medium text-ink-2 tabular-nums">{handleCount}</span> linked
            identities
            <span aria-hidden="true">·</span>
            <span>encrypted at rest</span>
          </div>
          {people.length === 0 ? (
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
