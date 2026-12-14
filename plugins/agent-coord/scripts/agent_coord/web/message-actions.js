/* A long press on a conversation message opens a small menu for copying the message. */
(function(root) {
  "use strict";
  // Native long-press recognisers fire near 500 ms; the menu opens just before them.
  const PRESS_DELAY_MS = 480;
  // Movement beyond this distance is a scroll, a drag or a text selection, not a press.
  const MOVE_TOLERANCE_PX = 10;
  // The confirmation stays long enough to read beneath a lifting finger.
  const CONFIRMATION_MS = 650;
  // A release that ends a long press must not also activate the pressed message.
  const CLICK_SUPPRESSION_MS = 600;
  const MENU_GAP_PX = 12;
  const VIEWPORT_EDGE_PX = 8;
  // Native controls and attachments keep their own press behaviour.
  const INTERACTIVE = "a,button,input,textarea,select,summary,label,img,video,audio,iframe,[contenteditable],[role=button],[role=link],.openui-block";
  const COPY_FAILED = "Couldn’t copy this message. Select the text and copy it instead.";
  const sources = new WeakMap();

  class MessageActions {
    /* The exact text a message copies: Markdown source for responses, displayed text for the user's words. */
    static remember(message, text) { if (message) sources.set(message, typeof text === "string" ? text : ""); }
    static textOf(message) {
      if (sources.has(message)) return sources.get(message);
      return message?.querySelector?.(":scope > .text")?.textContent || "";
    }
    static async writeText(view, text) {
      if (view.navigator?.clipboard?.writeText) {
        try { await view.navigator.clipboard.writeText(text); return; }
        catch { /* WebKit refuses some contexts; the selection fallback still runs inside the gesture. */ }
      }
      MessageActions.copyWithSelection(view.document, view, text);
    }
    static copyWithSelection(doc, view, text) {
      const selected = view.getSelection?.(), focus = doc.activeElement;
      const ranges = selected ? Array.from({length: selected.rangeCount}, (_, i) => selected.getRangeAt(i).cloneRange()) : [];
      const area = doc.createElement("textarea");
      area.className = "response-copy-buffer"; area.value = text; area.readOnly = true;
      area.setAttribute("aria-hidden", "true"); doc.body.append(area);
      try {
        area.focus({preventScroll: true}); area.select();
        // iOS selects nothing with select() alone.
        area.setSelectionRange?.(0, text.length);
        if (!doc.execCommand("copy")) throw new Error("Clipboard unavailable");
      } finally {
        area.remove(); focus?.focus?.({preventScroll: true});
        if (selected) {
          selected.removeAllRanges();
          for (const range of ranges) if (range.startContainer?.isConnected) selected.addRange(range);
        }
      }
    }

    constructor({timeline, onError, onClose}) {
      Object.assign(this, {timeline, onError, onClose});
      this.document = timeline.ownerDocument;
      this.view = this.document.defaultView;
      this.press = null; this.menu = null; this.touches = new Set();
      this.suppressUntil = 0;
      this.status = this.document.createElement("span");
      this.status.className = "sr-only"; this.status.setAttribute("role", "status");
      this.document.body.append(this.status);
      const doc = this.document, view = this.view;
      doc.addEventListener("pointerdown", event => this.pointerDown(event), true);
      timeline.addEventListener("pointerdown", event => this.begin(event));
      doc.addEventListener("pointermove", event => this.move(event), {passive: true});
      doc.addEventListener("pointerup", event => this.release(event), true);
      doc.addEventListener("pointercancel", event => this.release(event, true), true);
      timeline.addEventListener("contextmenu", event => this.contextMenu(event));
      timeline.addEventListener("click", event => this.click(event), true);
      doc.addEventListener("keydown", event => this.keyDown(event));
      doc.addEventListener("selectionchange", () => this.selectionChanged());
      doc.addEventListener("scroll", () => this.dismissForLayout(), {capture: true, passive: true});
      view.addEventListener("resize", () => this.dismissForLayout());
      view.visualViewport?.addEventListener("resize", () => this.dismissForLayout());
      view.addEventListener("blur", () => this.cancel());
    }

    isOpen() { return !!this.menu; }
    now() { return this.view.performance?.now?.() ?? Date.now(); }

    pointerDown(event) {
      if (event.pointerType === "touch") {
        // A primary touch starts a new gesture, so a release lost outside the page cannot block later presses.
        if (event.isPrimary !== false) this.touches.clear();
        this.touches.add(event.pointerId);
        // A second finger is a pinch or a scroll, never a press.
        if (this.touches.size > 1) this.cancel();
      }
      this.dismissing = false;
      if (this.menu && !this.menu.panel.contains(event.target)) { this.close(); this.dismissing = true; }
    }

    begin(event) {
      if (this.dismissing) { this.dismissing = false; return; }
      if (this.press || this.menu || event.isPrimary === false || this.touches.size > 1) return;
      if (event.pointerType === "mouse" && event.button !== 0) return;
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      const target = event.target?.nodeType === 1 ? event.target : event.target?.parentElement;
      if (!target || target.closest(INTERACTIVE)) return;
      const message = target.closest(".message.user, .message.agent");
      if (!message || !this.timeline.contains(message) || !MessageActions.textOf(message)) return;
      // An existing selection keeps its native handles and callout.
      if (this.hasSelection()) return;
      const touch = event.pointerType !== "mouse";
      // Touch suppresses the native selection callout for this gesture only.
      if (touch) message.classList.add("message-pressing");
      this.press = {message, pointerId: event.pointerId, pointerType: event.pointerType || "mouse",
        x: event.clientX, y: event.clientY, timer: this.view.setTimeout(() => this.fire(), PRESS_DELAY_MS)};
    }

    move(event) {
      const press = this.press;
      if (!press || event.pointerId !== press.pointerId) return;
      if (Math.hypot(event.clientX - press.x, event.clientY - press.y) > MOVE_TOLERANCE_PX) this.cancel();
    }

    release(event, cancelled = false) {
      if (event.pointerType === "touch") this.touches.delete(event.pointerId);
      const press = this.press;
      if (press && event.pointerId === press.pointerId) this.cancel();
      else if (this.menu?.pressId === event.pointerId) {
        this.menu.pressId = null;
        if (!cancelled) this.suppressUntil = this.now() + CLICK_SUPPRESSION_MS;
      }
    }

    contextMenu(event) {
      // Android reports its own long press as a context menu; mouse context menus stay native.
      if (this.menu?.pressType && this.menu.pressType !== "mouse") { event.preventDefault(); return; }
      if (this.press && this.press.pointerType !== "mouse") { event.preventDefault(); this.fire(); }
    }

    click(event) {
      if (this.now() > this.suppressUntil) return;
      this.suppressUntil = 0;
      event.preventDefault(); event.stopPropagation();
    }

    keyDown(event) {
      if (event.key === "Escape" && this.menu) { event.preventDefault(); this.close({focus: true}); }
    }

    hasSelection() {
      const selection = this.view.getSelection?.();
      return !!selection && !selection.isCollapsed &&
        (this.timeline.contains(selection.anchorNode) || this.timeline.contains(selection.focusNode));
    }

    selectionChanged() {
      if (!this.hasSelection()) return;
      // A drag that selects text is a selection, not a press.
      this.cancel();
      if (this.menu) this.close();
    }

    dismissForLayout() {
      this.cancel();
      if (this.menu) this.close();
    }

    cancel() {
      const press = this.press;
      if (!press) return;
      this.press = null;
      this.view.clearTimeout(press.timer);
      if (this.menu?.message !== press.message) press.message.classList.remove("message-pressing");
    }

    fire() {
      const press = this.press;
      if (!press) return;
      this.press = null;
      this.view.clearTimeout(press.timer);
      // A live update can replace the row while the timer runs.
      if (!press.message.isConnected || !this.timeline.contains(press.message)) {
        press.message.classList.remove("message-pressing"); return;
      }
      this.open(press);
    }

    open({message, x, y, pointerType, pointerId}) {
      this.close();
      const doc = this.document, text = MessageActions.textOf(message);
      if (!text) { message.classList.remove("message-pressing"); return; }
      const panel = doc.createElement("div");
      panel.className = "thread-action-menu message-action-menu";
      panel.setAttribute("role", "menu"); panel.setAttribute("aria-label", "Message actions");
      const item = (label, run) => {
        const button = doc.createElement("button");
        button.type = "button"; button.textContent = label; button.setAttribute("role", "menuitem");
        button.addEventListener("click", event => { event.stopPropagation(); run(button); });
        panel.append(button);
        return button;
      };
      const touch = pointerType !== "mouse";
      this.menu = {panel, message, text, pressId: pointerId ?? null, pressType: pointerType, timer: null,
        focus: doc.activeElement};
      item("Copy", button => this.copy(button));
      // Touch gives up native selection for the press, so the menu offers it back.
      if (touch) item("Select text", () => this.selectText());
      panel.addEventListener("keydown", event => this.menuKey(event));
      message.dataset.messageMenu = "open";
      if (touch) message.classList.add("message-pressing");
      doc.body.append(panel);
      this.place(panel, x, y, touch);
      // Moving focus on touch would close an open keyboard and resize the viewport under the menu.
      if (!touch) panel.querySelector("button")?.focus({preventScroll: true});
    }

    place(panel, x, y, touch) {
      const viewport = this.view.visualViewport;
      const left = viewport?.offsetLeft || 0, top = viewport?.offsetTop || 0;
      const width = viewport?.width || this.view.innerWidth, height = viewport?.height || this.view.innerHeight;
      const size = panel.getBoundingClientRect();
      const minX = left + VIEWPORT_EDGE_PX, maxX = left + width - size.width - VIEWPORT_EDGE_PX;
      const minY = top + VIEWPORT_EDGE_PX, maxY = top + height - size.height - VIEWPORT_EDGE_PX;
      // A finger covers the point it presses, so touch menus open above it; a pointer's open beside it.
      let menuX = touch ? x - size.width / 2 : x, menuY = touch ? y - size.height - MENU_GAP_PX : y;
      if (touch && menuY < minY) menuY = y + MENU_GAP_PX * 2;
      if (!touch && menuY > maxY) menuY = y - size.height;
      panel.style.left = Math.max(minX, Math.min(menuX, maxX)) + "px";
      panel.style.top = Math.max(minY, Math.min(menuY, maxY)) + "px";
    }

    menuKey(event) {
      const buttons = [...this.menu.panel.querySelectorAll("button")].filter(button => !button.disabled);
      const index = buttons.indexOf(this.document.activeElement);
      let next;
      if (event.key === "ArrowDown") next = (index + 1) % buttons.length;
      if (event.key === "ArrowUp") next = (index - 1 + buttons.length) % buttons.length;
      if (event.key === "Home") next = 0;
      if (event.key === "End") next = buttons.length - 1;
      if (next !== undefined) { event.preventDefault(); buttons[next]?.focus({preventScroll: true}); }
      if (event.key === "Tab") this.close({focus: true});
    }

    async copy(button) {
      const menu = this.menu;
      if (!menu || button.disabled) return;
      button.disabled = true;
      try {
        await MessageActions.writeText(this.view, menu.text);
      } catch (error) {
        if (this.menu === menu) this.close();
        this.onError?.(new Error(COPY_FAILED), error);
        return;
      }
      this.status.textContent = "Message copied.";
      if (this.menu !== menu) return;
      button.textContent = "Copied";
      menu.timer = this.view.setTimeout(() => { if (this.menu === menu) this.close({focus: true}); }, CONFIRMATION_MS);
    }

    selectText() {
      const menu = this.menu;
      if (!menu) return;
      const body = menu.message.querySelector(":scope > .text");
      this.close();
      if (!body?.isConnected) return;
      const range = this.document.createRange(), selection = this.view.getSelection();
      range.selectNodeContents(body);
      selection.removeAllRanges(); selection.addRange(range);
    }

    /* After each conversation render: a menu or press on a replaced row closes. */
    reconcile() {
      if (this.press && !this.press.message.isConnected) this.cancel();
      if (this.menu && !this.menu.message.isConnected) this.close();
    }

    close({focus = false} = {}) {
      const menu = this.menu;
      if (!menu) return;
      this.menu = null;
      this.view.clearTimeout(menu.timer);
      menu.panel.remove();
      menu.message.classList.remove("message-pressing");
      delete menu.message.dataset.messageMenu;
      // Touch never moved focus into the menu, so only a pointer menu returns it.
      if (focus && menu.pressType === "mouse" && menu.focus?.isConnected && menu.focus !== this.document.body)
        menu.focus.focus({preventScroll: true});
      this.onClose?.();
    }
  }
  MessageActions.PRESS_DELAY_MS = PRESS_DELAY_MS;
  MessageActions.MOVE_TOLERANCE_PX = MOVE_TOLERANCE_PX;
  MessageActions.CONFIRMATION_MS = CONFIRMATION_MS;
  MessageActions.COPY_FAILED = COPY_FAILED;
  if (typeof module !== "undefined" && module.exports) module.exports = {MessageActions};
  else root.MessageActions = MessageActions;
})(globalThis);
