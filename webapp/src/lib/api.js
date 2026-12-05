// The one private fetch boundary. The active bearer stays in memory here.
// Every response is no-store, every
// request is tied to a generation, and invalidation aborts what is in flight,
// drops the in-memory page cache, revokes object URLs and tells views to forget.
// A 401 is ambiguous until the protocol reports a lock on a channel that
// survives revocation, so it gets neutral session-ended copy; only a 423 that
// carries the locked code is treated as an owner lock.
import { forgetSession, sessionCredentials } from "./panel-session.js";

const PAGE_CACHE = new Map();
const PAGE_READS = new Set();
const MAX_CACHED_READS = 32;
const PAGE_CACHE_PROBE = '"aether-page-cache-v1"';
const ABORTERS = new Set();
const OBJECT_URLS = new Set();
const LISTENERS = new Set();
const SESSION_DEADLINE_MS = 45_000;
const PAGE_READ_TIMEOUT_MS = 20_000;

let sessionToken = "";
let generation = 0;
let verifiedUntil = 0;
let expiryTimer;

const FAILURE_TEXT = {
  category_unavailable: "This page is not available for this connection.",
  unpaired: "This server is not paired with your phone yet.",
  unavailable: "The vault is not reachable right now.",
  transient: "The vault is not reachable right now.",
  expired_request: "Your phone took too long to respond. Open Phone vault and try again.",
  rate_limited: "Too many requests. Try again in a moment.",
  // the phone is the one that decides a credential save, so its refusal has
  // to say what to do next rather than reading as a flat "not allowed"
  denied: "The phone declined it. Approve the save on your phone, then try again.",
  bad_field: "That value was not accepted — check it and try again.",
};

export class StaleResponse extends Error {
  constructor() {
    super("");
    this.name = "StaleResponse";
  }
}

class RetryableRead extends Error {}

function waitForRetry(signal, delay) {
  if (signal.aborted) return Promise.resolve();
  return new Promise((resolve) => {
    const finish = () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", finish);
      resolve();
    };
    const timer = setTimeout(finish, delay);
    signal.addEventListener("abort", finish, { once: true });
  });
}

// The packaged shell serves the panel from a local origin and pins the API
// origin; in a browser the panel is same-origin and this stays empty.
const API_BASE = (typeof window !== "undefined" && window.__AETHER_ORIGIN__) || "";

export function apiUrl(path) {
  return `${API_BASE}${path}`;
}

export const hasToken = () => Boolean(sessionToken);

export function clearPanelSession() {
  invalidate("unauthorized");
}

// Explicit sign-out ends the session on the server too; the local clear runs
// even when the request cannot (offline, already expired).
export async function signOut() {
  const token = sessionToken;
  invalidate("unauthorized", true);
  if (token) {
    try {
      await fetch(apiUrl("/api/v1/vault/sign-out"), {
        method: "POST",
        cache: "no-store",
        credentials: sessionCredentials,
        headers: { authorization: `Bearer ${token}` },
        signal: AbortSignal.timeout(5000),
      });
    } catch {
      /* the local clear is what the owner asked for */
    }
  }
}

export function restoreSessionToken(token) {
  sessionToken = token;
}

export function setSessionToken(value) {
  const next = value || "";
  if (next === sessionToken) return;
  sessionToken = next;
  invalidate(next ? "session" : "unauthorized");
}

export function authHeaders(extra) {
  const auth = sessionToken ? { authorization: `Bearer ${sessionToken}` } : {};
  return { ...auth, ...extra };
}

export function markVerified() {
  verifiedUntil = Date.now() + SESSION_DEADLINE_MS;
  clearTimeout(expiryTimer);
  expiryTimer = setTimeout(() => invalidate("expired"), SESSION_DEADLINE_MS);
}

export function isReady() {
  return Date.now() < verifiedUntil;
}

export function currentGeneration() {
  return generation;
}

export function onInvalidate(listener) {
  LISTENERS.add(listener);
  return () => LISTENERS.delete(listener);
}

function emit(reason) {
  for (const listener of LISTENERS) {
    try {
      listener(reason);
    } catch {
      /* a listener cannot break the others */
    }
  }
}

export function invalidate(reason = "invalidated", explicitSignOut = false) {
  if (reason === "unauthorized") {
    forgetSession(explicitSignOut || hasToken());
    sessionToken = "";
  }
  generation += 1;
  clearTimeout(expiryTimer);
  verifiedUntil = 0;
  PAGE_CACHE.clear();
  for (const controller of ABORTERS) controller.abort();
  ABORTERS.clear();
  releaseObjectUrls();
  emit(reason);
}

