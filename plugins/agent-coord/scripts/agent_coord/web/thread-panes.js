"use strict";

const paneViews = typeof module !== "undefined" ? require("./views.js").threadViews : threadViews;
// The shell owns layout and navigation. Each conversation keeps its own document,
// draft, scroll position and approval UI, while sharing the shell's event stream.
const paneLayout = (() => {
  function plan(count, width, height) {
    if (!count) return [];
    const columns = Math.max(1, Math.min(3, Math.floor(width / 360)));
    const rows = Math.max(1, Math.min(2, Math.floor(height / 300)));
    const slots = Math.min(count, columns * rows, 6);
    if (slots === 2 && columns >= 2) return [1, 1];
    let best = null;
    for (let cols = 1; cols <= Math.min(columns, slots); cols++) {
      if (Math.ceil(slots / cols) > rows) continue;
      const sizes = Array.from({length: cols}, (_, i) => Math.floor(slots / cols) + (i >= cols - slots % cols ? 1 : 0));
      const score = sizes.reduce((sum, n) => sum + n * Math.abs(Math.log((width / cols) / (height / n) / 1.35)), 0);
      if (!best || score < best.score) best = {sizes, score};
    }
    return best?.sizes || [1];
  }
  function arrange(ids, width, height) {
    const unique = [...new Set(ids)];
    const columns = plan(unique.length, width, height);
    const groups = Array.from({length: columns.reduce((a, b) => a + b, 0)}, () => []);
    unique.forEach((id, i) => groups[i % groups.length].push(id));
    return {columns, groups};
  }
  function shortcut(event) {
    if (event.isComposing || event.shiftKey || !event.ctrlKey || !event.altKey) return null;
    const key = event.code || event.key;
    if (event.metaKey) return key === "KeyT" || key.toLowerCase() === "t" ? "tile" : null;
    return ({ArrowLeft: "previous", ArrowRight: "next", Enter: "maximize"})[key] || null;
  }
  // Automatic tiling starts as columns. Manual splits can nest in either axis.
  function tree(layout) {
    if (layout.tree) return layout.tree;
    let slot = 0;
    return {axis: "horizontal", sizes: layout.widths || layout.columns.map(() => 1),
      children: layout.columns.map((count, column) => ({axis: "vertical",
        sizes: layout.heights?.[column] || Array(count).fill(1),
        children: Array.from({length: count}, () => ({slot: slot++}))}))};
  }
  function mapTree(node, fn) {
    if (!node.children) return fn(node);
    const pairs = node.children.map((child, i) => [mapTree(child, fn), node.sizes[i]]).filter(([child]) => child);
    if (!pairs.length) return null;
    if (pairs.length === 1) return pairs[0][0];
    return {...node, children: pairs.map(([child]) => child), sizes: pairs.map(([, size]) => size)};
  }
  function removeGroup(layout, index) {
    if (layout.tree) layout.tree = mapTree(layout.tree, node => node.slot === index ? null : {slot: node.slot > index ? node.slot - 1 : node.slot});
    else {
      let offset = 0;
      const column = layout.columns.findIndex(count => { const found = index < offset + count; offset += count; return found; });
      layout.columns[column]--; layout.columns = layout.columns.filter(Boolean);
      layout.widths = null; layout.heights = null;
    }
    layout.groups.splice(index, 1); layout.tabs.splice(index, 1);
  }
  function move(layout, id, target, edge = "center", position) {
    if (!layout.groups[target] || !["left", "right", "top", "bottom", "center"].includes(edge)) return false;
    const source = layout.groups.findIndex(group => group.includes(id));
    if (edge !== "center" && source === target && layout.groups[source].length === 1) return false;
    // Refer to the group itself: pruning an empty source can change its index.
    const destination = layout.groups[target];
    if (source >= 0) {
      const group = layout.groups[source], from = group.indexOf(id);
      if (source === target && position != null && from < position) position--;
      group.splice(from, 1);
      if (layout.tabs[source] === id) layout.tabs[source] = group[Math.min(from, group.length - 1)];
    }
    if (edge === "center") {
      destination.splice(position == null ? destination.length : Math.max(0, Math.min(position, destination.length)), 0, id);
      layout.tabs[target] = id;
    } else {
      const slot = layout.groups.length, leaf = {slot};
      layout.tree = mapTree(tree(layout), node => node.slot !== target ? node : {
        axis: edge === "left" || edge === "right" ? "horizontal" : "vertical", sizes: [1, 1],
        children: edge === "left" || edge === "top" ? [leaf, node] : [node, leaf]});
      layout.groups.push([id]); layout.tabs.push(id);
    }
    if (source >= 0 && !layout.groups[source].length) removeGroup(layout, source);
    if (!layout.order.includes(id)) layout.order.push(id);
    layout.selected = id; layout.maximized = null;
    return true;
  }
  function dropZone(rect, x, y) {
    if (!rect.width || !rect.height) return "center";
    const distances = [(x - rect.left) / rect.width, (rect.left + rect.width - x) / rect.width,
      (y - rect.top) / rect.height, (rect.top + rect.height - y) / rect.height];
    const closest = Math.min(...distances);
    return closest < .25 ? ["left", "right", "top", "bottom"][distances.indexOf(closest)] : "center";
  }
  return {plan, arrange, shortcut, tree, removeGroup, move, dropZone};
})();

