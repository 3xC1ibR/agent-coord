/* One recorder per top-level window. Pane documents borrow its submission context. */
(function (root) {
  "use strict";
  // Where a deliberate navigation began, matched from the most specific container.
  const SURFACES = [
    ["#thread-hover", "hover-card"], ["#asks-dialog", "decisions"], ["#roll-up-bar", "roll-up"],
    ["#sessions, #sidebar", "sidebar"], ["#conversation-results", "search"],
    ["#working-set-overview", "working-set"], ["#thread-list-overview", "list"], ["#atlas-overview", "atlas"], ["#overview", "cards"],
    ["#conversation-tabs", "tabs"], ["#dispatcher-workspace, #dispatcher-dock, #dispatcher-empty, #send-work-dock", "dispatcher"],
    ["#agent-tree-panel", "agent-tree"], ["#thread-panes", "panes"], ["#conversation", "conversation"],
    ["#project-navigation, .views-bar", "projects"],
  ];
  function surfaceOf(event) {
    if (event.type === "keydown" && (event.metaKey || event.ctrlKey || event.altKey)) return "shortcut";
    for (const [selector, surface] of SURFACES) if (event.target?.closest?.(selector)) return surface;
    return "other";
  }
  /* The form factor of this client, as two enumerated words and nothing that identifies a device.
     The server cannot classify it: iPadOS sends a Macintosh User-Agent, in Safari and when installed,
     so an iPad is told from a Mac by its touch screen. `view` is the top-level window. */
  function clientDevice(view = root) {
    const agent = view.navigator || {};
    const identity = String(agent.userAgent || ""), platform = String(agent.platform || "");
    if (view.agentCoordDesktop) return {device_class: "mac_app", display_mode: "native"};
    const mac = /Macintosh|MacIntel/i.test(identity) || /Macintosh|MacIntel/i.test(platform);
    const touch = Number(agent.maxTouchPoints) > 1;
    const device_class = /iPad/i.test(identity) || /iPad/i.test(platform) || mac && touch ? "ipad"
      : /iPhone|iPod/i.test(identity) || /iPhone|iPod/i.test(platform) ? "iphone"
      : mac ? "mac_browser" : "other";
    let standalone = agent.standalone === true;
    try { standalone ||= view.matchMedia?.("(display-mode: standalone)").matches === true; } catch { /* Not a browser window. */ }
    return {device_class, display_mode: standalone ? "pwa" : "browser"};
  }
  const DEVICE_HEADERS = {device_class: "X-Ribbon-Device-Class", display_mode: "X-Ribbon-Display-Mode"};
  /* Request headers that report the client device on every change a person makes. */
  function deviceHeaders(device) {
    const headers = {};
    for (const [field, name] of Object.entries(DEVICE_HEADERS)) if (device?.[field]) headers[name] = device[field];
    return headers;
  }
  class VisitRecorder {
    constructor({windowId, send, now = () => Date.now() / 1000, uuid = () => root.crypto.randomUUID(), limit = 80}) {
      Object.assign(this, {windowId, send, now, uuid, limit});
      this.enabled = false; this.foreground = false; this.thread = null;
      this.current = null; this.queue = []; this.pending = null; this.intent = 0;
      this.intentSurface = null; this.navigationSurface = null;
    }
    markIntent(surface = null) { this.intent = this.now() + 1; this.intentSurface = surface; }
    source() {
      const deliberate = this.intent > this.now(); this.intent = 0;
      // Each deliberate selection replaces the surface its visit will report.
      if (deliberate) this.navigationSurface = this.intentSurface;
      return deliberate ? "navigation" : "programmatic";
    }
    select(thread, source = "programmatic") {
      thread = thread && thread !== "new-session" ? thread : null;
      if (thread !== this.thread) this.end();
      this.thread = thread;
      this.start(source);
    }
    interact(thread, source = "focus") { this.select(thread, source); }
    setForeground(value) {
      this.foreground = !!value;
      if (!this.foreground) this.end();
    }
    setEnabled(value) {
      const previous = this.enabled;
      if (!value) this.end();
      this.enabled = !!value;
      if (this.enabled && !previous) this.start("programmatic");
    }
    start(source) {
      if (!this.enabled || !this.foreground || !this.thread) return;
      if (this.current) {
        const deliberate = source === "navigation" || source === "focus";
        const observing = this.current.source === "restore" || this.current.source === "programmatic";
        if (!deliberate || !observing) return;
        this.end();
      }
      this.current = {visit_id: this.uuid(), thread_id: this.thread, source};
      if (source === "navigation") {
        if (this.navigationSurface) this.current.surface = this.navigationSurface;
        this.navigationSurface = null;
      }
      this.enqueue("visit_started", this.current);
    }
    end() {
      if (!this.current) return;
      this.enqueue("visit_ended", this.current); this.current = null;
    }
    enqueue(kind, visit) {
      this.queue.push({...visit, kind, window_id: this.windowId, event_id: this.uuid(), occurred_at: this.now()});
      if (this.queue.length > this.limit) this.queue.splice(0, this.queue.length - this.limit);
    }
    submission(thread, body) {
      // The same body keeps the same event ID through transport retries.
      const deliberate = this.current?.source === "navigation" || this.current?.source === "focus";
      body.activity ||= {event_id: this.uuid(), visit_id: deliberate && this.current?.thread_id === thread ? this.current.visit_id : null,
        window_id: this.windowId};
      return body;
    }
    clear() { this.queue = []; this.current = null; this.intentSurface = this.navigationSurface = null; }
    async flush({keepalive = false} = {}) {
      if (!this.queue.length || this.pending && !keepalive) return this.pending;
      const send = async batch => {
        try {
          await this.send(batch, {keepalive});
          const confirmed = new Set(batch.map(event => event.event_id));
          this.queue = this.queue.filter(event => !confirmed.has(event.event_id));
        } catch { /* Retry unconfirmed observations on the next flush with their original event IDs. */ }
      };
      if (keepalive) {
        // A normal fetch or an outstanding Web Lock can be cancelled at page
        // exit. Register every unconfirmed observation before the document dies.
        const transfers = [];
        for (let i = 0; i < this.queue.length; i += 40) transfers.push(send(this.queue.slice(i, i + 40)));
        return Promise.all(transfers);
      }
      this.pending = send(this.queue.slice(0, 40));
      try { await this.pending; } finally { this.pending = null; }
    }
  }
  function bind({window: view, document: doc, state, api}) {
    if (state.paneMode) return view.parent.agentCoordActivity;
    const recorder = new VisitRecorder({windowId: state.sourceWindowId,
      send: (events, options) => api("activity/events", {events}, options)});
    view.agentCoordActivity = recorder;
    const foreground = () => !doc.hidden && doc.hasFocus() && !doc.querySelector("dialog[open]");
    const selected = () => view.agentCoordPanes?.active ? view.agentCoordPanes.selected : state.selected;
    let wasAway = false, stopped = false;
    recorder.setForeground(foreground());
    const interact = event => {
      if (!event.isTrusted) return;
      recorder.markIntent(surfaceOf(event));
      // Let navigation handlers choose their destination before observing it.
      const inConversation = !!event.target.closest?.("#conversation, #thread-panes");
      const inSingleConversation = !!event.target.closest?.("#conversation");
      queueMicrotask(() => {
        recorder.setForeground(foreground());
        if (inConversation && !(inSingleConversation && view.agentCoordPanes?.active)) recorder.interact(selected(), "focus");
      });
    };
    doc.addEventListener("pointerdown", interact, true);
    doc.addEventListener("keydown", interact, true);
    recorder.windowBlurred = () => view.setTimeout(() => {
      // Focusing a child iframe blurs window, but the top document still has focus.
      if (doc.hidden || !doc.hasFocus()) wasAway = true;
      if (!foreground()) { recorder.setForeground(false); recorder.flush(); }
    }, 0);
    recorder.windowFocused = () => {
      recorder.setForeground(foreground());
      if (wasAway && foreground()) { wasAway = false; recorder.interact(selected(), "focus"); }
      else recorder.select(selected(), "restore");
    };
    view.addEventListener("blur", recorder.windowBlurred);
    view.addEventListener("focus", recorder.windowFocused);
    doc.addEventListener("visibilitychange", () => {
      if (doc.hidden) { wasAway = true; recorder.setForeground(false); recorder.flush(); }
      else {
        recorder.setForeground(foreground());
        if (wasAway && foreground()) { wasAway = false; recorder.interact(selected(), "focus"); }
        else recorder.select(selected(), "restore");
      }
    });
    const refreshSettings = () => api("activity/settings").then(settings => recorder.setEnabled(settings.enabled)).catch(() => {});
    refreshSettings();
    let ticks = 0;
    const timer = view.setInterval(() => {
      recorder.setForeground(foreground());
      recorder.flush();
      if (++ticks % 15 === 0) refreshSettings();
    }, 2000);
    const channel = typeof view.BroadcastChannel === "function" ? new view.BroadcastChannel("ribbon-field-activity") : null;
    if (channel) channel.onmessage = ({data}) => {
      if (data?.type === "clear") recorder.clear();
      if (typeof data?.enabled === "boolean") recorder.setEnabled(data.enabled);
    };
    view.addEventListener("pagehide", () => {
      recorder.end(); recorder.flush({keepalive: true});
      view.clearInterval(timer); channel?.close(); stopped = true;
    });
    view.addEventListener("pageshow", event => { if (event.persisted && stopped) view.location.reload(); });
    return recorder;
  }
  const exports = {VisitRecorder, bind, surfaceOf, SURFACES, clientDevice, deviceHeaders, DEVICE_HEADERS};
  if (typeof module !== "undefined" && module.exports) module.exports = exports;
  else root.ActivityCollector = exports;
})(typeof globalThis !== "undefined" ? globalThis : this);
