// Compact primary navigation on phones. Everything else stays in the drawer,
// so no route or action disappears when the sidebar is off screen.
import { useEffect, useState } from "react";
import Icon from "./Icon.jsx";

const ITEMS = [
  ["activity", "Live"],
  ["tasks", "Tasks"],
  ["alerts", "Alerts"],
  ["memory", "Memory"],
];

export default function BottomNav({ page, onMore }) {
  const [keyboardOpen, setKeyboardOpen] = useState(false);
  useEffect(() => {
    const viewport = window.visualViewport;
    if (!viewport) return;
    const measure = () => {
      const editing = document.activeElement?.matches("input, textarea, [contenteditable=true]");
      setKeyboardOpen(Boolean(editing && viewport.scale === 1 && window.innerHeight - viewport.height > 120));
    };
    measure();
    viewport.addEventListener("resize", measure);
    document.addEventListener("focusin", measure);
    document.addEventListener("focusout", measure);
    return () => {
      viewport.removeEventListener("resize", measure);
      document.removeEventListener("focusin", measure);
      document.removeEventListener("focusout", measure);
    };
  }, []);
  if (keyboardOpen) return null;

  const item = "flex min-h-14 min-w-11 flex-1 flex-col items-center justify-center gap-0.5 text-[10.5px]";
  return (
    <nav
      data-testid="bottom-nav"
      aria-label="Primary navigation"
      className="aether-bottom-nav fixed inset-x-0 bottom-0 z-40 border-t border-[var(--aether-hairline)] bg-[var(--aether-rail)] min-[901px]:hidden"
    >
      <div className="mx-auto flex max-w-lg items-stretch px-1">
        {ITEMS.map(([id, label]) => {
          const active = page === id;
          return (
            <a
              key={id}
              href={`#/${id}`}
              data-testid={`bottom-nav-${id}`}
              aria-current={active ? "page" : undefined}
              className={`${item} ${active ? "text-accent" : "text-ink-3 hover:text-ink"}`}
            >
              <Icon name={id} className="h-5 w-5" />
              <span>{label}</span>
            </a>
          );
        })}
        <button
          type="button"
          data-testid="bottom-nav-more"
          onClick={onMore}
          aria-label="Open all navigation"
          className={`${item} text-ink-3 hover:text-ink`}
        >
          <Icon name="menu" className="h-5 w-5" />
          <span>More</span>
        </button>
      </div>
    </nav>
  );
}
