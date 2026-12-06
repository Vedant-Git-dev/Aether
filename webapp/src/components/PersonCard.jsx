// One resolved person: identity, linked handles in plain text, latest note.
import { Card } from "./ui.jsx";
import { fmtTime } from "../lib/format.js";
import { appLabel, humanize, isOpaqueTelegramId, paramRows } from "../lib/describe.js";

export default function PersonCard({ person }) {
  const note = person.latest_note ? person.latest_note.payload || {} : null;
  const visibleHandles = (person.handles || []).filter(
    (hd) => !isOpaqueTelegramId(hd.handle, { platform: hd.platform }),
  );
  const displayName = isOpaqueTelegramId(person.display_name, { platform: "telegram" })
    ? "Telegram user"
    : person.display_name;

  return (
    <Card className="p-5">
      <div className="flex items-baseline justify-between gap-3">
        <span className="text-[13px] font-medium text-ink">{displayName}</span>
        <span className="shrink-0 text-[11px] tabular-nums text-ink-3">
          {Math.round(person.confidence * 100)}% match
        </span>
      </div>
      <div className="mt-2 text-[11.5px] leading-relaxed text-ink-2">
        {visibleHandles.map((hd) => `${appLabel(hd.platform)}: ${hd.handle}`).join(" · ")}
      </div>
      {person.latest_note && (
        <div className="mt-3 border-t border-[var(--aether-hairline)] pt-3">
          <div className="mb-1 text-[11.5px] text-ink-3">
            Latest note · {fmtTime(person.latest_note.at)}
          </div>
          <div className="text-xs whitespace-pre-wrap text-ink-2">
            {note.note ? (
              <>
                {note.kind && note.kind !== "general" ? (
                  <span className="text-ink-3">{humanize(note.kind)} — </span>
                ) : null}
                {note.note}
              </>
            ) : (
              paramRows(note).map(([k, v]) => `${k} ${v}`).join(" · ")
            )}
          </div>
        </div>
      )}
    </Card>
  );
}
