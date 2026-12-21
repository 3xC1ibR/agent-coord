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
    if (activeMenu?.list && activeMenu.panel.contains(event.target)) return;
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
  function positionListMenu(panel, trigger, sheet) {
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

  function showMenu(trigger, title, items, event, {list = false} = {}) {
    event.stopPropagation();
    const same = activeMenu?.trigger === trigger; closeMenu(); if (same) return;
    const panel = make("div", "", "thread-action-menu"); panel.setAttribute("role", "menu");
    panel.setAttribute("aria-label", "Thread options · " + title);
    const buttons = [];
    let container = panel, section;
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
      if (list && (!section || section.dataset.section !== (item.section || "response"))) {
        section = make("div", "", "list-options-section");
        section.dataset.section = item.section || "response";
        section.setAttribute("role", "group");
        container.append(section);
      }
      const button = make("button", item.label); button.type = "button";
      button.setAttribute("role", "menuitem");
      button.disabled = Boolean(item.disabled);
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
    panel.onkeydown = event => {
      const index = buttons.indexOf(doc.activeElement);
      let next;
      if (event.key === "ArrowDown") next = (index + 1) % buttons.length;
      if (event.key === "ArrowUp") next = (index - 1 + buttons.length) % buttons.length;
      if (event.key === "Home") next = 0;
      if (event.key === "End") next = buttons.length - 1;
      if (next !== undefined) {
        event.preventDefault();
        const target = buttons[next];
        if (list && target && next === index) {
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
    activeMenu = {trigger, panel: surface, list, backdrop};
    trigger.setAttribute("aria-expanded", "true");
    if (list) activeMenu.dispose = positionListMenu(surface, trigger, Boolean(backdrop));
    else {
      const rect = trigger.getBoundingClientRect(), size = panel.getBoundingClientRect();
      panel.style.left = Math.max(8, Math.min(rect.right - size.width, win.innerWidth - size.width - 8)) + "px";
      panel.style.top = Math.max(8, rect.bottom + size.height + 8 > win.innerHeight
        ? rect.top - size.height - 4 : rect.bottom + 4) + "px";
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
