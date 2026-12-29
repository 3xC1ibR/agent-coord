"use strict";

// The Atlas renderer uses the same filtered inventory as Cards. Geometry and
// gestures are adapted from the approved Atlas design, without mockup fixtures.
const LiveAtlas = (() => {
const geometry = typeof module !== "undefined" ? require("./atlas-layout.js") : AtlasLayout;
const grouping = typeof module !== "undefined" ? require("./thread-groups.js") : threadGrouping;
function fieldFromThreads(threads, {workspace = "all", now = Date.now()} = {}) {
  const ms = value => Number.isFinite(value) ? value * 1000 : 0;
  const ids = new Set(threads.map(t => t.thread_id));
  const agents = threads.map(t => {
    const cp = t.checkpoint || {}, status = grouping.status(t), needs = grouping.awaitsUser(t);
    const phase = grouping.phase(t), next = !t.checkpoint_stale ? {actor: cp.next_actor || "nobody", action: cp.next_action || ""} : {actor: "nobody", action: ""};
    const createdAt = ms(t.created_at), updatedAt = ms(t.updated_at) || createdAt;
    return {id: t.thread_id, title: t.title || "Untitled conversation", client: t.client || "", source: t,
      parentId: t.creation_mode === "orchestration" && ids.has(t.created_by_thread_id) ? t.created_by_thread_id : null,
      phase: phase === "new" ? "starting" : phase,
      status: status.key === "running" ? "working" : status.key === "failed" ? "failed" : needs ? "waiting" : phase === "finished" ? "done" : "idle",
      summary: cp.summary || "", activity: t.last_tool?.label || t.session?.last_tool?.label || null,
      next, ask: needs ? {kind: grouping.reason(t).key, question: next.actor === "user" && next.action || cp.summary || status.label, askedAt: ms(t.attention_since) || updatedAt} : null,
      domain: t.domain || t.scope_cluster || null, domains: [t.domain || t.scope_cluster].filter(Boolean),
      domainSource: t.domain ? t.domain_source || "agent" : t.scope_cluster ? "derived" : "missing",
      group: t.project_name || null, groupId: t.project_id || null, workspace: t.project_cwd || t.cwd || "", attention: t.attention,
      createdAt, updatedAt, history: cp.created_at ? [{phase: cp.phase, at: ms(cp.created_at)}] : [],
      userTurns: 0, pinned: !!t.pinned,
    };
  });
  const byId = new Map(agents.map(a => [a.id, a]));
  // Inventory provenance can outlive parents or contain old cycles. Never let
  // those records trap navigation or place one thread more than once.
  for (const a of agents) {
    const seen = new Set([a.id]); let p = byId.get(a.parentId);
    while (p && !seen.has(p.id)) { seen.add(p.id); p = byId.get(p.parentId); }
    if (p) a.parentId = null;
  }
  const children = id => agents.filter(a => a.parentId === id);
  const descendants = id => { const out = []; for (const a of children(id)) out.push(a, ...descendants(a.id)); return out; };
  const needsUser = a => !!a.ask || a.next?.actor === "user" && !!a.next.action;
  const relativeTime = timestamp => { const minutes = Math.max(0, (now - timestamp) / 60000); return minutes < 1 ? "just now" : minutes < 60 ? Math.round(minutes) + "m ago" : minutes < 1440 ? Math.round(minutes / 60) + "h ago" : Math.round(minutes / 1440) + "d ago"; };
  return {agents, now, workspace, scale: "real", byId: id => byId.get(id) || null, parent: id => byId.get(byId.get(id)?.parentId) || null,
    children, descendants, roots: () => agents.filter(a => !a.parentId), domainsOf: a => a.domains, needsUser,
    asks: () => agents.filter(needsUser).sort((a, b) => grouping.attentionOrder(a.source, b.source)),
    lastActivity: a => a.updatedAt, relativeTime, duration: ms => relativeTime(now - ms).replace(" ago", ""),
    statusLabel: a => grouping.status(a.source).label, impact: () => []};
}
// Previews stay inert, including links and inline code.
function previewText(value) {
  return value.replace(/^\s*(?:\x60{3}[^\n]*|#{1,6}\s+|>\s?)/gm, "")
    .replace(/!?\[([^\]]+)\]\([^)]+\)/g, "$1")
    .replace(/(\*\*|__|~~|\x60)(.+?)\1/g, "$2")
    .replace(/(^|[\s(])([*_])([^\n]+?)\2(?=\s|[.,!?)]|$)/g, "$1$3").trim();
}
function drag(element, {onStart, onMove, onEnd, threshold = 4} = {}) {
  let start, last, moved;
  element.addEventListener("pointerdown", event => {
    if (event.button !== 0 || start) return;
    start = last = {id: event.pointerId, x: event.clientX, y: event.clientY}; moved = false;
    element.setPointerCapture?.(event.pointerId);
  });
  element.addEventListener("pointermove", event => {
    if (!start || start.id !== event.pointerId || !event.buttons) return;
    const dx = event.clientX - start.x, dy = event.clientY - start.y;
    if (!moved && Math.hypot(dx, dy) < threshold) return;
    if (!moved) { moved = true; onStart?.(event); }
    onMove?.({dx, dy, mx: event.clientX - last.x, my: event.clientY - last.y, event});
    last = {x: event.clientX, y: event.clientY};
  });
  const finish = event => { if (!element.isConnected || !start || start.id !== event.pointerId) return; const dragged = moved; start = null; onEnd?.({dragged, event}); };
  element.addEventListener("pointerup", finish); for (const type of ["pointercancel", "lostpointercapture"]) element.addEventListener(type, event => {
    if (start?.id !== event.pointerId || !start) return;
    start = null;
    if (moved && element.isConnected) onEnd?.({dragged: true, event});
  });
}
function create({document, window, storage, onOpen, onInspect, providerLogo, emptyState}) {
  const AtlasLayout = geometry, Mockup = {drag};
  const localStorage = storage;
  const requestAnimationFrame = callback => window.requestAnimationFrame(callback);
  const cancelAnimationFrame = id => window.cancelAnimationFrame(id);
  const matchMedia = query => window.matchMedia(query), performance = window.performance;
  const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
  const AgentField = {el, DOMAINS: [], DOMAIN_LABELS: {}, PROVIDER_NAMES: {}, providerLogo: client => providerLogo?.(client) || el("span", "atlas-provider", client)};
  function savedGrouping() { try { return localStorage?.getItem("agent-coord.atlas-grouping") === "group" ? "group" : "domain"; } catch { return "domain"; } }
  const $ = AgentField.el, NS = "http://www.w3.org/2000/svg";
  const svgEl = (tag, attrs = {}, parent) => { const e = document.createElementNS(NS, tag); for (const [k, v] of Object.entries(attrs)) if (v != null) e.setAttribute(k, v); if (parent) parent.append(e); return e; };
  const MIN = 60000;
  const scenario = "real";
  const layoutKey = workspace => "agent-coord.atlas:v1:" + JSON.stringify([workspace || "all", state.grouping]);
  let storeKey;
  const cameras = new Map();
  let stageRoot;
  const clusterPos = new Map();
  let radial = AtlasLayout.create(), lastDraw = new Map();
  const persist = () => { try { localStorage.setItem(storeKey, JSON.stringify({clusters: Object.fromEntries(clusterPos), radial: radial.snapshot()})); } catch { /* private mode */ } };
  const CANON = {frontend: "web", ui: "web", webui: "web", web: "web", api: "backend", server: "backend", services: "backend", ios: "mobile", phone: "mobile", mobileapp: "mobile", documentation: "docs", writing: "docs", ci: "infra", devops: "infra", tooling: "infra", shipping: "release", deploy: "release", analysis: "research", investigation: "research"};
  const norm = label => label.toLowerCase().replace(/[^a-z0-9/]+/g, "");
  const clusterKey = label => { if (!label) return "∅"; const n = norm(label); return CANON[n] || n; };
  const state = {grouping: savedGrouping(), phasePreview: null, historyExpanded: false, level: 0, focus: null, hub: null, view: null, anim: null, hovered: null, selected: null, highlight: null, panel: "right", labels: "auto", targetScale: null, detailScale: null, fitted: true, fitKey: null};
  let canvas, svg, panel, toolbar, controls, legend, empty, clusters = new Map(), nodeEls = new Map(), currentField = null, drawnScale = 1;
  const W = () => svg.clientWidth || 1000, H = () => svg.clientHeight || 700;
  const targetSize = () => matchMedia("(any-pointer: coarse)").matches ? 44 : 32;
  function action(text, key, handler, style = "") {
    const button = $("button", "btn " + style, text);
    button.type = "button"; button.dataset.control = key;
    button.onclick = () => { if (stageRoot.contains(button)) handler(); };
    return button;
  }
  function focusKey() {
    const active = document.activeElement;
    return active && stageRoot.contains(active) ? active.dataset.control : null;
  }
  // Only the reading pane moves. Native scrollIntoView also scrolls the
  // workspace when its bottom padding or dispatcher bar is in the way.
  function revealInPanel(target, alignStart = false) {
    const body = panel.querySelector(".atlas-scroll");
    if (!body?.contains(target) || !body.getBoundingClientRect) return;
    const pane = body.getBoundingClientRect(), rect = target.getBoundingClientRect();
    if (alignStart || rect.top < pane.top) body.scrollTop += rect.top - pane.top;
    else if (rect.bottom > pane.bottom) body.scrollTop += rect.bottom - pane.bottom;
  }
  function restoreFocus(key, reveal = true) {
    if (!key) return;
    const target = [...stageRoot.querySelectorAll("button,select,g,section,div")].find(e => e.dataset.control === key &&
      (!e.getClientRects || e.getClientRects().length));
    const next = target || toolbar.querySelector("select");
    next?.focus({preventScroll: true});
    if (reveal && next?.tagName.toLowerCase() === "button") revealInPanel(next);
  }
  const viewScale = () => W() / (state.view?.w || 1600);
  const layoutScale = () => state.targetScale || viewScale();
  const px = () => 1 / layoutScale();
  // Use completion time, not heartbeat/tool recency, and fade the whole mark.
  const finishedAt = a => [...(a.history || [])].reverse().find(h => h.phase === "finished")?.at || a.updatedAt;
  const olderFinished = (field, a) => a._band === "finished" && field.now - finishedAt(a) >= AtlasLayout.finishedDensityAge && !a._pinned;
  // Keep an ancestor on the map while any descendant is still visible. Focusing
  // a family reveals its finished members too, so edges never end at empty space.
  const foldedFinished = (field, a) => olderFinished(field, a) && a.id !== state.selected && a.id !== state.highlight
    && !(state.hub && rootOf(a.id)?.id === rootOf(state.hub)?.id)
    && !(state.historyExpanded && clusterOf(a.id)?.key === state.focus)
    && !field.descendants(a.id).some(child => !olderFinished(field, child) || child.id === state.selected || child.id === state.highlight);
  const opacityFor = (field, a) => a._band === "finished"
    ? Math.max(field.descendants(a.id).some(child => !olderFinished(field, child)) ? .65 : 0, AtlasLayout.completedOpacity(field.now - finishedAt(a))) : 1;
  const fillFor = (field, a) => {
    if (field.needsUser(a)) return "var(--warm)";
    if (a._band === "finished") return "var(--muted)";
    if (a.status === "working") return "var(--accent)";
    return a.status === "failed" ? "var(--danger)" : "var(--muted)";
  };
  const sizeFor = (a, far) => far ? Math.min(8, 2.6 + 1.3 * Math.sqrt(a.userTurns || 0)) : Math.min(10, 4 + 1.8 * Math.sqrt(a.userTurns || 0));

  // Symbols belong to a parent, independently of status, domain, position or
  // ordering. Keep assignments across reloads and workspace switches.
  let familySymbols = new Map();
  const symbolPaths = new Map(), symbolCenters = new Map();
  function symbolPath(index) {
    if (symbolPaths.has(index)) return symbolPaths.get(index);
    // Uneven scoops and broad swells make asymmetric ink-like silhouettes.
    // Low-frequency curves keep the identity readable at small sizes without
    // repeating petals, radial symmetry or a finite palette.
    let seed = Math.imul(index + 1, 2654435761) >>> 0;
    const random = () => { seed += 0x6D2B79F5; let t = Math.imul(seed ^ seed >>> 15, 1 | seed); t ^= t + Math.imul(t ^ t >>> 7, 61 | t); return ((t ^ t >>> 14) >>> 0) / 4294967296; };
    const turn = random() * Math.PI * 2, stretch = .66 + random() * .34;
    const shear = (random() - .5) * .42, phase = random() * Math.PI * 2;
    const cuts = Array.from({length: 1 + index % 3}, (_, i) => ({
      angle: turn + i * 2.1 + (random() - .5) * .9,
      width: .28 + random() * .25, depth: .35 + random() * .23,
    }));
    const count = 96;
    const points = Array.from({length: count}, (_, i) => {
      const angle = i / count * Math.PI * 2;
      const scoops = cuts.reduce((sum, cut) => {
        const distance = Math.atan2(Math.sin(angle - cut.angle), Math.cos(angle - cut.angle));
        return sum + cut.depth * Math.exp(-.5 * (distance / cut.width) ** 2);
      }, 0);
      const radius = Math.max(.25, .83 + .16 * Math.cos(2 * angle + phase) + .09 * Math.sin(3 * angle - turn) - scoops);
      const twist = angle + .12 * Math.sin(angle + phase), y = Math.sin(twist) * radius;
      return {x: Math.cos(twist) * radius * stretch + y * shear, y};
    });
    const extent = Math.max(...points.map(p => Math.hypot(p.x, p.y)));
    for (const p of points) { p.x /= extent; p.y /= extent; }
    symbolCenters.set(index, Math.min(.2, ...points.map(p => Math.hypot(p.x, p.y) * .55)));
    const number = n => n.toFixed(5), point = p => `${number(p.x)} ${number(p.y)}`;
    let path = `M${point(points[0])}`;
    for (let i = 0; i < count; i++) {
      const a = points[(i + count - 1) % count], b = points[i], c = points[(i + 1) % count], d = points[(i + 2) % count];
      path += ` C${point({x: b.x + (c.x - a.x) / 6, y: b.y + (c.y - a.y) / 6})} ${point({x: c.x - (d.x - b.x) / 6, y: c.y - (d.y - b.y) / 6})} ${point(c)}`;
    }
    path += " Z"; symbolPaths.set(index, path); return path;
  }
  function assignFamilySymbols(field) {
    const key = `atlas:family-symbols:v1:${field.scale}:${scenario}`;
    try { familySymbols = new Map(JSON.parse(localStorage.getItem(key) || "[]")); } catch { familySymbols = new Map(); }
    const parents = field.agents.filter(a => field.children(a.id).length);
    let next = Math.max(-1, ...familySymbols.values()) + 1;
    for (const a of [...parents].sort((a, b) => a.id.localeCompare(b.id))) if (!familySymbols.has(a.id)) familySymbols.set(a.id, next++);
    try { localStorage.setItem(key, JSON.stringify([...familySymbols])); } catch { /* private mode */ }
  }
  const symbolOwner = a => currentField.children(a.id).length ? a.id : currentField.parent(a.id)?.id;
  function drawSymbol(a, target, radius, panelIcon = false) {
    const owner = symbolOwner(a), index = familySymbols.get(owner), isParent = currentField.children(a.id).length > 0;
    if (index == null) { svgEl("circle", {class: "core", r: radius, style: "fill:" + fillFor(currentField, a)}, target); return; }
    const path = symbolPath(index), attrs = {d: path, "fill-rule": "evenodd", "data-symbol-owner": owner, "data-symbol": index};
    const size = panelIcon && isParent ? radius * 1.25 : radius;
    svgEl("path", {...attrs, class: "core family-core" + (isParent ? " parent-core" : ""), transform: `scale(${size})`, style: "fill:" + fillFor(currentField, a)}, target);
    if (isParent) svgEl("circle", {class: "parent-center", r: size * symbolCenters.get(index)}, target);
    const upstream = isParent && currentField.parent(a.id);
    if (upstream && familySymbols.has(upstream.id)) svgEl("path", {class: "upstream-symbol", d: symbolPath(familySymbols.get(upstream.id)), "fill-rule": "evenodd", transform: `translate(${radius + 3 * (panelIcon ? 1 : px())} ${-radius - 3 * (panelIcon ? 1 : px())}) scale(${radius * .45})`, style: "fill:" + fillFor(currentField, a)}, target);
  }

  const radiusFor = (a, far, k) => {
    const parent = currentField.children(a.id).length > 0, family = symbolOwner(a) != null;
    if (currentField.needsUser(a)) return (parent ? (far ? 9.5 : 11.5) : (far ? 6.5 : 8)) * k;
    const size = far ? (parent ? 8.5 : family ? 5 : a._band === "finished" ? 2.3 : 3.5) : parent ? Math.max(11, sizeFor(a, false)) : family ? Math.max(6, sizeFor(a, false)) : sizeFor(a, false);
    return Math.min(size * k, Math.max(1.5 * k, ((far ? a._overviewSpace : a._space) || Infinity) * .4));
  };

  /* ---------- Clusters ---------- */
  function buildClusters(field) {
    for (const a of field.agents) a.atlasPhase = a.phase;
    const map = new Map();
    const add = (key, a, raw) => { if (!map.has(key)) map.set(key, {key, members: [], raw: new Map(), secondary: new Map()}); const c = map.get(key); c.members.push(a); if (raw) c.raw.set(raw, (c.raw.get(raw) || 0) + 1); return c; };
    const byGroup = state.grouping === "group";
    if (byGroup) {
      for (const a of field.agents) {
        // Keep unassigned children with their root, but honor explicit child groups.
        const owner = a.group ? a : rootOf(a.id), workspace = a.workspace || "";
        const key = owner.group ? "group:" + (owner.groupId || JSON.stringify([workspace, owner.group])) : "ungrouped:" + workspace;
        const c = add(key, a);
        c.label = owner.group || "Ungrouped" + (workspace && (!field.workspace || field.workspace === "all") ? " · " + (workspace.split("/").filter(Boolean).pop() || workspace) : "");
      }
    } else {
      for (const a of field.roots()) { const ds = field.domainsOf(a); const c = add(ds[0] ? clusterKey(ds[0]) : "∅", a, ds[0] || null); if (ds[1]) c.secondary.set(a.id, clusterKey(ds[1])); }
    }
    const odd = c => c.members.length === 1 && c.key !== "∅" && !c.key.includes("/") && !AgentField.DOMAINS.includes(c.key) && scenario !== "none" && c.members.every(a => a.domainSource !== "derived");
    const singles = byGroup ? [] : [...map.values()].filter(odd);
    if (singles.length >= 3) { const other = {key: "other", members: [], raw: new Map(), secondary: new Map(), merged: singles.map(c => c.key)}; for (const c of singles) { map.delete(c.key); other.members.push(...c.members); for (const [r, n] of c.raw) other.raw.set(r, n); } map.set("other", other); }
    for (const c of map.values()) {
      const top = [...c.raw.entries()].sort((x, y) => y[1] - x[1])[0]?.[0];
      const pretty = text => text.includes("/") ? text : text.replace(/\b[a-z]/g, ch => ch.toUpperCase());
      c.derived = !byGroup && c.key !== "∅" && c.members.length > 0 && c.members.every(a => a.domainSource === "derived");
      if (!byGroup) c.label = c.key === "∅" ? "No domain reported" : c.key === "other" ? "Other" : (AgentField.DOMAIN_LABELS[c.key] || (top ? pretty(top) : pretty(c.key)));
      c.aliases = [...new Set([...c.raw.keys()].filter(r => clusterKey(r) === c.key && norm(r) !== norm(c.label) && norm(r) !== c.key))];
      c.source = c.derived ? "from write scope" : c.key === "other" ? c.merged.length + " labels" : c.aliases.length ? "also " + c.aliases.slice(0, 3).join(", ") : "";
      c.roots = [...c.members];
      if (!byGroup) c.members = c.roots.flatMap(a => [a, ...field.descendants(a.id)]);
      c.needs = c.members.filter(field.needsUser).length;
      c.working = c.members.filter(a => a.status === "working").length;
      c.lastActivity = Math.max(...c.members.map(field.lastActivity));
      // Six-hour half-life, with a visible 30% floor after two dormant days.
      const age = Math.max(0, field.now - c.lastActivity);
      c.activity = age >= 48 * 60 * MIN ? .3 : .3 + .7 * Math.pow(2, -age / (6 * 60 * MIN));
      c.positions = radial.place(c.key, c.members, a => rootOf(a.id).id, field.needsUser);
      c.geometry = radial.describe(c.key); c.r = c.geometry.rim;
    }
    return map;
  }
  function placeClusters(map, anchor = null) {
    for (const c of map.values()) c.overviewRadius = 64 + 28 * Math.sqrt(c.members.length);
    const seeded = AtlasLayout.seedCenters([...map.values()].map(c => ({key: c.key, r: Math.max(c.r, c.overviewRadius) * 1.39})), clusterPos);
    const repaired = AtlasLayout.separateCenters([...map.values()].map(c => {
      const scale = Math.max(1, c.overviewRadius / c.r);
      return {key: c.key, bounds: Object.fromEntries(Object.entries(AtlasLayout.bounds(c.geometry)).map(([key, value]) => [key, value * scale]))};
    }), seeded, anchor);
    for (const c of map.values()) {
      const p = repaired.get(c.key), previous = clusterPos.get(c.key);
      if (previous) radial.moveHull(c.key, p.x - previous.x, p.y - previous.y);
      clusterPos.set(c.key, p); c.x = p.x; c.y = p.y;
    }
  }
  function placeMembers(c, field) {
    const positions = radial.place(c.key, c.members, a => rootOf(a.id).id, field.needsUser);
    c.geometry = radial.describe(c.key); c.r = c.geometry.rim; c.bounds = AtlasLayout.bounds(c.geometry);
    for (const a of c.members) {
      const p = positions.get(a.id);
      a._x = c.x + p.x; a._y = c.y + p.y;
      a._home = {x: c.x + p.home.x, y: c.y + p.home.y}; a._ang = p.angle; a._band = p.band; a._family = p.family; a._pinned = p.pinned;
    }
    for (const a of c.members) a._space = Math.min(...c.members.filter(b => b !== a && !foldedFinished(field, b)).map(b => Math.hypot(a._x - b._x, a._y - b._y)));
  }

  function contourPath(c, radius = c.r) {
    return AtlasLayout.contour(c.geometry, radius).map((p, i) => `${i ? "L" : "M"}${c.x + p.x} ${c.y + p.y}`).join(" ") + " Z";
  }
  const blobPath = c => contourPath(c);
  const territoryBounds = c => { const b = c.bounds; return {left: c.x + b.left, right: c.x + b.right, top: c.y + b.top, bottom: c.y + b.bottom}; };
  // Use spare horizontal space between territories, without distorting
  // contours, changing saved centers, or scaling a thread's local offset.
  const overviewX = c => c.x + (c.x - state.overviewOrigin) * (state.overviewStretch - 1);
  const overviewPath = (c, radius = c.r) => AtlasLayout.contour(c.geometry, radius).map((p, i) => `${i ? "L" : "M"}${overviewX(c) + p.x * c.overviewRadius / c.r} ${c.y + p.y * c.overviewRadius / c.r}`).join(" ") + " Z";
  const overviewBounds = c => {
    const b = c.bounds, scale = c.overviewRadius / c.r;
    return {left: overviewX(c) + b.left * scale, right: overviewX(c) + b.right * scale, top: c.y + b.top * scale, bottom: c.y + b.bottom * scale};
  };
  const intersects = (a, b) => a.x < b.x + b.w && a.x + a.w > b.x && a.y < b.y + b.h && a.y + a.h > b.y;
  const textContext = document.createElement("canvas").getContext?.("2d");
  const textWidths = new Map();
  let labelFont;
  function textWidth(text, size, weight = 500) {
    if (!textContext) return text.length * size * .56;
    const key = weight + "/" + size + "/" + text;
    if (!textWidths.has(key)) {
      textContext.font = weight + " " + size + "px " + labelFont;
      textWidths.set(key, textContext.measureText(text).width);
    }
    return textWidths.get(key);
  }
  function domainLabels(list, k, view = state.fitted && !state.focus ? destination : null) {
    const hulls = list.map(overviewBounds);
    const wide = W() > H() * 2;
    const gap = 6 * k, inset = 2 * k;
    const clamp = (v, lo, hi) => Math.max(lo, Math.min(v, hi));
    // Anchor side captions by the edge nearest the territory. A centered
    // caption in a nominal width can look attached to a different contour.
    const entries = list.map((c, index) => {
      const b = hulls[index], rows = 2 + Number(c.needs > 0);
      const count = c.members.length + (c.members.length === 1 ? " thread" : " threads");
      const needs = c.needs ? c.needs + (c.needs === 1 ? " needs you" : " need you") : "";
      const options = [];
      for (const limit of [26, 12]) {
        const lines = [];
        for (let rest = c.label; rest;) {
          const space = rest.lastIndexOf(" ", limit);
          const split = rest.length <= limit ? rest.length : space > 0 ? space : limit;
          lines.push(rest.slice(0, split));
          rest = rest.slice(split).trimStart();
        }
        const w = (Math.max(textWidth(count, 12, 400), textWidth(needs, 12), ...lines.map(line => textWidth(line, 14))) + 4) * k;
        const h = ((rows + lines.length - 1) * 16 + 2) * k;
        const add = (x, y, anchor) => {
          if (view) {
            x = clamp(x, view.x + inset, view.x + view.w - inset - w);
            y = clamp(y, view.y + inset, view.y + view.h - inset - h);
          }
          const distance = hull => Math.hypot(Math.max(0, hull.left - x - w, x - hull.right), Math.max(0, hull.top - y - h, y - hull.bottom));
          const own = distance(b);
          if (own < 3 * k || own > 12 * k || hulls.some(other => other !== b && distance(other) < own + 5 * k)) return;
          options.push({x, y, w, h, anchor, lines, key: c.key, title: c.label, scale: k, rows});
        };
        for (const shift of [0, -.25, .25, -.5, .5, -.75, .75]) {
          const x = overviewX(c) - w / 2 + shift * w, y = c.y - h / 2 + shift * h;
          const sides = () => { add(b.right + gap, y, "start"); add(b.left - w - gap, y, "end"); };
          if (wide) sides();
          add(x, b.top - h - gap, "middle"); add(x, b.bottom + gap, "middle");
          if (!wide) sides();
        }
        if (c.label.length <= 12) break;
      }
      return {index, options};
    });
    // Place constrained territories first. Leave the world positions alone.
    const placed = [];
    for (const {index, options} of entries.sort((a, b) => a.options.length - b.options.length)) {
      const box = options.find(option => !placed.some(other => intersects(option, other)));
      if (box) { placed[index] = box; continue; }
      // At arbitrary zoom a territory can be surrounded on all sides.
      // Search outward for the nearest vacant line without hiding its name.
      const c = list[index], b = hulls[index], rows = 2 + Number(c.needs > 0);
      const w = (Math.max(textWidth(c.label, 14), 76) + 4) * k, h = (rows * 16 + 2) * k;
      const occupied = hulls.map(r => ({x: r.left, y: r.top, w: r.right - r.left, h: r.bottom - r.top})).concat(placed.filter(Boolean));
      let x = overviewX(c) - w / 2, y = b.top - gap - h;
      if (view) x = clamp(x, view.x + inset, view.x + view.w - inset - w);
      const positions = occupied.flatMap(r => [r.y - gap - h, r.y + r.h + gap]);
      positions.sort((a, b) => Math.abs(a - c.y + h / 2) - Math.abs(b - c.y + h / 2));
      for (const top of positions) {
        if (view && (top < view.y || top + h > view.y + view.h)) continue;
        if (occupied.some(other => intersects({x, y: top, w, h}, other))) continue;
        y = top; break;
      }
      placed[index] = {key: c.key, title: c.label, lines: [c.label], x, y, w, h, scale: k, rows, fallback: true};
    }
    return placed;
  }
  function placeOverviewMembers(c) {
    const scale = c.overviewRadius / c.r;
    for (const a of c.members) {
      // Use the same phase geometry as the contours at both zoom levels.
      a._overview = {x: overviewX(c) + (a._x - c.x) * scale, y: c.y + (a._y - c.y) * scale};
    }
    const visible = c.members.filter(a => !foldedFinished(currentField, a));
    for (const a of visible) a._overviewSpace = Math.min(...visible.filter(b => b !== a).map(b => Math.hypot(a._overview.x - b._overview.x, a._overview.y - b._overview.y)));
  }
  function overviewRings(c) {
    const core = c.geometry.bands.find(b => b.name === "needs").outer;
    const work = c.geometry.bands.filter(b => b.name !== "needs" && b.name !== "finished").at(-1)?.outer;
    // Reserve a middle contour even when the domain has no work in progress.
    return [{name: "core", radius: core}, {name: "in-progress", radius: work || (core + c.r) / 2}, {name: "rim", radius: c.r}];
  }
  function phaseRuler(c, k) {
    const x = territoryBounds(c).right + 12 * k;
    const count = c.geometry.bands.filter(band => band.count).length;
    const step = targetSize() * k;
    const center = (territoryBounds(c).top + territoryBounds(c).bottom) / 2;
    let index = 0;

    const rows = c.geometry.bands.map(band => {
      const tickY = c.y - AtlasLayout.radiusAt(c.geometry, -Math.PI / 2, band.outer);
      const labelY = band.count ? center + ((count - 1) / 2 - index++) * step : tickY;

      return {band, tickY, labelY};
    });
    return {x, y: center - count * step / 2, w: 132 * k, h: count * step, rows, step};
  }
  function layout(field) {
    clusters = buildClusters(field); placeClusters(clusters);
    // Enlarge the overview within existing clearances. Never write projected
    // radii back to the layout or change a saved center to make a label fit.
    const list = [...clusters.values()];
    for (const c of list) {
      const nearest = Math.min(...list.filter(other => c !== other).map(other => Math.hypot(c.x - other.x, c.y - other.y)));
      c.overviewRadius = Math.max(c.overviewRadius, Math.min(c.overviewRadius * 1.55, nearest * .33));
      placeMembers(c, field);
    }
    persist();
  }

  /* ---------- Camera ---------- */
  function applyView() {
    if (!state.view) return;
    const v = state.view, detail = state.level > 0 && viewScale() >= (state.detailScale || layoutScale()) * .7;
    svg.setAttribute("viewBox", `${v.x} ${v.y} ${v.w} ${v.h}`);
    svg.dataset.labels = state.labels; svg.dataset.detail = detail ? "on" : "off"; svg.dataset.lineage = svg.dataset.detail;
  }
  let destination;
  function setView(box, animate = true) {
    destination = box;
    const target = box; cancelAnimationFrame(state.anim); state.targetScale = W() / target.w;
    if (!animate || !state.view || matchMedia("(prefers-reduced-motion: reduce)").matches) { state.view = target; applyView(); return; }
    const from = {...state.view}, t0 = performance.now(), dur = 520;
    const step = now => { const p = Math.min(1, (now - t0) / dur), e = 1 - Math.pow(1 - p, 3); state.view = {x: from.x + (target.x - from.x) * e, y: from.y + (target.y - from.y) * e, w: from.w + (target.w - from.w) * e, h: from.h + (target.h - from.h) * e}; applyView(); if (p < 1) state.anim = requestAnimationFrame(step); };
    state.anim = requestAnimationFrame(step);
  }

  function viewFor(list) {
    if (!list.length) return {x: 0, y: 0, w: 1600, h: 1000};
    if (!state.focus) {
      const centers = list.map(c => c.x);
      state.overviewOrigin = (Math.min(...centers) + Math.max(...centers)) / 2;
      // A naturally wide arrangement already uses the available width.
      // Limit the projection to spare space at the natural fit scale.
      const span = Math.max(...centers) - Math.min(...centers);
      const bounds = list.map(overviewBounds);
      const height = Math.max(...bounds.map(b => b.bottom)) - Math.min(...bounds.map(b => b.top));
      const outer = Math.max(...list.map(c => c.overviewRadius)) * 2;
      const available = (W() / H() * height - outer) / Math.max(1, span);
      state.overviewStretch = Math.max(1, Math.min(W() / H(), available));
    }
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const c of list) {
      const b = state.focus === c.key ? territoryBounds(c) : overviewBounds(c);
      x0 = Math.min(x0, b.left); y0 = Math.min(y0, b.top);
      x1 = Math.max(x1, b.right); y1 = Math.max(y1, b.bottom);
      for (const a of c.members.filter(a => a._pinned)) {
        const scale = state.focus === c.key ? 1 : c.overviewRadius / c.r;
        const x = (state.focus ? c.x : overviewX(c)) + (a._x - c.x) * scale, y = c.y + (a._y - c.y) * scale;
        x0 = Math.min(x0, x - 12); y0 = Math.min(y0, y - 12); x1 = Math.max(x1, x + 12); y1 = Math.max(y1, y + 12);
      }
    }
    if (!state.focus) {
      const margin = Math.max(12, targetSize() / 2 - 4);
      const width = W(), height = H();
      let scale = Math.min(2.2, Math.max(80, width - 2 * margin) / Math.max(1, x1 - x0),
        Math.max(80, height - 2 * margin) / Math.max(1, y1 - y0));
      // A single large territory can fill the map in both directions.
      // Reserve additional caption space only when placement requires it.
      let view;
      for (let pass = 0; pass < 6; pass++) {
        view = {x: (x0 + x1 - width / scale) / 2, y: (y0 + y1 - height / scale) / 2, w: width / scale, h: height / scale};
        const captions = domainLabels(list, 1 / scale, view);
        if (captions.every(b => b.x >= view.x && b.y >= view.y && b.x + b.w <= view.x + view.w && b.y + b.h <= view.y + view.h)) break;
        scale *= .87;
      }
      return view;
    }
    const top = 12, bottom = 12;
    const availableHeight = Math.max(80, H() - top - bottom);
    const base = {x0, y0, x1, y1};
    let scale;
    for (let pass = 0; pass < 8; pass++) {
      scale = Math.min(2.2, Math.max(80, W() - 32) / Math.max(1, x1 - x0), availableHeight / Math.max(1, y1 - y0));
      ({x0, y0, x1, y1} = base);
      const rulerBoxes = list.filter(c => state.focus === c.key).map(c => phaseRuler(c, 1 / scale));
      for (const box of rulerBoxes) { x0 = Math.min(x0, box.x); y0 = Math.min(y0, box.y); x1 = Math.max(x1, box.x + box.w); y1 = Math.max(y1, box.y + box.h); }
    }
    scale = Math.min(2.2, Math.max(80, W() - 32) / Math.max(1, x1 - x0), availableHeight / Math.max(1, y1 - y0));
    return {x: (x0 + x1) / 2 - W() / (2 * scale), y: (y0 + y1) / 2 - (top + availableHeight / 2) / scale, w: W() / scale, h: H() / scale};
  }
  const allBounds = () => viewFor([...clusters.values()]);
  function fitAll(animate = true) { state.level = 0; state.focus = null; state.hub = null; state.selected = null; state.highlight = null; state.hovered = null; fitCurrent(animate); }
  function fitCurrent(animate = true) { state.fitted = true; state.fitKey = null; draw(animate); }
  function focusCluster(key, animate = true) { const c = clusters.get(key); if (!c) return; if (state.focus !== key) state.historyExpanded = false; state.level = 1; state.focus = key; state.hub = null; state.selected = null; state.highlight = null; state.hovered = null; fitCurrent(animate); }
  function back() { if (state.level === 2) focusCluster(state.focus); else if (state.level === 1) fitAll(); }
  function clusterOf(id) { for (const c of clusters.values()) if (c.members.some(a => a.id === id)) return c; const p = currentField.parent(id); return p ? clusterOf(p.id) : null; }
  function rootOf(id) { let a = currentField.byId(id); while (a && a.parentId && currentField.byId(a.parentId)) a = currentField.byId(a.parentId); return a; }
  function flyTo(id, returnKey = "preview") {
    const root = rootOf(id), c = clusterOf(id);
    if (!root || !c) return;
    if (state.focus !== c.key) state.historyExpanded = false;
    state.hub = currentField.children(root.id).length ? root.id : null;
    Object.assign(state, {level: state.hub ? 2 : 1, focus: c.key, selected: id, highlight: id, hovered: null});
    fitCurrent();
    panel.querySelector(".atlas-scroll").scrollTop = 0;
    restoreFocus(returnKey);
    onInspect?.(id, nodeEls.get(id));
  }
  function toCanvas(dxPx, dyPx) { const k = state.view.w / W(); return {dx: dxPx * k, dy: dyPx * k}; }
  function zoomDetailAt(x, y) {
    if (state.focus) {
      if (viewScale() >= state.detailScale * .65) return false;
      const previous = clusters.get(state.focus);
      if (previous) state.view.x += overviewX(previous) - previous.x;
      state.level = 0; state.focus = null; state.hub = null; state.selected = null; state.highlight = null; state.hovered = null;
      return true;
    }
    const nearest = [...clusters.values()].sort((a, b) => Math.hypot(x - overviewX(a), y - a.y) / a.overviewRadius - Math.hypot(x - overviewX(b), y - b.y) / b.overviewRadius)[0];
    if (!nearest || Math.hypot(x - overviewX(nearest), y - nearest.y) > nearest.overviewRadius * 1.4
      || nearest.overviewRadius * viewScale() < 150 || viewScale() < (state.overviewScale || 0) * 1.5) return false;
    state.view.x += nearest.x - overviewX(nearest);
    state.level = 1; state.focus = nearest.key; state.detailScale = viewScale(); state.historyExpanded = false;
    return true;
  }

  /* ---------- Rendering ---------- */
  function build(stage) {
    stageRoot = stage; stage.classList.add("live-atlas"); stage.replaceChildren(); stage.dataset.panel = state.panel;
    canvas = $("div", "canvas"); stage.append(canvas);
    svg = svgEl("svg", {class: "atlas", "aria-label": "Domain atlas"}, canvas);
    empty = $("p", "canvas-empty"); empty.hidden = true; canvas.append(empty);
    toolbar = $("div", "toolbar"); canvas.append(toolbar);
    legend = $("div", "legend");
    controls = $("div", "controls"); canvas.append(controls);
    panel = $("aside", "panel"); panel.setAttribute("aria-label", "Agent family and needs you"); stage.append(panel);
    Mockup.drag(svg, {onStart: () => svg.classList.add("dragging"), onMove: ({mx, my}) => { state.fitted = false; const {dx, dy} = toCanvas(mx, my); cancelAnimationFrame(state.anim); state.view = {...state.view, x: state.view.x - dx, y: state.view.y - dy}; applyView(); }, onEnd: ({dragged, event}) => { svg.classList.remove("dragging"); if (!dragged && event.target === svg) back(); }});
    const zoom = (k, fx, fy) => {
      state.fitted = false;
      const v = state.view;
      const limit = Math.max(4000, W() / (state.overviewScale || viewScale()) * 1.2);
      const nw = Math.max(100, Math.min(limit, v.w * k)), nh = v.h * (nw / v.w);
      cancelAnimationFrame(state.anim);
      state.view = {x: v.x + (v.w - nw) * fx, y: v.y + (v.h - nh) * fy, w: nw, h: nh}; state.targetScale = viewScale();
      const changed = zoomDetailAt(v.x + v.w * fx, v.y + v.h * fy);
      const key = focusKey();
      if (changed) { drawToolbar(currentField); drawPanel(currentField); }
      if (currentField && (changed || Math.abs(state.targetScale - drawnScale) / drawnScale > .18)) { drawCanvas(currentField); }
      applyView(); if (key && !focusKey()) restoreFocus(key);
    };
    svg.addEventListener("wheel", e => {
      e.preventDefault();
      const r = svg.getBoundingClientRect();
      zoom(Math.exp(e.deltaY * .0016), (e.clientX - r.left) / r.width, (e.clientY - r.top) / r.height);
    }, {passive: false});
    svg.addEventListener("keydown", e => {
      if (e.ctrlKey || e.metaKey || e.altKey || !["+", "=", "-"].includes(e.key)) return;
      e.preventDefault(); zoom(e.key === "-" ? 1.25 : .8, .5, .5);
    });
    resizeObserver?.observe(svg);
    if (stage.parentElement) resizeObserver?.observe(stage.parentElement);
  }
  function drawToolbar(field) {
    svg.setAttribute("aria-label", state.grouping === "group" ? "Group atlas" : "Domain atlas");
    toolbar.replaceChildren();
    const clustering = $("label", "clustering");
    const clusterSel = $("select"); clusterSel.dataset.control = "grouping"; clusterSel.setAttribute("aria-label", "Cluster by");
    for (const [value, label] of [["domain", "Domain"], ["group", "Group"]]) { const option = $("option", null, label); option.value = value; option.selected = value === state.grouping; clusterSel.append(option); }
    clusterSel.onchange = () => {
      persist(); state.grouping = clusterSel.value;
      try { localStorage?.setItem("agent-coord.atlas-grouping", state.grouping); } catch { /* optional preference */ }
      loadLayout(field); if (state.view) draw(); else fitAll(false);
    };
    clustering.append(clusterSel); toolbar.append(clustering);
    const directory = $("select", "directory");
    directory.dataset.control = "directory"; directory.setAttribute("aria-label", "Locate conversation");
    const prompt = $("option", null, "Find on map"); prompt.value = ""; directory.append(prompt);
    for (const c of clusters.values()) {
      const group = $("optgroup"); group.label = c.label;
      for (const a of c.members) {
        const option = $("option", null, a.title + " · " + a.client + " · " + a.id);
        option.value = a.id; group.append(option);
      }
      directory.append(group);
    }
    directory.onchange = () => flyTo(directory.value);
    const crumb = $("span", "crumb");
    if (field.scale === "real") {
      const projectName = field.workspace && field.workspace !== "all" ? field.workspace.replace(/\/$/, "").split("/").pop() || field.workspace : "All projects";
      crumb.append($("b", null, projectName), $("small", null, field.agents.length + (field.agents.length === 1 ? " thread" : " threads")), $("span", "muted", "›"));
    }
    const all = $("button", null, state.grouping === "group" ? "All groups" : "All domains"); all.dataset.control = "overview"; all.type = "button"; all.onclick = () => fitAll(); crumb.append(all);
    const c = state.focus && clusters.get(state.focus);
    if (c) { crumb.append($("span", "muted", "›")); if (state.level === 2) { const b = $("button", null, c.label); b.dataset.control = "domain"; b.type = "button"; b.onclick = () => focusCluster(c.key); crumb.append(b); } else crumb.append($("b", null, c.label)); if (c.source && state.level === 1) crumb.append($("small", null, c.source)); }
    if (state.level === 2 && field.byId(state.hub)) { const h = field.byId(state.hub); crumb.append($("span", "muted", "›"), $("b", null, h.name || h.title)); }
    toolbar.append(crumb, directory);
    const clusterNoun = state.grouping === "group" ? "group" : "domain";
    const hint = $("span", "hint", state.level === 2 ? "Family highlighted · click to inspect · drag outside to pin · back inside to release · Esc goes back" : state.level === 1 ? "Click to inspect · drag around a contour · drag outside to pin" : `Click a ${clusterNoun} to zoom in · drag a ${clusterNoun} to move it · scroll to zoom`);
    legend.replaceChildren(hint, $("span", null, "Zoom with + or − on the map."));
    const geometry = $("span", null, "Center → rim: checkpoint phases");
    const needs = $("span"); needs.append($("i", "needs-you"), "Needs you");
    const working = $("span"); working.append($("i", "working"), "Running");
    const parent = $("span"), bloom = svgEl("svg", {class: "parent", viewBox: "-1.1 -1.1 2.2 2.2", "aria-hidden": "true"});
    svgEl("path", {d: symbolPath(2), fill: "var(--muted)"}, bloom); svgEl("circle", {class: "parent-center", r: symbolCenters.get(2)}, bloom);
    parent.append(bloom, "Shared form: family · open center: parent");
    const done = $("span", null, "Older finished: included in count · ◆ pinned");
    if (state.level === 0) legend.append($("span", null, "Size: thread count"), $("span", null, "Contours: core · in progress · rim"), needs, working, parent);
    else legend.append(geometry, parent, needs, working, done);
    if (c) {
      const older = c.members.filter(a => olderFinished(field, a));
      if (older.length) {
        const history = $("button", "btn small", state.historyExpanded ? "Fold older finished" : `Show ${older.length} older finished`);
        history.dataset.control = "history"; history.type = "button"; history.onclick = () => { state.historyExpanded = !state.historyExpanded; draw(); }; toolbar.append(history);
      }
    }
    controls.replaceChildren();
    const panelSel = $("select"); for (const [v, l] of [["right", "Panel: right"], ["bottom", "Panel: bottom"]]) { const o = $("option", null, l); o.value = v; o.selected = v === state.panel; panelSel.append(o); }
    panelSel.dataset.control = "dock"; panelSel.setAttribute("aria-label", "Panel position");
    panelSel.onchange = () => { state.panel = panelSel.value; stageRoot.dataset.panel = state.panel; fitCurrent(false); };
    const labelSel = $("select"); for (const [v, l] of [["auto", "Labels: auto"], ["on", "Labels: on"], ["needs", "Labels: needs you"], ["off", "Labels: off"]]) { const o = $("option", null, l); o.value = v; o.selected = v === state.labels; labelSel.append(o); }
    labelSel.dataset.control = "labels"; labelSel.setAttribute("aria-label", "Thread labels");
    labelSel.onchange = () => { state.labels = labelSel.value; resolveLabels(field); applyView(); };
    const fit = $("button", "btn small", "Fit"); fit.dataset.control = "fit"; fit.type = "button"; fit.onclick = () => fitCurrent();
    const reset = $("button", "btn small", "Reset layout"); reset.dataset.control = "reset"; reset.type = "button"; reset.onclick = () => { clusterPos.clear(); radial = AtlasLayout.create(); lastDraw.clear(); fitAll(); };
    controls.append(panelSel, labelSel, fit, reset, action("Map key", "key", () => {
      legend.focus({preventScroll: true}); revealInPanel(legend, true);
    }));
  }
  function drawPanel(field, scroll = panel.querySelector(".atlas-scroll")?.scrollTop || 0) {
    const selected = field.byId(state.selected), asks = field.asks();
    const index = asks.findIndex(a => a.id === state.selected);
    const navigation = $("nav", "review-navigation");
    navigation.setAttribute("aria-label", "Review requests");
    const body = $("div", "atlas-scroll");
    const queue = $("div", "requests");
    panel.replaceChildren(navigation, body);
    const jump = (name, section) => action(name, "jump-" + section, () => {
      const target = body.querySelector("." + section);
      target?.focus({preventScroll: true}); revealInPanel(target, true);
    }, "jump");
    navigation.append(jump("Needs you · " + asks.length, "requests"));
    if (selected) navigation.append(jump("Preview", "atlas-inspector"));
    if (state.hub) navigation.append(jump("Family", "family-panel"));
    if (asks.length) {
      const steps = $("div", "steps");
      for (const direction of [-1, 1]) {
        const key = direction > 0 ? "Next request" : "Previous request";
        const offset = index < 0 && direction < 0 ? 0 : index;
        const next = asks[(offset + direction + asks.length) % asks.length];
        const button = action(direction > 0 ? "→" : "←", key, () => flyTo(next.id, key));
        button.setAttribute("aria-label", key); button.title = key + " · " + next.title;
        steps.append(button);
      }
      navigation.append(steps);
    }
    if (selected) {
      const detail = $("section", "atlas-inspector");
      detail.tabIndex = -1; detail.dataset.control = "preview";
      detail.setAttribute("aria-label", selected.title);
      const heading = $("div", "subject");
      const close = action("×", "close-preview", () => {
        state.selected = state.highlight = null; draw();
        restoreFocus(state.hub ? "member-" + selected.id : "node-" + selected.id);
      });
      close.setAttribute("aria-label", "Close preview"); close.title = "Close preview";
      heading.append($("h2", null, selected.title), close);
      const c = clusterOf(selected.id);
      detail.append(heading, $("p", "muted", [index >= 0 && (index + 1) + " of " + asks.length,
        nodeDoing(selected, field), c?.label, selected.client].filter(Boolean).join(" · ")));
      const question = selected.ask?.question || selected.next.action;
      if (question) detail.append($("p", "question", previewText(question)));
      if (selected.summary && selected.summary !== question) detail.append($("p", null, previewText(selected.summary)));
      if (selected.next.action && selected.next.action !== question) detail.append($("p", null, previewText(selected.next.action)));
      const actions = $("div", "act");
      actions.append(action("Open conversation", "open-" + selected.id, () => onOpen(selected.id), "open"));
      actions.append(action(selected._pinned ? "Return to phase layout" : "Pin freely", "pin-" + selected.id, () => {
        if (selected._pinned) radial.unpin(c.key, selected.id); else radial.pin(c.key, selected.id);
        draw();
      }));
      detail.append(actions); body.append(detail);
    }
    if (state.hub) drawFamilyPanel(field, body);
    queue.tabIndex = -1; queue.dataset.control = "requests";
    queue.setAttribute("role", "region"); queue.setAttribute("aria-label", "Needs you");
    if (selected || state.hub) queue.append($("h2", null, "Needs you · " + asks.length));
    if (!asks.length) queue.append($("p", "calm", "Nothing needs you. Threads move inward when they need your attention. Pinned threads keep their chosen positions."));
    for (const a of asks) {
      const item = $("article", "ask-item" + (state.selected === a.id ? " located" : ""));
      item.dataset.agentId = a.id;
      item.onclick = e => { if (!e.target.closest("button") && !window.getSelection?.()?.toString()) flyTo(a.id); };
      const top = $("div", "top"); top.append($("span", "kind", a.ask ? (a.ask.kind === "failure" ? "failed" : a.ask.kind) : "needs you"), AgentField.providerLogo(a.client, AgentField.PROVIDER_NAMES[a.client]), $("b", null, a.name || a.title), $("small", null, field.relativeTime(a.ask?.askedAt || a.updatedAt)));
      item.append(top);
      const parent = a.parentId && field.byId(a.parentId); const c = clusterOf(a.id);
      item.append($("div", "from", (parent ? "from " + (parent.name || parent.title) + " · " : "") + (c ? c.label : "") + (field.impact(a.id).length ? " · blocks " + field.impact(a.id).length : "")));
      item.append($("div", "q", previewText(a.ask ? a.ask.question : a.next.action)));
      const act = $("div", "act");
      act.append(action("Show on map", "locate-" + a.id, () => flyTo(a.id), "locate"),
        action("Open conversation", "queue-open-" + a.id, () => onOpen(a.id)));
      item.append(act); queue.append(item);
    }
    legend.tabIndex = -1; legend.dataset.control = "legend";
    body.append(queue, legend); body.scrollTop = scroll;
  }
  function drawFamilyPanel(field, body) {
    const root = rootOf(state.hub); if (!root) return;
    const section = $("section", "family-panel"), heading = $("div", "family-heading");
    section.tabIndex = -1; section.dataset.control = "family";
    heading.append($("h2", null, "Agent family"));
    const close = $("button", "btn small quiet", "Close"); close.type = "button";
    close.setAttribute("aria-label", "Close agent family"); close.onclick = () => focusCluster(state.focus);
    heading.append(close); section.append(heading);
    const tree = $("ul", "family-tree"); tree.setAttribute("aria-label", "Parent and child agents");
    const branch = (a, list) => {
      const children = field.children(a.id), item = $("li"), button = $("button", "family-member");
      button.type = "button"; button.dataset.agentId = a.id; button.dataset.control = "member-" + a.id;
      button.setAttribute("aria-current", String(a.id === (state.selected || root.id)));
      const dot = svgEl("svg", {class: "family-symbol", viewBox: "-9 -9 18 18", "aria-hidden": "true"}); drawSymbol(a, dot, 5, true);
      const text = $("span"); text.append($("b", null, a.name || a.title));
      text.append($("small", null, (a.id === root.id ? "Parent" : "Child" + (children.length ? " · also a parent" : "")) + " · " + nodeDoing(a, field)));
      button.append(dot, text); item.append(button); list.append(item);
      button.onclick = () => flyTo(a.id);
      if (children.length) { const nested = $("ul"); item.append(nested); for (const child of children) branch(child, nested); }
    };
    branch(root, tree); section.append(tree, $("p", null, "Lines connect parents and children. Select an agent to inspect its work."));
    body.append(section);
  }
  let rebuilding = false;
  function drawCanvas(field) {
    rebuilding = true;
    state.phasePreview = null;
    svg.replaceChildren(); rebuilding = false; state.hovered = null; nodeEls.clear(); drawnScale = layoutScale();
    empty.hidden = field.agents.length > 0;
    if (emptyState && !empty.hidden) empty.replaceChildren(emptyState());
    else if (!emptyState) empty.textContent = "No threads in this project.";
    empty.classList.toggle("canvas-empty-overview", !!emptyState);
    const gBlobs = svgEl("g", {class: "blobs"}, svg), gGuides = svgEl("g", {class: "guides work-detail"}, svg), gSectors = svgEl("g", {class: "sectors work-detail"}, svg), gTies = svgEl("g", {class: "ties work-detail"}, svg), gOverview = svgEl("g", {class: "overview-nodes"}, svg), gNodes = svgEl("g", {class: "nodes work-detail"}, svg);
    const k = px();
    for (const c of clusters.values()) {
      const focused = state.focus === c.key;
      const g = svgEl("g", {class: "cluster" + (focused ? " focused" : state.level ? " dim" : "") + (c.needs ? " needs" : ""), "data-domain": c.key, "data-activity": c.activity.toFixed(3), "data-threads": c.members.length, style: `--hull-activity:${c.activity}`}, gBlobs);
      const overview = svgEl("g", {class: "overview-hull", role: "button", tabindex: 0,
        "aria-label": `${c.label}. ${c.members.length} threads. ${c.needs ? c.needs + " need you. " : ""}Zoom into ${state.grouping === "group" ? "group" : "domain"}.`}, g);
      svgEl("path", {class: "overview-hit", d: overviewPath(c)}, overview);
      for (const ring of overviewRings(c)) svgEl("path", {class: "overview-contour hull-surface", "data-band": ring.name, "data-radius": ring.radius, d: overviewPath(c, ring.radius)}, overview);
      const title = svgEl("title", {}, overview);
      title.textContent = `${c.label} · ${c.members.length} threads · last activity ${field.relativeTime(c.lastActivity)}`
        + (c.working ? ` · ${c.working} working` : "") + (c.needs ? ` · ${c.needs} need you` : "") + (c.source ? "\n" + c.source : "");
      overview.dataset.control = "hull-" + c.key;
      const activate = () => { focusCluster(c.key); restoreFocus("overview"); };
      overview.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); activate(); } });
      overview.addEventListener("pointerdown", e => e.stopPropagation());
      Mockup.drag(overview, {onMove: ({mx, my}) => {
        if (state.level) return;
        state.fitted = false; const {dx, dy} = toCanvas(mx, my);
        const worldX = dx / state.overviewStretch;
        c.x += worldX; c.y += dy; radial.moveHull(c.key, worldX, dy); clusterPos.set(c.key, {x: c.x, y: c.y}); placeMembers(c, field);
        for (const path of overview.querySelectorAll("path")) path.setAttribute("d", overviewPath(c, Number(path.dataset.radius) || c.r));
        placeOverviewMembers(c);
        for (const a of c.members) nodeEls.get(a.id)?.setAttribute("transform", `translate(${a._overview.x} ${a._overview.y})`);
        const caption = [...svg.querySelectorAll(".overview-caption")].find(el => el.getAttribute("data-domain") === c.key);
        if (caption) for (const el of caption.querySelectorAll("text")) { el.setAttribute("x", +el.getAttribute("x") + dx); el.setAttribute("y", +el.getAttribute("y") + dy); }
      }, onEnd: ({dragged}) => { if (dragged) { placeClusters(clusters, c.key); lastDraw.clear(); persist(); draw(); } else activate(); }});
      placeOverviewMembers(c);
      const overviewNodes = svgEl("g", {class: "overview-threads" + (focused ? " focused" : ""), "data-domain": c.key}, gOverview);
      for (const a of c.members) drawNode(a, field, overviewNodes, {far: true, hubView: false, faded: state.level > 0 && !focused && !field.needsUser(a)});
      if (!focused) continue;
      // Hidden overview marks must not become endpoints for detail lineage.
      for (const a of c.members) nodeEls.delete(a.id);
      const path = svgEl("path", {class: "blob hull-surface work-detail", d: blobPath(c)}, g);
      path.addEventListener("pointerdown", e => e.stopPropagation());
      path.addEventListener("click", () => { if (state.level === 2) focusCluster(c.key); });
      drawBands(c, gGuides, true);
      for (const a of c.members) {
        const sec = c.secondary.get(a.id) && clusters.get(c.secondary.get(a.id));
        if (sec && !foldedFinished(field, a)) {
          const dx = sec.x - a._x, dy = sec.y - a._y, d = Math.hypot(dx, dy) || 1, ex = a._x + dx / d * 54 * k, ey = a._y + dy / d * 54 * k;
          svgEl("line", {class: "tie", x1: a._x, y1: a._y, x2: ex, y2: ey}, gTies);
          const text = svgEl("text", {class: "tie-label", x: ex + 3 * k, y: ey + 3 * k, style: `font-size:${8.5 * k}px`}, gTies); text.textContent = "also " + sec.label + " →";
        }
        drawNode(a, field, gNodes, {far: false, hubView: state.level === 2 && state.hub === a.id, faded: state.level === 2 && rootOf(a.id)?.id !== rootOf(state.hub)?.id && !field.needsUser(a)});
      }
    }
    // Draw captions last so full domain names remain legible beyond their hulls.
    const captions = svgEl("g", {class: "captions"}, svg);
    const captionBoxes = domainLabels([...clusters.values()], k);
    for (const box of captionBoxes) {
      const c = clusters.get(box.key), focused = state.focus === c.key, scale = box.scale;
      const group = svgEl("g", {class: "domain-caption overview-caption" + (focused ? " focused" : state.level ? " dim" : ""), "data-domain": c.key}, captions);
      const anchor = box.anchor || "middle";
      const x = anchor === "start" ? box.x + 2 * scale : anchor === "end" ? box.x + box.w - 2 * scale : box.x + box.w / 2;
      let y = box.y + 13 * scale;
      const line = (text, cls) => {
        const el = svgEl("text", {class: cls, x, y, "text-anchor": anchor, style: `font-size:${(cls === "cluster-label" ? 14 : 12) * scale}px;stroke-width:${3 * scale}px`}, group);
        el.textContent = text; y += 16 * scale;
      };
      for (const title of box.lines) line(title, "cluster-label");
      if (box.rows > 1) line(c.members.length + (c.members.length === 1 ? " thread" : " threads"), "cluster-sub");
      if (box.rows > 2) line(`${c.needs} need${c.needs === 1 ? "s" : ""} you`, "cluster-needs");
      if (focused) {
        const detail = svgEl("g", {class: "domain-caption work-detail", "data-domain": c.key}, captions);
        const label = svgEl("text", {class: "cluster-label", x: c.x, y: c.y - AtlasLayout.radiusAt(c.geometry, -Math.PI / 2) + 20 * k,
          "text-anchor": "middle", style: `font-size:${13 * k}px;stroke-width:${3 * k}px`}, detail);
        label.textContent = box.title;
      }
    }
    resolveLabels(field, captionBoxes);
    drawLineage(state.hovered || state.selected || state.hub);
  }

  function stateClass(a) { return a.status + (currentField.needsUser(a) ? " needs-you" : ""); }
  function nodeDoing(a, field) {
    if (field.needsUser(a)) return "Needs you · " + field.duration(field.now - (a.ask?.askedAt || a.updatedAt));
    const phase = AtlasLayout.labels[a.atlasPhase || a.phase] || "Getting started";
    if (a._band === "finished") return "Finished · " + field.relativeTime(finishedAt(a));
    if (a.status === "working") return phase + (a.activity ? " · " + a.activity : "");
    if (a.status === "blocked" || a.status === "failed") return phase + " · " + field.statusLabel(a);
    return phase + " · " + field.relativeTime(field.lastActivity(a));
  }
  function drawBands(c, layer, focused) {
    const k = px(), names = AtlasLayout.labels;
    const group = svgEl("g", {class: "band-guides", "data-domain": c.key, "data-rim": c.r, "data-center-x": c.x, "data-center-y": c.y}, layer);
    for (const band of c.geometry.bands) {
      svgEl("path", {class: "phase-guide", d: contourPath(c, band.outer), "data-band": band.name, "data-count": band.count}, group);
    }
    if (focused) {
      const ruler = phaseRuler(c, k);
      const key = svgEl("g", {class: "phase-ruler", "data-x": ruler.x, "data-y": ruler.y, "data-width": ruler.w, "data-height": ruler.h}, group);
      svgEl("line", {class: "phase-ruler-line", x1: ruler.x, x2: ruler.x, y1: ruler.y + 10 * k, y2: c.y}, key);
      for (const {band, tickY, labelY} of ruler.rows) {
        svgEl("line", {class: "phase-ruler-line", "data-boundary": band.name, x1: ruler.x - 4 * k, x2: ruler.x + 5 * k, y1: tickY, y2: tickY}, key);
        if (!band.count) continue;
        svgEl("path", {class: "phase-ruler-line", d: `M${ruler.x + 5 * k} ${tickY} L${ruler.x + 10 * k} ${labelY} L${ruler.x + 13 * k} ${labelY}`}, key);
        const entry = svgEl("g", {class: "phase-entry", tabindex: 0, role: "button", "data-band": band.name,
          "aria-label": `Highlight ${band.count} ${names[band.name]} threads in ${c.label}`}, key);
        svgEl("rect", {class: "phase-entry-hit", x: ruler.x + 12 * k, y: labelY - ruler.step / 2, width: ruler.w - 12 * k, height: ruler.step}, entry);
        const label = svgEl("text", {class: "phase-label", x: ruler.x + 17 * k, y: labelY + 3 * k, style: `font-size:${12 * k}px;stroke-width:${3 * k}px`}, entry);
        label.textContent = names[band.name] + " · " + band.count;
        entry.dataset.control = "phase-" + band.name;
        const preview = () => { state.phasePreview = {cluster: c.key, band: band.name}; applyPhasePreview(); };
        const clear = () => { state.phasePreview = null; applyPhasePreview(); };
        entry.addEventListener("pointerenter", preview);
        entry.addEventListener("pointerleave", () => { if (document.activeElement !== entry) clear(); });
        entry.addEventListener("focus", preview);
        entry.addEventListener("blur", () => { if (!entry.matches(":hover")) clear(); });
        entry.addEventListener("pointerdown", e => e.stopPropagation());
        entry.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); preview(); } });
      }
    }
  }

  const phaseMatches = a => state.phasePreview?.cluster === clusterOf(a.id)?.key && state.phasePreview?.band === a._band;
  function applyPhasePreview() {
    if (rebuilding) return;
    const c = state.phasePreview && clusters.get(state.phasePreview.cluster);
    const members = new Set(c?.members.map(a => a.id));
    for (const [id, el] of nodeEls) {
      el.classList.toggle("phase-match", members.has(id) && phaseMatches(currentField.byId(id)));
      el.classList.toggle("phase-muted", members.has(id) && !phaseMatches(currentField.byId(id)));
    }
    for (const el of svg.querySelectorAll(".phase-entry, .phase-guide")) {
      const match = !!c && el.getAttribute("data-band") === state.phasePreview.band;
      el.classList.toggle(el.classList.contains("phase-entry") ? "active" : "phase-match", match);
    }
    drawLineage(state.hovered || state.selected || state.hub);
  }

  function drawLineage(id) {
    const layer = svg.querySelector(".sectors");
    if (!layer || rebuilding) return;
    layer.replaceChildren();
    const selectedRoot = rootOf(id)?.id, k = px();
    const activeFamily = selectedRoot && currentField.children(selectedRoot).length ? selectedRoot : null;
    for (const [nodeId, el] of nodeEls) {
      const a = currentField.byId(nodeId), related = a._family === activeFamily;
      el.classList.toggle("family-active", !!activeFamily && related);
      el.classList.toggle("family-muted", !!activeFamily && !related);
    }
    for (const c of clusters.values()) {
      if (state.focus !== c.key) continue;
      for (const a of c.members) {
        if (a._pinned) {
          svgEl("line", {class: "pin-tether", "data-agent-id": a.id, x1: a._home.x, y1: a._home.y, x2: a._x, y2: a._y}, layer);
          svgEl("circle", {class: "home-ghost", "data-agent-id": a.id, cx: a._home.x, cy: a._home.y, r: 4 * px()}, layer);
        }
        if (state.level === 0 || foldedFinished(currentField, a) && !phaseMatches(a)) continue;
        const parent = currentField.parent(a.id);
        if (!parent || !nodeEls.has(parent.id) || !nodeEls.has(a.id)) continue;
        if (foldedFinished(currentField, parent) && !phaseMatches(parent)) continue;
        const active = a._family === activeFamily, dx = a._x - parent._x, dy = a._y - parent._y, distance = Math.hypot(dx, dy);
        if (distance < .01) continue;
        const start = Math.min(distance * .35, radiusFor(parent, state.level === 0, k) + 4 * k), end = Math.min(distance * .35, radiusFor(a, state.level === 0, k) + 4 * k);
        svgEl("line", {class: "lineage" + (active ? " active" : activeFamily || state.focus && state.focus !== c.key ? " quiet" : ""), "data-parent": parent.id, "data-child": a.id,
          x1: parent._x + dx / distance * start, y1: parent._y + dy / distance * start,
          x2: a._x - dx / distance * end, y2: a._y - dy / distance * end,
          opacity: active ? 1 : Math.max(.5, Math.min(opacityFor(currentField, a), opacityFor(currentField, parent)))}, layer);
      }
    }
  }
  const labelLeft = a => {
    const c = clusterOf(a.id), nearRim = c && Math.hypot(a._x - c.x, a._y - c.y) > AtlasLayout.radiusAt(c.geometry, a._ang) * .7;
    let left = nearRim ? Math.cos(a._ang) >= 0 : Math.cos(a._ang) < -.15;
    if (c && state.focus === c.key) {
      const k = px(), ruler = phaseRuler(c, k), gap = radiusFor(a, false, k) + 7 * k;
      if (a._y + 20 * k > ruler.y && a._y - 12 * k < ruler.y + ruler.h) {
        const textX = a._x + (left ? -gap - 220 * k : gap);
        if (textX < ruler.x + ruler.w && textX + 220 * k > ruler.x - 8 * k) left = a._x < ruler.x + ruler.w / 2;
      }
    }
    return left;
  };
  // Partition overlapping hit discs at their perpendicular bisectors. A
  // neighboring transparent target must never intercept another mark's center.
  function drawHitArea(group, agent, cluster, far, radius) {
    const hit = svgEl("circle", {class: "node-hit", r: radius}, group);
    if ((far ? agent._overviewSpace : agent._space) >= radius * 2) return;
    let polygon = [[-radius, -radius], [radius, -radius], [radius, radius], [-radius, radius]];
    for (const other of cluster.members) {
      if (agent === other || foldedFinished(currentField, other)) continue;
      const dx = far ? other._overview.x - agent._overview.x : other._x - agent._x;
      const dy = far ? other._overview.y - agent._overview.y : other._y - agent._y;
      const distance = dx * dx + dy * dy;
      if (distance >= 4 * radius * radius || !distance) continue;
      const side = ([x, y]) => x * dx + y * dy - distance / 2;
      polygon = polygon.flatMap((p, i) => {
        const q = polygon[(i + 1) % polygon.length], a = side(p), b = side(q);
        const points = a <= 0 ? [p] : [];
        if ((a <= 0) !== (b <= 0)) points.push(p.map((v, j) => v + (q[j] - v) * a / (a - b)));
        return points;
      });
    }
    const percent = value => (50 + value / radius * 50) + "%";
    hit.style.clipPath = "polygon(" + polygon.map(([x, y]) => percent(x) + " " + percent(y)).join(",") + ") fill-box";
  }
  function drawNode(a, field, parent, {far, hubView, faded}) {
    const k = px(), kids = field.children(a.id), c = clusterOf(a.id);
    const x = far ? a._overview.x : a._x, y = far ? a._overview.y : a._y;
    const parentAgent = field.parent(a.id), relationship = (kids.length ? ". Parent agent" : "") + (parentAgent ? ". Child of " + (parentAgent.name || parentAgent.title) : "");
    const g = svgEl("g", {"data-agent-id": a.id, "data-band": a._band, "data-family": a._family, style: `--node-opacity:${opacityFor(field, a)}`, tabindex: 0, role: "button", "aria-label": a.title + relationship + ". " + nodeDoing(a, field) + (a._pinned ? ". Pinned freely" : ""), class: "node " + stateClass(a) + (far && !field.needsUser(a) ? " overview-quiet" : "") + (a._pinned ? " pinned" : "") + (state.highlight === a.id ? " highlight" : "") + (state.selected === a.id ? " peeked" : "") + (faded ? " faded" : ""), transform: `translate(${x} ${y})`}, parent);
    g.classList.toggle("folded-finished", foldedFinished(field, a));
    const previous = !far && lastDraw.get(a.id), now = performance.now();
    let motion = previous?.motion;
    if (previous && !a._pinned && Math.hypot(previous.x - a._x, previous.y - a._y) > 0.01) motion = {from: previous, at: now};
    if (motion && now - motion.at < 650 && !matchMedia("(prefers-reduced-motion: reduce)").matches) {
      const progress = (now - motion.at) / 650, eased = 1 - (1 - progress) ** 3;
      const x = motion.from.x + (a._x - motion.from.x) * eased, y = motion.from.y + (a._y - motion.from.y) * eased;
      g.animate([{transform: `translate(${x}px, ${y}px)`}, {transform: `translate(${a._x}px, ${a._y}px)`}], {duration: 650 * (1 - progress), easing: "cubic-bezier(.2,.7,.2,1)"});
    } else motion = null;
    if (!far) lastDraw.set(a.id, {x: a._x, y: a._y, band: a._band, pinned: a._pinned, motion});
    const r = radiusFor(a, far, k);
    drawHitArea(g, a, c, far, targetSize() * k / 2);
    if (a.status === "working" && a._band !== "finished") svgEl("circle", {class: "halo", r: r + 3 * k}, g);
    svgEl("circle", {class: "mark", r: r + 5 * k}, g);
    svgEl("circle", {class: "ring", r: r + 3 * k}, g);
    svgEl("circle", {class: "state", r: r + 2 * k}, g);
    drawSymbol(a, g, r);
    if (a._pinned) { const pin = svgEl("text", {class: "pin-mark", x: r + 2 * k, y: -r, style: `font-size:${9 * k}px`}, g); pin.textContent = "◆"; }
    const doing = nodeDoing(a, field);
    const title = svgEl("title", {}, g); title.textContent = a.title + "\n" + doing + "\n" + "last activity " + field.relativeTime(field.lastActivity(a)) + " · started " + new Date(a.createdAt).toLocaleDateString() + (parentAgent ? "\nFrom " + (parentAgent.name || parentAgent.title) : "") + (kids.length ? "\n" + kids.length + " children" : "") + (a._pinned ? "\nPinned freely: position overrides phase" : "") + (a.domains?.length ? "\nReported domain: " + a.domains.join(", ") : "") + (a.workspace ? "\n" + a.workspace : "");
    const left = far ? Math.cos(a._ang) < 0 : labelLeft(a), lx = (r + 7 * k) * (left ? -1 : 1), anchor = left ? "end" : "start";
    const label = svgEl("text", {class: "node-label" + (hubView ? " hub-label" : ""), x: lx, y: 3.5 * k, "text-anchor": anchor, style: `font-size:${12 * k}px`}, g);
    const name = a.name || a.title; label.textContent = name.slice(0, 28) + (name.length > 28 ? "…" : "");
    const detail = svgEl("text", {class: "node-doing", x: lx, y: 18 * k, "text-anchor": anchor, style: `font-size:${12 * k}px`}, g); detail.textContent = doing.slice(0, 34) + (doing.length > 34 ? "…" : "");
    g.addEventListener("pointerdown", e => e.stopPropagation());
    g.addEventListener("pointerenter", () => { state.hovered = a.id; drawLineage(a.id); });
    g.addEventListener("focus", () => drawLineage(a.id));
    g.addEventListener("blur", () => drawLineage(state.selected || state.hub));
    g.addEventListener("pointerleave", () => { state.hovered = null; drawLineage(state.selected || state.hub); });
    g.dataset.control = "node-" + a.id;
    const activate = () => flyTo(a.id);
    g.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); activate(); } });
    if (far) { g.addEventListener("click", activate); nodeEls.set(a.id, g); return; }
    let pointerPosition;
    Mockup.drag(g, {onStart: () => { pointerPosition = {x: a._x, y: a._y}; }, onMove: ({mx, my}) => {
      state.fitted = false;
      const {dx, dy} = toCanvas(mx, my); pointerPosition.x += dx; pointerPosition.y += dy;
      radial.drag(c.key, a.id, pointerPosition.x - c.x, pointerPosition.y - c.y);
      placeMembers(c, field);
      for (const member of c.members) {
        const el = nodeEls.get(member.id); if (el) { el.getAnimations().forEach(animation => animation.cancel()); el.setAttribute("transform", `translate(${member._x} ${member._y})`); }
      }
      drawLineage(a.id);
    }, onEnd: ({dragged}) => { if (dragged) { state.selected = state.highlight = a.id; lastDraw.clear(); draw(); } else activate(); }});
    nodeEls.set(a.id, g);
  }
  function resolveLabels(field, captionBoxes) {
    const k = px(), prominent = new Set(), boxes = [];
    const focused = clusters.get(state.focus);
    const visible = focused ? focused.members : field.agents;
    const position = a => focused ? {x: a._x, y: a._y} : a._overview;
    if (focused) {
      boxes.push(phaseRuler(focused, k));
      boxes.push({x: focused.x - 100 * k, y: focused.y - AtlasLayout.radiusAt(focused.geometry, -Math.PI / 2), w: 200 * k, h: 26 * k});
    } else boxes.push(...(captionBoxes || domainLabels([...clusters.values()], k)));
    for (const a of visible) {
      if (foldedFinished(field, a)) continue;
      const p = position(a), r = radiusFor(a, !focused, k) + 4 * k;
      boxes.push({x: p.x - r, y: p.y - r, w: r * 2, h: r * 2});
    }
    const bounds = state.fitted ? destination : state.view;
    if (state.focus) {
      const c = clusters.get(state.focus);
      for (const a of [...(c?.members || [])].filter(a => !field.needsUser(a) && a._band !== "finished").sort((a, b) => (b.userTurns || 0) - (a.userTurns || 0) || a.id.localeCompare(b.id)).slice(0, 3)) prominent.add(a.id);
    }
    const ordered = [...visible].sort((a, b) => Number(b.id === state.selected) - Number(a.id === state.selected) || Number(field.needsUser(b)) - Number(field.needsUser(a)) || (b.userTurns || 0) - (a.userTurns || 0));
    for (const a of ordered) {
      const el = nodeEls.get(a.id); if (!el || foldedFinished(field, a)) continue;
      const essential = (state.level > 0 && field.needsUser(a)) || a.id === state.selected || a.id === state.highlight;
      const inFamily = state.hub && a._family === rootOf(state.hub)?.id;
      const eligible = essential || inFamily || (state.focus === clusterOf(a.id)?.key && field.children(a.id).length > 0) || prominent.has(a.id);
      el.classList.toggle("auto-label", eligible); el.classList.toggle("label-hidden", false);
      if (!(state.labels === "on" || state.labels === "auto" && eligible || state.labels === "needs" && field.needsUser(a))) continue;
      const p = position(a), gap = radiusFor(a, !focused, k) + 8 * k;
      const label = el.querySelector(".node-label"), doing = el.querySelector(".node-doing");
      const selected = state.selected === a.id;
      const w = (Math.max(textWidth(label.textContent, 12), selected ? textWidth(doing.textContent, 12, 400) : 0) + 6) * k;
      let placed = false;
      for (const offset of [0, -16, 16, -32, 32]) {
        for (const left of [labelLeft(a), !labelLeft(a)]) {
          const x = p.x + (left ? -gap - w : gap), y = p.y + (offset - 11) * k;
          const box = {x: x - 2 * k, y: y - 2 * k, w: w + 4 * k, h: (selected ? 36 : 21) * k};
          if (x < bounds.x || x + w > bounds.x + bounds.w || y < bounds.y || y + box.h > bounds.y + bounds.h ||
              boxes.some(other => intersects(box, other))) continue;
          boxes.push(box);
          for (const text of [label, doing]) {
            text.setAttribute("text-anchor", left ? "end" : "start");
            text.setAttribute("x", left ? -gap : gap);
            text.setAttribute("y", (offset + (text === label ? 3.5 : 18)) * k);
          }
          placed = true; break;
        }
        if (placed) break;
      }
      el.classList.toggle("label-hidden", !placed);
    }
  }
  let draw = () => {};
  function loadLayout(field) {
    if (storeKey && state.view) cameras.set(storeKey, Object.fromEntries(["level", "focus", "hub", "view", "targetScale", "detailScale", "overviewScale", "overviewStretch", "overviewOrigin", "fitted", "fitKey", "historyExpanded", "selected", "highlight"].map(key => [key, state[key]])));
    cancelAnimationFrame(state.anim);
    Object.assign(state, {phasePreview: null, historyExpanded: false, level: 0, focus: null, hub: null, view: null, overviewScale: null, overviewOrigin: 0, overviewStretch: 1, highlight: null, hovered: null, selected: null, targetScale: null, detailScale: null, fitted: true, fitKey: null});
    storeKey = layoutKey(field.workspace);
    let positions = {}; try { positions = JSON.parse(localStorage.getItem(storeKey) || "{}") || {}; } catch { /* private mode */ }
    clusterPos.clear(); lastDraw.clear();
    try { radial = AtlasLayout.create(positions.radial || {}); } catch { radial = AtlasLayout.create(); }
    for (const [key, value] of Object.entries(positions.clusters || {})) clusterPos.set(key, value);
    if (cameras.has(storeKey)) Object.assign(state, cameras.get(storeKey));
    destination = state.view;
  }
  function render(field, stage) {
    const changed = !currentField || currentField.workspace !== field.workspace;
    if (changed) loadLayout(field);
    currentField = field; assignFamilySymbols(field);
    AgentField.DOMAINS = [...new Set(field.agents.flatMap(a => a.domains).map(clusterKey))];
    if (!svg || !svg.isConnected) build(stage);

    draw = (animate = lastDraw.size > 0) => {
      const key = focusKey();
      const reading = panel.querySelector(".atlas-scroll");
      const scroll = reading?.scrollTop || 0;
      const active = document.activeElement;
      const pane = reading?.getBoundingClientRect?.(), rect = active?.getBoundingClientRect?.();
      const reveal = !pane || !rect || rect.bottom > pane.top && rect.top < pane.bottom;
      layout(field);
      if (state.selected && !field.byId(state.selected)) state.highlight = state.selected = null;
      if (state.selected) {
        const root = rootOf(state.selected);
        state.hub = field.children(root.id).length ? root.id : null;
        state.level = state.hub ? 2 : 1;
      } else if (state.hub && (!field.byId(state.hub) || !field.children(state.hub).length)) state.hub = null;
      if (state.selected && state.focus !== clusterOf(state.selected)?.key) {
        state.focus = clusterOf(state.selected)?.key; state.fitted = true;
      }
      if (state.level === 2 && !state.hub) state.level = 1;
      if (state.focus && !clusters.has(state.focus)) Object.assign(state, {level: 0, focus: null, hub: null, fitted: true, fitKey: null});
      textWidths.clear();
      if (textContext) labelFont = window.getComputedStyle(svg).getPropertyValue("--font-sans").trim();
      drawToolbar(field);
      // If a phase ruler needs more room, extend the workspace vertically
      // instead of shrinking its targets or covering the reading pane.
      const bands = clusters.get(state.focus)?.geometry.bands.filter(b => b.count).length || 0;
      const singleRow = toolbar.offsetTop === controls.offsetTop;
      const toolbarHeight = singleRow ? Math.max(toolbar.offsetHeight, controls.offsetHeight) : toolbar.offsetHeight + controls.offsetHeight;
      const mapMinimum = Math.max(156, bands * targetSize() + 28);
      const bottom = state.panel === "bottom";
      const panelMinimum = bottom ? (singleRow ? 104 : 164) : 0;
      stageRoot.style.setProperty?.("--atlas-map-minimum", (toolbarHeight + mapMinimum) + "px");
      stageRoot.style.minHeight = (toolbarHeight + mapMinimum + panelMinimum + 2) + "px";
      if (state.fitted) {
        const box = state.focus && clusters.has(state.focus) ? viewFor([clusters.get(state.focus)]) : allBounds(), key = JSON.stringify(box);
        if (key !== state.fitKey) { state.fitKey = key; state.detailScale = state.level > 0 ? W() / box.w : null; if (!state.level) state.overviewScale = W() / box.w; setView(box, animate); }
      }
      drawCanvas(field); drawPanel(field, scroll); applyView(); restoreFocus(key, reveal);
    };
    draw();
  }

  const resize = () => {
    if (!stageRoot?.isConnected || !stageRoot.clientWidth || stageRoot.hidden || !currentField) return;
    const parent = stageRoot.parentElement;
    if (parent) {
      const available = parent.getBoundingClientRect().bottom - stageRoot.getBoundingClientRect().top - parent.scrollTop;
      stageRoot.style.height = Math.max(260, Math.floor(available) - 4) + "px";
    }
    if (state.fitted) fitCurrent(false);
    else {
      const v = state.view, height = v.w * H() / W();
      setView({...v, y: v.y + (v.h - height) / 2, h: height}, false);
      draw(false);
    }
  };
  const resizeObserver = window.ResizeObserver ? new window.ResizeObserver(resize) : null;
  const escape = e => { if (e.key === "Escape" && stageRoot?.contains(document.activeElement) && state.level > 0) { e.preventDefault(); e.stopPropagation(); back(); } };
  document.addEventListener("keydown", escape);
  return {
    render(threads, stage, {workspace = "all", now = Date.now()} = {}) {
      const field = fieldFromThreads(threads, {workspace, now});
      render(field, stage);
    },
    focusThread: flyTo,
    destroy() { resizeObserver?.disconnect(); document.removeEventListener("keydown", escape); cancelAnimationFrame(state.anim); persist(); stageRoot?.replaceChildren(); },
  };
}
return {create, fieldFromThreads};
})();
if (typeof module !== "undefined") module.exports = LiveAtlas;
