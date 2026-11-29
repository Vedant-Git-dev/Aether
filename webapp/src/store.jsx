// One context provider owns all server state and the vault connection state.
// Private data lives only while the server says the vault is available; lock,
// logout, backgrounding, session expiry and epoch changes clear every cached
// list, abort in-flight reads and drop the browser's copies.
import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import {
  api,
  currentGeneration,
  hasToken,
  invalidate,
  isReady,
  LEGACY_TOKEN_KEY,
  onInvalidate,
  markVerified,
} from "./lib/api.js";
import { probeVault, STATUS_INTERVAL_MS } from "./lib/vault.js";
import { setPeople as bridgePeople } from "./lib/describe.js";

const DataContext = createContext(null);

export function useData() {
  return useContext(DataContext);
}

export function DataProvider({ children }) {
  const [approvals, setApprovals] = useState([]);
  const [events, setEvents] = useState([]);
  const [eventsStatus, setEventsStatus] = useState({ loaded: false, error: "" });
  const [audit, setAudit] = useState({ entries: [], chain: null });
  const [auditStatus, setAuditStatus] = useState({ loaded: false, error: "" });
  const [traces, setTraces] = useState([]);
  const [tracesError, setTracesError] = useState("");
  const [policy, setPolicy] = useState(null);
  const [people, setPeople] = useState([]);
  const [approvalUi, setApprovalUi] = useState({});
  const [tracesOpen, setTracesOpen] = useState(() => new Set());
  const [traceDetails, setTraceDetails] = useState({});
  const [vault, setVault] = useState(() => ({
    state: "loading",
    epoch: null,
  }));

  const peopleLoaded = useRef(false);
  const decideTimers = useRef(new Set());
  const traceDetailsRef = useRef({});
  const vaultRef = useRef(vault);
  const probeAbort = useRef(null);
  const pageActive = useRef(true);

  const resetPrivate = useCallback(() => {
    setApprovals([]);
    setEvents([]);
    setEventsStatus({ loaded: false, error: "" });
    setAudit({ entries: [], chain: null });
    setAuditStatus({ loaded: false, error: "" });
    setTraces([]);
    setTracesError("");
    setPolicy(null);
    setPeople([]);
    bridgePeople([]);
    setApprovalUi({});
    setTracesOpen(new Set());
    setTraceDetails({});
    traceDetailsRef.current = {};
    peopleLoaded.current = false;
    decideTimers.current.forEach(clearTimeout);
    decideTimers.current.clear();
  }, []);

  const updateVault = useCallback((next) => {
    vaultRef.current = next;
    setVault(next);
  }, []);

  const cancelProbe = useCallback(() => {
    probeAbort.current?.abort();
    probeAbort.current = null;
  }, []);

  const refreshApprovals = useCallback(async () => {
    if (!hasToken() || !isReady()) return;
    try {
      const data = await api("/api/approvals");
      if (data) setApprovals(data.pending);
    } catch { /* a transient hiccup keeps the last known list */ }
  }, []);

  const refreshEvents = useCallback(async () => {
    if (!hasToken() || !isReady()) return;
    try {
      const data = await api("/api/events?limit=100");
      if (data) setEvents(data.events);
      setEventsStatus({ loaded: true, error: "" });
    } catch (error) {
      if (error.message) setEventsStatus({ loaded: true, error: error.message });
    }
  }, []);

  const refreshAudit = useCallback(async () => {
    if (!hasToken() || !isReady()) return;
    try {
      const data = await api("/api/audit?limit=100");
      if (data) setAudit(data);
      setAuditStatus({ loaded: true, error: "" });
    } catch (error) {
      if (error.message) setAuditStatus({ loaded: true, error: error.message });
    }
  }, []);

  const refreshTraces = useCallback(async () => {
    if (!hasToken() || !isReady()) return;
    try {
      const data = await api("/api/traces?limit=50");
      if (data) setTraces(data.traces);
      setTracesError("");
    } catch (err) {
      if (err.message) setTracesError(err.message);
    }
  }, []);

  const refreshAll = useCallback(async () => {
    if (!isReady()) return;
    await Promise.all([refreshApprovals(), refreshEvents(), refreshAudit(), refreshTraces()]);
  }, [refreshApprovals, refreshEvents, refreshAudit, refreshTraces]);

  const checkVault = useCallback(async () => {
    if (!pageActive.current || document.hidden) return;
    cancelProbe();
    const controller = new AbortController();
    const generation = currentGeneration();
    probeAbort.current = controller;
    const next = await probeVault(controller.signal);
    if (
      controller.signal.aborted || generation !== currentGeneration() ||
      !pageActive.current || document.hidden
    ) return;
    probeAbort.current = null;

    const previous = vaultRef.current;
    if (next.state === "available" && hasToken()) {
      if (previous.state !== "available" || previous.epoch !== next.epoch) {
        invalidate("epoch");
      }
      markVerified();
      updateVault(next);
    } else if (next.state !== "available") {
      if (previous.state !== next.state) {
        invalidate(next.state === "signed_out" ? "unauthorized" : next.state);
      }
      updateVault(next);
    } else {
      invalidate("unauthorized");
    }
  }, [cancelProbe, updateVault]);

  useEffect(() => {
    const stop = onInvalidate((reason) => {
      cancelProbe();
      resetPrivate();
      const epoch = vaultRef.current.epoch;
      if (reason === "unauthorized") updateVault({ state: "signed_out", epoch: null });
      if (reason === "locked") updateVault({ state: "locked", epoch });
      if (reason === "offline") updateVault({ state: "offline", epoch });
      if (["background", "expired", "stale", "session"].includes(reason)) {
        updateVault({ state: "loading", epoch });
      }
      if (["expired", "stale", "session"].includes(reason)) checkVault();
    });
    const onVisibility = () => document.hidden ? invalidate("background") : checkVault();
    const onOnline = () => checkVault();
    const onOffline = () => invalidate("offline");
    const onPageHide = () => {
      pageActive.current = false;
      invalidate("background");
    };
    const onPageShow = () => {
      if (pageActive.current) return;
      pageActive.current = true;
      checkVault();
    };
    const onStorage = (event) => {
      if (event.key === LEGACY_TOKEN_KEY || event.key === null) {
        invalidate(hasToken() ? "session" : "unauthorized");
      }
    };
    const poll = setInterval(() => {
      if (!pageActive.current || document.hidden) return;
      const state = vaultRef.current.state;
      if (!hasToken() && !["loading", "offline", "delayed"].includes(state)) return;
      if (state === "available" && !isReady()) invalidate("expired");
      if (!probeAbort.current) checkVault();
    }, STATUS_INTERVAL_MS);

    checkVault();
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("online", onOnline);
    window.addEventListener("offline", onOffline);
    window.addEventListener("pagehide", onPageHide);
    window.addEventListener("pageshow", onPageShow);
    window.addEventListener("storage", onStorage);
    return () => {
      stop();
      cancelProbe();
      clearInterval(poll);
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("online", onOnline);
      window.removeEventListener("offline", onOffline);
      window.removeEventListener("pagehide", onPageHide);
      window.removeEventListener("pageshow", onPageShow);
      window.removeEventListener("storage", onStorage);
    };
  }, [cancelProbe, checkVault, resetPrivate, updateVault]);

  useEffect(() => {
    if (vault.state === "available") refreshAll();
  }, [vault.state, vault.epoch, refreshAll]);

  useEffect(() => () => {
    decideTimers.current.forEach(clearTimeout);
    decideTimers.current.clear();
  }, []);

  const updatePeople = useCallback((list) => {
    setPeople(list || []);
    bridgePeople(list || []);
  }, []);

  const ensurePeople = useCallback(async () => {
    if (peopleLoaded.current || !hasToken() || !isReady()) return;
    try {
      const data = await api("/api/memory");
      updatePeople(data.people);
      peopleLoaded.current = true;
    } catch { /* names fall back to handles */ }
  }, [updatePeople]);

  const decide = useCallback(async (id, decision) => {
    if (!isReady()) {
      setApprovalUi((ui) => ({
        ...ui,
        [id]: { pending: false, result: { ok: false, msg: "The connection needs to be checked again." } },
      }));
      return;
    }
    const generation = currentGeneration();
    setApprovalUi((ui) => ({ ...ui, [id]: { pending: true } }));
    try {
      const res = await api(`/api/approvals/${id}/decide`, {
        method: "POST", headers: { "content-type": "application/json" },
        body: JSON.stringify({ decision }),
      });
      if (generation !== currentGeneration()) return;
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
      if (generation !== currentGeneration()) return;
      setApprovalUi((ui) => ({
        ...ui,
        [id]: { pending: false, result: { ok: false, msg: err.message } },
      }));
    }
    const t = setTimeout(() => refreshApprovals(), 1200);
    decideTimers.current.add(t);
    setTimeout(() => decideTimers.current.delete(t), 2000);
  }, [refreshApprovals]);

  const toggleTrace = useCallback(async (id) => {
    setTracesOpen((open) => {
      const next = new Set(open);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
    if (traceDetailsRef.current[id] || !hasToken() || !isReady()) return;
    const generation = currentGeneration();
    let detail;
    try {
      detail = await api(`/api/traces/${id}`);
    } catch (err) {
      detail = { id, kind: "error", label: "", at: "", payload: { error: err.message } };
    }
    if (generation !== currentGeneration()) return;
    traceDetailsRef.current[id] = detail;
    setTraceDetails((details) => ({ ...details, [id]: detail }));
  }, []);

  const ensurePolicy = useCallback(async () => {
    if (!hasToken() || !isReady()) return null;
    if (policy && policy.rules) return policy;
    const data = await api("/api/policy");
    setPolicy(data);
    return data;
  }, [policy]);

  const value = {
    approvals, events, eventsStatus, audit, auditStatus, traces, tracesError, policy, people,
    approvalUi, tracesOpen, traceDetails, vault,
    refreshApprovals, refreshAll, updatePeople, ensurePeople, decide, toggleTrace, ensurePolicy,
    retryVault: checkVault,
  };

  return <DataContext.Provider value={value}>{children}</DataContext.Provider>;
}
