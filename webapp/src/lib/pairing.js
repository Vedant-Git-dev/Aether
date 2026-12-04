// Phone-approved panel sign-in. The browser holds a random session secret in
// memory only and sends its SHA-256 hash to the server, which shows the phone
// an opaque intent code. The owner approves that exact intent on the phone;
// the browser then exchanges the id and secret once for a panel bearer.
// The approved session can be restored on reload or app restart. Every
// attempt carries its own identity so a canceled or superseded attempt can
// never install a bearer.
import { apiUrl, setSessionToken } from "./api.js";
import { persistence, rememberSession, sessionCredentials } from "./panel-session.js";

let pending = null; // { id, intent, secret, expires, controller }
let attempts = 0;

function b64u(bytes) {
  let text = "";
  for (const byte of bytes) text += String.fromCharCode(byte);
  return btoa(text).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

// The wire intent is the leading 16 bytes of the displayed 32-byte code.
function intentFromCode(code) {
  const text = code.replace(/-/g, "+").replace(/_/g, "/");
  const bytes = atob(text + "=".repeat((4 - (text.length % 4)) % 4));
  let prefix = "";
  for (let index = 0; index < 16; index += 1) prefix += bytes[index];
  return btoa(prefix).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

const WAIT_TEXT = {
  locked: "Unlock the vault on your phone, then start the sign-in again.",
  unpaired: "This server is not paired with your phone yet.",
  unavailable: "The vault is not reachable right now.",
  rate_limited: "Too many sign-in attempts. Wait a moment, then try again.",
};

function describe(code) {
  return WAIT_TEXT[code] || "The phone could not be asked to approve this sign-in.";
}

export class SignInCancelled extends Error {
  constructor() {
    super("cancelled");
    this.name = "SignInCancelled";
  }
}

export async function startSignIn() {
  const id = ++attempts;
  const raw = crypto.getRandomValues(new Uint8Array(32));
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", raw));
  const controller = new AbortController();
  let res;
  try {
    res = await fetch(apiUrl("/api/v1/vault/panel-intent"), {
      method: "POST",
      cache: "no-store",
      credentials: "omit",
      signal: controller.signal,
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ challenge_hash: b64u(digest) }),
    });
  } catch (err) {
    if (id !== attempts || err.name === "AbortError") throw new SignInCancelled();
    throw new Error(describe(""));
  }
  const body = await res.json().catch(() => null);
  if (id !== attempts) throw new SignInCancelled();
  if (!res.ok) throw new Error(describe(body && body.code));
  pending = {
    id,
    intent: intentFromCode(body.intent),
    secret: b64u(raw),
    expires: body.expires,
    controller,
  };
  return { id, intent: body.intent, expires: body.expires };
}

// One exchange attempt. Returns the bearer once approved, or null while the
// phone has not consented yet. The server answers both an unapproved and a
// spent intent the same way, so a wrong secret never becomes an oracle. A
// response that lands after a cancel or a newer attempt is discarded.
export async function exchangeSignIn(id) {
  if (!pending || pending.id !== id) return null;
  const attempt = pending;
  const query = persistence ? `?persist=${persistence}` : "";
  let res;
  try {
    res = await fetch(apiUrl(`/api/v1/vault/panel-token${query}`), {
      method: "POST",
      cache: "no-store",
      credentials: sessionCredentials,
      signal: attempt.controller.signal,
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ intent: attempt.intent, secret: attempt.secret }),
    });
  } catch (err) {
    if (err.name === "AbortError" || !pending || pending.id !== id) return null;
    throw err;
  }
  const body = await res.json().catch(() => null);
  if (!pending || pending.id !== id) return null;
  if (res.status === 401) return null;
  if (!res.ok) throw new Error(describe(body && body.code));
  pending = null;
  rememberSession(body.token, body.persistent === true);
  setSessionToken(body.token);
  return body.token;
}

export function cancelSignIn() {
  attempts += 1;
  if (pending) pending.controller.abort();
  pending = null;
}

export const hasPendingSignIn = () => Boolean(pending);
