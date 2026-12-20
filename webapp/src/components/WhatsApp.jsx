import { useEffect, useRef, useState } from "react";
import { QRCodeSVG } from "qrcode.react";
import { whatsapp } from "../lib/api.js";
import { plainText } from "../lib/describe.js";
import { Button, Card, Field } from "./ui.jsx";

function cancel(attempt) {
  if (attempt) whatsapp("/pair/" + attempt.attempt, "DELETE", null, attempt.secret).catch(() => {});
}

export default function WhatsApp() {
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

  async function manageHistory(remove) {
    setBusy(true);
    try {
      if (remove) {
        await whatsapp("/history/" + selected.id, "DELETE");
        setNotice("Saved messages and attachments deleted.");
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
        setStatus({ ...status, linked: false });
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
        setStatus(await whatsapp());
      } else setStep(result);
    } catch (error) {
      reset();
      setNotice(error.message);
    } finally {
      setBusy(false);
    }
  }

  return <Card className="mb-7 p-5" data-testid="whatsapp">
    <h3 className="mb-2 text-sm font-semibold">WhatsApp</h3>
    <div className="flex flex-col items-start gap-3 text-[13px] text-ink-2" aria-live="polite">
      {notice && <p>{plainText(notice)}</p>}
      {status?.pairing_available === false && !status.linked ? <p>{status.problem && plainText(status.problem) + " "}Live pairing is disabled in this build.</p> : status?.linked ? <>
        <p>{status.account ? (status.mode === "personal" ? "Personal account" : "Separate number") + " · " + status.account : "Saved account"}</p>
        <p>{plainText(status.problem || status.progress || "Messaging and history sync are unavailable.")}</p>
        {status.confirm_scope && <a href="#/contacts">Review chat access in Contacts</a>}
        <Button disabled={busy} onClick={() => update("disconnect")}>Disconnect</Button>
      </> : !mode ? status && <Button onClick={() => { setMode("choose"); setNotice(""); }}>Connect</Button> : <>
        {mode === "choose" ? <>
          <p>We recommend a separate number for Aether.</p>
          <Button onClick={() => setMode("dedicated")}>Separate number</Button>
          <p>Aether can read every chat and group on this number.</p>
          <Button onClick={() => setMode("personal")}>Personal account</Button>
          <p>Filtering off allows all chats. Turn on filtering to limit access to selected chats.</p>
        </> : !step ? <>
          {mode === "dedicated" && <label>Your other WhatsApp number, including country code
            <Field type="tel" autoComplete="off" value={owner} onChange={e => setOwner(e.target.value)} />
          </label>}
          <p>WhatsApp may restrict accounts that use unofficial clients.</p>
          <Button kind="primary" disabled={busy || (mode === "dedicated" && !owner)} onClick={() => update("begin")}>Show QR code</Button>
        </> : step.qr ? <>
          <p>Open Linked devices in WhatsApp and scan this code.</p>
          <QRCodeSVG value={step.qr} size={256} marginSize={4} title="Link WhatsApp" />
        </> : step.challenge ? <>
          <p>{mode === "personal" ? "Send this code in Message yourself from your phone." : "Send this code privately from your other number to the linked account."}</p>
          <strong className="select-all font-mono">{step.challenge}</strong>
        </> : <>
          <p>{mode === "personal" ? "Personal account" : "Separate number"} · {step.account}</p>
          <Button kind="primary" disabled={busy} onClick={() => update("confirm")}>Confirm account</Button>
        </>}
        <Button disabled={busy} onClick={reset}>Cancel</Button>
      </>}
      {!mode && status && <>
        <Button disabled={busy} onClick={() => history ? setHistory(null) : manageHistory(false)}>
          {history ? "Close saved history" : "Manage saved history"}
        </Button>
        {history?.length === 0 && <p>No saved WhatsApp history.</p>}
        {history?.map(item => <div key={item.id}>
          <p>Account {item.account} · {plainText(item.chat)} · {item.count} messages</p>
          {selected?.id === item.id ? <>
            <p>Erase saved messages, descriptions and attachments for this chat? This cannot be undone.</p>
            <Button disabled={busy} onClick={() => manageHistory(true)}>Delete permanently</Button>
            <Button disabled={busy} onClick={() => setSelected(null)}>Cancel</Button>
          </> : <Button disabled={busy} onClick={() => setSelected(item)}>Delete history</Button>}
        </div>)}
      </>}
    </div>
  </Card>;
}
