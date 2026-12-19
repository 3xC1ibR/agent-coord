"use strict";

// Move the existing controls into a native dialog so their state and handlers
// remain shared with desktop. Only the transcript scrolls in the mobile frame.
class MobileChat {
  constructor({document: doc = document, view = window, onBack, onLayout, onContextLayout}) {
    this.doc = doc;
    this.view = view;
    this.onLayout = onLayout;
    this.onContextLayout = onContextLayout;
    this.$ = id => doc.getElementById(id);
    // Pane documents share the dispatcher's compact layout breakpoint, so the
    // conversation still provides its own back button when pane chrome is hidden.
    const pane = view.frameElement?.classList.contains("conversation-pane-frame");
    this.media = view.matchMedia(`(max-width: ${pane ? 800 : 720}px), (max-width: 1100px) and (hover: none) and (pointer: coarse)`);
    this.tabs = !pane && this.$("conversation-tabs")?.parentElement;
    if (this.tabs) {
      this.tabsHome = doc.createComment("workspace tabs");
      this.tabs.before(this.tabsHome);
      // The context panel and thread actions can narrow the strip without
      // resizing the window. Keep the active identity visible in that case.
      this.tabObserver = new view.ResizeObserver(() => {
        if (this.tabs.parentElement === this.tabsHome.parentElement) return;
        const current = this.tabs.querySelector(".conversation-tab[data-selected=true]");
        current?.scrollIntoView({block: "nearest", inline: "nearest"});
      });
      this.tabObserver.observe(this.$("conversation-tabs"));
    }
    this.dialog = this.$("mobile-thread-sheet");
    this.trigger = this.$("mobile-chat-actions");
    this.notice = this.$("error");
    this.panel = this.$("context-panel");
    this.actions = doc.querySelector(".session-actions");
    this.info = doc.querySelector(".session-statusbar");
    this.composerOptions = this.$("composer-options");
    this.sendWork = this.$("send-work-mobile-chat");
    this.origin = this.$("thread-origin");
    this.homes = [this.actions, this.panel, this.info, this.composerOptions, this.sendWork, this.origin, this.notice].map(element => {
      const marker = doc.createComment("mobile chat control position");
      element.before(marker);
      return {element, marker};
    });
    this.$("mobile-chat-back").onclick = onBack;
    if (pane && view.parent.document.body.classList.contains("dispatcher-workspace")) {
      this.$("mobile-chat-back").setAttribute("aria-label", "Back to dispatcher");
    }
    this.trigger.onclick = () => this.open("actions");
    this.$("mobile-show-context").onclick = () => this.open("context");
    this.$("mobile-sheet-back").onclick = () => this.open("actions");
    this.dialog.addEventListener("close", () => {
      this.trigger.setAttribute("aria-expanded", String(this.dialog.open));
      this.$("composer-more")?.setAttribute("aria-expanded", String(this.dialog.open));
      this.layoutContext();
    });
    this.dialog.addEventListener("click", event => {
      if (event.target !== this.dialog) return;
      const bounds = this.dialog.getBoundingClientRect();
      if (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom) this.close();
    });
    // Close before the original handler opens a confirmation or edit dialog.
    this.dialog.addEventListener("click", event => {
      const button = event.target.closest("button");
      if (button && button.id !== "speech-toggle" && button.id !== "composer-quiet" && !button.closest(".context-panel-tabs, .agent-tree-panel") &&
          !button.disabled && (this.actions.contains(button) || this.panel.contains(button) || this.info.contains(button) ||
            this.composerOptions.contains(button) || button === this.sendWork)) this.close();
    }, {capture: true});
    this.media.addEventListener("change", () => this.sync());
    if (view.MutationObserver) {
      this.noticeObserver = new view.MutationObserver(() => {
        this.layoutNotice();
        this.layoutTabs();
      });
      this.noticeObserver.observe(this.$("conversation"), {attributes: true, attributeFilter: ["hidden"]});
    }
    view.visualViewport?.addEventListener("resize", () => this.viewport());
    view.visualViewport?.addEventListener("scroll", () => this.viewport());
    this.sync();
  }

  get matches() { return this.media.matches; }

  sync() {
    this.close();
    this.$("composer-tools")?.hidePopover?.();
    this.$("composer-tooltip")?.hidePopover?.();
    this.doc.body.classList.toggle("mobile-chat", this.matches);
    // Keep tab order consistent with the touch layout, with More between Stop and Send.
    const stop = this.$("stop");
    if (stop) this.$(this.matches ? "composer-more" : "send").before(stop);
    if (this.matches) {
      this.$("mobile-sheet-actions").append(this.actions);
      this.$("mobile-sheet-context").append(this.panel);
      this.$("mobile-sheet-info").append(this.info);
      this.$("mobile-sheet-info").append(this.origin);
      this.$("mobile-sheet-composer").append(this.sendWork);
      this.layoutContext();
    } else {
      for (const {element, marker} of this.homes) marker.after(element);
      this.onContextLayout();
    }
    this.layoutComposer();
    this.layoutNotice();
    this.placeholder();
    this.viewport();
  }

