"use strict";

// Permission choices are supplied by the provider API; this view never maps modes.
class PermissionMenu {
  constructor({document: doc = document, view = window}) {
    this.doc = doc; this.view = view;
    doc.addEventListener("pointerdown", event => {
      if (!this.panel || this.panel.contains(event.target)) return;
      // Let the trigger's click toggle this menu before focusin dismisses it.
      if (this.trigger.contains(event.target)) event.preventDefault();
      else this.close();
    });
    doc.addEventListener("focusin", event => {
      if (this.panel && !this.panel.contains(event.target)) this.close();
    });
    view.addEventListener("resize", () => this.position());
    view.visualViewport?.addEventListener("resize", () => this.position());
    view.visualViewport?.addEventListener("scroll", () => this.position());
    view.addEventListener("scroll", event => {
      if (this.panel && !this.panel.contains(event.target)) this.position();
    }, {capture: true, passive: true});
    view.addEventListener("blur", () => { this.spacePress = null; });
  }
  close(focus = false) {
    const trigger = this.anchor?.() || this.trigger;
    this.anchor = null;
    this.spacePress = null;
    this.panel?.remove(); this.panel = null; this.request = null; this.rowLayout = null;
    this.trigger?.setAttribute("aria-expanded", "false"); this.trigger = null;
    if (focus && trigger?.isConnected) trigger.focus({preventScroll: true});
  }
  sync(id, unavailable) {
    if (this.panel && (id !== this.id || unavailable && !this.saving)) this.close();
  }
  node(tag, text, className) {
    const node = this.doc.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
  }
  summary(modes, selected, effective) {
    const note = this.node("div", null, "permission-summary");
    const line = (title, value) => {
      const row = this.node("div", null, "permission-setting");
      row.append(this.node("span", title), this.node("strong", value));
      note.append(row);
      return row;
    };
    const choice = modes.find(mode => mode.id === selected);
    const showCurrent = effective && effective !== selected;
    if (choice) {
      const title = choice.available === false || showCurrent ? "Requested for next message" : "Next message";
      const request = line(title, choice.label || selected);
      if (choice.available === false) request.append(this.node("span", "Unavailable", "permission-unavailable"));
    } else note.textContent = "Permissions for the next message";
    if (showCurrent)
      line("Current native mode", modes.find(mode => mode.id === effective)?.label || effective);
    return note;
  }
  reveal(button) {
    if (!this.panel || !button || button === this.panel) return;
    const available = this.panel.clientHeight - parseFloat(this.panel.style.scrollPaddingTop);
    button.scrollIntoView({block: button.offsetHeight > available ? "center" : "nearest", behavior: "instant"});
  }
  labelVisible(button) {
    const label = button.querySelector(".permission-option-label");
    if (!label) return true; // Retry has no separate description.
    const rect = label.getBoundingClientRect(), panel = this.panel.getBoundingClientRect();
    const top = panel.top + this.panel.clientTop + parseFloat(this.panel.style.scrollPaddingTop);
    const bottom = panel.top + this.panel.clientTop + this.panel.clientHeight;
    // A wrapped name may itself exceed the viewport. Test the visible part
    // in that case, and the middle of the name for ordinary rows.
    const y = rect.height > bottom - top
      ? (Math.max(top, rect.top) + Math.min(bottom, rect.bottom)) / 2
      : rect.top + rect.height / 2;
    return y >= top && y < bottom && label.contains(this.doc.elementFromPoint(rect.left + rect.width / 2, y));
  }
  activate(event, release) {
    const {key, target, repeat} = event;
    if (key !== "Enter" && key !== " ") return false;
    // Own keyboard activation only. Pointer and assistive clicks still use onclick.
    event.preventDefault();
    if (repeat || (release && key === "Enter")) return true;
    const pressed = this.spacePress;
    this.spacePress = null;
    if (target !== this.doc.activeElement || target.tagName !== "BUTTON" || target.disabled) return true;
    const rect = target.getBoundingClientRect();
    const x = rect.left + rect.width / 2, y = rect.top + rect.height / 2;
    const viewport = this.view.visualViewport;
    const outside = viewport && (x < viewport.offsetLeft || x >= viewport.offsetLeft + viewport.width ||
      y < viewport.offsetTop || y >= viewport.offsetTop + viewport.height);
    if (outside || !target.contains(this.doc.elementFromPoint(x, y)) || !this.labelVisible(target)) this.reveal(target);
    else if (key === " " && !release) this.spacePress = target;
    else if (key === "Enter" || target === pressed) target.click();
    return true;
  }
  async open(trigger, {id, load, select, anchor}) {
    if (this.panel && this.trigger === trigger) { this.close(true); return; }
    this.close(); this.anchor = anchor; this.trigger = trigger; this.id = id; this.saving = false;
    const panel = this.node("div", null, "model-menu permission-menu"); this.panel = panel;
    panel.setAttribute("role", "menu"); panel.setAttribute("aria-label", "Session permissions"); panel.tabIndex = -1;
    trigger.setAttribute("aria-expanded", "true"); this.doc.body.append(panel);
    const cancelPress = () => { this.spacePress = null; };
    panel.addEventListener("focusout", cancelPress);
    panel.addEventListener("scroll", cancelPress);
    panel.onkeyup = event => { this.activate(event, true); };
    panel.onkeydown = event => {
      if (this.activate(event, false)) return;
      if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); this.close(true); return; }
      if (event.key === "Tab") { this.close(true); return; }
      const buttons = [...panel.querySelectorAll("button:not(:disabled)")], index = buttons.indexOf(this.doc.activeElement);
      const next = event.key === "Home" ? 0 : event.key === "End" ? buttons.length - 1 :
        event.key === "ArrowDown" ? (index + 1) % buttons.length : event.key === "ArrowUp" ? (index - 1 + buttons.length) % buttons.length : null;
      if (next != null) { event.preventDefault(); buttons[next]?.focus({preventScroll: true}); this.reveal(buttons[next]); }
    };
    const request = {}; this.request = request;
    const current = () => this.panel === panel && this.request === request;
    const render = catalog => {
      if (!current()) return;
      panel.replaceChildren();
      const modes = catalog.permission_modes || [], selected = catalog.permission_mode;
      panel.append(this.summary(modes, selected, catalog.permission_mode_effective));
      if (!modes.length) {
        const empty = this.node("p", "No permission choices are available for this provider.", "permission-menu-status");
        empty.setAttribute("role", "status"); panel.append(empty);
      }
      const error = this.node("p", "", "permission-menu-error"); error.hidden = true; error.setAttribute("role", "alert");
      panel.append(error);
      for (const mode of modes) {
        const button = this.node("button", null, "model-option permission-option"); button.type = "button"; button.tabIndex = -1;
        button.dataset.mode = mode.id; button.setAttribute("role", "menuitemradio"); button.setAttribute("aria-checked", String(mode.id === selected));
        button.disabled = mode.available === false;
        const copy = this.node("span", null, "permission-option-copy"); copy.append(this.node("span", mode.label || mode.id, "permission-option-label"));
        if (button.disabled) copy.append(this.node("span", "Unavailable", "permission-unavailable"));
        const description = mode.available === false && mode.reason ? mode.reason : mode.description;
        if (description) copy.append(this.node("small", description, "permission-option-description"));
        const check = this.node("span", mode.id === selected ? "✓" : "", "model-check"); check.setAttribute("aria-hidden", "true");
        button.append(copy, check);
        // Focusing a button can scroll it between pointerdown and click.
        // Never let that reveal authorize the same gesture.
        let hiddenAtPress = false;
        button.onpointerdown = () => { hiddenAtPress = !this.labelVisible(button); };
        button.onclick = async event => {
          if (!current() || this.saving || button.disabled) return;
          // Assistive clicks have no pointer position. Keyboard presses
          // were already checked at the point of activation.
          if (event.detail && (hiddenAtPress || !this.labelVisible(button))) {
            this.reveal(button);
            return;
          }
          if (mode.id === selected) { this.close(true); return; }
          this.saving = true; panel.setAttribute("aria-busy", "true");
          panel.focus({preventScroll: true});
          const enabled = panel.querySelectorAll("button:enabled");
          for (const option of enabled) option.disabled = true;
          error.hidden = true;
          try { await select(mode); if (current()) this.close(true); }
          catch (failure) {
            if (current()) {
              for (const option of enabled) option.disabled = false;
              error.textContent = failure.message; error.hidden = false;
              this.position();
              button.focus({preventScroll: true});
              this.reveal(button);
            }
          } finally {
            if (current()) { this.saving = false; panel.removeAttribute("aria-busy"); }
          }
        };
        panel.append(button);
      }
      this.position();
      const focused = panel.querySelector('button[aria-checked="true"]:not(:disabled)') || panel.querySelector("button:not(:disabled)") || panel;
      focused.focus({preventScroll: true});
      if (focused !== panel) {
        focused.scrollIntoView({block: "center", behavior: "instant"});
        // Include the first clipped row's name when the focused choice
        // can remain fully visible below it.
        const top = panel.getBoundingClientRect().top + panel.clientTop + parseFloat(panel.style.scrollPaddingTop);
        const first = [...panel.querySelectorAll("button")].find(row => row.getBoundingClientRect().bottom > top);
        if (first && focused.getBoundingClientRect().bottom - first.getBoundingClientRect().top <= panel.clientHeight - parseFloat(panel.style.scrollPaddingTop))
          first.scrollIntoView({block: "start", behavior: "instant"});
      }
    };
    const fetch = async () => {
      const loading = this.node("p", "Loading permissions…", "permission-menu-status"); loading.setAttribute("role", "status");
      panel.replaceChildren(loading); this.position(); panel.focus({preventScroll: true});
      try { render(await load()); }
      catch (error) {
        if (!current()) return;
        const message = this.node("p", error.message, "permission-menu-error"); message.setAttribute("role", "alert");
        const retry = this.node("button", "Retry", "model-option"); retry.type = "button"; retry.setAttribute("role", "menuitem"); retry.onclick = fetch;
        panel.replaceChildren(message, retry); this.position(); retry.focus({preventScroll: true});
      }
    };
    await fetch();
  }
  position() {
    if (!this.panel) return;
    const viewport = this.view.visualViewport, style = this.view.getComputedStyle(this.panel);
    const edge = parseFloat(style.getPropertyValue("--chat-menu-edge")) || 12, gap = parseFloat(style.getPropertyValue("--chat-menu-gap")) || 8;
    const width = viewport?.width || this.view.innerWidth, height = viewport?.height || this.view.innerHeight;
    const left = viewport?.offsetLeft || 0, top = viewport?.offsetTop || 0;
    if (this.anchor) {
      const trigger = this.anchor();
      if (!trigger) { this.close(); return; }
      if (trigger !== this.trigger) {
        this.trigger.setAttribute("aria-expanded", "false");
        this.trigger = trigger;
        trigger.setAttribute("aria-expanded", "true");
      }
    }
    const panel = this.panel, rect = this.trigger.getBoundingClientRect();
    // More sits below the draft toolbar divider. Keep the trigger for
    // horizontal alignment and focus, but clear the entire toolbar above it.
    const toolbar = this.trigger.closest(".session-draft .composer-toolbar")?.getBoundingClientRect();
    const upperEdge = toolbar?.height ? toolbar.top : rect.top;
    const above = upperEdge - top - gap - edge, below = top + height - edge - rect.bottom - gap;
    panel.classList.toggle("permission-above-toolbar", Boolean(toolbar?.height && above >= below));
    const limit = Math.max(0, Math.min(height - edge * 2, Math.max(above, below)));
    panel.style.maxWidth = Math.max(0, width - edge * 2) + "px";
    panel.style.maxHeight = limit + "px";
    const size = panel.getBoundingClientRect();
    panel.style.left = Math.max(left + edge, Math.min(rect.right - size.width, left + width - size.width - edge)) + "px";
    const y = above >= below ? upperEdge - size.height - gap : rect.bottom + gap;
    panel.style.top = Math.max(top + edge, Math.min(y, top + height - size.height - edge)) + "px";
    // Let exceptionally long summaries scroll away instead of obscuring choices.
    const summary = panel.querySelector(".permission-summary");
    const alert = panel.querySelector(".permission-menu-error");
    const header = alert && !alert.hidden ? alert : summary;
    const pinned = header && header.offsetHeight <= limit / 3;
    panel.classList.toggle("permission-pinned", Boolean(pinned));
    panel.style.scrollPaddingTop = (pinned ? header.offsetHeight : 0) + "px";
    // Very long descriptions can put the row center more than a screen
    // from its name. Keep a short name in reach while reading that row.
    const available = panel.clientHeight - parseFloat(panel.style.scrollPaddingTop);
    panel.style.setProperty("--permission-heading-offset", panel.style.scrollPaddingTop);
    // Moving the viewport without changing the list geometry needs no row reads.
    const previous = this.rowLayout;
    const {clientWidth, scrollHeight} = panel;
    if (!previous || previous.available !== available || previous.clientWidth !== clientWidth || previous.scrollHeight !== scrollHeight) {
      this.rowLayout = {available, clientWidth, scrollHeight};
      for (const row of panel.querySelectorAll(".permission-option:enabled")) {
        row.classList.toggle("permission-oversized", row.offsetHeight > available &&
          row.querySelector(".permission-option-label").offsetHeight < available / 2);
      }
    }
    if (panel.contains(this.doc.activeElement)) this.reveal(this.doc.activeElement);
  }
}
if (typeof module !== "undefined" && module.exports) module.exports = {PermissionMenu};
else globalThis.PermissionMenu = PermissionMenu;
