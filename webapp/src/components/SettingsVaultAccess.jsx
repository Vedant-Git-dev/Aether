import { useCallback, useEffect, useRef, useState } from "react";
import { Button } from "./ui.jsx";
import { OpenPhoneVaultButton } from "./PanelSignIn.jsx";
import { apiUrl, authHeaders } from "../lib/api.js";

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

const formatDate = (seconds) => new Date(seconds * 1000).toLocaleString(
  undefined, { dateStyle: "medium", timeStyle: "short" },
);
const current = (state) => ["active", "exhausted"].includes(state);

export default function SettingsVaultAccess({ signedIn, refreshRevision }) {
  const [status, setStatus] = useState(null);
  const [offline, setOffline] = useState(false);
  const [time, setTime] = useState(Date.now());
  const [busy, setBusy] = useState(false);
  const [checking, setChecking] = useState(false);
  const [result, setResult] = useState("");
  const request = useRef(null);
  const paused = useRef(false);
  const refresh = useCallback(async () => {
    if (!signedIn || document.hidden || paused.current || request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setChecking(true);
    try {
      const reply = await fetch(apiUrl(`${base}/status`), {
        cache: "no-store",
        credentials: "omit",
        headers: authHeaders(),
        signal: AbortSignal.any([controller.signal, AbortSignal.timeout(35_000)]),
      });
      if (reply.status === 401) {
        setStatus(null);
      }
      if (!reply.ok) throw new Error();
      const next = await reply.json();
      if (controller.signal.aborted) return;
      setStatus({ ...next, receivedAt: Date.now() });
      setOffline(false);
    } catch {
      if (!controller.signal.aborted) setOffline(true);
    } finally {
      if (request.current === controller) {
        request.current = null;
        setChecking(false);
      }
    }
  }, [signedIn]);

  useEffect(() => {
    const onPause = () => {
      paused.current = true;
      request.current?.abort();
      request.current = null;
      setChecking(false);
    };
    const onResume = () => {
      paused.current = false;
      refresh();
    };
    const clock = setInterval(() => setTime(Date.now()), 1000);
    const verification = setInterval(refresh, 30_000);
    window.addEventListener("online", refresh);
    window.addEventListener("aether-vault-access-changed", refresh);
    window.addEventListener("aether-panel-pause", onPause);
    window.addEventListener("aether-panel-resume", onResume);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      request.current?.abort();
      request.current = null;
      clearInterval(clock);
      clearInterval(verification);
      window.removeEventListener("online", refresh);
      window.removeEventListener("aether-vault-access-changed", refresh);
      window.removeEventListener("aether-panel-pause", onPause);
      window.removeEventListener("aether-panel-resume", onResume);
      document.removeEventListener("visibilitychange", refresh);
    };
  }, [refresh]);

  useEffect(() => { refresh(); }, [refresh, refreshRevision]);

  const remaining = status?.expires_at == null ? null :
    Math.ceil(Math.max(0, (status.expires_at - status.server_time) * 1000 - (time - status.receivedAt)) / 1000);
  const deadlineReached = remaining === 0 && current(status?.state);
  const state = deadlineReached ? "expired" : status?.state;
  const showGrant = current(state);
  useEffect(() => {
    if (deadlineReached) refresh();
  }, [deadlineReached, refresh]);

  const cancelWaiting = async () => {
    if (busy) return;
    setBusy(true);
    setResult("");
    try {
      const reply = await fetch(apiUrl(`${base}/cancel-waiting`), {
        method: "POST",
        cache: "no-store",
        credentials: "omit",
        headers: authHeaders(),
        signal: AbortSignal.timeout(35_000),
      });
      if (!reply.ok) throw new Error();
      const next = await reply.json();
      request.current?.abort();
      request.current = null;
      setChecking(false);
      setResult(next.cancelled ? "Waiting jobs cancelled." : "No jobs were waiting.");
      await refresh();
    } catch {
      setResult("Unable to cancel waiting jobs.");
    } finally {
      setBusy(false);
    }
  };

  const phoneBridge = window.aether;
  const onPhone = typeof phoneBridge?.postMessage === "function";
  const phoneAction = (method) => phoneBridge.postMessage(JSON.stringify({ method }));

  return (
    <div className="settings-row space-y-3 border-t border-line py-4">
      {signedIn ? (
        <>
          <p className="text-sm text-ink-2" aria-live="polite">
            {messages[state] || (offline ? messages.unavailable : "Checking vault access.")}
          </p>
          {offline && status && state !== "unavailable" &&
            <p className="text-sm text-ink-2">{messages.unavailable} Showing the last status.</p>}
          {status && (
            <dl className="grid grid-cols-[max-content_1fr] gap-x-4 gap-y-1 text-sm text-ink-2">
              {showGrant && status.expires_at != null && <><dt>Access ends</dt><dd>{formatDate(status.expires_at)}</dd></>}
              {showGrant && status.used != null && <><dt>Tasks used</dt><dd>{status.used}</dd></>}
              {showGrant && status.used != null && <><dt>Tasks left</dt><dd>{status.remaining ?? "No task limit"}</dd></>}
              {status.waiting != null && <><dt>Jobs waiting</dt><dd>{status.waiting}</dd></>}
              {status.last_verified && <><dt>Last checked</dt><dd>{formatDate(status.last_verified)}</dd></>}
            </dl>
          )}
          {status?.waiting_reasons?.length > 0 && (
            <ul className="space-y-1 text-sm text-ink-2" aria-label="Why jobs are waiting">
              {status.waiting_reasons.map(([reason, count]) => <li key={reason}>{reason} ({count})</li>)}
            </ul>
          )}
          <div className="flex flex-wrap items-center gap-2">
            <Button onClick={refresh} disabled={checking}>Check vault access</Button>
            {checking && status && <span className="text-sm text-ink-2" role="status">Checking vault access.</span>}
            {status?.waiting > 0 && <Button onClick={cancelWaiting} disabled={busy}>Cancel waiting jobs</Button>}
          </div>
        </>
      ) : <p className="text-sm text-ink-2">Sign in to check Cloudflare vault access.</p>}
      <p className="text-sm text-ink-2">To stop Cloudflare access, open the vault on your paired phone and choose Lock the vault.</p>
      <div className="flex flex-wrap items-center gap-2">
        {onPhone && (
          <>
            <Button onClick={() => phoneAction("authorizeCloudflare")}>Authorize Cloudflare</Button>
            <Button onClick={() => phoneAction("confirmAccountSignIn")}>Confirm account sign-in</Button>
          </>
        )}
        <OpenPhoneVaultButton />
      </div>
      {result && <p role="status" className="text-sm text-ink-2">{result}</p>}
    </div>
  );
}
