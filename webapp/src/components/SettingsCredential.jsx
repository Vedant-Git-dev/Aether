// One credential row's controls: the value lives in this component only until
// Store consumes it — it is never rendered back and never kept after a save
// that worked. Replace is the same field once a value is held; Remove forgets
// the stored one.
import { useState } from "react";
import { Button } from "./ui.jsx";
import { QuietInput } from "./SettingsFrame.jsx";

export default function CredentialInput({ cred, onSave, onRemove, busy, canChange }) {
  const [value, setValue] = useState("");
  const stored = Boolean(cred.set);
  const label = stored ? "Replace" : "Store";

  const submit = async (event) => {
    event.preventDefault();
    const next = value.trim();
    if (!next || busy) return;
    const saved = await onSave(cred, next);
    if (saved) setValue("");
  };

  return (
    <div className="flex flex-wrap items-center justify-end gap-2">
      <QuietInput
        data-testid={`settings-cred-${cred.name}`}
        type="password"
        placeholder="paste a value"
        autoComplete="off"
        spellCheck={false}
        value={value}
        disabled={!canChange}
        onChange={(event) => setValue(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === "Enter") submit(event);
        }}
        className="quiet-field-edge w-52"
      />
      <Button
        kind="neutral"
        data-testid={`settings-cred-save-${cred.name}`}
        disabled={!value.trim() || busy || !canChange}
        onClick={submit}
        className="text-[12px]"
      >
        {busy ? "Saving…" : label}
      </Button>
      {stored ? (
        <Button
          kind="neutral"
          data-testid={`settings-cred-remove-${cred.name}`}
          disabled={busy || !canChange}
          onClick={() => {
            setValue("");
            onRemove(cred);
          }}
          className="text-[12px]"
        >
          Remove
        </Button>
      ) : null}
    </div>
  );
}
