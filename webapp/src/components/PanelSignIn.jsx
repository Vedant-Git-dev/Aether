import QRCode from "qrcode";
import { useEffect, useRef, useState } from "react";
import { markVerified } from "../lib/api.js";
import {
  cancelSignIn,
  exchangeSignIn,
  SignInCancelled,
  startSignIn,
} from "../lib/pairing.js";
import { Button } from "./ui.jsx";

const POLL_MS = 2000;

function nativeBridge() {
  if (typeof window === "undefined") return undefined;
  return typeof window.aether?.postMessage === "function" ? window.aether : undefined;
}

function bridgeCall(method, intent) {
  nativeBridge()?.postMessage(JSON.stringify({ method, intent }));
}

// Sign in to the panel by showing this browser's intent code and approving it
// on the paired phone. The code is public; the secret it pairs with never
// leaves this tab's memory. Each attempt has its own identity, so a response
// that lands after a cancel or a newer attempt is ignored.
export default function PanelSignIn({ onSignedIn }) {
  const [phase, setPhase] = useState("idle"); // idle | waiting | expired | error
  const [intent, setIntent] = useState("");
  const [message, setMessage] = useState("");
  const [qr, setQr] = useState("");
  const timer = useRef(null);
  const attempt = useRef(0);

  useEffect(
    () => () => {
      attempt.current += 1;
      clearTimeout(timer.current);
      cancelSignIn();
    },
    [],
  );

  useEffect(() => {
    setQr("");
    if (!intent || window.__AETHER_SHELL__) return;
    let active = true;
    QRCode.toDataURL(intent, { width: 176, margin: 2 }).then(
      (url) => { if (active) setQr(url); },
      () => {},
    );
    return () => { active = false; };
  }, [intent]);

  function stop() {
    clearTimeout(timer.current);
    cancelSignIn();
  }

  async function begin() {
    stop();
    const id = ++attempt.current;
    setPhase("waiting");
    setMessage("");
    setIntent("");
    try {
      const started = await startSignIn();
      if (attempt.current !== id) return;
      setIntent(started.intent);
      poll(id, started.id, started.expires * 1000);
    } catch (err) {
      if (attempt.current !== id || err instanceof SignInCancelled) {
        return;
      }
      setPhase("error");
      setMessage(err.message);
    }
  }

  function poll(id, exchangeId, deadline) {
    const tick = async () => {
      if (attempt.current !== id) return;
      if (Date.now() > deadline) {
        stop();
        setPhase("expired");
        setMessage("The sign-in code expired. Start again.");
        return;
      }
      try {
        const token = await exchangeSignIn(exchangeId);
        if (attempt.current !== id) return;
        if (token) {
          markVerified();
          setPhase("idle");
          setIntent("");
          onSignedIn?.();
          return;
        }
      } catch (err) {
        if (attempt.current !== id) return;
        setPhase("error");
        setMessage(err.message);
        stop();
        return;
      }
      timer.current = setTimeout(tick, POLL_MS);
    };
    timer.current = setTimeout(tick, 1200);
  }

  function cancel() {
    attempt.current += 1;
    stop();
    setPhase("idle");
    setIntent("");
    setMessage("");
  }

  return (
    <div className="flex flex-col gap-3">
      {phase === "waiting" ? (
        <div className="flex flex-col gap-2">
          <p>Approve this code on your paired phone.</p>
          {qr && <img src={qr} alt="QR for this phone sign-in" width={176} height={176} />}
          <code
            data-testid="panel-intent-code"
            className="select-all break-all rounded border px-3 py-2 font-mono text-base"
          >
            {intent}
          </code>
          <p role="status" className="text-sm">
            Waiting for the phone.
          </p>
          <div className="flex flex-wrap gap-2">
            {nativeBridge() && (
              <Button kind="primary" onClick={() => bridgeCall("pair", intent)}>
                Approve on this phone
              </Button>
            )}
            <Button onClick={cancel}>Cancel sign-in</Button>
          </div>
        </div>
      ) : (
        <div className="flex flex-col gap-2">
          <div className="flex flex-wrap gap-2">
            <Button onClick={begin} kind="primary">
              Sign in with your phone
            </Button>
            {nativeBridge() && (
              <Button kind="neutral" onClick={() => bridgeCall("pair", "")}>
                Open phone vault
              </Button>
            )}
          </div>
          {(phase === "expired" || phase === "error") && (
            <p role="status" className="text-sm">
              {message}
            </p>
          )}
        </div>
      )}
    </div>
  );
}
