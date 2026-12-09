// App shell: sidebar + topbar + the routed page. Private pages render only
// while the vault says it is available; everything else gets one plain
// connection state instead of the last page's data.
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useData } from "./store.jsx";
import BottomNav from "./components/BottomNav.jsx";
import Sidebar from "./components/Sidebar.jsx";
import SettingsVaultAccess from "./components/SettingsVaultAccess.jsx";
import Topbar from "./components/Topbar.jsx";
import VaultState from "./components/VaultState.jsx";
import { useHashRoute } from "./hooks/useHashRoute.js";
import { abortPageReads, currentGeneration, hasToken } from "./lib/api.js";
import SettingsPage from "./pages/Settings.jsx";
import ActivityPage from "./pages/Activity.jsx";
import TracesPage from "./pages/Traces.jsx";
import AuditPage from "./pages/Audit.jsx";
import TasksPage from "./pages/Tasks.jsx";
import AlertsPage from "./pages/Alerts.jsx";
import MemoryPage from "./pages/Memory.jsx";
import PolicyPage from "./pages/Policy.jsx";
import AppsPage from "./pages/Apps.jsx";
import ContactsPage from "./pages/Contacts.jsx";

const COLLAPSE_KEY = "aether_sidebar_collapsed";

const PAGES = {
  activity: { title: "Live Activity", el: ActivityPage },
  tasks: { title: "Tasks", el: TasksPage },
  alerts: { title: "Alerts", el: AlertsPage },
  memory: { title: "Memory & Context", el: MemoryPage },
  audit: { title: "Audit Log", el: AuditPage },
  traces: { title: "Decision Traces", el: TracesPage },
  policy: { title: "Authorization & Policies", el: PolicyPage },
  apps: { title: "Apps & Permissions", el: AppsPage },
  contacts: { title: "Contacts", el: ContactsPage },
  settings: { title: "Settings", el: SettingsPage },
  vault: { title: "Vault access", el: SettingsVaultAccess },
};

export default function App() {
  const route = useHashRoute(Object.keys(PAGES));
  const { refreshPage, vault, retryVault } = useData();
  const [collapsed, setCollapsed] = useState(() => {
    try {
      const saved = localStorage.getItem(COLLAPSE_KEY);
      return saved === "1";
    } catch {
      return false;
    }
  });
  const [navOpen, setNavOpen] = useState(false);
  const [pageRevision, setPageRevision] = useState(0);
  const firstRoute = useRef(true);
  const opener = useRef(null);

  const { title, el: Page } = PAGES[route];
  const showPage = route === "settings" || route === "vault" || vault.state === "available";
  const generation = currentGeneration();
  const pageKey = route === "settings" && !hasToken() ? "sign-in" : generation;

  useLayoutEffect(() => abortPageReads, [route, pageRevision]);

  useEffect(() => {
    if (vault.state === "available") refreshPage(route);
  }, [generation, refreshPage, route, vault.state]);

  useEffect(() => {
    if (!hasToken() && !location.hash) location.hash = "#/settings";
  }, []);

  useEffect(() => {
    document.title = `Aether — ${title}`;
    if (firstRoute.current) {
      firstRoute.current = false;
      return;
    }
    const heading = document.querySelector('[data-testid="page-title"]');
    if (heading) heading.focus({ preventScroll: true });
  }, [title]);

  const openNav = (event) => {
    const id = event.currentTarget.getAttribute("data-testid");
    opener.current = id ? `[data-testid="${id}"]` : null;
    setNavOpen(true);
  };

  const closeNav = (restore = true) => {
    setNavOpen(false);
    if (!restore) return;
    requestAnimationFrame(() => {
      const target = opener.current ? document.querySelector(opener.current) : null;
      (target || document.querySelector('[data-testid="nav-menu"]'))?.focus();
    });
  };

  useEffect(() => {
    if (!navOpen) return;
    document.querySelector("#aether-nav-drawer a")?.focus();
  }, [navOpen]);

  useEffect(() => {
    const onKey = (e) => {
      if (!navOpen) return;
      if (e.key === "Escape") closeNav();
      if (e.key !== "Tab") return;
      const links = document.querySelectorAll("#aether-nav-drawer a");
      const edge = e.shiftKey ? links[0] : links[links.length - 1];
      if (document.activeElement === edge) {
        e.preventDefault();
        (e.shiftKey ? links[links.length - 1] : links[0])?.focus();
      }
    };
    const mq = window.matchMedia("(min-width: 901px)");
    const onMq = (e) => {
      if (e.matches && navOpen) {
        closeNav(false);
        document.querySelector('#aether-nav-drawer [aria-current="page"]')?.focus();
      }
    };
    document.addEventListener("keydown", onKey);
    mq.addEventListener("change", onMq);
    return () => {
      document.removeEventListener("keydown", onKey);
      mq.removeEventListener("change", onMq);
    };
  }, [navOpen]);

  const toggleCollapse = () => setCollapsed((c) => {
    const next = !c;
    try { localStorage.setItem(COLLAPSE_KEY, next ? "1" : "0"); } catch { /* private mode */ }
    return next;
  });

  return (
    <div className="flex min-h-dvh">
      {navOpen && (
        <div
          className="fixed inset-0 z-30 bg-black/40 min-[901px]:hidden"
          onClick={() => closeNav()}
          aria-hidden="true"
        />
      )}
      <Sidebar
        page={route}
        collapsed={collapsed}
        navOpen={navOpen}
        onCollapse={toggleCollapse}
        onNavigate={(destination) => closeNav(destination === route)}
      />
      <div inert={navOpen} className="flex min-w-0 flex-1 flex-col">
        <Topbar
          title={title}
          navOpen={navOpen}
          onMenu={openNav}
          onRefresh={() => {
            if (["activity", "audit", "traces"].includes(route)) refreshPage(route);
            else setPageRevision((revision) => revision + 1);
          }}
        />
        <main
          data-testid="page"
          className={`mx-auto w-full flex-1 px-4 pb-[calc(7rem+env(safe-area-inset-bottom))] pt-6 min-[901px]:px-7 min-[901px]:pb-14 ${
            route === "settings" ? "max-w-none" : "max-w-[1440px]"
          }`}
        >
          {route === "vault" ? (
            <SettingsVaultAccess
              key={`${pageKey}:${pageRevision}`}
              signedIn={vault.state === "available" && hasToken()}
              onChanged={retryVault}
            />
          ) : showPage ? (
            <Page key={`${pageKey}:${pageRevision}`} />
          ) : (
            <VaultState
              state={vault.state}
              loadingTitle={vault.loadingRoute === `#/${route}` ? title : null}
              onRetry={retryVault}
            />
          )}
        </main>
      </div>
      {!navOpen && <BottomNav page={route} onMore={openNav} />}
    </div>
  );
}
