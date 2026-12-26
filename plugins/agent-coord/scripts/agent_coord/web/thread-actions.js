"use strict";

// Shared overview feedback. Menus live outside the scrolling columns so they
// remain reachable on narrow cards and at the bottom of the viewport.
function createThreadActions(doc, win) {
  let activeMenu = null;
  const notices = new Map(), flights = new Set();
  const make = (tag, text, className) => {
    const element = doc.createElement(tag);
    if (text) element.textContent = text;
    if (className) element.className = className;
    return element;
  };
  function closeMenu(focus = false) {
    if (!activeMenu) return;
    const {trigger, panel, list, dispose, backdrop} = activeMenu;
    dispose?.();
    backdrop?.remove();
    // Collapsing first hides the List action strip before focus can return.
    if (list && focus && trigger.isConnected) {
      trigger.focus({preventScroll: true});
      // Returning from a sheet should not schedule a row preview beneath the user's finger.
      if (backdrop && win.threadHover && !win.threadHover.isPinned()) win.threadHover.hide();
    }
    panel.remove(); trigger.setAttribute("aria-expanded", "false"); activeMenu = null;
    if (!list && focus && trigger.isConnected) trigger.focus();
  }
  doc.addEventListener("pointerdown", event => {
    // Keep the backdrop under the pointer until click so a tap cannot reach the List.
    if (activeMenu?.backdrop === event.target) return;
    if (activeMenu && !activeMenu.panel.contains(event.target) && !activeMenu.trigger.contains(event.target)) closeMenu();
  });
  doc.addEventListener("keydown", event => {
    if (event.key === "Escape" && activeMenu) { event.preventDefault(); closeMenu(true); }
  });
  function cancelMotion() { for (const stop of flights) stop(); flights.clear(); }
  win.addEventListener("scroll", event => {
    if (activeMenu?.scrollable && activeMenu.panel.contains(event.target)) return;
    closeMenu(); cancelMotion();
  }, {capture: true, passive: true});
  win.addEventListener("resize", () => { closeMenu(); cancelMotion(); });

  function menu(title, items, disabled = false) {
    const trigger = make("button", "⋮", "card-more");
    trigger.type = "button"; trigger.disabled = disabled;
    trigger.title = "Thread options";
    trigger.setAttribute("aria-label", "Thread options · " + title);
    trigger.setAttribute("aria-haspopup", "menu"); trigger.setAttribute("aria-expanded", "false");
    trigger.onclick = event => showMenu(trigger, title, items, event);
    return trigger;
  }
  function positionScrollableMenu(panel, trigger, sheet) {
    const viewport = win.visualViewport;
    const place = () => {
      const {offsetLeft: x, offsetTop: y, width, height} = viewport ||
        {offsetLeft: 0, offsetTop: 0, width: win.innerWidth, height: win.innerHeight};
      const edge = sheet ? 0 : 8, gap = 4;
      panel.style.maxWidth = Math.max(0, width - 2 * edge) + "px";
      // Leave a full touch target above the sheet for dismissal.
      panel.style.maxHeight = sheet ? `calc(${height}px - var(--hit-target))` : Math.max(0, height - 2 * edge) + "px";
      const rect = trigger.getBoundingClientRect(), size = panel.getBoundingClientRect();
      const right = x + width - edge, bottom = y + height - edge;
      const compact = sheet || size.width >= width - 2 * edge;
      const below = rect.bottom + gap, above = rect.top - gap - size.height;
      const top = compact ? bottom - size.height : below + size.height <= bottom ? below :
        above >= y + edge ? above : rect.top;
      panel.style.left = Math.max(x + edge, Math.min(rect.right, right) - size.width) + "px";
      panel.style.top = Math.max(y + edge, Math.min(top, bottom - size.height)) + "px";
    };
    place();
    viewport?.addEventListener("resize", place);
    viewport?.addEventListener("scroll", place);
    return () => {
      viewport?.removeEventListener("resize", place);
      viewport?.removeEventListener("scroll", place);
    };
  }

  function headerActionIcon({sourceAction, label}) {
    const paths = {
      "desktop-new-window": "M10 5H4v15h15v-6M13 4h7v7m0-7L10 14",
      "expand-chat": label === "Expand chat" ? "M4 9V4h5m6 0h5v5m0 6v5h-5m-6 0H4v-5" : "M9 4v5H4m16 0h-5V4M4 15h5v5m6 0v-5h5",
      "rename-thread": "M4 16 17 3l4 4L8 20l-5 1zM14 6l4 4",
      "fork-thread": "M6 7v10m0-3c0-6 12 0 12-7M4 5a2 2 0 1 0 4 0 2 2 0 1 0-4 0M16 5a2 2 0 1 0 4 0 2 2 0 1 0-4 0M4 19a2 2 0 1 0 4 0 2 2 0 1 0-4 0",
      park: label === "Move to Now" ? "M20 18v-4a5 5 0 0 0-5-5H4m6-6L4 9l6 6" : "M3 6h12M3 12h8M3 18h12m0-11 5 5-5 5",
      "snooze-thread-button": "M3 12a9 9 0 1 0 18 0 9 9 0 1 0-18 0M12 7v5l4 2",
      "quiet-thread": "M20 15A9 9 0 0 1 9 4a9 9 0 1 0 11 11Z",
      "collapse-background": "M2 12h5l3-8 4 16 3-8h5",
      "organize-thread": "M3 4h7v6H3zM14 4h7v6h-7zM3 14h7v6H3zM14 14h7v6h-7z",
      "assign-workspace-project": "M3 5h18v14H3zM3 10h18M9 10v9",
      "move-thread": "M3 5h7l2 3h9v11H3z",
      "attach-sidecar": "M7 13l8-8a4 4 0 0 1 6 6L11 21a6 6 0 0 1-8-8l10-10M7 13a2 2 0 0 0 3 3l8-8",
      "thread-schedules": "M4 5h16v15H4zM4 10h16M8 3v4m8-4v4",
      "thread-sidecars-toggle": "M2 12Q12-3 22 12 12 27 2 12ZM9 12a3 3 0 1 0 6 0 3 3 0 1 0-6 0",
      "close-when-done": "M5 3h14M5 21h14M7 3v4l10 10v4M17 3v4L7 17v4",
      "close-thread": label === "Reopen" ? "M4 10a8 8 0 1 1 1 7M4 4v6h6" : "M6 6l12 12M6 18 18 6",
    };
    const path = paths[sourceAction];
    if (!path) return null;
    const icon = make("span");
    icon.setAttribute("aria-hidden", "true");
    icon.innerHTML = label === "Stop and close"
      ? '<svg viewBox="0 0 24 24" fill="currentColor"><rect x="5" y="5" width="14" height="14" rx="2"/></svg>'
      : `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="${path}"/></svg>`;
    return icon;
  }

  function showMenu(trigger, title, items, event, {list = false, header = false, headerStatus = ""} = {}) {
    event.stopPropagation();
    const same = activeMenu?.trigger === trigger; closeMenu(); if (same) return;
    const panel = make("div", "", "thread-action-menu"); panel.setAttribute("role", "menu");
    panel.setAttribute("aria-label", "Thread options · " + title);
    const buttons = [];
    let container = panel, section;
    const scrollable = list || header;
    if (header) {
      panel.classList.add("header-options");
      const heading = make("div", "", "header-options-heading");
      heading.append(make("span", title, "header-options-title"));
      if (headerStatus) {
        heading.append(make("span", headerStatus, "header-options-status"));
        panel.setAttribute("aria-description", headerStatus);
      }
      heading.title = title;
      heading.setAttribute("aria-hidden", "true");
      panel.append(heading);
    }
    if (list) {
      panel.classList.add("list-options");
      const status = items.find(item => item.interruptStatus)?.interruptStatus;
      const heading = make("div", status ? "" : title, "list-options-title");
      heading.title = title;
      if (status) {
        heading.classList.add("list-options-heading");
        heading.append(make("span", title, "list-options-name"), make("span", status, "list-options-status"));
        panel.setAttribute("aria-description", status);
      }
      heading.setAttribute("aria-hidden", "true");
      container = make("div", "", "list-options-scroll");
      panel.append(heading, container);
    }
    for (const item of items) {
      if (scrollable && (!section || section.dataset.section !== (item.section || "response"))) {
        section = make("div", "", header ? "header-options-section" : "list-options-section");
        section.dataset.section = item.section || "response";
        section.setAttribute("role", "group");
        container.append(section);
      }
      const button = make("button", header ? "" : item.label); button.type = "button";
      button.setAttribute("role", "menuitem");
      button.disabled = Boolean(item.disabled);
      if (header) {
        button.dataset.sourceAction = item.sourceAction;
        const label = make("span", item.label);
        if (item.note) {
          const note = make("small", item.note);
          note.id = item.sourceAction + "-menu-note";
          button.setAttribute("aria-label", item.label);
          button.setAttribute("aria-describedby", note.id);
          label.append(note);
        }
        const icon = headerActionIcon(item);
        if (icon) button.append(icon);
        button.append(label);
        if (item.label === "Stop and close") button.classList.add("header-options-stop");
      }
      if (item.title) button.title = item.title;
      button.onclick = event => { event.stopPropagation(); closeMenu(true); item.run(); };
      if (list && item.secondary) button.classList.add("list-options-secondary");
      if (list && item.wide) button.classList.add("list-options-wide");
      if (list && item.interruptStatus) button.classList.add("list-options-stop");
      if (!button.disabled) buttons.push(button);
      if (list && item.disabled && item.title) {
        const row = make("div", "", "list-options-unavailable");
        const reason = make("div", item.title, "list-options-reason");
        reason.id = "list-options-move-reason";
        button.setAttribute("aria-describedby", reason.id);
        // A tap on a disabled control can otherwise leave keyboard focus on the page.
        row.onpointerdown = event => event.preventDefault();
        row.append(button, reason);
        section.append(row);
      } else (section || container).append(button);
    }
    let surface = panel, backdrop, dismiss;
    // Enter activates on press and Space on release. A wheel or touch scroll
    // can hide the focused command between those events without moving focus.
    let spaceTarget = null;
    function guardHiddenActivation(event) {
      if (event.key !== "Enter" && event.key !== " ") return;
      const rect = event.target.getBoundingClientRect();
      const top = panel.getBoundingClientRect().top + panel.clientTop;
      const visible = rect.bottom > top && rect.top < top + panel.clientHeight;
      if (event.key === " ") {
        // A cancelled keydown alone does not suppress every native Space click.
        if (event.type === "keydown" && !event.repeat) spaceTarget = visible ? event.target : null;
        if (event.target !== spaceTarget) event.preventDefault();
        if (event.type === "keyup" || !visible) spaceTarget = null;
      }
      if (!visible) event.preventDefault();
    }
    if (header) panel.onkeyup = guardHiddenActivation;
    panel.onkeydown = event => {
      if (header) guardHiddenActivation(event);
      const index = buttons.indexOf(doc.activeElement);
      let next;
      if (event.key === "ArrowDown" || header && event.key === "ArrowRight") next = (index + 1) % buttons.length;
      if (event.key === "ArrowUp" || header && event.key === "ArrowLeft") next = (index - 1 + buttons.length) % buttons.length;
      if (event.key === "Home") next = 0;
      if (event.key === "End") next = buttons.length - 1;
      if (next !== undefined) {
        event.preventDefault();
        const target = buttons[next];
        if (scrollable && target && next === index) {
          // Focusing an already focused command does not reveal it after a wheel or touch scroll.
          const rect = target.getBoundingClientRect();
          const top = container.getBoundingClientRect().top + container.clientTop;
          const bottom = top + container.clientHeight;
          if (rect.top < top) container.scrollTop += rect.top - top;
          else if (rect.bottom > bottom) container.scrollTop += rect.bottom - bottom;
        } else target?.focus();
      }
      if (event.key === "Tab") {
        if (dismiss && event.shiftKey) { event.preventDefault(); dismiss.focus(); }
        else closeMenu(true);
      }
    };
    if (list && win.matchMedia("(max-width: 760px)").matches) {
      backdrop = make("div", "", "list-options-backdrop");
      backdrop.setAttribute("aria-hidden", "true");
      backdrop.onclick = event => { event.stopPropagation(); closeMenu(true); };
      doc.body.append(backdrop);
      // Keep dismissal outside the menu's command list and accessible name.
      surface = make("div", "", "list-options-frame");
      dismiss = make("button", "", "list-options-dismiss");
      dismiss.type = "button";
      dismiss.setAttribute("aria-label", "Dismiss thread options");
      dismiss.innerHTML = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true"><path d="M5 5 19 19M19 5 5 19"/></svg>';
      dismiss.onclick = backdrop.onclick;
      dismiss.onkeydown = event => {
        if (event.key === "Tab") {
          if (event.shiftKey) closeMenu(true);
          else { event.preventDefault(); buttons[0]?.focus(); }
        }
      };
      panel.classList.add("list-options-sheet");
      surface.append(dismiss, panel);
    }
    doc.body.append(surface);
    activeMenu = {trigger, panel: surface, list, scrollable, backdrop};
    trigger.setAttribute("aria-expanded", "true");
    if (scrollable) activeMenu.dispose = positionScrollableMenu(surface, trigger, Boolean(backdrop));
    else {
      const rect = trigger.getBoundingClientRect(), size = panel.getBoundingClientRect();
      const point = event.type === "contextmenu" && (event.clientX || event.clientY);
      const left = point ? event.clientX : rect.right - size.width;
      const top = point ? event.clientY : rect.bottom + 4;
      panel.style.left = Math.max(8, Math.min(left, win.innerWidth - size.width - 8)) + "px";
      panel.style.top = Math.max(8, top + size.height + 8 > win.innerHeight
        ? (point ? top : rect.top - 4) - size.height : top) + "px";
    }
    buttons[0]?.focus();
  }

  function notify(key, message, undo) {
    notices.get(key)?.();
    let region = doc.getElementById("thread-feedback");
    if (!region) {
      region = make("div", "", "thread-feedback"); region.id = "thread-feedback";
      region.setAttribute("aria-label", "Thread actions"); doc.body.append(region);
    }
    const notice = make("div", "", "thread-notice"), copy = make("span", message);
    copy.setAttribute("role", "status"); notice.append(copy);
    let timer, hovered = false, focused = false, pending = false, removed = false;
    const pause = () => win.clearTimeout(timer);
    const remove = () => {
      if (removed) return;
      removed = true; pause(); notice.remove(); notices.delete(key);
    };
    const resume = () => {
      pause();
      if (!removed && !hovered && !focused && !pending) timer = win.setTimeout(remove, undo ? 10000 : 6000);
    };
    notice.addEventListener("pointerenter", () => { hovered = true; pause(); });
    notice.addEventListener("pointerleave", () => { hovered = false; resume(); });
    notice.addEventListener("focusin", () => { focused = true; pause(); });
    notice.addEventListener("focusout", event => { focused = notice.contains(event.relatedTarget); resume(); });
    if (undo) {
      const button = make("button", "Undo", "quiet"); button.type = "button";
      button.onclick = async () => {
        if (pending || removed) return;
        pending = true; pause(); button.disabled = true;
        try { await undo(); remove(); }
        catch (error) { copy.textContent = error.message + " Try Undo again."; button.disabled = false; }
        finally { pending = false; resume(); }
      };
      notice.append(button);
    }
    const dismiss = make("button", "×", "quiet notice-dismiss"); dismiss.type = "button";
    dismiss.setAttribute("aria-label", "Dismiss notification"); dismiss.onclick = remove;
    notice.append(dismiss); region.append(notice); notices.set(key, remove); resume();
  }

  function captureClose(id) {
    const focused = doc.activeElement?.closest("#overview [data-card-thread]");
    const card = focused?.dataset.cardThread === id ? focused
      : [...doc.querySelectorAll("#overview [data-card-thread]")].find(el => el.dataset.cardThread === id);
    if (!card) return null;
    const rect = card.getBoundingClientRect();
    if (!rect.width || rect.bottom < 0 || rect.top > win.innerHeight) return null;
    return {copy: card.cloneNode(true), rect};
  }
  function closed(snapshot) {
    const tab = doc.getElementById("show-closed");
    if (!tab) return;
    tab.classList.add("thread-destination");
    win.setTimeout(() => tab.classList.remove("thread-destination"), 1000);
    if (!snapshot || win.matchMedia("(prefers-reduced-motion: reduce)").matches || !snapshot.copy.animate) return;
    const {copy, rect} = snapshot, target = tab.getBoundingClientRect();
    if (!target.width) return;
    copy.setAttribute("aria-hidden", "true"); copy.inert = true;
    for (const element of [copy, ...copy.querySelectorAll("[id]")]) element.removeAttribute("id");
    Object.assign(copy.style, {position: "fixed", left: rect.left + "px", top: rect.top + "px",
      width: rect.width + "px", height: rect.height + "px", margin: "0", pointerEvents: "none", zIndex: "1000"});
    doc.body.append(copy);
    const dx = target.left + target.width / 2 - rect.left - rect.width / 2;
    const dy = target.top + target.height / 2 - rect.top - rect.height / 2;
    const animation = copy.animate([{transform: "translate(0, 0) scale(1)", opacity: .8},
      {transform: `translate(${dx}px, ${dy}px) scale(.08)`, opacity: 0}],
    {duration: 320, easing: "ease-in", fill: "forwards"});
    const stop = () => { animation.cancel(); copy.remove(); flights.delete(stop); };
    flights.add(stop); animation.finished.then(stop, stop);
  }
  // Serialize prompts so concurrent card actions cannot stack modal dialogs.
  let closeChoice = Promise.resolve();
  async function prepareClose(id, api) {
    const plan = await api("threads/" + encodeURIComponent(id) + "/close-plan");
    const subagents = plan.subagents || [];
    if (!subagents.length) return {body: {}, subagents: []};
    const choose = async () => {
      let saved;
      try { saved = win.localStorage.getItem("agent-coord:close-subagents"); } catch (_) {}
      if (saved === "yes" || saved === "no") return saved;
      return new Promise(resolve => {
        const dialog = make("dialog"), title = make("h2", "Close subagent threads?");
        title.id = "close-subagents-title";
        dialog.setAttribute("aria-labelledby", title.id);
        const running = subagents.filter(item => item.running).length;
        const description = make("p", `${subagents.length} attached subagent thread${subagents.length === 1 ? "" : "s"}, including nested subagents. ` +
          (running ? `${running} still running. Yes stops running agents managed by Ribbon Field before closing their threads. Work in external apps may continue. ` : "") +
          "No closes only this thread and lets subagents continue. Conversation history is kept.");
        description.id = "close-subagents-description";
        dialog.setAttribute("aria-describedby", description.id);
        const label = make("label", "", "yolo-option"), remember = make("input");
        remember.type = "checkbox";
        label.append(remember, make("span", "Don’t ask me again"));
        const actions = make("div", "", "dialog-actions");
        const no = make("button", "No", "quiet"), yes = make("button", "Yes", "primary");
        no.type = yes.type = "button";
        let settled = false;
        const finish = choice => {
          if (settled) return;
          settled = true;
          if (choice && remember.checked) {
            try { win.localStorage.setItem("agent-coord:close-subagents", choice); } catch (_) {}
          }
          dialog.close(); dialog.remove(); resolve(choice);
        };
        no.onclick = () => finish("no"); yes.onclick = () => finish("yes");
        dialog.addEventListener("cancel", event => { event.preventDefault(); finish(null); });
        dialog.addEventListener("close", () => finish(null));
        actions.append(no, yes); dialog.append(title, description, label, actions);
        doc.body.append(dialog); dialog.showModal(); no.focus();
      });
    };
    const pending = closeChoice.then(choose);
    closeChoice = pending.catch(() => {});
    const choice = await pending;
    if (choice === null) return null;
    return {body: choice === "yes" ? {subagent_thread_ids: subagents.map(item => item.thread_id)} : {},
      subagents: choice === "yes" ? subagents : []};
  }
  return {menu, showMenu, closeMenu, notify, captureClose, closed, prepareClose};
}

if (typeof module !== "undefined") module.exports = createThreadActions;
