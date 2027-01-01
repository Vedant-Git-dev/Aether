import { assetUrl } from "../lib/assets.js";
import Icon from "./Icon.jsx";
import { useTheme } from "../hooks/useTheme.js";

export default function Topbar({ title, onMenu, onRefresh, loading }) {
  const { theme, toggle } = useTheme();
  const themeLabel = theme === "dark" ? "Switch to light theme" : "Switch to dark theme";
  const iconBtn = "grid size-10 shrink-0 place-items-center rounded-md hover:bg-subtle disabled:opacity-40";
  return (
    <header className="mb-4 flex items-center gap-1">
      <button type="button" onClick={onMenu} aria-label="Open navigation"
        className="mr-1 flex h-11 shrink-0 items-center gap-1 min-[901px]:hidden">
        <img src={assetUrl("aether-mark.svg")} alt="Aether" className="size-7" />
        <Icon name="chevron" className="size-4" />
      </button>
      <h1 data-testid="page-title" className="mr-auto text-lg font-semibold leading-tight tracking-tight sm:text-[26px]">
        {title}
      </h1>
      {onRefresh && (
        <button type="button" onClick={onRefresh} disabled={loading}
          aria-label="Refresh the data on this page" title="Refresh" className={iconBtn}>
          <Icon name="refresh" className="size-5" />
        </button>
      )}
      <button type="button" onClick={toggle} aria-label={themeLabel} title={themeLabel} className={iconBtn}>
        <Icon name={theme === "dark" ? "sun" : "moon"} className="size-5" />
      </button>
    </header>
  );
}
