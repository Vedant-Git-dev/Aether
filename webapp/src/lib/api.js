// The one fetch helper: the token rides in a header — never the URL, where
// it would land in the server's access logs (and any proxy's). 204 maps to
// null, and FastAPI's `detail` field is extracted for error text.
const TOKEN_KEY = "aether_token";
const ETAGS = new Map();

export const token = () => localStorage.getItem(TOKEN_KEY) || "";
export const hasToken = () => Boolean(token());

export async function api(path, opts) {
  const { headers, binary, ...rest } = opts || {};
  const method = String(rest.method || "GET").toUpperCase();
  const known = method === "GET" ? ETAGS.get(path) : "";
  const res = await fetch(path, {
    ...rest,
    headers: {
      "x-aether-token": token(),
      ...(known ? { "if-none-match": known } : {}),
      ...headers,
    },
  });
  // 304 means the list is byte-for-byte the one we already hold — callers
  // keep their state and nothing crosses the wire
  if (res.status === 304) return null;
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail || detail; } catch { /* not json */ }
    throw new Error(detail || `request failed (${res.status})`);
  }
  const etag = res.headers.get("ETag");
  if (etag && method === "GET") ETAGS.set(path, etag);
  if (res.status === 204) return null;
  if (binary) return { blob: await res.blob(), review: res.headers.get("X-Output-Review") };
  return res.json();
}

// Stored media bytes — same token-header rule as api(): the token never
// lands in a media URL the browser (or a proxy) could log. The caller
// turns the blob into an object URL; what the blob's type says is the
// sniffed truth from the server, never the declared type the event carried.
export async function fetchMedia(path) {
  const res = await fetch(path, { headers: { "x-aether-token": token() } });
  if (!res.ok) throw new Error(`media request failed (${res.status})`);
  return res.blob();
}

export function whatsapp(path = "", method = "GET", body, secret) {
  return api("/api/whatsapp" + path, {
    method, cache: "no-store", keepalive: method === "DELETE",
    headers: {
      ...(secret && { "x-aether-attempt": secret }),
      ...(body && { "content-type": "application/json" }),
    },
    body: body && JSON.stringify(body),
  });
}