class ThreadPanes {
  constructor({document, container, onFocus, onExit, onTile, onError, getDraft, onDraft, createPane = null, search = ""}) {
    Object.assign(this, {document, container, onFocus, onExit, onTile, onError, getDraft, onDraft, createPane, search});
    this.layouts = new Map(); this.records = new Map(); this.active = false; this.viewId = null;
    this.chrome = this.el("div", "pane-layout");
    this.deck = this.el("div", "pane-deck");
    if (this.createPane) this.deck.hidden = true;
    container.append(this.chrome, this.deck);
    const Resize = document.defaultView?.ResizeObserver;
    if (Resize) { this.observer = new Resize(() => { this.position(); this.onResize?.(); }); this.observer.observe(container); }
    document.defaultView?.addEventListener("resize", () => this.position());
    document.addEventListener?.("dragend", () => this.endDrag());
    document.addEventListener?.("drop", () => this.endDrag());
    document.addEventListener?.("dragleave", event => { if (!event.relatedTarget) this.clearDropPreview(); });
  }
  el(tag, className, text) {
    const element = this.document.createElement(tag);
    if (className) element.className = className;
    if (text != null) element.textContent = text;
    return element;
  }
  button(text, label, fn) {
    const button = this.el("button", "quiet", text); button.type = "button";
    button.title = label; button.setAttribute("aria-label", label); button.onclick = fn;
    return button;
  }
  get layout() { return this.layouts.get(this.viewId); }
  get tabLayout() { return this.layout?.presentation === "tabs"; }
  get selected() { return this.active ? this.layout?.selected || null : null; }
  get focusedRecord() { return this.records.get(this.selected); }
  tile(viewId, threads) {
    const open = threads.filter(t => t.attention !== "archived");
    if (!open.length) return false;
    const previous = this.layouts.get(viewId);
    const available = new Map(open.map(t => [t.thread_id, t]));
    // Re-tiling keeps established order even when activity changes list sorting.
    const old = (previous?.order || []).filter(id => available.has(id));
    const ids = [...new Set([...old, ...available.keys()])];
    for (const thread of open) this.record(thread);
    this.active = true; this.viewId = viewId; this.container.hidden = false;
    const rect = this.container.getBoundingClientRect();
    const layout = paneLayout.arrange(ids, rect.width, rect.height);
    layout.order = ids;
    layout.tabs = layout.groups.map(group => previous?.tabs.find(id => group.includes(id)) || group[0]);
    layout.selected = ids.includes(previous?.selected) ? previous.selected : ids[0];
    layout.tabs[layout.groups.findIndex(group => group.includes(layout.selected))] = layout.selected;
    layout.maximized = null;
    this.layouts.set(viewId, layout); this.render();
    this.onFocus?.(layout.selected, {restored: true}); return true;
  }
  show(viewId) {
    if (!this.layouts.get(viewId)?.groups.length) return false;
    this.viewId = viewId; this.active = true; this.container.hidden = false;
    this.render(); this.onFocus?.(this.selected, {restored: true}); return true;
  }
  hide() {
    this.endDrag();
    this.active = false; this.container.hidden = true;
    for (const record of this.records.values()) record.api?.setActive(false);
  }
  record(thread) {
    let record = this.records.get(thread.thread_id);
    if (record) { record.thread = thread; return record; }
    record = {thread, element: null, frame: null, source: null, input: null, api: null, initialDraft: this.getDraft?.(thread.thread_id)};
    this.records.set(thread.thread_id, record); return record;
  }
  ensurePane(record, body) {
    if (!this.createPane) {
      this.ensureFrame(record);
      return;
    }
    if (record.element) return;
    const source = {};
    record.source = source;
    const created = this.createPane({
      id: record.thread.thread_id,
      thread: record.thread,
      document: this.document,
      container: body,
      source,
      onFocus: () => this.focused(source),
      onDraft: draft => this.draft(source, draft),
      onThreadChange: updated => this.changed(source, updated),
      onError: this.onError,
    });
    record.element = created?.element || created;
    record.input = created?.input || null;
    if (created?.api) this.attach(source, created.api);
  }
  ensureFrame(record) {
    if (record.frame || this.createPane) return;
    const frame = record.frame = this.el("iframe", "conversation-pane-frame");
    frame.title = "Conversation · " + record.thread.title;
    const query = new URLSearchParams(this.search); query.set("pane", "1");
    frame.src = "/?" + query + "#" + encodeURIComponent(record.thread.thread_id);
    frame.hidden = true;
    // Frames stay in the deck for their lifetime: moving an iframe between DOM
    // parents reloads it and loses the draft/selection/scroll state.
    this.deck.append(frame);
  }
  attach(source, api) {
    const record = this.from(source);
    if (!record) return false;
    record.api = api;
    if (record.initialDraft) { api.restoreDraft(record.initialDraft); record.initialDraft = null; }
    const isVisible = record.element ? !record.element.hidden : !record.frame?.hidden;
    api.setActive(this.active && this.selected === record.thread.thread_id && Boolean(this.document.hasFocus?.() ?? true));
    this.position();
    if (record.focusOnAttach && this.active && this.selected === record.thread.thread_id && isVisible) api.focus();
    delete record.focusOnAttach;
    if (record.messageTarget != null) {
      api.focusMessage?.(record.messageTarget);
      delete record.messageTarget;
    }
    return true;
  }
  from(source) {
    if (source == null) return undefined;
    if (typeof source === "string") return this.records.get(source);
    return [...this.records.values()].find(r => r.source === source || r.frame?.contentWindow === source);
  }
  focused(source) {
    const record = this.from(source);
    const isVisible = record?.element ? !record.element.hidden : !record?.frame?.hidden;
    if (record && this.active && isVisible) this.focus(record.thread.thread_id, false);
  }
  changed(source, thread) {
    const record = this.from(source);
    if (!record || thread.thread_id !== record.thread.thread_id) return;
    record.thread = thread;
    for (const button of this.chrome.querySelectorAll("[data-pane-thread]")) {
      if (button.dataset.paneThread !== thread.thread_id) continue;
      button.textContent = thread.title;
      button.title = thread.title + (thread.unread_result ? " · New response" : "");
      button.dataset.status = thread.response_state || "";
      button.dataset.needsAction = String(paneViews.needsAction(thread));
      button.dataset.unread = thread.unread_result ? "true" : "false";
    }
  }
  receive(batch) { for (const record of this.records.values()) record.api?.receive(batch); }
  refresh() { for (const record of this.records.values()) record.api?.refresh(); }
  draft(source, draft) {
    const record = this.from(source);
    if (record) this.onDraft?.(record.thread.thread_id, draft);
  }
  exportDraft(id) { return this.records.get(id)?.api?.exportDraft(); }
  focus(id, moveFocus = true) {
    if (!this.active) return false;
    const index = this.layout.groups.findIndex(group => group.includes(id));
    if (index < 0) return false;
    const changed = this.layout.tabs[index] !== id;
    this.layout.tabs[index] = id; this.layout.selected = id;
    if (this.layout.maximized != null) this.layout.maximized = index;
    if (changed) this.render(); else this.position();
    for (const record of this.records.values()) record.api?.setActive(record.thread.thread_id === id);
    for (const pane of this.chrome.querySelectorAll(".thread-pane")) pane.classList.toggle("pane-focused", Number(pane.dataset.slot) === index);
    if (moveFocus) {
      const record = this.records.get(id);
      if (record?.api) record.api.focus();
      else if (record) record.focusOnAttach = true;
    }
    this.onFocus?.(id); return true;
  }
  open(thread) {
    if (this.focus(thread.thread_id)) return;
    this.record(thread);
    if (!this.layout.order.includes(thread.thread_id)) this.layout.order.push(thread.thread_id);
    const index = Math.max(0, this.layout.groups.findIndex(group => group.includes(this.selected)));
    this.layout.groups[index].push(thread.thread_id); this.focus(thread.thread_id);
  }
  cycle(direction) {
    if (!this.active) return;
    const ids = this.layout.tabs, index = ids.indexOf(this.selected);
    this.focus(ids[(index + direction + ids.length) % ids.length]);
  }
  maximize(index = this.layout?.groups.findIndex(group => group.includes(this.selected))) {
    if (!this.active || index < 0) return;
    this.layout.maximized = this.layout.maximized === index ? null : index;
    this.render(); this.focus(this.layout.tabs[index]);
  }
  close(index) {
    const layout = this.layout, id = layout.tabs[index];
    if (this.workspaceClose) { this.workspaceClose(id); return; }
    if (this.tabLayout && this.closeConversation) { this.closeConversation(id); return; }
    const group = layout.groups[index]; group.splice(group.indexOf(id), 1);
    if (group.length) layout.tabs[index] = group[0];
    else paneLayout.removeGroup(layout, index);
    layout.order = layout.order.filter(value => value !== id);
    layout.maximized = null;
    if (!layout.groups.length) { this.hide(); this.onExit?.(); return; }
    layout.selected = layout.tabs[Math.min(index, layout.tabs.length - 1)];
    // Keep the conversation mounted so closing a pane never discards a draft.
    this.render(); this.focus(layout.selected);
  }
  moveThread(thread, slot, edge = "center", position) {
    if (!this.active || !paneLayout.move(this.layout, thread.thread_id, slot, edge, position)) return false;
    this.record(thread); this.render(); this.focus(thread.thread_id); this.onLayoutChange?.(); return true;
  }
  startDrag(thread, event) {
    if (!thread?.thread_id || thread.thread_id === "new-session" || this.canDrag?.(thread) === false) return false;
    this.endDrag(); this.dragging = thread;
    event.dataTransfer.effectAllowed = "move";
    event.dataTransfer.setData("text/plain", thread.thread_id);
    this.dropSurfaces = [];
    const targets = this.active ? (this.slots || []).filter(({pane}) => !pane.hidden)
      .map(({pane, body}) => ({body, slot: Number(pane.dataset.slot)})) : this.dragTargets?.() || [];
    for (const {body, slot} of targets) {
      const surface = this.el("div", "pane-drop-surface"), preview = this.el("div", "pane-drop-preview");
      surface.setAttribute("aria-hidden", "true"); surface.append(preview);
      const rect = body.getBoundingClientRect();
      Object.assign(surface.style, {left: rect.left + "px", top: rect.top + "px", width: rect.width + "px", height: rect.height + "px"});
      surface.ondragover = drag => {
        const edge = paneLayout.dropZone(surface.getBoundingClientRect(), drag.clientX, drag.clientY);
        this.clearDropPreview();
        if (!this.acceptsDrop(slot, edge)) return;
        drag.preventDefault(); drag.dataTransfer.dropEffect = "move";
        surface.dataset.edge = edge;
        preview.textContent = edge === "center" ? "Move to pane" : "Split " + ({top: "above", bottom: "below"}[edge] || edge);
      };
      surface.ondragleave = () => { delete surface.dataset.edge; };
      surface.ondrop = drop => this.drop(drop, slot, paneLayout.dropZone(surface.getBoundingClientRect(), drop.clientX, drop.clientY));
      this.document.body.append(surface); this.dropSurfaces.push(surface);
    }
    return true;
  }
  acceptsDrop(slot, edge) {
    if (!this.dragging || this.canDrag?.(this.dragging) === false) return false;
    const groups = this.active ? this.layout.groups : this.dragGroups?.();
    const group = groups?.[slot];
    return !!group && !(edge !== "center" && group.length === 1 && group[0] === this.dragging.thread_id);
  }
  clearDropPreview() {
    for (const surface of this.dropSurfaces || []) delete surface.dataset.edge;
    for (const tab of this.chrome.querySelectorAll("[data-drop-side]")) delete tab.dataset.dropSide;
  }
  endDrag() {
    if (!this.dragging) return;
    this.dragging = null; this.clearDropPreview();
    for (const surface of this.dropSurfaces || []) surface.remove();
    this.dropSurfaces = []; this.onDragEnd?.();
  }
  drop(event, slot, edge, position) {
    if (!this.acceptsDrop(slot, edge)) return;
    event.preventDefault(); event.stopPropagation();
    const thread = this.dragging;
    this.endDrag();
    if (this.onDrop) this.onDrop(thread, slot, edge, position);
    else this.moveThread(thread, slot, edge, position);
  }
  bindTabDrop(element, slot, position) {
    const insertion = event => {
      const after = position != null && event.clientX >= element.getBoundingClientRect().left + element.getBoundingClientRect().width / 2;
      return {after, index: position == null ? undefined : position + (after ? 1 : 0)};
    };
    element.ondragover = event => {
      if (!this.acceptsDrop(slot, "center")) return;
      event.preventDefault(); event.stopPropagation(); event.dataTransfer.dropEffect = "move";
      this.clearDropPreview(); element.dataset.dropSide = insertion(event).after ? "after" : "before";
    };
    element.ondragleave = () => { delete element.dataset.dropSide; };
    element.ondrop = event => this.drop(event, slot, "center", insertion(event).index);
  }
  keydown(event) {
    if (this.dragging && event.key === "Escape") { this.endDrag(); event.preventDefault(); return true; }
    if (event.target?.closest?.("dialog[open]")) return false;
    if ((event.key === "Escape" || event.key === "Esc" || event.code === "Escape") && this.active && this.layout.maximized != null &&
        !event.target?.closest?.("#rename-form")) {
      event.preventDefault(); this.layout.maximized = null; this.render(); this.focus(this.selected); return true;
    }
    if (event.defaultPrevented) return false;
    const command = paneLayout.shortcut(event);
    if (command === "tile") { event.preventDefault(); this.onTile?.(); return true; }
    if (!this.active) return false;
    if (command === "previous" || command === "next") { event.preventDefault(); this.cycle(command === "next" ? 1 : -1); return true; }
    if (command === "maximize") {
      event.preventDefault(); this.maximize(); return true;
    }
    return false;
  }
  render() {
    const layout = this.layout;
    this.chrome.replaceChildren(); this.slots = [];
    this.chrome.classList.toggle("pane-maximized", layout.maximized != null);
    this.chrome.classList.toggle("pane-manual-layout", !!layout.tree);
    if (layout.tree) {
      const build = node => {
        if (!node.children) return this.renderPane(node.slot);
        const branch = this.el("div", "pane-branch " + node.axis);
        node.children.forEach((child, index) => {
          if (index) branch.append(this.splitter(branch, index, node.axis, null, node));
          const element = build(child); element.style.flexGrow = String(node.sizes[index]); branch.append(element);
        });
        branch.hidden = [...branch.children].every(child => child.hidden || child.classList.contains("pane-divider"));
        return branch;
      };
      const root = build(layout.tree); root.style.flexGrow = "1";
      this.chrome.append(root); this.position(); return;
    }
    let index = 0;
    layout.columns.forEach((count, column) => {
      if (column) this.chrome.append(this.splitter(this.chrome, column, "horizontal"));
      const col = this.el("div", "pane-column");
      col.style.flexGrow = String(layout.widths?.[column] || 1);
      this.chrome.append(col);
      for (let row = 0; row < count; row++, index++) {
        const slot = index;
        if (row) col.append(this.splitter(col, row, "vertical", column));
        const pane = this.renderPane(slot);
        pane.style.flexGrow = String(layout.heights?.[column]?.[row] || 1);
        if (!pane.hidden && layout.maximized != null) col.classList.add("maximized-column");
        col.append(pane);
      }
    });
    this.position();
  }
  renderPane(slot) {
    const layout = this.layout;
    const pane = this.el("section", "thread-pane"); pane.dataset.slot = String(slot);
    pane.hidden = layout.maximized != null && layout.maximized !== slot;
    pane.setAttribute("aria-label", "Conversation pane " + (slot + 1));
    const header = this.el("div", "pane-header"), tabs = this.el("div", this.tabLayout ? "pane-tabs conversation-tabs" : "pane-tabs");
    tabs.setAttribute("role", "tablist");
    tabs.setAttribute("aria-label", (this.tabLayout ? "Conversation tabs in group " : "Threads in pane ") + (slot + 1));
    this.bindTabDrop(tabs, slot);
    if (this.tabLayout && slot === 0) {
      for (const item of this.navigationTabs?.() || []) {
        const wrapper = this.el("div", "conversation-tab" + (item.close ? "" : " overview-tab"));
        const tab = this.button(item.title, item.title, item.select); tab.className = "conversation-tab-select";
        if (!item.close) tab.innerHTML = '<svg viewBox="0 0 24 24" width="18" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 12h-6l-2 3h-4l-2-3H2 M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11Z"/></svg>';
        tab.setAttribute("role", "tab"); tab.setAttribute("aria-selected", "false");
        wrapper.append(tab);
        if (item.close) {
          const close = this.button("×", "Close tab · " + item.title, item.close);
          close.className = "conversation-tab-close"; wrapper.append(close);
        }
        tabs.append(wrapper);
      }
    }
    for (const id of layout.groups[slot]) {
      const thread = this.records.get(id).thread;
      const tab = this.button(thread.title, thread.title, event =>
        this.tabLayout && event?.shiftKey ? this.closeConversation?.(id) : this.focus(id));
      const wrapper = this.tabLayout ? this.el("div", "conversation-tab") : tab;
      if (this.tabLayout) {
        tab.className = "conversation-tab-select";
        wrapper.dataset.selected = String(layout.tabs[slot] === id);
        const close = this.button("×", "Close tab · " + thread.title, () => this.closeConversation?.(id));
        close.className = "conversation-tab-close";
        wrapper.append(tab, close);
      }
      tab.dataset.paneThread = id; tab.dataset.status = thread.response_state || "";
      tab.dataset.needsAction = String(paneViews.needsAction(thread));
      tab.dataset.unread = thread.unread_result ? "true" : "false";
      tab.setAttribute("role", "tab"); tab.setAttribute("aria-selected", String(layout.tabs[slot] === id));
      tab.tabIndex = layout.tabs[slot] === id ? 0 : -1;
      tab.draggable = true; tab.title += " · Drag to an edge to split";
      tab.ondragstart = event => { if (!this.startDrag(thread, event)) event.preventDefault(); };
      tab.ondragend = () => this.endDrag();
      this.bindTabDrop(wrapper, slot, layout.groups[slot].indexOf(id));
      if (wrapper !== tab) this.bindTabDrop(tab, slot, layout.groups[slot].indexOf(id));
      tab.onkeydown = event => {
        if (this.tabLayout && event.key === "Delete" && !event.ctrlKey && !event.altKey && !event.metaKey) {
          event.preventDefault(); this.closeConversation?.(id); return;
        }
        if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key) || event.ctrlKey || event.altKey || event.metaKey) return;
        event.preventDefault(); const group = layout.groups[slot], current = group.indexOf(id);
        const next = event.key === "Home" ? 0 : event.key === "End" ? group.length - 1 : (current + (event.key === "ArrowRight" ? 1 : -1) + group.length) % group.length;
        this.focus(group[next], false);
        this.chrome.querySelector('[data-pane-thread="' + CSS.escape(group[next]) + '"]')?.focus();
      };
      tabs.append(wrapper);
    }
    header.append(tabs, this.button(layout.maximized === slot ? "↙" : "⤢", layout.maximized === slot ? "Restore panes" : "Maximize pane (Ctrl+Alt+Enter)", () => this.maximize(slot)));
    if (!this.tabLayout) header.append(this.button("×", "Close pane — keep thread and draft", () => this.close(slot)));
    const body = this.el("div", "pane-content");
    pane.append(header, body); this.slots.push({pane, body, id: layout.tabs[slot]});
    return pane;
  }
  position() {
    if (!this.active || !this.slots) return;
    const origin = this.container.getBoundingClientRect(), visible = new Set();
    for (const {pane, body, id} of this.slots) {
      if (pane.hidden) continue;
      const record = this.records.get(id);
      if (!record) continue;
      visible.add(id);
      if (this.createPane) {
        const savedScroll = record.element ? record.api?.exportDraft?.()?.scroll : null;
        this.ensurePane(record, body);
        if (record.element) {
          record.element.hidden = false;
          if (record.element.parentNode !== body && (!Array.isArray(body.children) || !body.children.includes(record.element))) {
            body.replaceChildren(record.element);
          }
          if (Number.isFinite(savedScroll)) record.api?.restoreScroll?.(savedScroll);
        }
      } else {
        this.ensureFrame(record);
        const rect = body.getBoundingClientRect();
        record.frame.style.left = (rect.left - origin.left) + "px";
        record.frame.style.top = (rect.top - origin.top) + "px";
        record.frame.style.width = rect.width + "px";
        record.frame.style.height = rect.height + "px";
      }
      pane.classList.toggle("pane-focused", id === this.selected);
    }
    for (const [id, record] of this.records) {
      if (record.element) record.element.hidden = !visible.has(id);
      if (record.frame) record.frame.hidden = !visible.has(id);
      record.api?.setActive(visible.has(id) && id === this.selected && Boolean(this.document.hasFocus?.() ?? true));
    }
  }
  splitter(parent, index, direction, column, node) {
    const horizontal = direction === "horizontal";
    const divider = this.el("div", "pane-divider " + direction);
    divider.tabIndex = 0; divider.setAttribute("role", "separator");
    divider.setAttribute("aria-orientation", horizontal ? "vertical" : "horizontal");
    divider.setAttribute("aria-label", horizontal ? "Resize pane columns" : "Resize pane rows");
    divider.setAttribute("aria-valuemin", "15"); divider.setAttribute("aria-valuemax", "85"); divider.setAttribute("aria-valuenow", "50");
    const resize = ratio => {
      const siblings = [...parent.children].filter(el => !el.classList.contains("pane-divider"));
      const a = siblings[index - 1], b = siblings[index]; if (!a || !b) return;
      const sum = Number(a.style.flexGrow) + Number(b.style.flexGrow);
      ratio = Math.max(.15, Math.min(.85, ratio));
      a.style.flexGrow = String(sum * ratio); b.style.flexGrow = String(sum * (1 - ratio));
      divider.setAttribute("aria-valuenow", String(Math.round(ratio * 100)));
      const values = siblings.map(el => Number(el.style.flexGrow));
      if (node) node.sizes = values;
      else if (horizontal) this.layout.widths = values;
      else { this.layout.heights ||= {}; this.layout.heights[column] = values; }
      this.position();
    };
    divider.onkeydown = event => {
      const keys = horizontal ? ["ArrowLeft", "ArrowRight"] : ["ArrowUp", "ArrowDown"];
      if (!keys.includes(event.key)) return;
      event.preventDefault(); resize(Number(divider.getAttribute("aria-valuenow")) / 100 + (event.key === keys[0] ? -.05 : .05));
    };
    divider.onpointerdown = event => {
      if (event.button !== 0) return;
      event.preventDefault(); divider.setPointerCapture(event.pointerId);
      const a = divider.previousElementSibling.getBoundingClientRect(), b = divider.nextElementSibling.getBoundingClientRect();
      this.container.classList.add("pane-resizing");
      divider.onpointermove = move => resize(horizontal ? (move.clientX - a.left) / (b.right - a.left) : (move.clientY - a.top) / (b.bottom - a.top));
      const end = () => { divider.onpointermove = null; this.container.classList.remove("pane-resizing"); };
      divider.onpointerup = divider.onpointercancel = divider.onlostpointercapture = end;
    };
    return divider;
  }
}

