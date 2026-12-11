// The panel's vault connection state. The wire only says locked or available;
// loading, offline, delayed, unpaired and signed-out are local readings of the
// same authenticated status request. A lock needs the owner's phone; offline
// and delayed resume on their own.
import { apiUrl, authHeaders, hasToken, readResumePage } from "./api.js";
import { browserMayResume, inShell, readNativeSession } from "./panel-session.js";

export const STATUS_INTERVAL_MS = 10_000;

export async function probeVault(signal, firstPage) {
  let bounded = AbortSignal.any([signal, AbortSignal.timeout(5_000)]);
  let token = "";
  let res;
  try {
    if (!hasToken()) {
      if (inShell) {
        token = await readNativeSession();
      } else if (browserMayResume()) {
        const resumed = await fetch(apiUrl("/api/v1/vault/status"), {
          method: "POST",
          cache: "no-store",
          credentials: "same-origin",
          signal: bounded,
        });
        if (resumed.ok && resumed.status !== 204) {
          const body = await resumed.json().catch(() => null);
          if (body?.state === "available" && Number.isInteger(body.epoch) && typeof body.token === "string" && body.token) {
            return { state: body.state, epoch: body.epoch, access: resumed.headers.get("x-aether-vault-access"), token: body.token, pageResume: resumed.headers.get("x-aether-page-resume") === "1" };
          }
          return { state: "delayed", epoch: null };
        }
        if (resumed.status === 423) return { state: "locked", epoch: null };
        if (resumed.status >= 500) return { state: "delayed", epoch: null };
      }
    }
    if (firstPage && (token || hasToken()) && !signal.aborted) {
      const result = await readResumePage(firstPage, signal, token);
      if (result) return result;
    }
    // Status covers older servers and distinguishes a lock from an ended session.
    bounded = AbortSignal.any([signal, AbortSignal.timeout(5_000)]);
    res = await fetch(apiUrl("/api/v1/vault/status"), {
      headers: token ? { authorization: `Bearer ${token}` } : authHeaders(),
      cache: "no-store",
      credentials: "omit",
      signal: bounded,
    });
  } catch {
    return { state: bounded.aborted ? "delayed" : "offline", epoch: null };
  }
  if (res.status === 401) return { state: "signed_out", epoch: null };
  if (res.status >= 500) return { state: "delayed", epoch: null };
  if (!res.ok && res.status !== 423) return { state: "offline", epoch: null };
  let body;
  try {
    body = await res.json();
  } catch {
    return { state: "delayed", epoch: null };
  }
  if (res.status === 423) {
    return { state: body?.code === "locked" ? "locked" : "delayed", epoch: null };
  }
  if (body && body.pairing_required === true) return { state: "unpaired", epoch: null };
  if (body?.pairing_required === false && !hasToken() && !token) {
    return { state: "signed_out", epoch: null };
  }
  if (
    body &&
    (body.state === "available" || body.state === "locked") &&
    Number.isInteger(body.epoch)
  ) {
    return { state: body.state, epoch: body.epoch, access: res.headers.get("x-aether-vault-access"), token, pageResume: res.headers.get("x-aether-page-resume") === "1" };
  }
  return { state: "delayed", epoch: null };
}
