"use strict";

// The Atlas renderer uses the same filtered inventory as List. Geometry and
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
  const branches = new Map();
  for (const a of agents) if (a.parentId) {
    if (!branches.has(a.parentId)) branches.set(a.parentId, []);
    branches.get(a.parentId).push(a);
  }
  const children = id => branches.get(id) || [];
  const descendants = id => { const out = []; for (const a of children(id)) out.push(a, ...descendants(a.id)); return out; };
  const needsUser = a => !!a.ask || a.next?.actor === "user" && !!a.next.action;
  const relativeTime = timestamp => { const minutes = Math.max(0, (now - timestamp) / 60000); return minutes < 1 ? "just now" : minutes < 60 ? Math.round(minutes) + "m ago" : minutes < 1440 ? Math.round(minutes / 60) + "h ago" : Math.round(minutes / 1440) + "d ago"; };
  return {agents, now, workspace, scale: "real", byId: id => byId.get(id) || null, parent: id => byId.get(byId.get(id)?.parentId) || null,
    children, descendants, roots: () => agents.filter(a => !a.parentId), domainsOf: a => a.domains, needsUser,
    asks: () => agents.filter(needsUser).sort((a, b) => grouping.attentionOrder(a.source, b.source)),
    lastActivity: a => a.updatedAt, relativeTime, duration: ms => relativeTime(now - ms).replace(" ago", ""),
    statusLabel: a => grouping.status(a.source).label, impact: () => []};
}
function drag(element, {onStart, onMove, onEnd, threshold = 4} = {}) {
  let start, last, moved;
  element.addEventListener("pointerdown", event => {
    if (event.button !== 0 || event.isPrimary === false) return;
    start = last = {x: event.clientX, y: event.clientY}; moved = false;
    element.setPointerCapture?.(event.pointerId);
  });
  element.addEventListener("pointermove", event => {
    if (!start || event.isPrimary === false || !event.buttons) return;
    const dx = event.clientX - start.x, dy = event.clientY - start.y;
    if (!moved && Math.hypot(dx, dy) < threshold) return;
    if (!moved) { moved = true; onStart?.(event); }
    onMove?.({dx, dy, mx: event.clientX - last.x, my: event.clientY - last.y, event});
    last = {x: event.clientX, y: event.clientY};
  });
  const finish = event => { if (!start || event.isPrimary === false) return; const dragged = moved; start = null; onEnd?.({dragged, event}); };
  element.addEventListener("pointerup", finish); element.addEventListener("pointercancel", event => { if (start && moved) finish(event); else start = null; });
}
function create({document, window, storage, onOpen, onInspect, providerLogo, emptyState}) {
  const AtlasLayout = geometry;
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
  const clusterKey = label => { if (!label) return "∅"; const n = norm(label); return Object.hasOwn(CANON, n) ? CANON[n] : n || label.toLowerCase(); };
  const territoryByAgent = new Map();
  const markdown = typeof module !== "undefined" ? require("./markdown.js") : globalThis.messageMarkdown;
  const preview = text => {
    // Preserve list order, line breaks and code verbatim. The shared Markdown
    // parser handles inline links, escapes, emphasis and struck instructions.
    if (!text || !markdown?.inlineText) return text;
    let fence = null;
    const lines = [];
    for (const line of text.split("\n")) {
      const delimiter = /^ {0,3}(```+|~~~+)/.exec(line)?.[1];
      if (delimiter && (!fence || delimiter.startsWith(fence))) {
        fence = fence ? null : delimiter;
        continue;
      }
      lines.push(fence ? line : markdown.inlineText(line.replace(/^ {0,3}(?:#{1,6}|>)\s+/, "").replace(/^([-*+])\s+/, "• ")));
    }
    return lines.join("\n").trim() || text;
  };
  const targetSize = () => matchMedia("(any-pointer: coarse)").matches ? 44 : 32;
  let phaseKey, painting = false;
  // An untouched, newly seeded map can use the wider bottom dock. Never
  // reinterpret loaded coordinates or a manually moved territory.
  let automaticArrangement = false, arrangementSize = null;
  const indexOrder = () => [...clusters.values()].sort((a, b) => a.label.localeCompare(b.label) || a.key.localeCompare(b.key));
  function reference(index) {
    let value = "";
    do {
      value = String.fromCharCode(65 + index % 26) + value;
      index = Math.floor(index / 26) - 1;
    } while (index >= 0);
    return value;
  }
  const state = {grouping: savedGrouping(), phasePreview: null, historyExpanded: false, level: 0, focus: null, hub: null, view: null, anim: null, hovered: null, selected: null, highlight: null, panel: "right", labels: "auto", targetScale: null, detailScale: null, fitted: true, fitKey: null};
  let canvas, svg, panel, toolbar, controls, legend, empty, clusters = new Map(), nodeEls = new Map(), currentField = null, drawnScale = 1;
  const W = () => canvas.clientWidth || 1000, H = () => canvas.clientHeight || 700;
  const viewScale = () => W() / (state.view?.w || 1600);
  const layoutScale = () => state.targetScale || viewScale();
  const px = () => 1 / layoutScale();
  // Use completion time, not heartbeat/tool recency, and fade the whole mark.
  const finishedAt = a => [...(a.history || [])].reverse().find(h => h.phase === "finished")?.at || a.updatedAt;
  const olderFinished = (field, a) => a._band === "finished" && field.now - finishedAt(a) >= AtlasLayout.finishedDensityAge && !a._pinned;
  // Keep an ancestor on the map while any descendant is still visible. Focusing
  // a family reveals its finished members too, so edges never end at empty space.
  const foldableFinished = (field, a) => olderFinished(field, a) && a.id !== state.selected && a.id !== state.highlight
    && !(state.hub && rootOf(a.id)?.id === rootOf(state.hub)?.id)
    && !field.descendants(a.id).some(child => !olderFinished(field, child) || child.id === state.selected || child.id === state.highlight);
  const foldedFinished = (field, a) => foldableFinished(field, a)
    && !(state.historyExpanded && clusterOf(a.id)?.key === state.focus);
  const opacityFor = (field, a) => a._band === "finished"
    ? Math.max(field.descendants(a.id).some(child => !olderFinished(field, child)) ? .65 : 0, AtlasLayout.completedOpacity(field.now - finishedAt(a))) : 1;
  const fillFor = (field, a) => {
    if (field.needsUser(a)) return "var(--warm)";
    if (a._band === "finished") return "var(--muted)";
    if (a.status === "working") return "var(--accent)";
    return a.status === "failed" ? "var(--danger)" : "var(--muted)";
  };

  // Symbols belong to a parent, independently of status, domain, position or
  // ordering. Keep assignments across reloads and workspace switches.
  let familySymbols = new Map();
  const symbolPaths = new Map(), symbolRadii = new Map();
  function symbolPath(index) {
    if (symbolPaths.has(index)) return symbolPaths.get(index);
    // Uneven scoops and broad swells make asymmetric ink-like silhouettes.
    // Low-frequency curves keep the identity readable at small sizes without
    // repeating petals, radial symmetry or a finite palette.
    let seed = Math.imul(index + 1, 2654435761) >>> 0;
    const random = () => { seed += 0x6D2B79F5; let t = Math.imul(seed ^ seed >>> 15, 1 | seed); t ^= t + Math.imul(t ^ t >>> 7, 61 | t); return ((t ^ t >>> 14) >>> 0) / 4294967296; };
    const turn = random() * Math.PI * 2, stretch = .9 + random() * .1;
    const shear = (random() - .5) * .22, phase = random() * Math.PI * 2;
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
      // Keep enough ink around the open parent center even in a narrow lobe.
      const radius = Math.max(.52, .94 + .1 * Math.cos(2 * angle + phase) + .07 * Math.sin(3 * angle - turn) - scoops);
      const x = Math.cos(angle), y = Math.sin(angle);
      const length = radius * Math.hypot(x * stretch + y * shear, y);
      return {x: x * length, y: y * length};
    });
    const extent = Math.max(...points.map(p => Math.hypot(p.x, p.y)));
    for (const p of points) { p.x /= extent; p.y /= extent; }
    symbolRadii.set(index, points.map(p => Math.hypot(p.x, p.y)));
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
    if (index == null) { svgEl("circle", {class: "core", r: radius, fill: fillFor(currentField, a)}, target); return; }
    const path = symbolPath(index), attrs = {d: path, "fill-rule": "evenodd", "data-symbol-owner": owner, "data-symbol": index};
    const size = panelIcon && isParent ? radius * 1.25 : radius;
    svgEl("path", {...attrs, class: "core family-core" + (isParent ? " parent-core" : ""), transform: `scale(${size})`, fill: fillFor(currentField, a)}, target);
    if (isParent) svgEl("circle", {class: "parent-center", r: size * .29}, target);
    const upstream = isParent && currentField.parent(a.id);
    if (upstream && familySymbols.has(upstream.id)) svgEl("path", {class: "upstream-symbol", d: symbolPath(familySymbols.get(upstream.id)), "fill-rule": "evenodd", transform: `translate(${radius + 3 * (panelIcon ? 1 : px())} ${-radius - 3 * (panelIcon ? 1 : px())}) scale(${radius * .45})`, fill: fillFor(currentField, a)}, target);
  }

  const radiusFor = (a, far, k) => {
    const parent = currentField.children(a.id).length > 0, family = symbolOwner(a) != null;
    const size = far ? currentField.needsUser(a) ? (parent ? 9.5 : 6.5) : parent ? 8.5 : family ? 5 : a._band === "finished" ? 2.3 : 3.5
      : parent ? 12 : family ? 9 : 7.5;
    return Math.min(size * k, Math.max((currentField.needsUser(a) ? 3 : 1.5) * k, ((far ? a._overviewSpace : a._space) || Infinity) * .44));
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
      c.source = c.derived ? "from write scope" : c.merged ? c.merged.length + " labels" : c.aliases.length ? "also " + c.aliases.slice(0, 3).join(", ") : "";
      c.roots = [...c.members];
      if (!byGroup) c.members = c.roots.flatMap(a => [a, ...field.descendants(a.id)]);
      c.needs = c.members.filter(field.needsUser).length;
      c.totalLabel = c.members.length + (c.members.length === 1 ? " thread" : " threads");
      c.needsLabel = c.needs ? c.needs + (c.needs === 1 ? " needs you" : " need you") : "";
      c.working = c.members.filter(a => a.status === "working").length;
      c.lastActivity = Math.max(...c.members.map(field.lastActivity));
      // Six-hour half-life, with a visible 30% floor after two dormant days.
      const age = Math.max(0, field.now - c.lastActivity);
      c.activity = age >= 48 * 60 * MIN ? .3 : .3 + .7 * Math.pow(2, -age / (6 * 60 * MIN));
      c.overviewRadius = 64 + 28 * Math.sqrt(c.members.length);
      c.positions = radial.place(c.key, c.members, a => rootOf(a.id).id, field.needsUser);
      c.geometry = radial.describe(c.key); c.r = c.geometry.rim;
    }
    return map;
  }
  function placeClusters(map, anchor = null) {
    // Only the first arrangement is viewport-dependent. Keep the original
    // angular preferences, world coordinates and the layout engine's collision
    // repair on subsequent visits and when territories arrive incrementally.
    if (!clusterPos.size && map.size) {
      automaticArrangement = true;
      arrangementSize = shallowSize();
      const ordered = indexOrder();
      const width = Math.max(...ordered.map(c => c.overviewRadius)) * 2.6 + 32;
      const height = width + 52;
      let columns = 1, best = 0;
      for (let n = 1; n <= ordered.length; n++) {
        const score = Math.min(W() / (n * width), H() / (Math.ceil(ordered.length / n) * height));
        if (score > best) { columns = n; best = score; }
      }
      // Align a single row by the actual tops of its irregular contours.
      // Reserve one caption column per center at the height-limited scale.
      let pitch = width, edges;
      if (state.panel === "bottom" && columns === ordered.length && columns > 1) {
        edges = ordered.map(c => overviewBounds({...c, x: 0, y: 0}));
        const extent = Math.max(...edges.map(b => b.bottom - b.top));
        const available = shallowMap() ? overviewHeight() : Math.max(40, H() - captionMetrics().height - targetSize() - 10);
        const clearance = edges.map((b, i) => Math.max(-b.left, b.right) * Math.max(1, ordered[i].r / ordered[i].overviewRadius));
        pitch = Math.max(width, (W() - targetSize() / 2) / columns * extent / available, 2 * Math.max(...clearance) + 40);
      }
      ordered.forEach((c, i) => {
        const row = Math.floor(i / columns), length = Math.min(columns, ordered.length - row * columns);
        clusterPos.set(c.key, {x: 800 + (i % columns - (length - 1) / 2) * pitch,
          y: 500 + row * height + (edges ? edges[0].top - edges[i].top : 0)});
      });
    }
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
  // A larger central scale separates waiting threads on a deep map. The
  // two linear intervals share a boundary and preserve angles, phase order
  // and the exact rim. Overview, pins and saved preferences stay in world units.
  function detailRadius(c, radius, inverse = false) {
    const core = c.geometry.bands[0].outer;
    if (!c.detailCore) return radius;
    const from = inverse ? c.detailCore : core, to = inverse ? core : c.detailCore;
    return radius <= from ? radius * to / from : to + (radius - from) * (c.r - to) / (c.r - from);
  }
  function projectPoint(c, point, inverse = false) {
    if (!c.detailCore) return point;
    const angle = Math.atan2(point.y, point.x), distance = Math.hypot(point.x, point.y);
    if (!distance || distance >= AtlasLayout.radiusAt(c.geometry, angle)) return point;
    const radius = AtlasLayout.phaseRadius(c.geometry, angle, distance);
    const scale = AtlasLayout.radiusAt(c.geometry, angle, detailRadius(c, radius, inverse)) / distance;
    return {x: point.x * scale, y: point.y * scale};
  }
  function placeMembers(c, field) {
    const positions = radial.place(c.key, c.members, a => rootOf(a.id).id, field.needsUser);
    c.positions = positions;
    c.geometry = radial.describe(c.key); c.r = c.geometry.rim;
    projectMembers(c, field);
  }
  function projectMembers(c, field) {
    c.column = c.key === state.focus && columnKey();
    const core = c.geometry.bands[0], extent = c.r * (c.column ? .48 : .31);
    c.detailCore = core.count > 1 && core.outer < extent ? extent : null;
    for (const a of c.members) {
      const p = c.positions.get(a.id);
      const home = projectPoint(c, p.home), position = p.pinned ? p : home;
      a._x = c.x + position.x; a._y = c.y + position.y;
      a._home = {x: c.x + home.x, y: c.y + home.y}; a._ang = p.angle; a._band = p.band; a._family = p.family; a._pinned = p.pinned;
    }
    for (const a of c.members) a._space = Math.min(...c.members.filter(b => b !== a && !foldedFinished(field, b)).map(b => Math.hypot(a._x - b._x, a._y - b._y)));
  }

  function contourPath(c, radius = c.r) {
    return AtlasLayout.contour(c.geometry, radius).map((p, i) => `${i ? "L" : "M"}${c.x + p.x} ${c.y + p.y}`).join(" ") + " Z";
  }
  const blobPath = c => contourPath(c);
  const territoryBounds = c => { const b = AtlasLayout.bounds(c.geometry); return {left: c.x + b.left, right: c.x + b.right, top: c.y + b.top, bottom: c.y + b.bottom}; };
  const overviewPath = (c, radius = c.r) => AtlasLayout.contour(c.geometry, radius).map((p, i) => `${i ? "L" : "M"}${c.x + p.x * c.overviewRadius / c.r} ${c.y + p.y * c.overviewRadius / c.r}`).join(" ") + " Z";
  const overviewBounds = c => {
    const b = AtlasLayout.bounds(c.geometry), scale = c.overviewRadius / c.r;
    return {left: c.x + b.left * scale, right: c.x + b.right * scale, top: c.y + b.top * scale, bottom: c.y + b.bottom * scale};
  };
  function placeOverviewMembers(c) {
    const scale = c.overviewRadius / c.r;
    for (const a of c.members) {
      // Use the same phase geometry as the contours at both zoom levels.
      const p = c.positions.get(a.id);
      a._overview = {x: c.x + p.x * scale, y: c.y + p.y * scale};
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
  // A screen-space key stays legible independently of the zoom level.
  const shallowMap = () => state.panel === "bottom" && H() < 200 && W() > 3 * H();
  const shallowSize = () => state.panel === "bottom" && W() > 3 * H() ? W() + "x" + H() : null;
  const canArrange = () => automaticArrangement && !state.level && state.fitted &&
    clusterPos.size === clusters.size && !radial.snapshot().pins.length;
  // Keep space for a full caption and make the focused contour visibly
  // larger even when the map has substantially more width than height.
  const overviewHeight = () => Math.max(40, Math.min(H() - targetSize() * 1.5 - 18, (H() - targetSize() - 10) * .6));
  const columnKey = () => state.focus && state.panel === "right" && H() < 280 && W() >= Math.max(440, H() * 1.9);
  const phaseWidth = () => columnKey() ? Math.max(150, targetSize() * 4)
    : state.focus && shallowMap() ? Math.round(W() * .41) : 0;
  const phaseHeight = () => state.focus && !phaseWidth() ? targetSize() + 12 : 0;
  function layout(field) {
    clusters = buildClusters(field);
    territoryByAgent.clear();
    indexOrder().forEach((c, index) => {
      c.reference = reference(index);
      for (const a of c.members) territoryByAgent.set(a.id, c);
    });
    placeClusters(clusters);
    for (const c of clusters.values()) placeMembers(c, field, clusters);
    persist();
  }

  /* ---------- Camera ---------- */
  function applyView() {
    if (!state.view) return;
    const v = state.view, detail = state.level > 0;
    if (phaseKey) phaseKey.setAttribute("transform", "translate(" + v.x + " " + v.y + ") scale(" + 1 / viewScale() + ")");
    svg.setAttribute("viewBox", `${v.x} ${v.y} ${v.w} ${v.h}`);
    svg.dataset.labels = state.labels; svg.dataset.detail = detail ? "on" : "off"; svg.dataset.lineage = svg.dataset.detail;
  }
  function setView(box, animate = true) {
    const target = box; cancelAnimationFrame(state.anim); state.destination = null; state.targetScale = W() / target.w;
    if (!animate || !state.view || matchMedia("(prefers-reduced-motion: reduce)").matches) { state.view = target; applyView(); return; }
    state.destination = target;
    const from = {...state.view}, t0 = performance.now(), dur = 520;
    const step = now => { const p = Math.min(1, (now - t0) / dur), e = 1 - Math.pow(1 - p, 3); state.view = {x: from.x + (target.x - from.x) * e, y: from.y + (target.y - from.y) * e, w: from.w + (target.w - from.w) * e, h: from.h + (target.h - from.h) * e}; applyView(); if (p < 1) state.anim = requestAnimationFrame(step); else state.destination = null; };
    state.anim = requestAnimationFrame(step);
  }

  function viewFor(list) {
    if (!list.length) return {x: 0, y: 0, w: 1600, h: 1000};
    let aligned = !state.focus && state.panel === "bottom" && list.length > 1;
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    for (const c of list) {
      const b = state.focus === c.key ? territoryBounds(c) : overviewBounds(c);
      if (y0 !== Infinity && Math.abs(b.top - y0) > .01) aligned = false;
      x0 = Math.min(x0, b.left); y0 = Math.min(y0, b.top);
      x1 = Math.max(x1, b.right); y1 = Math.max(y1, b.bottom);
      for (const a of c.members.filter(a => a._pinned)) {
        aligned = false;
        const scale = state.focus === c.key ? 1 : c.overviewRadius / c.r;
        const x = c.x + (a._x - c.x) * scale, y = c.y + (a._y - c.y) * scale;
        x0 = Math.min(x0, x - 12); y0 = Math.min(y0, y - 12); x1 = Math.max(x1, x + 12); y1 = Math.max(y1, y + 12);
      }
    }
    // Reserve screen pixels, not a world-space estimate of floating controls.
    // Captions and the largest touch radius must remain inside the fitted map.
    const margin = targetSize() / 2 + 5;
    const side = phaseWidth(), width = W(), height = H();
    // In detail the phase key and territory caption use lateral space so
    // the contour can grow to the full height of a short viewport.
    const heading = state.focus ? (height < 260 && width > height * 1.5 ? 0 : targetSize()) : captionMetrics().height;
    const bottom = shallowMap() && !side ? (height - overviewHeight() - heading) / 2 : margin;
    const top = side ? margin : phaseHeight() + bottom + heading;
    let spacingLimit = Infinity;
    if (aligned) {
      // Keep the same half-column at both ends even for asymmetric shapes.
      const first = Math.min(...list.map(c => c.x)), last = Math.max(...list.map(c => c.x));
      const middle = (first + last) / 2, radius = Math.max(middle - x0, x1 - middle);
      x0 = middle - radius; x1 = middle + radius;
      spacingLimit = (width - targetSize() / 2) * (list.length - 1) / (list.length * (last - first));
    }
    const scale = Math.min(3, spacingLimit, Math.max(40, width - side - margin * 2) / Math.max(1, x1 - x0),
      Math.max(40, height - top - bottom) / Math.max(1, y1 - y0));
    // Leave room for the name on the left without pushing a distant
    // pinned member under the phase key on the right.
    const center = side && !columnKey() ? Math.min((width - side) * .62, width - side - margin - (x1 - x0) * scale / 2)
      : (width - side) / 2;
    return {x: (x0 + x1) / 2 - center / scale, y: (y0 + y1 - (height + top - bottom) / scale) / 2,
      w: width / scale, h: height / scale};
  }
  const allBounds = () => viewFor([...clusters.values()]);
  const clusterOf = id => territoryByAgent.get(id);
  function resetDirectory() {
    panel.querySelector(".directory").scrollTop = 0;
    if (state.panel === "right" && !requestPosition) panel.scrollTop = 0;
  }
  function fitCurrent(animate = true) {
    state.fitted = true;
    state.fitKey = null;
    draw(animate);
  }
  function fitAll(animate = true) {
    const previous = state.focus;
    Object.assign(state, {level: 0, focus: null, hub: null, selected: null, highlight: null, hovered: null});
    fitCurrent(animate);
    if (previous && clusters.has(previous)) focusControl("territory", previous);
    resetDirectory();
  }
  function focusCluster(key, animate = true) {
    if (!clusters.has(key)) return;
    if (state.focus !== key) state.historyExpanded = false;
    Object.assign(state, {level: 1, focus: key, hub: null, selected: null, highlight: null, hovered: null});
    fitCurrent(animate);
    focusControl("all");
    resetDirectory();
  }
  function nodeInView(id) {
    const a = currentField.byId(id), v = state.view, padding = targetSize() * px() / 2;
    return a._x >= v.x + padding && a._x <= v.x + v.w - phaseWidth() * px() - padding &&
      a._y >= v.y + phaseHeight() * px() + padding && a._y <= v.y + v.h - padding;
  }
  function inspectAgent(id, {locate = false, notify = true} = {}) {
    const c = clusterOf(id);
    if (!c) return;
    returnPosition = null;
    const root = rootOf(id);
    const family = currentField.children(root.id).length && (!locate || root.id !== id);
    const change = state.focus !== c.key;
    if (change) state.historyExpanded = false;
    Object.assign(state, {level: family ? 2 : 1, focus: c.key, hub: family ? root.id : null,
      hovered: null, selected: locate ? null : id, highlight: id});
    if (change || locate || !state.fitted && !nodeInView(id)) fitCurrent(change);
    else draw();
    const anchor = nodeEls.get(id);
    anchor?.focus({preventScroll: true});
    panel.scrollTop = 0;
    panel.querySelector(".directory").scrollTop = 0;
    panel.onscroll?.();
    if (!locate && notify) onInspect?.(id, anchor);
  }
  function back() { if (state.level === 2) focusCluster(state.focus); else if (state.level === 1) fitAll(); }
  function rootOf(id) { let a = currentField.byId(id); while (a && a.parentId && currentField.byId(a.parentId)) a = currentField.byId(a.parentId); return a; }
  function flyTo(id) { inspectAgent(id, {locate: true}); }
  function toCanvas(dxPx, dyPx) { const k = state.view.w / W(); return {dx: dxPx * k, dy: dyPx * k}; }
  function zoomDetailAt(x, y) {
    if (state.focus) {
      if (viewScale() >= state.detailScale * .65) return false;
      state.level = 0; state.focus = null; state.hub = null; state.selected = null; state.hovered = null; state.highlight = null;
      return true;
    }
    const nearest = [...clusters.values()].sort((a, b) => Math.hypot(x - a.x, y - a.y) / a.overviewRadius - Math.hypot(x - b.x, y - b.y) / b.overviewRadius)[0];
    if (!nearest || Math.hypot(x - nearest.x, y - nearest.y) > nearest.overviewRadius * 1.4
      || nearest.overviewRadius * viewScale() < 150 || viewScale() < (state.overviewScale || 0) * 1.5) return false;
    state.level = 1; state.focus = nearest.key; state.detailScale = viewScale(); state.historyExpanded = false;
    return true;
  }

  /* ---------- Rendering ---------- */
  function build(stage) {
    stageRoot = stage; stage.classList.add("live-atlas"); stage.replaceChildren(); stage.dataset.panel = state.panel;
    canvas = $("div", "canvas");
    svg = svgEl("svg", {class: "atlas", "aria-label": "Domain atlas"}, canvas);
    empty = $("div", "canvas-empty"); empty.hidden = true; canvas.append(empty);
    toolbar = $("div", "toolbar");
    legend = $("div", "legend");
    controls = $("div", "controls");
    panelFrame = $("div", "panel-frame");
    panel = $("aside", "panel"); panel.setAttribute("aria-label", "Agent family and needs you");
    panelFrame.append(panel);
    const footer = $("div", "atlas-footer");
    footer.append(legend, controls);
    stage.append(toolbar, canvas, panelFrame, footer);
    drag(svg, {onStart: () => svg.classList.add("dragging"), onMove: ({mx, my}) => { state.fitted = false; const {dx, dy} = toCanvas(mx, my); cancelAnimationFrame(state.anim); state.destination = null; state.view = {...state.view, x: state.view.x - dx, y: state.view.y - dy}; applyView(); }, onEnd: ({dragged, event}) => { svg.classList.remove("dragging"); if (dragged) resolveLabels(currentField); if (!dragged && event.target === svg) back(); }});
    svg.addEventListener("wheel", e => {
      e.preventDefault(); state.fitted = false;
      const k = Math.exp(e.deltaY * 0.0016), r = svg.getBoundingClientRect();
      const fx = (e.clientX - r.left) / r.width, fy = (e.clientY - r.top) / r.height, v = state.view;
      const nw = Math.max(100, Math.min(Math.max(4000, allBounds().w * 1.2), v.w * k)), nh = v.h * (nw / v.w);
      cancelAnimationFrame(state.anim); state.destination = null;
      state.view = {x: v.x + (v.w - nw) * fx, y: v.y + (v.h - nh) * fy, w: nw, h: nh}; state.targetScale = viewScale();
      const changed = zoomDetailAt(v.x + v.w * fx, v.y + v.h * fy);
      if (changed || state.targetScale < drawnScale || state.targetScale > drawnScale * 1.08) draw(false, false);
      else applyView();
    }, {passive: false});
    resizeObserver?.observe(canvas);
  }
  // Restore focus by action and exact identity. A replacement in the same
  // ordinal position may be for a different conversation after a refresh.
  const focusKey = (role, id) => JSON.stringify([role, id]);
  function identify(element, role, id) {
    element.dataset.atlasFocus = focusKey(role, id);
    return element;
  }
  function restoreFocus(key) {
    if (!key) return;
    const elements = [...stageRoot.querySelectorAll("[data-atlas-focus]")].filter(e =>
      !e.classList.contains("folded-finished") && !(state.focus && e.classList.contains("overview-hull")));
    const target = elements.find(e => e.dataset.atlasFocus === key)
      || elements.find(e => e.dataset.atlasFocus === focusKey("all"));
    target?.focus({preventScroll: true});
  }
  function focusControl(role, id) { restoreFocus(focusKey(role, id)); }
  function button(label, cls, action, role, id) {
    const control = identify($("button", cls, label), role, id);
    control.type = "button";
    control.onclick = action;
    return control;
  }
  function selector(label, items, value, change) {
    const control = identify($("select"), label);
    control.setAttribute("aria-label", label);
    for (const [v, text] of items) {
      const option = $("option", null, text);
      option.value = v; option.selected = v === value;
      control.append(option);
    }
    control.onchange = () => change(control.value);
    return control;
  }

  function drawToolbar(field) {
    const byGroup = state.grouping === "group", c = clusters.get(state.focus);
    svg.setAttribute("aria-label", byGroup ? "Group atlas" : "Domain atlas");
    const clustering = $("label", "clustering");
    clustering.append($("span", null, "Cluster by"), selector("Cluster by", [["domain", "Domain"], ["group", "Group"]], state.grouping, value => {
      persist(); state.grouping = value;
      try { localStorage?.setItem("agent-coord.atlas-grouping", value); } catch { /* optional preference */ }
      loadLayout(field);
      draw();
    }));
    const crumb = $("nav", "crumb");
    crumb.setAttribute("aria-label", "Atlas location");
    const project = field.workspace && field.workspace !== "all" ? field.workspace.replace(/\/$/, "").split("/").pop() || field.workspace : "All projects";
    const name = $("b", "project-name", project);
    name.title = field.workspace;
    const subject = field.byId(state.selected || state.highlight || state.hub);
    if (!subject) crumb.append(name, $("small", null, field.agents.length + (field.agents.length === 1 ? " thread" : " threads")));
    crumb.append(button(byGroup ? "All groups" : "All domains", "all-territories", () => fitAll(), "all"));
    if (!c) {
      const guidance = $("span", "overview-guidance");
      guidance.append($("span", "overview-scale", "Size by thread count"),
        targetSize() === 44 ? "Tap to zoom · Drag to move" : "Select to enter · Drag to move · Scroll to zoom");
      toolbar.classList.add("overview-tools");
      crumb.append(guidance);
    } else toolbar.classList.remove("overview-tools");
    const step = element => crumb.append($("span", "separator", "›"), element);
    if (c) {
      const label = c.reference + " · " + c.label;
      const place = subject ? button(label, "place", () => focusCluster(c.key), "place", c.key) : $("b", "place", label);
      place.title = label + (c.source ? " · " + c.source : "");
      if (!subject) place.setAttribute("aria-current", "location");
      step(place);
      if (subject) {
        const parents = [];
        for (let a = field.parent(subject.id); a; a = field.parent(a.id)) parents.unshift(a);
        const visit = id => inspectAgent(id, {notify: false});
        const context = a => clusterOf(a.id) === c ? a.title : a.title + " · " + clusterOf(a.id).label;
        if (parents.length > 2) {
          const choices = parents.map(a => [a.id, context(a)]);
          const menu = selector("Family ancestors", [["", "Ancestors"], ...choices], "", id => { if (id) visit(id); });
          menu.className = "ancestors";
          step(menu);
        } else for (const a of parents) {
          const ancestor = button(a.title, "ancestor", () => visit(a.id), "ancestor", a.id);
          ancestor.dataset.agentId = a.id;
          ancestor.title = context(a);
          ancestor.setAttribute("aria-label", "Inspect " + context(a));
          step(ancestor);
        }
        const current = $("b", "family-name", subject.title);
        current.title = subject.title;
        current.dataset.agentId = subject.id;
        current.setAttribute("aria-current", "location");
        step(current);
      }
    }
    toolbar.replaceChildren(clustering, crumb);
    const older = c?.members.filter(a => foldableFinished(field, a)).length;
    if (older) {
      const history = button(state.historyExpanded ? "Fold" : "Show " + older, "history", () => {
        state.historyExpanded = !state.historyExpanded; draw();
      }, "history", c.key);
      history.append($("span", "history-detail", " older finished"));
      history.title = history.textContent;
      history.setAttribute("aria-label", history.textContent);
      history.setAttribute("aria-expanded", String(state.historyExpanded));
      history.setAttribute("aria-describedby", "atlas-finished-status");
      toolbar.append(history);
    }

    const family = $("span", "symbol-key"), example = svgEl("svg", {viewBox: "-11 -12 32 24", "aria-hidden": "true"});
    const parent = (c?.members || field.agents).find(a => field.children(a.id).length);
    const examplePath = symbolPath(familySymbols.get(parent?.id) ?? 0);
    svgEl("path", {d: examplePath, transform: "scale(10)"}, example);
    svgEl("circle", {class: "parent-center", r: 2.9}, example);
    svgEl("path", {d: examplePath, transform: "translate(14 0) scale(6)"}, example);
    family.append(example, "Shape shows family", $("span", null, "Hollow parent"));
    family.title = "Matching shapes belong to the same family. The parent has an open center.";
    const needs = $("span"); needs.append($("i", "needs-you"), c ? "Needs you" : "Needs you at center");
    const running = $("span"); running.append($("i", "working"), "Running");
    const scale = $("span", "scale-key", c ? "◆ Pinned" : "Size by thread count");
    const rim = $("span", "rim-key", "Finished at rim");
    const guidance = $("span", "map-guidance", c?.positions.get(state.selected)?.free
      ? "Release with Return to phase layout" : "Drag out to pin · Drag in to release");
    legend.replaceChildren(needs, running, rim, scale, family, guidance);
    if (!c) {
      const progress = $("span", "progress-key");
      progress.append("→", $("i"), "In progress", "→");
      legend.replaceChildren(needs, progress, rim, running, scale, family);
    }
    const hint = c ? "Select a thread to inspect it. Drag outside the rim to pin, then back inside to release. " +
      "To release a thread pinned with Pin freely, choose Return to phase layout. Escape returns one level." :
      "Select a territory to zoom in. Drag to move it. Scroll to zoom.";
    svg.setAttribute("aria-description", hint);
    legend.setAttribute("role", "group");
    legend.setAttribute("aria-label", "Map key. " + hint);
    legend.title = hint;
    const labels = selector("Thread labels", [["auto", "Labels: auto"], ["on", "Labels: on"], ["needs", "Labels: needs you"], ["off", "Labels: off"]], state.labels, value => {
      state.labels = value; resolveLabels(field); applyView();
    });
    const position = selector("Panel position", [["right", "Panel: right"], ["bottom", "Panel: bottom"]], state.panel, value => {
      state.panel = value;
      if (canArrange()) clusterPos.clear();
      fitCurrent(false);
    });
    controls.replaceChildren(labels, position,
      button("Fit", "fit", () => fitCurrent(), "fit"),
      button("Reset layout", "reset", () => {
        clusterPos.clear(); radial = AtlasLayout.create(); lastDraw.clear(); fitAll();
      }, "reset"));
  }
  function familySymbol(a) {
    const dot = svgEl("svg", {class: "family-symbol", viewBox: "-10 -10 20 20", "aria-hidden": "true"});
    drawSymbol(a, dot, 6, true);
    return dot;
  }
  function crossReference(c) {
    return $("span", "reference", c.reference);
  }
  function memberButton(field, a, family = false) {
    const row = button(null, family ? "family-member" : "index-member", () => inspectAgent(a.id), family ? "family" : "member", a.id);
    row.dataset.agentId = a.id;
    row.setAttribute("aria-current", String(a.id === (state.selected || state.highlight || state.hub)));
    const text = $("span"), parent = field.parent(a.id), children = field.children(a.id);
    const relationship = parent ? children.length ? "Child · also a parent" : "Child" : children.length ? "Parent" : "";
    const c = clusterOf(a.id);
    const information = [c.key !== state.focus ? c.reference + " · " + c.label : "", relationship, nodeDoing(a, field), a._pinned ? "Pinned" : ""];
    text.append($("b", null, a.title), $("small", null, information.filter(Boolean).join(" · ")));
    if (!family && foldedFinished(field, a)) text.append($("small", "folded-status", "Hidden on map"));
    row.setAttribute("aria-description", "Inspect on map");
    row.title = a.title + (parent ? " · From " + parent.title : "") + " · " + a.id;
    row.append(familySymbol(a), text);
    row.onpointerenter = () => drawLineage(a.id);
    row.onpointerleave = () => drawLineage(state.selected || state.hub);
    return row;
  }
  function drawIndex(field) {
    const section = $("section", "place-index"), c = clusters.get(state.focus);
    if (c) {
      const header = $("h2", "panel-head");
      header.append(crossReference(c), c.label + " members", $("span", "total", c.members.length));
      section.append(header);
      if (c.source) section.append($("p", "source", c.source));
      const sorted = [...c.members].sort((a, b) => AtlasLayout.order.indexOf(a._band) - AtlasLayout.order.indexOf(b._band)
        || a.title.localeCompare(b.title) || a.id.localeCompare(b.id));
      for (const a of sorted) section.append(memberButton(field, a));
    } else {
      const header = $("div", "index-grid panel-head");
      header.append($("h2", null, state.grouping === "group" ? "Groups" : "Domains"),
        $("small", null, "Threads"), $("small", null, "Running"), $("small", null, "Needs you"));
      section.append(header);
      for (const place of indexOrder()) {
        const row = button(null, "index-grid index-place", () => focusCluster(place.key), "index", place.key);
        const label = $("span", "place-name");
        label.append(crossReference(place), place.label);
        row.append(label, $("span", null, place.members.length), $("span", place.working ? "running" : "", place.working || "–"),
          $("span", place.needs ? "attention" : "", place.needs || "–"));
        row.dataset.domain = place.key;
        row.title = "Show " + place.label + (place.source ? " · " + place.source : "");
        const highlight = active => {
          for (const element of svg.querySelectorAll(".cluster")) element.classList.toggle("indexed", active && element.dataset.domain === place.key);
        };
        row.onpointerenter = row.onfocus = () => highlight(true);
        row.onpointerleave = row.onblur = () => highlight(false);
        section.append(row);
      }
    }
    return section;
  }
  function drawInspector(field, selected) {
    const detail = $("section", "atlas-inspector"), c = clusterOf(selected.id);
    detail.setAttribute("aria-label", "Selected thread");
    detail.append($("h2", null, selected.title));
    const status = $("p", "subject-status");
    status.append(familySymbol(selected), [nodeDoing(selected, field), selected.client, c.reference + " · " + c.label].filter(Boolean).join(" · "));
    detail.append(status);
    const action = selected.next.action || selected.ask?.question;
    if (action) detail.append($("p", "next-action", preview(action)));
    if (selected.summary && selected.summary !== action) detail.append($("p", "summary", preview(selected.summary)));
    const actions = $("div", "act");
    actions.append(button("Open conversation", "open", () => onOpen(selected.id), "open-selected", selected.id),
      button("Close preview", "close", () => {
        state.selected = null; state.highlight = null;
        if (state.hub && clusterOf(state.hub) !== c) { state.hub = null; state.level = 1; }
        draw(); focusControl("node", selected.id);
      }, "close-preview", selected.id));
    const pin = button(selected._pinned ? "Return to phase layout" : "Pin freely", "pin", () => {
      if (selected._pinned) radial.unpin(c.key, selected.id);
      else {
        // The engine starts a free pin at its phase home. Anchor it at the
        // displayed point instead, leaving the underlying phase slot intact.
        radial.pin(c.key, selected.id);
        radial.drag(c.key, selected.id, selected._x - c.x, selected._y - c.y);
      }
      draw();
    }, "pin", selected.id);
    pin.title = selected._pinned ? "Restore this thread to its current phase band" : "Keep this position through phase changes";
    actions.append(pin);
    detail.append(actions);
    return detail;
  }
  // A request may move between the panel's scroll frame and its own frame.
  // Remember the visible conversation and offset, even if incoming work
  // changes its ordinal position or the row wraps differently after docking.
  let panelFrame, requestPosition = null, returnPosition = null;
  function requestViewport(frame) {
    const bounds = frame.getBoundingClientRect(), top = bounds.top + frame.clientTop;
    return {top, bottom: Math.min(bounds.bottom, top + frame.clientHeight)};
  }
  function positionRequestAction(frame, action, offset) {
    const {top, bottom} = requestViewport(frame), box = action.getBoundingClientRect();
    // Scroll positions may snap to whole pixels while layout remains fractional.
    // Round both limits inward so the entire button stays in the client area.
    const start = frame.scrollTop + box.top - top;
    const minimum = Math.ceil(frame.scrollTop + box.bottom - bottom);
    const preferred = offset == null ? frame.scrollTop : start - offset;
    frame.scrollTop = Math.min(Math.floor(start), Math.max(minimum, preferred));
  }
  function rememberRequest(active, indexPosition) {
    requestPosition = null;
    // A visible keyboard target takes precedence in the shared side panel.
    // In the bottom dock the two scroll frames are independent.
    if (indexPosition && stageRoot.dataset.panel === "right") return;
    const list = panel.querySelector(".requests-list");
    if (!list) return;
    const frame = stageRoot.dataset.panel === "right" ? panel : list;
    const changed = list.dataset.region !== (state.focus || "");
    if (changed && frame === panel) return;
    const {top, bottom} = requestViewport(frame);
    // Allow one CSS pixel for rounding at either edge. Scrolling farther
    // away leaves the visible row, not the old focus, in charge of the view.
    const visibleAction = button => {
      const box = button.getBoundingClientRect();
      return box.top >= top - 1 && box.bottom <= bottom + 1;
    };
    if (active && list.contains(active) && active.dataset.atlasFocus) {
      if (visibleAction(active)) {
        requestPosition = {action: active.dataset.atlasFocus, offset: active.getBoundingClientRect().top - top};
        return;
      }
    }
    if (!frame.scrollTop || list.getBoundingClientRect().top > top + 1) return;
    const rows = [...list.querySelectorAll(".ask-item")];
    // Entering a region can move the row being read ahead of a long
    // higher-priority request. Preserve its visible action when possible.
    if (changed) {
      const actions = rows.map(row => row.querySelector(".open"));
      if (frame.scrollTop + frame.clientHeight >= frame.scrollHeight - 1) actions.reverse();
      const action = actions.find(visibleAction);
      if (action) {
        requestPosition = {action: action.dataset.atlasFocus, offset: action.getBoundingClientRect().top - top};
        return;
      }
    }
    const visible = rows.find(item => item.getBoundingClientRect().bottom > top);
    if (visible) requestPosition = {id: visible.dataset.agentId, offset: visible.getBoundingClientRect().top - top};
  }
  function restoreRequest() {
    const list = panel.querySelector(".requests-list");
    const frame = state.panel === "right" ? panel : list;
    if (!requestPosition || (frame === panel && (state.selected || state.hub) && !requestPosition.action && !returnPosition)) return;
    const item = requestPosition.action
      ? [...list.querySelectorAll("button")].find(button => button.dataset.atlasFocus === requestPosition.action)
      : [...list.querySelectorAll(".ask-item")].find(row => row.dataset.agentId === requestPosition.id);
    if (!item) { requestPosition = null; return; }
    if (requestPosition.action) return positionRequestAction(frame, item, requestPosition.offset);
    const box = item.getBoundingClientRect();
    const current = box.top - requestViewport(frame).top;
    if (Math.abs(current - requestPosition.offset) < .5 &&
        current < frame.clientHeight && current + box.height > 0) return;
    const offset = Math.max(-box.height + targetSize(), Math.min(requestPosition.offset, frame.clientHeight - targetSize()));
    frame.scrollTop += current - offset;
  }
  function indexFrame() {
    return stageRoot.dataset.panel === "right" ? panel : panel.querySelector(".directory");
  }
  function rememberIndex(active) {
    if (!active.classList.contains("index-place") && !active.classList.contains("index-member") &&
        !active.classList.contains("family-member")) return null;
    const frame = indexFrame(), box = active.getBoundingClientRect();
    const offset = box.top - frame.getBoundingClientRect().top - frame.clientTop;
    // Scrolling away from keyboard focus is intentional. Leave that view alone.
    if (offset >= frame.clientHeight || offset + box.height <= 0) return null;
    return {offset, height: box.height, frameHeight: frame.clientHeight, key: active.dataset.atlasFocus};
  }
  function restoreIndex(position) {
    const row = document.activeElement;
    if (!position || row?.dataset.atlasFocus !== position.key) return;
    const frame = indexFrame(), box = row.getBoundingClientRect();
    const current = box.top - frame.getBoundingClientRect().top - frame.clientTop;
    if (Math.abs(current - position.offset) < .5 && box.height === position.height && frame.clientHeight === position.frameHeight) return;
    // Fit a normal row completely. For a row taller than its scroll frame,
    // retain the portion being read, or start at the title after growth.
    const available = frame.clientHeight - box.height;
    const offset = Math.max(Math.min(0, available), Math.min(Math.max(0, available), position.offset));
    if (Math.abs(current - offset) >= .5) frame.scrollTop += current - offset;
  }
  // Keep the shortcut outside the scroll frame. It precedes the preview in
  // tab order so a long family never stands between the map and the queue.
  function requestShortcut(requests, region, total, local) {
    const subject = state.selected || state.hub;
    const jump = button(null, "jump-requests", () => {
      if (jump.dataset.returning === "true") {
        panel.scrollTop = returnPosition?.offset || 0;
        returnPosition = null;
        jump.focus({preventScroll: true});
      } else {
        returnPosition = {subject, offset: panel.scrollTop};
        panel.scrollTop += requests.getBoundingClientRect().top - requestViewport(panel).top;
        const first = requests.querySelector(".open");
        if (first) {
          first.focus({preventScroll: true});
          positionRequestAction(panel, first);
        } else jump.focus({preventScroll: true});
      }
      panel.onscroll();
    }, "jump-requests", subject);
    const name = region.reference + " · " + region.label;
    const label = returning => {
      if (jump.dataset.returning === String(returning)) return;
      jump.dataset.returning = String(returning);
      if (returning) {
        jump.replaceChildren(state.selected ? "Back to preview ↑" : "Back to family ↑");
      } else {
        jump.replaceChildren($("b", null, "Requests · " + total + " total"),
          $("span", "request-region", local + " in " + name), "↓");
      }
    };
    label(Boolean(returnPosition));
    panel.onscroll = () => {
      const returning = panel.scrollTop > 0 &&
        requests.getBoundingClientRect().top <= panel.getBoundingClientRect().top + panel.clientHeight / 2;
      if (!returning) returnPosition = null;
      label(returning);
    };
    return jump;
  }
  function drawPanel(field) {
    const directory = $("div", "directory"), selected = field.byId(state.selected);
    const requests = $("section", "requests-list");
    requests.dataset.region = state.focus || "";
    const requestsFirst = state.panel === "right" && !selected && !state.hub;
    if (selected) directory.append(drawInspector(field, selected));
    if (state.hub) directory.append(drawFamilyPanel(field));
    else if (field.agents.length) directory.append(drawIndex(field));
    const asks = field.asks(), region = clusters.get(state.focus);
    let shortcut;
    panel.onscroll = null;
    if (returnPosition && (returnPosition.subject !== (state.selected || state.hub) || state.panel !== "right")) returnPosition = null;
    const jumpToIndex = () => {
      const first = directory.querySelector(".index-place, .index-member");
      if (!first) return;
      first.focus({preventScroll: true});
      const top = directory.getBoundingClientRect().top;
      const row = first.getBoundingClientRect();
      const excess = Math.max(0, row.top - top + Math.min(row.height, panel.clientHeight) - panel.clientHeight);
      panel.scrollTop += top + excess - panel.getBoundingClientRect().top;
    };
    function addJump(head, destination) {
      const jump = button(destination + (region ? " " + region.members.length : "") + " ↓", "jump-index", jumpToIndex, "jump-index");
      jump.setAttribute("aria-label", "Jump to " + destination.toLowerCase());
      head.append(jump);
    }
    // Partition the already ordered queue without sorting by title or status
    // again. A child may be assigned to a different group from its parent.
    if (region) {
      const local = [], other = [];
      for (const a of asks) (clusterOf(a.id) === region ? local : other).push(a);
      const header = $("h2", "panel-head request-summary");
      header.setAttribute("aria-label", "Needs you in this workspace, " + asks.length + " total");
      header.append($("i"), "Needs you", $("span", "workspace-total", asks.length + " total"));
      if (requestsFirst) addJump(header, "Members");
      else if (state.panel === "right") shortcut = requestShortcut(requests, region, asks.length, local.length);
      requests.append(header);
      const scope = (kind, label, rows) => {
        const section = $("section", "request-scope " + kind);
        const head = $("div", "panel-head"), heading = $("h2");
        heading.append($("span", "scope-name", label));
        heading.id = "atlas-requests-" + kind;
        section.setAttribute("aria-labelledby", heading.id);
        const counts = $("span", "scope-counts");
        if (kind === "local") counts.append(region.totalLabel + " · ");
        const total = $("span", "total", rows.length);
        const needs = $("span", rows.length ? "needs-count" : null);
        needs.append(total, rows.length === 1 ? " needs you" : " need you");
        counts.append(needs);
        heading.append(counts);
        head.append(heading);
        section.append(head);
        for (const a of rows) section.append(requestItem(field, a));
        requests.append(section);
      };
      scope("local", region.reference + " · " + region.label, local);
      if (other.length) scope("other", state.grouping === "group" ? "Other groups" : "Other domains", other);
    } else {
      const head = $("h2", "panel-head");
      head.append($("i"), "Needs you", $("span", "total", asks.length));
      if (requestsFirst && asks.length) addJump(head, state.grouping === "group" ? "Groups" : "Domains");
      requests.append(head);
      for (const a of asks) requests.append(requestItem(field, a));
    }
    if (!asks.length) requests.append($("p", "calm", "Nothing needs you."));
    if (requestsFirst) panel.replaceChildren(requests, directory);
    else panel.replaceChildren(directory, requests);
    if (shortcut) panelFrame.replaceChildren(shortcut, panel);
    else panelFrame.querySelector(".jump-requests")?.remove();
  }
  function requestItem(field, a) {
    const item = $("article", "ask-item" + (state.highlight === a.id ? " located" : ""));
    item.dataset.agentId = a.id;
    const locate = () => state.highlight === a.id ? inspectAgent(a.id) : flyTo(a.id);
    item.onclick = e => { if (!e.target.closest("button")) locate(); };
    const top = $("div", "top"), c = clusterOf(a.id), parent = field.parent(a.id);
    const title = $("b", null, a.title);
    title.title = a.id;
    top.append(familySymbol(a), title, $("small", null, field.relativeTime(a.ask?.askedAt || a.updatedAt)));
    const source = $("span", "from"), reason = $("span", "kind", a.ask ? grouping.reason(a.source).label : "Needs you");
    if (a.client) source.append(AgentField.providerLogo(a.client));
    const context = [];
    if (c.key !== state.focus) context.push(c.reference + " · " + c.label);
    if (parent) context.push("From " + parent.title);
    if (context.length) source.append(context.join(" · "));
    else source.classList.add("client-only");
    const identity = $("div", "identity"); identity.append(top, reason);
    if (a.client || context.length) identity.append(source);
    const actions = $("div", "act");
    actions.append(button("Open conversation", "open", () => onOpen(a.id), "open-request", a.id),
      button(state.highlight === a.id ? "Inspect" : "Show on map", "locate", locate, "locate", a.id));
    item.append(identity, $("p", "q", preview(a.ask?.question || a.next.action)), actions);
    return item;
  }
  function drawFamilyPanel(field) {
    const root = rootOf(state.hub);
    const section = $("section", "family-panel"), heading = $("div", "panel-head");
    const close = button("Close", "close", () => focusCluster(state.focus), "close-family", root.id);
    close.setAttribute("aria-label", "Close agent family");
    heading.append($("h2", null, "Agent family"), $("span", "total", field.descendants(root.id).length + 1), close);
    section.append(heading);
    const tree = $("ul", "family-tree"); tree.setAttribute("aria-label", "Parent and child agents");
    const branch = (a, list, depth) => {
      const item = $("li"), children = field.children(a.id);
      item.append(memberButton(field, a, true)); list.append(item);
      if (children.length) {
        const nested = $("ul", depth >= 4 ? "compact" : "");
        item.append(nested);
        for (const child of children) branch(child, nested, depth + 1);
      }
    };
    branch(root, tree, 0);
    section.append(tree);
    return section;
  }
  function drawCanvas(field) {
    // A change of dock or available height can select a different key
    // without rebuilding the underlying world layout.
    if (state.focus && clusters.get(state.focus).column !== columnKey()) projectMembers(clusters.get(state.focus), field);
    state.phasePreview = null;
    phaseKey = null;
    nodeEls.clear(); svg.replaceChildren(); drawnScale = layoutScale();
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
        "aria-label": `${c.label}. ${c.totalLabel}. ${c.needsLabel ? c.needsLabel + ". " : ""}Zoom into ${state.grouping === "group" ? "group" : "domain"}.`}, g);
      identify(overview, "territory", c.key);
      svgEl("path", {class: "overview-hit", d: overviewPath(c)}, overview);
      for (const ring of overviewRings(c).reverse()) svgEl("path", {class: "overview-contour hull-surface", "data-band": ring.name, "data-radius": ring.radius, d: overviewPath(c, ring.radius)}, overview);
      const title = svgEl("title", {}, overview);
      title.textContent = `${c.label} · ${c.totalLabel} · last activity ${field.relativeTime(c.lastActivity)}`
        + (c.working ? ` · ${c.working} working` : "") + (c.needsLabel ? " · " + c.needsLabel : "") + (c.source ? "\n" + c.source : "");
      const activate = () => focusCluster(c.key);
      overview.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); activate(); } });
      overview.addEventListener("pointerdown", e => e.stopPropagation());
      drag(overview, {onMove: ({mx, my}) => {
        if (state.level) return;
        state.fitted = false; const {dx, dy} = toCanvas(mx, my);
        automaticArrangement = false;
        c.x += dx; c.y += dy; radial.moveHull(c.key, dx, dy); clusterPos.set(c.key, {x: c.x, y: c.y}); placeMembers(c, field);
        for (const path of overview.querySelectorAll("path")) path.setAttribute("d", overviewPath(c, Number(path.dataset.radius) || c.r));
        placeOverviewMembers(c);
        for (const a of c.members) nodeEls.get(a.id)?.setAttribute("transform", `translate(${a._overview.x} ${a._overview.y})`);
        const caption = overview.querySelector(".overview-caption");
        if (caption && c.captionOffset) caption.setAttribute("transform", "translate(" + (c.x + c.captionOffset.x) + " " + (c.y + c.captionOffset.y) + ") scale(" + k + ")");
      }, onEnd: ({dragged}) => { if (dragged) { placeClusters(clusters, c.key); lastDraw.clear(); persist(); draw(); } else activate(); }});
      c.hull = overview;
      placeOverviewMembers(c);
      const overviewNodes = svgEl("g", {class: "overview-threads" + (focused ? " focused" : ""), "data-domain": c.key}, gOverview);
      for (const a of c.members) drawNode(a, field, overviewNodes, {far: true, focused: false, hubView: false, faded: state.level > 0 && !focused && !field.needsUser(a)});
      if (!focused) continue;
      // Hidden overview marks must not become endpoints for detail lineage.
      for (const a of c.members) nodeEls.delete(a.id);
      const path = svgEl("path", {class: "blob hull-surface work-detail", d: blobPath(c)}, g);
      path.addEventListener("pointerdown", e => e.stopPropagation());
      path.addEventListener("click", () => { if (state.level === 2) focusCluster(c.key); });
      drawBands(c, gGuides);
      for (const a of c.members) {
        const sec = c.secondary.get(a.id) && clusters.get(c.secondary.get(a.id));
        if (sec && !foldedFinished(field, a)) {
          const dx = sec.x - a._x, dy = sec.y - a._y, d = Math.hypot(dx, dy) || 1, ex = a._x + dx / d * 54 * k, ey = a._y + dy / d * 54 * k;
          svgEl("line", {class: "tie", x1: a._x, y1: a._y, x2: ex, y2: ey}, gTies);
          const text = svgEl("text", {class: "tie-label", transform: "translate(" + ex + " " + ey + ") scale(" + k + ")"}, gTies); text.textContent = "also " + sec.label + " →";
        }
        drawNode(a, field, gNodes, {far: false, focused: true, hubView: state.level === 2 && state.hub === a.id, faded: state.level === 2 && rootOf(a.id)?.id !== rootOf(state.hub)?.id && !field.needsUser(a)});
      }
    }
    if (state.focus) {
      drawPhaseKey(clusters.get(state.focus));
      partitionTargets(clusters.get(state.focus), false);
    } else for (const c of clusters.values()) partitionTargets(c, true);
    resolveLabels(field);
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
  function drawBands(c, layer) {
    const group = svgEl("g", {class: "band-guides", "data-domain": c.key, "data-rim": c.r, "data-center-x": c.x, "data-center-y": c.y}, layer);
    for (const band of c.geometry.bands) {
      svgEl("path", {class: "phase-guide", d: contourPath(c, detailRadius(c, band.outer)), "data-band": band.name, "data-count": band.count}, group);
    }
  }
  function drawPhaseKey(c) {
    const side = phaseWidth();
    phaseKey = svgEl("foreignObject", {class: columnKey() ? "phase-ruler side column" : side ? "phase-ruler side" : "phase-ruler",
      x: side ? W() - side : 0, width: side || W(), height: side ? H() : phaseHeight()}, svg);
    const ruler = $("div", "phase-list");
    ruler.setAttribute("role", "group");
    ruler.setAttribute("aria-label", "Checkpoint phases from center to rim");
    ruler.append($("span", null, "Center"));
    phaseKey.append(ruler);
    for (const type of ["pointerdown", "wheel"]) ruler.addEventListener(type, event => event.stopPropagation());
    for (const band of c.geometry.bands) {
      if (!band.count) continue;
      const name = AtlasLayout.labels[band.name];
      const show = () => {
        state.phasePreview = {cluster: c.key, band: band.name}; applyPhasePreview();
      };
      const clear = () => {
        if (state.phasePreview?.band === band.name) { state.phasePreview = null; applyPhasePreview(); }
      };
      const entry = button(null, "phase-entry", show, "phase", band.name);
      entry.setAttribute("data-band", band.name);
      entry.setAttribute("aria-label", "Highlight " + band.count + " " + name + (band.count === 1 ? " thread in " : " threads in ") + c.label);
      entry.append($("span", "phase-label", name), $("b", null, band.count));
      entry.addEventListener("pointerenter", show);
      entry.addEventListener("pointerleave", () => { if (document.activeElement !== entry) clear(); });
      entry.addEventListener("focus", show);
      entry.addEventListener("blur", () => { if (!entry.matches(":hover")) clear(); });
      const count = band.name === "finished" && c.members.filter(a => foldableFinished(currentField, a)).length;
      if (count) {
        const group = $("div", "finished-phase");
        const status = $("span", "phase-disclosure", count + (state.historyExpanded ? " shown" : " hidden"));
        status.dataset.count = count;
        status.id = "atlas-finished-status";
        entry.setAttribute("aria-describedby", status.id);
        group.append(entry, status);
        ruler.append(group);
      } else ruler.append(entry);
    }
    ruler.append($("span", null, "Rim"));
  }

  const phaseMatches = a => state.phasePreview?.cluster === clusterOf(a.id)?.key && state.phasePreview?.band === a._band;
  function applyPhasePreview() {
    if (painting) return;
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
    const previewingHistory = c && state.phasePreview.band === "finished";
    const status = svg.querySelector(".phase-disclosure");
    if (status && !state.historyExpanded) status.textContent = status.dataset.count + (previewingHistory ? " in preview" : " hidden");
    for (const note of panel.querySelectorAll(".folded-status")) note.textContent = previewingHistory ? "Previewed on map" : "Hidden on map";
    if (state.focus && clusters.has(state.focus)) partitionTargets(clusters.get(state.focus), false);
    drawLineage(state.hovered || state.selected || state.hub);
    resolveLabels(currentField);
  }

  // End a link just outside the actual silhouette along this ray. Leave
  // additional space for the selection ring or an active thread's halo.
  function linkInset(a, angle, k, id) {
    const radius = radiusFor(a, false, k);
    if (a.id === id || a.id === state.highlight || phaseMatches(a)) return radius + 7 * k;
    if (a._pinned || a.status === "working") return radius + 5 * k;
    const samples = symbolRadii.get(familySymbols.get(symbolOwner(a)));
    const index = samples && Math.round((1 + angle / (2 * Math.PI)) * samples.length) % samples.length;
    return radius * (samples?.[index] ?? 1) + 3 * k;
  }
  function drawLineage(id) {
    const layer = svg.querySelector(".sectors");
    // Removing a focused SVG element synchronously fires blur. Its field and
    // node map may belong to the previous inventory until replacement ends.
    if (!layer || !currentField) return;
    layer.replaceChildren();
    const selectedRoot = rootOf(id)?.id, k = px();
    const activeFamily = selectedRoot && currentField.children(selectedRoot).length ? selectedRoot : null;
    const path = new Set();
    for (let child = currentField.byId(state.selected || id); child?.parentId; child = currentField.parent(child.id)) path.add(child.id);
    for (const [nodeId, el] of nodeEls) {
      const a = currentField.byId(nodeId);
      if (!a) continue;
      const related = a._family === activeFamily;
      el.classList.toggle("indexed", nodeId === id);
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
        if (!parent || clusterOf(parent.id) !== c || !nodeEls.has(parent.id) || !nodeEls.has(a.id)) continue;
        if (foldedFinished(currentField, parent) && !phaseMatches(parent)) continue;
        const active = a._family === activeFamily, dx = a._x - parent._x, dy = a._y - parent._y, distance = Math.hypot(dx, dy);
        if (distance < .01) continue;
        const start = Math.min(distance * .46, linkInset(parent, Math.atan2(dy, dx), k, id));
        const end = Math.min(distance * .46, linkInset(a, Math.atan2(-dy, -dx), k, id));
        svgEl("line", {class: "lineage" + (path.has(a.id) ? " active" : active ? " related" : activeFamily ? " quiet" : ""), "data-parent": parent.id, "data-child": a.id,
          x1: parent._x + dx / distance * start, y1: parent._y + dy / distance * start,
          x2: a._x - dx / distance * end, y2: a._y - dy / distance * end,
          opacity: active ? 1 : Math.max(.5, Math.min(opacityFor(currentField, a), opacityFor(currentField, parent)))}, layer);
      }
    }
  }
  // When two hit circles intersect, give each point to the nearer mark.
  // The directory always has a full-sized target, even for coincident pins.
  function partitionTargets(c, far) {
    const k = px(), size = targetSize() * k;
    const visible = c.members.filter(a => !foldedFinished(currentField, a) || phaseMatches(a));
    const point = a => far ? a._overview : {x: a._x, y: a._y};
    for (const a of visible) {
      const hit = nodeEls.get(a.id)?.querySelector(".node-hit");
      if (!hit) continue;
      hit.style.clipPath = "";
      const origin = point(a);
      let vertices = null;
      for (const b of visible) {
        if (a === b) continue;
        const p = point(b), dx = (p.x - origin.x) / size, dy = (p.y - origin.y) / size;
        const square = dx * dx + dy * dy;
        if (!square || square >= 1) continue;
        const corners = vertices || [[-.5, -.5], [.5, -.5], [.5, .5], [-.5, .5]];
        vertices = [];
        const side = ([x, y]) => x * dx + y * dy - square / 2;
        corners.forEach((start, i) => {
          const end = corners[(i + 1) % corners.length], from = side(start), to = side(end);
          if (from <= 0) vertices.push(start);
          if ((from <= 0) !== (to <= 0)) vertices.push(start.map((value, j) => value + (end[j] - value) * from / (from - to)));
        });
      }
      if (vertices) hit.style.clipPath = "polygon(" + vertices.map(([x, y]) =>
        (50 + x * 100) + "% " + (50 + y * 100) + "%").join(",") + ") fill-box";
    }
  }
  function drawNode(a, field, parent, {far, hubView, faded}) {
    const k = px(), kids = field.children(a.id), c = clusterOf(a.id);
    const x = far ? a._overview.x : a._x, y = far ? a._overview.y : a._y;
    const parentAgent = field.parent(a.id), relationship = (kids.length ? ". Parent agent" : "") + (parentAgent ? ". Child of " + (parentAgent.name || parentAgent.title) : "");
    const g = svgEl("g", {"data-agent-id": a.id, "data-band": a._band, "data-family": a._family, style: `--node-opacity:${opacityFor(field, a)}`, tabindex: 0, role: "button", "aria-label": a.title + relationship + ". " + nodeDoing(a, field) + (a._pinned ? ". Pinned freely" : ""), class: "node " + stateClass(a) + (far && !field.needsUser(a) ? " overview-quiet" : "") + (a._pinned ? " pinned" : "") + (state.highlight === a.id ? " highlight" : "") + (state.selected === a.id ? " peeked" : "") + (faded ? " faded" : ""), transform: `translate(${x} ${y})`}, parent);
    if (far ? !state.focus : c.key === state.focus) identify(g, "node", a.id);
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
    svgEl("circle", {class: "node-hit", r: targetSize() * k / 2}, g);
    if (a.status === "working" && a._band !== "finished") svgEl("circle", {class: "halo", r: r + 3 * k}, g);
    svgEl("circle", {class: "mark", r: r + 5 * k}, g);
    svgEl("circle", {class: "ring", r: r + 3 * k}, g);
    svgEl("circle", {class: "state", r: r + 2 * k}, g);
    drawSymbol(a, g, r);
    if (a._pinned) {
      const pin = svgEl("text", {class: "pin-mark", transform: "translate(" + (r + 2 * k) + " " + (-r) + ") scale(" + k + ")"}, g);
      pin.textContent = "◆";
    }
    const doing = nodeDoing(a, field);
    const title = svgEl("title", {}, g); title.textContent = a.title + "\n" + doing + "\n" + "last activity " + field.relativeTime(field.lastActivity(a)) + " · started " + new Date(a.createdAt).toLocaleDateString() + (parentAgent ? "\nFrom " + (parentAgent.name || parentAgent.title) : "") + (kids.length ? "\n" + kids.length + " children" : "") + (a._pinned ? "\nPinned freely: position overrides phase" : "") + (a.domains?.length ? "\nReported domain: " + a.domains.join(", ") : "") + (a.workspace ? "\n" + a.workspace : "");
    if (!far || !state.focus) {
      const label = svgEl("g", {class: "node-caption"}, g);
      svgEl("rect", {class: "label-paper"}, label);
      svgEl("text", {class: "node-label" + (hubView ? " hub-label" : "")}, label);
      svgEl("text", {class: "node-doing"}, label);
    }
    g.addEventListener("pointerdown", e => e.stopPropagation());
    const emphasize = id => {
      if (painting || field !== currentField || !svg.contains(g)) return;
      state.hovered = id;
      drawLineage(id || state.selected || state.hub);
      resolveLabels(field);
    };
    g.addEventListener("pointerenter", () => emphasize(a.id));
    g.addEventListener("focus", () => emphasize(a.id));
    g.addEventListener("blur", () => emphasize(null));
    g.addEventListener("pointerleave", () => { if (document.activeElement !== g) emphasize(null); });
    const activate = () => inspectAgent(a.id);
    g.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); activate(); } });
    if (far) { g.addEventListener("click", activate); nodeEls.set(a.id, g); return; }
    let pointerPosition;
    drag(g, {onStart: () => { pointerPosition = {x: a._x, y: a._y}; }, onMove: ({mx, my}) => {
      state.fitted = false;
      const {dx, dy} = toCanvas(mx, my); pointerPosition.x += dx; pointerPosition.y += dy;
      const relative = {x: pointerPosition.x - c.x, y: pointerPosition.y - c.y};
      const drop = c.positions.get(a.id).free ? relative : projectPoint(c, relative, true);
      radial.drag(c.key, a.id, drop.x, drop.y);
      placeMembers(c, field);
      for (const member of c.members) {
        const el = nodeEls.get(member.id); if (el) { el.getAnimations().forEach(animation => animation.cancel()); el.setAttribute("transform", `translate(${member._x} ${member._y})`); }
      }
      drawLineage(a.id); resolveLabels(field);
    }, onEnd: ({dragged}) => { if (dragged) { lastDraw.clear(); inspectAgent(a.id); } else activate(); }});
    nodeEls.set(a.id, g);
  }
  // Solve in screen coordinates, reserving the printed names before placing
  // individual thread labels. Never let a low priority name cover a mark.
  const measureContext = document.createElement("canvas").getContext?.("2d");
  function captionMetrics() {
    const style = window.getComputedStyle?.(svg);
    const font = style?.fontFamily || "system-ui";
    const textSize = parseFloat(style?.getPropertyValue("--text-sm")) || 12;
    const nameSize = parseFloat(style?.getPropertyValue("--text-base")) || 14;
    function line(size) {
      if (measureContext) measureContext.font = "600 " + size + "px " + font;
      const sample = measureContext?.measureText("Ag");
      const descent = sample?.fontBoundingBoxDescent ?? Math.ceil(size * .22);
      return {descent, height: (sample?.fontBoundingBoxAscent ?? Math.ceil(size * .93)) + descent};
    }
    const name = line(nameSize), count = line(textSize);
    const height = Math.max(targetSize(), name.height + count.height + 4);
    return {font, textSize, nameSize, height, nameY: height - count.height - name.descent - 2, countY: height - count.descent - 1};
  }
  function resolveLabels(field) {
    const view = state.destination || state.view, k = px(), width = W(), height = H();
    const x = n => (n - view.x) / k, y = n => (n - view.y) / k;
    const metrics = captionMetrics();
    const {font, textSize, nameSize} = metrics;
    function measure(value, size = textSize) {
      if (!measureContext) return value.length * size * .6;
      measureContext.font = "600 " + size + "px " + font;
      return Math.ceil(measureContext.measureText(value).width);
    }
    function shorten(value, max, size) {
      if (measure(value, size) <= max) return value;
      const chars = Array.from(value);
      let lo = 0, hi = chars.length;
      while (lo + 1 < hi) {
        const mid = (hi + lo) >> 1;
        if (measure(chars.slice(0, mid).join("") + "…", size) <= max) lo = mid;
        else hi = mid;
      }
      return chars.slice(0, lo).join("") + "…";
    }
    const occupied = [], top = phaseHeight() + 2, lateral = columnKey();
    const side = phaseWidth();
    if (side) occupied.push({x: width - side, y: 0, w: side, h: height});
    const clear = box => box.x >= 2 && box.y >= top && box.x + box.w <= width - 2 && box.y + box.h <= height - 2 &&
      !occupied.some(other => other.x < box.x + box.w && box.x < other.x + other.w && other.y < box.y + box.h && box.y < other.y + other.h);
    const focused = clusters.get(state.focus), far = !focused;
    const members = focused ? focused.members : field.agents;
    const positions = new Map();
    for (const a of members) {
      const point = far ? a._overview : {x: a._x, y: a._y};
      const cx = x(point.x), cy = y(point.y);
      const radius = radiusFor(a, far, k) / k + (a._pinned || field.children(a.id).length && a.parentId ? 10 : 5);
      const mark = {x: cx - radius, y: cy - radius, w: radius * 2, h: radius * 2};
      positions.set(a.id, {cx, cy, radius, mark});
      if (!lateral || !foldedFinished(field, a) || phaseMatches(a)) occupied.push(mark);
    }
    const singleHeight = Math.max(targetSize(), nameSize * 1.6);
    const regions = far ? new Map([...clusters.values()].map(c => [c, overviewBounds(c)])) : null;
    for (const c of focused ? [focused] : indexOrder()) {
      const bounds = focused ? territoryBounds(c) : regions.get(c);
      const cx = x(c.x), cy = y(c.y);
      const parent = focused ? svg : c.hull;
      let caption = parent.querySelector(".domain-caption");
      if (!caption) {
        caption = svgEl("g", {class: "domain-caption " + (focused ? "detail-caption" : "overview-caption"), "data-domain": c.key}, parent);
        svgEl("rect", {class: "caption-hit"}, caption);
        svgEl("text", {class: "cluster-label", "text-anchor": "middle"}, caption);
        if (far) {
          const counts = svgEl("text", {class: "territory-count", "text-anchor": "middle"}, caption);
          svgEl("tspan", {class: "thread-total"}, counts).textContent = c.totalLabel;
          if (c.needsLabel) svgEl("tspan", {class: "needs-count"}, counts).textContent = " · " + c.needsLabel;
        }
      }
      const label = caption.querySelector(".cluster-label"), counts = caption.querySelector(".territory-count");
      const prefix = c.reference + " · ";
      const countWidth = far ? measure(c.totalLabel + (c.needsLabel ? " · " + c.needsLabel : "")) : 0;
      let placed = null;
      // Prefer the complete two-line heading. In tight quarters keep the
      // name intact before giving space to counts also present in the index.
      const limit = Math.min(260, width - 24);
      for (const max of far ? [null, limit, 148, 98, 0] : [limit, 148, 98, 0]) {
        const includeCounts = max === null;
        const text = includeCounts ? prefix + c.label : max ? prefix + shorten(c.label, max - measure(prefix, nameSize), nameSize) : c.reference;
        const w = Math.max(targetSize(), Math.max(measure(text, nameSize), includeCounts ? countWidth : 0) + 12);
        const h = includeCounts ? metrics.height : singleHeight;
        const left = Math.max(3, Math.min(width - w - 3, cx - w / 2));
        const above = y(bounds.top) - h - (includeCounts ? 1 : 2);
        // Avoid a second line if it would put the name closer to a
        // neighboring contour than its own, especially after manual drags.
        if (includeCounts) {
          if (left + w / 2 < x(bounds.left) || left + w / 2 > x(bounds.right)) continue;
          const baseline = above + metrics.nameY, clearance = y(bounds.top) - baseline;
          let crowded = false;
          for (const [other, b] of regions) {
            if (other === c) continue;
            const dx = Math.max(0, x(b.left) - left - w, left - x(b.right));
            const dy = Math.max(0, y(b.top) - baseline, above - y(b.bottom));
            if (Math.hypot(dx, dy) < clearance - .5) { crowded = true; break; }
          }
          if (crowded) continue;
        }
        const before = [x(bounds.left) - w - 2, cy - h / 2], after = [x(bounds.right) + 2, cy - h / 2];
        const vertical = [[left, above], [left, y(bounds.bottom) + 2], [left, above + h]];
        const candidates = includeCounts ? [[left, above]] : side ? [before, after, ...vertical] : [...vertical, after, before];
        if (lateral) candidates.unshift([before[0], top + 2], [after[0], top + 2]);
        placed = candidates.map(([x, y]) => ({x, y, w, h})).find(clear);
        if (!placed) continue;
        occupied.push(placed);
        label.textContent = text;
        label.setAttribute("y", includeCounts ? metrics.nameY : h / 2 + nameSize * .34);
        counts?.classList.toggle("unplaced", !includeCounts);
        if (includeCounts) counts.setAttribute("y", metrics.countY);
        const offset = {x: (placed.x + w / 2 - cx) * k, y: (placed.y - cy) * k};
        c.captionOffset = offset;
        caption.setAttribute("transform", "translate(" + (c.x + offset.x) + " " + (c.y + offset.y) + ") scale(" + k + ")");
        const hit = caption.querySelector("rect");
        hit.setAttribute("x", -w / 2); hit.setAttribute("width", w); hit.setAttribute("height", h);
        break;
      }
      caption.classList.toggle("unplaced", !placed);
    }
    const active = a => a.id === state.hovered || a.id === state.selected || a.id === state.highlight;
    const rank = a => a.id === state.selected ? 0 : active(a) ? 1 : field.needsUser(a) ? 2 : a.id === state.hub ? 3 : a._family === state.hub ? 4 : 5;
    const edges = [], outlines = new Map();
    if (focused) for (const a of members) {
      const parent = positions.get(a.parentId);
      if (parent && (!foldedFinished(field, a) || phaseMatches(a))) edges.push([parent, positions.get(a.id)]);
      if (a._pinned) edges.push([{cx: x(a._home.x), cy: y(a._home.y)}, positions.get(a.id)]);
    }
    // Use the same sampled boundary as the painted territory. With no
    // boundary crossing, one interior point establishes ownership.
    function outline(c) {
      if (!outlines.has(c)) {
        const scale = far ? c.overviewRadius / c.r : 1;
        const points = AtlasLayout.contour(c.geometry).map(p => ({cx: x(c.x + p.x * scale), cy: y(c.y + p.y * scale)}));
        outlines.set(c, points.slice(1).map((point, i) => [points[i], point]));
      }
      return outlines.get(c);
    }
    function crosses(box, segments, margin) {
      const left = box.x - margin, right = box.x + box.w + margin;
      const top = box.y - margin, bottom = box.y + box.h + margin;
      return segments.some(([p, q]) => {
        if (Math.max(p.cx, q.cx) < left || Math.min(p.cx, q.cx) > right ||
            Math.max(p.cy, q.cy) < top || Math.min(p.cy, q.cy) > bottom) return false;
        // Clip the line to the horizontal extent, then test its vertical span.
        if (p.cx === q.cx) return true;
        const slope = (q.cy - p.cy) / (q.cx - p.cx);
        const y0 = p.cy + (Math.max(left, Math.min(p.cx, q.cx)) - p.cx) * slope;
        const y1 = p.cy + (Math.min(right, Math.max(p.cx, q.cx)) - p.cx) * slope;
        return Math.max(y0, y1) >= top && Math.min(y0, y1) <= bottom;
      });
    }
    function balancedLines(name) {
      let result, shortest = Infinity;
      for (const space of name.matchAll(/\s+/g)) {
        const split = space.index + space[0].length;
        if (!space.index || split === name.length) continue;
        const lines = [name.slice(0, split), name.slice(split)];
        const length = Math.max(...lines.map(line => measure(line)));
        if (length < shortest) { result = lines; shortest = length; }
      }
      return result;
    }
    function intersectsLink([p, q]) {
      const turn = (a, b, v) => (b.cx - a.cx) * (v.cy - a.cy) - (b.cy - a.cy) * (v.cx - a.cx);
      return edges.some(([a, b]) => turn(p, q, a) * turn(p, q, b) < 0 && turn(a, b, p) * turn(a, b, q) < 0);
    }
    for (const a of [...members].sort((a, b) => rank(a) - rank(b))) {
      const el = nodeEls.get(a.id), caption = el?.querySelector(".node-caption");
      if (!caption) continue;
      el.classList.add("label-hidden");
      const eligible = state.labels === "on" || state.labels === "needs" && field.needsUser(a)
        || state.labels === "auto" && (field.needsUser(a) || focused && (a._band !== "finished" || a._family === state.hub));
      if (state.labels === "off" || (!eligible && !active(a)) || (foldedFinished(field, a) && !phaseMatches(a))) continue;
      const {cx, cy, radius, mark} = positions.get(a.id), gap = radius + (focused ? 5 : 2);
      const lineHeight = Math.ceil(textSize * 1.4);
      const detailBonus = far ? 3 : lineHeight;
      const doing = active(a) ? shorten(nodeDoing(a, field), 185, textSize) : "";
      const limit = Math.min(active(a) ? 320 : 225, width * .48);
      const territory = clusterOf(a.id), automatic = far && state.labels === "auto" && !active(a);
      const lengths = automatic ? [limit] : [limit, 120, 78];
      for (const maximum of lengths) {
        const name = shorten(a.title, maximum, textSize);
        if (automatic && name !== a.title) continue;
        let box, second, titleLines, best = Infinity;
        // Compare complete titles on one and two lines before abbreviating.
        const options = [];
        if (focused && maximum === limit && measure(a.title) <= 2 * limit) {
          const lines = balancedLines(a.title);
          if (lines && lines.every(line => measure(line) <= limit)) options.push({lines, detail: ""});
        }
        options.push({lines: [name], detail: ""});
        if (doing && maximum === limit) options.push({lines: [name], detail: doing});
        for (const {lines, detail} of options) {
          if (box && name !== a.title && titleLines.length > 1) break;
          const w = Math.max(...lines.map(line => measure(line)), measure(detail)) + 8;
          const h = (lines.length + Number(!!detail)) * lineHeight + 4;
          const consider = (left, top, exterior = false) => {
            const candidate = {x: left, y: top, w, h, exterior};
            const dx = Math.min(left + w, Math.max(left, cx)) - cx, dy = Math.min(top + h, Math.max(top, cy)) - cy;
            const distance = Math.hypot(dx, dy);
            let score = distance + Math.hypot(left + w / 2 - cx, top + h / 2 - cy) * .08
              + (lines.length - 1) * lineHeight * .45 - (detail ? detailBonus : 0);
            if (lateral && !exterior) score += width;
            if (exterior && (distance <= radius + 7 || distance > height / 2)) return;
            if (score >= best || !clear(candidate) || crosses(candidate, edges, 4)) return;
            if (focused) {
              if (crosses(candidate, edges, 7)) score += lineHeight;
              if (occupied.some(other => other !== mark && other.x < left + w + 5 && left < other.x + other.w + 5 &&
                  other.y < top + h + 5 && top < other.y + other.h + 5)) score += lineHeight;
            }
            const boundary = outline(territory);
            if (crosses(candidate, boundary, 2)) {
              if (automatic || exterior) return;
              score += lineHeight;
            }
            if (score >= best) return;
            if (focused && distance > radius + 7) {
              // Stop just outside both the mark and the padded text box.
              const along = d => ({cx: cx + dx * d / distance, cy: cy + dy * d / distance});
              candidate.leader = [along(radius), along(distance - 3)];
              if (occupied.some(other => other !== mark && crosses(other, [candidate.leader], 3))) return;
              if (lateral && intersectsLink(candidate.leader)) return;
            }
            if (automatic) {
              const u = left + w / 2, v = top + h / 2;
              let inside = false;
              for (const [p, q] of boundary) {
                if ((p.cy > v) !== (q.cy > v) && u < p.cx + (v - p.cy) * (q.cx - p.cx) / (q.cy - p.cy)) inside = !inside;
              }
              if (!inside) return;
            }
            best = score; box = candidate; second = detail; titleLines = lines;
          };
          const shifts = focused || active(a) ? [0, -.5, .5, -1, 1, -1.5, 1.5, -2, 2] : [0, -.5, .5];
          // The contour can taper considerably near its top and bottom. Fit
          // each label just beyond the widest part of its own vertical span.
          if (lateral) for (const shift of shifts) {
            const y0 = cy - h / 2 + shift * lineHeight;
            let left = Infinity, right = -Infinity;
            for (const [p, q] of outline(territory)) {
              if (Math.max(p.cy, q.cy) < y0 - 4 || Math.min(p.cy, q.cy) > y0 + h + 4) continue;
              left = Math.min(left, p.cx, q.cx); right = Math.max(right, p.cx, q.cx);
            }
            if (left > right) continue;
            consider(left - w - 6, y0, true);
            consider(right + 6, y0, true);
          }
          const distances = active(a) ? [gap, gap + lineHeight / 2, gap + lineHeight, gap + 1.5 * lineHeight, gap + 2 * lineHeight]
            : focused ? [gap, gap + lineHeight / 2, gap + lineHeight] : [gap];
          for (const distance of distances) for (const shift of shifts) {
            const top = cy - h / 2 + shift * lineHeight, left = cx - w / 2 + shift * w / 4;
            consider(cx + distance, top); consider(cx - distance - w, top);
            consider(left, cy - distance - h); consider(left, cy + distance);
          }
        }
        if (!box) continue;
        const paper = caption.querySelector(".label-paper");
        paper.setAttribute("x", -4); paper.setAttribute("y", -lineHeight * .8);
        paper.setAttribute("width", box.w); paper.setAttribute("height", box.h);
        occupied.push(box);
        caption.setAttribute("transform", "translate(" + (box.x - cx + 4) * k + " " + (box.y - cy + lineHeight * .8) * k + ") scale(" + k + ")");
        const label = caption.querySelector(".node-label");
        const alignEnd = box.exterior && box.x < cx;
        label.setAttribute("text-anchor", alignEnd ? "end" : "start");
        label.setAttribute("transform", "translate(" + (alignEnd ? box.w - 8 : 0) + " 0)");
        if (titleLines.length === 1) label.textContent = name;
        else {
          label.replaceChildren();
          titleLines.forEach((line, i) => { svgEl("tspan", {x: 0, y: i * lineHeight}, label).textContent = line; });
        }
        caption.querySelector(".label-leader")?.remove();
        if (box.leader) {
          const [p, q] = box.leader, left = box.x + 4, top = box.y + lineHeight * .8;
          svgEl("line", {class: "label-leader", x1: p.cx - left, y1: p.cy - top, x2: q.cx - left, y2: q.cy - top}, caption);
          edges.push(box.leader);
        }
        const detail = caption.querySelector(".node-doing");
        detail.setAttribute("y", lineHeight); detail.textContent = second;
        el.classList.remove("label-hidden");
        break;
      }
    }
  }
  function loadLayout(field) {
    if (storeKey && state.view) {
      const saved = Object.fromEntries(["level", "focus", "hub", "targetScale", "detailScale", "overviewScale", "fitted", "fitKey", "historyExpanded"].map(key => [key, state[key]]));
      cameras.set(storeKey, {...saved, view: state.destination || state.view});
    }
    cancelAnimationFrame(state.anim);
    Object.assign(state, {destination: null, phasePreview: null, historyExpanded: false, level: 0, focus: null, hub: null, view: null, highlight: null, hovered: null, selected: null, targetScale: null, detailScale: null, fitted: true, fitKey: null});
    storeKey = layoutKey(field.workspace);
    let positions = {}; try { positions = JSON.parse(localStorage.getItem(storeKey) || "{}") || {}; } catch { /* private mode */ }
    automaticArrangement = false;
    clusterPos.clear(); lastDraw.clear();
    try { radial = AtlasLayout.create(positions.radial || {}); } catch { radial = AtlasLayout.create(); }
    for (const [key, value] of Object.entries(positions.clusters || {})) clusterPos.set(key, value);
    if (cameras.has(storeKey)) {
      Object.assign(state, cameras.get(storeKey));
      if (!state.fitted) {
        const v = state.view, w = W() / state.targetScale, h = H() / state.targetScale;
        if (Math.abs(w - v.w) > .01 || Math.abs(h - v.h) > .01) state.view = {x: v.x + (v.w - w) / 2, y: v.y + (v.h - h) / 2, w, h};
      }
    }
  }
  function draw(animate = false, rebuild = true) {
    const field = currentField;
    const active = document.activeElement;
    const key = active && stageRoot.contains(active) ? active.dataset.atlasFocus : null;
    const indexPosition = key && rememberIndex(active);
    rememberRequest(active, indexPosition);
    const scroll = [panel.scrollTop, panel.querySelector(".directory")?.scrollTop, panel.querySelector(".requests-list")?.scrollTop];
    if (state.panel !== stageRoot.dataset.panel && (state.selected || state.hub)) {
      if (state.panel === "bottom") scroll[1] = returnPosition?.offset ?? scroll[0];
      else scroll[0] = scroll[1];
    }
    stageRoot.dataset.panel = state.panel;
    const previousPhases = phaseKey?.querySelector(".phase-list");
    const phaseScroll = [previousPhases?.scrollLeft, previousPhases?.scrollTop];
    painting = true;
    try {
      if (arrangementSize !== shallowSize() && canArrange()) {
        clusterPos.clear();
        rebuild = true;
      }
      // First placement and Reset must measure the overview with its controls
      // in place. An empty frame can fit a different number of columns.
      const initialOverview = rebuild && !state.focus && !clusterPos.size;
      if (initialOverview) drawToolbar(field);
      if (rebuild) layout(field);
      for (const id of ["selected", "highlight", "hovered"]) if (!field.byId(state[id])) state[id] = null;
      const subject = state.selected || state.highlight;
      if (subject && state.focus && clusterOf(subject)?.key !== state.focus) {
        state.focus = clusterOf(subject)?.key; state.fitted = true;
      }
      if (subject && (state.hub || state.selected)) {
        const root = rootOf(subject);
        state.hub = field.children(root.id).length ? root.id : null;
        state.level = state.hub ? 2 : 1;
      } else if (state.hub && (!field.children(state.hub).length || clusterOf(state.hub)?.key !== state.focus)) {
        state.hub = null; state.level = 1;
      }
      if (state.focus && !clusters.has(state.focus)) {
        Object.assign(state, {level: 0, focus: null, hub: null, fitted: true, fitKey: null});
      }
      if (!initialOverview) drawToolbar(field);
      if (state.fitted || !state.view) {
        const box = state.focus ? viewFor([clusters.get(state.focus)]) : allBounds();
        const signature = JSON.stringify(box);
        if (signature !== state.fitKey || !state.view) {
          state.fitKey = signature;
          state.detailScale = state.level > 0 ? W() / box.w : null;
          if (!state.level) state.overviewScale = W() / box.w;
          setView(box, animate);
        }
      }
      drawCanvas(field);
      drawPanel(field);
      applyView();
      panel.scrollTop = scroll[0] || 0;
      panel.querySelector(".directory").scrollTop = scroll[1] || 0;
      panel.querySelector(".requests-list").scrollTop = scroll[2] || 0;
      restoreRequest();
      if (phaseKey && phaseScroll.some(Boolean)) {
        const list = phaseKey.querySelector(".phase-list");
        list.scrollLeft = phaseScroll[0]; list.scrollTop = phaseScroll[1];
      }
    } finally { painting = false; }
    restoreFocus(key);
    restoreIndex(indexPosition);
    panel.onscroll?.();
  }
  function render(field, stage) {
    state.hovered = null;
    const changed = !currentField || currentField.workspace !== field.workspace;
    if (changed) loadLayout(field);
    currentField = field;
    assignFamilySymbols(field);
    AgentField.DOMAINS = [...new Set(field.agents.flatMap(a => a.domains).map(clusterKey))];
    if (!svg || !svg.isConnected) build(stage);
    draw();
  }

  const resize = () => {
    if (!stageRoot?.isConnected || !stageRoot.clientWidth || stageRoot.hidden || !currentField || painting) return;
    if (!state.fitted && state.view) {
      const v = state.view, w = W() / state.targetScale, h = H() / state.targetScale;
      setView({x: v.x + (v.w - w) / 2, y: v.y + (v.h - h) / 2, w, h}, false);
    }
    draw(false, false);
  };
  const resizeObserver = window.ResizeObserver ? new window.ResizeObserver(resize) : null;
  const escape = e => {
    if (e.key !== "Escape" || !stageRoot?.contains(document.activeElement) || !state.level) return;
    e.preventDefault(); e.stopPropagation();
    const shortcut = panelFrame.querySelector(".jump-requests");
    if (shortcut?.dataset.returning === "true" && panelFrame.contains(document.activeElement)) shortcut.onclick();
    else back();
  };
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
