"use strict";

// Shared by cards, inbox rows and conversation tabs, without per-thread listeners.
// The hover preview doubles as a lens: what the agent is doing now, where it
// stands, what comes next, what came before, its sub-agents, and the latest
// message. Clicking inside pins it.
function createThreadHover({overview, tabs = null, document, window, getThread, loadPreview, relativeTime,
  markdown = typeof module !== "undefined" && module.exports ? require("./markdown.js") : globalThis.messageMarkdown,
  grouping = globalThis.threadGrouping, providerLogo = globalThis.providerLogo, select = null,
  schedule = setTimeout, cancel = clearTimeout, cacheMs = 3000}) {
  const panel = document.createElement("aside");
  panel.id = "thread-hover"; panel.className = "thread-hover"; panel.hidden = true;
  panel.setAttribute("role", "tooltip"); panel.dataset.pinned = "false";
  document.body.append(panel);
  const surfaces = [overview, tabs].filter(Boolean);
  const anchors = ".session[data-thread], .agent-row[data-thread], .tl-row[data-thread], .conversation-tab-select[data-thread-tab]";
  const threadId = el => el.dataset.thread || el.dataset.threadTab;
  let anchor = null, anchorSurface = null, current = null, openTimer, closeTimer, request = 0, pointerInside = false, pinned = false, trail = [], pointer = null;
  let openingPoint = null, placement = null, trigger = null;
  let reading, toggle, pressedTarget;
  function dismiss() {
    const origin = trigger?.isConnected ? trigger : anchor;
    if (panel.contains(document.activeElement)) origin?.focus?.({preventScroll: true});
    hide();
  }
  const cache = new Map();
  const PROVIDERS = {muse: "Muse Code", codex: "Codex", claude: "Claude", kimi: "Kimi", antigravity: "Antigravity"};
  const VERBS = {run: "Running", edit: "Editing", read: "Reading", tool: "Using"};
  function element(tag, text, className) {
    const el = document.createElement(tag); el.textContent = text; el.className = className || ""; return el;
  }
  function markdownBody(text, className) {
    const el = element("div", "", className + " markdown");
    el.innerHTML = markdown.render(text);
    // Add optional breaks without inserting characters into copied Markdown.
    for (const code of el.querySelectorAll("code")) {
      if (code.closest("pre") || code.childElementCount) continue;
      const parts = code.textContent.split(/(?<=[_./-])(?![_./-])/);
      if (parts.length < 2) continue;
      code.textContent = parts[0];
      for (const part of parts.slice(1)) code.append(element("wbr", ""), document.createTextNode(part));
    }
    return el;
  }
  function statusOf(thread) {
    if (grouping) return {...grouping.status(thread), phase: grouping.phaseLabel(thread)};
    const running = thread.response_state === "working" || thread.status === "running";
    const key = running ? "running" : ["input", "action"].includes(thread.response_state) ? "waiting" : thread.response_state === "failed" ? "failed" : "idle";
    return {key, label: {running: "Working", waiting: "Needs you", failed: "Failed", idle: "Idle"}[key], phase: thread.checkpoint?.phase || ""};
  }
  function activityOf(thread, status) {
    // The state line already names the status; activity adds only the live tool and the time.
    const tool = thread.last_tool, last = Math.max(tool?.at || 0, thread.updated_at || 0);
    const when = last ? relativeTime(last) : "";
    if (status.key === "running" && (tool?.label || tool?.name))
      return {text: (VERBS[tool.kind] || "Using") + " “" + (tool.label || tool.name) + "”", when: tool.at ? relativeTime(tool.at) : when, live: true};
    return {text: "", when, live: status.key === "running"};
  }
  // Message excerpts are a glance, not a reading surface: Markdown syntax is dropped.
  function plainText(text) {
    return String(text || "")
      .replace(/```[^\n]*\n?/g, "").replace(/!?\[([^\]]*)\]\((?:[^()]|\([^()]*\))*\)/g, "$1")
      .replace(/^\s{0,3}(#{1,6}|>|[-*+]|\d+[.)])\s+/gm, "").replace(/(\*\*|__|\*|_|`)(?=\S)([^]*?\S)\1/g, "$2")
      .replace(/\s+/g, " ").trim();
  }
  function shortPath(path) { return String(path).replace(/^\/(Users|home)\/[^/]+/, "~"); }
  function hide() {
    cancel(openTimer); cancel(closeTimer); request++;
    openTimer = closeTimer = null;
    anchor?.removeAttribute("aria-describedby");
    trigger = null; anchor = null; anchorSurface = null; current = null; pointerInside = false; pinned = false; trail = [];
    panel.hidden = true; panel.dataset.pinned = "false"; panel.setAttribute("role", "tooltip");
    openingPoint = placement = null;
    panel.style.removeProperty("--thread-hover-available-height");
  }
  function restoreAnchor() {
    if (!anchor || anchor.isConnected) return !!anchor;
    const id = threadId(anchor);
    const selector = anchor.dataset.action === "peek" ? '[data-action="peek"][data-thread]' : anchors;
    const candidates = [...anchorSurface.querySelectorAll(selector)]
      .filter(el => threadId(el) === id && !el.closest('[hidden], [aria-hidden="true"]'));
    // :hover can still refer to the detached element until the next paint.
    const underPointer = pointer && document.elementFromPoint?.(pointer.x, pointer.y);
    const replacement = candidates.find(el => el.contains(underPointer) || el.matches(":hover") || el.contains(document.activeElement)) ||
      ((pinned || pointerInside) ? candidates[0] : null);
    if (!replacement) { hide(); return false; }
    anchor.removeAttribute("aria-describedby");
    anchor = replacement;
    trigger = anchor.querySelector?.(".tl-open") || anchor;
    if (!panel.hidden) anchor.setAttribute("aria-describedby", panel.id);
    return true;
  }
  const margin = 12;
  let preferredTop;
  function fitHeight(height) {
    const top = Math.max(margin, Math.min(preferredTop, window.innerHeight - height - margin));
    if (panel.style.top !== top + "px") panel.style.top = top + "px";
  }
  // Text can reflow without a viewport resize. Adjust only the vertical offset,
  // leaving the pointer placement and its existing height constraint alone.
  if (window.ResizeObserver) {
    new window.ResizeObserver(() => {
      if (!panel.hidden && !openingPoint) fitHeight(panel.offsetHeight);
    }).observe(panel);
  }
  function position() {
    if (!restoreAnchor()) return;
    const rect = anchor.getBoundingClientRect(), gap = 10;
    panel.style.maxHeight = "";
    if (!openingPoint) panel.style.removeProperty("--thread-hover-available-height");
    const width = panel.offsetWidth;
    let height = panel.offsetHeight;
    if (openingPoint) {
      // Capture one position when the preview opens. Loading, pinning and list
      // refreshes must not move the panel away from the pointer or its controls.
      if (!placement) placement = {
        left: openingPoint.x + gap + width <= window.innerWidth - margin ? openingPoint.x + gap : openingPoint.x - width - gap,
        top: Math.max(margin, Math.min(openingPoint.y + gap, window.innerHeight - height - margin)),
        height,
      };
      const left = Math.max(margin, Math.min(placement.left, window.innerWidth - width - margin));
      const top = Math.max(margin, Math.min(placement.top, window.innerHeight - Math.min(placement.height, window.innerHeight - margin * 2) - margin));
      panel.style.left = left + "px";
      panel.style.top = top + "px";
      panel.style.setProperty("--thread-hover-available-height", Math.max(0, window.innerHeight - top - margin) + "px");
      return;
    }
    if (pinned && window.innerWidth <= 720) {
      panel.style.left = (window.innerWidth - width) / 2 + "px";
      preferredTop = Infinity; // Keep touch previews aligned with the bottom edge.
      fitHeight(height);
      return;
    }
    const tab = anchor.dataset.threadTab !== undefined;
    let left = tab ? rect.left : rect.right + gap, top = tab ? rect.bottom + gap : rect.top;
    if (tab) {
      if (top + height > window.innerHeight - margin) {
        const below = window.innerHeight - top - margin, above = rect.top - gap - margin;
        if (height <= above) top = rect.top - height - gap;
        else {
          panel.style.maxHeight = Math.max(0, Math.max(below, above)) + "px";
          height = panel.offsetHeight;
          if (above > below) top = margin;
        }
      }
    } else if (left + width > window.innerWidth - margin) {
      if (rect.left - width - gap >= margin) left = rect.left - width - gap;
      else if (anchor.matches(".tl-row")) {
        // Keep the focused List row reachable even when neither side fits the full preview.
        const above = rect.top - gap - margin;
        const below = window.innerHeight - margin - rect.bottom - gap;
        const useAbove = height > below && above > below;
        panel.style.setProperty("--thread-hover-available-height", Math.max(0, useAbove ? above : below) + "px");
        height = panel.offsetHeight;
        left = rect.left;
        top = useAbove ? rect.top - height - gap : rect.bottom + gap;
      } else {
        left = rect.left; top = rect.bottom + gap;
        if (top + height > window.innerHeight - margin) top = rect.top - height - gap;
      }
    }
    panel.style.left = Math.max(margin, Math.min(left, window.innerWidth - width - margin)) + "px";
    preferredTop = top;
    fitHeight(height);
  }
  function childRequest(child) {
    const checkpoint = child.checkpoint;
    // A blocked status alone says nothing about who owns the next action.
    if (child.checkpoint_stale !== false || checkpoint?.next_actor !== "user" ||
        typeof checkpoint.next_action !== "string" || child.snoozed || child.status === "stalled" ||
        grouping?.acknowledgedRequest?.(child)) return "";
    if (child.handled_checkpoint_id && !(checkpoint.id > child.handled_checkpoint_id)) return "";

    // Keep links and formatting in the full preview. A flattened deletion or table
    // can change the instruction, so leave those to the full preview as well.
    const action = checkpoint.next_action.trim();
    if (!action || /<\/?[a-z][^>]*>|<!--|!\[/i.test(action)) return "";
    const template = document.createElement("template");
    template.innerHTML = markdown.render(action).replace(/<\/(p|h[1-6]|li)>/g, "$& ");
    if (template.content.querySelector("del, table")) return "";
    return template.content.textContent.replace(/\s+/g, " ").trim();
  }
  function agentRow(child, status, requestText, needsAttention) {
    const activity = activityOf(child, status);
    const button = element("button", "", "hover-agent"); button.type = "button";
    button.dataset.agent = child.thread_id;
    button.dataset.status = status.key;
    const dot = element("span", "", "dot " + status.key); dot.setAttribute("aria-hidden", "true");
    const copy = element("span", "", "hover-agent-copy");
    copy.append(element("span", child.title, "hover-agent-title"),
      element("small", activity.text || status.label || status.phase, "hover-agent-status"));
    if (requestText) {
      copy.className += " hover-agent-with-request";
      copy.append(element("span", requestText, "hover-agent-request"));
    }
    if (needsAttention) copy.append(element("span", "View agent", "hover-agent-cue"));
    button.append(dot, copy);
    button.setAttribute("aria-label", (needsAttention ? "View agent " : "Peek at ") + child.title + " · " + status.label +
      (requestText ? " · " + requestText : ""));
    button.onclick = event => {
      event?.stopPropagation?.();
      if (!current || !panel.contains(button)) return;
      trail.push({thread: current.thread, scroll: reading.scrollTop, child: child.thread_id});
      pinned = true;
      show(anchor, child.thread_id, {thread: child});
      reading.scrollTop = 0;
      reading.querySelector?.(".hover-back")?.focus({preventScroll: true});
    };
    return button;
  }
  function agentList(entries, label, needsAttention = false) {
    const list = element("ul", "", "hover-agents");
    list.setAttribute("aria-label", label);
    for (const {child, status, requestText} of entries) {
      const item = element("li", "");
      item.append(agentRow(child, status, requestText, needsAttention));
      list.append(item);
    }
    return list;
  }
  // Preserve deliberate scrolling away from keyboard focus, even by part of a row.
  function visibleOffset(control) {
    if (!reading || control === reading || !reading.contains(control)) return null;
    const bounds = reading.getBoundingClientRect(), rect = control.getBoundingClientRect();
    return rect.top >= bounds.top - 0.5 && rect.bottom <= bounds.bottom + 0.5 ? rect.top - bounds.top : null;
  }
  function render(thread, data, {loading = false, failed = false, expired = false} = {}) {
    const scrollTop = panel.scrollTop, offset = reading?.scrollTop || 0;
    const focused = panel.contains(document.activeElement) ? document.activeElement : null;
    const focusOffset = focused && visibleOffset(focused);
    panel.replaceChildren();
    panel.dataset.pinned = pinned ? "true" : "false";
    panel.setAttribute("role", pinned ? "dialog" : "tooltip");
    panel.setAttribute("aria-label", thread.title || "Thread preview");
    reading = element("div", "", "hover-reading");
    reading.tabIndex = 0;
    reading.setAttribute("aria-keyshortcuts", "Alt+ArrowDown");
    reading.setAttribute("role", "group");
    reading.setAttribute("aria-label", "Preview details");
    panel.append(reading);
    reading.append(element("h3", thread.title, "hover-title"));
    const status = statusOf(thread), activity = activityOf(thread, status);
    const state = element("div", "", "hover-state");
    const logo = providerLogo?.(thread.client, PROVIDERS[thread.client]);
    if (logo) state.append(logo);
    const dot = element("span", "", "dot " + status.key); dot.setAttribute("aria-hidden", "true");
    state.append(dot, element("span", status.label, "hover-state-label"));
    if (status.phase && status.phase !== status.label) state.append(element("span", "· " + status.phase, "hover-state-phase"));
    if (activity.when) state.append(element("span", "· " + activity.when, "hover-state-time"));
    // Keep the parent's own decision first. Otherwise put exceptions ahead of routine progress.
    const decision = thread.checkpoint?.next_actor === "user" && !thread.checkpoint_stale;
    const parentAction = decision && thread.checkpoint.next_action;
    const children = data?.children || [];
    const attention = [], other = [];
    for (const child of children) {
      const status = statusOf(child);
      const group = status.key === "waiting" || status.key === "failed" ? attention : other;
      group.push({child, status, requestText: group === attention && !failed && !expired ? childRequest(child) : ""});
    }
    let exceptions;
    if (attention.length) {
      const label = attention.length === 1 ? "1 agent needs attention" : attention.length + " agents need attention";
      const family = element("span", "", "hover-family");
      family.append(element("span", label, "hover-attention"));
      if (other.length) family.append(element("span", " · " + children.length + " total", "hover-total"));
      state.append(family);
      exceptions = agentList(attention, label, true);
      exceptions.className += " hover-exceptions";
    }
    reading.append(state);
    if (exceptions && !parentAction) reading.append(exceptions);
    if (activity.text) reading.append(element("p", activity.text, "hover-activity"));
    const summary = thread.checkpoint?.summary && markdownBody(thread.checkpoint.summary, "hover-summary");
    if (summary && thread.checkpoint_stale) {
      const time = thread.checkpoint.refreshed_at;
      reading.append(element("p", "New activity since this checkpoint" + (time ? " · " + relativeTime(time) : ""), "hover-stale"));
    }
    if (summary && !decision) reading.append(summary);
    if (!thread.checkpoint_stale && thread.checkpoint?.next_action) {
      const actor = thread.checkpoint.next_actor;
      const next = element("div", "", "hover-next");
      next.dataset.actor = actor || "";
      next.append(element("small", {user: "Your next step", agent: "Agent’s next step", external: "Waiting on"}[actor] || "Next step", "hover-next-actor"),
        markdownBody(thread.checkpoint.next_action, "hover-next-text"));
      reading.append(next);
    }
    if (summary && decision) reading.append(summary);
    if (exceptions && parentAction) reading.append(exceptions);
    if (other.length) {
      const count = other.length + (exceptions ? " other" : "") + (other.length === 1 ? " agent" : " agents");
      reading.append(element("h4", count, "hover-family"), agentList(other, count));
    }
    const section = element("section", "", "hover-message");
    const message = data?.latest_message;
    if (message) {
      const speaker = message.role === "user" ? "You" : PROVIDERS[thread.client] || "Agent";
      const body = element("p", "", "hover-message-text");
      body.append(element("span", speaker + ": ", "hover-speaker"),
        element("span", plainText(message.text) + (message.truncated ? "…" : ""), ""));
      section.append(body);
    } else section.append(element("p", loading ? "Loading latest message…" : failed ? "Latest message unavailable. Open the thread to try again." : "No conversation message available yet.", "hover-muted"));
    reading.append(section);
    // An earlier checkpoint from the same phase restates the current summary; show only a change of direction.
    const earlier = data?.previous_checkpoint;
    const phaseOf = phase => grouping ? grouping.phaseLabel({checkpoint: {phase}}) : phase;
    if (earlier?.summary && phaseOf(earlier.phase) !== phaseOf(thread.checkpoint?.phase)) {
      const label = "Earlier, " + phaseOf(earlier.phase) + (earlier.created_at ? " " + relativeTime(earlier.created_at) : "");
      reading.append(element("p", label + ": " + plainText(earlier.summary), "hover-earlier"));
    }
    const path = thread.cwd || thread.project_cwd;
    const place = [thread.project_name, path && shortPath(path)].filter(Boolean).join(" · ");
    if (trail.length) {
      const parent = trail[trail.length - 1];
      const back = element("button", "← " + parent.thread.title, "hover-back");
      back.type = "button";
      back.onclick = event => {
        event.stopPropagation();
        trail.pop();
        show(anchor, parent.thread.thread_id, {thread: parent.thread});
        reading.scrollTop = parent.scroll;
        const row = [...reading.querySelectorAll(".hover-agent")].find(el => el.dataset.agent === parent.child);
        (row || reading).focus?.({preventScroll: true});
      };
      reading.prepend(back);
    }
    const foot = element("div", "", "hover-foot");
    const where = element("small", place, "hover-path");
    if (path) where.title = path;
    if (place) foot.append(where);
    toggle = element("button", pinned ? "Close" : "Pin preview", "hover-close");
    toggle.type = "button";
    toggle.onclick = event => {
      event.stopPropagation();
      if (pinned) dismiss();
      else pin();
    };
    foot.append(toggle);
    if (select) {
      const open = element("button", "Open thread", "hover-open"); open.type = "button";
      open.onclick = event => { event?.stopPropagation?.(); const id = thread.thread_id; hide(); select(id); };
      foot.append(open);
    }
    panel.append(foot);
    position();
    panel.scrollTop = scrollTop;
    reading.scrollTop = offset;
    if (focused) {
      // A new checkpoint may reorder links or a refreshed family may reorder children.
      const replacement = focused.href ? [...reading.querySelectorAll("a")].find(el => el.href === focused.href)
        : [...panel.querySelectorAll("button")].find(el => el.className === focused.className && el.dataset.agent === focused.dataset.agent);
      if (focusOffset !== null && replacement && reading.contains(replacement)) {
        const rect = replacement.getBoundingClientRect(), bounds = reading.getBoundingClientRect();
        const target = Math.min(focusOffset, Math.max(0, bounds.height - rect.height));
        reading.scrollTop += rect.top - bounds.top - target;
      }
      (replacement || reading).focus({preventScroll: true});
    }
  }
  async function show(button, id, {thread: given} = {}) {
    if (!button?.isConnected) return;
    if (panel.hidden || current?.thread_id !== id) reading = null;
    anchor = button; panel.hidden = false;
    anchorSurface = surfaces.find(surface => surface.contains(button));
    anchor.setAttribute("aria-describedby", panel.id);
    const thread = given || getThread(id);
    if (!thread) { hide(); return; }
    const token = ++request, saved = cache.get(thread.thread_id);
    current = {thread_id: thread.thread_id, thread};
    render(thread, saved?.data || null, {loading: !saved, expired: saved && saved.expires <= Date.now()});
    try {
      const data = saved && saved.expires > Date.now() ? saved.data : await loadPreview(thread.thread_id);
      cache.set(thread.thread_id, {data, expires: Date.now() + cacheMs});
      if (cache.size > 30) cache.delete(cache.keys().next().value);
      if (token !== request || !restoreAnchor()) return;
      // The preview's record is fresher, but the list record carries the id and runtime fields.
      current = {thread_id: thread.thread_id, thread: {...thread, ...(data.thread || {}), thread_id: thread.thread_id}};
      render(current.thread, data);
    } catch (_) {
      if (token === request && restoreAnchor()) render(thread, saved?.data || null, {failed: true});
    }
  }
  function open(button, id, {thread} = {}) {
    // Phones and touch screens have no hover: a Peek button opens the lens already pinned.
    cancel(openTimer); cancel(closeTimer);
    if (anchor && anchor !== button) hide();
    openingPoint = placement = null;
    panel.style.removeProperty("--thread-hover-available-height");
    pinned = true; trail = []; trigger = button;
    button.removeAttribute?.("title");
    show(button, id, {thread});
  }
  function pin() {
    if (pinned || panel.hidden || !current) return;
    // Keep the pressed element in the DOM so its first click still reaches it.
    toggle.textContent = "Close";
    pinned = true; panel.dataset.pinned = "true"; panel.setAttribute("role", "dialog");
  }
  function refresh() {
    if (panel.hidden || !current) return;
    const fresh = getThread(current.thread_id) || current.thread;
    current.thread = fresh;
    const saved = cache.get(current.thread_id);
    if (pinned && anchor?.isConnected && (!saved || saved.expires <= Date.now())) { show(anchor, current.thread_id, {thread: fresh}); return; }
    render(fresh, saved?.data || null, {expired: saved && saved.expires <= Date.now()});
  }
  function target(event) {
    const button = event.target.closest?.(anchors);
    // Overview, scratchpad and new-conversation tabs have no saved thread.
    return button && surfaces.some(surface => surface.contains(button)) && getThread(threadId(button)) ? button : null;
  }
  function enter(event) {
    // List restores options focus during reconciliation, even after the menu has closed.
    if (event.pointerType === "touch" || event.target.closest?.(".tl-options")) return;
    if (Number.isFinite(event.clientX) && Number.isFinite(event.clientY)) pointer = {x: event.clientX, y: event.clientY};
    const button = target(event);
    if (!button) return;
    cancel(closeTimer);
    if (button === anchor && (!panel.hidden || openTimer != null)) return;
    if (pinned) return; // A pinned lens stays until it is closed or another one is opened.
    hide(); anchor = button; anchorSurface = surfaces.find(surface => surface.contains(button));
    trigger = event.type === "focusin" ? event.target : button.querySelector?.(".tl-open") || button;
    // Avoid native tooltips covering the richer preview.
    button.removeAttribute("title");
    for (const el of button.querySelectorAll("[title]")) el.removeAttribute("title");
    const pointerOpening = event.type !== "focusin" && Number.isFinite(event.clientX) && Number.isFinite(event.clientY) && button.dataset.threadTab === undefined;
    openTimer = schedule(() => {
      openTimer = null;
      if (restoreAnchor()) { openingPoint = pointerOpening ? {...pointer} : null; show(anchor, threadId(anchor)); }
    }, event.type === "focusin" ? 0 : 300);
  }
  function leave(event) {
    if (pinned) return;
    if (event.target && !anchor?.contains(event.target) && !panel.contains(event.target)) return;
    if (anchor?.contains(event.relatedTarget) || panel.contains(event.relatedTarget)) return;
    cancel(openTimer);
    openTimer = null;
    cancel(closeTimer);
    closeTimer = schedule(() => {
      if (!pointerInside && !anchor?.contains(document.activeElement) && !panel.contains(document.activeElement)) hide();
    }, 300);
  }
  for (const surface of surfaces) {
    surface.addEventListener("pointerover", enter);
    surface.addEventListener("pointerout", leave);
    surface.addEventListener("focusin", enter);
    surface.addEventListener("focusout", leave);
    surface.addEventListener("click", event => { if (event.target?.closest?.('[data-action="peek"]')) return; hide(); });
    surface.addEventListener("dragstart", hide);
  }
  document.addEventListener("pointermove", event => {
    if (event.pointerType !== "touch") pointer = {x: event.clientX, y: event.clientY};
  });
  panel.addEventListener("pointerenter", () => { pointerInside = true; cancel(closeTimer); });
  panel.addEventListener("pointerleave", () => { pointerInside = false; leave({relatedTarget: null}); });
  function actionTarget(target) {
    const control = target?.closest?.("button, a");
    return control?.dataset.agent ?? control ?? null;
  }
  panel.addEventListener("pointerdown", event => {
    pressedTarget = actionTarget(event?.target);
    if (event?.target !== toggle) pin();
  });
  panel.addEventListener("pointercancel", () => { pressedTarget = undefined; });
  // Touch can synthesize a click on a different action after reflow or refresh.
  panel.addEventListener("click", event => {
    const original = pressedTarget;
    pressedTarget = undefined;
    if (!event.detail || original === undefined) return;
    const selected = actionTarget(event.target);
    if (original === selected) return;
    event.preventDefault();
    event.stopPropagation();
    if (typeof original !== "string") return;
    const row = [...reading.querySelectorAll(".hover-agent")].find(el => el.dataset.agent === original);
    (row || reading).focus();
  }, true);
  panel.addEventListener("focusin", () => cancel(closeTimer));
  panel.addEventListener("focusout", leave);
  document.addEventListener("keydown", event => {
    if (event.key === "Escape") dismiss();
    if (panel.hidden || event.defaultPrevented || event.isComposing || event.ctrlKey || event.metaKey) return;
    if (event.key === "ArrowDown" && event.altKey && !event.shiftKey && event.target === trigger) {
      event.preventDefault();
      reading.focus({preventScroll: true});
    }
    if (event.key !== "Tab" || event.altKey || !trigger?.isConnected) return;
    if (event.shiftKey && event.target === reading) {
      event.preventDefault();
      trigger.focus({preventScroll: true});
    } else if (!event.shiftKey && panel.contains(event.target) && event.target === toggle.parentElement.lastElementChild) {
      // Let native Tab continue from the opener to its next workspace control.
      trigger.focus({preventScroll: true});
    }
  });
  window.addEventListener("resize", () => { if (pinned && !panel.hidden) position(); else hide(); });
  document.addEventListener("scroll", event => { if (panel.contains(event.target)) return; if (pinned && !panel.hidden) position(); else hide(); }, true);
  const observer = new window.MutationObserver(() => {
    if (!anchor || anchor.isConnected) return;
    if (restoreAnchor() && !panel.hidden) position();
  });
  for (const surface of surfaces) observer.observe(surface, {childList: true, subtree: true});
  return {hide, panel, open, pin, refresh, isPinned: () => pinned};
}

if (typeof module !== "undefined" && module.exports) module.exports = {createThreadHover};
// thread-groups.js declares a script-scoped const, which is not a globalThis property.
else globalThis.threadHover = createThreadHover({overview: document.getElementById("welcome"), tabs: document.getElementById("conversation-tabs"), document, window,
  grouping: typeof threadGrouping !== "undefined" ? threadGrouping : null,
  getThread: id => state.sessions.find(thread => thread.thread_id === id),
  loadPreview: id => api(threadPath(id) + "/preview"),
  relativeTime, select: id => action(() => select(id))});
