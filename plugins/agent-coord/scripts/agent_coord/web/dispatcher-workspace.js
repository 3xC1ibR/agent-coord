(function (root) {
  "use strict";
  const routed = new Set(["queued", "sending", "accepted"]);
  const markdown = typeof module !== "undefined" ? require("./markdown.js") : root.messageMarkdown;
  const {shortcut: paneShortcut} = typeof module !== "undefined" ? require("./thread-panes.js").paneLayout : paneLayout;
  function preview(source) {
    if (!source) return "";
    if (!/[\`*_#>\[\]~<\n]/.test(source) && !/^[-+]\s/.test(source)) return String(source).trim();
    let fence;
    return String(source).split(/\r?\n/).map(line => {
      if (fence) {
        if (!fence.test(line)) return line;
        fence = null;
        return "";
      }
      const marker = /^ {0,3}(`{3,}|~{3,})/.exec(line)?.[1];
      if (marker) {
        fence = new RegExp("^ {0,3}" + marker[0] + "{" + marker.length + ",}\\s*$");
        return "";
      }
      const text = line.replace(/^ {0,3}(?:#{1,6}|>|[-*+])\s+/, "");
      return markdown?.inlineText(text) ?? text;
    }).filter(Boolean).join(" ").trim();
  }
  function version(thread) {
    return [thread?.thread_id, thread?.checkpoint?.id || 0, thread?.turn_completion?.id || 0,
      thread?.attention_key, thread?.open_ask?.id, thread?.can_handle_response];
  }
  const resultOrder = (a, b) => Number(b.unread) - Number(a.unread) || b.time - a.time;
  function describe(thread, handoff) {
    const state = thread.response_state, checkpoint = !thread.checkpoint_stale && thread.checkpoint;
    const completion = thread.turn_completion;
    const acknowledged = ["input", "action"].includes(state) && thread.needs_attention === false &&
      thread.unhandled_response === false && thread.can_handle_response === false &&
      !["running", "needs input"].includes(thread.status);
    let kind, label;
    if (!acknowledged && ["input", "action", "failed", "interrupted", "reply"].includes(state)) {
      kind = "needs";
      label = ({input: "Needs your answer", action: "Needs your review", failed: "Failed", interrupted: "Interrupted", reply: "Response to check"})[state];
    } else if (state === "working" || thread.status === "running") { kind = "running"; label = "Working"; }
    else if (handoff && routed.has(handoff.state) &&
        (handoff.state !== "accepted" || !completion || completion.completed_at < handoff.createdAt)) {
      kind = "running"; label = handoff.state === "queued" ? "Queued" : "Starting";
    } else if (acknowledged || completion || ["available", "update"].includes(state)) {
      kind = "results";
      label = ({blocked: "Blocked", review: "Review requested", findings: "Findings", done: "Completed", update: "Update"})[
        thread.attention_reason || thread.response_classification?.choice] || "Result";
    } else { kind = "running"; label = "Waiting"; }
    const question = kind === "needs" && thread.open_ask?.question;
    const decision = (kind === "needs" || acknowledged) && checkpoint?.next_actor === "user" && checkpoint.next_action;
    const failure = state === "failed" && (completion?.error?.message || (typeof completion?.error === "string" && completion.error));
    const summary = preview(question || decision || failure || checkpoint?.summary) ||
      (kind === "running" ? preview(handoff?.receipt?.body?.message || thread.original_request) : "");
    return {thread, kind, label, unread: !!thread.unread_result, summary,
      time: completion?.completed_at || thread.last_work_at || 0};
  }
  class Model {
    constructor(saved = {}) {
      const strings = value => Array.isArray(value) ? value.filter(v => typeof v === "string") : [];
      this.ids = new Set(strings(saved.ids)); this.seen = new Set(strings(saved.seen));
      this.visible = strings(saved.visible); this.manual = new Set(strings(saved.manual));
      this.dismissed = new Set(strings(saved.dismissed)); this.pending = new Set(strings(saved.pending));
      this.items = []; this.handoffs = new Map(); this.receipts = [];
    }
    update(threads, entries, {capacity = 1, protectedIds = [], autoOpen = true, loading = false} = {}) {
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
      // A draft protects its position, never an archived or out-of-project destination.
      if (!loading) this.visible = this.visible.filter(id => byId.has(id));
      if (!loading && !protectedIds.length) {
        this.visible = this.visible.filter(id => byId.get(id).kind !== "results" || this.manual.has(id));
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
    snapshot() { return {ids: [...this.ids], seen: [...this.seen], visible: this.visible,
      manual: [...this.manual], dismissed: [...this.dismissed], pending: [...this.pending]}; }
  }
  class Workspace {
    constructor({document, view, storage, panes, fetchThread, onError, openDispatcher, dismissThread}) {
      Object.assign(this, {document, view, storage, panes, fetchThread, onError, openDispatcher, dismissThread});
      this.$ = id => document.getElementById(id); this.models = new Map(); this.threads = [];
      this.entries = []; this.active = false; this.resultLimit = 8;
      this.inventoryReady = false;
      this.dismissing = new Set();
      this.bindCommands();
      view.addEventListener("agent-coord-pane-state", () => {
        if (this.active && !this.syncing && panes.viewId === "dispatcher:" + this.id) this.identifyPanes();
      });
      panes.onResize = () => this.sync();
      this.$("dispatcher-options-toggle").onclick = () => this.options(!this.optionsOpen);
      this.$("dispatcher-projects-toggle").onclick = () => this.projects(!this.projectsOpen);
      this.$("dispatcher-mobile-conversation").onclick = () => this.$("dispatcher-expand").click();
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
      document.addEventListener("focusin", event => {
        if (!this.active || this.syncing) return;
        if (this.$("dispatcher-workspace").contains(event.target)) this.reveal(event.target);
        view.setTimeout(() => this.sync(), 0);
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
      this.activation = {}; this.receiptsReady = false; this.saved = null;
      this.restored = new Set(); this.geometry = null;
      this.key = "ribbon-field.dispatcher-workspace:" + id;
      if (!this.models.has(id)) {
        let saved; try { saved = JSON.parse(this.storage?.getItem(this.key)); } catch { /* Optional view state. */ }
        this.models.set(id, new Model(saved || {}));
      }
      this.model = this.models.get(id);
      this.resultLimit = 8;
      this.openRequest = null;
      this.dispatcherThread = null;
      this.receiptOrder = [];
      this.selected = null;
      // The application routes a URL fragment through open() after show().
      // Do not expose (and mark seen) a restored tile on the way there.
      const fragment = this.view.location?.hash;
      this.awaitingTarget = !!fragment && new URLSearchParams(this.view.location.search).get("dispatcher") === id &&
        fragment !== "#" + encodeURIComponent(id);
      if (this.mobile || this.awaitingTarget) this.model.visible = [];
      const empty = this.$("dispatcher-empty");
      const description = empty.querySelector?.("p");
      if (description) description.textContent = "Questions, progress and results will appear here.";
      this.document.body.classList.add("dispatcher-workspace");
      this.$("dispatcher-workspace").hidden = false; this.$("dispatcher-empty").hidden = false;
      this.panes.container.hidden = false;
      this.panes.workspaceClose = id => this.remove(id);
      this.sync();
    }
    hide() {
      if (!this.active) return;
      this.options(false); this.projects(false);
      this.document.body.classList.remove("dispatcher-has-activity");
      this.save(); this.active = false; this.panes.workspaceClose = null;
      this.document.body.classList.remove("dispatcher-workspace");
      this.$("dispatcher-workspace").hidden = true; this.$("dispatcher-empty").hidden = true;
    }
    save() {
      try {
        const value = JSON.stringify(this.model.snapshot());
        if (this.saved !== value) this.storage?.setItem(this.key, value);
        this.saved = value;
      } catch { /* Storage is optional. */ }
    }
    update(threads, detail) {
      if (threads) { this.threads = threads; this.inventoryReady = true; }
      if (this.id && detail?.work_thread?.thread_id === this.id) {
        this.dispatcherThread = detail.work_thread;
        this.entries = root.DispatchUI.handoffs(detail).filter(entry =>
          !entry.receipt || entry.receipt.dispatcher_id === this.id);
        this.receiptOrder = [...(detail.dispatchRequests || [])].sort((a, b) => a.created_at - b.created_at).map(r => r.id);
        this.receiptsReady = true;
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
    sync() {
      if (!this.active || this.syncing) return;
      this.syncing = true;
      try {
        const threads = this.threads.filter(t => this.belongs(t) && t.attention !== "archived");
        // Use the same canvas dimensions for a first handoff as for a
        // subsequent update. Empty-state geometry is sized for the editor.
        if (this.entries.length || this.model.visible.length) this.document.body.classList.add("dispatcher-has-activity");
        const rect = this.panes.container.getBoundingClientRect();
        const geometry = this.mobile ? "mobile" : [Math.max(1, Math.min(3, Math.floor(rect.width / 360))), Math.max(1, Math.min(2, Math.floor(rect.height / 300)))].join(":");
        const resized = this.geometry !== geometry, protectedIds = this.protectedIds();
        if (resized && this.model.visible.length > this.capacity) {
          const selected = this.panes.selected;
          const kept = this.model.visible.slice(0, this.capacity);
          if (selected && this.model.visible.includes(selected) && !kept.includes(selected)) kept[kept.length - 1] = selected;
          this.model.visible = kept;
        }
        this.geometry = geometry;
        // Retained tiles can have a new queued assignment and an older result.
        // Wait for dispatcher receipts before deciding whether to retire them.
        const items = this.model.update(threads, this.entries, {capacity: this.capacity, autoOpen: !this.mobile && !this.awaitingTarget,
          protectedIds, loading: !this.receiptsReady || !this.inventoryReady});
        const visible = this.model.visible.map(id => threads.find(t => t.thread_id === id)).filter(Boolean);
        const paneFocus = this.document.activeElement;
        const hadPaneFocus = this.panes.container.contains?.(paneFocus);
        const ids = visible.map(t => t.thread_id), current = this.panes.viewId === "dispatcher:" + this.id ? this.panes.layout?.order || [] : [];
        if (resized || this.panes.viewId !== "dispatcher:" + this.id || JSON.stringify(ids) !== JSON.stringify(current) || !this.panes.active) {
          if (visible.length) {
            this.panes.container.hidden = false;
            this.panes.tile("dispatcher:" + this.id, visible);
          } else {
            this.panes.viewId = "dispatcher:" + this.id;
            this.panes.layouts.set(this.panes.viewId, {order: [], columns: [], groups: [], tabs: [], selected: null, maximized: null});
            this.panes.active = true; this.panes.render(); this.panes.onFocus?.(null);
          }
        }
        this.document.body.classList.toggle("panes-visible", !!visible.length);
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
        for (const thread of visible) {
          const record = this.panes.records.get(thread.thread_id);
          const source = record?.source || record?.frame?.contentWindow;
          if (source && record.thread !== thread) this.panes.changed(source, thread);
        }
        this.document.body.classList.toggle("dispatcher-has-activity", !!items.length || !!this.model.receipts.length);
        this.render(items);
        this.identifyPanes();
        if (hadPaneFocus && !paneFocus.isConnected && ids.length) {
          const replacement = this.panes.focusedRecord?.input || this.$("dispatcher-workspace").querySelector(".dispatch-work-item");
          (replacement || this.$("message")).focus({preventScroll: true});
        }
        this.save();
      } finally { this.syncing = false; }
    }
    belongs(thread) {
      const project = this.dispatcherThread?.workspace_project_id;
      return thread.thread_id !== this.id && (thread.project_cwd || thread.cwd) === this.cwd &&
        (!project || !thread.workspace_project_id || project === thread.workspace_project_id);
    }
    async open(id) {
      if (!this.active) return;
      const request = this.openRequest = {};
      this.awaitingTarget = false;
      try {
        if (id === this.id) { this.openDispatcher(); return; }
        const known = this.threads.find(t => t.thread_id === id);
        const fetched = known || await this.fetchThread(id);
        if (!this.active || request !== this.openRequest) return;
        const thread = this.threads.find(t => t.thread_id === id) || fetched;
        if (thread.thread_id !== id || !this.belongs(thread)) throw new Error("Open this conversation from its project overview.");
        if (thread.attention === "archived") throw new Error("This conversation is closed. Reopen it from the overview or send a new request through the dispatcher.");
        if (!this.threads.includes(thread)) this.threads = [...this.threads, thread];
        this.model.open(id, this.capacity);
        // tile() activates its initial selection synchronously. When replacing
        // the selected pane, avoid a read on an intermediate neighbour.
        const layout = this.panes.layout;
        if (layout && !layout.order.includes(id)) layout.selected = id;
        this.sync();
        this.focusPane(id);
        this.identifyPanes();
        this.reveal(this.source(id));
      } catch (error) { if (this.active && request === this.openRequest) this.onError(error); }
    }
    focusPane(id) {
      const {panes} = this, {layout} = panes;
      if (layout?.maximized == null || layout.tabs[layout.maximized] === id) return panes.focus(id);
      const index = layout.groups.findIndex(group => group.includes(id));
      if (index < 0) return;

      // An existing tab only gets repositioned by focus(). Rebuild the
      // maximized column first, while the old selection cannot activate it.
      layout.maximized = index;
      layout.tabs[index] = id;
      panes.render();
      layout.selected = id;
      this.identifyPanes();
      // The conversation's focusin activates the mounted, numbered pane.
      const record = panes.records.get(id);
      record.api?.focus();
      if (!record.element?.contains(this.document.activeElement)) {
        panes.slots.find(slot => slot.id === id)?.pane.querySelector('[aria-selected="true"]')?.focus({preventScroll: true});
        panes.focus(id, false);
      }
    }
    remove(id) {
      if (!this.active || !this.model.visible.includes(id)) return;
      this.openRequest = null;
      const index = this.model.items.filter(item => item.kind === "results")
        .sort(resultOrder)
        .findIndex(item => item.thread.thread_id === id);
      this.resultLimit = Math.max(this.resultLimit, index + 1);
      this.model.remove(id);
      this.sync();
      const target = this.source(id) || this.$("message");
      target.focus({preventScroll: true});
      this.reveal(target);
    }
    async dismiss(thread) {
      const id = thread.thread_id;
      const current = this.model.items.find(item => item.thread.thread_id === id)?.thread;
      if (!this.active || !thread.can_handle_response || !this.dismissThread || this.dismissing.has(id) ||
          JSON.stringify(version(thread)) !== JSON.stringify(version(current))) return;
      this.dismissing.add(id); this.sync();
      try { await this.dismissThread(thread); }
      catch (error) { this.onError(error); }
      finally { this.dismissing.delete(id); this.sync(); }
    }
    source(id, action = "open") {
      if (!id || !root.CSS?.escape) return null;
      return this.$("dispatcher-workspace").querySelector(
        '[data-dispatch-thread="' + root.CSS.escape(id) + '"][data-dispatch-action="' + action + '"]');
    }
    reachable(element) {
      if (!element?.getBoundingClientRect) return false;
      const rect = element.getBoundingClientRect();
      return !!rect.width && !!rect.height &&
        element.contains(this.document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2));
    }
    reveal(element) {
      if (!element?.scrollIntoView) return;
      // Include the adjacent action and title when the row fits.
      const row = element.closest(".dispatch-work-card") || element;
      row.scrollIntoView({block: "nearest", inline: "nearest", behavior: "instant"});
      if (!this.reachable(element)) element.scrollIntoView({block: "center", behavior: "instant"});
    }
    identifyPanes() {
      const {panes} = this;
      const changed = this.selected !== panes.selected;
      this.selected = panes.selected;
      for (const {pane, id} of panes.slots || []) {
        const number = Number(pane.dataset.slot) + 1;
        const tab = pane.querySelector('[data-pane-thread][aria-selected="true"]');
        const thread = panes.records.get(id)?.thread;
        if (tab && thread) {
          if (tab.dataset.number !== String(number)) tab.dataset.number = String(number);
          if (tab.getAttribute("aria-label") !== (thread.title || id)) tab.setAttribute("aria-label", thread.title || id);
        }
        const close = pane.querySelector(".pane-header > button:last-child");
        if (close && this.mobile && close.textContent !== "‹ Back") {
          close.textContent = "‹ Back";
          close.setAttribute("aria-label", "Back to activity");
          close.title = "Back to activity";
        }
        const source = this.source(id);
        if (!source) continue;
        const selected = String(id === this.selected);
        if (source.dataset.selected !== selected) source.dataset.selected = selected;
        const label = source.querySelector(".dispatch-item-action");
        const text = "Pane " + number;
        if (label.textContent !== text) label.textContent = text;
      }
      if (changed && !this.$("dispatcher-workspace").contains(this.document.activeElement)) this.reveal(this.source(this.selected));
    }
    // A pane command can also select another thread. Include the resulting
    // layout and its receipt versions, even when the pressed node survives.
    destination(button) {
      const byId = id => this.threads.find(t => t.thread_id === id);
      const pane = button.closest(".pane-header");
      if (pane) {
        const layout = this.panes.layout;
        return [layout.selected, layout.maximized, layout.tabs, layout.order.map(id =>
          [version(byId(id)), version(this.panes.records.get(id)?.thread)]),
          [...this.model.pending].map(id => [id, version(byId(id))])];
      }
      const id = button.dataset.dispatchThread;
      if (id) return version(byId(id));
      const link = button.getAttribute("href");
      const target = link?.startsWith("/#") ? decodeURIComponent(link.slice(2)) : null;
      return [version(this.dispatcherThread), version(byId(this.id)), version(byId(target)),
        button.getAttribute("aria-expanded"), button.dataset.receipt, this.entries.at(-1)?.key];
    }
    bindCommands() {
      const {document, view} = this;
      const command = event => this.active && event.target?.closest?.(
        "#dispatcher-workspace button, .thread-pane > .pane-header button, #dispatcher-mobile-conversation, " +
        "#dispatcher-open, #dispatcher-expand, #dispatcher-receipt a, .dispatch-receipt a, .dispatch-receipt button");
      const capture = (button, key) => ({button, key, activation: this.activation,
        destination: JSON.stringify(this.destination(button))});
      const matches = (press, button) => button && press?.button === button && !button.disabled &&
        press.activation === this.activation && press.destination === JSON.stringify(this.destination(button));
      const cancel = event => { event.preventDefault(); event.stopImmediatePropagation(); };
      let pointer, keyboard;
      view.addEventListener("blur", () => { pointer = keyboard = null; });
      document.addEventListener("pointerdown", event => {
        const button = command(event);
        pointer = button ? capture(button) : null;
      }, true);
      document.addEventListener("pointercancel", () => { pointer = null; }, true);
      document.addEventListener("click", event => {
        const button = command(event);
        if (!button || !event.detail) return; // Assistive and keyboard activation.
        const press = pointer;
        pointer = null;
        if (!matches(press, button) || !button.contains(document.elementFromPoint(event.clientX, event.clientY))) cancel(event);
      }, true);
      document.addEventListener("keydown", event => {
        if (this.active && this.panes.active && this.panes.viewId === "dispatcher:" + this.id &&
            this.panes.layout?.maximized != null && !event.defaultPrevented) {
          const command = paneShortcut(event);
          if ((command === "previous" || command === "next") && !document.querySelector("dialog[open]")) {
            const {tabs, maximized} = this.panes.layout;
            cancel(event);
            this.focusPane(tabs[(maximized + (command === "next" ? 1 : -1) + tabs.length) % tabs.length]);
            return;
          }
        }
        if (this.active && !event.altKey && !event.metaKey && !event.ctrlKey && !event.shiftKey &&
            ["ArrowUp", "ArrowDown", "Home", "End"].includes(event.key) && this.$("dispatcher-workspace").contains(event.target)) {
          const rows = [...this.$("dispatcher-workspace").querySelectorAll(".dispatch-work-item, .dispatch-more")];
          const row = event.target.closest(".dispatch-work-card")?.querySelector(".dispatch-work-item") || event.target;
          const index = rows.indexOf(row);
          if (index < 0) return;
          cancel(event);
          const next = {Home: 0, End: rows.length - 1, ArrowUp: index - 1, ArrowDown: index + 1}[event.key];
          const target = rows[Math.max(0, Math.min(rows.length - 1, next))];
          target.focus({preventScroll: true});
          this.reveal(target);
          return;
        }
        if (event.key !== "Enter" && event.key !== " ") return;
        const button = command(event);
        if (!button || event.altKey || event.metaKey || event.ctrlKey || event.shiftKey || event.isComposing) return;
        cancel(event);
        if (event.repeat) return;
        keyboard = null;
        if (!this.reachable(button)) { this.reveal(button); return; }
        keyboard = capture(button, event.key);
      }, true);
      document.addEventListener("keyup", event => {
        if (keyboard?.key !== event.key) return;
        const button = command(event), press = keyboard;
        keyboard = null;
        cancel(event);
        if (matches(press, button) && document.activeElement === button && this.reachable(button)) button.click();
      }, true);
      document.addEventListener("focusout", event => {
        if (keyboard?.button === event.target) keyboard = null;
      });
    }
    showReceipt(entry) {
      this.openDispatcher();
      // Dispatcher turns contain the receipts in chronological order. Reveal
      // the chosen receipt in that transcript, not an unrelated latest link.
      const index = this.receiptOrder.indexOf(entry.receipt.id);
      const cards = this.$("timeline").querySelectorAll?.(".dispatch-receipt");
      if (!cards || this.receiptOrder.length !== cards.length || index < 0) return;
      const card = cards[index];
      card.tabIndex = -1;
      card.focus({preventScroll: true});
      this.reveal(card);
    }
    row({title, label, summary, unread, kind, thread, receipt}) {
      const button = this.document.createElement("button");
      button.type = "button";
      button.className = "dispatch-work-item" + (unread ? " is-unread" : "");
      button.dataset.kind = kind;
      const id = thread?.thread_id;
      const open = this.model.visible.includes(id);
      const index = this.panes.layout?.tabs?.indexOf(id);
      const action = receipt ? "View chat" : open && index >= 0 ? "Pane " + (index + 1) : "Open";
      const state = label + (unread ? " · Unread" : "");
      const name = thread?.title || title || id || label;
      const activation = this.activation, shown = JSON.stringify(version(thread));
      const current = () => this.active && this.activation === activation && button.isConnected !== false &&
        shown === JSON.stringify(version(this.threads.find(t => t.thread_id === id)));
      if (id) {
        button.dataset.dispatchThread = id;
        button.dataset.dispatchAction = "open";
        button.setAttribute("aria-current", String(open));
        button.onclick = () => current() && this.open(id);
      } else {
        button.dataset.receipt = receipt.key;
        button.onclick = () => current() && this.showReceipt(receipt);
      }
      const command = open ? "Focus conversation" : action;
      button.setAttribute("aria-label", command + " · " + name + (name !== state ? " · " + state : ""));
      if (summary) button.setAttribute("aria-description", summary);
      button.title = [name, summary].filter(Boolean).join("\n");
      const detail = this.document.createElement("span");
      detail.className = "dispatch-item-detail";
      for (const [text, cls] of [[name, "title"], [action, "action"], [name !== state && state, "state"], [summary, "summary"]]) {
        if (!text) continue;
        const span = this.document.createElement("span");
        span.className = "dispatch-item-" + cls;
        span.textContent = text;
        (cls === "state" || cls === "summary" ? detail : button).append(span);
      }
      button.append(detail);
      const card = this.document.createElement("div");
      card.className = "dispatch-work-card";
      card.append(button);
      if (thread?.can_handle_response && this.dismissThread) {
        const dismiss = this.document.createElement("button");
        dismiss.type = "button";
        dismiss.className = "quiet dispatch-dismiss";
        dismiss.textContent = "Dismiss";
        dismiss.dataset.dispatchThread = id;
        dismiss.dataset.dispatchAction = "dismiss";
        dismiss.setAttribute("aria-label", "Dismiss · " + name);
        dismiss.disabled = this.dismissing.has(id);
        dismiss.onclick = () => current() && this.dismiss(thread);
        card.append(dismiss);
      }
      return card;
    }
    render(items) {
      const receiptsVersion = this.model.receipts.map(entry => [entry.key, entry.target, entry.title, entry.state,
        entry.receipt?.error, entry.receipt?.body?.message]);
      const signature = JSON.stringify([items.map(item => [version(item.thread), item.thread.title, item.kind,
        item.label, item.summary, item.time, item.unread]), receiptsVersion, this.model.visible, this.resultLimit, [...this.dismissing]]);
      if (signature === this.signature) return;
      this.signature = signature;
      const rail = this.$("dispatcher-workspace"), focus = this.document.activeElement;
      const focused = rail.contains(focus) && focus?.dataset;
      const wasVisible = focused && this.reachable(focus);
      const selectedVisible = this.reachable(this.source(this.selected));
      const top = rail.scrollTop;
      for (const [kind, sectionId] of [["needs", "dispatcher-attention"], ["running", "dispatcher-running"], ["results", "dispatcher-results"]]) {
        const section = this.$(sectionId), list = section.querySelector(".dispatch-items");
        const entries = items.filter(item => item.kind === kind).sort(resultOrder);
        const receipts = kind === "needs" ? this.model.receipts.filter(e => ["failed", "uncertain", "paused"].includes(e.state))
          : kind === "running" ? this.model.receipts.filter(e => ["pending", "routing", "creating"].includes(e.state)) : [];
        section.hidden = !entries.length && !receipts.length;
        section.querySelector("small").textContent = String(entries.length + receipts.length);
        const rows = [];
        const limit = entries.filter(item => item.unread).length + this.resultLimit;
        let remaining = 0;
        for (const [index, item] of entries.entries()) {
          const id = item.thread.thread_id;
          if (kind === "results" && index >= limit && !this.model.visible.includes(id) && id !== focused?.dispatchThread) {
            remaining++;
          } else rows.push(this.row(item));
        }
        if (remaining) {
          const more = this.document.createElement("button");
          more.type = "button"; more.className = "quiet dispatch-more";
          more.dataset.dispatchAction = "more";
          more.textContent = "Earlier results (" + remaining + ")";
          more.onclick = () => {
            const first = entries.slice(limit).find(item => !this.model.visible.includes(item.thread.thread_id));
            this.resultLimit += 8;
            this.render(this.model.items);
            this.identifyPanes();
            this.source(first?.thread.thread_id)?.focus();
          };
          rows.push(more);
        }
        for (const receipt of receipts) {
          const label = ({failed: "Routing failed", uncertain: "Delivery needs review", paused: "Delivery paused",
            creating: "Creating a conversation…"})[receipt.state] || "Finding a conversation…";
          rows.push(this.row({kind, receipt, label, title: receipt.title,
            summary: preview(receipt.receipt?.error || receipt.receipt?.body?.message)}));
        }
        const scroll = list.scrollTop;
        list.replaceChildren(...rows);
        list.scrollTop = scroll;
      }
      rail.scrollTop = top;
      this.$("dispatcher-rail-empty").hidden = true;
      if (focused) {
        const {dispatchThread: id, dispatchAction, receipt} = focused;
        const action = this.source(id, dispatchAction);
        const target = (action && !action.disabled ? action : this.source(id)) ||
          (receipt && rail.querySelector('[data-receipt="' + root.CSS.escape(receipt) + '"]')) ||
          (dispatchAction === "more" && rail.querySelector(".dispatch-more")) ||
          rail.querySelector(".dispatch-work-item") || this.$("message");
        target.focus({preventScroll: true});
        if (wasVisible) this.reveal(target);
      } else if (selectedVisible) this.reveal(this.source(this.selected));
    }
  }
  root.DispatcherWorkspace = {Model, Workspace, describe};
  if (typeof module !== "undefined") module.exports = root.DispatcherWorkspace;
})(globalThis);
