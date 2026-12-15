/* Run in the head so a saved theme is applied before the first paint. */
(() => {
  "use strict";
  const key = "agent-coord.theme";
  const themeColors = {light: "#f5f5f4", dark: "#121215"};
  const normalize = value => ["light", "dark"].includes(value) ? value : "system";
  const media = window.matchMedia("(prefers-color-scheme: dark)");
  let preference = "system";
  try { preference = normalize(window.localStorage.getItem(key)); } catch { /* Storage is optional. */ }

  // The private launcher and the remote workspace share a hostname across
  // ports. Only read presentation hints. They confer no access or identity.
  function displayPreference() {
    try {
      const cookies = (document.cookie || "").split(/;\s*/);
      const choice = cookies.find(item => item.startsWith("app_display="))?.split("=")[1];
      if (choice === "standard" || choice === "eink") return choice;
      if (cookies.includes("app_reader=1")) return "eink";
    } catch { /* Cookies can be unavailable. */ }
    return "auto";
  }

  let reader = false;
  function apply() {
    const theme = reader ? "light" : preference === "system" ? (media.matches ? "dark" : "light") : preference;
    document.documentElement.dataset.theme = theme;
    document.documentElement.style.colorScheme = theme;
    if (typeof document.querySelector === "function") {
      const meta = document.querySelector('meta[name="theme-color"]');
      if (meta) meta.setAttribute("content", themeColors[theme]);
    }
    document.querySelectorAll("[data-theme-select]").forEach(select => { select.value = preference; });
  }
  const palma = /^(?:BOOX[ -]?)?Palma(?:[ -]?2(?:[ -]?Pro)?)?$/i;
  function detectDisplay() {
    const choice = displayPreference();
    const browser = window.navigator;
    const device = browser?.userAgentData;
    const model = browser?.userAgent?.match(/Android [^;]+;\s*([^;)]+?)(?: Build\/|[;)])/)?.[1];
    reader = choice === "eink" || (choice === "auto" && palma.test(model));
    if (reader) document.documentElement.dataset.display = "eink";
    else delete document.documentElement.dataset.display;
    apply();
    // A direct visit can precede the first launcher visit. Only request the
    // model on Android and never transmit or persist the result.
    if (!reader && choice === "auto" && device?.platform === "Android" && device.getHighEntropyValues) {
      device.getHighEntropyValues(["model"]).then(result => {
        if (displayPreference() === "auto" && palma.test(result.model)) {
          reader = true;
          document.documentElement.dataset.display = "eink";
          apply();
        }
      }).catch(() => {});
    }
  }
  detectDisplay();
  window.addEventListener("pageshow", event => { if (event.persisted) detectDisplay(); });
  media.addEventListener("change", apply);
  window.addEventListener("storage", event => {
    if (event.key !== key && event.key !== null) return;
    // Ignore sessionStorage events; native windows also forward local preferences.
    if (event.storageArea && event.storageArea !== window.localStorage) return;
    preference = normalize(event.newValue);
    apply();
  });
  document.addEventListener("DOMContentLoaded", () => {
    apply();
    document.querySelectorAll("[data-theme-select]").forEach(select => {
      select.addEventListener("change", () => {
        preference = normalize(select.value);
        try { window.localStorage.setItem(key, preference); } catch { /* Keep the choice for this page. */ }
        apply();
      });
    });
  }, {once: true});
})();
