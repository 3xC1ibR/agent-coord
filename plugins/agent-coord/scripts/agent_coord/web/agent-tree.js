"use strict";

// A full card-and-connector tree. It navigates conversations; it never starts,
// stops, or reparents an agent. Solid lines show supervision; dotted lines show forks.
// A provider's own subagent is a dashed card: it can be read, never addressed.
const AgentTree = (() => {
  const grouping = typeof module !== "undefined" ? require("./thread-groups.js") : threadGrouping;
  const CARD_W = 232, CARD_H = 152, ROW_GAP = 24, INDENT = 28, COLUMN_GAP = 32;
  // A closed agent folds to its provider icon until the user opens its card.
  const COMPACT = 40;
  const size = (compact, id) => compact.has(id) ? {w: COMPACT, h: COMPACT} : {w: CARD_W, h: CARD_H};
  function graph(threads) {
    const nodes = new Map(threads.filter(t => t?.thread_id).map(t => [t.thread_id, t]));
    const parents = new Map(), children = new Map(), relationships = new Map();
    for (const t of nodes.values()) {
      const source = t.forked_from?.thread_id || t.forked_from_thread_id;
      // The current supervisor, not the creator, owns the solid connector.
      const parent = Object.hasOwn(t, "agent_parent_id") ? t.agent_parent_id
        : Object.hasOwn(t, "supervisor_thread_id") ? t.supervisor_thread_id || t.parent?.session_id || source
        : (t.creation_mode === "orchestration" ? t.created_by_thread_id : t.parent?.session_id) || source;
      if (parent && parent !== t.thread_id && nodes.has(parent)) {
        parents.set(t.thread_id, parent);
        relationships.set(t.thread_id, t.native_subagent ? "subagent" : parent === source ? "fork" : "agent");
      }
    }
    // Break corrupt historical cycles deterministically, retaining every node.
    for (const id of [...nodes.keys()].sort()) {
      const seen = new Set([id]);
      let next = parents.get(id);
      while (next && !seen.has(next)) { seen.add(next); next = parents.get(next); }
      if (next) { parents.delete(id); relationships.delete(id); }
    }
    for (const [id, parent] of parents) {
      if (!children.has(parent)) children.set(parent, []);
      children.get(parent).push(id);
    }
    for (const ids of children.values()) ids.sort((a, b) =>
      (nodes.get(a).created_at || 0) - (nodes.get(b).created_at || 0) || a.localeCompare(b));
    function root(id) { while (parents.has(id)) id = parents.get(id); return id; }
    function family(id) {
      const result = [], pending = nodes.has(id) ? [id] : [];
      while (pending.length) {
        const next = pending.pop(); result.push(next);
        pending.push(...(children.get(next) || []).slice().reverse());
      }
      return result;
    }
    // An external conversation is listed only when it is a provider subagent of this family.
    const member = id => nodes.get(id).browser_session !== false || !!nodes.get(id).native_subagent;
    function openDescendants(id) {
      return family(id).filter(child => child !== id && member(child) && nodes.get(child).attention !== "archived");
    }
    function visibleFamily(id, selected, showClosed = false) {
      const ids = family(id), retained = new Set([id, ...openDescendants(id)]);
      // Keep the historical path when a closed conversation is opened directly.
      if (ids.includes(selected)) for (let next = selected; next; next = parents.get(next)) {
        retained.add(next);
        if (next === id) break;
      }
      return ids.filter(child => retained.has(child) || showClosed && member(child));
    }
    return {nodes, parents, children, relationships, root, family, openDescendants, visibleFamily, member};
  }
  function layout(tree, root, collapsed = new Set(), compact = new Set()) {
    if (!tree.nodes.has(root)) return {nodes: [], edges: [], width: 0, height: 0};
    const nodes = [], edges = [], positions = new Map();
    const add = (id, x, y, level, parent = null) => {
      const item = {id, x, y, level, parent, ...size(compact, id)}; nodes.push(item); positions.set(id, item);
      if (parent) edges.push({from: parent, to: id, relationship: tree.relationships.get(id)});
    };
    const first = collapsed.has(root) ? [] : tree.children.get(root) || [];
    // Keep wide sibling groups from becoming a single, endlessly wide row.
    // Each branch retains its own column, with rows sized by the tallest branch.
    const columns = first.length > 3 ? 3 : Math.max(1, first.length);
    let left = 28, rowTop = 28 + CARD_H + 64, bottom = 28 + CARD_H, width = CARD_W + 56;
    for (let index = 0; index < first.length; index++) {
      const id = first[index];
      if (index && index % columns === 0) {
        width = Math.max(width, left - COLUMN_GAP + 28);
        left = 28; rowTop = bottom + 64;
      }
      let y = rowTop, maxDepth = 0, branchWidth = 0;
      const pending = [{id, depth: 0, parent: root}];
      while (pending.length) {
        const item = pending.pop();
        add(item.id, left + item.depth * INDENT, y, item.depth + 2, item.parent);
        maxDepth = Math.max(maxDepth, item.depth);
        branchWidth = Math.max(branchWidth, item.depth * INDENT + size(compact, item.id).w);
        y += size(compact, item.id).h + ROW_GAP;
        if (!collapsed.has(item.id)) for (const child of (tree.children.get(item.id) || []).slice().reverse())
          pending.push({id: child, depth: item.depth + 1, parent: item.id});
      }
      bottom = Math.max(bottom, y - ROW_GAP);
      // A branch of folded closed agents is only as wide as its icons.
      left += branchWidth + COLUMN_GAP;
    }
    if (first.length) width = Math.max(width, left - COLUMN_GAP + 28);
    add(root, (width - CARD_W) / 2, 28, 1);
    nodes.sort((a, b) => a.level === 1 ? -1 : b.level === 1 ? 1 : a.x - b.x || a.y - b.y);
    for (const edge of edges) {
      const a = positions.get(edge.from), b = positions.get(edge.to);
      if (edge.from === root) {
        const x1 = a.x + a.w / 2, y1 = a.y + a.h, x2 = b.x + b.w / 2, y2 = b.y;
        edge.path = first.length > columns
          ? `M${x1},${y1} V${y1 + 16} H14 V${y2 - 32} H${x2} V${y2}`
          : `M${x1},${y1} V${y1 + 32} H${x2} V${y2}`;
      } else {
        const x = b.x - 14, y = b.y + Math.min(24, b.h / 2);
        // The vertical child rail stays to the left of its own card.
        edge.path = `M${x},${a.y + a.h} V${y} H${b.x}`;
      }
    }
    return {nodes, edges, width, height: bottom + 28};
  }
  // The tab dot and this badge share one "needs you" derivation, which honors dismissal.
  const views = () => typeof module !== "undefined" ? require("./views.js").threadViews : threadViews;
  function status(t) {
    if (t.attention === "archived") return {key: "closed", label: "Closed"};
    const value = grouping.status(t);
    // Each card describes its own agent; children escalate on their own cards.
    const needs = views().needsAction(t);
    if (value.key === "running" && !needs) return {key: "running", label: "Running"};
    if (t.response_state === "failed" || t.turn_completion?.status === "failed") return {key: "failed", label: "Failed"};
    if (needs) return {key: "waiting", label: "Needs you"};
    if (t.turn_completion?.status === "interrupted") return {key: "idle", label: "Stopped"};
    if (grouping.phase(t) === "finished") return {key: "done", label: "Done"};
    return {key: "idle", label: "Idle"};
  }
  function duration(t, now = Date.now()) {
    if (!t.turn_started_at) return "";
    const end = status(t).key === "running" ? now / 1000 : t.turn_completion?.completed_at;
    if (!end) return "";
    const seconds = Math.max(0, Math.round(end - t.turn_started_at));
    return seconds >= 60 ? Math.floor(seconds / 60) + "m " + seconds % 60 + "s" : seconds + "s";
  }

  class Panel {
    constructor({document, window, host, onSelect, onMode, onLoadClosed, providerLogo}) {
      Object.assign(this, {document, window, host, onSelect, onMode, onLoadClosed, providerLogo});
      this.views = new Map(); this.cardEls = new Map(); this.mode = "context";
      this.closedCount = 0; this.partialClosed = false;
      this.messages = new Map(); this.lastMessageId = 0;
      const el = this.el = (tag, cls, text) => {
        const n = document.createElement(tag); if (cls) n.className = cls;
        if (text != null) n.textContent = text; return n;
      };
      const button = this.button = (text, label, fn) => {
        const n = el("button", "quiet", text); n.type = "button"; n.setAttribute("aria-label", label); n.title = label; n.onclick = fn; return n;
      };
      this.toolbar = el("div", "agent-tree-toolbar");
      this.summary = el("span", "agent-tree-summary"); this.summary.setAttribute("role", "status");
      this.attention = button("", "Find agent needing attention", () => this.findAttention());
      this.locate = button("Find current", "Locate current conversation", () => {
        for (let p = this.tree.parents.get(this.selected); p; p = this.tree.parents.get(p)) this.view.collapsed.delete(p);
        this.render();
        this.view.scale = 1;
        this.reveal(this.selected);
      });
      this.attention.classList.add("agent-tree-next");
      this.attentionToggle = button("", "Agents needing attention", () => {
        if (this.attentionList.hidden) this.openAttention();
        else this.closeAttention(true);
      });
      this.attentionToggle.setAttribute("aria-expanded", "false");
      this.attentionList = el("div", "agent-tree-requests");
      this.attentionList.hidden = true;
      this.attentionList.id = "agent-tree-requests";
      this.attentionList.setAttribute("role", "group");
      this.attentionList.setAttribute("aria-label", "Agents needing attention");
      this.attentionToggle.setAttribute("aria-controls", this.attentionList.id);
      // Only a change of focus or a new scroll should end deliberate clipping.
      this.attentionList.style.overflowAnchor = "none";
      this.attentionList.addEventListener("focusin", () => { this.attentionAway = false; });
      this.attentionList.addEventListener("scroll", () => {
        const list = this.attentionList, active = this.document.activeElement;
        if (!list.hidden && list.contains(active) && list.scrollTop !== this.attentionOffset) {
          this.attentionOffset = list.scrollTop;
          this.attentionAway = this.attentionAdjustment(active) !== 0;
        }
      });
      const actions = el("div", "agent-tree-attention");
      actions.append(this.attentionToggle, this.attentionList, this.attention);
      this.toolbar.append(this.summary, this.locate, actions);
      this.outsideAttention = e => {
        if (this.attentionList.contains(e.target) || this.attentionToggle.contains(e.target)) return;
        // A press through the open list dismisses it without opening the
        // conversation underneath. Other controls retain their usual actions.
        if (e.type === "pointerdown" && this.viewport.contains(e.target)) {
          e.preventDefault(); e.stopPropagation();
          this.cancelPress = true;
          this.closeAttention(true);
        } else this.closeAttention(e.type === "pointerdown");
      };
      actions.addEventListener("keydown", e => {
        if (this.attentionList.hidden) return;
        if (e.key === "Escape") {
          e.preventDefault(); e.stopPropagation(); this.closeAttention(true);
          return;
        }
        const rows = Array.from(this.attentionList.children), index = rows.indexOf(e.target);
        const targets = {Home: 0, End: rows.length - 1, ArrowDown: Math.min(index + 1, rows.length - 1),
          ArrowUp: Math.max(index - 1, 0)};
        if (Object.hasOwn(targets, e.key)) {
          e.preventDefault(); e.stopPropagation(); rows[targets[e.key]]?.focus();
        }
      });
      // A control can survive a refresh while its destination changes.
      const destination = target => {
        const control = target.closest("button, [role=treeitem]");
        if (!control) return null;
        const card = this.docked && control.closest("[role=treeitem]");
        if (control.dataset.requestId || card) {
          const rect = control.getBoundingClientRect();
          return [control, this.root, control.dataset.requestId || card.dataset.agentId,
            card?.classList.contains("compact"), rect.left, rect.top, rect.width, rect.height];
        }
        return [control, this.root, control === this.attention ? this.nextAttention :
          control === this.locate ? this.selected : control.getAttribute("aria-label")];
      };
      // Only a continuous Space press can activate a docked card on release.
      // Native button clicks and pointer presses have their own destination.
      const cancelSpace = () => { this.cardSpace = null; };
      host.addEventListener("focusout", cancelSpace);
      window.addEventListener?.("blur", cancelSpace);
      const changed = (pressed, target) => {
        const current = destination(target);
        return pressed.some((value, index) => value !== current?.[index]);
      };
      this.validateCardSpace = () => {
        if (!this.cardSpace) return;
        const [card, , id] = this.cardSpace;
        if (!this.docked || this.document.activeElement !== card || this.cardEls.get(id) !== card ||
            changed(this.cardSpace, card)) cancelSpace();
      };
      const remember = e => {
        cancelSpace();
        this.press = destination(e.target);
        this.cancelPress = false;
      };
      host.addEventListener("pointerdown", remember, true);
      host.addEventListener("keydown", e => {
        if (e.key !== " ") cancelSpace();
        if (e.key !== "Enter" && e.key !== " ") return;
        if (e.repeat) { e.preventDefault(); e.stopPropagation(); return; }
        if (this.docked && e.target.dataset.agentId) {
          // Enter activates on keydown. Neither key generates a native click.
          if (e.key === " " && !e.isComposing && this.document.activeElement === e.target)
            this.cardSpace = destination(e.target);
          return;
        }
        if (e.target.dataset.requestId && this.attentionAdjustment(e.target)) {
          e.preventDefault(); e.stopPropagation();
          this.cancelPress = true;
          this.restoreAttentionRow(e.target, false);
          return;
        }
        remember(e);
      }, true);
      const moved = target => {
        const pressed = this.press;
        this.press = null;
        return this.cancelPress || pressed && changed(pressed, target);
      };
      host.addEventListener("keyup", e => {
        if (e.key !== " " || !this.docked || !e.target.dataset.agentId) return;
        e.preventDefault();
        this.validateCardSpace();
        const card = this.cardSpace?.[0];
        cancelSpace();
        if (card === e.target && !e.isComposing) this.activateCard(card.dataset.agentId);
      });
      host.addEventListener("click", e => {
        if (moved(e.target)) {
          e.preventDefault(); e.stopPropagation();
        }
      }, true);
      this.viewport = el("div", "agent-tree-viewport"); this.viewport.tabIndex = 0;
      this.viewport.setAttribute("aria-label", "Agent tree canvas. Drag to pan; use zoom controls to resize.");
      this.scene = el("div", "agent-tree-scene"); this.scene.setAttribute("role", "tree");
      this.scene.setAttribute("aria-label", "Agent conversations");
      this.svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      this.svg.classList.add("agent-tree-connectors"); this.svg.setAttribute("aria-hidden", "true");
      this.messageSvg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      this.messageSvg.classList.add("agent-tree-messages"); this.messageSvg.setAttribute("aria-hidden", "true");
      this.messageStatus = el("span", "sr-only"); this.messageStatus.setAttribute("role", "status");
      this.toolbar.append(this.messageStatus);
      this.scene.append(this.svg, this.messageSvg); this.viewport.append(this.scene);
      this.controls = el("div", "agent-tree-controls");
      this.zoomLabel = el("span", "agent-tree-zoom");
      this.closedToggle = button("", "Show closed agents", () => {
        this.view.showClosed = !this.view.showClosed;
        if (this.view.showClosed && this.partialClosed) this.onLoadClosed?.();
        this.render();
      });
      this.actual = button("100%", "Actual card size", () => this.zoom(1 / this.view.scale));
      this.expand = button("Show all", "Expand every branch", () => {
        this.view.collapsed.clear(); this.render(); this.fit(!this.docked);
      });
      this.controls.append(button("−", "Zoom out", () => this.zoom(.8)), this.zoomLabel,
        button("+", "Zoom in", () => this.zoom(1.25)), button("Fit", "Fit full tree", () => this.fit()),
        this.actual, this.expand, this.closedToggle);
      this.empty = el("p", "agent-tree-empty", "Loading agent tree…");
      host.append(this.toolbar, this.viewport, this.controls, this.empty);
      this.viewport.addEventListener("pointerdown", e => {
        if (e.button !== 0 || e.target.closest("button") || !this.view) return;
        const card = e.target.closest("[role=treeitem]");
        if (card && !this.docked) return;
        this.drag = {pointer: e.pointerId, x: e.clientX, y: e.clientY, left: this.view.x, top: this.view.y};
        if (!card) e.preventDefault();
      });
      this.viewport.addEventListener("pointermove", e => {
        if (this.drag?.pointer !== e.pointerId) return;
        if (!this.drag.moved) {
          if (Math.hypot(e.clientX - this.drag.x, e.clientY - this.drag.y) < 5) return;
          this.drag.moved = this.cancelPress = true;
          this.viewport.setPointerCapture(e.pointerId);
          this.viewport.classList.add("panning");
        }
        this.clippedControl = null;
        Object.assign(this.view, {x: this.drag.left + e.clientX - this.drag.x, y: this.drag.top + e.clientY - this.drag.y, fitted: false});
        this.transform();
      });
      const end = e => {
        if (this.drag?.pointer !== e.pointerId) return;
        this.drag = null;
        this.viewport.classList.remove("panning");
      };
      this.viewport.addEventListener("pointerup", end); this.viewport.addEventListener("pointercancel", end);
      this.viewport.addEventListener("wheel", e => {
        if (!this.view) return; e.preventDefault();
        this.clippedControl = null;
        if (e.ctrlKey || e.metaKey) this.zoom(Math.exp(-e.deltaY * .008));
        else { this.view.x -= e.deltaX; this.view.y -= e.deltaY; this.view.fitted = false; this.transform(); }
      }, {passive: false});
      this.viewport.addEventListener("keydown", e => this.keydown(e));
      this.viewport.addEventListener("focusin", e => {
        if (!this.restoring) this.clippedControl = null;
        const card = e.target.closest("[role=treeitem]");
        if (card && !this.restoring && e.target.matches(":focus-visible")) this.ensureVisible(card.dataset.agentId);
      });
      if (window.ResizeObserver) {
        this.observer = new window.ResizeObserver(() => this.render());
        this.observer.observe(this.viewport);
      }
    }
    setMode(mode) { this.mode = mode === "agents" ? "agents" : "context"; this.onMode?.(this.mode); }
    update(threads, root, selected, options = {}) {
      const changedSelection = this.selected !== selected || this.root !== root;
      this.closedCount = Number.isInteger(options.closedCount) ? options.closedCount : 0;
      this.partialClosed = Boolean(options.partialClosed);
      this.tree = graph(threads); this.root = root; this.selected = selected;
      if (!this.views.has(root)) this.views.set(root, {x: 0, y: 0, scale: 1, collapsed: new Set(), opened: new Set(), fitted: true, fullFit: false});
      this.view = this.views.get(root);
      this.view.opened ||= new Set();
      // A selected agent must stay visible, even when selected outside the tree.
      if (changedSelection) for (let parent = this.tree.parents.get(selected); parent; parent = this.tree.parents.get(parent)) this.view.collapsed.delete(parent);
      this.render();
      if (changedSelection && this.view.fitted && !this.view.fullFit) this.fit(false);
      else if (changedSelection && this.docked && this.view.scale === 1) this.ensureVisible(selected);
    }
    render() {
      if (!this.tree || !this.view) return;
      const active = this.document.activeElement;
      const focused = this.viewport.contains(active) ? active?.closest?.("[role=treeitem]")?.dataset.agentId : null;
      const focusedAction = active?.dataset?.action;
      const control = focused && focusedAction && this.docked;
      // A manually clipped button may drift back into view on a refresh. Do
      // not interpret that as a new focus or pan when the next update arrives.
      const before = control && active !== this.clippedControl && this.controlBounds(active);
      const wasVisible = control ? before?.visible : focused && this.inView(focused);
      const docked = !this.document.body?.classList.contains("mobile-chat");
      if (this.docked !== undefined && this.docked !== docked) {
        this.view.fitted = true;
        this.view.fullFit = !docked;
      }
      this.docked = docked;
      this.host.classList.toggle("agent-map", this.docked);
      this.locate.hidden = !this.docked;
      this.actual.textContent = this.docked ? "Actual size" : "100%";
      this.expand.textContent = this.docked ? "Expand all" : "Show all";
      const family = this.tree.visibleFamily(this.root, this.selected, this.view.showClosed);
      const visible = new Set(family);
      // An open descendant remains reachable when an intermediate supervisor is closed.
      this.visibleTree = graph(family.map(id => {
        let parent = this.tree.parents.get(id);
        while (parent && !visible.has(parent)) parent = this.tree.parents.get(parent);
        return {...this.tree.nodes.get(id), agent_parent_id: parent || null};
      }));
      for (const id of family) if (this.tree.relationships.has(id))
        this.visibleTree.relationships.set(id, this.tree.relationships.get(id));
      const needs = family.filter(id => ["waiting", "failed"].includes(status(this.tree.nodes.get(id)).key));
      this.summary.textContent = grouping.familyLabel(this.tree.openDescendants(this.root).map(id => this.tree.nodes.get(id)));
      const loadedClosed = this.tree.family(this.root).filter(id => id !== this.root &&
        this.tree.member(id) && this.tree.nodes.get(id).attention === "archived").length;
      const closedCount = Math.max(loadedClosed, this.closedCount || 0);
      this.closedToggle.hidden = !closedCount;
      this.closedToggle.textContent = (this.view.showClosed ? "Hide closed" : "Show closed") + " (" + closedCount + ")";
      this.closedToggle.title = (this.view.showClosed ? "Hide" : "Show") + " closed agents";
      this.closedToggle.setAttribute("aria-label", this.closedToggle.title);
      this.closedToggle.setAttribute("aria-pressed", String(!!this.view.showClosed));
      this.attentionIds = needs;
      this.attentionToggle.hidden = !this.docked || needs.length < 2;
      const count = needs.length + " need attention";
      this.attentionToggle.textContent = count;
      this.attentionToggle.setAttribute("aria-label", count);
      this.attentionToggle.title = "List agents needing attention";
      this.nextAttention = needs.length ? needs[(needs.indexOf(this.selected) + 1) % needs.length] : null;
      const next = this.tree.nodes.get(this.nextAttention)?.title || "Untitled agent";
      this.attention.hidden = !needs.length;
      this.attention.textContent = !this.docked ? count :
        (needs.length === 1 ? "1 needs attention  →  " : "→ ") + next;
      this.attention.title = "Find agent needing attention: " + next;
      this.attention.setAttribute("aria-description", this.docked && needs.length > 1 ? "Next: " + next : this.attention.textContent);
      this.locate.title = "Locate " + (this.tree.nodes.get(this.selected)?.title || "current conversation");
      this.empty.hidden = !!family.length; this.viewport.hidden = !family.length;
      this.controls.hidden = !family.length; this.toolbar.hidden = !family.length;
      // Closed agents fold to an icon unless they are the root, selected, or opened by the user.
      this.compact = new Set(family.filter(id => id !== this.root && id !== this.selected &&
        !this.view.opened.has(id) && status(this.tree.nodes.get(id)).key === "closed"));
      const positioned = this.docked ? this.outline() : layout(this.visibleTree, this.root, this.view.collapsed, this.compact);
      if (!this.docked) for (const item of positioned.nodes) this.prepareCard(item);
      this.positioned = positioned;
      const signature = JSON.stringify([this.root, positioned.nodes, positioned.edges]);
      const resized = this.previousBounds?.[0] !== this.viewport.clientWidth ||
        this.previousBounds?.[1] !== this.viewport.clientHeight;
      if (signature !== this.signature) {
        this.clearMessages();
        this.signature = signature;
        this.svg.replaceChildren();
        this.svg.setAttribute("width", positioned.width); this.svg.setAttribute("height", positioned.height);
        this.messageSvg.setAttribute("width", positioned.width); this.messageSvg.setAttribute("height", positioned.height);
        for (const edge of positioned.edges) {
          const path = this.document.createElementNS("http://www.w3.org/2000/svg", "path");
          if (edge.relationship === "fork") path.classList.add("agent-tree-fork");
          path.setAttribute("d", edge.path); this.svg.append(path);
        }
        const visible = new Set(positioned.nodes.map(n => n.id));
        for (const [id, card] of this.cardEls) if (!visible.has(id)) { this.observer?.unobserve(card); card.remove(); this.cardEls.delete(id); }
        let previous = this.messageSvg;
        for (const item of positioned.nodes) {
          const card = this.cardEls.get(item.id);
          if (previous.nextSibling !== card) this.scene.insertBefore?.(card, previous.nextSibling);
          previous = card;
          card.style.left = item.x + "px"; card.style.top = item.y + "px";
          card.setAttribute("aria-level", item.level);
          const siblings = item.parent ? this.visibleTree.children.get(item.parent) : [item.id];
          card.setAttribute("aria-posinset", siblings.indexOf(item.id) + 1); card.setAttribute("aria-setsize", siblings.length);
        }
        this.scene.style.width = positioned.width + "px"; this.scene.style.height = positioned.height + "px";
        if (this.view.fitted) this.fit(this.view.fullFit);
      } else if (this.view.fitted && resized) this.fit(this.view.fullFit);
      this.transform();
      if (focused || (active === this.attention && this.attention.hidden) || (active === this.closedToggle && this.closedToggle.hidden)) {
        const id = this.cardEls.has(focused) ? focused : this.cardEls.has(this.selected) ? this.selected : this.root;
        const card = this.cardEls.get(id);
        if (card && !card.contains(this.document.activeElement)) {
          const action = id === focused && focusedAction && card.querySelector('[data-action="' + focusedAction + '"]');
          this.restoring = true;
          (action || card).focus({preventScroll: true});
          this.restoring = false;
        }
        const current = this.document.activeElement;
        if (control && id === focused && card?.contains(current) && current.dataset.action === focusedAction) {
          this.clippedControl = wasVisible ? null : current;
          if (wasVisible) {
            const after = this.controlBounds(current);
            if (!after.visible) {
              // Restore the old inset on each clipped axis, leaving the other
              // axis alone even when the card itself extends off the canvas.
              if (!after.horizontal) this.view.x += Math.min(before.left, Math.max(0, after.maxLeft)) - after.left;
              if (!after.vertical) this.view.y += Math.min(before.top, Math.max(0, after.maxTop)) - after.top;
              this.transform();
            }
          }
        } else {
          this.clippedControl = null;
          if (card && (id !== focused || wasVisible)) this.ensureVisible(id);
        }
      }
      if (!this.attentionList.hidden) {
        if (this.attentionToggle.hidden || this.attentionRoot !== this.root || !this.viewport.clientHeight)
          this.closeAttention(this.attentionList.contains(active));
        else this.renderAttention();
      }
      if (active === this.attentionToggle && this.attentionToggle.hidden) this.restoreAttentionFocus();
      this.previousBounds = [this.viewport.clientWidth, this.viewport.clientHeight];
    }
    prepareCard(item) {
      let card = this.cardEls.get(item.id);
      if (!card) {
        card = this.el("article", "agent-tree-card"); card.dataset.agentId = item.id; card.setAttribute("role", "treeitem");
        card.onclick = e => {
          if (e.target.closest("button")) return;
          this.activateCard(item.id);
        };
        this.cardEls.set(item.id, card);
        this.scene.append(card);
        this.observer?.observe(card);
      }
      card.style.width = this.docked ? item.w + "px" : "";
      card.classList.toggle("compact", this.compact.has(item.id));
      this.renderCard(item.id);
    }
    // Preorder keeps the arrow-key sequence and the visual sequence identical.
    // Write all widths before reading heights so wrapping costs one layout.
    outline() {
      const nodes = [], edges = [], positions = new Map();
      const available = this.viewport.clientWidth, indent = available < 400 ? 16 : 24;
      const pending = this.visibleTree.nodes.has(this.root) ? [{id: this.root, level: 1, parent: null}] : [];
      let width = available, y = 12;
      while (pending.length) {
        const item = pending.pop();
        item.x = 12 + (item.level - 1) * indent;
        item.w = this.compact.has(item.id) ? 44 : Math.max(196, available - item.x - 12);
        width = Math.max(width, item.x + item.w + 12);
        nodes.push(item);
        this.prepareCard(item);
        if (!this.view.collapsed.has(item.id)) for (const id of (this.visibleTree.children.get(item.id) || []).slice().reverse())
          pending.push({id, level: item.level + 1, parent: item.id});
      }
      for (const item of nodes) {
        item.y = y;
        item.h = this.cardEls.get(item.id).offsetHeight || CARD_H;
        y += item.h + 5;
        positions.set(item.id, item);
        const parent = positions.get(item.parent);
        if (parent) {
          const rail = item.x - indent / 2;
          edges.push({from: item.parent, to: item.id, relationship: this.visibleTree.relationships.get(item.id),
            path: `M${rail},${parent.y + parent.h} V${item.y + 22} H${item.x}`});
        }
      }
      return {nodes, edges, width, height: y};
    }
    controlBounds(control) {
      const view = this.viewport.getBoundingClientRect(), rect = control.getBoundingClientRect();
      const left = rect.left - view.left, top = rect.top - view.top;
      const maxLeft = view.width - rect.width, maxTop = view.height - rect.height;
      const horizontal = left >= -.5 && left <= maxLeft + .5;
      const vertical = top >= -.5 && top <= maxTop + .5;
      return {left, top, maxLeft, maxTop, horizontal, vertical, visible: horizontal && vertical};
    }
    inView(id, bounds = this.previousBounds) {
      const item = this.positioned?.nodes.find(n => n.id === id);
      if (!item || !bounds) return false;
      const {x, y, scale} = this.view;
      return x + item.x * scale >= -.5 && y + item.y * scale >= -.5 &&
        x + (item.x + item.w) * scale <= bounds[0] + .5 && y + (item.y + item.h) * scale <= bounds[1] + .5;
    }
    ensureVisible(id) {
      const bounds = [this.viewport.clientWidth, this.viewport.clientHeight];
      if (bounds.every(Boolean) && !this.inView(id, bounds)) this.reveal(id, false);
    }
    clearMessages() {
      for (const {timer} of this.messages.values()) this.window.clearTimeout(timer);
      this.messages.clear(); this.messageSvg.replaceChildren();
    }
    message({messageId, threadId, recipientId}) {
      if (!Number.isSafeInteger(messageId) || messageId <= this.lastMessageId) return;
      this.lastMessageId = messageId;
      if (!this.positioned || !this.tree.nodes.has(threadId) || !this.tree.nodes.has(recipientId)) return;
      const visible = id => {
        while (id && !this.cardEls.has(id)) id = this.tree.parents.get(id);
        return this.positioned.nodes.find(n => n.id === id);
      };
      const from = visible(threadId), to = visible(recipientId);
      if (!from || !to || from.id === to.id) return;
      const dx = to.x - from.x, dy = to.y - from.y, horizontal = Math.abs(dx) > Math.abs(dy);
      const direction = Math.sign(horizontal ? dx : dy);
      const x1 = from.x + from.w / 2 + (horizontal ? direction * from.w / 2 : 0);
      const y1 = from.y + from.h / 2 + (horizontal ? 0 : direction * from.h / 2);
      const x2 = to.x + to.w / 2 - (horizontal ? direction * to.w / 2 : 0);
      const y2 = to.y + to.h / 2 - (horizontal ? 0 : direction * to.h / 2);
      const bend = Math.max(24, Math.abs(horizontal ? x2 - x1 : y2 - y1) / 2);
      const cx = horizontal ? direction * bend : 0, cy = horizontal ? 0 : direction * bend;
      const d = `M${x1},${y1} C${x1 + cx},${y1 + cy} ${x2 - cx},${y2 - cy} ${x2},${y2}`;
      const svg = (tag, attrs) => {
        const element = this.document.createElementNS("http://www.w3.org/2000/svg", tag);
        for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, value);
        return element;
      };
      const group = svg("g", {class: "agent-tree-message"});
      group.append(svg("path", {d, class: "agent-tree-message-route"}), svg("path", {
        d: "M-8,-4 L0,0 L-8,4", class: "agent-tree-message-arrow",
        transform: `translate(${x2},${y2}) rotate(${horizontal ? direction > 0 ? 0 : 180 : direction > 0 ? 90 : -90})`}));
      if (!this.window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) {
        const dot = svg("circle", {r: 4, cx: x1, cy: y1, class: "agent-tree-message-dot"});
        // animateMotion uses its own origin; the fallback coordinates stay at the sender.
        const motion = svg("animateMotion", {path: d, dur: "1.2s", begin: "indefinite", fill: "freeze"});
        dot.append(motion); group.append(dot); this.messageSvg.append(group);
        if (motion.beginElement) { dot.setAttribute("cx", 0); dot.setAttribute("cy", 0); motion.beginElement(); }
      } else this.messageSvg.append(group);
      const remove = id => {
        const item = this.messages.get(id); if (!item) return;
        this.window.clearTimeout(item.timer); item.group.remove(); this.messages.delete(id);
      };
      if (this.messages.size >= 16) remove(this.messages.keys().next().value);
      const timer = this.window.setTimeout(() => remove(messageId), 1500);
      this.messages.set(messageId, {group, timer});
      this.messageStatus.textContent = (this.tree.nodes.get(threadId).title || "Agent") + " → " +
        (this.tree.nodes.get(recipientId).title || "Agent") + ": message sent";
    }
    renderCard(id) {
      const card = this.cardEls.get(id), t = this.tree.nodes.get(id), value = status(t), kids = this.visibleTree.children.get(id) || [];
      const selected = id === this.selected;
      if (this.compact.has(id)) return this.renderCompact(card, id, t, kids);
      card.title = "";
      card.classList.toggle("selected", selected); card.dataset.status = value.key;
      card.tabIndex = selected || !this.cardEls.has(this.selected) && id === this.root ? 0 : -1;
      const source = this.tree.relationships.get(id) === "fork" ? this.tree.nodes.get(this.tree.parents.get(id)) : null;
      card.setAttribute("aria-selected", String(selected));
      const subagent = !!t.native_subagent;
      card.classList.toggle("agent-tree-subagent", subagent);
      card.setAttribute("aria-label", (t.title || "Agent") + ": " + (subagent ? "Subagent. " : "") + value.label +
        (source ? ". Forked from " + (source.title || "Untitled agent") : ""));
      if (kids.length) card.setAttribute("aria-expanded", String(!this.view.collapsed.has(id)));
      else card.removeAttribute("aria-expanded");
      const summary = (!t.checkpoint_stale && t.checkpoint?.next_actor === "user" && t.checkpoint.next_action)
        || t.checkpoint?.summary || t.original_request
        // A subagent reports to its parent, so its card points to its transcript.
        || (!t.native_subagent ? "No update yet." : t.native_subagent.state === "working"
          ? "Working for its parent conversation." : "Finished. Open it to read its transcript.");
      const modelName = t.model || t.session?.model;
      const model = subagent ? ["Subagent", t.native_subagent.role || t.native_subagent.name, this.docked && modelName].filter(Boolean).join(" · ")
        : modelName || t.client || "Agent";
      const footer = [duration(t), !t.browser_session ? "Read only" : "", t.unread_result ? "Unread reply" : ""].filter(Boolean).join(" · ");
      const opened = value.key === "closed" && this.view.opened.has(id) && id !== this.root;
      const signature = JSON.stringify([this.docked, !!source, t.client, t.title, model, value, summary, footer, kids.length, this.view.collapsed.has(id), opened]);
      if (signature === card.dataset.content) return;
      card.dataset.content = signature;
      const heading = this.el("div", "agent-tree-card-heading"), identity = this.el("div", "agent-tree-identity");
      const logo = this.providerLogo?.(t.client, this.docked ? t.client : null);
      if (logo && !this.docked) identity.append(logo);
      const copy = this.el("div"); const title = this.el("strong", "", t.title || "Untitled agent"); title.title = t.title || "";
      copy.append(title);
      const modelLabel = this.el("span", "agent-tree-model", this.docked && source ? "Fork · " + model : model);
      modelLabel.title = model;
      if (!this.docked) copy.append(modelLabel);
      identity.append(copy);
      heading.append(identity, this.el("span", "agent-tree-status", value.label));
      const task = this.el("p", "agent-tree-task", summary); task.title = summary;
      const foot = this.el("div", "agent-tree-card-footer");
      if (this.docked) {
        if (logo) foot.append(logo);
        else if (t.client && t.client !== model) foot.append(this.el("span", "", t.client));
        foot.append(modelLabel);
        card.setAttribute("aria-description", [summary, t.client, model, footer].filter(Boolean).join(" · "));
      } else card.removeAttribute("aria-description");
      if (footer || !this.docked) foot.append(this.el("span", "", footer));
      const actions = this.docked && (kids.length || opened) ? this.el("div", "agent-tree-card-actions") : foot;
      if (kids.length) {
        const folded = this.view.collapsed.has(id);
        const fold = this.button(this.docked ? (folded ? "▸ " : "▾ ") + kids.length :
          (folded ? "+" : "") + kids.length + (folded ? " ▸" : " ▾"),
          (folded ? "Expand" : "Collapse") + " children of " + (t.title || "agent"),
          () => this.fold(id));
        fold.dataset.action = "fold"; fold.classList.add("agent-tree-fold"); fold.setAttribute("aria-expanded", String(!folded)); actions.append(fold);
      }
      if (opened) {
        const minimize = this.button("Minimize", "Minimize closed agent " + (t.title || "agent"), () => this.minimizeClosed(id));
        minimize.dataset.action = "minimize"; minimize.classList.add("agent-tree-fold"); actions.append(minimize);
      }
      card.replaceChildren(heading, task, foot);
      if (actions !== foot) card.append(actions);
    }
    renderCompact(card, id, t, kids) {
      const title = t.title || "Untitled agent";
      card.removeAttribute("aria-description");
      card.classList.toggle("selected", false); card.dataset.status = "closed";
      card.classList.toggle("agent-tree-subagent", !!t.native_subagent);
      card.tabIndex = -1;
      card.setAttribute("aria-selected", "false");
      // aria-expanded keeps its tree meaning (the children); the label says how to open the card.
      card.setAttribute("aria-label", title + (t.native_subagent ? ": Subagent. Closed." : ": Closed.") + " Press Enter to show its card.");
      if (kids.length) card.setAttribute("aria-expanded", String(!this.view.collapsed.has(id)));
      else card.removeAttribute("aria-expanded");
      card.title = title + (t.native_subagent ? " · Subagent" : "") + " · Closed";
      const signature = JSON.stringify(["compact", t.client, title]);
      if (signature === card.dataset.content) return;
      card.dataset.content = signature;
      const logo = this.providerLogo?.(t.client) || this.el("span", "agent-tree-compact-mark", (title.trim()[0] || "·").toUpperCase());
      card.replaceChildren(logo);
    }
    // Opening a folded closed agent shows its full card in place; Minimize folds it again.
    openClosed(id) {
      this.view.opened.add(id); this.render();
      this.cardEls.get(id)?.focus({preventScroll: true});
    }
    minimizeClosed(id) {
      this.view.opened.delete(id); this.render();
      this.cardEls.get(id)?.focus({preventScroll: true});
    }
    fold(id) {
      if (this.view.collapsed.has(id)) this.view.collapsed.delete(id); else this.view.collapsed.add(id);
      this.render();
    }
    fit(fullFit = true) {
      if (!this.positioned?.width || !this.viewport.clientWidth || !this.viewport.clientHeight) return;
      const {width, height} = this.positioned, w = this.viewport.clientWidth, h = this.viewport.clientHeight;
      this.view.scale = this.docked && !fullFit ? 1 :
        Math.max(fullFit ? 0 : .7, Math.min(1, Math.max(1, w - 24) / width, Math.max(1, h - 24) / height));
      this.view.x = (w - width * this.view.scale) / 2; this.view.y = Math.max(12, (h - height * this.view.scale) / 2);
      if (this.docked && !fullFit) { this.view.x = 0; this.view.y = 0; }
      const selected = this.positioned.nodes.find(item => item.id === this.selected);
      if (!fullFit && selected) {
        const s = this.view.scale, left = this.view.x + selected.x * s, top = this.view.y + selected.y * s;
        if (left < 0 || left + selected.w * s > w) this.view.x = w / 2 - (selected.x + selected.w / 2) * s;
        if (top < 0 || top + selected.h * s > h)
          this.view.y = Math.max(0, (h - selected.h * s) / 2) - selected.y * s;
      }
      this.view.fitted = true; this.view.fullFit = fullFit; this.transform();
    }
    zoom(factor) {
      if (!this.view) return;
      const before = this.view.scale, after = Math.max(Math.min(.15, before), Math.min(2, before * factor));
      const x = this.viewport.clientWidth / 2, y = this.viewport.clientHeight / 2;
      Object.assign(this.view, {scale: after, x: x - (x - this.view.x) * after / before,
        y: y - (y - this.view.y) * after / before, fitted: false});
      this.transform();
    }
    transform() {
      if (!this.view) return;
      this.scene.style.transform = `translate(${this.view.x}px, ${this.view.y}px) scale(${this.view.scale})`;
      this.validateCardSpace();
      this.zoomLabel.textContent = Math.round(this.view.scale * 100) + "%";
    }
    reveal(id, focus = true) {
      const item = this.positioned.nodes.find(n => n.id === id); if (!item) return;
      const w = this.viewport.clientWidth, h = this.viewport.clientHeight, s = this.view.scale;
      // Keep the ancestor rail in place while moving down a branch.
      const x = this.docked && s === 1 && item.x + item.w <= w ? 0 : w / 2 - (item.x + item.w / 2) * s;
      const center = Math.max(0, (h - item.h * s) / 2) - item.y * s;
      const y = this.docked && s === 1 ? Math.min(0, Math.max(h - this.positioned.height, center)) : center;
      Object.assign(this.view, {x, y, fitted: false});
      this.transform();
      if (focus) this.cardEls.get(id)?.focus({preventScroll: true});
    }
    openAttention() {
      if (this.attentionToggle.hidden) return;
      this.attentionRoot = this.root;
      this.attentionList.hidden = false;
      this.attentionToggle.setAttribute("aria-expanded", "true");
      this.renderAttention();
      this.attentionList.scrollTop = this.attentionOffset = 0;
      this.attentionList.children[0]?.focus({preventScroll: true});
      this.document.addEventListener?.("pointerdown", this.outsideAttention, true);
      this.document.addEventListener?.("focusin", this.outsideAttention, true);
    }
    restoreAttentionFocus() {
      const target = !this.attentionToggle.hidden ? this.attentionToggle :
        !this.attention.hidden ? this.attention : this.cardEls.get(this.selected) || this.cardEls.get(this.root);
      target?.focus({preventScroll: true});
    }
    closeAttention(restore = false) {
      this.document.removeEventListener?.("pointerdown", this.outsideAttention, true);
      this.document.removeEventListener?.("focusin", this.outsideAttention, true);
      this.attentionList.hidden = true;
      this.attentionToggle.setAttribute("aria-expanded", "false");
      if (restore) this.restoreAttentionFocus();
    }
    attentionAdjustment(row) {
      const list = this.attentionList, rect = row.getBoundingClientRect();
      const top = rect.top - list.getBoundingClientRect().top - list.clientTop;
      const bottom = top + rect.height - list.clientHeight;
      // If the title alone exceeds the viewport, keep its center reachable.
      if (rect.height > list.clientHeight) {
        const center = top + rect.height / 2;
        return center < 0 || center >= list.clientHeight ? center - list.clientHeight / 2 : 0;
      }
      return top < -.5 ? Math.floor(top) : bottom > .5 ? Math.ceil(bottom) : 0;
    }
    restoreAttentionRow(row, away, offset) {
      const list = this.attentionList;
      this.attentionAway = away;
      if (away) list.scrollTop = offset;
      else {
        const delta = this.attentionAdjustment(row);
        if (delta) list.scrollTop += delta;
      }
      this.attentionOffset = list.scrollTop;
    }
    renderAttention() {
      const list = this.attentionList, active = this.document.activeElement;
      const offset = list.scrollTop, away = this.attentionAway;
      list.style.maxHeight = this.viewport.clientHeight + "px";
      const titles = new Map(), contexts = new Map();
      const entries = this.attentionIds.map(id => {
        const agent = this.tree.nodes.get(id), title = agent.title || "Untitled agent";
        const parent = this.tree.nodes.get(this.tree.parents.get(id));
        const context = parent ? "Under " + (parent.title || "Untitled agent") : "Family root";
        const key = JSON.stringify([title, context]);
        titles.set(title, (titles.get(title) || 0) + 1);
        contexts.set(key, (contexts.get(key) || 0) + 1);
        return {id, title, context, key, reason: status(agent)};
      });
      const signature = JSON.stringify(entries);
      if (signature === this.attentionSignature) {
        if (list.contains(active)) this.restoreAttentionRow(active, away, offset);
        return;
      }
      this.attentionSignature = signature;
      const index = Array.from(list.children).indexOf(active);
      const rows = entries.map(({id, title, context, key, reason}) => {
        const detail = titles.get(title) > 1 ? context + (contexts.get(key) > 1 ? " · " + id : "") : "";
        const row = this.button("", [title, reason.label, detail].filter(Boolean).join(" · "), () => this.findAttention(id));
        row.dataset.requestId = id;
        row.dataset.status = reason.key;
        row.append(this.el("strong", "", title), this.el("span", "", reason.label));
        if (detail) row.append(this.el("small", "", detail));
        return row;
      });
      // Replace changed rows as a unit so a held press cannot acquire a new recipient.
      list.replaceChildren(...rows);
      if (index >= 0) {
        const target = rows.find(row => row.dataset.requestId === active.dataset.requestId) || rows[Math.min(index, rows.length - 1)];
        target.focus({preventScroll: true});
        this.restoreAttentionRow(target, away && target.dataset.requestId === active.dataset.requestId, offset);
      }
    }
    findAttention(id = this.nextAttention) {
      if (!id || !this.attentionIds.includes(id)) return;
      if (!this.attentionList.hidden) this.closeAttention();
      for (let p = this.tree.parents.get(id); p; p = this.tree.parents.get(p)) this.view.collapsed.delete(p);
      this.render();
      if (this.docked) this.view.scale = 1;
      this.reveal(id);
      this.onSelect(id);
    }
    activateCard(id) {
      if (this.compact.has(id)) this.openClosed(id);
      else this.onSelect(id);
    }
    keydown(e) {
      const card = e.target.closest("[role=treeitem]");
      if (!card || e.target.closest("button")) return;
      const id = card.dataset.agentId, order = this.visibleTree.family(this.root).filter(id => this.cardEls.has(id));
      // Full requests can exceed the dock height. Page within the focused
      // conversation without changing the recipient or skipping its footer.
      if (this.docked && (e.key === "PageDown" || e.key === "PageUp") && !e.metaKey && !e.ctrlKey && !e.altKey) {
        const item = this.positioned.nodes.find(row => row.id === id);
        const height = this.viewport.clientHeight, scale = this.view.scale;
        if (item && item.h * scale > height) {
          e.preventDefault();
          const step = height * (e.key === "PageDown" ? -.8 : .8);
          const top = -item.y * scale, bottom = top + height - item.h * scale;
          this.view.y = Math.max(bottom, Math.min(top, this.view.y + step));
          this.view.fitted = false;
          this.transform();
        }
        return;
      }
      let target;
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        if (e.repeat || (this.docked && e.key === " ")) return;
        this.activateCard(id);
        return;
      }
      if (e.key === "ArrowDown") target = order[Math.min(order.length - 1, order.indexOf(id) + 1)];
      if (e.key === "ArrowUp") target = order[Math.max(0, order.indexOf(id) - 1)];
      if (e.key === "Home") target = this.root;
      if (e.key === "End") target = order[order.length - 1];
      if (e.key === "ArrowRight") {
        if (this.view.collapsed.has(id)) this.fold(id); else target = this.visibleTree.children.get(id)?.[0];
      }
      if (e.key === "ArrowLeft") {
        if (this.visibleTree.children.has(id) && !this.view.collapsed.has(id)) this.fold(id);
        else target = this.visibleTree.parents.get(id);
      }
      if (target) this.reveal(target);
      if (["ArrowDown", "ArrowUp", "ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) e.preventDefault();
    }
  }
  function breadcrumb(tree, rootId, selectedId) {
    const resolvedTree = Array.isArray(tree) ? graph(tree) : tree;
    if (!resolvedTree?.nodes?.size) {
      return {visible: false, rootId: null, selectedId: selectedId || null, ids: [], path: [], family: []};
    }
    const root = rootId && resolvedTree.nodes.has(rootId)
      ? rootId
      : selectedId && resolvedTree.nodes.has(selectedId)
        ? resolvedTree.root(selectedId)
        : null;
    if (!root) {
      return {visible: false, rootId: null, selectedId: selectedId || null, ids: [], path: [], family: []};
    }
    const activeId = selectedId && resolvedTree.nodes.has(selectedId) ? selectedId : root;
    const familyIds = resolvedTree.visibleFamily(root, activeId);
    const openDescendantCount = resolvedTree.openDescendants(root).length;
    const depths = new Map([[root, 0]]);
    for (const id of familyIds) {
      if (id === root) continue;
      let d = 0, p = resolvedTree.parents.get(id);
      const seen = new Set([id]);
      while (p && !seen.has(p)) {
        seen.add(p); d++;
        if (p === root) break;
        p = resolvedTree.parents.get(p);
      }
      depths.set(id, d);
    }
    const chain = [];
    const seenChain = new Set();
    for (let cur = activeId; cur && !seenChain.has(cur) && resolvedTree.nodes.has(cur); cur = cur === root ? null : resolvedTree.parents.get(cur)) {
      seenChain.add(cur);
      chain.push(cur);
      if (cur === root) break;
    }
    chain.reverse();
    if (chain[0] !== root && resolvedTree.nodes.has(root)) chain.unshift(root);
    const describe = id => {
      const node = resolvedTree.nodes.get(id);
      const st = status(node);
      return {
        id,
        title: node.title || "Untitled agent",
        status: st,
        relationship: resolvedTree.relationships.get(id) || "root",
        subagent: !!node.native_subagent,
        depth: depths.get(id) || 0,
        selected: id === activeId,
      };
    };
    return {
      visible: openDescendantCount > 0 || activeId !== root,
      openDescendantCount,
      familyLabel: grouping.familyLabel(resolvedTree.openDescendants(root).map(id => resolvedTree.nodes.get(id))),
      rootId: root,
      selectedId: activeId,
      ids: chain,
      path: chain.map(describe),
      family: familyIds.map(describe),
    };
  }

  function renderBreadcrumb({document, container, tree, rootId, selectedId, onSelect}) {
    if (!container || !document) return null;
    const model = breadcrumb(tree, rootId, selectedId);
    if (!model.visible) {
      container.hidden = true;
      if (container.dataset) container.dataset.signature = "";
      container.replaceChildren();
      return model;
    }
    container.hidden = false;
    container.classList?.add("agent-breadcrumb");
    container.setAttribute?.("role", "navigation");
    container.setAttribute?.("aria-label", "Agent family");
    const signature = JSON.stringify([model.rootId, model.selectedId, model.path, model.family, model.openDescendantCount]);
    if (container.dataset?.signature === signature) return model;
    const existingMenu = container.querySelector?.(".agent-breadcrumb-menu");
    const wasOpen = Boolean(existingMenu?.open);
    if (container.dataset) container.dataset.signature = signature;
    const el = (tag, cls, text) => {
      const node = document.createElement(tag);
      if (cls) node.className = cls;
      if (text != null) node.textContent = text;
      return node;
    };
    const parts = [];
    model.path.forEach((step, index) => {
      if (index > 0) {
        const sep = el("span", "agent-breadcrumb-sep", "›");
        sep.setAttribute("aria-hidden", "true");
        parts.push(sep);
      }
      if (index < model.path.length - 1) {
        const btn = el("button", "quiet agent-breadcrumb-item");
        btn.type = "button";
        btn.dataset.agentId = step.id;
        btn.dataset.status = step.status.key;
        btn.setAttribute("aria-label", step.title + " · " + step.status.label);
        btn.title = step.title + " · " + step.status.label;
        const dot = el("span", "agent-breadcrumb-dot");
        dot.dataset.status = step.status.key;
        dot.setAttribute("aria-hidden", "true");
        btn.append(dot, el("span", "agent-breadcrumb-label", step.title));
        btn.onclick = () => onSelect?.(step.id);
        parts.push(btn);
      } else {
        const menu = el("details", "agent-breadcrumb-menu");
        if (wasOpen) { menu.open = true; menu.setAttribute("open", ""); }
        const summary = el("summary", "agent-breadcrumb-current");
        summary.dataset.agentId = step.id;
        summary.dataset.status = step.status.key;
        summary.setAttribute("aria-label", step.title + " · " + step.status.label + " · Switch agent");
        summary.title = step.title + " · " + step.status.label;
        const dot = el("span", "agent-breadcrumb-dot");
        dot.dataset.status = step.status.key;
        dot.setAttribute("aria-hidden", "true");
        const caret = el("span", "agent-breadcrumb-caret", "▾");
        caret.setAttribute("aria-hidden", "true");
        const summaryLabel = model.path.length === 1 ? model.familyLabel : step.title;
        summary.append(dot, el("span", "agent-breadcrumb-label", summaryLabel), caret);
        const list = el("div", "agent-breadcrumb-list");
        list.setAttribute("role", "menu");
        list.setAttribute("aria-label", "Family conversations");
        for (const member of model.family) {
          const option = el("button", "quiet agent-breadcrumb-option");
          option.type = "button";
          option.dataset.agentId = member.id;
          option.dataset.status = member.status.key;
          option.dataset.depth = String(member.depth);
          option.style?.setProperty?.("--agent-breadcrumb-depth", String(member.depth));
          option.setAttribute("role", "menuitemradio");
          option.setAttribute("aria-checked", String(member.selected));
          const mDot = el("span", "agent-breadcrumb-dot");
          mDot.dataset.status = member.status.key;
          mDot.setAttribute("aria-hidden", "true");
          option.append(
            mDot,
            el("span", "agent-breadcrumb-label", member.title),
            el("span", "agent-breadcrumb-state", (member.subagent ? "Subagent · " : "") + member.status.label)
          );
          option.onclick = () => {
            menu.open = false;
            menu.removeAttribute?.("open");
            if (member.id !== model.selectedId) onSelect?.(member.id);
          };
          list.append(option);
        }
        menu.onkeydown = event => {
          if (event.key === "Escape" && menu.open) {
            event.preventDefault?.();
            event.stopPropagation?.();
            menu.open = false;
            menu.removeAttribute?.("open");
            summary.focus?.({preventScroll: true});
          }
        };
        menu.append(summary, list);
        parts.push(menu);
      }
    });
    container.replaceChildren(...parts);
    return model;
  }

  return {graph, layout, status, duration, breadcrumb, renderBreadcrumb, Panel, CARD_W, CARD_H};
})();
if (typeof module !== "undefined") module.exports = AgentTree;