function createPaneConversation({id, thread, document, state, api, onFocus, onDraft, onThreadChange, onError}) {
  const el = (tag, className, text) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  };
  const root = el("div", "pane-conversation");
  root.dataset.threadId = id;

  const header = el("header", "pane-conversation-head conversation-head");
  const heading = el("div", "conversation-heading");
  const titleEl = el("h2", "pane-thread-title thread-title", thread?.title || "Conversation");
  titleEl.tabIndex = 0;
  heading.append(titleEl);
  const actionsEl = el("div", "session-actions");
  const statusEl = el("span", "pane-status status");
  statusEl.setAttribute("role", "status");
  actionsEl.append(statusEl);
  header.append(heading, actionsEl);

  const timelineEl = el("div", "pane-timeline timeline");
  timelineEl.tabIndex = -1;
  timelineEl.setAttribute("role", "log");
  timelineEl.setAttribute("aria-label", "Conversation");

  const requestsEl = el("div", "pane-requests requests");
  requestsEl.setAttribute("aria-live", "polite");
  requestsEl.hidden = true;

  const composerEl = el("form", "pane-composer composer");
  const attachmentsEl = el("section", "image-attachments pane-image-attachments");
  attachmentsEl.setAttribute("aria-label", "Attached images");
  attachmentsEl.setAttribute("aria-live", "polite");
  attachmentsEl.hidden = true;
  const inputEl = el("textarea", "pane-message");
  inputEl.rows = 1;
  inputEl.maxLength = 100000;
  inputEl.placeholder = "Message agent…";
  inputEl.setAttribute("aria-label", "Message");
  const footerEl = el("div", "composer-footer pane-composer-footer");
  const attachBtn = el("button", "quiet pane-attach", "+");
  attachBtn.type = "button";
  attachBtn.setAttribute("aria-label", "Attach images");
  attachBtn.title = "Attach images";
  const pickerEl = el("input", "pane-image-picker");
  pickerEl.type = "file";
  pickerEl.accept = "image/png,image/jpeg,image/webp,image/gif";
  pickerEl.multiple = true;
  pickerEl.hidden = true;
  const stopBtn = el("button", "quiet pane-stop", "Stop");
  stopBtn.type = "button";
  stopBtn.hidden = true;
  const sendBtn = el("button", "primary composer-icon pane-send", "↑");
  sendBtn.type = "submit";
  sendBtn.setAttribute("aria-label", "Send message");
  sendBtn.title = "Send message";
  footerEl.append(attachBtn, pickerEl, stopBtn, sendBtn);
  composerEl.append(attachmentsEl, inputEl, footerEl);

  const dropHint = el("div", "image-drop-hint pane-drop-hint");
  dropHint.hidden = true;
  dropHint.append(el("strong", null, "Drop images to attach"), el("span", null, "PNG, JPEG, WebP, or GIF · Up to 4 images, 5 MiB each"));

  root.append(header, timelineEl, requestsEl, composerEl, dropHint);

  let active = false, transferLocked = false, sending = false, following = true, restoredScroll = null, seenSignature = "";
  let currentThread = {...thread, thread_id: id};
  let detail = state?.conversations?.get(id)?.detail || null;
  let refreshPending = null, refreshTimer = null, msgCounter = 0;
  const optimistic = [];
  const openDisclosures = new Set();
  // Deferred turn work loaded on demand; kept on the shared conversation entry
  // when one exists so the primary timeline and this pane fetch it once.
  const localHydrated = new Map(), loadingTurns = new Map(), deferredErrors = new Map();
  const hydratedTurns = () => state?.conversations?.get(id) ? (state.conversations.get(id).hydratedTurns ||= new Map()) : localHydrated;
  const draftState = {
    mentions: state?.mentions?.snapshot?.(id, state?.drafts?.get(id) || "") || [],
  };
  // Images live in the shared attachment drafts, keyed by thread, so a draft
  // moves intact between this pane and the primary composer.
  const Attachments = globalThis.ChatImageAttachments;
  const attachments = state?.attachments?.bindSurface ? state.attachments
    : Attachments ? new Attachments({document, getThread: () => id, canAttach: () => canAttach(), onError: error => onError?.(error)})
    : null;
  const draftImages = () => attachments?.items(id) || [];
  inputEl.value = state?.drafts?.get(id) || "";

  const extractText = item => {
    if (!item) return "";
    if (typeof item.text === "string") return item.text;
    if (Array.isArray(item.content)) {
      return item.content.map(part => typeof part === "string" ? part : part?.text || "").filter(Boolean).join("\n");
    }
    return "";
  };

  const isRunning = () => Boolean(
    detail?.running ||
    currentThread?.status === "running" ||
    currentThread?.response_state === "working"
  );

  const canWrite = () => Boolean(
    currentThread?.browser_session !== false &&
    currentThread?.attention !== "archived" &&
    !transferLocked
  );
  const canAttach = () => Boolean(attachments) && canWrite() && !composerEl.hidden;

  function renderChrome() {
    const work = detail?.work_thread || currentThread;
    titleEl.textContent = work?.title || "Conversation";
    const runningNow = isRunning();
    const statusLabel = work?.attention === "archived" ? "Closed"
      : work?.status === "stalled" ? "Stalled"
      : work?.status === "needs input" || detail?.requests?.length ? "Needs input"
      : runningNow ? "Working"
      : work?.response_state === "failed" ? "Failed"
      : work?.browser_session === false ? "Read only"
      : work?.work_phase || "";
    statusEl.textContent = statusLabel;
    statusEl.hidden = !statusLabel;
    const writable = canWrite();
    composerEl.hidden = work?.browser_session === false || work?.attention === "archived";
    inputEl.disabled = !writable;
    const pending = Boolean(attachments?.pending(id));
    sendBtn.disabled = !writable || sending || pending || (!inputEl.value.trim() && !draftImages().length);
    stopBtn.hidden = !runningNow || !writable;
    attachBtn.hidden = !attachments;
    attachBtn.disabled = !canAttach();
    if (attachBtn.disabled) highlightDrop(false);
    renderAttachments();
  }

  function renderAttachments() {
    return attachments?.renderArea ? attachments.renderArea(attachmentsEl, id, canAttach()) : false;
  }

  function highlightDrop(active) {
    root.classList.toggle("image-drag-over", Boolean(active));
    dropHint.hidden = !active;
  }

  function renderRequests() {
    const reqs = detail?.requests || [];
    requestsEl.replaceChildren();
    requestsEl.hidden = !reqs.length;
    for (const req of reqs) {
      const card = el("div", "request-card");
      card.dataset.requestId = String(req.id ?? req.request_key ?? "");
      const summary = el("p", "request-summary", req.description || req.command || req.title || "Approval needed");
      const controls = el("div", "request-actions");
      for (const [label, decision, cls] of [["Approve", "accept", "primary"], ["Decline", "decline", "quiet"]]) {
        const btn = el("button", cls, label);
        btn.type = "button";
        btn.onclick = async () => {
          btn.disabled = true;
          try {
            const reqId = req.id ?? req.request_key;
            await api("sessions/" + encodeURIComponent(id) + "/requests/" + encodeURIComponent(reqId), {decision});
            await loadDetail();
            state?.refreshList?.();
          } catch (error) {
            btn.disabled = false;
            onError?.(error);
          }
        };
        controls.append(btn);
      }
      card.append(summary, controls);
      requestsEl.append(card);
    }
  }

  const make = (tag, text, className) => el(tag, className, text);
  const workText = item => globalThis.TurnWork ? TurnWork.itemText(item) : extractText(item) || String(item.output || "");

  function messageArticle(item, turn, turnIndex) {
    const article = el("article", "message " + (item.type === "userMessage" ? "user" : "agent"));
    article.tabIndex = -1;
    article.dataset.turnId = String(turn.id ?? turnIndex);
    if (item.id != null) {
      article.dataset.itemId = String(item.id);
      article.dataset.messageId = String(item.id);
    }
    const text = extractText(item);
    const body = el("div", item.type === "agentMessage" ? "text markdown" : "text");
    if (item.type === "agentMessage" && globalThis.messageMarkdown?.render) {
      body.innerHTML = globalThis.messageMarkdown.render(text);
    } else {
      body.textContent = text;
    }
    const images = item.type === "userMessage" ? (item.content || []).filter(part => part?.type === "image") : [];
    if (images.length) Attachments?.appendPreviews(document, body, images);
    article.append(body);
    return article;
  }

  function toolRow(item, turn, turnIndex) {
    const key = String(item.id ?? (turn.id ?? turnIndex) + ":" + (turn.items || []).indexOf(item));
    const row = el("details", "tool");
    row.dataset.id = key;
    row.dataset.status = item.status || "";
    if (openDisclosures.has(key)) row.open = true;
    const text = workText(item);
    row.append(globalThis.TurnWork ? TurnWork.toolSummary(make, item, text) : el("summary", "tool-summary", item.tool || item.type || "Tool"));
    if (item.statusReason) row.append(el("p", null, item.statusReason));
    if (item.type === "contextCompaction" && globalThis.TurnWork) {
      row.append(...TurnWork.workBody(make, item, text, globalThis.messageMarkdown?.render ? markdown => globalThis.messageMarkdown.render(markdown) : null));
    } else if (text) row.append(el("pre", "tool-output", text));
    return row;
  }

  function deferredWorkGroup(item, turn, turnIndex) {
    const group = TurnWork.workGroup(make, turn, turn.id ?? turnIndex, TurnWork.counts(turn, item));
    const loadError = deferredErrors.get(turn.id);
    const notice = el("p", "empty", loadError || "Loading tool calls…");
    notice.setAttribute("role", "status");
    group.append(notice);
    if (loadError && turn.id != null) {
      const retry = el("button", "quiet tool-complete", "Retry");
      retry.type = "button";
      retry.onclick = () => hydrateDeferredWork(turn.id);
      group.append(retry);
    }
    if (turn.id != null) {
      group.addEventListener?.("toggle", () => { if (group.open) hydrateDeferredWork(turn.id); });
      if (openDisclosures.has(group.dataset.id)) {
        group.open = true;
        hydrateDeferredWork(turn.id);
      }
    }
    return group;
  }

  function hydrateDeferredWork(turnId) {
    if (turnId == null) return null;
    if (loadingTurns.has(turnId)) return loadingTurns.get(turnId);
    deferredErrors.delete(turnId);
    const request = Promise.resolve()
      .then(() => api("sessions/" + encodeURIComponent(id) + "/turns/" + encodeURIComponent(turnId) + "/full"))
      .then(response => {
        const fullTurn = response?.turn;
        if (!fullTurn) return;
        const hydrated = hydratedTurns();
        hydrated.delete(turnId);
        hydrated.set(turnId, fullTurn);
        while (hydrated.size > 16) hydrated.delete(hydrated.keys().next().value);
        openDisclosures.add("turn-work:" + turnId);
        renderTimeline();
      })
      .catch(error => {
        deferredErrors.set(turnId, error?.message || "Could not load tool calls.");
        renderTimeline();
      })
      .finally(() => loadingTurns.delete(turnId));
    loadingTurns.set(turnId, request);
    return request;
  }

  // A refreshed read returns the deferred placeholder again; reuse loaded work.
  function turnItems(turn) {
    const items = turn.items || [];
    const hydrated = turn.id != null && items.some(item => item?.type === "deferredTurnWork") ? hydratedTurns().get(turn.id) : null;
    return hydrated?.items || items;
  }

  function renderTimeline() {
    const previousBottom = timelineEl.scrollHeight
      ? (timelineEl.scrollHeight - timelineEl.scrollTop - (timelineEl.clientHeight || 0) < 80)
      : following;
    for (const disc of timelineEl.querySelectorAll?.("details") || []) {
      if (disc.dataset?.id) {
        if (disc.open) openDisclosures.add(disc.dataset.id);
        else openDisclosures.delete(disc.dataset.id);
      }
    }
    const nodes = [];
    const turns = detail?.thread?.turns || [];
    const coordMessages = detail?.coordinationMessages || [];
    for (const msg of coordMessages) {
      const row = el("article", "message system");
      if (msg.id != null) row.dataset.agentMessageId = String(msg.id);
      row.tabIndex = -1;
      row.append(el("div", "text", msg.body || msg.summary || msg.subject || "Coordination message"));
      nodes.push(row);
    }
    const work = globalThis.TurnWork;
    turns.forEach((turn, turnIndex) => {
      // A finished turn's reasoning, plans and tool calls collapse into one
      // drawer at the first work item, as in the primary timeline.
      let group = null;
      const items = turnItems(turn);
      for (const item of items) {
        if (item.type === "userMessage" || item.type === "agentMessage") {
          nodes.push(messageArticle(item, turn, turnIndex));
        } else if (item.type === "deferredTurnWork") {
          if (work?.finished(turn)) nodes.push(deferredWorkGroup(item, turn, turnIndex));
        } else if (work?.groupable(item, turn)) {
          if (!group) {
            group = work.workGroup(make, turn, turn.id ?? turnIndex, work.counts({...turn, items}));
            if (openDisclosures.has(group.dataset.id)) group.open = true;
            nodes.push(group);
          }
          group.append(toolRow(item, turn, turnIndex));
        } else {
          nodes.push(toolRow(item, turn, turnIndex));
        }
      }
      if (turn.error) nodes.push(el("p", "empty", turn.error.message || "This turn failed."));
    });
    for (const pendingItem of optimistic) {
      const article = el("article", "message user message-optimistic");
      article.dataset.clientMessageId = pendingItem.id;
      const body = el("div", "text", pendingItem.text);
      if (pendingItem.images?.length) Attachments?.appendPreviews(document, body, pendingItem.images);
      article.append(body);
      nodes.push(article);
    }
    if (!nodes.length) {
      // The pane header already states "Working" while a turn runs.
      if (!isRunning()) nodes.push(el("p", "muted pane-empty", "No messages yet."));
    }
    timelineEl.replaceChildren(...nodes);
    if (restoredScroll !== null) {
      timelineEl.scrollTop = restoredScroll;
      restoredScroll = null;
    } else if (previousBottom || following) {
      timelineEl.scrollTop = timelineEl.scrollHeight || 0;
    }
  }

  function renderAll() {
    renderChrome();
    renderRequests();
    renderTimeline();
  }

  function exportDraft() {
    return {
      text: inputEl.value,
      mentions: draftState.mentions.slice(),
      images: draftImages().slice(),
      scroll: timelineEl.scrollTop,
      following,
    };
  }

  function syncDraftOut() {
    if (state?.drafts) state.drafts.set(id, inputEl.value);
    renderChrome();
    onDraft?.(exportDraft());
  }

  async function markSeen() {
    const work = detail?.work_thread || currentThread;
    if (!active || !(document.hasFocus?.() ?? true) || !work) return;
    const cpId = work.checkpoint?.id || 0, compId = work.turn_completion?.id || 0;
    if (cpId <= (work.seen_checkpoint_id || 0) && compId <= (work.seen_completion_id || 0) && !work.unread_result && !work.unread) return;
    const sig = JSON.stringify([id, cpId, compId]);
    if (sig === seenSignature) return;
    seenSignature = sig;
    try {
      await api("threads/" + encodeURIComponent(id), {
        seen: true,
        seen_checkpoint_id: cpId,
        seen_completion_id: compId,
      });
      work.seen_checkpoint_id = Math.max(work.seen_checkpoint_id || 0, cpId);
      work.seen_completion_id = Math.max(work.seen_completion_id || 0, compId);
      work.unread_result = false;
      work.unread = false;
      onThreadChange?.(work);
    } catch (error) {
      seenSignature = "";
      onError?.(error);
    }
  }

  function normalizeOpened(payload) {
    if (!payload) return null;
    if (payload.thread?.turns || payload.work_thread) {
      return {
        thread: payload.thread || {turns: payload.recent_turns || payload.turns || payload.session?.turns || []},
        session: payload.session || null,
        work_thread: payload.work_thread || currentThread,
        requests: payload.requests || payload.session?.requests || [],
        coordinationMessages: payload.coordination_messages || payload.coordinationMessages || [],
        running: Boolean(payload.running ?? payload.session?.running ?? (payload.work_thread?.status === "running")),
      };
    }
    if (payload.recent_turns || payload.session) {
      return {
        thread: {turns: payload.recent_turns || payload.turns || payload.session?.turns || []},
        session: payload.session || null,
        work_thread: payload.work_thread || currentThread,
        requests: payload.requests || payload.session?.requests || [],
        coordinationMessages: payload.coordination_messages || [],
        running: Boolean(payload.running ?? payload.session?.running),
      };
    }
    return {
      thread: {turns: payload.turns || []},
      session: null,
      work_thread: payload.thread_id ? payload : currentThread,
      requests: payload.requests || [],
      coordinationMessages: [],
      running: Boolean(payload.running || payload.status === "running" || payload.response_state === "working"),
    };
  }

  async function loadDetail() {
    if (refreshPending) return refreshPending;
    refreshPending = (async () => {
      try {
        let normalized;
        try {
          const opened = await api("conversations/" + encodeURIComponent(id) + "/open");
          normalized = normalizeOpened(opened);
        } catch (openError) {
          if (openError?.status && openError.status !== 404) throw openError;
          const [sessionRes, threadRes] = await Promise.all([
            api("sessions/" + encodeURIComponent(id)),
            api("threads/" + encodeURIComponent(id)),
          ]);
          normalized = {
            thread: {turns: sessionRes?.turns || sessionRes?.thread?.turns || []},
            session: sessionRes?.session || sessionRes || null,
            work_thread: threadRes || currentThread,
            requests: sessionRes?.requests || [],
            coordinationMessages: sessionRes?.coordinationMessages || [],
            running: Boolean(sessionRes?.running ?? (threadRes?.status === "running")),
          };
        }
        if (normalized) {
          detail = normalized;
          currentThread = {...currentThread, ...normalized.work_thread, thread_id: id};
          if (state?.conversations?.has(id)) state.conversations.get(id).detail = detail;
          const confirmedTexts = new Set(
            (detail.thread?.turns || [])
              .flatMap(t => t.items || [])
              .filter(it => it.type === "userMessage")
              .map(extractText)
          );
          for (let i = optimistic.length - 1; i >= 0; i--) {
            if (confirmedTexts.has(optimistic[i].text)) optimistic.splice(i, 1);
          }
          renderAll();
          onThreadChange?.(currentThread);
        }
      } catch (error) {
        onError?.(error);
      } finally {
        refreshPending = null;
      }
    })();
    return refreshPending;
  }

  function scheduleRefresh() {
    if (refreshTimer) return;
    refreshTimer = setTimeout(() => {
      refreshTimer = null;
      loadDetail().then(markSeen);
    }, 40);
  }

  async function submitMessage() {
    const text = inputEl.value;
    const sentImages = attachments?.snapshot(id) || [];
    if (!canWrite() || sending || attachments?.pending(id) || (!text.trim() && !sentImages.length)) return;
    const clientMessageId = (globalThis.crypto?.randomUUID?.() || ("pane-msg-" + (++msgCounter)));
    const entry = {id: clientMessageId, text, images: sentImages};
    optimistic.push(entry);
    inputEl.value = "";
    if (sentImages.length) attachments.sent(id, sentImages);
    const sentMentions = draftState.mentions.splice(0);
    following = true;
    syncDraftOut();
    renderAll();
    const runningNow = isRunning() && !currentThread.dispatcher;
    const route = "sessions/" + encodeURIComponent(id) + (runningNow ? "/queue" : "/messages");
    const body = {message: text, requestId: clientMessageId};
    if (sentMentions.length) body.mentions = sentMentions;
    if (sentImages.length) body.images = sentImages.map(({name, url}) => ({name, url}));
    sending = true;
    renderChrome();
    try {
      await api(route, body);
      const idx = optimistic.indexOf(entry);
      if (idx >= 0) optimistic.splice(idx, 1);
      await loadDetail();
    } catch (error) {
      const idx = optimistic.indexOf(entry);
      if (idx >= 0) optimistic.splice(idx, 1);
      if (!inputEl.value.trim()) inputEl.value = text;
      if (sentImages.length) attachments.restore(id, sentImages);
      draftState.mentions.push(...sentMentions);
      syncDraftOut();
      renderAll();
      onError?.(error);
    } finally {
      sending = false;
      renderChrome();
    }
  }

  stopBtn.onclick = async () => {
    stopBtn.disabled = true;
    try {
      await api("sessions/" + encodeURIComponent(id) + "/interrupt", {});
      await loadDetail();
    } catch (error) {
      onError?.(error);
    } finally {
      stopBtn.disabled = false;
    }
  };

  timelineEl.onscroll = () => {
    following = (timelineEl.scrollHeight - timelineEl.scrollTop - (timelineEl.clientHeight || 0)) < 80;
  };
  inputEl.addEventListener?.("input", syncDraftOut);
  inputEl.onkeydown = event => {
    if (event?.isComposing || event?.keyCode === 229) return;
    if (event?.key === "Enter" && !event.shiftKey && !event.ctrlKey && !event.altKey && !event.metaKey) {
      if (globalThis.matchMedia?.("(hover: none) and (pointer: coarse)").matches) return;
      event.preventDefault?.();
      submitMessage();
    }
  };
  composerEl.onsubmit = event => {
    event?.preventDefault?.();
    submitMessage();
  };
  let lastImages = draftImages().slice();
  const unbindAttachments = attachments?.bindSurface?.({
    zone: root, picker: pickerEl, button: attachBtn, input: inputEl,
    getThread: () => id, canAttach, highlight: highlightDrop,
    onChange() {
      renderAttachments();
      const images = draftImages();
      if (images.length === lastImages.length && images.every((item, index) => item === lastImages[index])) {
        renderChrome();
        return;
      }
      lastImages = images.slice();
      syncDraftOut();
    },
  });
  root.addEventListener?.("focusin", () => onFocus?.());
  root.addEventListener?.("pointerdown", () => onFocus?.());

  const paneApi = {
    exportDraft,
    restoreDraft(draft) {
      inputEl.value = draft?.text || "";
      draftState.mentions = Array.isArray(draft?.mentions) ? draft.mentions.slice() : [];
      const images = Array.isArray(draft?.images) ? draft.images.slice() : [];
      if (state?.drafts) state.drafts.set(id, inputEl.value);
      if (attachments) {
        if (images.length) attachments.drafts.set(id, images);
        else attachments.drafts.delete(id);
        lastImages = images.slice();
      }
      if (state?.mentions?.restore) state.mentions.restore(id, inputEl.value, draftState.mentions);
      if (Number.isFinite(draft?.scroll)) {
        restoredScroll = draft.scroll;
        timelineEl.scrollTop = draft.scroll;
        following = draft.following ?? false;
      }
      renderChrome();
      onDraft?.(exportDraft());
    },
    restoreScroll(scroll) {
      if (Number.isFinite(scroll)) timelineEl.scrollTop = scroll;
    },
    setActive(value) {
      active = Boolean(value);
      if (active) markSeen();
    },
    focus() {
      if (document.querySelector?.("dialog[open]")) return;
      (inputEl.disabled || composerEl.hidden ? titleEl : inputEl).focus?.({preventScroll: true});
    },
    receive(batch = {}) {
      const hasApproval = batch.approvals?.some(ev => ev.thread_id === id);
      const hasCompletion = batch.completions?.some(ev => ev.thread_id === id);
      let mutated = false;
      for (const event of batch.events || []) {
        const eventThread = event.params?.threadId || event.params?.session_id || event.thread_id;
        if (eventThread !== id) continue;
        if (event.method === "item/agentMessage/delta" && detail?.thread?.turns) {
          const delta = event.params?.delta || "";
          if (delta) {
            let lastTurn = detail.thread.turns.at(-1);
            if (!lastTurn) {
              lastTurn = {id: event.params?.turnId || "live", status: "inProgress", items: []};
              detail.thread.turns.push(lastTurn);
            }
            let msgItem = (lastTurn.items || []).findLast?.(it => it.type === "agentMessage") ||
              [...(lastTurn.items || [])].reverse().find(it => it.type === "agentMessage");
            if (!msgItem) {
              msgItem = {id: event.params?.itemId || "stream", type: "agentMessage", text: ""};
              (lastTurn.items ||= []).push(msgItem);
            }
            msgItem.text = extractText(msgItem) + delta;
            detail.running = true;
            mutated = true;
          }
        } else if (event.method === "turn/started") {
          if (detail) detail.running = true;
          currentThread.status = "running";
          currentThread.response_state = "working";
          mutated = true;
        } else if (event.method === "turn/completed") {
          if (detail) detail.running = false;
          scheduleRefresh();
        }
      }
      if (mutated) renderAll();
      if (batch.reset || hasApproval || hasCompletion) scheduleRefresh();
    },
    refresh: () => loadDetail().then(markSeen),
    destroy() {
      unbindAttachments?.();
      clearTimeout(refreshTimer);
      refreshTimer = null;
    },
    canTransfer: () => !transferLocked && !sending && !attachments?.pending(id) && !document.querySelector?.("dialog[open]"),
    setTransferLock(locked) {
      transferLocked = Boolean(locked);
      renderChrome();
    },
    focusMessage(messageId) {
      const targetKey = String(messageId);
      const target = (timelineEl.querySelectorAll?.("[data-agent-message-id], [data-message-id], [data-item-id]") || [])
        .find(node => node.dataset?.agentMessageId === targetKey || node.dataset?.messageId === targetKey || node.dataset?.itemId === targetKey);
      target?.scrollIntoView?.({block: "center"});
      target?.focus?.({preventScroll: true});
    },
  };

  renderAll();
  loadDetail().then(() => { if (active) markSeen(); });
  return {element: root, input: inputEl, api: paneApi};
}