  layoutNotice() {
    const marker = this.homes.find(home => home.element === this.notice).marker;
    const timeline = this.$("timeline");
    const inConversation = this.matches && !this.$("conversation").hidden;
    const target = inConversation ? timeline.parentElement : marker.parentElement;
    if (this.notice.parentElement !== target) {
      if (inConversation) timeline.before(this.notice);
      else marker.after(this.notice);
    }
  }

  placeholder(desktop, mobile) {
    if (desktop !== undefined) this.prompts = {desktop, mobile};
    if (this.prompts) this.$("message").placeholder = this.matches ? this.prompts.mobile : this.prompts.desktop;
  }

  // The desktop conversation shares one header with its open tabs. The
  // overview and dispatcher need their tabs back outside the conversation.
  layoutTabs() {
    if (!this.tabs) return;
    const inHeader = !this.matches && !this.docked && !this.$("conversation").hidden;
    const target = inHeader ? this.doc.querySelector(".conversation-head") : this.tabsHome.parentElement;
    if (this.tabs.parentElement === target) return;
    if (inHeader) target.prepend(this.tabs);
    else this.tabsHome.after(this.tabs);
  }

  layoutComposer(docked = this.docked) {
    this.docked = docked;
    this.layoutTabs();
    const marker = this.homes.find(home => home.element === this.composerOptions).marker;
    const target = this.matches && !docked ? this.$("mobile-sheet-composer") : marker.parentElement;
    // Status refreshes must not detach a focused control in the open sheet.
    if (this.composerOptions.parentElement !== target) {
      if (target === marker.parentElement) marker.after(this.composerOptions);
      else target.append(this.composerOptions);
    }
  }

  viewport() {
    const viewport = this.view.visualViewport;
    const style = this.doc.body.style;
    if (!this.matches || !viewport) {
      style.removeProperty("--mobile-viewport-height");
      style.removeProperty("--mobile-viewport-top");
    } else if (viewport.scale === 1) {
      // iOS changes the visual viewport, rather than 100dvh, for its keyboard.
      style.setProperty("--mobile-viewport-height", viewport.height + "px");
      style.setProperty("--mobile-viewport-top", viewport.offsetTop + "px");
    }
    if (this.frame) this.view.cancelAnimationFrame(this.frame);
    this.frame = this.view.requestAnimationFrame(() => { this.frame = null; this.onLayout(); });
  }

  open(mode) {
    if (!this.matches) return;
    this.mode = mode;
    const context = mode === "context";
    this.$("mobile-sheet-title").textContent = context ? "Thread context" : "Thread actions";
    this.$("mobile-sheet-actions").hidden = context;
    this.$("mobile-show-context").hidden = context;
    this.$("mobile-sheet-info").hidden = context;
    this.$("mobile-sheet-composer").hidden = context;
    this.$("mobile-sheet-context").hidden = !context;
    this.$("mobile-sheet-back").hidden = !context;
    // Prepare context before showModal chooses its initial focus target.
    this.panel.hidden = !context;
    if (context) this.$("thread-context").open = true;
    if (!this.dialog.open) this.dialog.showModal();
    this.trigger.setAttribute("aria-expanded", "true");
    this.$("composer-more")?.setAttribute("aria-expanded", "true");
    this.layoutContext();
    if (context) this.$("mobile-sheet-back").focus({preventScroll: true});
  }

  close() { if (this.dialog.open) this.dialog.close(); }

  layoutContext() {
    if (!this.matches) return;
    this.panel.hidden = !this.dialog.open || this.mode !== "context";
    this.$("conversation").classList.add("context-collapsed");
  }

  status(label, key) {
    this.statusLabel = label; this.statusKey = key;
    this.paintStatus();
  }

  /* The running turn's elapsed time replaces the plain "Working" status. */
  elapsed(text) {
    if ((this.elapsedText || "") === (text || "")) return;
    this.elapsedText = text || "";
    this.paintStatus();
  }

  connection(text) {
    if ((this.connectionText || "") === (text || "")) return;
    this.connectionText = text || "";
    this.paintStatus();
  }

  paintStatus() {
    const status = this.$("mobile-chat-status");
    if (!status || this.statusKey === undefined) return;
    const label = this.connectionText || (this.statusKey === "running" && this.elapsedText ? this.elapsedText : this.statusLabel);
    status.setAttribute("aria-label", label);
    status.title = label;
    status.dataset.status = this.connectionText ? "input" : this.statusKey;
  }
}

if (typeof module !== "undefined" && module.exports) module.exports = {MobileChat};
