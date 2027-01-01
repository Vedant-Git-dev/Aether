import { useEffect, useRef, useState } from "react";
import { QRCodeSVG } from "qrcode.react";
import { whatsapp } from "../lib/api.js";
import { plainText } from "../lib/describe.js";
import IntegrationCard from "./IntegrationCard.jsx";
import { Button, Field } from "./ui.jsx";

function cancel(attempt) {
  if (attempt) whatsapp("/pair/" + attempt.attempt, "DELETE", null, attempt.secret).catch(() => {});
}

function WhatsAppLogo() {
  return <svg className="h-9 w-9 shrink-0" viewBox="0 0 36 36" aria-hidden="true">
    <circle cx="18" cy="18" r="18" fill="#20ba62" />
    <path d="M8 28l1.5-5.3A10.5 10.5 0 1 1 14 27Z" fill="none" stroke="white" strokeWidth="1.8" />
    <path fill="white" d="M13 12q1.8-.7 2.2.5l1.1 2.6q.3.6-.9 1.8-.4.4.1 1.1 1.5 2.2 4 3.1.6.2 1-.4l1-1.3q.3-.4.9-.1l2.4 1.2q.6.3.3 1.4-.5 2.1-3.3 2.1-3.5-.3-7.2-4.1-4.8-5-1.6-7.9" />
  </svg>;
}

