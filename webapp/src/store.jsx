import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { api, hasToken } from "./lib/api.js";
import { setPeople as bridgePeople } from "./lib/describe.js";

const DataContext = createContext(null);

export function useData() {
  return useContext(DataContext);
}

export function DataProvider({ children }) {
  const [approvals, setApprovals] = useState([]);
  const [events, setEvents] = useState([]);
  const [audit, setAudit] = useState({ entries: [], chain: null });
  const [traces, setTraces] = useState([]);
  const [policy, setPolicy] = useState(null);
  const [people, setPeople] = useState([]);
  const [approvalUi, setApprovalUi] = useState({});
  const [tracesOpen, setTracesOpen] = useState(() => new Set());
  const [traceDetails, setTraceDetails] = useState({});

  const peopleLoaded = useRef(false);
  const decideTimers = useRef(new Set());
  const traceDetailsRef = useRef({});

  const [loading, setLoading] = useState({});
  const [errors, setErrors] = useState({});
  const pending = useRef(new Map());

  // Only the open list revalidates. Keep its previous rows on a 304 or network error.
  const load = useCallback(async (route, path, apply) => {
    if (!hasToken()) return;
    const request = Symbol();
    pending.current.set(route, request);
    setLoading(old => ({ ...old, [route]: true }));
    setErrors(old => ({ ...old, [route]: "" }));
    try {
      const data = await api(path);
      if (pending.current.get(route) === request && data) apply(data);
    } catch {
      if (pending.current.get(route) === request) {
        setErrors(old => ({ ...old, [route]: "Couldn’t refresh this list. Check your connection and API token." }));
      }
    } finally {
      if (pending.current.get(route) === request) setLoading(old => ({ ...old, [route]: false }));
    }
  }, []);

  const refreshApprovals = useCallback(() =>
    load("tasks", "/api/approvals", data => setApprovals(data.pending)), [load]);
  const refreshEvents = useCallback(() =>
    load("activity", "/api/events?limit=100", data => setEvents(data.events)), [load]);
  const refreshAudit = useCallback(() =>
    load("audit", "/api/audit?limit=100", setAudit), [load]);
  const refreshTraces = useCallback(() =>
    load("traces", "/api/traces?limit=50", data => setTraces(data.traces)), [load]);

  useEffect(() => () => {
    decideTimers.current.forEach(clearTimeout);
    decideTimers.current.clear();
  }, []);

  const updatePeople = useCallback((list) => {
    peopleLoaded.current = true;
    setPeople(list || []);
    bridgePeople(list || []);
  }, []);

  const ensurePeople = useCallback(async () => {
    if (peopleLoaded.current || !hasToken()) return;
    try {
      const data = await api("/api/memory");
      updatePeople(data.people);
    } catch { /* names fall back to handles */ }
  }, [updatePeople]);

  const decide = useCallback(async (id, decision, reference) => {
    setApprovalUi((ui) => ({ ...ui, [id]: { pending: true } }));
    try {
      const res = await api(`/api/approvals/${id}/decide`, {
        method: "POST", headers: { "content-type": "application/json" },
        body: JSON.stringify({ decision, reference }),
      });
      setApprovalUi((ui) => ({
        ...ui,
        [id]: {
          pending: false,
          result: res.ok
            ? { ok: true, msg: decision === "approve" ? "Approved — Aether will proceed." : "Denied — Aether will not run this." }
            : { ok: false, msg: res.reason === "already decided or expired" ? "This request was already handled or has expired." : (res.reason || "Your decision wasn't applied.") },
        },
      }));
    } catch (err) {
      setApprovalUi((ui) => ({ ...ui, [id]: { pending: false, result: { ok: false, msg: err.message } } }));
    }
    // give the user a beat to actually see the confirmation before the next
    // refetch removes the card (an immediate refetch made it disappear before
    // a single frame ever painted it — the e2e approve test depends on this)
    const t = setTimeout(() => refreshApprovals(), 1200);
    decideTimers.current.add(t);
    setTimeout(() => decideTimers.current.delete(t), 2000);
  }, [refreshApprovals]);

  // open/close a trace; the payload-bearing detail lazy-fetches once and then
  // stays cached — open state and details both survive page switches
  const toggleTrace = useCallback(async (id) => {
    setTracesOpen((open) => {
      const next = new Set(open);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
    if (traceDetailsRef.current[id] || !hasToken()) return;
    let detail;
    try {
      detail = await api(`/api/traces/${id}`);
    } catch (err) {
      detail = { id, kind: "error", label: "", at: "", payload: { error: err.message } };
    }
    traceDetailsRef.current[id] = detail;
    setTraceDetails((details) => ({ ...details, [id]: detail }));
  }, []);

  const ensurePolicy = useCallback(async () => {
    if (policy && policy.rules) return policy;
    const data = await api("/api/policy");
    setPolicy(data);
    return data;
  }, [policy]);

  const value = {
    approvals, events, audit, traces, loading, errors, policy, people,
    approvalUi, tracesOpen, traceDetails,
    refreshApprovals, refreshEvents, refreshAudit, refreshTraces, updatePeople, ensurePeople, decide, toggleTrace, ensurePolicy,
  };

  return <DataContext.Provider value={value}>{children}</DataContext.Provider>;
}