export function abortPageReads() {
  for (const controller of PAGE_READS) controller.abort();
  PAGE_READS.clear();
}

export function trackObjectUrl(url) {
  OBJECT_URLS.add(url);
  return url;
}

export function untrackObjectUrl(url) {
  if (OBJECT_URLS.delete(url)) URL.revokeObjectURL(url);
}

export function releaseObjectUrls() {
  for (const url of OBJECT_URLS) URL.revokeObjectURL(url);
  OBJECT_URLS.clear();
}

async function failure(res, startedAt, pageRead) {
  let payload = null;
  try {
    payload = await res.json();
  } catch {
    /* not json */
  }
  if (startedAt !== generation) throw new StaleResponse();
  const code = payload && typeof payload.code === "string" ? payload.code : "";
  if (res.status === 423 && code === "locked") {
    invalidate("locked");
    throw new Error("The vault is locked. Unlock it on your phone.");
  }
  if (res.status === 409 && code === "stale_generation") {
    invalidate("stale");
    throw new StaleResponse();
  }
  if (pageRead && (
    (res.status === 410 && code === "expired_request") ||
    [502, 503, 504].includes(res.status)
  )) throw new RetryableRead();
  const detail = FAILURE_TEXT[code] || (payload && payload.detail) || res.statusText;
  throw new Error(detail || `request failed (${res.status})`);
}

async function request(path, opts, { blob = false } = {}) {
  const { headers, ...rest } = opts || {};
  const method = String(rest.method || "GET").toUpperCase();
  const pageRead = method === "GET" && !blob;
  if (!isReady() || !hasToken()) throw new StaleResponse();
  const startedAt = generation;
  const controller = new AbortController();
  ABORTERS.add(controller);
  if (pageRead) PAGE_READS.add(controller);
  try {
    let delay = 500;
    while (!controller.signal.aborted && startedAt === generation && isReady()) {
      const deadline = pageRead ? AbortSignal.timeout(PAGE_READ_TIMEOUT_MS) : null;
      const signal = deadline ? AbortSignal.any([controller.signal, deadline]) : controller.signal;
      try {
        const known = pageRead ? PAGE_CACHE.get(path) : null;
        const res = await fetch(apiUrl(path), {
          ...rest,
          cache: "no-store",
          credentials: "omit",
          signal,
          headers: authHeaders({
            ...(pageRead ? { "if-none-match": known?.etag ?? PAGE_CACHE_PROBE } : {}),
            ...headers,
          }),
        });
        if (controller.signal.aborted || startedAt !== generation) throw new StaleResponse();
        if (res.status === 401) {
          invalidate("unauthorized");
          throw new StaleResponse();
        }
        if (res.status === 304) {
          if (!isReady()) throw new StaleResponse();
          return known ? structuredClone(known.body) : null;
        }
        if (!res.ok) await failure(res, startedAt, pageRead);
        let body = null;
        if (res.status !== 204) body = blob ? await res.blob() : await res.json();
        if (controller.signal.aborted || startedAt !== generation || !isReady()) throw new StaleResponse();
        const etag = res.headers.get("ETag");
        if (pageRead) {
          PAGE_CACHE.delete(path);
          if (etag && body !== null) {
            PAGE_CACHE.set(path, { etag, body: structuredClone(body) });
            if (PAGE_CACHE.size > MAX_CACHED_READS) PAGE_CACHE.delete(PAGE_CACHE.keys().next().value);
          }
        }
        return body;
      } catch (err) {
        if (controller.signal.aborted || startedAt !== generation || err instanceof StaleResponse) {
          throw new StaleResponse();
        }
        if (!pageRead || !(deadline.aborted || err instanceof RetryableRead || err instanceof TypeError)) {
          if (err.name === "AbortError") throw new StaleResponse();
          throw err;
        }
      }
      await waitForRetry(controller.signal, delay);
      delay = Math.min(delay * 2, 5_000);
    }
    throw new StaleResponse();
  } finally {
    ABORTERS.delete(controller);
    PAGE_READS.delete(controller);
  }
}

export async function api(path, opts) {
  return request(path, opts);
}

// A one-use ticket for one chat socket: the server binds it to this panel
// session, origin and epoch and refuses it on any other connection.
export async function wsTicket() {
  return request("/api/v1/vault/ws-ticket", { method: "POST" });
}

// Stored media bytes — same auth and lifetime rule as api(). The caller turns
// the blob into a tracked object URL; what the blob's type says is the
// sniffed truth from the server, never the declared type the event carried.
export async function fetchMedia(path) {
  return request(path, { method: "GET" }, { blob: true });
}

export async function fetchBlob(path, opts) {
  return request(path, opts, { blob: true });
}
