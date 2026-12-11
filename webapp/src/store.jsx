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
  onInvalidate,
  markVerified,
  publishResumePage,
  restoreSessionToken,
} from "./lib/api.js";
import { probeVault, STATUS_INTERVAL_MS } from "./lib/vault.js";
import { inShell } from "./lib/panel-session.js";
import { setPeople as bridgePeople } from "./lib/describe.js";

const DataContext = createContext(null);
const FIRST_PAGE = {
  "#/activity": "/api/events?limit=100",
  "#/tasks": "/api/tasks",
  "#/alerts": "/api/alerts",
  "#/memory": "/api/memory/items",
  "#/traces": "/api/traces?limit=50",
};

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
  const [tracesStatus, setTracesStatus] = useState(false);
  const [tracesError, setTracesError] = useState("");
  const [peopleLabels, setPeopleLabels] = useState([]);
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
  const activeProbe = useRef(null);
  const pageActive = useRef(true);
  const nativeActive = useRef(true);
  const supportsResumeRead = useRef(inShell);

  const resetPrivate = useCallback(() => {
    setApprovals([]);
    setEvents([]);
    setEventsStatus({ loaded: false, error: "" });
    setAudit({ entries: [], chain: null });
    setAuditStatus({ loaded: false, error: "" });
    setTraces([]);
    setTracesStatus(false);
    setTracesError("");
    setPeopleLabels([]);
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
    activeProbe.current?.controller.abort();
    activeProbe.current = null;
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
    setAudit((previous) => ({ ...previous, chain: null }));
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
      setTracesStatus(true);
      setTracesError("");
    } catch (err) {
      if (err.message) setTracesError(err.message);
    }
  }, []);

  const refreshPage = useCallback(async (page) => {
    if (!isReady()) return;
    if (page === "activity") await refreshEvents();
    if (page === "audit") await refreshAudit();
    if (page === "traces") await refreshTraces();
  }, [refreshEvents, refreshAudit, refreshTraces]);

  const checkVault = useCallback(async function checkVault() {
    if (!pageActive.current || !nativeActive.current || document.hidden) return;
    const generation = currentGeneration();
    const route = location.hash;
    const firstPage = supportsResumeRead.current && !isReady() &&
      ["loading", "delayed", "offline"].includes(vaultRef.current.state)
      ? FIRST_PAGE[route] : undefined;
    const active = activeProbe.current;
    if (active?.generation === generation && active.firstPage === firstPage) return;
    cancelProbe();
    const controller = new AbortController();
    activeProbe.current = { controller, generation, firstPage };
    if (vaultRef.current.state === "loading") {
      updateVault({ ...vaultRef.current, loadingRoute: firstPage ? route : null });
    }
    const { token, page, pageResume, ...next } = await probeVault(controller.signal, firstPage);
    if (activeProbe.current?.controller !== controller) return;
    activeProbe.current = null;
    if (
      generation !== currentGeneration() ||
      !pageActive.current || !nativeActive.current || document.hidden
    ) return;
    if (firstPage && route !== location.hash) {
      checkVault();
      return;
    }

    const previous = vaultRef.current;
    if (next.state === "available" && token) restoreSessionToken(token);
    if (next.state === "available" && hasToken()) {
      if (previous.state !== "available" || previous.epoch !== next.epoch || previous.access !== next.access) {
        invalidate("epoch");
      }
      supportsResumeRead.current = pageResume;
      markVerified();
      if (page && route === location.hash) publishResumePage(page);
      updateVault(next);
    } else if (next.state !== "available") {
      const initialSignedOut = previous.state === "loading" && next.state === "signed_out" && !hasToken();
      if (previous.state !== next.state && !initialSignedOut) {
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
    const onRoute = () => {
      if (activeProbe.current?.firstPage) checkVault();
    };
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
    const onNativePause = () => {
      nativeActive.current = false;
      invalidate("background");
    };
    const onNativeResume = () => {
      if (nativeActive.current) return;
      nativeActive.current = true;
      checkVault();
    };
    const poll = setInterval(() => {
      if (!pageActive.current || !nativeActive.current || document.hidden) return;
      const state = vaultRef.current.state;
      if (!hasToken() && !["loading", "offline", "delayed", "locked"].includes(state)) return;
      if (state === "available" && !isReady()) invalidate("expired");
      if (!activeProbe.current) checkVault();
    }, STATUS_INTERVAL_MS);

    checkVault();
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("online", onOnline);
    window.addEventListener("hashchange", onRoute);
    window.addEventListener("offline", onOffline);
    window.addEventListener("pagehide", onPageHide);
    window.addEventListener("pageshow", onPageShow);
    window.addEventListener("aether-panel-pause", onNativePause);
    window.addEventListener("aether-panel-resume", onNativeResume);
    return () => {
      stop();
      cancelProbe();
      clearInterval(poll);
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("online", onOnline);
      window.removeEventListener("hashchange", onRoute);
      window.removeEventListener("offline", onOffline);
      window.removeEventListener("pagehide", onPageHide);
      window.removeEventListener("pageshow", onPageShow);
      window.removeEventListener("aether-panel-pause", onNativePause);
      window.removeEventListener("aether-panel-resume", onNativeResume);
    };
  }, [cancelProbe, checkVault, resetPrivate, updateVault]);

  useEffect(() => () => {
    decideTimers.current.forEach(clearTimeout);
    decideTimers.current.clear();
  }, []);

  const updatePeople = useCallback((list) => {
    setPeopleLabels(list);
    bridgePeople(list);
    peopleLoaded.current = true;
  }, []);

  const ensurePeople = useCallback(async () => {
    if (peopleLoaded.current || !hasToken() || !isReady()) return;
    try {
      const data = await api("/api/memory?labels=true");
      updatePeople(data.people);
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

  const value = {
    approvals, events, eventsStatus, audit, auditStatus, traces, tracesError, tracesStatus, peopleLabels,
    approvalUi, tracesOpen, traceDetails, vault,
    refreshApprovals, refreshPage, updatePeople, ensurePeople, decide, toggleTrace,
    retryVault: checkVault,
  };

  return <DataContext.Provider value={value}>{children}</DataContext.Provider>;
}
