// The private pages' one gate. It says which connection state the vault is
// in, in plain words, and never leaves the previous page's content behind.
import { Button, Card } from "./ui.jsx";
import Icon from "./Icon.jsx";
import { VAULT_STATE_TEXT } from "../lib/describe.js";

const ICONS = {
  loading: "clock",
  locked: "lock",
  offline: "cloud",
  delayed: "clock",
  unpaired: "key",
  signed_out: "user",
};

export default function VaultState({ state, loadingTitle, onRetry }) {
  const copy = state === "loading" && loadingTitle
    ? { title: `Loading ${loadingTitle.toLowerCase()}` }
    : VAULT_STATE_TEXT[state] || VAULT_STATE_TEXT.loading;
  const auto = state === "offline" || state === "delayed";
  return (
    <Card className="mx-auto mt-8 max-w-xl p-6" data-testid={`vault-state-${state}`}>
      <div className="flex items-start gap-3">
        <span className="aether-inset grid h-10 w-10 shrink-0 place-items-center rounded-lg text-ink-2">
          <Icon name={ICONS[state] || "lock"} className="h-5 w-5" />
        </span>
        <div className="min-w-0">
          <h2 className="text-[15px] font-semibold text-ink">{copy.title}</h2>
          {copy.body ? (
            <p className="mt-1 text-[13px] leading-relaxed text-ink-2">{copy.body}</p>
          ) : null}
          <div className="mt-4 flex flex-wrap items-center gap-2">
            {state !== "loading" ? (
              <Button kind="neutral" data-testid="vault-retry" onClick={onRetry}>
                Check again
              </Button>
            ) : null}
            {state === "signed_out" || state === "unpaired" ? (
              <a href="#/settings" className="inline-flex min-h-11 items-center text-[13px] font-medium text-accent hover:underline">
                Open Settings
              </a>
            ) : null}
            {auto ? (
              <span className="text-[11.5px] text-ink-3">This retries on its own.</span>
            ) : null}
          </div>
        </div>
      </div>
    </Card>
  );
}