export default function WhatsApp({ onReady }) {
  const [open, setOpen] = useState(false);
  const [history, setHistory] = useState(null);
  const [selected, setSelected] = useState(null);
  const [status, setStatus] = useState(null);
  const [mode, setMode] = useState("");
  const [owner, setOwner] = useState("");
  const [step, setStep] = useState(null);
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const attempt = useRef(null);
  const mounted = useRef(false);

  function reset() {
    cancel(attempt.current);
    attempt.current = null;
    setSelected(null);
    setHistory(null);
    setMode("");
    setOwner("");
    setStep(null);
  }

  useEffect(() => {
    mounted.current = true;
    whatsapp().then(setStatus).catch(() => setNotice("WhatsApp is unavailable."));
    function hide() {
      mounted.current = false;
      reset();
    }
    function show() { mounted.current = true; }
    window.addEventListener("pagehide", hide);
    window.addEventListener("pageshow", show);
    return () => {
      mounted.current = false;
      window.removeEventListener("pagehide", hide);
      window.removeEventListener("pageshow", show);
      reset();
    };
  }, []);

  useEffect(() => {
    if (!step || busy) return;
    const timer = setTimeout(() => update("poll"), 1500);
    return () => clearTimeout(timer);
  }, [step, busy]);

  useEffect(() => {
    onReady(Boolean(status?.ready));
    if (!status?.linked || busy || (status.ready && !open)) return;
    let active = true;
    const timer = setTimeout(() => {
      whatsapp().then(next => { if (active) setStatus(next); })
        .catch(() => { if (active) setStatus({ ...status, ready: false, problem: "Checking connection…" }); });
    }, 10000);
    return () => { active = false; clearTimeout(timer); };
  }, [status, busy, open, onReady]);

  async function manageHistory(remove) {
    setBusy(true);
    try {
      if (remove) {
        await whatsapp("/history/" + selected.id, "DELETE");
        setNotice(selected.owner_history ? "Saved conversations with Aether deleted." : "Saved messages and attachments deleted.");
        setSelected(null);
      }
      setHistory(await whatsapp("/history"));
    } catch (error) {
      setNotice(error.message);
    } finally {
      setBusy(false);
    }
  }

  async function update(action) {
    const current = attempt.current;
    setBusy(true);
    setNotice("");
    try {
      if (action === "disconnect") {
        const result = await whatsapp("", "DELETE");
        setStatus(await whatsapp());
        setOpen(false);
        if (!result.logged_out) setNotice("Local access ended. Remove Aether in WhatsApp under Linked devices.");
        return;
      }
      if (action === "begin") {
        const data = await whatsapp("/pair", "POST", { mode, owner });
        if (!mounted.current) return cancel(data);
        attempt.current = { attempt: data.attempt, secret: data.secret };
        setStep({ qr: data.qr, account: data.account });
        return;
      }
      const confirm = action === "confirm";
      const result = await whatsapp("/pair/" + current.attempt + (confirm ? "/confirm" : ""),
        confirm ? "POST" : "GET", null, current.secret);
      if (attempt.current !== current) return;
      if (result.linked) {
        attempt.current = null;
        reset();
        setOpen(true);
        setStatus(await whatsapp());
      } else setStep(result);
    } catch (error) {
      reset();
      setNotice(error.message);
    } finally {
      setBusy(false);
    }
  }

  const linked = status?.linked;
  const available = status?.pairing_available;
  const label = !status ? (notice || "Checking…") : linked
    ? status.ready ? "On" : status.confirm_scope ? "Review access" : "Not ready"
    : available ? "Not connected" : "Unavailable";

  function configure() {
    if (busy || !status) return;
    if (mode) reset();
    else if (!open && !linked && available) {
      setNotice("");
      setMode(status.mode || "choose");
    } else {
      setSelected(null);
      setHistory(null);
      setOpen(!open);
    }
  }

  return <IntegrationCard data-testid="whatsapp" logo={<WhatsAppLogo />} name="WhatsApp"
    subtitle="Linked device" permission="Read, reply, monitor"
    statusText={label} statusTone={status?.ready ? "ok" : linked || !available ? "warn" : "idle"}
    disabled={busy || !status}
    action={mode ? "Cancel" : open ? "Close" : linked || !available ? "Configure" : "Connect"} onConfigure={configure}>
    {(mode || open || (notice && status)) && <div className="flex flex-col items-start gap-3 text-[13px] text-ink-2" aria-live="polite">
      {notice && status && <p>{plainText(notice)}</p>}
      {open && !available && !linked && <p>{plainText(status?.problem || "WhatsApp is unavailable.")}</p>}
      {open && linked ? <>
        <p>{status.account ? (status.mode === "personal" ? "Personal account" : "Separate number") + " · " + status.account : "Saved account"}</p>
        <p>{plainText(status.problem || status.progress || (status.ready ? "Connected" : "Waiting for chat access."))}</p>
        {status.mode === "personal" && <p>Open Message yourself on your phone or a linked device. Start requests with /a followed by a space.</p>}
        {status.confirm_scope && <a href="#/contacts">Review chat access in Contacts</a>}
        <Button disabled={busy} onClick={() => update("disconnect")}>Disconnect</Button>
      </> : mode && <>
        {mode === "choose" ? <>
          <p>We recommend a separate number for Aether.</p>
          <Button onClick={() => setMode("dedicated")}>Separate number</Button>
          <p>Aether can read every chat and group on this number.</p>
          <Button onClick={() => setMode("personal")}>Personal account</Button>
          <p>Filtering off allows all chats. Turn on filtering to limit access to selected chats.</p>
        </> : !step ? <>
          <p>{mode === "dedicated"
            ? "Separate number: Aether can read every chat and group on this number."
            : "Personal account: Turn on filtering to limit access to selected chats. Otherwise all chats are included."}</p>
          <Button disabled={busy} onClick={() => { setOwner(""); setMode("choose"); }}>Change account type</Button>
          {mode === "dedicated" && <label>Your other WhatsApp number, including country code
            <Field type="tel" autoComplete="off" value={owner} onChange={e => setOwner(e.target.value)} />
          </label>}
          <p>WhatsApp may restrict accounts that use unofficial clients.</p>
          <Button kind="primary" disabled={busy || (mode === "dedicated" && !owner)} onClick={() => update("begin")}>Show QR code</Button>
        </> : step.qr ? <>
          <p>Open Linked devices in WhatsApp and scan this code.</p>
          <QRCodeSVG className="max-w-full h-auto" value={step.qr} size={256} marginSize={4} title="Link WhatsApp" />
        </> : step.challenge ? <>
          <p>Send this code privately from your other number to the linked account.</p>
          <strong className="select-all font-mono">{step.challenge}</strong>
        </> : <>
          <p>{mode === "personal" ? "Personal account" : "Separate number"} · {step.account}</p>
          <Button kind="primary" disabled={busy} onClick={() => update("confirm")}>Confirm account</Button>
        </>}
      </>}
      {status && (open || (mode && !step)) && <>
        <button className="text-xs text-ink-3 hover:underline" disabled={busy} onClick={() => { setSelected(null); history ? setHistory(null) : manageHistory(false); }}>
          {history ? "Close saved history" : "Manage saved history"}
        </button>
        {history?.length === 0 && <p>No saved WhatsApp history.</p>}
        {history?.map(item => <div key={item.id}>
          <p>{item.owner_history ? "All accounts" : `Account ${item.account}`} · {plainText(item.chat)} · {item.count} messages</p>
          {selected?.id === item.id ? <>
            <p>{item.owner_history ? "Erase saved conversations with Aether for all WhatsApp accounts? This cannot be undone." : "Erase saved messages, descriptions and attachments for this chat? This cannot be undone."}</p>
            <Button disabled={busy} onClick={() => manageHistory(true)}>Delete permanently</Button>
            <Button disabled={busy} onClick={() => setSelected(null)}>Cancel</Button>
          </> : <Button disabled={busy} onClick={() => setSelected(item)}>Delete history</Button>}
        </div>)}
      </>}
    </div>}
  </IntegrationCard>;
}
