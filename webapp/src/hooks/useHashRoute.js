import { useSyncExternalStore } from "react";

function subscribe(update) {
  window.addEventListener("hashchange", update);
  return () => window.removeEventListener("hashchange", update);
}

export function useHashRoute(pages) {
  const hash = useSyncExternalStore(subscribe, () => location.hash);
  const [, page, section] = hash.split("/");
  const route = Object.hasOwn(pages, page) ? page : "activity";
  const tabs = pages[route].tabs;
  const tab = tabs && !Object.hasOwn(tabs, section) ? Object.keys(tabs)[0] : section;
  return { route, tab };
}
