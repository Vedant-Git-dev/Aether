// The panel's vault connection state. The wire only says locked or available;
// loading, offline, delayed, unpaired and signed-out are local readings of the
// same authenticated status request. A lock needs the owner's phone; offline
// and delayed resume on their own.
import { apiUrl, authHeaders, hasToken } from "./api.js";

export const STATUS_INTERVAL_MS = 10_000;

export async function probeVault(signal) {
  const signedIn = hasToken();
  const bounded = AbortSignal.any([signal, AbortSignal.timeout(5_000)]);
  let res;
  try {
    res = await fetch(apiUrl("/api/v1/vault/status"), {
      headers: authHeaders(),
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
  if (body?.pairing_required === false && !signedIn) return { state: "signed_out", epoch: null };
  if (
    body &&
    (body.state === "available" || body.state === "locked") &&
    Number.isInteger(body.epoch)
  ) {
    return { state: body.state, epoch: body.epoch };
  }
  return { state: "delayed", epoch: null };
}
