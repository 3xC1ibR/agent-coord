"use strict";

const tabViews = typeof module !== "undefined" ? require("./views.js").threadViews : threadViews;

function defineRootId(item, rootId) {
  const effective = typeof rootId === "string" && rootId ? rootId : item.thread_id;
  Object.defineProperty(item, "root_thread_id", {
    value: effective,
    writable: true,
    configurable: true,
    enumerable: effective !== item.thread_id,
  });
  return item;
}
class ThreadTabs {
  constructor({document, container, storage, fallbackStorage, scope = "", onSelect, onScratchpad, onOverviewMenu, threadActions, onRename, onError, canNavigate = () => true}) {
    Object.assign(this, {document, container, storage, fallbackStorage, onSelect, onScratchpad, onOverviewMenu, threadActions, onRename, onError, canNavigate});
    this.renaming = new Set();
    this.baseKey = "agent-coord.thread-tabs." + scope;
    this.projects = new Map(); this.selections = new Map(); this.scratchpads = new Map(); this.items = []; this.selected = null;
    container?.setAttribute("role", "tablist");
    container?.setAttribute("aria-label", "Project tabs");
  }
  setProject(cwd = "") {
    if (this.cwd === cwd) return;
    this.cwd = cwd;
    if (!this.projects.has(cwd)) {
      let saved;
      try {
        const key = this.baseKey + ":" + cwd;
        saved = JSON.parse(this.storage?.getItem(key) ?? this.fallbackStorage?.getItem(key) ?? "[]");
      } catch { /* Optional window state. */ }
      // Older versions saved only the tab array in session storage.
      const items = Array.isArray(saved) ? saved : saved?.items;
      const ids = new Set();
      this.projects.set(cwd, Array.isArray(items) ? items.filter(item => {
        if (!item || typeof item.thread_id !== "string" || !item.thread_id || item.thread_id === "new-session" || ids.has(item.thread_id)) return false;
        ids.add(item.thread_id); return true;
      }).map(item => defineRootId({thread_id: item.thread_id,
        title: typeof item.title === "string" ? item.title : "Conversation",
        ...(typeof item.conversation_id === "string" && item.conversation_id && item.conversation_id !== item.thread_id ? {conversation_id: item.conversation_id} : {}),
        ...(typeof item.tree_root === "string" && item.tree_root ? {tree_root: item.tree_root, tree_open: item.tree_open === true} : {})}, item.root_thread_id)) : []);
      this.selections.set(cwd, typeof saved?.selected === "string" ? saved.selected : null);
      this.scratchpads.set(cwd, saved?.scratchpadOpen === true);
    }
    this.items = this.projects.get(cwd); this.selected = null; this.render();
  }
  get scratchpadOpen() { return Boolean(this.cwd && this.onScratchpad && this.scratchpads.get(this.cwd)); }
  destination(cwd = this.cwd) {
    const id = this.selections.get(cwd);
    return id !== "new-session" && (id === "project-scratchpad" && cwd && this.onScratchpad && this.scratchpads.get(cwd)
      || this.projects.get(cwd)?.some(item => item.thread_id === id)) ? id : null;
  }
  save(rememberSelection = false, cwd = this.cwd) {
    if (rememberSelection) this.selections.set(this.cwd, this.selected ?? null);
    try { this.storage?.setItem(this.baseKey + ":" + cwd, JSON.stringify({
      items: (this.projects.get(cwd) || []).filter(item => item.thread_id !== "new-session").map(({thread_id, root_thread_id, title, conversation_id, tree_root, tree_open}) =>
        ({thread_id, title,
          ...(root_thread_id && root_thread_id !== thread_id ? {root_thread_id} : {}),
          ...(conversation_id && conversation_id !== thread_id ? {conversation_id} : {}),
          ...(tree_root ? {tree_root, tree_open: tree_open === true} : {})})),
      selected: this.destination(cwd),
      scratchpadOpen: this.scratchpads.get(cwd) === true,
    })); } catch { /* Tabs still work without storage. */ }
  }
  parentIdOf(thread) {
    if (!thread) return null;
    const source = thread.forked_from?.thread_id || thread.forked_from_thread_id;
    const parent = Object.hasOwn(thread, "agent_parent_id") ? thread.agent_parent_id
      : Object.hasOwn(thread, "supervisor_thread_id") ? thread.supervisor_thread_id || thread.parent?.session_id || source
      : (thread.creation_mode === "orchestration" ? thread.created_by_thread_id : thread.parent?.session_id) || source;
    return parent && parent !== thread.thread_id ? parent : null;
  }
  findFamilyTab(thread) {
    if (!thread?.thread_id) return null;
    const byId = new Map((this.threads || []).map(t => [t.thread_id, t]));
    byId.set(thread.thread_id, thread);
    const seen = new Set([thread.thread_id]);
    let cursor = thread, familyTab = null;
    for (let parentId = this.parentIdOf(cursor); parentId && !seen.has(parentId); parentId = this.parentIdOf(cursor)) {
      seen.add(parentId);
      const match = this.items.find(item => item.thread_id === parentId || item.root_thread_id === parentId || item.tree_root === parentId);
      if (match) familyTab = match;
      cursor = byId.get(parentId);
      if (!cursor) break;
    }
    if (familyTab) return familyTab;
    return this.items.find(item => item.conversation_id === thread.thread_id && item.thread_id !== thread.thread_id) || null;
  }
  open(thread, {rootThread = null, standalone = false} = {}) {
    if (!thread?.thread_id) return;
    const rootObj = typeof rootThread === "string"
      ? (this.threads?.find(t => t.thread_id === rootThread) || {thread_id: rootThread})
      : rootThread;
    if (rootObj?.thread_id && rootObj.thread_id !== thread.thread_id) {
      let item = this.items.find(i => i.thread_id === rootObj.thread_id || i.root_thread_id === rootObj.thread_id);
      if (!item) {
        item = {...rootObj, thread_id: rootObj.thread_id, root_thread_id: rootObj.thread_id, title: rootObj.title || "Conversation"};
        this.items.push(item);
      } else if (rootObj.title && item.title === "Conversation") {
        item.title = rootObj.title;
      }
      item.root_thread_id = item.root_thread_id || item.thread_id;
      item.conversation_id = thread.thread_id;
      item.displayedThread = thread;
      this.selected = item.thread_id; this.save(true); this.render(); this.reveal(this.selected);
      return;
    }
    const direct = this.items.find(item => item.thread_id === thread.thread_id);
    if (!direct && !standalone) {
      const familyTab = this.findFamilyTab(thread);
      if (familyTab) {
        familyTab.root_thread_id = familyTab.root_thread_id || familyTab.thread_id;
        familyTab.conversation_id = thread.thread_id;
        familyTab.displayedThread = thread;
        this.selected = familyTab.thread_id; this.save(true); this.render(); this.reveal(this.selected);
        return;
      }
    }
    if (direct) {
      const rootId = direct.root_thread_id || direct.thread_id;
      Object.assign(direct, thread, {
        thread_id: direct.thread_id,
        title: thread.title || direct.title || "Conversation",
      });
      defineRootId(direct, rootId);
      delete direct.conversation_id;
      delete direct.displayedThread;
    } else {
      const entry = {...thread, title: thread.title || "Conversation"};
      defineRootId(entry, entry.root_thread_id || entry.thread_id);
      this.items.push(entry);
    }
    this.selected = thread.thread_id; this.save(true); this.render(); this.reveal(this.selected);
  }
  // Includes saved project working sets that this window has not displayed yet.
  has(id) {
    if (!id) return false;
    const matches = items => Array.isArray(items) && items.some(item => item?.thread_id === id || item?.conversation_id === id);
    for (const items of this.projects.values()) if (matches(items)) return true;
    const prefix = this.baseKey + ":";
    for (const storage of [this.storage, this.fallbackStorage]) {
      try {
        for (let index = 0; index < (storage?.length || 0); index++) {
          const key = storage.key(index);
          if (!key?.startsWith(prefix) || this.projects.has(key.slice(prefix.length))) continue;
          const saved = JSON.parse(storage.getItem(key));
          if (matches(Array.isArray(saved) ? saved : saved?.items)) return true;
        }
      } catch { /* Optional window state. */ }
    }
    return false;
  }
  conversationFor(id) { return this.items.find(item => item.thread_id === id)?.conversation_id || id; }
  // A family tab can display another agent; its indicator describes that agent,
  // so a root's pending request never marks a different, working agent.
  displayed(item) {
    const id = item.conversation_id;
    if (!id || id === item.thread_id) return item;
    return item.displayedThread?.thread_id === id ? item.displayedThread : {thread_id: id};
  }
  selectConversation(tabId, conversationId) {
    const item = this.items.find(item => item.thread_id === tabId);
    if (!item || !conversationId) return false;
    item.root_thread_id = item.root_thread_id || item.thread_id;
    item.conversation_id = conversationId;
    if (item.displayedThread?.thread_id !== conversationId) {
      const known = this.threads?.find(t => t.thread_id === conversationId);
      if (known && conversationId !== item.thread_id) item.displayedThread = known;
      else delete item.displayedThread;
    }
    this.selected = tabId; this.save(true); this.render();
    return true;
  }
  setTree(root, open) {
    const item = this.items.find(item => item.thread_id === this.selected);
    if (!item) return;
    item.tree_root = root; item.tree_open = open; this.save();
  }
  overview({remember = true} = {}) { this.selected = null; if (remember) this.save(true); this.render(); }
  scratchpad() {
    if (!this.cwd || !this.onScratchpad) return;
    this.scratchpads.set(this.cwd, true);
    this.selected = "project-scratchpad"; this.save(true); this.render(); this.reveal(this.selected);
  }
  suspend() { this.selected = undefined; this.save(true); this.render(); }
  update(threads) {
    // The tab dot also reflects children that escalate, so it keeps the inventory.
    this.threads = threads;
    const available = new Map(threads.map(thread => [thread.thread_id, thread]));
    for (const item of this.items) {
      const rootId = item.root_thread_id || item.thread_id;
      if (available.has(rootId)) {
        const root = available.get(rootId);
        const conversationId = item.conversation_id;
        Object.assign(item, root, {
          thread_id: item.thread_id,
          root_thread_id: rootId,
          title: root.title || item.title,
          ...(conversationId ? {conversation_id: conversationId} : {}),
        });
      }
      if (item.conversation_id && item.conversation_id !== item.thread_id && available.has(item.conversation_id)) {
        item.displayedThread = available.get(item.conversation_id);
      }
    }
    this.save(); this.render();
  }
  replace(id, thread, {cwd = this.cwd} = {}) {
    const items = this.projects.get(cwd) || [];
    const index = items.findIndex(item => item.thread_id === id);
    if (index < 0) return;
    items.splice(index, 1);
    if (!items.some(item => item.thread_id === thread.thread_id)) items.splice(index, 0, {...thread, root_thread_id: thread.thread_id});
    if (cwd === this.cwd) {
      if (this.selected === id) this.selected = thread.thread_id;
      this.save(true); this.render();
    } else {
      if (this.selections.get(cwd) === id) this.selections.set(cwd, thread.thread_id);
      this.save(false, cwd);
    }
  }
  async activate(id, {force = false} = {}) {
    // Overview is also shown while a project's saved tab is loading. Honor an
    // explicit click so it cancels restoration and becomes the saved destination.
    if (id && id === this.selected || !force && !this.canNavigate()) return;
    try {
      if (id === "project-scratchpad" && this.cwd && this.onScratchpad) await this.onScratchpad();
      else await this.onSelect(id);
    } catch (error) { this.onError?.(error); }
  }
  async close(id, {force = false} = {}) {
    if (id === "project-scratchpad") {
      if (!this.scratchpadOpen || !force && !this.canNavigate()) return;
      this.scratchpads.set(this.cwd, false); this.save(); this.render();
      if (this.selected === id) await this.activate(this.items[0]?.thread_id || null, {force});
      this.reveal(this.selected, true); return;
    }
    const index = this.items.findIndex(item => item.thread_id === id);
    if (index < 0 || !force && !this.canNavigate()) return;
    const selected = this.selected === id;
    this.items.splice(index, 1); this.save(); this.render();
    const handled = await this.onClose?.(id);
    // Only navigate. Closing a tab never changes the thread or its running agent.
    if (selected && !handled) await this.activate(this.items[Math.min(index, this.items.length - 1)]?.thread_id
      || (this.scratchpadOpen ? "project-scratchpad" : null), {force});
    this.reveal(this.selected, true);
  }
  move(id, index) {
    const from = this.items.findIndex(item => item.thread_id === id);
    if (from < 0) return;
    const [item] = this.items.splice(from, 1);
    this.items.splice(Math.max(0, Math.min(index, this.items.length)), 0, item);
    this.save(); this.render(); this.reveal(id, true);
  }
  reveal(id, focus = false) {
    const button = [...(this.container?.querySelectorAll("[role=tab]") || [])].find(button => button.dataset.threadTab === (id || ""));
    // Arrow keys can reveal any open tab in the single-title List band.
    if (button && id && this.switcher?.offsetWidth) {
      const previous = this.container.querySelector("[data-preview-tab]");
      if (previous) delete previous.dataset.previewTab;
      button.parentElement.dataset.previewTab = "";
    }
    if (focus) button?.focus({preventScroll: true});
    button?.scrollIntoView?.({block: "nearest", inline: "nearest"});
  }
  keydown(event, id) {
    if (event.isComposing || event.metaKey || event.ctrlKey) return;
    if (event.altKey && event.shiftKey && ["ArrowLeft", "ArrowRight"].includes(event.key) && id && id !== "project-scratchpad") {
      event.preventDefault();
      const index = this.items.findIndex(item => item.thread_id === id);
      this.move(id, index + (event.key === "ArrowLeft" ? -1 : 1)); return;
    }
    if (event.altKey || event.shiftKey) return;
    if (event.key === "Delete" && id) { event.preventDefault(); this.close(id); return; }
    const ids = [null, ...(this.scratchpadOpen ? ["project-scratchpad"] : []), ...this.items.map(item => item.thread_id)], index = ids.indexOf(id);
    const next = event.key === "Home" ? 0 : event.key === "End" ? ids.length - 1
      : event.key === "ArrowRight" ? (index + 1) % ids.length : event.key === "ArrowLeft" ? (index + ids.length - 1) % ids.length : -1;
    if (next >= 0) { event.preventDefault(); this.reveal(ids[next], true); }
  }
  showSwitcher() {
    if (this.refreshSwitcher || !this.switcher) return;
    const project = this.cwd;
    const element = (tag, className, text = "") => {
      const node = this.document.createElement(tag);
      node.className = className;
      node.textContent = text;
      if (tag === "button") node.type = "button";
      return node;
    };
    const dialog = element("dialog", "mobile-thread-sheet list-tab-sheet");
    dialog.setAttribute("aria-label", "Open conversations");
    const heading = element("div", "mobile-sheet-heading");
    const done = element("button", "quiet", "Done");
    done.onclick = () => dialog.close();
    heading.append(element("h2", "", "Open conversations"), done);
    const list = element("div", "list-tab-choices");
    dialog.append(heading, list);
    const entries = new Map();
    const scratchpad = {thread_id: "project-scratchpad", title: "Scratchpad"};
    const visibility = button => {
      const bounds = list.getBoundingClientRect(), target = button.getBoundingClientRect();
      if (target.bottom <= bounds.top || target.top >= bounds.bottom) return "hidden";
      // Scroll offsets can round to whole CSS pixels while layout stays fractional.
      // A subpixel remainder cannot be cleared by another scrollIntoView.
      return bounds.top - target.top < 1 && target.bottom - bounds.bottom < 1 ? "full" : "partial";
    };
    const createEntry = (id, destination) => {
      const row = element("div", "list-tab-row");
      const select = element("button", "quiet list-tab-select");
      const close = element("button", "quiet list-tab-close");
      const perform = action => {
        if (!dialog.open || project !== this.cwd || this.selected !== null || !list.contains(row)) return;
        if (id === scratchpad.thread_id ? !this.scratchpadOpen :
          !this.items.some(item => item.thread_id === id && this.displayed(item).thread_id === destination)) return;
        dialog.close();
        action.call(this, id);
      };
      // Mobile browsers can redirect a tap in the gap to a nearby button.
      // Check the original coordinates, also catching movement during refresh.
      for (const [button, action] of [[select, this.activate], [close, this.close]]) {
        let pressed = false;
        const inside = event => {
          // The family navigation button has a cutout around the close control.
          if (button === select && destination !== id) {
            // The clip polygon includes its boundary. Exclude the first pixel
            // of the gap just as the rectangular hit test below does.
            const corner = close.getBoundingClientRect();
            const gap = parseFloat(this.document.defaultView.getComputedStyle(row).columnGap);
            if (event.clientX >= corner.left - gap && event.clientY < corner.bottom + gap) return false;
            return button.contains(this.document.elementFromPoint(event.clientX, event.clientY));
          }
          const bounds = button.getBoundingClientRect();
          return event.clientX >= bounds.left && event.clientX < bounds.right &&
            event.clientY >= bounds.top && event.clientY < bounds.bottom;
        };
        button.onpointerdown = event => { pressed = inside(event); };
        button.onpointerup = event => { pressed = pressed && inside(event); };
        button.onpointercancel = () => { pressed = false; };
        button.onclick = event => {
          if (!event.detail || pressed) perform(action);
          pressed = false;
        };
      }
      row.onkeydown = event => {
        if (event.key !== "Enter" && event.key !== " ") return;
        const view = visibility(event.target);
        if (event.repeat || view === "hidden" || view === "partial" && event.target.offsetHeight <= list.clientHeight) {
          event.preventDefault();
          event.target.scrollIntoView({block: "nearest"});
        }
      };
      row.append(select, close);
      return {row, select, close, destination};
    };
    // Give identifiers natural break points without adding characters to their
    // names. Unbroken segments still wrap anywhere if wider than the column.
    const titleText = (className, text) => {
      const parts = text.split(/([_/]+)/);
      const node = element("span", className, parts[0]);
      for (let i = 1; i < parts.length; i += 2) {
        node.append(this.document.createTextNode(parts[i]));
        if (/^\S/.test(parts[i + 1])) node.append(this.document.createElement("wbr"));
        node.append(this.document.createTextNode(parts[i + 1]));
      }
      return node;
    };
    const describe = ({select, close}, item, shown, single) => {
      close.title = "Close tab · " + item.title;
      close.setAttribute("aria-label", close.title);
      close.replaceChildren(element("span", "", single ? "Close tab" : "×"));
      const title = titleText("list-tab-title", item.title);
      let owner = title;
      const status = (state, label) => {
        const detail = element("small", "", label);
        detail.dataset.state = state;
        owner.append(detail);
      };
      if (shown !== item) {
        if (tabViews.needsAction(item, this.threads)) status("attention", "Root conversation needs action");
        const child = element("span", "list-tab-child");
        const logo = globalThis.providerLogo?.(shown.client, shown.client);
        if (logo) child.append(logo);
        owner = element("span", "");
        owner.append(element("span", "list-tab-prefix", "Showing "),
          titleText("list-tab-child-title", shown.title || shown.thread_id));
        child.append(owner);
        title.append(child);
      }
      if (tabViews.needsAction(shown, this.threads)) status("attention", "Action required");
      else if (shown.response_state === "working") status("working", "Working");
      else if (shown.unread_result) status("unread", "Unread result");
      const mark = globalThis.providerLogo?.(item.client, item.client) || element("span", "list-tab-mark");
      if (item === scratchpad) mark.className = "list-tab-note";
      select.replaceChildren(mark, title);
    };
    const refresh = changed => {
      if (project !== this.cwd || this.selected !== null || !(this.items.length || this.scratchpadOpen)) {
        dialog.close();
        return;
      }
      if (!changed) return;
      const focused = this.document.activeElement;
      const inList = list.contains(focused);
      const previousVisibility = inList && visibility(focused);
      const items = this.scratchpadOpen ? [...this.items, scratchpad] : this.items;
      const ids = new Set(items.map(item => item.thread_id));
      for (const [id, entry] of entries) {
        if (!ids.has(id)) { entry.row.remove(); entries.delete(id); }
      }
      items.forEach((item, index) => {
        const id = item.thread_id, shown = this.displayed(item);
        let entry = entries.get(id);
        // A different child changes the destination. Retire both old targets,
        // including any press still in progress, before exposing the new pair.
        if (entry?.destination !== shown.thread_id) {
          entry?.row.remove();
          entry = createEntry(id, shown.thread_id);
          entries.set(id, entry);
        }
        describe(entry, item, shown, items.length === 1);
        const current = list.children[index];
        if (current !== entry.row) list.insertBefore(entry.row, current || null);
      });
      if (inList) {
        const target = list.contains(focused) ? focused : done;
        if (target !== this.document.activeElement) target.focus({preventScroll: true});
        // Leave deliberate scrolling alone, including a partly clipped button.
        if (target === focused && (previousVisibility === "full" ||
          previousVisibility === "partial" && visibility(target) === "hidden")) {
          target.scrollIntoView({block: "nearest"});
        }
      }
    };
    refresh(true);
    this.refreshSwitcher = refresh;
    const media = this.document.defaultView.matchMedia("(max-width: 720px)");
    const dismiss = () => dialog.close();
    media.addEventListener("change", dismiss);
    dialog.onclick = event => {
      if (event.target === dialog && event.clientY < dialog.getBoundingClientRect().top) dialog.close();
    };
    dialog.onclose = () => {
      this.refreshSwitcher = null;
      media.removeEventListener("change", dismiss);
      dialog.remove();
      if (this.selected === null) {
        const opener = this.switcher?.offsetWidth ? this.switcher : this.container.querySelector('[aria-selected="true"]');
        opener?.focus({preventScroll: true});
      }
    };
    this.document.body.append(dialog);
    dialog.showModal();
  }
  endDrag() {
    this.dragging = null; this.onDragEnd?.(); this.render();
  }
  startRename(id) {
    if (!this.canNavigate() || this.titleEdit) return;
    const item = this.items.find(item => item.thread_id === id);
    const tab = [...this.container.querySelectorAll("[data-thread-tab]")].find(tab => tab.dataset.threadTab === id);
    if (!item || !tab || this.renaming.has(item.root_thread_id || id)) return;
    const wrapper = tab.parentElement, input = this.document.createElement("input");
    input.type = "text"; input.className = "conversation-tab-title-input";
    input.setAttribute("aria-label", "Conversation title");
    input.value = item.title;
    input.style.inlineSize = tab.getBoundingClientRect().width + "px";
    this.titleEdit = {item, cwd: this.cwd, selected: this.selected, tab, input};
    wrapper.draggable = false; tab.hidden = true; tab.before(input);
    input.oninput = () => input.setCustomValidity("");
    input.onblur = () => {
      this.finishRename();
      // A click moving focus away may still need to reach another tab.
      this.document.defaultView.setTimeout(() => this.render(), 0);
    };
    input.onkeydown = event => {
      event.stopPropagation();
      if (event.isComposing || !["Enter", "Escape"].includes(event.key)) return;
      event.preventDefault();
      this.finishRename({cancel: event.key === "Escape", focus: true});
      this.render();
    };
    input.focus({preventScroll: true}); input.select();
  }
  finishRename({cancel = false, focus = false} = {}) {
    if (!this.titleEdit) return;
    const {item, tab, input} = this.titleEdit, title = input.value.trim();
    const invalid = !title || title.length > 160;
    const message = "Enter a thread title between 1 and 160 characters.";
    if (!cancel && invalid && focus) {
      input.setCustomValidity(message); input.reportValidity(); return;
    }
    this.titleEdit = null; input.onblur = null; input.remove();
    tab.hidden = false; tab.parentElement.draggable = true;
    if (focus) tab.focus({preventScroll: true});
    if (cancel) return;
    if (invalid) this.onError?.(new Error(message));
    else if (title !== item.title) this.rename(item.root_thread_id || item.thread_id, title);
  }
  async rename(id, title) {
    this.renaming.add(id);
    try {
      await this.onRename(id, title);
      for (const [cwd, items] of this.projects) {
        const item = items.find(item => (item.root_thread_id || item.thread_id) === id);
        if (item) { item.title = title; this.save(false, cwd); }
      }
      this.render();
    } catch (error) { this.onError?.(error); }
    finally { this.renaming.delete(id); }
  }
  render() {
    // Status updates must not replace the native drag source mid-gesture.
    if (!this.container || this.dragging) return;
    if (this.titleEdit) {
      // Keep the focused input and selection through inventory refreshes.
      if (this.titleEdit.cwd === this.cwd && this.titleEdit.selected === this.selected && this.items.includes(this.titleEdit.item)) return;
      this.finishRename();
    }
    const signature = JSON.stringify([this.selected ?? null, this.selected === undefined, this.scratchpadOpen,
      this.items.map(item => { const shown = this.displayed(item);
        return [item.thread_id, item.title, item.conversation_id, item.client, shown.title, shown.client, shown.response_state, shown.unread_result,
          tabViews.needsAction(shown, this.threads), shown === item ? null : tabViews.needsAction(item, this.threads)]; })]);
    this.refreshSwitcher?.(signature !== this.signature);
    if (signature === this.signature) return;
    this.signature = signature;
    const focused = this.container.contains(this.document.activeElement) ? this.document.activeElement?.dataset.threadTab : undefined;
    const switcherFocused = this.switcher && this.document.activeElement === this.switcher;
    const scroll = this.container.scrollLeft;
    this.container.replaceChildren();
    const add = (item, id) => {
      const scratchpad = id === "project-scratchpad";
      const wrapper = this.document.createElement("div"); wrapper.className = "conversation-tab";
      const tab = this.document.createElement("button"); tab.type = "button"; tab.className = "conversation-tab-select";
      tab.dataset.threadTab = id || ""; tab.textContent = item.title; tab.setAttribute("role", "tab");
      tab.setAttribute("aria-selected", String(this.selected === id));
      tab.setAttribute("aria-controls", scratchpad ? "project-scratchpad-page" : id ? "conversation" : "welcome");
      tab.tabIndex = this.selected === id || this.selected === undefined && id === null ? 0 : -1;
      const shown = id ? this.displayed(item) : item, needsAction = tabViews.needsAction(shown, this.threads);
      const label = item.title + (shown !== item && shown.title ? " · Showing " + shown.title : "") + (needsAction ? " · Action required" : "")
        + (shown !== item && tabViews.needsAction(item, this.threads) ? " · " + item.title + " needs action in its own conversation" : "");
      tab.title = scratchpad ? "Project scratchpad · ⌘⇧S to toggle floating notes" : label + (!needsAction && shown.unread_result ? " · New response" : "") + (id ? " · Alt+Shift+←/→ to reorder" : "");
      tab.setAttribute("aria-label", label);
      tab.dataset.needsAction = String(needsAction);
      tab.dataset.status = shown.response_state || "";
      tab.dataset.unread = shown.unread_result ? "true" : "false";
      tab.onclick = event => id && !scratchpad && event.shiftKey ? this.close(id) : this.activate(id);
      tab.onkeydown = event => this.keydown(event, id);
      wrapper.dataset.selected = String(this.selected === id);
      wrapper.append(tab);
      if (this.onRename && id && id !== "new-session" && !scratchpad) {
        const rename = event => {
          if (!event.shiftKey && !event.altKey && !event.metaKey && !event.ctrlKey) this.startRename(id);
        };
        tab.ondblclick = rename;
        const select = tab.onclick;
        tab.onclick = event => {
          // Selection can repaint an inactive tab between the two clicks.
          if (event.detail === 2) rename(event);
          if (!this.titleEdit) select(event);
        };
        if (this.threadActions) {
          const openMenu = event => {
            event.preventDefault();
            this.threadActions.showMenu(tab, item.title, [{label: "Rename", run: () => this.startRename(id),
              disabled: this.renaming.has(item.root_thread_id || id)}], event);
          };
          tab.setAttribute("aria-haspopup", "menu");
          wrapper.oncontextmenu = event => { if (event.target !== this.titleEdit?.input) openMenu(event); };
          tab.onkeydown = event => {
            if (event.key === "ContextMenu" || event.shiftKey && event.key === "F10") openMenu(event);
            else this.keydown(event, id);
          };
        }
      }
      if (id) {
        const close = this.document.createElement("button"); close.type = "button"; close.className = "conversation-tab-close";
        close.textContent = "×"; close.title = "Close tab"; close.setAttribute("aria-label", "Close tab · " + item.title);
        close.onclick = () => this.close(id); wrapper.append(close);
      }
      if (id && !scratchpad) {
        wrapper.draggable = id !== "new-session";
        wrapper.ondragstart = event => {
          if (id === "new-session" || !this.canNavigate() || this.onDragStart?.(item, event) === false) { event.preventDefault(); return; }
          this.dragging = id; event.dataTransfer.effectAllowed = "move"; event.dataTransfer.setData("text/plain", id);
        };
        wrapper.ondragend = () => this.endDrag();
        wrapper.ondragover = event => { if (this.dragging) { event.preventDefault(); event.dataTransfer.dropEffect = "move"; } };
        wrapper.ondrop = event => {
          if (!this.dragging || this.dragging === id) return;
          event.preventDefault();
          const from = this.items.findIndex(item => item.thread_id === this.dragging);
          const target = this.items.findIndex(item => item.thread_id === id);
          const rect = wrapper.getBoundingClientRect(), after = event.clientX >= rect.left + rect.width / 2;
          this.move(this.dragging, target + (after ? 1 : 0) - (from < target ? 1 : 0)); this.endDrag();
        };
      } else if (!id) {
        wrapper.classList.add("overview-tab");
        tab.innerHTML = '<svg viewBox="0 0 24 24" width="18" height="14" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 12h-6l-2 3h-4l-2-3H2 M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11Z"/></svg>';
        if (this.container.id === "conversation-tabs" && this.selected === null) {
          tab.setAttribute("aria-label", "Inbox");
          tab.title = "Inbox";
          const inbox = this.document.createElement("span");
          inbox.textContent = "Inbox"; tab.append(inbox);
        }
        if (this.onOverviewMenu) {
          const arrow = this.document.createElement("button"); arrow.type = "button"; arrow.className = "overview-layout-arrow"; arrow.textContent = "▾";
          arrow.title = "Overview layout"; arrow.setAttribute("aria-label", "Choose overview layout");
          arrow.setAttribute("aria-haspopup", "menu"); arrow.setAttribute("aria-expanded", "false");
          arrow.onclick = event => this.onOverviewMenu(arrow, event);
          wrapper.oncontextmenu = event => this.onOverviewMenu(arrow, event);
          tab.onkeydown = event => {
            if (event.key === "ContextMenu" || event.shiftKey && event.key === "F10" || event.altKey && event.key === "ArrowDown") this.onOverviewMenu(arrow, event);
            else this.keydown(event, id);
          };
          wrapper.append(arrow);
        }
      }
      this.container.append(wrapper);
    };
    add({title: "Overview"}, null);
    if (this.scratchpadOpen) add({title: "Scratchpad"}, "project-scratchpad");
    for (const item of this.items) add(item, item.thread_id);
    this.switcher = null;
    if (this.container.id === "conversation-tabs" && this.selected === null && (this.items.length || this.scratchpadOpen)) {
      const first = this.items.length ? this.container.querySelector('[aria-controls="conversation"]')
        : this.container.querySelector('[aria-controls="project-scratchpad-page"]');
      first.parentElement.dataset.previewTab = "";
      const count = Math.max(0, this.items.length - 1);
      const switcher = this.document.createElement("button");
      switcher.type = "button";
      switcher.className = "quiet list-tab-switcher";
      switcher.textContent = count ? "+" + count : "";
      switcher.setAttribute("aria-label", !this.items.length ? "Switch conversations · Scratchpad open" :
        "Switch conversations · " + this.items.length + " open" +
        (count ? ", " + count + " more" : ""));
      switcher.setAttribute("aria-haspopup", "dialog");
      switcher.onclick = () => this.showSwitcher();
      this.switcher = switcher;
      this.container.append(switcher);
      if (switcherFocused) switcher.focus({preventScroll: true});
    }
    this.container.scrollLeft = scroll;
    if (focused !== undefined) this.reveal(focused || null, true);
  }
}

if (typeof module !== "undefined") module.exports = {ThreadTabs};
