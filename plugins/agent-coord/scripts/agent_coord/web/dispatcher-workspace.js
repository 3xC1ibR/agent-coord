(function (root) {
  "use strict";
  const routed = new Set(["queued", "sending", "accepted"]);
  const sections = [
    ["needs", "dispatcher-attention", "Needs you", ["failed", "uncertain", "paused"]],
    ["running", "dispatcher-running", "In progress", ["pending", "routing", "creating"]],
    ["results", "dispatcher-results", "Results", []],
  ];
  const markdown = typeof module !== "undefined" && module.exports ? require("./markdown.js") : root.messageMarkdown;
  const paneShortcut = typeof module !== "undefined" && module.exports
    ? require("./thread-panes.js").paneLayout.shortcut : paneLayout.shortcut;
  function preview(value) {
    const text = String(value || "").trim();
    // Fences may contain literal Markdown, including unmatched delimiters.
    return /^\s*(?:```|~~~)/m.test(text) ? text : markdown.inlineText(text);
  }
  function openLabel(item) {
    if (item.kind === "results") return "Open result";
    if (item.kind === "running") return "Open thread";
    return ({input: "Open to answer", action: "Open to review", reply: "Open to review"})[item.thread.response_state]
      || "Open to investigate";
  }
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
    return {thread, kind, label, unread: !!thread.unread_result,
      summary: preview((kind === "needs" || acknowledged) && checkpoint?.next_actor === "user" && checkpoint.next_action
        ? checkpoint.next_action : checkpoint?.summary || completion?.error || ""),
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
    snapshot() { return {ids: [...this.ids], seen: [...this.seen], visible: this.visible,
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
        if (this.active && !this.syncing) {
          this.reflectSelection();
          this.save();
        }
      });
      this.$("dispatcher-options-toggle").onclick = () => this.options(!this.optionsOpen);
      this.$("dispatcher-projects-toggle").onclick = () => this.projects(!this.projectsOpen);
      this.$("dispatcher-mobile-conversation").onclick = () => this.$("dispatcher-expand").click();
      this.$("dispatcher-expand").addEventListener("click", () => {
        if (this.active && this.receiptOrigin && !this.$("dispatcher-dock").classList.contains("expanded")) {
          this.returnFromReceipt();
        }
      });
      // Handle maximized cycling before the shared pane shell's bubble listener.
      document.addEventListener("keydown", event => this.cycleMaximized(event), true);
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
    cycleMaximized(event) {
      const {panes, document} = this;
      if (!this.active || !panes.active || panes.viewId !== "dispatcher:" + this.id ||
          event.defaultPrevented || panes.layout?.maximized == null) return;
      const command = paneShortcut(event);
      if (command !== "previous" && command !== "next") return;
      const {layout} = panes, {tabs} = layout;
      if (tabs.length < 2 || this.mobile || document.querySelector("dialog[open]")) return;
      event.preventDefault();
      if (document.hidden || document.hasFocus?.() === false ||
          this.$("dispatcher-dock").classList.contains("expanded")) return;

      // Keep the old selection through render so neither pane is marked read
      // during the switch. The destination's focusin selects it once mounted.
      const direction = command === "next" ? 1 : -1;
      const destination = (tabs.indexOf(panes.selected) + direction + tabs.length) % tabs.length;
      layout.maximized = destination;
      panes.render();
      const record = panes.records.get(tabs[destination]);
      record.api.focus();
      if (!record.element.contains(document.activeElement)) {
        // A read-only conversation can have both its editor and title hidden.
        record.element.querySelector('[role="log"]').focus({preventScroll: true});
      }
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
      this.resultLimit = 8; this.receiptOrigin = null; this.lastOpened = null;
      this.restored = new Set(); this.geometry = null;
      this.key = "ribbon-field.dispatcher-workspace:" + id;
      if (!this.models.has(id)) {
        let saved; try { saved = JSON.parse(this.storage?.getItem(this.key)); } catch { /* Optional view state. */ }
        this.models.set(id, new Model(saved || {}));
        const model = this.models.get(id);
        if (model.visible.includes(saved?.selected)) model.selected = saved.selected;
      }
      this.model = this.models.get(id);
      // A saved desktop layout must not open (and read) a thread on phone entry.
      if (this.mobile) this.model.visible = [];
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
        const snapshot = this.model.snapshot();
        if (snapshot.visible.includes(this.panes.selected)) this.model.selected = this.panes.selected;
        if (snapshot.visible.includes(this.model.selected)) snapshot.selected = this.model.selected;
        this.storage?.setItem(this.key, JSON.stringify(snapshot));
      } catch { /* Storage is optional. */ }
    }
    update(threads, detail) {
      this.threads = threads || this.threads;
      if (this.id && detail?.work_thread?.thread_id === this.id) {
        this.entries = root.DispatchUI.handoffs(detail); this.receiptsReady = true;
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
        const threads = this.threads.filter(t => (t.project_cwd || t.cwd) === this.cwd && t.thread_id !== this.id);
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
        const items = this.model.update(threads, this.entries, {capacity: this.capacity, autoOpen: !this.mobile,
          protectedIds: this.receiptsReady ? protectedIds : ["loading"]});
        const visible = this.model.visible.map(id => threads.find(t => t.thread_id === id && t.attention !== "archived")).filter(Boolean);
        const ids = visible.map(t => t.thread_id), current = this.panes.viewId === "dispatcher:" + this.id ? this.panes.layout?.order || [] : [];
        if (resized || this.panes.viewId !== "dispatcher:" + this.id || JSON.stringify(ids) !== JSON.stringify(current) || !this.panes.active) {
          if (visible.length) {
            this.panes.container.hidden = false;
            // Inventory may arrive after show(). Supply the selected thread
            // before tile activates a pane, even on a cold restore.
            if (!current.length && ids.includes(this.model.selected)) {
              this.panes.layouts.set("dispatcher:" + this.id, {order: [], tabs: [], selected: this.model.selected});
            }
            this.panes.tile("dispatcher:" + this.id, visible);
          } else {
            this.panes.viewId = "dispatcher:" + this.id;
            this.panes.layouts.set(this.panes.viewId, {order: [], columns: [], groups: [], tabs: [], selected: null, maximized: null});
            this.panes.active = true; this.panes.render(); this.panes.onFocus?.(null);
          }
        }
        this.document.body.classList.toggle("panes-visible", !!visible.length);
        this.$("dispatcher-empty").hidden = !!visible.length;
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
        this.render(items);
        if (this.mobile && visible.length) {
          const back = this.panes.container.querySelector?.(".pane-header > button:last-child");
          if (back && back.textContent !== "‹ Back") {
            back.textContent = "‹ Back";
            back.title = "Back to activity";
            back.setAttribute("aria-label", back.title);
          }
        }
        this.save();
      } finally { this.syncing = false; }
    }
    async open(id) {
      const dispatcher = this.id, activation = this.activation;
      try {
        let thread = this.threads.find(t => t.thread_id === id);
        if (!thread) thread = await this.fetchThread(id);
        if (!this.active || dispatcher !== this.id || activation !== this.activation) return;
        if (thread.dispatcher && id === this.id) { this.openDispatcher(); return; }
        if (thread.attention === "archived") throw new Error("This conversation is closed. Reopen it from the overview or send a new request through the dispatcher.");
        if ((thread.project_cwd || thread.cwd) !== this.cwd) throw new Error("Open this conversation from its project overview.");
        if (this.$("dispatcher-dock").classList.contains("expanded")) {
          this.receiptOrigin = null;
          this.$("dispatcher-expand").click();
        }
        if (!this.threads.includes(thread)) this.threads = [...this.threads.filter(t => t.thread_id !== id), thread];
        this.lastOpened = this.model.selected = id;
        this.model.open(id, this.capacity);
        // Re-tiling must never select and acknowledge an unrelated neighbour
        // between displacing a tile and focusing the requested thread.
        const layout = this.panes.layout;
        if (layout && !layout.order.includes(id)) layout.selected = id;
        this.sync();
        if (layout?.maximized != null && layout === this.panes.layout && layout.selected !== id) {
          layout.maximized = layout.groups.findIndex(group => group.includes(id));
          this.panes.render();
        }
        this.panes.focus(id);
        const editor = this.panes.records.get(id)?.input;
        if (editor && (editor.disabled || !editor.offsetHeight)) {
          this.panes.container.querySelector(".pane-focused [aria-selected=true]")?.focus({preventScroll: true});
        }
        if (!this.mobile) this.reveal(this.threadButton(id));
      } catch (error) { this.onError(error); }
    }
    remove(id) {
      this.model.remove(id); this.sync();
      this.reveal(this.threadButton(id) || this.$("message"), true);
    }
    async dismiss(thread) {
      const id = thread.thread_id;
      if (!thread.can_handle_response || !this.dismissThread || this.dismissing.has(id)) return;
      this.dismissing.add(id); this.sync();
      try { await this.dismissThread(thread); }
      catch (error) { this.onError(error); }
      finally { this.dismissing.delete(id); this.sync(); }
    }
    element(tag, className, text) {
      const node = this.document.createElement(tag);
      node.className = className;
      if (tag === "button") node.type = "button";
      if (text) node.textContent = text;
      return node;
    }
    configureList() {
      const rail = this.$("dispatcher-workspace");
      this.navigation = this.element("nav", "dispatch-navigation");
      this.navigation.setAttribute("aria-label", "Jump to activity");
      this.list = this.element("div", "dispatch-list");
      this.list.onkeydown = event => {
        if (event.altKey || event.metaKey || event.ctrlKey || event.shiftKey ||
            !["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) return;
        const rows = [...this.buttons.values()], index = rows.indexOf(event.target);
        if (index < 0) return;
        event.preventDefault();
        const next = event.key === "Home" ? 0 : event.key === "End" ? rows.length - 1
          : index + (event.key === "ArrowDown" ? 1 : -1);
        this.reveal(rows[next], true);
      };
      this.jumps = new Map();
      // Keep section IDs discoverable by document lookup throughout setup.
      rail.prepend(this.navigation, this.list);
      for (const [kind, id, name] of sections) {
        const section = this.$(id);
        this.list.append(section);
        const jump = this.element("button", "quiet", name);
        jump.setAttribute("aria-controls", id);
        jump.onclick = () => {
          const row = section.querySelector(".dispatch-work-item");
          if (!row) return;
          row.focus({preventScroll: true});
          const heading = section.getBoundingClientRect().top, bounds = row.getBoundingClientRect();
          const height = this.list.clientHeight;
          // Prefer the title over a clipped heading. For exceptionally tall
          // rows, keep the button's center inside the scrollable viewport.
          const start = bounds.bottom - heading <= height ? heading
            : bounds.height < 2 * height ? bounds.top : bounds.top + (bounds.height - height) / 2;
          this.list.scrollTop += start - this.list.getBoundingClientRect().top;
        };
        this.navigation.append(jump);
        this.jumps.set(kind, jump);
      }
      this.next = this.element("button", "quiet dispatch-next", "Open next");
      this.cancelNext = this.guardPress(this.next, () => this.open(this.nextId));
      this.$("dispatcher-attention").querySelector("h2").append(this.next);
    }
    threadButton(id) { return this.buttons?.get("thread:" + id); }
    reveal(button, focus = false) {
      if (!button) return;
      if (focus) button.focus({preventScroll: true});
      button.scrollIntoView?.({block: button.offsetHeight > this.list?.clientHeight ? "center" : "nearest", inline: "nearest"});
    }
    inList(button) {
      if (!button?.offsetHeight || !this.list.contains(button)) return false;
      const row = button.getBoundingClientRect(), bounds = this.list.getBoundingClientRect();
      const center = (row.top + row.bottom) / 2;
      return center > bounds.top && center < bounds.bottom;
    }
    reflectSelection() {
      const selected = this.panes.selected;
      if (this.selectedButton) this.selectedButton.dataset.selected = "false";
      this.selectedButton = this.threadButton(selected);
      if (this.selectedButton) this.selectedButton.dataset.selected = "true";
      if (!this.waiting) return;
      const index = this.waiting.findIndex(item => item.thread.thread_id === (selected || this.lastOpened));
      const next = (this.waiting[index + 1] || this.waiting[0])?.thread;
      // This button survives list replacement. Even a temporary change of
      // recipient or response invalidates the press that named the old one.
      const version = next && next.thread_id !== selected ? JSON.stringify([next.thread_id, next.title,
        next.response_state, next.checkpoint?.id, next.turn_completion?.id, next.attention_key]) : null;
      if (version !== this.nextVersion) this.cancelNext();
      this.nextVersion = version;
      this.nextId = version ? next.thread_id : null;
      const hadFocus = this.document.activeElement === this.next;
      this.next.hidden = !version;
      if (version) {
        this.next.title = "Open next · " + next.title;
        this.next.setAttribute("aria-label", this.next.title);
      } else if (hadFocus) {
        this.reveal(this.selectedButton || this.buttons.values().next().value || this.$("message"), true);
      }
    }
    returnFromReceipt() {
      this.reveal(this.buttons.get(this.receiptOrigin) || this.buttons.values().next().value || this.$("message"), true);
      this.receiptOrigin = null;
    }
    receiptButton(entry, kind) {
      const button = this.element("button", "dispatch-work-item");
      button.dataset.kind = kind;
      const key = "receipt:" + entry.key;
      const label = ({failed: "Routing failed", uncertain: "Delivery needs review", paused: "Delivery paused",
        creating: "Creating a conversation…"})[entry.state] || "Finding a conversation…";
      button.append(this.element("span", "dispatch-item-title", label),
        this.element("span", "dispatch-item-summary", preview(entry.receipt?.error || entry.receipt?.body?.message || entry.title)),
        this.element("span", "dispatch-item-open", "Open dispatcher"));
      button.onclick = () => {
        this.receiptOrigin = key;
        this.openDispatcher();
        (this.mobile ? this.$("dispatcher-mobile-conversation") : this.$("dispatcher-expand")).focus({preventScroll: true});
      };
      this.buttons.set(key, button);
      return button;
    }
    dismissal(thread) {
      const id = thread.thread_id;
      const button = this.element("button", "quiet dispatch-dismiss", "Dismiss");
      button.dataset.dispatchThread = id; button.dataset.dispatchAction = "dismiss";
      button.setAttribute("aria-label", "Dismiss · " + thread.title);
      button.title = "Mark this response handled";
      button.setAttribute("aria-description", button.title);
      button.disabled = this.dismissing.has(id);
      const version = t => [t.checkpoint?.id, t.turn_completion?.id, t.attention_key].join(":");
      const displayed = version(thread);
      this.guardPress(button, () => {
        const current = this.model.items.find(item => item.thread.thread_id === id)?.thread;
        if (current && version(current) === displayed) return this.dismiss(current);
      });
      return button;
    }
    // Both dismissal and opening a conversation can write a receipt. Accept
    // one release on the same visible control within this workspace visit.
    guardPress(button, action) {
      const position = () => {
        if (!this.active || button.hidden || button.disabled || button.isConnected === false ||
            button.checkVisibility?.({opacityProperty: true, visibilityProperty: true}) === false) return;
        const {x, y, width, height} = button.getBoundingClientRect();
        if (width && height && button.contains(this.document.elementFromPoint(x + width / 2, y + height / 2))) {
          return [x, y, width, height].join(":");
        }
      };
      let press;
      const begin = key => { press = {key, activation: this.activation, position: position()}; };
      const cancel = () => { press = null; };
      const release = key => {
        const start = press;
        cancel();
        if (start && start.key === key && start.activation === this.activation &&
            start.position && start.position === position()) return action();
      };
      button.onpointerdown = event => { if (!event.button) begin(event.pointerId); };
      button.onpointerup = event => {
        if (!button.contains(this.document.elementFromPoint(event.clientX, event.clientY))) cancel();
      };
      button.onpointercancel = button.onblur = cancel;
      button.onkeydown = event => {
        if (!["Enter", " "].includes(event.key)) return;
        event.preventDefault();
        if (!event.repeat) begin(event.key);
      };
      button.onkeyup = event => {
        if (!["Enter", " "].includes(event.key)) return;
        event.preventDefault();
        if (this.document.activeElement === button) return release(event.key);
        cancel();
      };
      button.onclick = event => {
        // Keyboard activation is handled on keyup. Assistive technology can
        // also invoke a native button directly without any pointer sequence.
        if (!event?.detail && !event?.pointerType) return !press && position() && action();
        return release(event.pointerId ?? press?.key);
      };
      return cancel;
    }
    workCard(item) {
      const {thread, kind} = item, id = thread.thread_id;
      const button = this.element("button", "dispatch-work-item" + (item.unread ? " is-unread" : ""));
      button.dataset.kind = kind; button.dataset.dispatchThread = id;
      button.setAttribute("aria-current", String(this.model.visible.includes(id)));
      button.onclick = () => {
        if (this.active && this.threadButton(id) === button) return this.open(id);
      };
      button.append(this.element("span", "dispatch-item-title", thread.title || "Untitled conversation"));
      if (item.summary) button.append(this.element("span", "dispatch-item-summary", item.summary));
      const actions = this.element("span", "dispatch-item-actions");
      actions.append(this.element("span", "dispatch-item-state", item.label + (item.unread ? " · Unread" : "")),
        this.element("span", "dispatch-item-open", openLabel(item)));
      button.append(actions);
      const card = this.element("div", "dispatch-work-card");
      card.append(button);
      if (thread.can_handle_response && this.dismissThread) card.append(this.dismissal(thread));
      this.buttons.set("thread:" + id, button);
      return card;
    }
    emptyCanvas(first) {
      const canvas = this.$("dispatcher-empty");
      if (canvas.hidden) return;
      const heading = this.element("h1", "", first ? first.thread.title : "What would you like to work on?");
      const action = this.element("button", "primary", first ? openLabel(first) : "Write a request");
      action.onclick = () => {
        if (!this.active || canvas.hidden || !canvas.contains(action)) return;
        return first ? this.open(first.thread.thread_id) : this.$("message").focus();
      };
      canvas.replaceChildren(heading);
      if (first?.summary) canvas.append(this.element("p", "", first.summary));
      canvas.append(action);
    }
    render(items) {
      const signature = JSON.stringify([items.map(({thread, kind, label, unread, summary, time}) =>
        [thread.thread_id, thread.title, thread.response_state, thread.can_handle_response, thread.checkpoint?.id,
          thread.turn_completion?.id, thread.attention_key, kind, label, unread, summary, time]),
        this.model.receipts.map(({key, state, title, receipt}) => [key, state, title, receipt?.error, receipt?.body?.message]),
        this.model.visible, this.resultLimit, [...this.dismissing]]);
      if (signature === this.signature) return;
      this.signature = signature;
      if (!this.list) this.configureList();
      const focused = this.document.activeElement, dismiss = focused?.dataset?.dispatchAction === "dismiss";
      const previous = [...(this.buttons || [])];
      const index = previous.findIndex(([, button]) => button === focused ||
        (dismiss && button.dataset.dispatchThread === focused.dataset.dispatchThread));
      const key = previous[index]?.[0];
      const visibleFocus = this.inList(focused);
      const selected = this.panes.selected;
      const follow = this.inList(this.threadButton(selected));
      const top = this.list.scrollTop;
      this.buttons = new Map();
      let first, groups = 0;
      for (const [kind, sectionId, name, states] of sections) {
        const section = this.$(sectionId), list = section.querySelector(".dispatch-items");
        const entries = items.filter(item => item.kind === kind).sort((a, b) => Number(b.unread) - Number(a.unread) || b.time - a.time);
        first ||= entries[0];
        if (kind === "needs") this.waiting = entries;
        const receipts = this.model.receipts.filter(entry => states.includes(entry.state));
        const count = entries.length + receipts.length;
        section.hidden = !count;
        if (count) groups++;
        section.querySelector("small").textContent = String(count);
        const jump = this.jumps.get(kind);
        jump.hidden = !count;
        jump.textContent = name + " " + count;
        let limit = entries.length;
        if (kind === "results") {
          // Opening an unread result can move it past the page boundary.
          const unread = entries.filter(item => item.unread).length;
          const retained = entries.findLastIndex(item => this.model.visible.includes(item.thread.thread_id) ||
            item.thread.thread_id === this.lastOpened || "thread:" + item.thread.thread_id === key);
          this.resultLimit = Math.max(this.resultLimit, retained + 1 - unread);
          limit = unread + this.resultLimit;
        }
        const rows = entries.slice(0, limit).map(item => this.workCard(item));
        if (limit < entries.length) {
          const more = this.element("button", "quiet dispatch-more", "Earlier results (" + (entries.length - limit) + ")");
          more.onclick = () => {
            this.resultLimit += 8;
            this.render(this.model.items);
            this.reveal(this.threadButton(entries[limit].thread.thread_id), true);
          };
          rows.push(more);
          this.buttons.set("more", more);
        }
        for (const entry of receipts) rows.push(this.receiptButton(entry, kind));
        list.replaceChildren(...rows);
      }
      this.navigation.hidden = groups < 2;
      this.$("dispatcher-rail-empty").hidden = !!groups;
      this.emptyCanvas(first);
      this.reflectSelection();
      this.list.scrollTop = top;
      if (key) {
        const row = this.buttons.get(key) || [...this.buttons.values()][Math.min(index, this.buttons.size - 1)];
        const action = dismiss && this.buttons.has(key) && row.parentElement.querySelector(".dispatch-dismiss:enabled");
        const target = action || row || this.$("message");
        target.focus({preventScroll: true});
        if (visibleFocus) this.reveal(target);
      } else if (focused === this.next) {
        if (visibleFocus) this.reveal(this.document.activeElement);
      } else if (follow) this.reveal(this.threadButton(selected));
    }
  }
  root.DispatcherWorkspace = {Model, Workspace, describe};
  if (typeof module !== "undefined") module.exports = root.DispatcherWorkspace;
})(globalThis);