function setupPaneShell({state, document, api, select, goHome, refreshList, getView, getThreads, showError, notifications, createPane}) {
  const $ = id => document.getElementById(id), container = $("thread-panes");
  const paneFactory = createPane !== undefined ? createPane : options => createPaneConversation({...options, state, api});
  const shell = new ThreadPanes({document, container, search: location.search, createPane: paneFactory,
    getDraft: id => ({text: state.selected === id ? $("message").value : state.drafts.get(id) || "",
      mentions: state.mentions?.snapshot(id, state.selected === id ? $("message").value : state.drafts.get(id) || "") || [],
      images: state.attachments.items(id), scroll: state.selected === id ? (state.timelineScroll?.position() ?? $("timeline").scrollTop) : null}),
    onDraft: (id, draft) => {
      if (!shell.active && state.selected === id) return;
      state.drafts.set(id, draft.text); state.attachments.drafts.set(id, draft.images);
      if (shell.active && state.selected === id) $("message").value = draft.text;
      state.mentions?.restore(id, draft.text, draft.mentions || []);
    },
    onFocus: (id, {restored = false} = {}) => {
      const source = state.activity?.source();
      if (restored) state.activity?.end();
      state.activity?.select(id, restored ? "restore" : source);
      if (shell.tabLayout) {
        state.threadTabs?.open(shell.records.get(id)?.thread);
        $("page-location").textContent = "Conversation";
      }
      notifications()?.syncFocus(); window.dispatchEvent(new Event("agent-coord-pane-state"));
    },
    onExit: () => goHome(), onTile: () => shell.toggleCurrent(), onError: showError});
  window.agentCoordPanes = shell;
  shell.requestList = options => refreshList(options).catch(showError);
  shell.openThread = async (id, {messageId} = {}) => {
    if (!shell.active && !state.dispatchWorkspace?.active) return select(id);
    const activitySource = state.activity?.source();
    if (state.dispatchWorkspace?.active) {
      await state.dispatchWorkspace.open(id);
      state.activity?.select(id, activitySource);
      if (messageId != null) {
        const record = shell.records.get(id);
        if (record?.api) record.api.focusMessage?.(messageId);
        else if (record) record.messageTarget = messageId;
      }
      return;
    }
    try {
      shell.open(await api("threads/" + encodeURIComponent(id)));
      state.activity?.select(id, activitySource);
      if (messageId != null) {
        const record = shell.records.get(id);
        if (record.api) record.api.focusMessage?.(messageId);
        else record.messageTarget = messageId;
      }
    } catch (error) { showError(error); }
  };
  const show = (tabLayout = shell.tabLayout) => {
    document.body.classList.remove("chat-expanded"); document.body.classList.add("panes-visible");
    document.body.classList.toggle("conversation-split", tabLayout);
    container.setAttribute("aria-label", tabLayout ? "Conversation panes" : "Tiled conversations");
    $("leave-tiles").hidden = tabLayout;
    $("tile-threads").textContent = tabLayout ? "Tile threads" : "Retile threads";
    $("page-location").textContent = tabLayout ? "Conversation" : "Tiled threads";
  };
  const returnTarget = () => ({thread: state.selected, scroll: state.timelineScroll?.position() ?? $("timeline").scrollTop});
  // In-process panes share drafts directly; only guard when an image attachment's
  // FileReader is still unread on a thread being moved into panes.
  function canChangeLayout(ids = []) {
    if (document.querySelector("dialog[open]") || shell.focusedRecord?.frame?.contentDocument?.querySelector("dialog[open]")) return false;
    if (ids.some(id => state.attachments?.pending?.(id))) {
      showError(new Error("Wait for this conversation's image attachment to finish before tiling it."));
      return false;
    }
    return true;
  }
  function syncDrafts() {
    for (const id of shell.layout.order) {
      const record = shell.records.get(id), draft = shell.getDraft(id);
      if (record.api) draft.scroll = record.api.exportDraft().scroll;
      if (record.api) record.api.restoreDraft(draft);
      else record.initialDraft = draft;
    }
  }
  const tabThreads = () => (state.threadTabs?.items || []).filter(thread => thread.thread_id !== "new-session");
  shell.canDrag = thread => state.selected !== "new-session" &&
    canChangeLayout(shell.active ? [thread.thread_id] : tabThreads().map(item => item.thread_id)) &&
    (!state.dispatchWorkspace?.active || shell.layout?.order.includes(thread.thread_id));
  shell.dragGroups = () => [tabThreads().map(thread => thread.thread_id)];
  shell.dragTargets = () => [{body: $(state.selected ? "conversation" : "welcome"), slot: 0}];
  shell.onDrop = (thread, slot, edge, position) => {
    if (!shell.active) {
      const threads = tabThreads(), ids = threads.map(item => item.thread_id);
      if (!ids.includes(thread.thread_id)) return;
      const selected = ids.includes(state.selected) ? state.selected : ids[0];
      const layout = {presentation: "tabs", order: [...ids], columns: [1], groups: [ids], tabs: [selected], selected,
        maximized: null, returnTarget: returnTarget()};
      if (!paneLayout.move(layout, thread.thread_id, slot, edge, position)) return;
      if (layout.groups.length === 1) {
        state.threadTabs.move(thread.thread_id, layout.groups[0].indexOf(thread.thread_id));
        return;
      }
      for (const item of threads) shell.record(item);
      shell.layouts.set(getView(), layout); shell.viewId = getView();
      show(); shell.active = true; container.hidden = false;
      syncDrafts(); shell.render(); shell.focus(thread.thread_id);
    } else shell.moveThread(thread, slot, edge, position);
  };
  shell.navigationTabs = () => [
    {title: "Overview", select: () => state.threadTabs.activate(null)},
    ...(state.threadTabs?.scratchpadOpen ? [{title: "Scratchpad",
      select: () => state.threadTabs.activate("project-scratchpad"),
      close: () => state.threadTabs.close("project-scratchpad").then(() => shell.render())}] : []),
  ];
  // A tab split is a layout of the normal working set. Keep tab selection and
  // closing in sync, and return to the regular conversation at one pane.
  shell.collapseSplit = async () => {
    if (!shell.active || !shell.tabLayout || shell.layout.groups.length !== 1) return;
    const id = shell.selected, draft = shell.exportDraft(id);
    if (draft) shell.onDraft(id, draft);
    // The remaining group becomes the normal strip, including its tab order.
    const order = new Map(shell.layout.groups[0].map((threadId, index) => [threadId, index]));
    state.threadTabs.items.sort((a, b) => (order.get(a.thread_id) ?? Infinity) - (order.get(b.thread_id) ?? Infinity));
    shell.layouts.delete(shell.viewId);
    shell.leave();
    await select(id);
    if (state.selected === id && Number.isFinite(draft?.scroll)) {
      if (state.timelineScroll) state.timelineScroll.restore(draft.scroll);
      else $("timeline").scrollTop = draft.scroll;
    }
  };
  shell.onLayoutChange = () => shell.collapseSplit().catch(showError);
  shell.closeConversation = id => state.threadTabs.close(id).catch(showError);
  shell.closeTab = async id => {
    const layout = shell.layouts.get(getView());
    if (layout?.presentation !== "tabs") return false;
    const active = shell.active && shell.layout === layout;
    const index = layout.groups.findIndex(group => group.includes(id));
    if (index < 0) return false;
    const group = layout.groups[index], position = group.indexOf(id); group.splice(position, 1);
    if (!group.length) paneLayout.removeGroup(layout, index);
    else if (layout.tabs[index] === id) layout.tabs[index] = group[Math.min(position, group.length - 1)];
    layout.order = layout.order.filter(value => value !== id);
    if (layout.selected === id) layout.selected = layout.tabs[Math.min(index, layout.tabs.length - 1)];
    layout.maximized = null;
    if (!layout.groups.length) {
      shell.layouts.delete(getView());
      if (active) { shell.leave(); goHome(); return true; }
      return false;
    }
    if (!active) return false;
    shell.render(); shell.focus(layout.selected);
    await shell.collapseSplit();
    return true;
  };
  shell.selectTab = async id => {
    if (!id || id === "new-session" || state.dispatchWorkspace?.active) return false;
    const layout = shell.layouts.get(getView());
    if (layout?.presentation !== "tabs") return false;
    if (!shell.active) {
      state.projectScratchpad?.hideTab();
      shell.show(getView()); show(); syncDrafts();
    }
    await shell.openThread(id);
    await shell.collapseSplit();
    return true;
  };
  if (state.threadTabs) {
    state.threadTabs.onClose = id => shell.closeTab(id);
    state.threadTabs.onDragStart = (thread, event) => shell.startDrag(thread, event);
    state.threadTabs.onDragEnd = () => shell.endDrag();
    shell.onDragEnd = () => { state.threadTabs.dragging = null; state.threadTabs.render(); };
  }
  function tile() {
    const threads = getThreads();
    if (!canChangeLayout(threads.map(thread => thread.thread_id))) return false;
    if (!threads.some(t => t.attention !== "archived")) { showError(new Error("This view has no open threads to tile.")); return false; }
    const wasActive = shell.active;
    const previous = wasActive ? shell.layout.returnTarget : returnTarget();
    show(false); container.hidden = false;
    shell.tile(getView(), threads);
    shell.layout.returnTarget = previous;
    if (!wasActive) syncDrafts();
    return true;
  }
  shell.tileCurrent = tile;
  shell.restoreView = () => {
    const previous = returnTarget();
    if (shell.show(getView())) { shell.layout.returnTarget = previous; show(); shell.position(); }
  };
  shell.leave = () => {
    state.activity?.select(null);
    shell.hide(); document.body.classList.remove("panes-visible", "conversation-split");
    $("leave-tiles").hidden = true; $("tile-threads").textContent = "Tile threads";
  };
  let toggling = false;
  shell.toggleCurrent = async () => {
    // Leaving keeps pane drafts; restoring a saved layout moves its drafts.
    if (toggling || !canChangeLayout(shell.active ? [] : shell.layouts.get(getView())?.order
      || getThreads().map(thread => thread.thread_id))) return false;
    if (state.dispatchWorkspace?.active) { goHome({restoreDispatcher: false}); return true; }
    toggling = true;
    try {
      if (shell.active) {
        const previous = shell.layout.returnTarget;
        shell.leave();
        if (previous?.thread) {
          await select(previous.thread);
          if (state.selected === previous.thread) {
            if (state.timelineScroll) state.timelineScroll.restore(previous.scroll);
            else $("timeline").scrollTop = previous.scroll;
          }
        } else goHome();
      } else if (shell.layouts.get(getView())?.groups.length) {
        const previous = returnTarget();
        shell.show(getView()); show();
        shell.layout.returnTarget = previous;
        syncDrafts();
        shell.focus(shell.selected);
      } else if (!tile()) return false;
      return true;
    } catch (error) { showError(error); return false; }
    finally { toggling = false; }
  };
  $("tile-threads").onclick = tile;
  $("leave-tiles").onclick = () => goHome();
  document.addEventListener("keydown", event => {
    if (!document.querySelector("dialog[open]")) shell.keydown(event);
  });
  window.addEventListener("focus", () => shell.position());
  window.addEventListener("blur", () => {
    // Moving focus into a child document also blurs window; document.hasFocus
    // distinguishes that from leaving the application entirely.
    setTimeout(() => { if (!document.hasFocus()) for (const record of shell.records.values()) record.api?.setActive(false); }, 0);
  });
  return shell;
}

