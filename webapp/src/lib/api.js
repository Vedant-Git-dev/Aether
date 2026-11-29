// The one private fetch boundary. A panel session, when present, rides in an
// Authorization header and lives only in memory; the legacy header remains
// until the pairing flow supplies that session. Every response is no-store,
// every request is tied to a generation, and invalidation aborts what is in
// flight, drops ETags, revokes object URLs and tells mounted views to forget.
// A 401 is ambiguous until the protocol reports a lock on a channel that
// survives revocation, so it gets neutral session-ended copy; only a 423 that
// carries the locked code is treated as an owner lock.
export const LEGACY_TOKEN_KEY = "aether_token";
const ETAGS = new Map();
const ABORTERS = new Set();
const OBJECT_URLS = new Set();
const LISTENERS = new Set();
const SESSION_DEADLINE_MS = 45_000;

let sessionToken = "";
let generation = 0;
let verifiedUntil = 0;
let expiryTimer;

const FAILURE_TEXT = {
  category_unavailable: "This page is not available for this connection.",
  unpaired: "This server is not paired with your phone yet.",
  unavailable: "The vault is not reachable right now.",
  transient: "The vault is not reachable right now.",
  rate_limited: "Too many requests. Try again in a moment.",
};

export class StaleResponse extends Error {
  constructor() {
    super("");
    this.name = "StaleResponse";
  }
}

function legacyToken() {
  try {
    return localStorage.getItem(LEGACY_TOKEN_KEY) || "";
  } catch {
    return "";
  }
}
export const hasToken = () => Boolean(sessionToken || legacyToken());

export function clearPanelSession() {
  try {
    localStorage.removeItem(LEGACY_TOKEN_KEY);
  } catch {
    /* local storage is unavailable */
  }
  invalidate("unauthorized");
}

export function setSessionToken(value) {
  const next = value || "";
  if (next === sessionToken) return;
  sessionToken = next;
  invalidate(next ? "session" : "unauthorized");
}

export function authHeaders(extra) {
  const legacy = sessionToken ? "" : legacyToken();
  const auth = sessionToken
    ? { authorization: `Bearer ${sessionToken}` }
    : legacy ? { "x-aether-token": legacy } : {};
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

export function invalidate(reason = "invalidated") {
  if (reason === "unauthorized") sessionToken = "";
  generation += 1;
  clearTimeout(expiryTimer);
  verifiedUntil = 0;
  ETAGS.clear();
  for (const controller of ABORTERS) controller.abort();
  ABORTERS.clear();
  releaseObjectUrls();
  emit(reason);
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

async function failure(res, startedAt) {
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
  const detail = FAILURE_TEXT[code] || (payload && payload.detail) || res.statusText;
  throw new Error(detail || `request failed (${res.status})`);
}

async function request(path, opts, { blob = false } = {}) {
  const { headers, ...rest } = opts || {};
  const method = String(rest.method || "GET").toUpperCase();
  if (!isReady() || !hasToken()) throw new StaleResponse();
  const startedAt = generation;
  const controller = new AbortController();
  ABORTERS.add(controller);
  try {
    const known = method === "GET" ? ETAGS.get(path) : "";
    const res = await fetch(path, {
      ...rest,
      cache: "no-store",
      credentials: "omit",
      signal: controller.signal,
      headers: authHeaders({
        ...(known ? { "if-none-match": known } : {}),
        ...headers,
      }),
    });
    if (startedAt !== generation) throw new StaleResponse();
    if (res.status === 401) {
      invalidate("unauthorized");
      throw new StaleResponse();
    }
    if (res.status === 304) return null;
    if (!res.ok) await failure(res, startedAt);
    let body = null;
    if (res.status !== 204) body = blob ? await res.blob() : await res.json();
    if (startedAt !== generation || !isReady()) throw new StaleResponse();
    const etag = res.headers.get("ETag");
    if (etag && method === "GET") ETAGS.set(path, etag);
    return body;
  } catch (err) {
    if (err instanceof StaleResponse) throw err;
    if (startedAt !== generation || err.name === "AbortError") throw new StaleResponse();
    throw err;
  } finally {
    ABORTERS.delete(controller);
  }
}

export async function api(path, opts) {
  return request(path, opts);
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
