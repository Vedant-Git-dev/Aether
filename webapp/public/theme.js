/* Apply the saved (or system) theme before first paint so nothing flashes.
   A classic blocking script on purpose: module scripts are deferred and would
   run after paint. Kept external so the packaged shell can serve a policy
   that forbids inline script. */
(function () {
  try {
    var pref = localStorage.getItem("aether_theme");
    if (pref !== "light" && pref !== "dark" && pref !== "system") pref = "system";
    var t =
      pref === "system"
        ? matchMedia("(prefers-color-scheme: dark)").matches
          ? "dark"
          : "light"
        : pref;
    document.documentElement.dataset.theme = t;
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.content = t === "dark" ? "#121316" : "#f6f6f8";
  } catch (e) {
    document.documentElement.dataset.theme = "light";
  }
})();