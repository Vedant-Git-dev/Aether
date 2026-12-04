import { useEffect, useRef, useState } from "react";
import { Button, Card } from "./ui.jsx";
import {
  api,
  apiUrl,
  hasToken,
  invalidate,
  onInvalidate,
  StaleResponse,
  wsTicket,
} from "../lib/api.js";

const RECEIPT_TIMEOUT_MS = 8000;
const RETRY_LIMIT_MS = 8000;

// Each socket needs its own one-use ticket, minted for the live panel session,
// origin and epoch. The ticket rides in the first frame; the server reads no
// message before it validates it.
function socketUrl() {
  const url = new URL(apiUrl("/ws"), location.href);
  url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
  return url;
}

const RECEIPT_KEY = "aether_pending_chat_receipt";
let outstanding = null;

function pendingReceipt() {
  try {
    return sessionStorage.getItem(RECEIPT_KEY);
  } catch {
    return outstanding;
  }
}

function rememberReceipt(id) {
  outstanding = id;
  try {
    if (id) sessionStorage.setItem(RECEIPT_KEY, id);
    else sessionStorage.removeItem(RECEIPT_KEY);
  } catch {
    // The current document still keeps the opaque ID.
  }
}

export default function ChatComposer() {
  const [text, setText] = useState("");
  const [pending, setPending] = useState(false);
  const [status, setStatus] = useState("");
  const outgoing = useRef(null);

  useEffect(() => {
    const suspend = () => {
      outgoing.current?.();
      outgoing.current = null;
      setText("");
      setPending(false);
      setStatus("");
    };
    const onVisibility = () => {
      if (document.hidden) suspend();
    };
    const stop = onInvalidate(suspend);
    window.addEventListener("pagehide", suspend);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      stop();
      window.removeEventListener("pagehide", suspend);
      document.removeEventListener("visibilitychange", onVisibility);
      outgoing.current?.();
    };
  }, []);

  const submit = async (event) => {
    event.preventDefault();
    const message = text.trim();
    if (!message || outgoing.current) return;
    if (!hasToken()) {
      setStatus("Sign in from Settings with your phone first.");
      return;
    }
    const previous = pendingReceipt();
    if (previous) {
      setPending(true);
      try {
        const { received } = await api("/api/v1/vault/panel-receipt", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ id: previous }),
        });
        rememberReceipt(null);
        setStatus(received
          ? "The previous message was received. Review this message before sending."
          : "The previous message was not found. Review this message and send again.");
      } catch (err) {
        if (!(err instanceof StaleResponse)) setStatus("The previous receipt could not be checked.");
      } finally {
        setPending(false);
      }
      return;
    }
    const id = crypto.randomUUID();
    rememberReceipt(id);
    const frame = { id, text: message };
    let closed = false;
    let socket;
    let timer;
    let delay = 250;

    const close = () => {
      closed = true;
      clearTimeout(timer);
      socket?.close();
    };

    const settle = (line) => {
      close();
      outgoing.current = null;
      setPending(false);
      setStatus(line);
    };

    const retry = () => {
      timer = setTimeout(connect, delay);
      delay = Math.min(delay * 2, RETRY_LIMIT_MS);
    };

    const connect = async () => {
      if (closed) return;
      let ticket;
      try {
        ticket = (await wsTicket())?.ticket || "";
      } catch (err) {
        if (closed) return;
        if (err instanceof StaleResponse) {
          settle("The panel session ended. Sign in again and retry.");
          return;
        }
        setStatus("Connection interrupted. Retrying this message.");
        retry();
        return;
      }
      if (closed || !ticket) return;
      const attempt = new WebSocket(socketUrl());
      socket = attempt;
      timer = setTimeout(() => attempt.close(), RECEIPT_TIMEOUT_MS);
      attempt.onopen = () => {
        if (closed) return;
        attempt.send(JSON.stringify({ ticket }));
        attempt.send(JSON.stringify(frame));
      };
      attempt.onmessage = ({ data }) => {
        if (closed || socket !== attempt) return;
        let receipt;
        try {
          receipt = JSON.parse(data);
        } catch {
          return;
        }
        if (receipt?.type === "receipt" && receipt.id === frame.id) {
          if (pendingReceipt() === frame.id) rememberReceipt(null);
          setText("");
          settle("Message received.");
        }
      };
      attempt.onclose = ({ code }) => {
        if (closed || socket !== attempt) return;
        clearTimeout(timer);
        if (code === 1008) {
          setText("");
          setStatus("The panel session ended. Sign in again and retry.");
          invalidate("unauthorized");
          close();
          outgoing.current = null;
          setPending(false);
          return;
        }
        setStatus("Connection interrupted. Retrying this message.");
        retry();
      };
      attempt.onerror = () => {
        if (closed || socket !== attempt) return;
        /* onclose drives the retry */
      };
    };

    outgoing.current = close;
    setPending(true);
    setStatus("Waiting for a receipt.");
    connect();
  };

  return (
    <Card className="mb-4 p-4">
      <details
        onToggle={(event) => {
          if (event.currentTarget.open && outstanding.current && !outgoing.current) {
            setStatus("The last message may not have been delivered. Sending the same text again is safe.");
          }
        }}
      >
        <summary className="flex min-h-11 cursor-pointer items-center font-medium">
          Send a chat message
        </summary>
        <form
          className="mt-3 flex max-w-lg flex-col gap-3"
          autoComplete="off"
          onSubmit={submit}
        >
          <label className="flex flex-col gap-1">
            Message
            <textarea
              className="rounded border px-3 py-2 max-[900px]:min-h-11"
              value={text}
              disabled={pending}
              onChange={(e) => setText(e.target.value)}
              required
            />
          </label>
          <Button className="self-start" type="submit" disabled={pending}>
            Send message
          </Button>
          {status && <p role="status">{status}</p>}
        </form>
      </details>
    </Card>
  );
}