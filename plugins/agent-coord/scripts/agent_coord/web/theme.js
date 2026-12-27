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

// Share the existing before-paint entry point across workspace and auxiliary pages.
// Run before the workspace loader. Only a local choice can start a pause.
// Receipts travel to the Mac for inspection and push delivery, never back.
(() => {
  "use strict";
  if (!window.location) return;
  const key = "agent-coord.device-pause";
  const pending = key + ".receipts";
  const root = document.documentElement;
  function read(name) {
    try { return JSON.parse(localStorage.getItem(name)); } catch { return null; }
  }
  function active() {
    const value = read(key), now = Date.now();
    if (!value) return null;
    const {started_ms: start, until_ms: until} = value;
    if (Object.keys(value).length === 2 && Number.isSafeInteger(start) && Number.isSafeInteger(until) && start <= now && now < until &&
        [15, 30, 60, 120, 480].includes((until - start) / 60000)) return value;
    try { localStorage.removeItem(key); } catch { /* Inaccessible storage means open. */ }
    return null;
  }

  // Keep a bounded queue over navigation, disconnection and runtime restarts.
  function receipts() {
    const records = read(pending);
    return Array.isArray(records) ? records.filter(item => Number.isSafeInteger(item?.started_ms)) : [];
  }
  function record(interval, end) {
    const records = receipts().filter(item => item.started_ms !== interval.started_ms);
    records.push({...interval, ended_ms: end});
    try { localStorage.setItem(pending, JSON.stringify(records.slice(-20))); }
    catch { /* Quota errors must never prevent resuming. */ }
  }
  let sending = false;
  async function deliver() {
    if (sending || !receipts().length) return;
    sending = true;
    try {
      const config = await fetch("/api/browser/config", {cache: "no-store"});
      if (!config.ok) return;
      const {token} = await config.json();
      for (const item of receipts()) {
        const response = await fetch("/api/browser/diagnostics/device-pauses", {
          method: "POST", keepalive: true, body: JSON.stringify(item),
          headers: {"Content-Type": "application/json", "X-Agent-Coord-Token": token},
        });
        if (!response.ok && response.status !== 400) return;
        const remaining = receipts().filter(other =>
          other.started_ms !== item.started_ms || other.ended_ms !== item.ended_ms);
        if (remaining.length) localStorage.setItem(pending, JSON.stringify(remaining));
        else localStorage.removeItem(pending);
      }
    } catch { /* Retry on the next load, foreground or reconnect. */ }
    finally { sending = false; }
  }

  if (location.pathname === "/settings") {
    document.addEventListener("DOMContentLoaded", () => {
      const choice = document.getElementById("pause-duration");
      if (!choice) return;
      choice.value = "";
      choice.addEventListener("change", event => {
        const minutes = Number(choice.value);
        choice.value = "";
        if (!event.isTrusted || !minutes || active()) return;
        const start = Date.now();
        const interval = {started_ms: start, until_ms: start + minutes * 60000};
        try {
          localStorage.setItem(key, JSON.stringify(interval));
        } catch {
          choice.dispatchEvent(new Event("pause-storage-error"));
          return;
        }
        record(interval, interval.until_ms);
        // An embedded settings change reaches its parent via the storage event.
        if (window === window.top) reconcile();
      });
    });
  }

  const initial = active();
  if (initial) {
    root.dataset.devicePaused = "true";
    root.hidden = true;
  }
  if (window !== window.top) return;
  let timer;
  function reconcile() {
    const interval = active();
    if (interval?.started_ms !== initial?.started_ms || interval?.until_ms !== initial?.until_ms) {
      // Tear down existing event streams, pane documents, shortcuts and read
      // receipts. Keep the exact URL, including any incoming conversation link.
      if (interval) root.dataset.devicePaused = "true";
      root.hidden = true;
      location.reload();
      return;
    }
    if (!interval) return;
    clearTimeout(timer);
    timer = setTimeout(reconcile, Math.max(0, interval.until_ms - Date.now()));
    const until = new Date(interval.until_ms);
    const time = until.toLocaleTimeString(undefined, {hour: "numeric", minute: "2-digit"});
    const day = until.toDateString() === new Date().toDateString() ? "" : "tomorrow at ";
    const heading = document.querySelector("body > h1[data-pause]") || document.createElement("h1");
    heading.dataset.pause = "";
    heading.textContent = "Paused until " + day + time;
    document.title = "Ribbon Field · " + heading.textContent;
    if (heading.isConnected) return;
    const resume = document.createElement("button");
    resume.className = "primary";
    resume.textContent = "Resume now";
    resume.onclick = () => {
      if (active()?.started_ms === interval.started_ms) {
        localStorage.removeItem(key);
        record(interval, Math.min(Date.now(), interval.until_ms));
      }
      reconcile();
    };
    document.body.replaceChildren(heading, resume);
    root.hidden = false;
  }
  window.addEventListener("storage", event => {
    if (event.key === key || event.key === null) reconcile();
  });
  window.addEventListener("online", deliver);
  window.addEventListener("pageshow", event => { if (event.persisted) reconcile(); });
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) { reconcile(); deliver(); }
  });
  // Remove paused page content before deferred auxiliary scripts mount.
  if (document.readyState === "loading") {
    document.addEventListener("readystatechange", reconcile, {once: true});
  } else reconcile();
  deliver();
})();
