import { useEffect, useState } from "react";
import { Loading } from "./components/ui.jsx";
import { useData } from "./store.jsx";
import Sidebar from "./components/Sidebar.jsx";
import Topbar from "./components/Topbar.jsx";
import { useHashRoute } from "./hooks/useHashRoute.js";
import { hasToken } from "./lib/api.js";
import SettingsPage from "./pages/Settings.jsx";
import ActivityPage from "./pages/Activity.jsx";
import TracesPage from "./pages/Traces.jsx";
import AuditPage from "./pages/Audit.jsx";
import TasksPage from "./pages/Tasks.jsx";
import AlertsPage from "./pages/Alerts.jsx";
import MemoryPage from "./pages/Memory.jsx";
import FilesPage from "./pages/Files.jsx";
import PolicyPage from "./pages/Policy.jsx";
import AppsPage from "./pages/Apps.jsx";
import ContactsPage from "./pages/Contacts.jsx";

const activityTabs = { activity: "Feed", audit: "Audit log", traces: "Decisions" };

const PAGES = {
  activity: { tabs: activityTabs, title: "Live Activity", el: ActivityPage },
  tasks: {
    title: "Tasks", el: TasksPage,
    tabs: {
      approvals: "Approvals", work: "Ongoing work", review: "Review",
      scheduled: "Scheduled", background: "Background", responsibilities: "Responsibilities",
    },
  },
  alerts: { title: "Alerts", el: AlertsPage },
  memory: {
    title: "Memory & Context", el: MemoryPage,
    tabs: { items: "Items", profile: "Profile & promises", people: "People", controls: "Privacy" },
  },
  files: { title: "Files & Media", el: FilesPage },
  audit: { tabs: activityTabs, title: "Audit Log", el: AuditPage },
  traces: { tabs: activityTabs, title: "Decision Traces", el: TracesPage },
  policy: { title: "Authorization & Policies", el: PolicyPage },
  apps: { tabs: { services: "Apps", chats: "Chat channels" }, title: "Apps & Permissions", el: AppsPage },
  contacts: { title: "Contacts", el: ContactsPage },
  settings: { title: "Settings", el: SettingsPage },
};

export default function App() {
  const { route, tab } = useHashRoute(PAGES);
  const {
    events, audit, approvals, traces, loading, errors,
    refreshApprovals, refreshEvents, refreshAudit, refreshTraces,
  } = useData();
  const { title, el: Page, tabs } = PAGES[route];
  const section = tabs === activityTabs ? "activity" : route;
  const active = tabs === activityTabs ? route : tab;
  const [navOpen, setNavOpen] = useState(false);
  const refresh = hasToken() && {
    activity: refreshEvents,
    audit: refreshAudit,
    traces: refreshTraces,
    tasks: tab === "approvals" ? refreshApprovals : null,
  }[route];
  const rows = { activity: events, tasks: approvals, audit: audit.entries, traces }[route];
  const awaitingRows = refresh && !rows.length && loading[route] !== false;
  const error = refresh && errors[route];

  useEffect(() => {
    setNavOpen(false);
    window.scrollTo(0, 0);
    if (refresh) refresh();
  }, [route, tab, refresh]);

  // no token and no destination — start at settings, same as before
  useEffect(() => {
    if (!hasToken() && !location.hash) location.hash = "#/settings";
  }, []);

  useEffect(() => {
    document.title = `Aether — ${title}`;
  }, [title]);

  // Escape closes the drawer; widening past the mobile breakpoint closes it
  useEffect(() => {
    const onKey = (e) => { if (e.key === "Escape") setNavOpen(false); };
    const mq = window.matchMedia("(min-width: 901px)");
    const onMq = (e) => { if (e.matches) setNavOpen(false); };
    document.addEventListener("keydown", onKey);
    mq.addEventListener("change", onMq);
    return () => {
      document.removeEventListener("keydown", onKey);
      mq.removeEventListener("change", onMq);
    };
  }, []);

  return (
    <div className="flex min-h-screen">
      {navOpen && <div className="fixed inset-0 z-30 bg-black/40 min-[901px]:hidden"
        onClick={() => setNavOpen(false)} aria-hidden="true" />}
      <Sidebar page={section} navOpen={navOpen} onNavigate={() => setNavOpen(false)} />
      <main data-testid="page" inert={navOpen} className="mx-auto min-w-0 max-w-[1320px] flex-1 px-4 pb-14 pt-5 sm:px-8 sm:pt-7 xl:px-10">
        <Topbar title={title} onMenu={() => setNavOpen(true)}
          onRefresh={refresh} loading={loading[route]} />
        {tabs && hasToken() && <Sections route={route} active={active} />}
        {error && <p role="alert" className="mb-4 text-danger">{error}</p>}
        {awaitingRows && <Loading />}
        {!awaitingRows && (!error || rows.length > 0) && (
          <Page key={route === "settings" ? route : active} tab={tab} />
        )}
      </main>
    </div>
  );
}

function Sections({ route, active }) {
  const { tabs, title } = PAGES[route];
  const entries = Object.entries(tabs);
  const long = entries.length > 3;
  const href = key => tabs === activityTabs ? `#/${key}` : `#/${route}/${key}`;

  return (
    <>
      {long && (
        <select aria-label={`${title} section`} className="aether-field mb-4 w-full px-3 sm:hidden"
          value={active} onChange={e => { location.hash = href(e.target.value); }}>
          {entries.map(([key, label]) => <option key={key} value={key}>{label}</option>)}
        </select>
      )}
      <nav aria-label={title} className={long ? "section-tabs long" : "section-tabs"}>
        {entries.map(([key, label]) => (
          <a key={key} aria-current={active === key ? "page" : undefined} href={href(key)}>{label}</a>
        ))}
      </nav>
    </>
  );
}
