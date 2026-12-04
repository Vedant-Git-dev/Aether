import { useEffect, useState } from "react";
import ModelPicker from "../components/ModelPicker.jsx";
import { Button, Card, Field, Select } from "../components/ui.jsx";
import { api, StaleResponse } from "../lib/api.js";

const CHANNEL_NAMES = { telegram: "Telegram", discord: "Discord" };
const PROVIDERS = [
  ["anthropic", "Anthropic"], ["openai", "OpenAI"], ["gemini", "Google Gemini"],
  ["groq", "Groq"], ["nvidia", "NVIDIA"], ["ollama", "Ollama on the Aether server"],
];

const post = (path, body) => api(path, {
  method: "POST",
  headers: { "content-type": "application/json" },
  body: JSON.stringify(body),
});

export default function FinishSetup() {
  const [settings, setSettings] = useState(null);
  const [saved, setSaved] = useState(false);
  const [channel, setChannel] = useState("");
  const [provider, setProvider] = useState("");
  const [key, setKey] = useState("");
  const [models, setModels] = useState(null);
  const [model, setModel] = useState("");
  const [working, setWorking] = useState(false);
  const [error, setError] = useState("");

  const readSetup = async () => {
    try {
      const result = await api("/api/setup/chat");
      setSettings(result);
      setChannel((value) => value || (result.channels.length === 1 ? result.channels[0] : ""));
    } catch (err) {
      if (!(err instanceof StaleResponse)) setError("Could not check setup. Reload this page to retry.");
    }
  };

  useEffect(() => {
    readSetup();
  }, []);

  useEffect(() => {
    if (!saved || settings?.ready) return;
    const poll = setInterval(readSetup, 2500);
    return () => clearInterval(poll);
  }, [saved, settings?.ready]);

  const clearModels = () => {
    setModel("");
    setModels(null);
  };

  const load = async () => {
    setWorking(true);
    setError("");
    clearModels();
    try {
      const result = await post("/api/setup/models", { provider, key });
      setModels({ configured: true, providers: [{ provider, models: result.models }] });
      if (!result.models.length) setError("This provider returned no models.");
    } catch (err) {
      if (!(err instanceof StaleResponse)) setError("Could not load models. Check the provider and try again.");
    } finally {
      setWorking(false);
    }
  };

  const save = async (event) => {
    event.preventDefault();
    if (!channel || !model || working) return;
    setWorking(true);
    setError("");
    try {
      await post("/api/setup/chat", { channel, provider, key, model: model.slice(provider.length + 1) });
      setKey("");
      clearModels();
      setSaved(true);
    } catch (err) {
      if (!(err instanceof StaleResponse)) setError("Approve chat setup on your phone, then try saving again.");
    } finally {
      setWorking(false);
    }
  };

  return (
    <section className="mx-auto max-w-3xl space-y-4">
      <h1 data-testid="page-title" tabIndex={-1} className="text-2xl font-semibold">Finish setup</h1>
      {error && <p role="status">{error}</p>}
      <Card className="p-4">
        {settings?.ready ? <p>Your bot replied. Setup is complete.</p>
          : saved ? <>
            <p>Send a new direct message to your {CHANNEL_NAMES[channel]} bot. Setup finishes when it replies.</p>
            <Button className="mt-4" onClick={() => setSaved(false)}>Choose another model</Button>
          </>
          : !settings ? <p>Checking setup.</p>
          : !settings.channels.length ? <p>Run the setup script to connect a Telegram or Discord bot first.</p>
          : (
            <form onSubmit={save}>
              <fieldset className="grid gap-3" disabled={working}>
                <label className="grid gap-1">
                  Chat channel
                  <Select value={channel} onChange={(event) => setChannel(event.target.value)}>
                    <option value="">Choose a chat channel</option>
                    {settings.channels.map((name) => <option key={name} value={name}>{CHANNEL_NAMES[name]}</option>)}
                  </Select>
                </label>
                <label className="grid gap-1">
                  Model provider
                  <Select value={provider} onChange={(event) => {
                    setProvider(event.target.value);
                    setKey("");
                    clearModels();
                  }}>
                    <option value="">Choose a model provider</option>
                    {PROVIDERS.map(([id, label]) => <option key={id} value={id}>{label}</option>)}
                  </Select>
                </label>
                {provider && provider !== "ollama" && (
                  <label className="grid gap-1">
                    API key
                    <Field type="password" value={key} autoComplete="off" onChange={(event) => {
                      setKey(event.target.value);
                      clearModels();
                    }} />
                  </label>
                )}
                <div className="flex flex-wrap items-start gap-2">
                  <Button type="button" disabled={!provider || (provider !== "ollama" && !key.trim())} onClick={load}>
                    Load available models
                  </Button>
                  {models?.providers[0].models.length > 0 && (
                    <ModelPicker field={{ path: "chat-model" }} draft={model} models={models}
                      onDraft={setModel} onRefresh={load} disabled={working} />
                  )}
                </div>
                {model && <p>Open Phone Vault and choose Approve chat setup. Save within one minute. Aether sends your bot messages to the selected model provider.</p>}
                <div><Button type="submit" disabled={!channel || !model}>Save model</Button></div>
                {working && <p role="status">Waiting for Aether.</p>}
              </fieldset>
            </form>
          )}
      </Card>
    </section>
  );
}
