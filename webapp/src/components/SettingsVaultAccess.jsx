import { useCallback, useEffect, useState } from "react";
import { Button } from "./ui.jsx";
import { apiUrl, authHeaders, invalidate } from "../lib/api.js";

const base = "/api/v1/vault/delegate";
const messages = {
  active: "Cloudflare vault access is active.",
  expired: "Cloudflare vault access expired.",
  exhausted: "Cloudflare vault access has no tasks left for new work.",
  revoked: "Cloudflare vault access was stopped.",
  revoking: "Access stopped here. Vault confirmation is pending.",
  pending: "Cloudflare is confirming your authorization.",
  setup_required: "Cloudflare vault access needs setup.",
  unavailable: "Unable to confirm vault access.",
};

const formatDate = (seconds) => new Date(seconds * 1000).toLocaleString();

export default function SettingsVaultAccess({ signedIn, onChanged }) {
  const [status, setStatus] = useState(null);
  const [offline, setOffline] = useState(false);
  const [time, setTime] = useState(Date.now());
  const [code, setCode] = useState("");
  const [busy, setBusy] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const [result, setResult] = useState("");
  const refresh = useCallback(async (signal) => {
    if (!signedIn || document.hidden) return;
    try {
      const reply = await fetch(apiUrl(`${base}/status`), {
        cache: "no-store",
        credentials: "omit",
        headers: authHeaders(),
        signal: signal || AbortSignal.timeout(3500),
      });
      if (!reply.ok) throw new Error();
      const next = await reply.json();
      setStatus({ ...next, receivedAt: Date.now() });
      setOffline(false);
    } catch {
      if (!signal?.aborted) setOffline(true);
    }
  }, [signedIn]);

  useEffect(() => {
    const controller = new AbortController();
    const verify = () => refresh(AbortSignal.any([controller.signal, AbortSignal.timeout(3500)]));
    verify();
    const clock = setInterval(() => setTime(Date.now()), 1000);
    const verification = setInterval(verify, 30_000);
    window.addEventListener("online", verify);
    document.addEventListener("visibilitychange", verify);
    return () => {
      controller.abort();
      clearInterval(clock);
      clearInterval(verification);
      window.removeEventListener("online", verify);
      document.removeEventListener("visibilitychange", verify);
    };
  }, [refresh]);

  const remaining = status?.expires_at == null ? null :
    Math.ceil(Math.max(0, (status.expires_at - status.server_time) * 1000 - (time - status.receivedAt)) / 1000);
  const stopped = ["revoked", "revoking", "setup_required"].includes(status?.state);
  const deadlineReached = remaining === 0 && ["active", "exhausted"].includes(status?.state);
  useEffect(() => {
    if (deadlineReached) refresh();
  }, [deadlineReached, refresh]);

  const stop = async (event, waitingOnly = false) => {
    event?.preventDefault();
    setBusy(true);
    setResult("");
    try {
      const action = waitingOnly ? "cancel-waiting" : signedIn ? "revoke" : "stop";
      const reply = await fetch(apiUrl(`${base}/${action}`), {
        method: "POST",
        cache: "no-store",
        credentials: "omit",
        headers: signedIn ? authHeaders({ "content-type": "application/json" }) :
          { "content-type": "application/json" },
        body: JSON.stringify(signedIn ? {} : { code: code.trim() }),
        signal: AbortSignal.timeout(5000),
      });
      if (!reply.ok) throw new Error();
      const next = await reply.json();
      if (waitingOnly) {
        setResult(next.cancelled ? "Waiting jobs cancelled." : "No jobs were waiting.");
        await refresh();
        return;
      }
      setCode("");
      setConfirm(false);
      setResult(messages[next.state] || messages.unavailable);
      invalidate("stale");
      onChanged?.();
      if (signedIn) await refresh();
    } catch {
      setResult(waitingOnly ? "Unable to cancel waiting jobs." : "Unable to confirm that access stopped.");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="settings-row space-y-3 border-t border-line py-4">
      {signedIn ? (
        <>
          <p className="text-sm text-ink-2" aria-live="polite">
            {offline ? messages.unavailable : messages[deadlineReached ? "expired" : status?.state] || "Checking vault access."}
          </p>
          {status && (
            <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 text-sm text-ink-2">
              {remaining != null && !stopped && <><dt>Time left</dt><dd>{remaining ? `${Math.ceil(remaining / 60)} min` : "None"}</dd></>}
              {status.expires_at != null && !stopped && <><dt>Access ends</dt><dd>{formatDate(status.expires_at)}</dd></>}
              {status.used != null && <><dt>Tasks used</dt><dd>{status.used}</dd></>}
              {status.used != null && !stopped && <><dt>Tasks left</dt><dd>{status.remaining ?? "No task limit"}</dd></>}
              {status.covered?.length > 0 && <><dt>Covered work</dt><dd>{status.covered.join(", ")}</dd></>}
              {status.waiting != null && <><dt>Jobs waiting</dt><dd>{status.waiting}</dd></>}
              {status.last_verified && <><dt>Last checked</dt><dd>{formatDate(status.last_verified)}</dd></>}
            </dl>
          )}
          {status?.waiting_reasons?.length > 0 && (
            <ul className="space-y-1 text-sm text-ink-2" aria-label="Why jobs are waiting">
              {status.waiting_reasons.map(([reason, count]) => <li key={reason}>{reason} ({count})</li>)}
            </ul>
          )}
          {status?.inbox?.length > 0 &&
            <ul className="space-y-1 text-sm text-ink-2" aria-label="Vault access inbox">
              {status.inbox.map((notice, index) =>
                <li key={`${notice.received}-${index}`}>{messages[notice.transition]} {formatDate(notice.received)}</li>
              )}
            </ul>
          }
          <div className="flex flex-wrap items-center gap-2">
            <Button onClick={() => refresh()}>Check vault access</Button>
            {status?.waiting > 0 && <Button onClick={(event) => stop(event, true)} disabled={busy}>Cancel waiting jobs</Button>}
            {status && !stopped && (
              confirm ? (
                <>
                  <Button onClick={stop} disabled={busy}>Confirm stop</Button>
                  <Button onClick={() => setConfirm(false)}>Cancel</Button>
                </>
              ) : <Button onClick={() => setConfirm(true)}>Stop vault access</Button>
            )}
          </div>
        </>
      ) : (
        <form className="space-y-2" onSubmit={stop}>
          <p className="text-sm text-ink-2">Use the stop code you saved when you authorized Cloudflare.</p>
          <div className="flex flex-wrap items-center gap-2">
            <input
              aria-label="Stop access code" autoComplete="off" value={code}
              onChange={(event) => setCode(event.target.value)} maxLength={43} type="password"
              className="rounded border border-line bg-transparent px-3 py-2 text-sm text-ink"
            />
            <Button type="submit" disabled={busy || code.trim().length !== 43}>Stop vault access</Button>
          </div>
        </form>
      )}
      {result && <p role="status" className="text-sm text-ink-2">{result}</p>}
    </div>
  );
}