async function setupPaneConversation({state, document, api, select, refreshDetail, refreshThread, applyEvent, scheduleDetail, renderStatus, showError}) {
  const host = window.parent.agentCoordPanes;
  if (!host?.from(window)) throw new Error("Open this conversation from Tile threads in the workspace.");
  const $ = id => document.getElementById(id);
  document.body.classList.add("pane-document");
  let active = false, seen = "", restoredScroll = null;
  const exportDraft = () => ({text: $("message").value, mentions: state.mentions?.snapshot() || [], images: state.attachments.items(),
    scroll: state.timelineScroll?.position() ?? $("timeline").scrollTop, following: state.timelineScroll?.following});
  const markSeen = async () => {
    const work = state.detail?.work_thread;
    if (!active || !document.hasFocus() || !work) return;
    const signature = JSON.stringify([work.thread_id, work.checkpoint?.id, work.turn_completion?.id]);
    if (signature === seen) return;
    seen = signature;
    try { await api("threads/" + encodeURIComponent(work.thread_id), {seen: true,
      seen_checkpoint_id: work.checkpoint?.id || 0, seen_completion_id: work.turn_completion?.id || 0});
      host.requestList();
    } catch (error) { seen = ""; showError(error); }
  };
  const pane = window.agentCoordPane = {
    exportDraft,
    canTransfer: () => !state.busy && !state.sending?.size && !state.attachments.pending() && !document.querySelector("dialog[open]"),
    setTransferLock: locked => {
      state.transferLocks ||= new Set();
      if (locked) state.transferLocks.add(state.selected); else state.transferLocks.delete(state.selected);
      renderStatus();
    },
    focusMessage: id => window.agentCoordFocusMessage?.(id),
    saveDraft: () => {
      if (!state.selected) return;
      host.draft(window, exportDraft());
    },
    updateStatus: () => {
      if (state.detail?.work_thread) host.changed(window, state.detail.work_thread);
      window.parent.dispatchEvent(new Event("agent-coord-pane-state"));
    },
    restoreDraft: draft => {
      $("message").value = draft.text || ""; state.drafts.set(state.selected, draft.text || "");
      state.attachments.drafts.set(state.selected, draft.images || []);
      state.mentions?.restore(state.selected, draft.text || "", draft.mentions || []);
      if (Number.isFinite(draft.scroll)) {
        restoredScroll = draft.scroll;
        if (state.timelineScroll) state.timelineScroll.restore(draft.scroll);
        else $("timeline").scrollTop = draft.scroll;
      }
      renderStatus(); pane.saveDraft();
    },
    setActive: value => { active = value; markSeen(); },
    focus: () => { if (!document.querySelector("dialog[open]")) ($("message").disabled || $("composer").hidden ? $("session-name") : $("message")).focus(); },
    receive: batch => {
      const approvals = batch.approvals?.some(event => event.thread_id === state.selected);
      if (approvals) {
        const entry = state.conversations?.get(state.selected);
        if (entry) entry.revision++;
      }
      if (batch.reset || approvals || batch.completions?.some(event => event.thread_id === state.selected)) scheduleDetail();
      for (const event of batch.events || []) {
        if (event.method === "bridge/disconnected") { showError(new Error("Codex disconnected. Restart Ribbon Field to reopen saved sessions.")); if (state.detail && state.detail.work_thread?.client === "codex") state.detail.running = false; renderStatus(); }
        else applyEvent(event);
      }
    },
    refresh: () => refreshThread().then(markSeen).catch(showError),
  };
  state.attachments.onChange = () => { renderStatus(); pane.saveDraft(); };
  // A window with a focused iframe dispatches OS focus changes to that child.
  // Let the shell distinguish those from ordinary focus moves between panes.
  if (state.activity) {
    window.addEventListener("focus", () => state.activity.windowFocused?.());
    window.addEventListener("blur", () => state.activity.windowBlurred?.());
  }
  document.addEventListener("focusin", () => host.focused(window));
  document.addEventListener("pointerdown", event => {
    host.focused(window);
    if (event.isTrusted && active && !document.hidden && document.hasFocus()) {
      state.activity?.setForeground(true); state.activity?.interact(state.selected, "navigation");
    }
  }, true);
  document.addEventListener("input", () => pane.saveDraft());
  document.addEventListener("click", event => {
    const link = event.target.closest("a[href]");
    if (!link?.getAttribute("href")?.startsWith("agentcoord:") || event.button !== 0) return;
    event.preventDefault(); window.parent.agentCoordNavigate?.(link.getAttribute("href"));
  });
  document.addEventListener("keydown", event => {
    if (event.isTrusted && active && !document.hidden && document.hasFocus()) {
      state.activity?.setForeground(true); state.activity?.interact(state.selected, "focus");
    }
    if (!document.querySelector("dialog[open]")) host.keydown(event);
  }, true);
  const id = decodeURIComponent(location.hash.slice(1));
  await select(id);
  // Booting background panes must not consume unread results or steal focus.
  host.attach(window, pane);
  window.parent.agentCoordDesktop?.bindPane?.(document);
  await refreshDetail();
  // The first transcript can render before the frame has its final size. Start
  // at the latest message unless this conversation already had a saved position.
  if (state.timelineScroll) {
    if (restoredScroll !== null) state.timelineScroll.restore(restoredScroll);
    else state.timelineScroll.latest();
  } else $("timeline").scrollTop = restoredScroll ?? $("timeline").scrollHeight;
  const record = host.from(window);
  if (record?.messageTarget != null) {
    pane.focusMessage(record.messageTarget);
    delete record.messageTarget;
  }
}

if (typeof module !== "undefined" && module.exports) module.exports = {paneLayout, ThreadPanes, createPaneConversation, setupPaneShell, setupPaneConversation};
