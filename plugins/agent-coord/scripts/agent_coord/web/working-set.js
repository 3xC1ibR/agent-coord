"use strict";

// Focus keeps unhandled work in Attention; Replies to read is also a shortcut
// to unread responses. Placement is never mutated here.
const WorkingSet = (() => {
  const grouping = typeof module !== "undefined" ? require("./thread-groups.js") : threadGrouping;
  const LEVELS = ["Attention", "Replies to read", "Idle"];
  const PHASES = ["new", "investigation", "planning", "orchestrating", "implementation", "validation", "deployment", "finished"];
  const GROUPINGS = ["group", "domain", "workspace"], ALL = "overview:all", CAP = 12;
  const GROUPING_LABELS = {group: "Group", domain: "Domain", workspace: "Workspace"};
  const DIMENSION_HEADINGS = {group: "Groups", domain: "Domains", workspace: "Workspaces"};
  const AGGREGATE_LABELS = {group: "All groups", domain: "All domains", workspace: "All workspaces"};
  const EMPTY_SCOPE_PHRASES = {
    group: ["across these groups.", "in this group."],
    domain: ["across these domains.", "in this domain."],
    workspace: ["across these workspaces.", "in this workspace."],
  };
  const parked = t => t.attention === "archived" || t.snoozed || t.attention === "later" && !grouping.awaitsUser(t);
  const running = t => t.attention !== "archived" && grouping.status(t).key === "running";
  const isUnread = t => Boolean(t && t.attention !== "archived" && (t.unread_result || t.unread));
  function closeOperation(t) {
    if (!t || t.attention === "archived") return null;
    return ["running", "needs input"].includes(t.status) && !t.native_subagent ? "stop-and-close" : "close";
  }
  function cleanPreviewText(text) {
    const markdown = typeof module !== "undefined" ? require("./markdown.js") : globalThis.messageMarkdown;
    if (typeof text !== "string" || !markdown?.inlineText || !/[`*]|(?:^|\s)_|\]\(|<https?:/.test(text)) return text;
    const cleaned = markdown.inlineText(text);
    return cleaned.trim() ? cleaned : text;
  }
  function needsReply(t) {
    return !parked(t) && !grouping.acknowledgedRequest(t) && (t.status === "needs input" || t.response_state === "input" ||
      !t.checkpoint_stale && t.checkpoint?.next_actor === "user" && !!t.checkpoint.next_action);
  }
  const handoff = t => t.response_classification?.status === "classified" ? t.response_classification.choice : null;
  function columnOf(t) {
    if (running(t)) return "working";
    if (grouping.awaitsUser(t) && (t.snooze_due || t.attention_items?.length)) return "attention";
    if (parked(t) || grouping.acknowledgedRequest(t)) return null;
    const choice = handoff(t), pending = t.unhandled_response ?? t.unread_result;
    if (t.status === "needs input" || t.response_state === "failed") return "blocked";
    if (needsReply(t)) return choice === "review" || t.attention_reason === "review" ? "attention" : "blocked";
    if (pending && (choice === "blocked" || t.attention_reason === "blocked")) return "blocked";
    if (pending && (choice === "review" || t.attention_reason === "review")) return "attention";
    if (t.unhandled_response === true) return "working";
    // Older snapshots may have only an unread marker.
    if (t.unhandled_response == null && t.unread_result === true) return choice === "update" ? "working" : "replies";
    if (grouping.awaitsUser(t)) return "attention";
    return null;
  }
  function levelOf(t) { const column = columnOf(t); return column === "replies" ? 1 : column ? 0 : 2; }
  function focusTier(t, levelIndex) {
    if (levelIndex === 2) return {tier: "idle", label: ""};
    if (!running(t) && (t.response_state === "failed" || t.turn_completion?.status === "failed")) return {tier: "failed", label: "Failed"};
    if (running(t)) return {tier: "working", label: grouping.status(t).label || "Working"};
    if (t.status === "stalled") return {tier: "urgent", label: "Stalled"};
    if (t.status === "needs input" || Boolean(t.open_ask && !t.open_ask.snoozed)) return {tier: "urgent", label: "Blocked"};
    const col = columnOf(t), r = grouping.reason(t);
    if (col === "blocked") return {tier: "urgent", label: r.label || "Blocked"};
    if (col === "attention") return {tier: "review", label: r.label || "Review requested"};
    return {tier: "update", label: t.unread_result ? "Unread update" : "Update"};
  }
  const workspaceOf = t => t.project_cwd || t.cwd || "unknown";
  const folder = path => path.split("/").filter(Boolean).pop() || path;
  const touchOf = t => Math.max(t.turn_completion?.completed_at || 0, t.turn_started_at || 0, t.created_at || 0);
  function groupFor(t, threads, dimension, workspace) {
    if (dimension === "domain") {
      const domain = (t.domain || t.scope_cluster || "").trim().replace(/\s+/g, " ").toLowerCase();
      return {key: "domain:" + domain, name: domain || "No domain"};
    }
    if (dimension === "workspace") return {key: "workspace:" + workspaceOf(t), name: workspaceOf(t)};
    let root = t;
    const seen = new Set([root.thread_id]);
    while (root.creation_mode === "orchestration" && threads.has(root.created_by_thread_id) && !seen.has(root.created_by_thread_id)) {
      root = threads.get(root.created_by_thread_id); seen.add(root.thread_id);
    }
    const owner = t.project_id || t.project_name ? t : root;
    if (owner.project_id || owner.project_name) return {
      key: "group:" + (owner.project_id || JSON.stringify([workspaceOf(owner), owner.project_name])), name: owner.project_name || "Unnamed group",
    };
    return {key: "ungrouped:" + workspaceOf(t), name: "Ungrouped" + (workspace === "all" ? " · " + folder(workspaceOf(t)) : "")};
  }
  function derive(threads, {dimension = "group", workspace = "all", order = []} = {}) {
    const byId = new Map(threads.map(t => [t.thread_id, t])), map = new Map();
    const all = {key: ALL, name: AGGREGATE_LABELS[dimension] || "All groups", aggregate: true, levels: LEVELS.map(() => [])};
    for (const t of threads) {
      const descriptor = groupFor(t, byId, dimension, workspace);
      if (!map.has(descriptor.key)) map.set(descriptor.key, {...descriptor, levels: LEVELS.map(() => [])});
      const level = levelOf(t);
      map.get(descriptor.key).levels[level].push(t); all.levels[level].push(t);
      if (level === 0 && t.unhandled_response === true && t.unread_result === true && !running(t) && !parked(t)) {
        map.get(descriptor.key).levels[1].push(t); all.levels[1].push(t);
      }
    }
    const idleOrder = (a, b) => (b.attention_since || touchOf(b)) - (a.attention_since || touchOf(a)) || a.thread_id.localeCompare(b.thread_id);
    for (const g of [all, ...map.values()]) {
      g.touch = 0;
      g.levels.forEach((list, idx) => {
        list.sort(idx === 2 ? idleOrder : grouping.attentionOrder);
        for (const t of list) g.touch = Math.max(g.touch, touchOf(t));
      });
    }
    const previous = new Set(order), newcomers = [...map.values()].filter(g => !previous.has(g.key))
      .sort((a, b) => b.touch - a.touch || a.name.localeCompare(b.name));
    return [all, ...order.filter(key => map.has(key)).map(key => map.get(key)), ...newcomers];
  }
  function create({document, window, storage, renderCard, onOpen, onRead, onDismiss, onGroupChange, isActive = () => true}) {
    const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
    let host, viewport, vtrack, minimap, tracks = [], panes = [], groups = [], source = [], byId = new Map();
    let workspace = "all", context = "", positionKey = "", dimension = "group", level = 0, pageKey = ALL, pageIdx = 0, order = [], signature = "";
    let emptyState = null, placement = "active", emptyHost = null;
    let selectedGroup;
    const positions = new Map(), scroll = new Map(), expanded = new Set(), inerted = new Set();
    let wheelTimer, touch, observer, visibilityObserver, horizontal = 0, vertical = 0, cooldown = -Infinity, lastNative = -Infinity;
    let pressedPointer = null, restoringFocus = false, clearKeyTimer = null, chooserOpen = false;
    let lastCompact = null, renderedCompact = null, lastNavFocus = null;
    let keyState = {active: false, key: null, sig: null, control: null, blocked: false};
    const active = () => host && !host.hidden && host.isConnected && isActive();
    const isCompact = () => {
      const w = typeof window.innerWidth === "number" ? window.innerWidth : (host?.clientWidth || 1100);
      const h = typeof window.innerHeight === "number" ? window.innerHeight : (host?.clientHeight || 700);
      return w <= 720 || h <= 460;
    };
    const isModalOpen = () => Boolean(chooserOpen && active() && isCompact());
    const button = (text, cls, fn, label) => {
      const b = el("button", cls, text); b.type = "button"; b.onclick = fn;
      if (label) b.setAttribute("aria-label", label); return b;
    };
    const needPhrase = n => n + (n === 1 ? " needs you" : " need you");
    const countPhrase = n => n ? n + (n === 1 ? " conversation" : " conversations") : "Empty";
    function groupStats(g) {
      const attn = g?.levels?.[0] || [], replies = g?.levels?.[1] || [], idle = g?.levels?.[2] || [];
      const action = attn.filter(t => ["blocked", "attention"].includes(columnOf(t))).length;
      const attnUnread = attn.filter(isUnread).length;
      const repliesAction = replies.filter(t => ["blocked", "attention"].includes(columnOf(t))).length;
      const repliesUnread = replies.filter(isUnread).length;
      const idleUnread = idle.filter(isUnread).length;
      const unreadIds = new Set(), allIds = new Set();
      for (const list of [attn, replies, idle]) {
        for (const t of list) {
          allIds.add(t.thread_id);
          if (isUnread(t)) unreadIds.add(t.thread_id);
        }
      }
      return {
        attn: attn.length, replies: replies.length, idle: idle.length,
        action, attnUnread, repliesAction, repliesUnread, idleUnread,
        unreadTotal: unreadIds.size, total: allIds.size,
      };
    }
    function resetKeyState() {
      if (clearKeyTimer) { window.clearTimeout?.(clearKeyTimer); clearKeyTimer = null; }
      keyState = {active: false, key: null, sig: null, control: null, blocked: false};
    }
    function controlSignature(target) {
      const control = target?.closest?.("button, select, a[href], summary");
      if (!control || !host?.contains?.(control)) return null;
      if (control.dataset?.thread) return "thread:" + control.dataset.thread + ":" + (control.dataset.action || "open");
      if (control.classList?.contains("ws-cell")) return "cell:" + control.dataset.group + ":" + control.dataset.level;
      if (control.classList?.contains("ws-level")) return "level:" + control.dataset.level;
      if (control.classList?.contains("ws-group-toggle")) return "group-toggle";
      if (control.classList?.contains("ws-chooser-close")) return "chooser-close";
      if (control.classList?.contains("ws-more")) return "more:" + (control.closest?.("[data-section]")?.dataset?.section || "");
      if (control.closest?.(".ws-empty-links")) return "empty:" + control.dataset.targetLevel;
      if (control.tagName === "SELECT" || control.tagName === "select") return "grouping";
      const card = control.closest?.("[data-card-thread]");
      if (card) return "card:" + card.dataset.cardThread + ":" + (control.className || control.tagName);
      return "control:" + (control.className || control.tagName);
    }
    function isControlReachable(control) {
      if (!control || !control.isConnected || !host?.contains?.(control)) return false;
      if (typeof control.getBoundingClientRect !== "function" || typeof document.elementFromPoint !== "function") return true;
      const b = control.getBoundingClientRect();
      if (!b || b.width <= 0 || b.height <= 0) return false;
      const cx = b.left + b.width / 2, cy = b.top + b.height / 2;
      if (typeof window.innerWidth === "number" && (cx < 0 || cx > window.innerWidth)) return false;
      if (typeof window.innerHeight === "number" && (cy < 0 || cy > window.innerHeight)) return false;
      const hit = document.elementFromPoint(cx, cy);
      return Boolean(hit && control.contains(hit));
    }
    function revealControl(control) {
      if (!control || !control.isConnected) return;
      const cell = control.closest?.(".ws-cell");
      const matrix = cell && minimap?.querySelector?.(".ws-matrix");
      if (cell && matrix && typeof cell.getBoundingClientRect === "function" && typeof matrix.getBoundingClientRect === "function") {
        const cb = cell.getBoundingClientRect(), mb = matrix.getBoundingClientRect();
        if (cb.right > mb.right) matrix.scrollLeft += Math.ceil(cb.right - mb.right + 4);
        else if (cb.left < mb.left) matrix.scrollLeft -= Math.ceil(mb.left - cb.left + 4);
        const headH = matrix.querySelector?.(".ws-matrix-head")?.getBoundingClientRect?.().height || 0;
        if (cb.bottom > mb.bottom) matrix.scrollTop += Math.ceil(cb.bottom - mb.bottom + 4);
        else if (cb.top < mb.top + headH) matrix.scrollTop -= Math.ceil(mb.top + headH - cb.top + 4);
      }
      if (typeof control.scrollIntoView === "function") {
        try { control.scrollIntoView({block: "center", inline: "nearest", behavior: "instant"}); }
        catch { control.scrollIntoView({block: "center", inline: "nearest"}); }
      }
      if (!isControlReachable(control) && typeof control.getBoundingClientRect === "function") {
        const outer = host?.closest?.("#welcome, .welcome");
        const page = control.closest?.(".ws-page");
        const wb = outer?.getBoundingClientRect?.();
        const visTop = Math.max(0, wb ? wb.top : 0);
        const visBottom = Math.min(typeof window.innerHeight === "number" ? window.innerHeight : Infinity, wb ? wb.bottom : Infinity);
        if (visBottom > visTop) {
          const targetMid = (visTop + visBottom) / 2;
          const b = control.getBoundingClientRect();
          const delta = (b.top + b.height / 2) - targetMid;
          if (page && page.scrollHeight > page.clientHeight + 1) page.scrollTop += delta;
          if (!isControlReachable(control) && outer && outer.scrollHeight > outer.clientHeight + 1) {
            const b2 = control.getBoundingClientRect();
            outer.scrollTop += (b2.top + b2.height / 2) - targetMid;
          }
        }
      }
      rememberScroll();
      if (document.activeElement !== control) {
        restoringFocus = true;
        try { control.focus?.({preventScroll: true}); } finally { restoringFocus = false; }
      }
    }
    function captureFocus(focused) {
      if (!focused || !host?.contains?.(focused)) return null;
      if (focused.dataset?.thread) return {kind: "thread", thread: focused.dataset.thread, action: focused.dataset.action || ""};
      if (focused.classList?.contains("ws-cell")) return {kind: "cell", group: focused.dataset.group, level: focused.dataset.level};
      if (focused.classList?.contains("ws-level")) return {kind: "level", level: focused.dataset.level};
      if (focused.classList?.contains("ws-group-toggle")) return {kind: "toggle"};
      if (focused.classList?.contains("ws-chooser-close")) return {kind: "chooser-close"};
      if (focused.tagName === "SELECT" || focused.tagName === "select") return {kind: "grouping"};
      if (focused.classList?.contains("ws-more")) return {kind: "more", section: focused.closest?.("[data-section]")?.dataset?.section || ""};
      if (focused.closest?.(".ws-empty-links")) return {kind: "empty", targetLevel: focused.dataset.targetLevel};
      if (focused.closest?.(".ws-minimap")) return {kind: "map"};
      return null;
    }
    function restoreFocus(saved) {
      if (!saved) return;
      const page = tracks[level]?.children[pageIdx === 0 ? 0 : 1];
      const compact = isCompact();
      let target = null;
      if (saved.kind === "thread") {
        target = [...(page?.querySelectorAll("[data-thread]") || [])].find(e => e.dataset.thread === saved.thread && (e.dataset.action || "") === saved.action) ||
          page?.querySelector(".ws-page-title");
      } else if (saved.kind === "cell") {
        if (compact && !chooserOpen) target = minimap?.querySelector(".ws-group-toggle");
        else target = [...(minimap?.querySelectorAll(".ws-cell") || [])].find(e => e.dataset.group === saved.group && e.dataset.level === saved.level) ||
          minimap?.querySelector('.ws-cell[aria-current="true"]') || minimap?.querySelector(".ws-chooser-close");
      } else if (saved.kind === "level") {
        target = [...(minimap?.querySelectorAll(".ws-level") || [])].find(e => e.dataset.level === saved.level) ||
          minimap?.querySelector('.ws-level[aria-pressed="true"]');
      } else if (saved.kind === "toggle") {
        target = compact ? minimap?.querySelector(".ws-group-toggle") : minimap?.querySelector('.ws-cell[aria-current="true"]');
      } else if (saved.kind === "chooser-close") {
        target = compact && chooserOpen ? minimap?.querySelector(".ws-chooser-close") : minimap?.querySelector('.ws-cell[aria-current="true"]');
      } else if (saved.kind === "grouping") {
        target = compact && !chooserOpen ? minimap?.querySelector(".ws-group-toggle") : minimap?.querySelector("select");
      } else if (saved.kind === "more") {
        target = [...(page?.querySelectorAll(".ws-more") || [])].find(e => (e.closest?.("[data-section]")?.dataset?.section || "") === saved.section) ||
          page?.querySelector(".ws-page-title");
      } else if (saved.kind === "empty") {
        target = [...(page?.querySelectorAll(".ws-empty-links button") || [])].find(e => e.dataset.targetLevel === saved.targetLevel) ||
          page?.querySelector(".ws-page-title");
      } else if (saved.kind === "map") {
        target = minimap?.querySelector('.ws-level[aria-pressed="true"]');
      }
      restoringFocus = true;
      try { target?.focus?.({preventScroll: true}); } finally { restoringFocus = false; }
    }
    function save() {
      const value = {dimension, level, pageKey}; positions.set(positionKey, value);
      try { storage?.setItem(positionKey, JSON.stringify(value)); } catch { /* Navigation also works without storage. */ }
    }
    function restore(key, placement) {
      if (positionKey === key) return;
      positionKey = key;
      let value = positions.get(key);
      try {
        value ||= JSON.parse(storage?.getItem(key) || "null");
        if (!value) {
          const previous = JSON.parse(storage?.getItem(key.replace(":v3:", ":v2:")) || "null");
          if (previous) value = {...previous, level: previous.level === 1 ? 2 : 0};
          else value = JSON.parse(storage?.getItem(key.replace(":v3:", ":v1:")) || "null");
        }
      } catch { /* Optional preference. */ }
      dimension = GROUPINGS.includes(value?.dimension) ? value.dimension : "group";
      level = Number.isInteger(value?.level) && value.level >= 0 && value.level < LEVELS.length ? value.level : ["later", "archived"].includes(placement) ? 2 : 0;
      pageKey = typeof value?.pageKey === "string" ? value.pageKey : ALL;
      order = []; scroll.clear(); expanded.clear();
    }
    function rememberScroll() {
      for (const track of tracks) for (const page of track.children) scroll.set(page.dataset.level + ":" + page.dataset.key, page.scrollTop);
    }
    function sanitizeCard(card, t, g, title, levelIndex) {
      const summary = card.querySelector?.(".work-summary");
      if (summary) {
        const cleaned = cleanPreviewText(summary.textContent);
        if (cleaned !== summary.textContent) summary.textContent = cleaned;
        if (summary.title) summary.title = cleanPreviewText(summary.title);
      }
      const nextAction = card.querySelector?.(".next-action");
      if (nextAction) {
        if (nextAction.title) nextAction.title = cleanPreviewText(nextAction.title);
        const copy = nextAction.querySelector?.(".next-copy");
        if (copy?.childNodes) {
          for (const node of copy.childNodes) {
            if (node.nodeType === 3 && typeof node.textContent === "string") {
              const cleaned = cleanPreviewText(node.textContent);
              if (cleaned !== node.textContent) node.textContent = cleaned;
            }
          }
        }
      }
      const tierInfo = focusTier(t, levelIndex);
      const unread = isUnread(t);
      const titleRow = card.querySelector?.(".session-title");
      if (unread && titleRow) {
        const unreadMark = el("span", "ws-unread-mark");
        unreadMark.setAttribute("role", "img");
        unreadMark.setAttribute("aria-label", "Unread");
        unreadMark.title = "Unread";
        const stateNode = titleRow.querySelector?.(".card-state, .sr-only");
        if (stateNode && titleRow.insertBefore) titleRow.insertBefore(unreadMark, stateNode);
        else titleRow.append(unreadMark);
      }
      const stateBadge = card.querySelector?.(".card-state");
      const meta = card.querySelector?.(".card-meta");
      if (levelIndex === 2) {
        if (stateBadge && title && stateBadge.textContent?.trim() === title) {
          stateBadge.classList?.add("ws-state-redundant");
          stateBadge.setAttribute?.("aria-hidden", "true");
          stateBadge.hidden = true;
        }
      } else if (tierInfo.tier === "update") {
        const stage = grouping.phaseLabel(t);
        if (stateBadge) {
          stateBadge.textContent = tierInfo.label;
          stateBadge.className = "card-state ws-state-update";
        }
        if (meta && stage && stage !== "New") {
          const phaseMeta = el("span", "ws-meta-phase", stage);
          const time = meta.querySelector?.(".card-time");
          if (time && meta.insertBefore) meta.insertBefore(phaseMeta, time);
          else meta.append(phaseMeta);
        }
      } else if (tierInfo.tier === "working") {
        const hiddenState = !stateBadge && card.querySelector?.(".session-title")?.querySelector?.(".sr-only");
        if (hiddenState) {
          hiddenState.className = "card-state ws-state-working";
          hiddenState.textContent = tierInfo.label;
        } else if (stateBadge) {
          stateBadge.classList?.add("ws-state-working");
        }
      } else if (stateBadge) {
        stateBadge.classList?.add("ws-state-" + tierInfo.tier);
      }
      if (g.aggregate && meta) {
        const origin = groupFor(t, byId, dimension, workspace);
        if (origin?.name) {
          const originNode = el("span", "ws-card-group", origin.name);
          const time = meta.querySelector?.(".card-time");
          if (time && meta.insertBefore) meta.insertBefore(originNode, time);
          else meta.append(originNode);
        }
      }
      if (levelIndex !== 2 && t.attention !== "archived" && (tierInfo.tier === "urgent" || tierInfo.tier === "review")) {
        const copyHost = card.querySelector?.(".attention-copy") || card.querySelector?.(".session");
        if (copyHost && !copyHost.querySelector?.(".ws-open-cue")) {
          const openCue = el("span", "ws-open-cue", "Open conversation");
          const arrow = el("span", "ws-open-cue-arrow", " →");
          arrow.setAttribute("aria-hidden", "true");
          openCue.append(arrow);
          const nextCopy = copyHost.querySelector?.(".next-copy");
          const nextNode = copyHost.querySelector?.(".next-action");
          const metaNode = copyHost.querySelector?.(".card-meta");
          if (nextCopy) nextCopy.append(el("span", "ws-open-sep", " "), openCue);
          else if (nextNode) nextNode.append(el("span", "ws-open-sep", " "), openCue);
          else if (metaNode && copyHost.insertBefore) copyHost.insertBefore(openCue, metaNode);
          else copyHost.append(openCue);
        }
      }
      return tierInfo;
    }
    function section(page, g, items, title, key, empty = "", levelIndex = 0) {
      if (!items.length && !empty) return;
      const section = el("section", "ws-section"); section.dataset.section = key;
      if (title) {
        const heading = el("header", "ws-section-title");
        heading.append(el("h4", "", title));
        const count = el("span", "ws-section-count tabular-nums", String(items.length));
        count.setAttribute("aria-hidden", "true");
        heading.append(count);
        section.append(heading);
      }
      const cards = el("div", "thread-cards"), expansionKey = g.key + ":" + key;
      for (const t of items.slice(0, expanded.has(expansionKey) ? Infinity : CAP)) {
        const wrap = el("div", "ws-card"), card = renderCard(t, needsReply(t));
        wrap.dataset.cardThread = t.thread_id;
        if (t.attention === "later") wrap.classList.add("ws-parked");
        const tierInfo = sanitizeCard(card, t, g, title, levelIndex);
        const unread = isUnread(t);
        wrap.dataset.wsTier = tierInfo.tier;
        wrap.dataset.wsLevel = String(levelIndex);
        wrap.dataset.wsUnread = String(unread);
        wrap.append(card);
        if (t.pinned) {
          const existingPin = [...(card.querySelectorAll?.(".placement-label") || [])].find(n => n.textContent?.trim() === "Pinned");
          if (existingPin) {
            existingPin.classList?.add("ws-pin");
          } else {
            const pin = el("span", "ws-pin", "Pinned");
            const meta = card.querySelector?.(".card-meta");
            if (meta) {
              const time = meta.querySelector?.(".card-time");
              if (time && meta.insertBefore) meta.insertBefore(pin, time);
              else meta.append(pin);
            } else {
              wrap.append(pin);
            }
          }
        }
        const livePrompt = t.status === "needs input" || Boolean(t.open_ask && !t.open_ask.snoozed);
        const stickyReason = ["blocked", "review"].includes(grouping.reason(t).key) || t.response_state === "failed";
        const canDismiss = Boolean(onDismiss && (t.can_handle_response ?? (t.unhandled_response || t.response_state === "failed")) &&
          !running(t) && t.attention !== "archived" && !livePrompt);
        const canRead = Boolean(onRead && t.unread_result && !running(t) && t.attention !== "archived" && !livePrompt);
        const showDismiss = canDismiss && (stickyReason || !canRead);
        const showRead = canRead && !showDismiss;
        let actions = card.querySelector?.(".card-actions");
        if (showDismiss || showRead) {
          actions ||= el("div", "card-actions");
          const end = actions.querySelector?.(".card-end-actions") || el("div", "card-end-actions");
          if (showDismiss) {
            const dismiss = button("Dismiss", "quiet ws-dismiss", event => { event?.stopPropagation?.(); onDismiss(t); }, "Dismiss response · " + t.title);
            dismiss.dataset.thread = t.thread_id; dismiss.dataset.action = "dismiss";
            end.append(dismiss);
          }
          if (showRead) {
            const read = button("Mark read", "quiet ws-read", event => { event?.stopPropagation?.(); onRead(t); }, "Mark response read · " + t.title);
            read.dataset.thread = t.thread_id; read.dataset.action = "read";
            end.append(read);
          }
          if (!actions.contains?.(end)) actions.append(end);
          if (!card.contains?.(actions)) card.append(actions);
        }
        // Keep Peek at the trailing edge of every eligible touch/phone card, after Dismiss or Mark read.
        const peekBtn = actions?.querySelector?.(".card-peek");
        if (peekBtn) {
          const end = actions.querySelector?.(".card-end-actions") || el("div", "card-end-actions");
          peekBtn.remove?.();
          end.append(peekBtn);
          if (!actions.contains?.(end)) actions.append(end);
        }
        // Pair metadata and actions in one responsive footer row on Attention/Replies cards so phone
        // cards fit on one line when space permits and desktop timestamps align across all cards.
        if (levelIndex !== 2 && card.classList?.contains("thread-card")) {
          const meta = card.querySelector?.(".card-meta");
          if (meta || actions) {
            const foot = el("div", "ws-card-foot");
            foot.onclick = event => {
              if (!event?.target?.closest?.("button, a, select, input")) card.querySelector?.(".session")?.click?.();
            };
            if (meta) { meta.remove?.(); foot.append(meta); }
            if (actions) { actions.remove?.(); foot.append(actions); }
            card.append(foot);
          }
        }
        cards.append(wrap);
      }
      section.append(cards);
      if (!items.length) section.append(el("p", "ws-empty", empty));
      if (items.length > CAP) section.append(button(expanded.has(expansionKey) ? "Show recent" : "Show all", "quiet ws-more", () => {
        expanded.has(expansionKey) ? expanded.delete(expansionKey) : expanded.add(expansionKey); paint();
      }));
      page.append(section);
    }
    function makePage(g, i, n) {
      const page = el("section", "ws-page"); page.dataset.key = g.key; page.dataset.level = String(n); page.dataset.index = String(i);
      const title = el("h2", "ws-page-title sr-only", g.name); title.tabIndex = -1; // Group index and header scope show the visible name.
      const stats = groupStats(g);
      const heading = el("div", "ws-level-title");
      heading.append(el("h3", "", LEVELS[n]));
      const scope = el("span", "ws-level-scope", g.name);
      scope.setAttribute("aria-hidden", "true");
      const summary = el("div", "ws-level-summary");
      const total = el("span", "ws-level-total tabular-nums", countPhrase(g.levels[n].length));
      summary.append(total);
      if (n === 0) {
        if (stats.action) summary.append(el("span", "ws-need-text", needPhrase(stats.action)));
        if (stats.attnUnread) summary.append(el("span", "ws-unread-text", stats.attnUnread + " unread"));
      } else if (n === 1) {
        if (stats.repliesAction) summary.append(el("span", "ws-need-text", needPhrase(stats.repliesAction)));
      } else if (stats.idleUnread) {
        summary.append(el("span", "ws-unread-text", stats.idleUnread + " unread"));
      }
      heading.append(scope, summary);
      const items = g.levels[n];
      page.append(title, heading);
      if (!items.length) {
        const [aggPhrase, singlePhrase] = EMPTY_SCOPE_PHRASES[dimension] || EMPTY_SCOPE_PHRASES.group;
        page.append(el("p", "ws-empty", ["Nothing needs attention", "No replies to read", "No idle threads"][n] + " " + (g.aggregate ? aggPhrase : singlePhrase)));
        const links = el("div", "ws-empty-links");
        let primaryUsed = false;
        g.levels.forEach((list, other) => {
          if (other === n || !list.length) return;
          let labelText = LEVELS[other];
          let isPrimary = false;
          if (other === 0 && stats.action > 0) {
            labelText = "Review " + stats.action + (stats.action === 1 ? " request" : " requests") + " in Attention";
            isPrimary = !primaryUsed;
          } else if (n === 1 && !primaryUsed) {
            labelText = "Open " + LEVELS[other] + " (" + list.length + ")";
            isPrimary = true;
          } else if (n === 1) {
            labelText = LEVELS[other] + " (" + list.length + ")";
          }
          if (isPrimary) primaryUsed = true;
          const link = button(labelText, isPrimary ? "quiet ws-empty-primary" : "quiet", () => go(i, other));
          link.dataset.targetLevel = String(other);
          links.append(link);
        });
        page.append(links);
      }
      if (n === 0) {
        section(page, g, items, "", "attention", "", n);
      } else if (n === 1) {
        section(page, g, items, "", "replies", "", n);
      } else {
        const board = el("div", "ws-phase-board"); board.setAttribute("aria-label", "Idle threads by phase");
        for (const phase of PHASES) {
          const list = items.filter(t => grouping.phase(t) === phase);
          if (list.length) section(board, g, list, grouping.phaseLabel(list[0]), "phase-" + phase, "", n);
        }
        page.append(board);
      }
      page.addEventListener("click", event => { if (i !== pageIdx) { event.preventDefault(); event.stopPropagation(); go(i, level); } }, true);
      return page;
    }
    function syncMatrixToCurrent() {
      const matrix = minimap?.querySelector?.(".ws-matrix");
      const matrixHead = matrix?.querySelector?.(".ws-matrix-head");
      const currentRow = matrix?.querySelector?.('.ws-group-row[data-current-group="true"]');
      if (!matrix || !currentRow) return;
      if (typeof currentRow.offsetLeft === "number" && typeof matrix.clientWidth === "number" && matrix.scrollWidth > matrix.clientWidth) {
        const left = currentRow.offsetLeft, right = left + currentRow.offsetWidth;
        if (left < matrix.scrollLeft) matrix.scrollLeft = left;
        else if (right > matrix.scrollLeft + matrix.clientWidth) matrix.scrollLeft = right - matrix.clientWidth;
      }
      if (typeof currentRow.offsetTop === "number" && typeof matrix.clientHeight === "number" && matrix.scrollHeight > matrix.clientHeight) {
        const headH = matrixHead?.offsetHeight || 0;
        const top = currentRow.offsetTop - headH, bottom = currentRow.offsetTop + currentRow.offsetHeight;
        if (top < matrix.scrollTop) matrix.scrollTop = Math.max(0, top);
        else if (bottom > matrix.scrollTop + matrix.clientHeight) matrix.scrollTop = bottom - matrix.clientHeight;
      }
    }
    function syncInert(open, chooser, backdrop) {
      const next = new Set();
      if (open && chooser) {
        for (let cur = chooser; cur && cur !== document.body; cur = cur.parentNode || cur.parent) {
          const parent = cur.parentNode || cur.parent;
          if (!parent?.children) break;
          for (const sib of parent.children) {
            if (!sib || typeof sib !== "object" || sib === cur || sib === backdrop) continue;
            if (!sib.inert || inerted.has(sib)) next.add(sib);
          }
        }
      }
      for (const node of [...inerted]) {
        if (!next.has(node)) {
          node.inert = false;
          inerted.delete(node);
        }
      }
      for (const node of next) {
        if (!inerted.has(node)) {
          node.inert = true;
          inerted.add(node);
        }
      }
    }
    function focusChooserEntry(chooser) {
      const target = chooser?.querySelector?.('.ws-cell[aria-current="true"]') ||
        chooser?.querySelector?.(".ws-chooser-close") ||
        chooser?.querySelector?.("button, select");
      if (!target) return;
      restoringFocus = true;
      try { target.focus?.({preventScroll: true}); } finally { restoringFocus = false; }
      if (!isControlReachable(target)) revealControl(target);
    }
    function focusToggle() {
      const toggleBtn = minimap?.querySelector?.(".ws-group-toggle");
      if (!toggleBtn) return;
      restoringFocus = true;
      try { toggleBtn.focus?.({preventScroll: true}); } finally { restoringFocus = false; }
      if (!isControlReachable(toggleBtn)) revealControl(toggleBtn);
    }
    function syncChooserState() {
      if (!host || !minimap) {
        syncInert(false);
        return;
      }
      if (!active()) {
        chooserOpen = false;
        host.classList.toggle("ws-chooser-open", false);
        const chooser = minimap.querySelector?.(".ws-chooser");
        const backdrop = minimap.querySelector?.(".ws-chooser-backdrop");
        const toggleBtn = minimap.querySelector?.(".ws-group-toggle");
        syncInert(false);
        if (backdrop) backdrop.hidden = true;
        if (toggleBtn) toggleBtn.setAttribute("aria-expanded", "false");
        if (chooser) {
          chooser.removeAttribute?.("role");
          chooser.removeAttribute?.("aria-modal");
          chooser.removeAttribute?.("aria-label");
        }
        return;
      }
      const compact = isCompact();
      const prevCompact = lastCompact;
      lastCompact = compact;
      const wasOpen = chooserOpen;
      if (!compact && chooserOpen) chooserOpen = false;
      if (renderedCompact !== null && renderedCompact !== compact && groups.length) {
        const activeEl = document.activeElement;
        const droppedToBody = !activeEl || activeEl === document.body;
        const savedFocus = captureFocus(host.contains(activeEl) ? activeEl : null) ||
          (wasOpen && !compact && droppedToBody ? {kind: "toggle"} :
           droppedToBody && lastNavFocus === "level" ? {kind: "level", level: String(level)} :
           droppedToBody && (lastNavFocus === "toggle" || lastNavFocus === "chooser-close") ? {kind: "toggle"} :
           droppedToBody && (lastNavFocus === "cell" || lastNavFocus === "grouping") ? {kind: "cell", group: groups[pageIdx]?.key, level: String(level)} : null);
        drawMinimap(true);
        if (savedFocus) restoreFocus(savedFocus);
        return;
      }
      const modalOpen = compact && chooserOpen;
      host.classList.toggle("ws-chooser-open", modalOpen);
      const toggleBtn = minimap.querySelector?.(".ws-group-toggle");
      const closeBtn = minimap.querySelector?.(".ws-chooser-close");
      const chooser = minimap.querySelector?.(".ws-chooser");
      const backdrop = minimap.querySelector?.(".ws-chooser-backdrop");
      const labels = minimap.querySelector?.(".ws-labels");
      syncInert(modalOpen, chooser, backdrop);
      if (toggleBtn) {
        toggleBtn.setAttribute("aria-expanded", String(modalOpen));
        toggleBtn.inert = modalOpen || !compact;
      }
      if (labels) labels.inert = modalOpen;
      if (viewport) viewport.inert = modalOpen;
      if (backdrop) backdrop.hidden = !modalOpen;
      if (chooser) {
        chooser.inert = compact && !modalOpen;
        chooser.setAttribute("aria-hidden", String(compact && !modalOpen));
        if (modalOpen) {
          chooser.setAttribute("role", "dialog");
          chooser.setAttribute("aria-modal", "true");
          chooser.setAttribute("aria-label", (DIMENSION_HEADINGS[dimension] || "Groups") + " and states");
        } else {
          chooser.removeAttribute?.("role");
          chooser.removeAttribute?.("aria-modal");
          chooser.removeAttribute?.("aria-label");
        }
      }
      const activeEl = document.activeElement;
      const droppedToBody = !activeEl || activeEl === document.body;
      if (compact && !modalOpen && (chooser?.contains?.(activeEl) || (prevCompact === false && droppedToBody && ["cell", "grouping", "chooser-close"].includes(lastNavFocus)))) {
        focusToggle();
      } else if (!compact && (wasOpen && (activeEl === closeBtn || droppedToBody) || activeEl === toggleBtn || activeEl === closeBtn || (prevCompact === true && droppedToBody && ["toggle", "chooser-close"].includes(lastNavFocus)))) {
        const fallback = minimap.querySelector?.('.ws-cell[aria-current="true"]') || minimap.querySelector?.('.ws-level[aria-pressed="true"]');
        restoringFocus = true;
        try { fallback?.focus?.({preventScroll: true}); } finally { restoringFocus = false; }
      }
    }
    function openChooser() {
      if (!active() || !isCompact() || chooserOpen) return;
      chooserOpen = true;
      syncChooserState();
      syncMatrixToCurrent();
      focusChooserEntry(minimap.querySelector?.(".ws-chooser"));
    }
    function closeChooser(restoreTrigger = true) {
      if (!chooserOpen) return;
      chooserOpen = false;
      syncChooserState();
      if (restoreTrigger && active()) focusToggle();
    }
    function chooseFromMap(i, n) {
      const wasOpen = chooserOpen;
      if (wasOpen) chooserOpen = false;
      const changed = i !== pageIdx || n !== level;
      if (changed) go(i, n);
      else syncChooserState();
      if (wasOpen && active()) focusToggle();
    }
    function drawMinimap(syncScroll = false) {
      const existingMatrix = minimap.querySelector(".ws-matrix");
      const previousScrollLeft = existingMatrix?.scrollLeft || 0;
      const previousScrollTop = existingMatrix?.scrollTop || 0;
      const compact = isCompact();
      renderedCompact = compact;
      minimap.replaceChildren();
      const body = el("div", "ws-map-body");
      const currentGroup = groups[pageIdx];
      const currentStats = groupStats(currentGroup);
      function makeLevelButton(label, n, isHeader = false) {
        const count = [currentStats.attn, currentStats.replies, currentStats.idle][n];
        const b = button("", isHeader ? "ws-level ws-matrix-col-state" : "ws-level", () => go(pageIdx, n));
        b.dataset.level = String(n);
        b.setAttribute("aria-pressed", String(n === level));
        const head = el("span", "ws-level-head");
        const nameEl = el("span", "ws-level-name");
        if (n === 1) {
          nameEl.append(el("span", "ws-level-main", "Replies "), el("span", "ws-level-sub", "to read"));
        } else {
          nameEl.textContent = label;
        }
        const badge = el("span", "ws-level-count tabular-nums", String(count));
        badge.setAttribute("aria-hidden", "true");
        head.append(nameEl, badge);
        b.append(head);
        const labelParts = [label, countPhrase(count)];
        if (n === 0) {
          if (currentStats.action) labelParts.push(needPhrase(currentStats.action));
          if (currentStats.attnUnread) labelParts.push(currentStats.attnUnread + " unread");
        } else if (n === 1) {
          if (currentStats.repliesAction) labelParts.push(needPhrase(currentStats.repliesAction));
        } else if (currentStats.idleUnread) {
          labelParts.push(currentStats.idleUnread + " unread");
        }
        b.setAttribute("aria-label", labelParts.join(" · "));
        return b;
      }

      let labels = null;
      if (compact) {
        labels = el("div", "ws-labels");
        LEVELS.forEach((label, n) => { labels.append(makeLevelButton(label, n, false)); });
      }

      const toggleBtn = button("", "ws-group-toggle", () => (chooserOpen ? closeChooser(true) : openChooser()));
      toggleBtn.setAttribute("aria-haspopup", "dialog");
      toggleBtn.setAttribute("aria-controls", "ws-group-chooser");
      toggleBtn.setAttribute("aria-expanded", String(compact && chooserOpen));
      const aggFallback = AGGREGATE_LABELS[dimension] || "All groups";
      const toggleName = el("span", "ws-group-toggle-name", currentGroup?.name || aggFallback);
      const toggleSummary = el("span", "ws-group-toggle-summary");
      const summaryParts = [];
      if (level === 0) {
        if (currentStats.action) {
          toggleSummary.append(el("span", "ws-need-text", needPhrase(currentStats.action)));
          summaryParts.push(needPhrase(currentStats.action));
        }
        if (currentStats.attnUnread) {
          toggleSummary.append(el("span", "ws-unread-text", currentStats.attnUnread + " unread"));
          summaryParts.push(currentStats.attnUnread + " unread");
        }
        if (!currentStats.action && !currentStats.attnUnread) {
          const neutral = countPhrase(currentStats.attn);
          toggleSummary.append(el("span", "ws-neutral-text", neutral));
          summaryParts.push(neutral);
        }
      } else if (level === 1) {
        if (!currentStats.replies) {
          toggleSummary.append(el("span", "ws-neutral-text", "0 replies"));
          summaryParts.push("0 replies");
        } else {
          if (currentStats.repliesAction) {
            toggleSummary.append(el("span", "ws-need-text", needPhrase(currentStats.repliesAction)));
            summaryParts.push(needPhrase(currentStats.repliesAction));
          }
          if (currentStats.repliesUnread) {
            toggleSummary.append(el("span", "ws-unread-text", currentStats.repliesUnread + " unread"));
            summaryParts.push(currentStats.repliesUnread + " unread");
          } else {
            const neutral = countPhrase(currentStats.replies);
            toggleSummary.append(el("span", "ws-neutral-text", neutral));
            summaryParts.push(neutral);
          }
        }
      } else if (!currentStats.idle) {
        toggleSummary.append(el("span", "ws-neutral-text", "0 idle"));
        summaryParts.push("0 idle");
      } else {
        const neutral = countPhrase(currentStats.idle);
        toggleSummary.append(el("span", "ws-neutral-text", neutral));
        summaryParts.push(neutral);
        if (currentStats.idleUnread) {
          toggleSummary.append(el("span", "ws-unread-text", currentStats.idleUnread + " unread"));
          summaryParts.push(currentStats.idleUnread + " unread");
        }
      }
      if (dimension !== "group") summaryParts.push("Grouped by " + (GROUPING_LABELS[dimension] || dimension));
      const chevron = el("span", "ws-group-toggle-chevron", "▾");
      chevron.setAttribute("aria-hidden", "true");
      toggleBtn.append(toggleName, toggleSummary, chevron);
      toggleBtn.setAttribute("aria-label", [currentGroup?.name || aggFallback, ...summaryParts, "Switch " + (GROUPING_LABELS[dimension] || "group").toLowerCase() + " or grouping"].join(" · "));

      const backdrop = el("div", "ws-chooser-backdrop");
      backdrop.hidden = !(compact && chooserOpen);
      backdrop.onclick = () => closeChooser(true);

      const chooser = el("div", "ws-chooser");
      chooser.id = "ws-group-chooser";
      chooser.addEventListener?.("keydown", event => {
        if (!isModalOpen()) return;
        const nativeControl = Boolean(event.target?.closest?.("select, input, textarea, [contenteditable]"));
        if (!nativeControl && event.key === "/" && !event.metaKey && !event.ctrlKey && !event.altKey) event.preventDefault();
        event.stopPropagation();
      });
      const chooserHead = el("div", "ws-chooser-head");
      chooserHead.append(el("span", "ws-chooser-title", "Switch " + (GROUPING_LABELS[dimension] || "group").toLowerCase()));
      const closeBtn = button("Done", "quiet ws-chooser-close", () => closeChooser(true), "Close group chooser");
      chooserHead.append(closeBtn);

      function makeGroupingSelect(usePlural) {
        const dimensionSelect = el("select", usePlural ? "ws-group-select" : "");
        dimensionSelect.setAttribute("aria-label", "Focus grouping");
        for (const value of GROUPINGS) {
          const o = el("option", "", usePlural ? (DIMENSION_HEADINGS[value] || value) : (GROUPING_LABELS[value] || value));
          o.value = value; o.selected = value === dimension;
          dimensionSelect.append(o);
        }
        dimensionSelect.onchange = () => changeGrouping(dimensionSelect.value);
        return dimensionSelect;
      }

      const matrix = el("div", "ws-matrix");
      matrix.dataset.selectedLevel = String(level);
      const matrixHead = el("div", "ws-matrix-head");
      if (compact) {
        matrixHead.setAttribute("aria-hidden", "true");
        matrixHead.append(
          el("span", "ws-matrix-col-group", DIMENSION_HEADINGS[dimension] || "Groups"),
          el("span", "ws-matrix-col-state", "Attention"),
          el("span", "ws-matrix-col-state", "Replies to read"),
          el("span", "ws-matrix-col-state", "Idle"),
        );
      } else {
        const groupHeading = el("div", "ws-matrix-col-group");
        groupHeading.append(makeGroupingSelect(true));
        matrixHead.append(groupHeading);
        LEVELS.forEach((label, n) => { matrixHead.append(makeLevelButton(label, n, true)); });
      }
      matrix.append(matrixHead);
      let hasOverlap = false;
      groups.forEach((g, i) => {
        const row = el("div", "ws-group-row");
        row.dataset.group = g.key;
        row.dataset.currentGroup = String(i === pageIdx);
        const groupLabel = el("span", "ws-group-label", g.name);
        groupLabel.title = g.name;
        groupLabel.onclick = () => chooseFromMap(i, level);
        const cells = el("div", "ws-cells");
        LEVELS.forEach((label, n) => {
          const items = g.levels[n], count = items.length;
          const unread = items.filter(isUnread).length;
          const blocked = items.filter(t => columnOf(t) === "blocked").length;
          const attention = items.filter(t => columnOf(t) === "attention").length;
          const actionCount = blocked + attention;
          if (n === 1 && actionCount > 0) hasOverlap = true;
          const cell = button("", "ws-cell", () => chooseFromMap(i, n));
          const main = el("span", "ws-cell-main");
          if (unread) {
            const dot = el("span", "ws-cell-unread"); dot.setAttribute("aria-hidden", "true"); main.append(dot);
          }
          main.append(el("span", "ws-cell-count", count ? String(count) : ""));
          cell.append(main);
          if (n === 0 && actionCount) {
            const need = el("span", "ws-cell-need", needPhrase(actionCount));
            need.setAttribute("aria-hidden", "true");
            cell.append(need);
          } else if (unread && (n === 1 || n === 2 || (n === 0 && g.levels[1].length === 0))) {
            const unreadWord = el("span", "ws-cell-unread-text", unread + " unread");
            unreadWord.setAttribute("aria-hidden", "true");
            cell.append(unreadWord);
          }
          cell.dataset.group = g.key; cell.dataset.level = String(n);
          if (n === 0 && unread > 0 && g.levels[1].length === 0) cell.dataset.attnOnlyUnread = "true";
          cell.classList.toggle("ws-here", i === pageIdx); cell.classList.toggle("ws-selected", i === pageIdx && n === level);
          cell.classList.toggle("ws-cell-empty", !count);
          cell.classList.toggle("ws-has-action", Boolean(actionCount));
          cell.classList.toggle("ws-has-unread", Boolean(unread));
          const details = [countPhrase(count)];
          if (unread) details.push(unread + " unread");
          if (blocked) details.push(blocked + " blocked");
          if (attention) details.push(attention + " needing attention");
          cell.title = [g.name, label, ...details].join(" · ");
          cell.setAttribute("aria-label", cell.title); cell.setAttribute("aria-current", String(i === pageIdx && n === level)); cells.append(cell);
        });
        row.append(groupLabel, cells);
        matrix.append(row);
      });
      const legend = el("div", "ws-map-legend");
      const legendKeys = el("div", "ws-legend-keys");
      legendKeys.setAttribute("aria-hidden", "true");
      const unreadKey = el("span", "ws-legend-item");
      unreadKey.append(el("span", "ws-legend-unread"), el("span", "", "Unread"));
      const needKey = el("span", "ws-legend-item");
      needKey.append(el("span", "ws-legend-need-text", "Need you"));
      legendKeys.append(unreadKey, needKey);
      legend.append(legendKeys);
      if (hasOverlap) legend.append(el("p", "ws-legend-note", "Some unread replies also need you."));
      const foot = el("div", "ws-map-foot");
      if (compact) {
        const label = el("label", "", "Group by ");
        label.append(makeGroupingSelect(false));
        foot.append(label);
      } else {
        const shortcuts = el("p", "ws-map-shortcuts", "↑↓ states · ←→ groups · g group by · / search");
        shortcuts.setAttribute("aria-hidden", "true");
        foot.append(shortcuts);
      }
      chooser.append(chooserHead, matrix, legend, foot);
      if (labels) body.append(labels);
      body.append(toggleBtn, backdrop, chooser);
      minimap.append(body);
      matrix.scrollLeft = previousScrollLeft;
      matrix.scrollTop = previousScrollTop;
      syncChooserState();
      if (syncScroll) syncMatrixToCurrent();
    }
    function layout() {
      if (!active()) {
        if (chooserOpen || inerted.size) syncChooserState();
        return;
      }
      const width = viewport.clientWidth, pageWidth = Math.max(180, width);
      vtrack.style.transform = "translateY(" + (-level * 100) + "%)";
      tracks.forEach((track, n) => {
        for (const page of track.children) {
          const i = Number(page.dataset.index), current = i === pageIdx && n === level;
          page.style.left = (i * pageWidth) + "px"; page.style.width = pageWidth + "px";
          page.classList.toggle("ws-neighbor", i !== pageIdx); page.setAttribute("aria-hidden", String(!current));
          page.inert = !current;
          for (const child of page.children) child.inert = !current;
        }
        track.style.transform = "translateX(" + (-pageIdx * pageWidth) + "px)";
        panes[n].inert = n !== level; panes[n].setAttribute("aria-hidden", String(n !== level));
      });
      syncChooserState();
    }
    function paint(remember = true, syncMapScroll = false) {
      if (remember) rememberScroll();
      if (keyState.active) keyState.blocked = true;
      // Nothing open in this scope: one empty-state statement replaces the lanes and the index.
      const nothingOpen = !!emptyState && !["later", "archived"].includes(placement) && groups.every(g => g.levels.every(items => !items.length));
      if (nothingOpen) chooserOpen = false;
      host.classList.toggle("ws-nothing-open", nothingOpen);
      if (nothingOpen) {
        emptyHost ||= el("div", "ws-overview-empty");
        emptyHost.replaceChildren(emptyState());
        if (emptyHost.parentNode !== host) host.append(emptyHost);
      } else emptyHost?.remove();
      const savedFocus = captureFocus(host.contains(document.activeElement) ? document.activeElement : null);
      tracks.forEach((track, n) => {
        // Only neighboring pages need DOM; the index retains every group.
        const pages = groups.flatMap((g, i) => Math.abs(i - pageIdx) <= 1 ? [makePage(g, i, n)] : []);
        track.replaceChildren(...pages);
        for (const page of pages) page.scrollTop = scroll.get(n + ":" + page.dataset.key) || 0;
      });
      drawMinimap(syncMapScroll); layout();
      restoreFocus(savedFocus);
    }
    function go(i, n) {
      if (!groups.length) return;
      const nextIdx = Math.max(0, Math.min(groups.length - 1, i)), nextLevel = Math.max(0, Math.min(LEVELS.length - 1, n));
      if (pageIdx === nextIdx && level === nextLevel) return;
      const changedGroup = pageIdx !== nextIdx && dimension === "group";
      pageIdx = nextIdx; level = nextLevel; pageKey = groups[pageIdx].key; save(); paint(true, true);
      if (changedGroup) {
        const nextGroup = pageKey.startsWith("group:") ? pageKey.slice(6) : null;
        if (selectedGroup !== undefined) selectedGroup = nextGroup;
        onGroupChange?.(nextGroup);
      }
    }
    function changeGrouping(value) {
      if (!GROUPINGS.includes(value) || value === dimension) return;
      rememberScroll(); dimension = value; pageKey = ALL; pageIdx = 0; order = []; scroll.clear();
      groups = derive(source, {dimension, workspace}); order = groups.slice(1).map(g => g.key); save(); paint(false, true);
      if (selectedGroup != null) onGroupChange?.(null);
    }
    function stepLevel(direction) {
      const next = level + direction;
      go(pageIdx, next === 1 && groups[pageIdx]?.levels[1].length === 0 ? next + direction : next);
    }
    function handleModalKeydown(event, inCapture) {
      if (event.defaultPrevented || event.isComposing) return false;
      if (!active()) {
        if (chooserOpen || inerted.size) syncChooserState();
        return false;
      }
      if (!isModalOpen()) return false;
      const chooser = minimap?.querySelector?.(".ws-chooser");
      if (!chooser) return false;
      const inChooser = Boolean(event.target && chooser.contains(event.target));
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        event.stopImmediatePropagation?.();
        closeChooser(true);
        return true;
      }
      if (event.key === "Tab" && !event.metaKey && !event.ctrlKey && !event.altKey) {
        const focusables = [...(chooser.querySelectorAll?.("button, select, a[href], input, summary") || [])].filter(n => !n.disabled);
        if (focusables.length) {
          const first = focusables[0], last = focusables[focusables.length - 1];
          if (event.shiftKey && (document.activeElement === first || !chooser.contains(document.activeElement))) {
            event.preventDefault();
            event.stopPropagation();
            event.stopImmediatePropagation?.();
            last.focus?.();
            return true;
          }
          if (!event.shiftKey && (document.activeElement === last || !chooser.contains(document.activeElement))) {
            event.preventDefault();
            event.stopPropagation();
            event.stopImmediatePropagation?.();
            first.focus?.();
            return true;
          }
        }
        event.stopPropagation();
        event.stopImmediatePropagation?.();
        return true;
      }
      const mod = event.metaKey || event.ctrlKey;
      const lower = (event.key || "").toLowerCase();
      const appShortcut = mod && !event.altKey && (event.shiftKey && (lower === "k" || lower === "s") || !event.shiftKey && lower === "f");
      if (appShortcut) {
        event.preventDefault();
        event.stopPropagation();
        event.stopImmediatePropagation?.();
        return true;
      }
      if (!inChooser) {
        if (!mod && !event.altKey) {
          event.preventDefault();
          event.stopPropagation();
          event.stopImmediatePropagation?.();
          focusChooserEntry(chooser);
          return true;
        }
        return false;
      }
      const nativeControl = Boolean(event.target?.closest?.("select, input, textarea, [contenteditable]"));
      if (!inCapture) {
        if (!nativeControl && event.key === "/" && !mod && !event.altKey) event.preventDefault();
        event.stopPropagation();
        event.stopImmediatePropagation?.();
        return true;
      }
      return false;
    }
    const modalCaptureKeydown = event => { handleModalKeydown(event, true); };
    function keydown(event) {
      if (!active()) {
        if (chooserOpen || inerted.size) syncChooserState();
        return;
      }
      if (event.defaultPrevented || event.isComposing) return;
      if (isModalOpen()) {
        handleModalKeydown(event, false);
        return;
      }
      if (event.metaKey || event.ctrlKey || event.altKey || event.shiftKey ||
        event.target?.closest?.("input, textarea, select, button, a, summary, [contenteditable], [role=menu], [role=tablist]") ||
        document.querySelector("dialog[open], .thread-action-menu, .overview-layout-menu") || document.body.classList.contains("navigation-open")) return;
      const actions = {ArrowUp: () => stepLevel(-1), ArrowDown: () => stepLevel(1), ArrowLeft: () => go(pageIdx - 1, level), ArrowRight: () => go(pageIdx + 1, level), g: () => changeGrouping(GROUPINGS[(GROUPINGS.indexOf(dimension) + 1) % GROUPINGS.length])};
      if (actions[event.key]) { event.preventDefault(); actions[event.key](); }
    }
    function ancestorCanScroll(direction) {
      const outer = host?.closest?.("#welcome, .welcome");
      if (!outer || outer.scrollHeight <= outer.clientHeight + 1) return false;
      return direction > 0 ? outer.scrollTop + outer.clientHeight < outer.scrollHeight - 1 : outer.scrollTop > 0;
    }
    function wheel(event) {
      if (!active() || event.ctrlKey || event.metaKey) return;
      const now = window.performance.now(), unit = event.deltaMode === 1 ? 16 : event.deltaMode === 2 ? viewport.clientHeight : 1;
      window.clearTimeout(wheelTimer); wheelTimer = window.setTimeout(() => { horizontal = vertical = 0; }, 220);
      if (Math.abs(event.deltaX) > Math.abs(event.deltaY)) {
        event.preventDefault(); if (now < cooldown) return; horizontal += event.deltaX * unit;
        if (Math.abs(horizontal) > 70) { go(pageIdx + Math.sign(horizontal), level); horizontal = 0; cooldown = now + 420; } return;
      }
      const page = event.target.closest?.(".ws-page"), direction = Math.sign(event.deltaY);
      if (page && (direction > 0 ? page.scrollTop + page.clientHeight < page.scrollHeight - 1 : page.scrollTop > 0)) { lastNative = now; vertical = 0; return; }
      if (!direction || ancestorCanScroll(direction) || level + direction < 0 || level + direction >= LEVELS.length) { vertical = 0; return; }
      event.preventDefault(); if (now < cooldown || now - lastNative < 320) return; vertical += event.deltaY * unit;
      if (Math.abs(vertical) > 140) { go(pageIdx, level + Math.sign(vertical)); vertical = 0; cooldown = now + 700; }
    }
    function build(target) {
      host = target; host.classList.add("working-set"); viewport = el("div", "ws-viewport"); vtrack = el("div", "ws-vtrack");
      LEVELS.forEach((label, n) => {
        const pane = el("section", "ws-pane"), track = el("div", "ws-htrack"); pane.style.top = (n * 100) + "%";
        pane.setAttribute("aria-label", label); pane.append(track); tracks.push(track); panes.push(pane); vtrack.append(pane);
      });
      viewport.append(vtrack); minimap = el("nav", "ws-minimap"); minimap.setAttribute("aria-label", "Groups and states");
      viewport.addEventListener("wheel", wheel, {passive: false});
      viewport.addEventListener("touchstart", event => {
        const t = event.touches[0], page = event.target.closest?.(".ws-page");
        const outer = host?.closest?.("#welcome, .welcome");
        touch = event.touches.length === 1 ? {x: t.clientX, y: t.clientY, page, top: !page || page.scrollTop <= 0,
          bottom: !page || page.scrollTop + page.clientHeight >= page.scrollHeight - 1, scroll: page?.scrollTop || 0,
          outerScroll: outer?.scrollTop || 0} : null;
      }, {passive: true});
      viewport.addEventListener("touchend", event => {
        if (!touch || !active()) return;
        const t = event.changedTouches[0], dx = t.clientX - touch.x, dy = t.clientY - touch.y;
        const outer = host?.closest?.("#welcome, .welcome");
        const outerMoved = outer && Math.abs((outer.scrollTop || 0) - touch.outerScroll) > 2;
        if (Math.abs(dx) > 60 && Math.abs(dx) > 1.4 * Math.abs(dy)) {
          go(pageIdx - Math.sign(dx), level);
        } else if (!outerMoved && Math.abs(dy) > 80 && Math.abs(dy) > 1.4 * Math.abs(dx) &&
          (dy > 0 ? touch.top : touch.bottom) && (!touch.page || Math.abs(touch.page.scrollTop - touch.scroll) < 2)) {
          const dir = -Math.sign(dy);
          if (!ancestorCanScroll(dir)) go(pageIdx, level + dir);
        }
        touch = null;
      }, {passive: true});
      viewport.addEventListener("touchcancel", () => { touch = null; });
      host.addEventListener("focusin", event => {
        const targetEl = event.target;
        const captured = captureFocus(targetEl);
        lastNavFocus = captured && ["cell", "level", "toggle", "chooser-close", "grouping", "map"].includes(captured.kind) ? captured.kind : null;
        const hover = window.threadHover;
        if (hover && !hover.isPinned?.() &&
          (targetEl?.closest?.(".ws-minimap") || (targetEl?.closest?.(".ws-card") && !targetEl.closest?.(".session[data-thread]")))) {
          hover.hide();
        }
        const cell = targetEl?.closest?.(".ws-cell");
        const matrix = cell && minimap?.querySelector?.(".ws-matrix");
        if (!restoringFocus && cell && matrix && typeof cell.getBoundingClientRect === "function" && typeof matrix.getBoundingClientRect === "function") {
          const cb = cell.getBoundingClientRect(), mb = matrix.getBoundingClientRect();
          if (cb.right > mb.right) matrix.scrollLeft += Math.ceil(cb.right - mb.right + 4);
          else if (cb.left < mb.left) matrix.scrollLeft -= Math.ceil(mb.left - cb.left + 4);
          const headH = matrix.querySelector?.(".ws-matrix-head")?.getBoundingClientRect?.().height || 0;
          if (cb.bottom > mb.bottom) matrix.scrollTop += Math.ceil(cb.bottom - mb.bottom + 4);
          else if (cb.top < mb.top + headH) matrix.scrollTop -= Math.ceil(mb.top + headH - cb.top + 4);
        } else if (!restoringFocus && targetEl?.closest?.(".ws-page") && targetEl.matches?.("button, a[href], select, summary") && !isControlReachable(targetEl)) {
          revealControl(targetEl);
        }
      });
      host.addEventListener("pointerdown", event => {
        resetKeyState();
        pressedPointer = controlSignature(event.target);
      });
      host.addEventListener("pointercancel", () => { pressedPointer = null; });
      const activationKey = event => event.key === "Enter" ? "Enter" : (event.key === " " || event.code === "Space") ? " " : null;
      host.addEventListener("keydown", event => {
        const k = activationKey(event);
        if (!k) {
          if (keyState.active) keyState.blocked = true;
          return;
        }
        if (event.metaKey || event.ctrlKey || event.altKey || event.isComposing) return;
        const control = event.target?.closest?.("button, a[href], summary");
        if (!control || !host.contains(control)) return;
        const sig = controlSignature(control);
        if (event.repeat) {
          event.preventDefault();
          event.stopPropagation();
          if (keyState.active) keyState.blocked = true;
          else keyState = {active: true, key: k, sig, control, blocked: true};
          return;
        }
        if (clearKeyTimer) { window.clearTimeout?.(clearKeyTimer); clearKeyTimer = null; }
        if (!isControlReachable(control)) {
          event.preventDefault();
          event.stopPropagation();
          revealControl(control);
          keyState = {active: true, key: k, sig, control, blocked: true};
          return;
        }
        keyState = {active: true, key: k, sig, control, blocked: false};
      }, true);
      host.addEventListener("keyup", event => {
        const k = activationKey(event);
        if (!k || !keyState.active) return;
        const control = event.target?.closest?.("button, a[href], summary");
        const sig = controlSignature(control);
        const sameTarget = Boolean(control && control === keyState.control && sig === keyState.sig);
        const invalid = keyState.blocked || keyState.key !== k || !sameTarget || !isControlReachable(control);
        if (invalid) {
          event.preventDefault();
          event.stopPropagation();
          keyState.blocked = true;
          if (sameTarget && host.contains(control) && !isControlReachable(control)) revealControl(control);
        }
        if (clearKeyTimer) window.clearTimeout?.(clearKeyTimer);
        clearKeyTimer = window.setTimeout ? window.setTimeout(resetKeyState, 0) : null;
        if (!clearKeyTimer) resetKeyState();
      }, true);
      host.addEventListener("focusout", () => {
        if (keyState.active) keyState.blocked = true;
      });
      host.addEventListener("click", event => {
        const control = event.target?.closest?.("button, select, a[href], summary");
        const currentSig = controlSignature(control);
        if (event.detail > 0 && pressedPointer && currentSig && pressedPointer !== currentSig) {
          pressedPointer = null;
          event.preventDefault();
          event.stopPropagation();
          return;
        }
        if (event.detail === 0 && keyState.active) {
          const invalid = keyState.blocked || !control || control !== keyState.control || !currentSig || currentSig !== keyState.sig || !isControlReachable(control);
          keyState.blocked = true;
          if (invalid) {
            event.preventDefault();
            event.stopPropagation();
            if (control && host.contains(control) && !isControlReachable(control)) revealControl(control);
            return;
          }
          if (clearKeyTimer) window.clearTimeout?.(clearKeyTimer);
          clearKeyTimer = window.setTimeout ? window.setTimeout(resetKeyState, 0) : null;
          if (!clearKeyTimer) resetKeyState();
        }
        pressedPointer = null;
      }, true);
      const trackOutsideFocus = event => {
        if (!active()) {
          lastNavFocus = null;
          if (chooserOpen || inerted.size) syncChooserState();
          return;
        }
        if (!host?.contains?.(event.target)) lastNavFocus = null;
        if (!restoringFocus && isModalOpen()) {
          const chooser = minimap?.querySelector?.(".ws-chooser");
          if (chooser && !chooser.contains(event.target)) {
            if (event.target?.closest?.("dialog[open]")) closeChooser(false);
            else focusChooserEntry(chooser);
          }
        }
      };
      document.addEventListener?.("focusin", trackOutsideFocus, true);
      window.addEventListener?.("keydown", modalCaptureKeydown, true);
      window.addEventListener?.("blur", resetKeyState);
      window.addEventListener?.("resize", layout);
      host.replaceChildren(viewport, minimap); document.addEventListener("keydown", keydown);
      observer = new window.ResizeObserver(layout); observer.observe(host);
      if (typeof window.MutationObserver === "function") {
        visibilityObserver = new window.MutationObserver(() => {
          if (!active() && (chooserOpen || inerted.size)) syncChooserState();
        });
        visibilityObserver.observe(host, {attributes: true, attributeFilter: ["hidden"]});
      }
      host._cleanupOutsideFocus = trackOutsideFocus;
    }
    return {
      render(threads, target, options = {}) {
        if (!host) build(target);
        const controlled = options.selectedGroup !== undefined;
        const nextContext = JSON.stringify([options.workspace || "all", controlled ? "groups" : options.view || "all", options.placement || "active"]);
        const nextSignature = JSON.stringify([threads, nextContext, options.selectedGroup, options.groupName, options.revision]);
        if (signature === nextSignature) { layout(); return; }
        const changedContext = context !== nextContext;
        if (changedContext) { chooserOpen = false; rememberScroll(); context = nextContext; restore("agent-coord.working-set:v3:" + context, options.placement); }
        const prevPageKey = pageKey, prevLevel = level;
        if (controlled && (changedContext || selectedGroup !== options.selectedGroup)) {
          if (options.selectedGroup != null) dimension = "group";
          if (dimension === "group") pageKey = options.selectedGroup == null ? ALL : "group:" + options.selectedGroup;
        }
        selectedGroup = options.selectedGroup; emptyState = options.emptyState; placement = options.placement || "active";
        workspace = options.workspace || "all"; source = threads; byId = new Map(threads.map(t => [t.thread_id, t]));
        groups = derive(threads, {dimension, workspace, order}); order = groups.slice(1).map(g => g.key);
        if (controlled && selectedGroup != null && !groups.some(g => g.key === pageKey)) {
          groups.push({key: pageKey, name: options.groupName || "Unnamed group", levels: LEVELS.map(() => [])});
        }
        pageIdx = Math.max(0, groups.findIndex(g => g.key === pageKey)); pageKey = groups[pageIdx].key;
        signature = nextSignature; save(); paint(!changedContext, changedContext || pageKey !== prevPageKey || level !== prevLevel);
      },
      currentThread(id) {
        if (!active() || !id) return null;
        const t = byId.get(id);
        if (!t) return null;
        const currentGroup = groups[pageIdx];
        if (currentGroup && !currentGroup.aggregate &&
            !currentGroup.levels.some(list => list.some(item => item.thread_id === id))) return null;
        return t;
      },
      contextKey() { return context; },
      destroy() {
        chooserOpen = false;
        syncInert(false);
        document.removeEventListener("keydown", keydown);
        if (host?._cleanupOutsideFocus) document.removeEventListener?.("focusin", host._cleanupOutsideFocus, true);
        window.removeEventListener?.("keydown", modalCaptureKeydown, true);
        window.removeEventListener?.("blur", resetKeyState);
        window.removeEventListener?.("resize", layout);
        window.clearTimeout(wheelTimer);
        resetKeyState();
        observer?.disconnect();
        visibilityObserver?.disconnect();
        host?.replaceChildren();
      },
    };
  }
  // List: one row per thread in Attention, Working, Quiet and Idle, grouped like Focus.
  // Opening a reply reads it, and reading moves it out of Attention; requests stay
  // until they are resolved. Rows are ordered by the user's own last message.
  // A quiet thread's results never enter Attention; it is in Working while it
  // runs and otherwise in Quiet, unless it fails, stalls or needs the user.
  const DAY = 86400, IDLE_CAP = 50;
  // Pinned leads the inbox and is shown only when it holds threads; Attention keeps meaning "needs you now".
  const SECTIONS = [["pinned", "Pinned"], ["attention", "Attention"], ["working", "Working"], ["idle", "Idle"], ["quiet", "Quiet"]];
  // Quiet starts folded behind its heading: background threads stay a count until the user opens them.
  const FOLDED = new Set(["quiet"]);
  const REQUEST_LABELS = {approval: "Approval needed", question: "Question", reminder: "Reminder", failed: "Failed", "needs-you": "Needs you"};
  const PROVIDERS = {codex: "OpenAI · Codex", claude: "Anthropic · Claude Code", muse: "Meta · Muse Code", kimi: "Moonshot · Kimi Code", antigravity: "Google · Antigravity"};
  // Until the payload carries the user's last message, the latest turn start stands in for it.
  const engagedAt = t => t.last_user_message_at || t.turn_started_at || t.created_at || 0;
  const arrivedAt = t => {
    const response = t.prior_response || t;
    return t.attention_since || response.turn_completion?.completed_at || response.checkpoint?.created_at || t.updated_at || t.created_at || 0;
  };
  const parentOf = (t, byId) => {
    const id = Object.hasOwn(t, "supervisor_thread_id") ? t.supervisor_thread_id
      : t.creation_mode === "orchestration" ? t.created_by_thread_id : null;
    return id !== t.thread_id && byId.get(id) || null;
  };
  function rootOf(t, byId) {
    const seen = new Set([t.thread_id]);
    for (let parent = parentOf(t, byId); parent && !seen.has(parent.thread_id); parent = parentOf(t, byId)) { seen.add(parent.thread_id); t = parent; }
    return t;
  }
  function requestOf(t) {
    if (t.status === "needs input") return "approval";
    if (t.open_ask) return "question";
    if (t.snooze_due) return "reminder";
    if (t.response_state === "failed" && !running(t)) return "failed";
    const response = t.prior_response || t, checkpoint = response.checkpoint;
    if (!response.checkpoint_stale && checkpoint?.next_actor === "user" && checkpoint.next_action && (checkpoint.id || 0) > (t.handled_checkpoint_id || 0)) return "needs-you";
    return null;
  }
  // A live approval or open question resolves only by answering, never by Dismiss or Mark read.
  const livePrompt = t => t.status === "needs input" || Boolean(t.open_ask && !t.open_ask.snoozed);
  // A saved, nonblocking checkpoint may still have a separate unread receipt.
  function markable(t) {
    return Boolean(t.unread_result || t.unread) && !livePrompt(t) && !running(t) &&
      t.attention !== "archived" && t.status !== "stalled" && t.response_state !== "failed" &&
      (t.attention_reason || handoff(t)) !== "blocked";
  }
  // A response opens the relevant controls. It never approves or resolves on the user's behalf.
  function responseAction(t) {
    if (t.attention === "archived" || t.native_subagent) return null;
    const request = requestOf(t);
    if (request === "approval") return "Answer";
    if (request === "question") {
      if (t.open_ask.snoozed) return null;
      return t.open_ask.kind === "review" ? "Review" : "Answer";
    }
    if (running(t) || t.status === "stalled" || request === "failed" || request === "reminder") return null;
    if (!request && !(t.unread_result || t.unread || t.needs_attention || t.unhandled_response)) return null;
    // Checkpoint input can inherit "review" from the work phase alone. A classified
    // handoff distinguishes an actual review from a decision in the same phase.
    const choice = handoff(t);
    if (request === "needs-you" || t.response_state === "input") return choice === "review" ? "Review" : "Answer";
    const reason = t.attention_reason || choice;
    if (reason === "review") return "Review";
    if (reason === "blocked" || t.response_state === "action") return "Answer";
    if (reason === "reply" || t.response_state === "reply") return "Reply";
    return null;
  }
  // One rule for the inbox row's Dismiss action and the row menu's Dismiss from Attention.
  function dismissible(t) {
    const request = requestOf(t);
    return !running(t) && t.attention !== "archived" && !livePrompt(t) &&
      Boolean(t.can_handle_response ?? (t.unhandled_response || request === "failed" || request === "needs-you"));
  }
  const interrupts = request => ["approval", "question", "reminder", "failed"].includes(request);
  // What surfaces from a thread whose ordinary results stay out of Attention:
  // failure, a stall, or a provider permission approval. A supervised agent's
  // questions and checkpoint requests go to its supervisor; only a thread with
  // no supervisor (including a quiet one) raises those to the user itself.
  function escalates(t) {
    const request = requestOf(t);
    if (t.status === "stalled" || ["approval", "failed"].includes(request)) return true;
    const context = t.prior_response?.notification_context || t.notification_context;
    return Boolean((context?.silent_requested || t.notification_context?.silent_requested) && t.needs_attention &&
      (request === "question" || request === "needs-you"));
  }
  // The sidebar and Inbox summarize the same open family, even across projects.
  function familyActivity(descendants) {
    const working = descendants.filter(running).length;
    const alerts = descendants.filter(child => !parked(child) && escalates(child))
      .map(child => child.status === "stalled" ? "stalled" : requestOf(child));
    const condition = ["failed", "approval", "stalled", "question", "needs-you"].find(key => alerts.includes(key));
    if (!condition) return {working, total: 0, label: ""};
    const count = alerts.filter(key => key === condition).length;
    const noun = {approval: "approval", question: "question", "needs-you": "decision"}[condition];
    const label = count + " " + (noun ? noun + (count === 1 ? "" : "s") : condition);
    return {working, total: alerts.length, condition, label};
  }
  function statusMark(t, family, working) {
    const request = requestOf(t);
    if (request === "failed" || family.condition === "failed") return "failed";
    if (family.total || interrupts(request) || t.status === "stalled" ||
        (!working && request === "needs-you" && (t.unread || t.unread_result))) return "request";
    if (working || family.working) return "working";
    return t.unread_result ? "reply" : "";
  }
  function sortPins(pins, inAttention) {
    const rank = t => inAttention(t) || ["approval", "question", "needs-you", "failed"].includes(requestOf(t))
      ? 0 : running(t) ? 1 : 2;
    return pins.sort((a, b) => rank(a) - rank(b) || engagedAt(b) - engagedAt(a) || a.thread_id.localeCompare(b.thread_id));
  }
  function unreadNow(t, request, now) {
    // Unread replies and agent requests leave Attention once read, or after a day.
    const unread = request === "needs-you" ? t.unread || t.unread_result : !request && t.unread_result;
    return !!unread && now - arrivedAt(t) < DAY;
  }
  function placementOf(t, byId, now, workingRoots = new Set(), nested = !!parentOf(t, byId)) {
    if (t.attention === "archived") return null;
    const request = requestOf(t);
    // A visible parent owns the row; its family's requests promote that parent.
    if (nested) return "nested";
    if (request === "approval" || request === "question") return "attention";
    if (request === "reminder") return "attention";
    if (t.attention === "later" || t.snoozed) return "later";
    if (request === "failed" || t.status === "stalled") return "attention";
    if (running(t)) return "working";
    if (t.quiet) {
      if (request === "needs-you" && unreadNow(t, request, now)) return "attention";
      return workingRoots.has(t.thread_id) ? "working" : "quiet";
    }
    if (unreadNow(t, request, now)) return "attention";
    return workingRoots.has(t.thread_id) ? "working" : "idle";
  }
  function listSections(threads, {dimension = "group", workspace = "all", pageKey = ALL, view = "active", agentTree, now = Date.now() / 1000} = {}) {
    const inventory = new Map(threads.map(t => [t.thread_id, t]));
    const descriptor = t => groupFor(dimension === "group" && !t.project_id && !t.project_name ? rootOf(t, inventory) : t,
      new Map(), dimension, workspace);
    // List grouping already resolved supervision; creation provenance must not reattach released agents.
    // Filter before nesting: a missing parent must not hide a matching agent.
    const visible = threads.filter(t => pageKey === ALL || descriptor(t).key === pageKey);
    const byId = new Map(visible.map(t => [t.thread_id, t])), parents = new Map();
    for (const t of visible) {
      const parent = parentOf(t, byId);
      if (parent) parents.set(t.thread_id, parent.thread_id);
    }
    // Break historical cycles deterministically and retain every conversation.
    for (const id of [...byId.keys()].sort()) {
      const seen = new Set([id]);
      let next = parents.get(id);
      while (next && !seen.has(next)) { seen.add(next); next = parents.get(next); }
      if (next) parents.delete(id);
    }
    const rootFor = t => {
      while (parents.has(t.thread_id)) t = byId.get(parents.get(t.thread_id));
      return t;
    };
    const agents = new Map(), workingRoots = new Set(), escalated = [];
    for (const t of visible) {
      const parent = parents.get(t.thread_id);
      if (!parent) continue;
      const root = rootFor(t);
      if (!agents.has(parent)) agents.set(parent, []);
      agents.get(parent).push(t);
      if (running(t)) workingRoots.add(root.thread_id);
      // The agent itself enters Attention, named as its supervisor's agent;
      // its supervisor keeps its own place.
      if (escalates(t) && t.attention !== "archived" && !t.snoozed && t.attention !== "later") escalated.push(t);
    }
    const parked = ["later", "archived"].includes(view);
    // A pin moves a thread, or an app agent, into Pinned whatever its state; it keeps
    // the place it would otherwise have as origin, so Attention counts still include it.
    const pinnedHere = t => !parked && t.pinned && t.attention !== "archived" && !t.snoozed;
    const rows = [];
    for (const t of visible) {
      if (parents.has(t.thread_id)) continue;
      const place = parked ? "idle" : placementOf(t, byId, now, workingRoots, false);
      if (pinnedHere(t)) rows.push({thread: t, place: "pinned", origin: place, group: descriptor(t)});
      else if (place && place !== "later") rows.push({thread: t, place, group: descriptor(t)});
    }
    if (!parked) {
      for (const t of escalated) if (!pinnedHere(t)) rows.push({thread: t, place: "attention", group: descriptor(t)});
      for (const t of visible) if (parents.has(t.thread_id) && pinnedHere(t))
        rows.push({thread: t, place: "pinned", origin: escalated.includes(t) ? "attention" : running(t) ? "working" : "idle", group: descriptor(t)});
    }
    const needsYou = row => row.place === "attention" || row.origin === "attention";
    const groups = new Map();
    for (const {thread, place, origin, group} of rows) {
      if (!groups.has(group.key)) groups.set(group.key, {...group, attention: 0, touch: 0});
      const entry = groups.get(group.key);
      entry.attention += needsYou({place, origin}); entry.touch = Math.max(entry.touch, engagedAt(thread));
    }
    const ordered = [...groups.values()].sort((a, b) => b.touch - a.touch || a.name.localeCompare(b.name));
    const all = {key: ALL, name: "All groups", attention: rows.filter(needsYou).length};
    const selected = pageKey;
    const sections = {pinned: [], attention: [], working: [], quiet: [], idle: [], empty: []};
    for (const {thread, place, group} of rows) {
      if (selected !== ALL && group.key !== selected) continue;
      // A fork inherits its source's history, so it holds a conversation before its first turn.
      const inherited = !!(thread.forked_from_thread_id || thread.forked_from);
      const empty = place === "idle" && !thread.checkpoint && !thread.turn_completion && !inherited
        && !agents.has(thread.thread_id) && !agentTree?.openDescendants(thread.thread_id).length;
      sections[empty ? "empty" : place].push(thread);
    }
    sections.attention.sort(grouping.attentionOrder);
    // Pinned: what needs you, then what is working, then the rest by recency.
    const origins = new Map(rows.map(row => [row.thread.thread_id, row.origin]));
    sortPins(sections.pinned, t => origins.get(t.thread_id) === "attention");
    for (const key of ["working", "quiet", "idle", "empty"])
      sections[key].sort((a, b) => Number(!!b.pinned) - Number(!!a.pinned) || engagedAt(b) - engagedAt(a) || a.thread_id.localeCompare(b.thread_id));
    // Agents waiting on you lead their orchestrator's list, then the ones still working.
    const agentOrder = t => ["approval", "question", "needs-you"].includes(requestOf(t)) ? 2 : running(t) ? 1 : 0;
    for (const list of agents.values()) list.sort((a, b) => agentOrder(b) - agentOrder(a) || arrivedAt(b) - arrivedAt(a) || a.thread_id.localeCompare(b.thread_id));
    return {groups: [all, ...ordered], selected, sections, agents, byId, parents, workingRoots};
  }
  function ago(at, now) {
    const s = Math.max(0, now - at);
    return !at ? "" : s < 3600 ? Math.max(1, Math.round(s / 60)) + "m" : s < DAY ? Math.round(s / 3600) + "h" : Math.round(s / DAY) + "d";
  }
  function createList({document, onOpen, onRespond, onShowAgents, onRead, onDismiss, onClose, onMenu, now = () => Date.now() / 1000}) {
    const markdown = typeof module !== "undefined" ? require("./markdown.js") : globalThis.messageMarkdown;
    function previewText(text, query) {
      if (!markdown?.inlineText || !/[`*]|(?:^|\s)_|\]\(|<https?:/.test(text)) return text;
      const preview = markdown.inlineText(text);
      // Preserve exact search evidence when the query includes formatting or a link destination.
      if (query && text.toLocaleLowerCase().includes(query) && !preview.toLocaleLowerCase().includes(query)) return text;
      return preview.trim() ? preview : text;
    }
    const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
    const button = (text, cls, fn, label) => {
      const b = el("button", cls, text); b.type = "button";
      b.onclick = event => { event?.stopPropagation?.(); fn(event); };
      if (label) { b.setAttribute("aria-label", label); b.title = label; }
      return b;
    };
    let host, source = [], options = {}, context = "", pageKey = ALL, signature = "";
    // A family whose agents reach beyond this list is open, and its disclosure opens the agent tree. On a
    // phone the tree covers the conversation, so there the disclosure folds the agents listed here instead.
    const expanded = new Set(), collapsed = new Set(), shown = new Set();
    const opensTree = (count, outsideScope) => outsideScope && !(options.foldFamilies && count > 0);
    const familyOpen = (id, count, outsideScope) => count > 0 && (outsideScope ? !collapsed.has(id) : expanded.has(id));
    // Icons are drawn by the stylesheet from currentColor, so they follow the theme tokens.
    const icon = name => { const n = el("span", "tl-glyph tl-glyph-" + name); n.setAttribute("aria-hidden", "true"); return n; };
    function searchText(node, value, query, passage = false) {
      const index = value.toLocaleLowerCase().indexOf(query);
      if (index < 0) return;
      const end = index + query.length;
      // Case conversion can change string length. Never mark an unrelated range.
      if (value.slice(index, end).toLocaleLowerCase() !== query) return;
      const mark = el("mark", "", value.slice(index, end));
      let prefix = value.slice(0, index);
      if (node.classList.contains("tl-open")) {
        // Ellipsize the surrounding words before clipping the match itself.
        node.replaceChildren(el("span", "", prefix), mark, el("span", "", value.slice(end)));
        return;
      }
      if (passage && index > 0) {
        // In a narrow summary cell reserve the first visible word for the match.
        if (index > 40) prefix = "…" + prefix.slice(-24).replace(/^\S*\s/, "");
        prefix = el("span", "tl-prefix", prefix);
      }
      node.replaceChildren(prefix, mark, value.slice(end));
    }
    function evidenceFor(thread, search, shown) {
      const item = search.items.get(thread.thread_id);
      const query = search.query.toLocaleLowerCase();
      const matches = text => typeof text === "string" && text.toLocaleLowerCase().includes(query);
      const excerpts = item?.matches?.map(match => match?.excerpt).filter(text => typeof text === "string" && text.trim()) || [];
      const message = excerpts.find(matches);
      const fields = [thread.checkpoint?.summary, thread.checkpoint?.next_action, thread.project_name,
        thread.repository_name, thread.repository_root, item?.summary, item?.original_request];
      const detail = fields.find(matches);
      if (matches(shown)) return {text: shown};
      if (message) return {label: "Saved message", text: message};
      if (detail) return {label: "Thread details", text: detail};
      if (matches(thread.title)) return {text: shown};
      if (excerpts.length) return {label: "Saved message", text: excerpts[0]};
      return {fallback: true, text: item?.message_count ? "Saved message match" : item && !item.context_match ? "Preview unavailable" : "Match in thread details"};
    }
    function searchFeedback(count) {
      const {status, coverageChanged, pages, compactCoverage} = options.search;
      const coverage = count && status === "ready" && compactCoverage ? compactCoverage : options.search.coverage;
      const pending = status === "pending", failed = status === "failed";
      const empty = !count && !pending && !failed;
      const bar = el("div", "tl-search" + (empty ? " tl-search-empty" : ""));
      bar.dataset.status = status;
      const feedback = el("div", "tl-search-feedback");
      feedback.setAttribute("role", "status");
      const local = failed && pages === 0;
      const unit = count === 1 ? " thread" : " threads";
      const total = count + (local ? " local" : "") + unit + " found";
      if (count) feedback.append(el("strong", "", total));
      else if (empty) feedback.append(el("strong", "", status === "ready" ? "No matches in this view" : "No matches so far"));
      const notice = {
        pending: "Searching saved messages…",
        failed: "Saved message search failed. Results are incomplete.",
        truncated: "More matches may exist. Narrow your search.",
      }[status];
      const description = [coverage, coverageChanged && "Coverage changed. Results may be incomplete.", notice].filter(Boolean);
      feedback.append(el("span", "tl-coverage", description.join(" · ")));
      bar.append(feedback);
      function action(name, label, fn, primary = false) {
        const control = button(label, primary ? "primary" : "quiet", fn);
        control.dataset.searchAction = name;
        bar.append(control);
      }
      if (failed || pending && options.search.retrying) {
        action("retry", "Retry", options.retrySearch);
        if (pending) bar.lastElementChild.setAttribute("aria-disabled", "true");
      }
      if (empty || status === "truncated") action("edit", "Edit search", () => options.editSearch(false), empty);
      if (!count && !pending) action("clear", "Clear search", () => options.editSearch(true));
      return bar;
    }
    // `detail` gives a row a second line for its reason; `rails` says, for each
    // ancestor level of an app agent, whether that branch continues below the row.
    function row(t, data, depth = 0, {detail = false, rails = []} = {}) {
      const agent = depth > 0;
      const time = now(), request = requestOf(t), place = placementOf(t, data.byId, time, data.workingRoots, false);
      const active = running(t), familyWorking = !agent && !active && place === "working";
      const working = active || familyWorking;
      const unread = !working && !!(t.unread_result || request === "needs-you" && t.unread);
      // Every row in Attention names why it is there: a request, a stall or an unread result.
      const stalled = !request && t.status === "stalled";
      // A supervisor's disclosure supplies the working agent count.
      const label = active ? (interrupts(request) ? REQUEST_LABELS[request] : "Working")
        : familyWorking ? "" : request ? REQUEST_LABELS[request] : stalled ? "Stalled" : unread ? "Unread result" : "";
      const children = data.agents.get(t.thread_id) || [];
      const scopedDescendants = [...children];
      for (let i = 0; i < scopedDescendants.length; i++) scopedDescendants.push(...data.agents.get(scopedDescendants[i].thread_id) || []);
      const descendants = options.agentTree?.nodes.has(t.thread_id)
        ? options.agentTree.openDescendants(t.thread_id).map(id => options.agentTree.nodes.get(id)) : scopedDescendants;
      const outsideScope = !!onShowAgents && descendants.some(child => !data.byId.has(child.thread_id));
      const isOpen = familyOpen(t.thread_id, children.length, outsideScope);
      const li = el("li", "tl-row");
      li.dataset.thread = t.thread_id;
      li.setAttribute("aria-level", String(depth + 1));
      li.style.setProperty("--tl-depth", String(depth));
      li.classList.toggle("tl-unread", unread);
      const family = familyActivity(descendants);
      const markState = statusMark(t, family, working);
      for (const key of ["request", "reply", "working", "failed"]) li.classList.toggle("tl-" + key, markState === key);
      li.classList.toggle("tl-agent", agent);
      li.classList.toggle("tl-detail", detail);
      li.classList.toggle("tl-family-open", isOpen);
      li.classList.toggle("tl-stalled", stalled);
      li.append(el("span", "tl-mark"));
      rails.forEach((continues, level) => {
        const own = level === rails.length - 1;
        if (continues) { const rail = el("span", own ? "tl-rail tl-continue" : "tl-rail"); rail.style.setProperty("--tl-level", String(level)); li.append(rail); }
        if (own) { const branch = el("span", "tl-branch"); branch.style.setProperty("--tl-level", String(level)); li.append(branch); }
      });
      const logo = globalThis.providerLogo?.(t.client, PROVIDERS[t.client]) || el("span", "provider-logo");
      const mark = el("span", "tl-logo"); mark.append(logo); li.append(mark);
      // An agent shown on its own row in Attention names its supervisor.
      const supervisor = !agent && data.parents?.has(t.thread_id) ? data.byId.get(data.parents.get(t.thread_id)) : null;
      const title = options.search && !t.title ? "Untitled thread" : t.title;
      const open = button(title, "tl-open", () => onOpen?.(t.thread_id));
      open.dataset.thread = t.thread_id; open.dataset.action = "open";
      // A provider's own subagent is named apart from an app agent, which can be addressed.
      const subagent = !!t.native_subagent, relation = subagent ? "Subagent of " : "App agent of ";
      open.title = supervisor ? t.title + " · " + relation + supervisor.title : t.title;
      const main = el("span", "tl-main"), head = el("span", "tl-head");
      let disclosure = null;
      head.append(open);
      if (supervisor) head.append(el("span", "tl-supervisor", relation + supervisor.title));
      if (descendants.length) {
        // Only what escalates needs the user; agents' questions are for their supervisor.
        const tree = opensTree(children.length, outsideScope);
        const toggle = button("", "tl-agents", () => {
          if (tree) { onShowAgents(t.thread_id); return; }
          if (outsideScope) isOpen ? collapsed.add(t.thread_id) : collapsed.delete(t.thread_id);
          else isOpen ? expanded.delete(t.thread_id) : expanded.add(t.thread_id);
          paint();
        });
        toggle.dataset.thread = t.thread_id; toggle.dataset.action = "agents";
        if (!tree) toggle.setAttribute("aria-expanded", String(isOpen));
        toggle.append(icon("disclosure"), grouping.familyLabel(descendants));
        if (family.working) toggle.append(" · " + family.working + " working");
        if (family.total) {
          toggle.append(" · ", el("span", "tl-warm", family.label));
          // Announce the total as well, including lower-priority conditions in a mixed family.
          toggle.append(el("span", "sr-only", " · " + family.total + (family.total === 1 ? " needs you" : " need you")));
        }
        toggle.setAttribute("aria-label", "Agents supervised by " + t.title + ": " + toggle.textContent);
        disclosure = toggle;
      }
      const response = onRespond && responseAction(t);
      li.classList.toggle("tl-decision", response === "Answer" || response === "Review");
      const summary = el("span", "tl-summary");
      // The reason leads the summary, so it is read immediately after the title.
      const source = (request || unread || stalled) && globalThis.TurnNotifications?.sourceLabel(t, options.distinguishNotifications);
      const activity = active ? grouping.status(t).label : "";
      const statusLabel = activity && activity !== "Working"
        ? [activity, interrupts(request) && REQUEST_LABELS[request]].filter(Boolean).join(" · ") : label;
      // Beneath its parent a subagent has no relationship line, so its summary names it.
      const summaryLabel = [subagent && !supervisor && "Subagent", source, statusLabel].filter(Boolean).join(" · ");
      const checkpoint = request === "needs-you" ? (t.prior_response || t).checkpoint : t.checkpoint;
      const asked = ["approval", "question", "needs-you"].includes(request) ? t.open_ask?.question || checkpoint?.next_action : "";
      const text = asked || t.checkpoint?.summary || t.original_request || "";
      // An automatic title is often the opening request; repeating it adds nothing.
      const plain = value => value.toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
      const repeatsTitle = !asked && plain(text).startsWith(plain(title).slice(0, 40));
      // Strip only redundant status prefixes. Preserve the rest, including commands and identifiers.
      const prefix = label && text.startsWith(label + ": ") ? label.length + 2 : 0;
      let shown = repeatsTitle ? "" : text.slice(prefix);
      const search = options.search;
      const query = search?.query.toLocaleLowerCase();
      let evidence, additionalEvidence;
      if (search) {
        if (t.title) searchText(open, title, query);
        // An active request always owns the summary cell.
        const match = evidenceFor(t, search, shown);
        if (asked || request || stalled || unread) {
          if (match.label) additionalEvidence = match.label + ": " + previewText(match.text, query);
        } else {
          evidence = match;
          shown = match.text;
        }
      }
      // Keep the running state available to screen readers and on otherwise empty rows.
      if (summaryLabel) summary.append(el("span", summaryLabel === "Working" && shown ? "tl-label sr-only" : "tl-label", summaryLabel));
      if (evidence?.label) {
        const saved = evidence.label === "Saved message";
        if (saved) summary.classList.add("tl-saved-passage");
        const compact = saved && search.includesSaved;
        summary.append(el("span", "tl-source", compact ? "Message" : evidence.label));
      }
      if (shown) {
        shown = previewText(shown, query);
        const content = el("span", "tl-text", shown);
        if (search && !evidence?.fallback) {
          if (evidence) content.classList.add("tl-passage");
          searchText(content, shown, query, !!evidence);
        }
        summary.append(content);
      }
      // Long previews retain the full request in the tooltip.
      if (summaryLabel || shown) {
        summary.title = [summaryLabel, evidence?.label, shown].filter(Boolean).join(": ");
        if (additionalEvidence) summary.title += "\n" + additionalEvidence;
        open.setAttribute("aria-description", summary.title);
      }
      main.append(...[head, disclosure, summary].filter(Boolean));
      // The title cell gains a relationship line: a family's disclosure or the app agent's supervisor.
      li.classList.toggle("tl-related", !!(disclosure || supervisor));
      li.append(main);
      // A provider's own subagent keeps no work phase.
      const phase = subagent ? "" : grouping.phaseLabel(t);
      li.append(el("span", "tl-phase", phase));
      if (t.pinned && active && disclosure && phase && phase !== "New" && phase !== "Done")
        main.append(el("span", "tl-pin-phase", phase));
      const at = place === "attention" ? arrivedAt(t) : engagedAt(t), stamp = el("time", "tl-time", ago(at, time));
      if (at) stamp.title = (place === "attention" ? "Arrived " : "Last active ") + new Date(at * 1000).toLocaleString();
      li.append(stamp);
      const actions = el("span", "tl-actions");
      const stickyReason = ["blocked", "review"].includes(grouping.reason(t).key) || t.response_state === "failed" || request === "needs-you" || request === "failed";
      // With a response handler the options menu owns close and dismissal.
      const menuActions = onMenu && onRespond;
      const canDismiss = Boolean(!menuActions && onDismiss && dismissible(t));
      const canRead = Boolean(onRead && unread && markable(t));
      const showDismiss = canDismiss && (stickyReason || !canRead);
      const showRead = canRead && !showDismiss && !stickyReason;
      if (response) {
        const respond = button(response, "tl-action tl-respond", () => onRespond(t), response + " · " + t.title);
        respond.dataset.thread = t.thread_id; respond.dataset.action = "respond"; actions.append(respond);
      } else if (showDismiss) {
        const dismiss = button("Dismiss", "tl-action tl-dismiss", () => onDismiss(t), "Dismiss · " + t.title);
        dismiss.dataset.thread = t.thread_id; dismiss.dataset.action = "dismiss"; actions.append(dismiss);
      } else if (showRead) {
        const read = button("Mark read", "tl-action tl-read", () => onRead(t), "Mark read · " + t.title);
        read.dataset.thread = t.thread_id; read.dataset.action = "read"; actions.append(read);
      }
      if (onClose && !menuActions && t.attention !== "archived") {
        const label = ["running", "needs input"].includes(t.status) ? "Stop and close" : "Close";
        const close = button(label, "tl-action tl-close", () => onClose(t), label + " " + t.title);
        close.dataset.thread = t.thread_id; close.dataset.action = "close"; actions.append(close);
      }
      if (onMenu) {
        const more = button("", "tl-action tl-options", event => onMenu(t, more, event, response), "Thread options · " + t.title);
        more.append(icon("options"));
        more.dataset.thread = t.thread_id; more.dataset.action = "more"; more.setAttribute("aria-haspopup", "menu"); actions.append(more);
      }
      li.append(actions);
      li.onclick = event => { if (!event.target?.closest?.("button:not(.tl-open)")) onOpen?.(t.thread_id); };
      return li;
    }
    function section(data, name, label, items, empty) {
      const node = el("section", "tl-section"); node.dataset.section = name; node.setAttribute("aria-label", label);
      const count = el("span", "tl-count", String(items.length)), folds = FOLDED.has(name) && items.length > 0;
      // Keep the count in the heading's accessible name and on every disclosure.
      if (!folds && options.search?.status === "ready" && items.length === data.byId.size)
        count.classList.add("sr-only");
      const heading = el("h3", "tl-heading", folds ? null : label);
      if (folds) {
        // The heading is the disclosure; its name reads as the title and count.
        const open = shown.has(name), toggle = button("", "tl-heading-toggle", () => { open ? shown.delete(name) : shown.add(name); paint(); });
        toggle.dataset.fold = name; toggle.setAttribute("aria-expanded", String(open));
        toggle.append(label, count, icon("disclosure")); heading.append(toggle); node.append(heading);
        if (!open) return node;
      } else { heading.append(count); node.append(heading); }
      if (!items.length) { node.append(el("p", "tl-empty", empty)); return node; }
      const list = el("ul", "tl-rows"), all = name !== "idle" || shown.has(name);
      // Attention is the job of this screen: its rows give the reason a line of its own.
      const detail = name === "attention";
      const append = (t, depth = 0, rails = []) => {
        list.append(row(t, data, depth, {detail: detail && depth === 0, rails}));
        const outsideScope = !!onShowAgents && !!options.agentTree?.openDescendants(t.thread_id).some(id => !data.byId.has(id));
        const family = data.agents.get(t.thread_id) || [];
        if (!familyOpen(t.thread_id, family.length, outsideScope)) return;
        family.forEach((child, index) => append(child, depth + 1, [...rails, index < family.length - 1]));
      };
      for (const t of all ? items : items.slice(0, IDLE_CAP)) append(t);
      node.append(list);
      if (items.length > IDLE_CAP && name === "idle") {
        const more = button(all ? "Show recent" : "Show all " + items.length, "quiet tl-more", () => { all ? shown.delete(name) : shown.add(name); paint(); });
        more.dataset.fold = name; node.append(more);
      }
      return node;
    }
    function paint() {
      if (!host) return;
      const focused = host.contains(document.activeElement) ? document.activeElement : null;
      // A row control is found again by thread and action; a fold control by its fold.
      const focusThread = focused?.dataset?.thread, focusAction = focused?.dataset?.action, focusFold = focused?.dataset?.fold;
      const parked = ["later", "archived"].includes(options.placement);
      const data = listSections(source, {workspace: options.workspace || "all", pageKey, view: options.placement, agentTree: options.agentTree, now: now()});
      if (data.selected !== pageKey) pageKey = data.selected;
      const parts = [];
      if (parked) {
        const title = options.placement === "later" ? "Later" : "Closed";
        parts.push(section(data, "parked", title, [...data.sections.idle, ...data.sections.empty], options.placement === "later" ? "Nothing set aside." : "No closed threads."));
      } else {
        for (const [name, title] of SECTIONS)
          if (data.sections[name].length) parts.push(section(data, name, title, data.sections[name]));
        const blank = data.sections.empty;
        if (blank.length) {
          if (shown.has("empty")) parts.push(section(data, "empty", "Empty", blank, ""));
          const fold = button(shown.has("empty") ? "Hide empty threads" : blank.length + (blank.length === 1 ? " empty thread" : " empty threads"), "quiet tl-more tl-fold",
            () => { shown.has("empty") ? shown.delete("empty") : shown.add("empty"); paint(); });
          fold.dataset.fold = "empty"; fold.setAttribute("aria-expanded", String(shown.has("empty"))); fold.append(icon("disclosure"));
          parts.push(fold);
        }
      }
      if (options.search) {
        if (!data.byId.size) parts.length = 0;
        parts.unshift(searchFeedback(data.byId.size));
      }
      if (!parts.length) parts.push(options.emptyState?.() || el("p", "tl-empty", "No threads in this view."));
      // WebKit resets a scrolled ancestor to the top when this content is replaced
      // by new nodes, so background updates would undo the reader's scrolling.
      const scrolled = [];
      for (let el = host; el; el = el.parentElement) if (el.scrollTop || el.scrollLeft) scrolled.push([el, el.scrollTop, el.scrollLeft]);
      host.replaceChildren(...parts);
      for (const [el, top, left] of scrolled) { el.scrollTop = top; el.scrollLeft = left; }
      if (focused?.dataset?.searchAction) {
        const target = [...host.querySelectorAll("[data-search-action]")].find(n => n.dataset.searchAction === focused.dataset.searchAction);
        (target || document.getElementById("search")).focus();
      } else if (focusThread) [...host.querySelectorAll("[data-thread]")].find(n => n.dataset.thread === focusThread && n.dataset.action === focusAction)?.focus({preventScroll: true});
      else if (focusFold) [...host.querySelectorAll("[data-fold]")].find(n => n.dataset.fold === focusFold)?.focus({preventScroll: true});
    }
    return {
      render(threads, target, next = {}) {
        if (host !== target) { host = target; host.classList.add("thread-list"); }
        const controlled = next.selectedGroup !== undefined;
        const nextContext = JSON.stringify([next.workspace || "all", controlled ? "groups" : next.view || "all", next.placement || "active"]);
        const nextSignature = JSON.stringify([nextContext, next.selectedGroup, next.revision, next.agentRevision, !!next.foldFamilies, next.search?.serial, next.search?.status]);
        // The app's list revision changes whenever thread data changes, and once a minute for relative times.
        if (signature === nextSignature && next.revision !== undefined) return;
        if (context !== nextContext) { context = nextContext; expanded.clear(); collapsed.clear(); shown.clear(); }
        if (!next.foldFamilies) collapsed.clear();
        // Shared group tabs and Filters own selection; old List preferences must
        // not retain a second, invisible filter after its navigation is removed.
        pageKey = next.selectedGroup == null ? ALL : "group:" + next.selectedGroup;
        source = threads; options = next; signature = nextSignature;
        paint();
      },
    };
  }
  return {create, derive, levelOf, columnOf, closeOperation, isUnread, needsReply, groupFor, createList, listSections, placementOf, requestOf,
    dismissible, markable, escalates, parentOf, familyActivity, statusMark, sortPins, requestLabels: REQUEST_LABELS};
})();
if (typeof module !== "undefined") module.exports = WorkingSet;
