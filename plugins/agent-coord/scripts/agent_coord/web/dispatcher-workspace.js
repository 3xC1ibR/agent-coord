(function (root) {
  "use strict";
  const routed = new Set(["queued", "sending", "accepted"]);
  const markdown = typeof module !== "undefined" && module.exports ? require("./markdown.js") : root.messageMarkdown;
  const layoutTools = typeof module !== "undefined" && module.exports ? require("./thread-panes.js").paneLayout : paneLayout;
  function preview(value) {
    const text = String(value || "");
    return markdown?.inlineText ? markdown.inlineText(text) : text;
  }
  function canDismiss(thread) {
    return thread.can_handle_response && thread.status !== "needs input" &&
      (!thread.open_ask || thread.open_ask.snoozed);
  }
  function bounds(button) {
    const {left, top, width, height} = button.getBoundingClientRect();
    return {left, top, width, height};
  }
  function stationary(button, start) {
    const current = bounds(button);
    return Object.keys(start).every(key => start[key] === current[key]);
  }
  function reachable(button) {
    const {left, top, width, height} = bounds(button);
    return width > 0 && height > 0 && button.contains(
      button.ownerDocument.elementFromPoint(left + width / 2, top + height / 2));
  }
  function scrollToRow(target) {
    target.scrollIntoView?.({block: "nearest", inline: "nearest", behavior: "instant"});
  }
  function describe(thread, handoff) {
    const state = thread.response_state, checkpoint = !thread.checkpoint_stale && thread.checkpoint;
    const completion = thread.turn_completion;
    const acknowledged = ["input", "action"].includes(state) && thread.needs_attention === false &&
      thread.unhandled_response === false && thread.can_handle_response === false &&
      !["running", "needs input"].includes(thread.status);
    const question = !thread.open_ask?.snoozed && thread.open_ask?.question;
    const stalled = thread.status === "stalled";
    let kind, label, starting = false, mark = "";
    if (question || thread.status === "needs input") {
      const review = thread.open_ask?.kind === "review";
      kind = "needs"; mark = review ? "request" : "question";
      label = review ? "Needs your review" : "Needs your answer";
    } else if (stalled) {
      // Health sets response_state to action even without a review request.
      kind = "needs"; mark = "request"; label = "Stalled";
    } else if (!acknowledged && ["input", "action", "failed", "interrupted", "reply"].includes(state)) {
      kind = "needs";
      mark = state === "failed" ? "failed" : state === "input" ? "question" : "request";
      label = ({input: "Needs your answer", action: "Needs your review", failed: "Failed", interrupted: "Interrupted", reply: "Response to check"})[state];
    } else if (state === "working" || thread.status === "running") { kind = "running"; label = "Working"; }
    else if (handoff && routed.has(handoff.state) &&
        (handoff.state !== "accepted" || !completion || completion.completed_at < handoff.createdAt)) {
      starting = true;
      kind = "running"; label = handoff.state === "queued" ? "Queued" : "Starting";
    } else if (acknowledged || completion || ["available", "update"].includes(state)) {
      kind = "results";
      if (thread.unread_result) mark = "reply";
      label = ({blocked: "Blocked", review: "Review requested", findings: "Findings", done: "Completed", update: "Update"})[
        thread.attention_reason || thread.response_classification?.choice] || "Result";
    } else { kind = "running"; label = "Waiting"; }
    const primaryLabel = label;
    if (stalled && question) label += " · Stalled";
    if (thread.browser_session === false) label += " · Read only";
    const action = (kind === "needs" || acknowledged) && checkpoint?.next_actor === "user" && checkpoint.next_action;
    const failure = state === "failed" && checkpoint?.summary;
    const summary = starting ? handoff.receipt?.body?.message
      : stalled ? question || checkpoint?.summary || thread.attention_action
      : question || (failure && action && failure !== action ? failure + " " + action : action) || checkpoint?.summary;
    return {thread, kind, label, primaryLabel, mark, unread: !!thread.unread_result,
      summary: preview(summary) || (kind === "running" ? "Waiting for the next update." : "Open the conversation to read the response."),
      time: completion?.completed_at || thread.last_work_at || 0};
  }
  class Model {
    constructor(saved = {}) {
      const strings = value => Array.isArray(value) ? value.filter(v => typeof v === "string") : [];
      this.ids = new Set(strings(saved.ids)); this.seen = new Set(strings(saved.seen));
      this.visible = strings(saved.visible); this.manual = new Set(strings(saved.manual));
      this.selected = this.visible.includes(saved.selected) ? saved.selected : null;
      this.dismissed = new Set(strings(saved.dismissed)); this.pending = new Set(strings(saved.pending));
      this.items = []; this.handoffs = new Map(); this.receipts = [];
    }
    update(threads, entries, {capacity = 1, protectedIds = [], autoOpen = true} = {}) {
      for (const entry of entries) {
        if (!entry.target || !routed.has(entry.state)) continue;
        this.ids.add(entry.target); this.handoffs.set(entry.target, entry);
        const key = entry.key + ":" + entry.target;
        if (!this.seen.has(key)) {
          this.seen.add(key); this.pending.add(entry.target); this.dismissed.delete(entry.target);
        }
      }
      this.receipts = entries.filter(e => ["pending", "routing", "creating", "failed", "uncertain", "paused"].includes(e.state));
      const available = new Map(threads.filter(t => this.ids.has(t.thread_id) && t.attention !== "archived").map(t => [t.thread_id, t]));
      this.items = [...available.values()].map(t => describe(t, this.handoffs.get(t.thread_id)));
      const byId = new Map(this.items.map(item => [item.thread.thread_id, item]));
      // While a conversation is being read or edited, background activity must
      // not rearrange its neighbours. New work is still available in the rail.
      if (!protectedIds.length) {
        this.visible = this.visible.filter(id => byId.has(id) && (byId.get(id).kind !== "results" || this.manual.has(id)));
        this.visible = this.visible.slice(0, capacity);
        for (const id of this.pending) {
          const item = byId.get(id);
          if (!item) continue; // Receipt can precede the next inventory snapshot.
          if (autoOpen && item.kind !== "results" && !this.dismissed.has(id) && !this.visible.includes(id) && this.visible.length < capacity) this.visible.push(id);
          this.pending.delete(id);
        }
      }
      return this.items;
    }
    open(id, capacity = 1) {
      this.ids.add(id); this.dismissed.delete(id); this.manual.add(id); this.pending.delete(id);
      if (!this.visible.includes(id)) {
        if (this.visible.length >= capacity) this.visible.shift();
        this.visible.push(id);
      }
    }
    remove(id) {
      this.visible = this.visible.filter(value => value !== id);
      this.manual.delete(id); this.pending.delete(id); this.dismissed.add(id);
    }
    snapshot() { return {ids: [...this.ids], seen: [...this.seen], visible: this.visible, selected: this.selected,
      manual: [...this.manual], dismissed: [...this.dismissed], pending: [...this.pending]}; }
  }
  class Workspace {
    constructor({document, view, storage, panes, fetchThread, onError, openDispatcher, dismissThread}) {
      Object.assign(this, {document, view, storage, panes, fetchThread, onError, openDispatcher, dismissThread});
      this.$ = id => document.getElementById(id); this.models = new Map(); this.threads = [];
      this.entries = []; this.active = false; this.resultLimit = 8;
      this.dismissing = new Set();
      panes.onResize = () => this.sync();
      view.addEventListener("agent-coord-pane-state", () => {
        if (this.active && !this.syncing && panes.viewId === "dispatcher:" + this.id) {
          this.render(this.model.items);
          this.save();
        }
      });
      const instruction = this.$("dispatcher-empty").querySelector?.("p");
      if (instruction) instruction.textContent = "Describe a task below. Questions, progress and results will appear here.";
      // Touch browsers can synthesize a click on a replacement node after
      // a press. An action must still be the one under the initial contact.
      document.addEventListener("pointerdown", event => {
        const button = this.active && event.target.closest?.("#dispatcher-workspace button");
        this.pressed = button && {button, start: bounds(button)};
      }, true);
      document.addEventListener("click", event => {
        const pressed = this.pressed;
        this.pressed = null;
        if (this.active && pressed && event.detail && (!pressed.button.contains(event.target) ||
            !stationary(pressed.button, pressed.start) ||
            !pressed.button.contains(document.elementFromPoint(event.clientX, event.clientY)))) {
          event.preventDefault(); event.stopImmediatePropagation();
        }
      }, true);
      this.$("dispatcher-options-toggle").onclick = () => this.options(!this.optionsOpen);
      this.$("dispatcher-projects-toggle").onclick = () => this.projects(!this.projectsOpen);
      this.$("dispatcher-mobile-conversation").onclick = () => this.$("dispatcher-expand").click();
      // Handle pane navigation before the shell's bubbling shortcut handler.
      // The shell otherwise activates a hidden tab before repositioning it.
      document.addEventListener("keydown", event => {
        if (!this.active || event.defaultPrevented || panes.viewId !== "dispatcher:" + this.id) return;
        const command = layoutTools.shortcut(event);
        if ((command !== "previous" && command !== "next") || document.querySelector("dialog[open]")) return;
        const tabs = panes.layout.tabs, index = tabs.indexOf(panes.selected);
        if (index < 0 || tabs.length < 2) return;
        event.preventDefault();
        this.focusPane(tabs[(index + (command === "next" ? 1 : -1) + tabs.length) % tabs.length]);
      }, true);
      document.addEventListener("keydown", event => {
        if (!this.active || event.key !== "Escape" || event.defaultPrevented ||
            !this.$("dispatcher-options-toggle").offsetHeight || document.querySelector("dialog[open]")) return;
        if (this.optionsOpen && this.$("composer").contains(document.activeElement)) {
          this.options(false); this.$("dispatcher-options-toggle").focus(); event.preventDefault();
        } else if (this.projectsOpen) {
          this.projects(false); this.$("dispatcher-projects-toggle").focus(); event.preventDefault();
        }
      });
      view.addEventListener("resize", () => this.sync());
      document.addEventListener("focusin", () => {
        if (this.active) view.setTimeout(() => this.sync(), 0);
      });
    }
    options(value) {
      this.optionsOpen = !!value;
      this.$("composer").classList.toggle("dispatcher-options-open", this.optionsOpen);
      this.$("dispatcher-options-toggle").setAttribute("aria-expanded", String(this.optionsOpen));
    }
    projects(value) {
      this.projectsOpen = !!value;
      this.document.body.classList.toggle("dispatcher-projects-open", this.projectsOpen);
      this.$("dispatcher-projects-toggle").setAttribute("aria-expanded", String(this.projectsOpen));
    }
    get mobile() { return this.view.matchMedia("(max-width: 800px)").matches; }
    get capacity() {
      if (this.mobile) return 1;
      const rect = this.panes.container.getBoundingClientRect();
      // Keep overflow in the rail instead of squeezing more conversations in.
      return Math.max(1, Math.min(3, Math.floor(rect.width / 360))) * Math.max(1, Math.min(2, Math.floor(rect.height / 300)));
    }
    show(id, cwd) {
      this.options(false); this.projects(false);
      this.active = true; this.id = id; this.cwd = cwd; this.entries = []; this.signature = null;
      this.activation = {}; this.receiptsReady = false;
      this.readOrigin = null;
      this.restored = new Set(); this.geometry = null; this.resultLimit = 8; this.origin = null;
      this.key = "ribbon-field.dispatcher-workspace:" + id;
      if (!this.models.has(id)) {
        let saved; try { saved = JSON.parse(this.storage?.getItem(this.key)); } catch { /* Optional view state. */ }
        this.models.set(id, new Model(saved || {}));
      }
      this.model = this.models.get(id);
      // A saved desktop layout must never cause a read on phone entry.
      this.desktopLayout = this.mobile ? this.model.visible : null;
      if (this.mobile) this.model.visible = [];
      this.document.body.classList.add("dispatcher-workspace");
      this.document.body.classList.toggle("dispatcher-has-activity", !!this.model.visible.length);
      this.$("dispatcher-workspace").hidden = false; this.$("dispatcher-empty").hidden = false;
      this.panes.container.hidden = false;
      this.panes.workspaceClose = id => this.remove(id);
      this.sync();
    }
    hide() {
      if (!this.active) return;
      this.options(false); this.projects(false);
      for (const status of this.panes.container.querySelectorAll?.(".dispatch-pane-status") || []) status.remove();
      for (const icon of this.panes.container.querySelectorAll?.(".dispatch-pane-icon") || []) icon.remove();
      for (const tab of this.panes.container.querySelectorAll?.("[data-pane-thread]") || []) {
        delete tab.dataset.dispatchOrdinal;
        if (tab.getAttribute("aria-description")?.startsWith("Phase · ")) tab.removeAttribute("aria-description");
      }
      this.document.body.classList.remove("dispatcher-has-activity");
      this.save(); this.active = false; this.panes.workspaceClose = null;
      if (this.desktopLayout) this.model.visible = this.desktopLayout;
      this.document.body.classList.remove("dispatcher-workspace");
      this.$("dispatcher-workspace").hidden = true; this.$("dispatcher-empty").hidden = true;
    }
    save() {
      if (!this.mobile && this.panes.selected) this.model.selected = this.panes.selected;
      const snapshot = this.model.snapshot();
      if (this.desktopLayout) snapshot.visible = this.desktopLayout;
      try { this.storage?.setItem(this.key, JSON.stringify(snapshot)); } catch { /* Storage is optional. */ }
    }
    update(threads, detail) {
      this.threads = threads || this.threads;
      if (this.id && detail?.work_thread?.thread_id === this.id) {
        this.entries = root.DispatchUI.handoffs(detail); this.receiptsReady = true;
        // Leave first-use geometry before measuring how much can auto-open.
        if (this.active && this.entries.length) this.document.body.classList.add("dispatcher-has-activity");
      }
      this.sync();
    }
    protectedIds() {
      return this.model.visible.filter(id => {
        const record = this.panes.records.get(id), draft = record?.api?.exportDraft();
        const activeFocused = this.document.activeElement === record?.frame ||
          (record?.element && record.element.contains?.(this.document.activeElement));
        return activeFocused || draft?.text?.trim() || draft?.images?.length ||
          record?.frame?.contentDocument?.querySelector("dialog[open]");
      });
    }
    mountPanes(threads, rect) {
      const panes = this.panes, viewId = "dispatcher:" + this.id;
      const previous = panes.layouts.get(viewId);
      const order = threads.map(thread => thread.thread_id);
      const preferred = this.opening || previous?.selected || this.model.selected;
      const selected = order.includes(preferred) ? preferred : order[0] || null;
      // The shell's tile() can activate a record during attachment, before
      // its transcript is in the document. Render with no active recipient.
      const layout = layoutTools.arrange(order, rect.width, rect.height);
      layout.order = order;
      layout.tabs = layout.groups.map(group => group.includes(selected) ? selected :
        previous?.tabs.find(id => group.includes(id)) || group[0]);
      layout.maximized = null;
      layout.selected = null;
      for (const thread of threads) panes.record(thread);
      panes.viewId = viewId;
      panes.layouts.set(viewId, layout);
      panes.active = true;
      panes.render();
      this.labelPaneTabs();
      if (!this.opening) {
        layout.selected = selected;
        if (selected) panes.position();
        panes.onFocus?.(selected, {restored: true});
      }
    }
    focusPane(id) {
      const panes = this.panes, layout = panes.layout;
      const slot = layout.groups.findIndex(group => group.includes(id));
      if (slot < 0 || this.document.querySelector("dialog[open]")) return;
      if (layout.tabs[slot] !== id || (layout.maximized != null && layout.maximized !== slot)) {
        layout.selected = null;
        layout.tabs[slot] = id;
        if (layout.maximized != null) layout.maximized = slot;
        panes.render();
        this.labelPaneTabs();
      }
      // Focusing the mounted editor lets its ordinary focusin handler select
      // the pane and send its own read. Read-only panes may have no editor.
      panes.records.get(id)?.api?.focus();
      if (panes.selected !== id) panes.focus(id);
    }
    sync() {
      if (!this.active || this.syncing) return;
      this.syncing = true;
      try {
        const threads = this.threads.filter(t => (t.project_cwd || t.cwd) === this.cwd && t.thread_id !== this.id);
        const rect = this.panes.container.getBoundingClientRect();
        const geometry = this.mobile ? "mobile" : [Math.max(1, Math.min(3, Math.floor(rect.width / 360))), Math.max(1, Math.min(2, Math.floor(rect.height / 300)))].join(":");
        const resized = this.geometry !== geometry, protectedIds = this.protectedIds();
        if (this.mobile && !this.desktopLayout) this.desktopLayout = this.model.visible.slice();
        if (!this.mobile && this.desktopLayout) {
          if (!this.model.visible.length) this.model.visible = this.desktopLayout;
          this.desktopLayout = null;
        }
        if (resized && this.model.visible.length > this.capacity) {
          const selected = (this.panes.viewId === "dispatcher:" + this.id && this.panes.selected) || this.model.selected;
          const kept = this.model.visible.slice(0, this.capacity);
          if (selected && this.model.visible.includes(selected) && !kept.includes(selected)) kept[kept.length - 1] = selected;
          this.model.visible = kept;
        }
        this.geometry = geometry;
        // Retained tiles can have a new queued assignment and an older result.
        // Wait for dispatcher receipts before deciding whether to retire them.
        const items = this.model.update(threads, this.entries, {capacity: this.capacity, autoOpen: !this.mobile,
          protectedIds: this.receiptsReady ? protectedIds : ["loading"]});
        const available = new Map(items.map(item => [item.thread.thread_id, item.thread]));
        if (this.receiptsReady) this.model.visible = this.model.visible.filter(id => available.has(id));
        const visible = this.model.visible.map(id => available.get(id)).filter(Boolean);
        const ids = visible.map(t => t.thread_id), current = this.panes.viewId === "dispatcher:" + this.id ? this.panes.layout?.order || [] : [];
        this.document.body.classList.toggle("panes-visible", !!visible.length);
        if (resized || this.panes.viewId !== "dispatcher:" + this.id || JSON.stringify(ids) !== JSON.stringify(current) || !this.panes.active) {
          this.mountPanes(visible, rect);
        }
        this.$("dispatcher-empty").hidden = !!visible.length || !!items.length || !!this.model.receipts.length;
        // A hidden empty canvas still needs a width for capacity calculation.
        this.panes.container.hidden = false;
        for (const id of ids) {
          if (this.restored.has(id)) continue;
          const record = this.panes.records.get(id), draft = this.panes.getDraft(id);
          if (record.api) { draft.scroll = record.api.exportDraft().scroll; record.api.restoreDraft(draft); }
          else record.initialDraft = draft;
          this.restored.add(id);
        }
        for (const item of items) {
          const record = this.panes.records.get(item.thread.thread_id);
          const source = record?.source || record?.frame?.contentWindow;
          if (source) this.panes.changed(source, item.thread);
        }
        this.document.body.classList.toggle("dispatcher-has-activity", !!items.length || !!this.model.receipts.length);
        if (this.opening) this.focusPane(this.opening);
        this.render(items); this.save();
      } finally { this.syncing = false; }
    }
    async open(id) {
      const dispatcher = this.id, activation = this.activation;
      try {
        let thread = this.threads.find(t => t.thread_id === id);
        if (!thread) thread = await this.fetchThread(id);
        if (!this.active || dispatcher !== this.id || activation !== this.activation || this.document.querySelector("dialog[open]")) return;
        if (thread.dispatcher && id === this.id) { this.openDispatcher(); return; }
        if (thread.attention === "archived") throw new Error("This conversation is closed. Reopen it from the overview or send a new request through the dispatcher.");
        if ((thread.project_cwd || thread.cwd) !== this.cwd) throw new Error("Open this conversation from its project overview.");
        this.readOrigin = null;
        if (this.mobile) {
          const row = this.actions?.get("open:" + id);
          const list = this.$("dispatcher-workspace");
          this.origin = row?.offsetHeight ? {id, offset: row.getBoundingClientRect().top - list.getBoundingClientRect().top} : null;
        }
        if (!this.threads.includes(thread)) this.threads = [...this.threads.filter(t => t.thread_id !== id), thread];
        this.model.open(id, this.capacity);
        this.opening = id;
        try { this.sync(); } finally { this.opening = null; }
        // Narrowing the list can push the original button out of sight.
        // Scroll its replacement after layout without refocusing the list.
        const row = this.actions?.get("open:" + id);
        if (!this.mobile && row && this.panes.selected === id) {
          scrollToRow(row);
          if (thread.unread_result) this.readOrigin = {
            id, checkpoint: thread.checkpoint?.id, completion: thread.turn_completion?.id,
            scrollTop: this.$("dispatcher-workspace").scrollTop,
          };
        }
      } catch (error) { this.onError(error); }
    }
    remove(id) {
      this.model.remove(id);
      if (this.desktopLayout) this.desktopLayout = this.desktopLayout.filter(value => value !== id);
      this.sync();
      const row = this.actions?.get("open:" + id);
      if (row && this.mobile && this.origin?.id === id) {
        const list = this.$("dispatcher-workspace");
        list.scrollTop += row.getBoundingClientRect().top - list.getBoundingClientRect().top - this.origin.offset;
      }
      this.origin = null;
      this.reveal(row || this.$("message"));
    }
    reveal(target) {
      target.focus({preventScroll: true});
      scrollToRow(target);
    }
    guardAction(button) {
      // Enter activates on keydown. Space activates on keyup, possibly
      // after scrolling, focus changes, or a replacement inventory.
      let start = null;
      button.onblur = () => { start = null; };
      button.onkeydown = event => {
        if (!["Enter", " "].includes(event.key) || event.defaultPrevented) return;
        if (event.repeat) { event.preventDefault(); return; }
        start = null;
        if (!reachable(button)) {
          event.preventDefault();
          button.scrollIntoView({block: "center", inline: "nearest", behavior: "instant"});
        } else if (event.key === " ") start = bounds(button);
      };
      button.onkeyup = event => {
        if (event.key !== " ") return;
        if (!start || event.repeat || this.document.activeElement !== button ||
            !stationary(button, start) || !reachable(button)) event.preventDefault();
        start = null;
      };
    }
    async dismiss(thread) {
      const id = thread.thread_id;
      if (!canDismiss(thread) || !this.dismissThread || this.dismissing.has(id)) return;
      this.dismissing.add(id); this.sync();
      try { await this.dismissThread(thread); }
      catch (error) { this.onError(error); }
      finally { this.dismissing.delete(id); this.sync(); }
    }
    // The shared shell recreates both controls when the layout changes.
    // Keep its buttons, names, shortcuts and click handlers intact.
    decoratePaneControls(header, maximized) {
      const controls = [...header.children].filter(child => child.localName === "button");
      if (controls.length !== 2) return;
      const paths = [
        maximized ? "M4 9h5V4 M15 4v5h5 M4 15h5v5 M15 20v-5h5"
          : "M4 9V4h5 M15 4h5v5 M4 15v5h5 M15 20h5v-5",
        "M5 5l14 14 M19 5L5 19",
      ];
      const ns = "http://www.w3.org/2000/svg";
      controls.forEach((button, index) => {
        const svg = this.document.createElementNS(ns, "svg");
        svg.setAttribute("class", "dispatch-pane-icon");
        svg.setAttribute("aria-hidden", "true");
        svg.setAttribute("focusable", "false");
        svg.setAttribute("viewBox", "0 0 24 24");
        const path = this.document.createElementNS(ns, "path");
        path.setAttribute("d", paths[index]);
        svg.append(path);
        button.append(svg);
      });
    }
    // The conversation renderer owns its status and may rewrite it as detail
    // arrives. Keep our response label in the slot header, beside its tabs.
    labelPaneStatus(tab, item, number) {
      const header = tab.closest?.(".pane-header");
      if (!header || !item) return;
      let status = header.querySelector(".dispatch-pane-status");
      if (!status) {
        if (number) this.decoratePaneControls(header, this.panes.layout.maximized === number - 1);
        status = this.document.createElement("span");
        status.className = "dispatch-pane-status";
        status.setAttribute("role", "status");
        tab.parentElement.after(status);
      }
      if (status.textContent !== item.label) status.textContent = item.label;
      if (!item.mark) delete status.dataset.mark;
      else if (status.dataset.mark !== item.mark) status.dataset.mark = item.mark;
      const thread = item.thread;
      if (item.primaryLabel === item.label) delete status.dataset.qualified;
      else if (!status.dataset.qualified) status.dataset.qualified = "true";
      const phase = thread.work_phase || (!thread.checkpoint_stale && thread.checkpoint?.phase);
      const detail = typeof phase === "string" && phase && phase.toLowerCase() !== item.primaryLabel.toLowerCase() ? "Phase · " + phase : "";
      if (status.title !== detail) status.title = detail;
      if (detail && tab.getAttribute("aria-description") !== detail) tab.setAttribute("aria-description", detail);
      else if (!detail && tab.hasAttribute("aria-description")) tab.removeAttribute("aria-description");
    }
    labelPaneTabs() {
      const slots = this.mobile ? [] : this.panes.layout?.tabs || [];
      for (const tab of this.panes.container.querySelectorAll?.("[data-pane-thread]") || []) {
        if (tab.getAttribute("aria-label") !== tab.textContent) tab.setAttribute("aria-label", tab.textContent);
        const number = slots.indexOf(tab.dataset.paneThread) + 1;
        if (!number) delete tab.dataset.dispatchOrdinal;
        else if (tab.dataset.dispatchOrdinal !== String(number)) tab.dataset.dispatchOrdinal = String(number);
        if (tab.getAttribute("aria-selected") === "true") {
          this.labelPaneStatus(tab, this.model.items.find(item => item.thread.thread_id === tab.dataset.paneThread), number);
        }
      }
      return slots;
    }
    render(items) {
      const {selected, layout} = this.panes;
      const visible = layout?.order || [];
      const slots = this.labelPaneTabs();
      // The embedded conversation shares this document. Its own header
      // has no navigation. Reuse the shell's existing draft-preserving close.
      if (this.mobile) {
        const back = this.panes.container.querySelector?.(".pane-header > button:last-child");
        if (back && !back.dataset.dispatchBack) {
          back.dataset.dispatchBack = "true";
          back.textContent = "‹ Activity";
          back.title = "Back to activity";
          back.setAttribute("aria-label", back.title);
        }
      }
      const receipts = this.model.receipts;
      const signature = JSON.stringify([items.map(({thread, kind, label, mark, summary, unread, time}) =>
        [thread.thread_id, thread.title, kind, label, mark, summary, unread, time, canDismiss(thread),
          thread.checkpoint?.id, thread.turn_completion?.id, thread.attention_key]),
        receipts, visible, slots, selected, this.resultLimit, [...this.dismissing]]);
      if (signature === this.signature) return;
      this.signature = signature;
      const focused = this.document.activeElement?.dataset?.dispatchKey;
      const focusId = this.document.activeElement?.dataset?.dispatchThread;
      const listView = this.$("dispatcher-workspace");
      const hiddenFocus = focused && !reachable(this.document.activeElement);
      const scrollTop = listView.scrollTop;
      const previous = [...(this.actions?.keys() || [])];
      const actions = this.actions = new Map();
      const buttonFor = (key, className, invoke) => {
        const button = this.document.createElement("button");
        button.type = "button"; button.className = className; button.dataset.dispatchKey = key;
        actions.set(key, button);
        // A refreshed version or a removed row invalidates a held press.
        button.onclick = () => {
          if (this.active && this.actions.get(key) === button && !button.disabled) return invoke();
        };
        this.guardAction(button);
        return button;
      };
      const addRow = (list, button, kind, title, state, summary, action, number = 0) => {
        button.dataset.kind = kind;
        for (const [text, cls] of [[title, "title"], [state, "state"], [summary, "summary"], [action, "action"]]) {
          if (!text) continue;
          const span = this.document.createElement("span");
          span.className = "dispatch-item-" + cls;
          span.textContent = text;
          if (cls === "action" && number) {
            const ordinal = this.document.createElement("span");
            ordinal.className = "dispatch-ordinal";
            ordinal.textContent = String(number);
            span.append(ordinal);
          }
          button.append(span);
        }
        button.title = [title, state, summary].filter(Boolean).join(" · ");
        const row = this.document.createElement("div"); row.className = "dispatch-work-card";
        row.append(button); list.append(row);
        return row;
      };
      for (const [kind, sectionId] of [["needs", "dispatcher-attention"], ["running", "dispatcher-running"], ["results", "dispatcher-results"]]) {
        const section = this.$(sectionId), list = section.querySelector(".dispatch-items");
        const entries = items.filter(item => item.kind === kind).sort((a, b) => Number(b.unread) - Number(a.unread) || b.time - a.time);
        const pending = kind === "needs" ? receipts.filter(e => ["failed", "uncertain", "paused"].includes(e.state))
          : kind === "running" ? receipts.filter(e => ["pending", "routing", "creating"].includes(e.state)) : [];
        section.hidden = !entries.length && !pending.length;
        section.querySelector("small").textContent = String(entries.length + pending.length);
        list.replaceChildren();
        const unread = entries.filter(item => item.unread).length;
        if (kind === "results") {
          // A read receipt can move the originating row beyond the page.
          const retain = entries.findLastIndex(item => item.thread.thread_id === focusId || visible.includes(item.thread.thread_id));
          this.resultLimit = Math.max(this.resultLimit, retain + 1 - unread);
        }
        const limit = unread + this.resultLimit;
        const displayed = kind === "results" ? entries.slice(0, limit) : entries;
        for (const item of displayed) {
          const thread = item.thread, id = thread.thread_id;
          const button = buttonFor("open:" + id, "dispatch-work-item" + (item.unread ? " is-unread" : ""), () => this.open(id));
          button.dataset.dispatchThread = id;
          button.setAttribute("aria-current", String(layout.tabs.includes(id)));
          button.dataset.selected = String(selected === id);
          button.dataset.response = thread.response_state;
          if (item.mark) button.dataset.mark = item.mark;
          const title = thread.title || id;
          const number = slots.indexOf(id) + 1;
          const action = number ? (selected === id ? "Viewing " : "Focus ") : "Open";
          const row = addRow(list, button, kind, title, item.label + (item.unread ? " · Unread" : ""), item.summary, action, number);
          button.setAttribute("aria-label", action + (number || "") + " · " + title);
          button.setAttribute("aria-description", item.label + (item.unread ? " · Unread" : "") + " · " + item.summary);
          if (canDismiss(thread) && this.dismissThread) {
            const dismiss = buttonFor("dismiss:" + id, "quiet dispatch-dismiss", () => this.dismiss(thread));
            dismiss.textContent = "Dismiss";
            dismiss.dataset.dispatchThread = id; dismiss.dataset.dispatchAction = "dismiss";
            dismiss.setAttribute("aria-label", "Dismiss · " + title);
            dismiss.title = "Mark this response handled and keep the conversation";
            dismiss.disabled = this.dismissing.has(id);
            row.append(dismiss);
          }
        }
        if (displayed.length < entries.length) {
          const more = buttonFor("more", "quiet dispatch-more", () => {
            this.resultLimit += 8; this.render(items);
            this.reveal(this.actions.get("open:" + entries[displayed.length].thread.thread_id));
          });
          more.textContent = "Earlier results (" + (entries.length - displayed.length) + ")";
          list.append(more);
        }
        for (const entry of pending) {
          const title = ({failed: "Routing failed", uncertain: "Delivery needs review", paused: "Delivery paused",
            creating: "Creating a conversation…"})[entry.state] || "Finding a conversation…";
          const button = buttonFor("receipt:" + entry.key, "dispatch-work-item", () => this.openDispatcher());
          const receipt = entry.receipt;
          addRow(list, button, kind, title, entry.title, [receipt?.error, preview(receipt?.body?.message)].filter(Boolean).join(" · "), "Open dispatcher");
        }
      }
      this.$("dispatcher-rail-empty").hidden = !!items.length || !!receipts.length;
      // A seen receipt can move an unread result to another page. Follow
      // only that version, once, while the reader is still at the origin.
      const origin = this.readOrigin;
      if (origin) {
        const item = items.find(entry => entry.thread.thread_id === origin.id);
        const row = actions.get("open:" + origin.id);
        if (this.mobile || selected !== origin.id || !row || scrollTop !== origin.scrollTop ||
            this.document.activeElement !== this.panes.records.get(origin.id)?.input ||
            !item || item.thread.checkpoint?.id !== origin.checkpoint ||
            item.thread.turn_completion?.id !== origin.completion) {
          this.readOrigin = null;
        } else if (!item.unread) {
          this.readOrigin = null;
          scrollToRow(row);
        }
      }
      if (focused && !(this.mobile && visible.length)) {
        let target = actions.get(focused);
        if (!target || target.disabled) target = actions.get("open:" + focusId);
        if (!target) {
          const keys = [...actions.keys()].filter(key => !key.startsWith("dismiss:"));
          const index = previous.slice(0, previous.indexOf(focused)).filter(key => !key.startsWith("dismiss:")).length;
          target = actions.get(keys[Math.min(index, keys.length - 1)]);
        }
        if (hiddenFocus && target) {
          target.focus({preventScroll: true});
          listView.scrollTop = scrollTop;
        } else this.reveal(target || this.$("message"));
      }
    }
  }
  root.DispatcherWorkspace = {Model, Workspace, describe};
  if (typeof module !== "undefined") module.exports = root.DispatcherWorkspace;
})(globalThis);
