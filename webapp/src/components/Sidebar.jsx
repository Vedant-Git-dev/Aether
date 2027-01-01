import { assetUrl } from "../lib/assets.js";
import Icon from "./Icon.jsx";

const groups = [
  { activity: "Activity", tasks: "Tasks", alerts: "Alerts" },
  { memory: "Memory", files: "Files", contacts: "Contacts" },
  { apps: "Apps", policy: "Policies", settings: "Settings" },
];

export default function Sidebar({ page, navOpen, onNavigate }) {
  return (
    <aside className={`aether-chrome fixed inset-y-0 left-0 z-40 w-52 shrink-0 flex-col overflow-y-auto px-3
      min-[901px]:sticky min-[901px]:top-0 min-[901px]:flex min-[901px]:h-dvh
      ${navOpen ? "flex" : "hidden"}`}>
      <div className="flex h-[76px] shrink-0 items-center gap-3 px-3 text-[22px] font-semibold tracking-tight">
        <img src={assetUrl("aether-mark.svg")} alt="" className="size-8" />
        Aether
        <button type="button" aria-label="Close navigation" onClick={onNavigate}
          className="ml-auto p-2 min-[901px]:hidden"><Icon name="x" className="size-5" /></button>
      </div>
      <nav aria-label="Primary" className="divide-y divide-line">
        {groups.map(group => (
          <div key={Object.keys(group)[0]} className="space-y-1 py-4 first:pt-0">
            {Object.entries(group).map(([id, label]) => (
              <a key={id} href={`#/${id}`} onClick={onNavigate}
                aria-current={page === id ? "page" : undefined}
                className={`flex h-10 items-center gap-3 rounded px-3 text-sm
                  ${page === id ? "aether-nav-active font-medium" : "hover:bg-line"}`}>
                <Icon name={id === "files" ? "docs" : id} className="size-[18px]" />
                {label}
              </a>
            ))}
          </div>
        ))}
      </nav>
    </aside>
  );
}
