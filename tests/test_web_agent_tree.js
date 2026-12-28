"use strict";
const test = require("node:test"), assert = require("node:assert/strict");
const Tree = require("../plugins/agent-coord/scripts/agent_coord/web/agent-tree.js");
const thread = (id, parent, extra = {}) => ({thread_id: id, title: id, browser_session: true, created_at: 100,
  attention: "now", status: "idle", response_state: "available", work_phase: "planning",
  ...(parent ? {creation_mode: "orchestration", created_by_thread_id: parent} : {}), ...extra});

test("the tree spans state, placement and group boundaries with fork lineage and no dispatch edges", () => {
  const records = [thread("root"), thread("child", "root", {attention: "later", project_id: "different"}),
    thread("closed", "child", {attention: "archived"}), thread("dispatch", "root", {creation_mode: null}),
    thread("fork", null, {forked_from: {thread_id: "root"}}), thread("unrelated", null, {project_id: "different"})];
  const tree = Tree.graph(records);
  assert.deepEqual(tree.family("root"), ["root", "child", "closed", "fork"]);
  assert.equal(tree.root("closed"), "root");
  assert.equal(tree.root("dispatch"), "dispatch");
  assert.equal(tree.root("fork"), "root");
  assert.equal(tree.relationships.get("fork"), "fork");
  assert.equal(tree.relationships.get("child"), "agent");
});
test("fork chains join their immediate source and preserve delegated descendants", () => {
  const tree = Tree.graph([thread("root"), thread("fork", null, {agent_parent_id: "root", forked_from: {thread_id: "root"}}),
    thread("nested", null, {forked_from_thread_id: "fork"}), thread("agent", "fork")]);
  const layout = Tree.layout(tree, "root");
  assert.equal(tree.root("nested"), "root");
  assert.deepEqual(layout.edges.filter(e => e.relationship === "fork").map(e => [e.from, e.to]),
    [["root", "fork"], ["fork", "nested"]]);
  assert.deepEqual(Tree.layout(tree, "root", new Set(["fork"])).nodes.map(n => n.id).sort(), ["fork", "root"]);
  const inaccessible = Tree.graph([thread("root"), thread("fork", null, {agent_parent_id: null, forked_from: {thread_id: "root"}})]);
  assert.equal(inaccessible.root("fork"), "fork", "the family endpoint controls workspace visibility");
});
test("missing parents, self links, and historical cycles cannot trap tree navigation", () => {
  const tree = Tree.graph([thread("a", "b"), thread("b", "a"), thread("c", "b"),
    thread("missing", "unavailable"), thread("self", "self")]);
  assert.deepEqual(tree.family(tree.root("c")).sort(), ["a", "b", "c"]);
  assert.equal(tree.root("missing"), "missing");
  assert.equal(tree.root("self"), "self");
  const forks = Tree.graph([thread("a", null, {forked_from_thread_id: "b"}),
    thread("b", null, {forked_from_thread_id: "a"})]);
  assert.deepEqual(forks.family(forks.root("a")).sort(), ["a", "b"]);
});
test("full cards have non-overlapping positions, first-level columns and connected deeper descendants", () => {
  const records = [thread("root"), thread("research", "root"), thread("writer", "root"), thread("coder", "root"),
    thread("test1", "coder"), thread("test2", "coder"), thread("nested", "test1")];
  const tree = Tree.graph(records), layout = Tree.layout(tree, "root");
  assert.equal(layout.nodes.length, records.length); assert.equal(layout.edges.length, records.length - 1);
  for (const a of layout.nodes) for (const b of layout.nodes) if (a !== b) {
    assert.ok(a.x + Tree.CARD_W <= b.x || b.x + Tree.CARD_W <= a.x || a.y + Tree.CARD_H <= b.y || b.y + Tree.CARD_H <= a.y,
      a.id + " overlaps " + b.id);
  }
  for (const edge of layout.edges) assert.ok(!/NaN|undefined/.test(edge.path));
  const after = Tree.layout(Tree.graph(records.map(t => ({...t, response_state: "working"}))), "root");
  assert.deepEqual(after, layout, "status changes preserve geometry");
  const collapsed = Tree.layout(tree, "root", new Set(["coder"]));
  assert.deepEqual(collapsed.nodes.map(n => n.id).sort(), ["coder", "research", "root", "writer"]);
});
test("large sibling groups wrap without overlapping nested branches or losing edges", () => {
  const records = [thread("root"), ...Array.from({length: 9}, (_, i) => thread("agent" + i, "root")),
    thread("nested", "agent0"), thread("deep", "nested"), thread("other", "agent4")];
  const layout = Tree.layout(Tree.graph(records), "root");
  const children = layout.nodes.filter(n => n.parent === "root");
  assert.equal(new Set(children.map(n => n.y)).size, 3);
  assert.equal(layout.edges.length, records.length - 1);
  for (const a of layout.nodes) for (const b of layout.nodes) if (a !== b) {
    assert.ok(a.x + Tree.CARD_W <= b.x || b.x + Tree.CARD_W <= a.x || a.y + Tree.CARD_H <= b.y || b.y + Tree.CARD_H <= a.y,
      a.id + " overlaps " + b.id);
  }
  for (const edge of layout.edges) assert.ok(!/NaN|undefined/.test(edge.path));
});
test("current running state supersedes a historical failure; stale asks do not require intervention", () => {
  assert.equal(Tree.status(thread("running", null, {response_state: "working", turn_completion: {status: "failed"}})).key, "running");
  assert.equal(Tree.status(thread("ask", null, {checkpoint: {id: 4, next_actor: "user", next_action: "Approve"}})).key, "waiting");
  assert.equal(Tree.status(thread("stale", null, {checkpoint_stale: true, checkpoint: {next_actor: "user", next_action: "Approve"}})).key, "idle");
  assert.equal(Tree.duration(thread("idle")), "");
});

function setup() {
  const doc = {activeElement: null};
  class Element {
    constructor(tag) {
      Object.assign(this, {tagName: tag, children: [], dataset: {}, attrs: {}, events: {}, className: "",
        style: {setProperty(k, v) { this[k] = v; }}, clientTop: 0, clientWidth: 900, clientHeight: 650});
    }
    get classList() { const read = () => new Set(this.className.split(/\s+/).filter(Boolean)); return {
      contains: n => read().has(n),
      add: n => { const s = read(); s.add(n); this.className = [...s].join(" "); },
      remove: n => { const s = read(); s.delete(n); this.className = [...s].join(" "); },
      toggle: (n, value) => { const s = read(); if (value ?? !s.has(n)) s.add(n); else s.delete(n); this.className = [...s].join(" "); }}; }
    append(...nodes) { for (const n of nodes) { n.remove?.(); this.children.push(n); n.parent = this; } }
    remove() { if (this.parent) this.parent.children = this.parent.children.filter(n => n !== this); this.parent = null; }
    replaceChildren(...nodes) { for (const n of this.children) n.parent = null; this.children = []; this.append(...nodes); }
    setAttribute(k, v) { this.attrs[k] = String(v); }
    removeAttribute(k) { delete this.attrs[k]; }
    matches(s) {
      if (s.includes(",")) return s.split(",").some(x => this.matches(x.trim()));
      if (s.startsWith(".")) return this.classList.contains(s.slice(1));
      if (s.startsWith("[role=")) return this.attrs.role === "treeitem";
      return this.tagName === s;
    }
    closest(s) { return this.matches(s) ? this : this.parent?.closest(s); }
    querySelector(s) { for (const n of this.children) { if (n.matches(s)) return n; const found = n.querySelector(s); if (found) return found; } return null; }
    contains(n) { return this === n || this.children.some(c => c.contains(n)); }
    addEventListener(k, f) { this.events[k] = f; }
    getBoundingClientRect() {
      if (this.dataset.requestId) {
        const top = this.parent.children.indexOf(this) * 44 - this.parent.scrollTop;
        return {left: 0, top, width: 300, height: 44};
      }
      return {left: 0, top: 0, width: this.clientWidth, height: this.clientHeight};
    }
    focus() { doc.activeElement = this; }
  }
  doc.createElement = tag => new Element(tag); doc.createElementNS = (_, tag) => new Element(tag);
  const timers = new Map(); let timerId = 0;
  const window = {setTimeout(fn) { timers.set(++timerId, fn); return timerId; }, clearTimeout(id) { timers.delete(id); }};
  const selected = [], panel = new Tree.Panel({document: doc, window, host: doc.createElement("div"), onSelect: id => selected.push(id)});
  return {panel, selected, doc, timers, window};
}
test("only fork connectors are dotted and fork cards describe their source accessibly", () => {
  const {panel, selected} = setup();
  const records = [thread("root"), thread("agent", "root"), thread("fork", null, {forked_from: {thread_id: "root"}})];
  panel.update(records, "root", "root");
  assert.equal(panel.svg.children.length, 2);
  assert.equal(panel.svg.children[0].classList.contains("agent-tree-fork"), false);
  assert.equal(panel.svg.children[1].classList.contains("agent-tree-fork"), true);
  assert.match(panel.cardEls.get("fork").attrs["aria-label"], /Forked from root/);
  const card = panel.cardEls.get("fork");
  card.onclick({target: card});
  assert.deepEqual(selected, ["fork"]);
  panel.update(records, "root", "fork");
  assert.equal(panel.cardEls.get("fork"), card);
  assert.equal(card.attrs["aria-selected"], "true");
  panel.update(records.map(t => t.thread_id === "fork" ? thread("fork", "root") : t), "root", "fork");
  assert.equal(panel.svg.children.some(path => path.classList.contains("agent-tree-fork")), false,
    "relationship updates redraw connectors even when card geometry stays the same");
});
test("large trees start readable and explicit fit still shows the full tree", () => {
  const {panel} = setup();
  panel.viewport.clientWidth = 600; panel.viewport.clientHeight = 400;
  const records = [thread("root"), ...Array.from({length: 12}, (_, i) => thread("agent" + i, "root"))];
  panel.update(records, "root", "root");
  assert.equal(panel.view.scale, 1);
  assert.ok(panel.view.y + panel.positioned.nodes.find(n => n.id === "root").y * panel.view.scale >= 0);
  panel.fit();
  assert.ok(panel.view.scale < .7);
  assert.ok(panel.positioned.width * panel.view.scale <= panel.viewport.clientWidth);
  assert.ok(panel.positioned.height * panel.view.scale <= panel.viewport.clientHeight);
  panel.update(records, "root", "root");
  assert.equal(panel.view.fullFit, true);
  const another = setup().panel;
  another.viewport.clientWidth = 600; another.viewport.clientHeight = 400;
  another.update(records, "root", "root");
  another.update(records, "root", "agent9");
  const selected = another.positioned.nodes.find(n => n.id === "agent9");
  assert.ok(another.view.y + selected.y * another.view.scale >= 0);
  assert.ok(another.view.y + (selected.y + Tree.CARD_H) * another.view.scale <= 400);
});
test("selection updates reuse card elements and camera; folding and keyboard navigation preserve the full root", () => {
  const {panel, selected, doc} = setup();
  const records = [thread("root"), thread("child", "root"), thread("grandchild", "child")];
  panel.update(records, "root", "root");
  const child = panel.cardEls.get("child");
  panel.zoom(1.25); const camera = {...panel.view};
  child.onclick({target: child}); assert.deepEqual(selected, ["child"]);
  panel.update(records, "root", "child");
  assert.equal(panel.root, "root"); assert.equal(panel.cardEls.get("child"), child);
  assert.equal(child.attrs["aria-selected"], "true"); assert.equal(panel.view.x, camera.x);
  panel.fold("child"); assert.equal(panel.cardEls.has("grandchild"), false);
  panel.update(records, "root", "child"); assert.equal(panel.cardEls.has("grandchild"), false);
  let prevented = false;
  panel.keydown({key: "ArrowRight", target: child, preventDefault() { prevented = true; }});
  assert.equal(prevented, true); assert.equal(panel.cardEls.has("grandchild"), true);
  panel.keydown({key: "ArrowRight", target: child, preventDefault() {}});
  assert.equal(doc.activeElement.dataset.agentId, "grandchild");
  panel.keydown({key: "Enter", target: doc.activeElement, preventDefault() {}});
  assert.equal(selected.at(-1), "grandchild");
});
test("attention control reveals a folded failed descendant before selecting it", () => {
  const {panel, selected} = setup();
  const records = [thread("root"), thread("child", "root"), thread("failed", "child", {response_state: "failed"})];
  panel.update(records, "root", "root"); panel.fold("child"); panel.findAttention();
  assert.equal(panel.cardEls.has("failed"), true); assert.equal(selected.at(-1), "failed");
  assert.equal(panel.root, "root");
});

test("live messages travel in both directions and between siblings without changing selection or camera", () => {
  const {panel, timers, doc} = setup();
  // The mobile sheet retains the original branching diagram.
  doc.body = doc.createElement("body");
  doc.body.classList.add("mobile-chat");
  panel.update([thread("root"), thread("left", "root"), thread("right", "root")], "root", "left");
  panel.zoom(1.25); const camera = {...panel.view};
  panel.message({messageId: 1, threadId: "root", recipientId: "left"});
  const route = panel.messages.get(1).group.children[0].attrs.d;
  assert.match(route, /^M[\d.]+,180 C/); // Starts at the parent's bottom edge.
  panel.message({messageId: 2, threadId: "left", recipientId: "root"});
  assert.match(panel.messages.get(2).group.children[0].attrs.d, /^M[\d.]+,244 C/); // Child's top edge.
  panel.message({messageId: 3, threadId: "left", recipientId: "right"});
  assert.match(panel.messages.get(3).group.children[0].attrs.d, /^M260,320 C/);
  assert.equal(panel.messageStatus.textContent, "left → right: message sent");
  assert.equal(panel.selected, "left"); assert.deepEqual(panel.view, camera);
  panel.message({messageId: 3, threadId: "left", recipientId: "right"});
  assert.equal(panel.messages.size, 3);
  for (const finish of [...timers.values()]) finish();
  assert.equal(panel.messages.size, 0); assert.equal(panel.messageSvg.children.length, 0); assert.equal(timers.size, 0);
});

test("collapsed branches receive messages at the visible ancestor and unrelated families do not animate", () => {
  const {panel, timers} = setup();
  panel.update([thread("root"), thread("left", "root"), thread("leaf", "left"), thread("right", "root"), thread("other")], "root", "root");
  panel.fold("left");
  const camera = {...panel.view};
  panel.message({messageId: 1, threadId: "leaf", recipientId: "right"});
  assert.equal(panel.messages.size, 1); assert.equal(panel.cardEls.has("leaf"), false);
  assert.deepEqual(panel.view, camera);
  panel.message({messageId: 2, threadId: "leaf", recipientId: "left"});
  panel.message({messageId: 3, threadId: "root", recipientId: "other"});
  panel.message({messageId: 4, threadId: "missing", recipientId: "right"});
  assert.equal(panel.messages.size, 1);
  panel.fold("left"); // Layout changes invalidate paths and release timers.
  assert.equal(panel.messages.size, 0); assert.equal(timers.size, 0);
});

test("reduced motion shows a static directional cue and bursts keep a bounded overlay", () => {
  const {panel, window, timers} = setup();
  window.matchMedia = () => ({matches: true});
  panel.update([thread("root"), thread("child", "root")], "root", "root");
  for (let messageId = 1; messageId <= 30; messageId++) panel.message({messageId, threadId: "root", recipientId: "child"});
  assert.equal(panel.messages.size, 16); assert.equal(timers.size, 16);
  assert.equal(panel.messageSvg.children.length, 16);
  assert.equal(panel.messages.get(30).group.children.some(el => el.tagName === "circle"), false);
  panel.clearMessages(); assert.equal(timers.size, 0); assert.equal(panel.messageSvg.children.length, 0);
});

function setupController(records, selected = "root", response, {compact = true} = {}) {
  const fs = require("node:fs"), vm = require("node:vm");
  const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");
  const elements = new Map(), storage = new Map();
  const c = {state: {selected, sessions: records}, errors: [], requests: [], storage,
    compactContext: {matches: compact, addEventListener() {}},
    document: {activeElement: null}, window: {}, localStorage: {getItem: k => storage.get(k), setItem: (k, v) => storage.set(k, String(v))},
    $: id => {
      if (!elements.has(id)) {
        const classes = new Set(), props = new Map(), attrs = new Map();
        elements.set(id, {hidden: false, open: false, classes, props, attrs,
          classList: {
            add: n => classes.add(n),
            toggle: (n, v) => { if (v ?? !classes.has(n)) classes.add(n); else classes.delete(n); },
            remove: n => classes.delete(n),
            contains: n => classes.has(n),
          },
          style: {setProperty: (k, v) => props.set(k, v), getPropertyValue: k => props.get(k)},
          setAttribute: (k, v) => attrs.set(k, String(v)),
          getAttribute: k => attrs.get(k),
          addEventListener() {},
          contains: () => false,
          setPointerCapture() {},
          getBoundingClientRect: () => ({left: 0, right: 1200, width: 1200}),
          focus() {}});
      }
      return elements.get(id);
    },
    get collapsed() { return c.$("context-panel").hidden; },
    AgentTree: {...Tree, Panel: class { update() {} fit() {} clearMessages() {} message(params) { c.messages.push(params); } }}, messages: [],
    isSessionDraft: () => c.state.selected === "new-session", threadPath: id => "threads/" + id,
    renderStatus() {}, renderList() {}, showError: error => c.errors.push(error), action: fn => fn(),
    api: path => {
      c.requests.push(path);
      if (path.includes("new-session")) return Promise.reject(new Error("Work thread not found."));
      const loaded = response ? response(path) : Promise.resolve({root_thread_id: Tree.graph(records).root(selected), data: records});
      return loaded.then(result => {
        const tree = Tree.graph(result.data);
        return {...result, data: result.data.map(t => ({...t, agent_parent_id: tree.parents.get(t.thread_id) || null}))};
      });
    }};
  c.document.body = c.$("body");
  c.state.threadTabs = {selected, items: [{thread_id: selected}],
    setTree(root, open) { const item = this.items.find(t => t.thread_id === this.selected);
      if (item) Object.assign(item, {tree_root: root, tree_open: open}); }};
  vm.runInNewContext(source.slice(source.indexOf("function setupAgentTree()"), source.indexOf("\nif (typeof AgentTree !== \"undefined\") setupAgentTree();")) + "\nsetupAgentTree();", c);
  c.controller = c.state.agentTreeController;
  c.controller.inventory(records);
  return c;
}

test("only a visible Agents panel handles live send events", async () => {
  const c = setupController([thread("root"), thread("child", "root")]);
  const send = {messageId: 1, threadId: "root", recipientId: "child"};
  c.controller.message(send); assert.equal(c.messages.length, 0);
  c.controller.bind(); await c.controller.load();
  c.controller.message(send); assert.equal(c.messages.length, 0, "collapsed side panel skips live send animations");
  await c.controller.open("root");
  c.controller.message(send); assert.equal(c.messages.length, 1);
  c.document.hidden = true; c.controller.message(send); assert.equal(c.messages.length, 1);
  c.document.hidden = false; c.controller.setMode("context");
  c.controller.message(send); assert.equal(c.messages.length, 1);
});

test("opening either a parent or leaf conversation defaults to Agents mode without auto-expanding the side panel", async () => {
  const records = [thread("root"), thread("child", "root")];
  for (const selected of ["root", "child"]) {
    const c = setupController(records, selected);
    c.controller.bind(); await c.controller.load();
    assert.equal(c.$("panel-agents").hidden, false);
    assert.equal(c.$("panel-context").hidden, false);
    assert.equal(c.controller.mode, "agents");
    assert.equal(c.controller.root, "root");
    assert.equal(c.collapsed, true);
    assert.equal(c.state.threadTabs.items[0].tree_open, false);
  }
});

test("family discovery includes an archived ancestor missing from overview inventory", async () => {
  const child = thread("child", "root");
  const c = setupController([child], "child", () => Promise.resolve({root_thread_id: "root",
    data: [thread("root", null, {attention: "archived"}), child]}));
  c.controller.bind(); await c.controller.load();
  assert.equal(c.$("panel-agents").hidden, false);
  assert.equal(c.$("panel-context").hidden, false);
  assert.equal(c.controller.mode, "agents");
  assert.equal(c.controller.root, "root");
  assert.equal(c.collapsed, true);
});

test("fork-only families prepare the Agents mode without auto-opening the panel, including an archived source absent from inventory", async () => {
  const source = thread("source"), fork = thread("fork", null, {forked_from: {thread_id: "source"}});
  for (const selected of ["source", "fork"]) {
    const c = setupController([source, fork], selected);
    c.controller.bind(); await c.controller.load();
    assert.equal(c.controller.mode, "agents");
    assert.equal(c.controller.root, "source");
    assert.equal(c.collapsed, true);
  }
  const c = setupController([fork], "fork", () => Promise.resolve({root_thread_id: "source",
    data: [{...source, attention: "archived"}, fork]}));
  c.controller.bind(); await c.controller.load();
  assert.equal(c.controller.mode, "agents");
  assert.equal(c.controller.root, "source");
  assert.equal(c.controller.tree.relationships.get("fork"), "fork");
});

test("a standalone conversation hides both tabs without forcing the context panel open", async () => {
  const c = setupController([thread("root")]);
  c.controller.bind(); await c.controller.load();
  assert.equal(c.$("panel-agents").hidden, true);
  assert.equal(c.$("panel-context").hidden, true);
  assert.equal(c.controller.mode, "context");
  assert.equal(c.collapsed, true);
  assert.equal(c.state.threadTabs.items[0].tree_root, undefined);
  await c.controller.open("root");
  assert.equal(c.$("panel-agents").hidden, true);
  assert.equal(c.$("panel-context").hidden, true);
  assert.equal(c.controller.mode, "context");
  let focused = 0, clicked = 0;
  c.$("panel-agents").focus = () => { focused++; };
  c.$("panel-agents").click = () => { clicked++; };
  c.$("panel-context").onkeydown({key: "ArrowLeft", preventDefault() {}});
  assert.equal(focused, 0);
  assert.equal(clicked, 0);
});

test("switching conversations and changing child lists hides or restores the Agents tab without leaving a hidden tab selected", async () => {
  const parent = thread("root"), child = thread("child", "root"), solo = thread("solo");
  let family = [parent, child];
  const c = setupController([parent, child, solo], "root", path => Promise.resolve(
    path.includes("solo") ? {root_thread_id: "solo", data: [solo]} : {root_thread_id: "root", data: family}));
  c.controller.bind(); await c.controller.load();
  assert.equal(c.$("panel-agents").hidden, false);
  assert.equal(c.$("panel-context").hidden, false);
  assert.equal(c.controller.mode, "agents");

  // Switching to a standalone conversation hides Agents and selects Context, even with preservePanel.
  c.state.selected = "solo"; c.state.threadTabs.selected = "solo"; c.state.threadTabs.items.push({thread_id: "solo"});
  c.controller.bind({preservePanel: true}); await c.controller.load();
  assert.equal(c.$("panel-agents").hidden, true);
  assert.equal(c.$("panel-context").hidden, true);
  assert.equal(c.controller.mode, "context");

  // Switching back to a conversation with app agents restores the Agents tab.
  c.state.selected = "root"; c.state.threadTabs.selected = "root";
  c.controller.bind(); await c.controller.load();
  assert.equal(c.$("panel-agents").hidden, false);
  assert.equal(c.$("panel-context").hidden, false);
  assert.equal(c.controller.mode, "agents");

  // If the child list changes, both tabs hide and focus leaves the hidden control.
  let focusReturned = false;
  c.document.activeElement = c.$("panel-agents");
  c.$("toggle-context").focus = () => { focusReturned = true; };
  family = [parent];
  c.controller.inventory([parent, solo], []);
  await c.controller.load();
  assert.equal(c.$("panel-agents").hidden, true);
  assert.equal(c.$("panel-context").hidden, true);
  assert.equal(c.controller.mode, "context");

  assert.equal(focusReturned, true);

  // When a child app agent appears, the Agents tab is restored.
  family = [parent, child];
  c.controller.inventory([parent, child, solo], []);
  assert.equal(c.$("panel-agents").hidden, false);
  assert.equal(c.$("panel-context").hidden, false);
});

test("late family discovery respects explicit Context and close choices", async () => {
  for (const choice of ["panel-context", "close-context-panel"]) {
    let resolve;
    const c = setupController([thread("root")], "root", () => new Promise(yes => { resolve = yes; }));
    c.controller.bind(); const loaded = c.controller.load();
    c.$(choice).onclick();
    resolve({root_thread_id: "root", data: [thread("root"), thread("child", "root")]});
    await loaded;
    assert.equal(c.$("panel-agents").hidden, false);
    assert.equal(c.$("panel-context").hidden, false);
    assert.equal(c.controller.mode, "context");
    assert.equal(c.collapsed, true);
  }
});

test("on a phone, opening a conversation with agents lands on the conversation; the tree waits in the panel", async () => {
  const c = setupController([thread("root"), thread("child", "root")]);
  let opened = 0;
  c.state.mobileChat = {matches: true, open() { opened++; }, layoutContext() {}};
  const collapsed = c.collapsed;
  c.controller.bind(); await c.controller.load();
  assert.equal(opened, 0, "the thread sheet does not open over the conversation");
  assert.equal(c.collapsed, collapsed, "the default does not expand the context panel");
  assert.equal(c.controller.mode, "agents", "thread options open on the tree when asked");
  c.state.selected = "child";
  c.controller.bind({preservePanel: true}); await c.controller.load();
  assert.equal(c.controller.mode, "agents");
  assert.equal(opened, 0);
  c.controller.setMode("context");
  c.controller.bind({preservePanel: true}); await c.controller.load();
  assert.equal(c.controller.mode, "context");
});

test("late responses from a previous conversation cannot open its tree in a standalone chat", async () => {
  const replies = new Map();
  const c = setupController([thread("root"), thread("solo")], "root", path => new Promise(resolve => replies.set(path, resolve)));
  c.controller.bind(); const previous = c.controller.load();
  c.state.selected = "solo"; c.state.threadTabs.selected = "solo"; c.state.threadTabs.items.push({thread_id: "solo"});
  c.controller.bind(); const current = c.controller.load();
  replies.get("threads/solo/agent-tree")({root_thread_id: "solo", data: [thread("solo")]}); await current;
  replies.get("threads/root/agent-tree")({root_thread_id: "root", data: [thread("root"), thread("child", "root")]}); await previous;
  assert.equal(c.controller.root, "solo");
  assert.equal(c.$("panel-agents").hidden, true);
  assert.equal(c.$("panel-context").hidden, true);
  assert.equal(c.controller.mode, "context");
  assert.equal(c.collapsed, true);
  assert.equal(c.state.threadTabs.items[1].tree_root, undefined);
});

test("creating a new draft session or switching conversations with an outstanding tree request immediately clears the tree and never requests new-session", async () => {
  const replies = new Map();
  const c = setupController([thread("root"), thread("child", "root")], "root", path => new Promise(resolve => replies.set(path, resolve)));
  c.controller.bind();
  assert.equal(c.controller.mode, "agents");
  assert.equal(c.$("panel-agents").hidden, false);
  assert.equal(c.$("panel-context").hidden, false);
  const previous = c.controller.load();

  // Switch to a new draft session while the previous conversation's tree request is still in flight.
  c.state.selected = "new-session";
  c.state.detail = {work_thread: {thread_id: "new-session", title: "New session", browser_session: true}};
  c.state.threadTabs.selected = "new-session";
  c.state.threadTabs.items.push(c.state.detail.work_thread);
  c.$("conversation").classList.add("session-draft");
  c.controller.bind();
  assert.equal(c.controller.mode, "context");
  assert.equal(c.controller.root, null);
  assert.equal(c.$("panel-agents").hidden, true);
  assert.equal(c.$("panel-context").hidden, true);
  assert.equal(c.$("context-panel").hidden, true);
  assert.equal(c.$("conversation").classList.contains("context-collapsed"), true);
  assert.equal(c.$("conversation").classList.contains("has-agent-tree"), false);
  assert.equal(c.$("conversation").classList.contains("agents-visible"), false);

  // Inventory refreshes while on the draft must not keep the old tree or query threads/new-session/agent-tree.
  c.controller.inventory([thread("root"), thread("child", "root")], []);
  assert.equal(c.requests.some(path => path.includes("new-session")), false);
  assert.deepEqual(c.errors, []);

  // When the delayed response from the previous conversation arrives, the draft remains clean.
  replies.get("threads/root/agent-tree")({root_thread_id: "root", data: [thread("root"), thread("child", "root")]});
  await previous;
  assert.equal(c.controller.mode, "context");
  assert.equal(c.controller.root, null);
  assert.equal(c.$("panel-agents").hidden, true);
  assert.equal(c.$("panel-context").hidden, true);
  assert.equal(c.$("context-panel").hidden, true);
  assert.deepEqual(c.errors, []);
});

test("thread actions such as Dismiss stay available beside the agent tree", () => {
  const fs = require("node:fs");
  const css = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/agent-tree.css"), "utf8");
  // No rule hides the whole action group, so Dismiss is never removed in Agents mode.
  assert.doesNotMatch(css, /\.session-actions\s*\{\s*display:\s*none;/);
  const blocks = [...css.matchAll(/@media\s*\(([^{]+)\)\s*\{((?:[^{}]*\{[^{}]*\})*[^{}]*)\}/g)];
  const trimming = blocks.filter(([, , body]) => /\.conversation\.agents-visible\s+\.session-actions\s*>\s*:not\(#handle-response\)\s*\{\s*display:\s*none;/.test(body));
  // Only the narrow side-by-side column trims secondary actions to Dismiss.
  assert.deepEqual(trimming.map(([, query]) => query.replace(/\s+/g, " ")), ["min-width: 721px) and (max-width: 1100px"]);
});

test("new draft sessions hide and collapse the Context panel across desktop and compact layouts, then restore appropriate Context access after the first message", async () => {
  const fs = require("node:fs");
  const agentTreeCss = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/agent-tree.css"), "utf8");
  // Desktop flex rules in agent-tree.css must exclude .session-draft so they never override .session-draft .context-panel { display: none }.
  assert.match(agentTreeCss, /\.conversation:not\(\.context-collapsed\):not\(\.session-draft\)\s+\.context-panel:not\(\.agents-mode\)\s*\{\s*display:\s*flex;/);
  assert.match(agentTreeCss, /\.conversation:not\(\.context-collapsed\):not\(\.session-draft\)\s+\.agent-panel-resize\s*\{\s*display:\s*block;/);

  // 1. Desktop (compact = false): transitioning from an existing chat with Context or Agents open to a new draft hides and collapses Context, then sending the first message restores Context.
  const desktop = setupController([thread("root"), thread("child", "root"), thread("created")], "root", undefined, {compact: false});
  desktop.controller.bind(); await desktop.controller.load();
  assert.equal(desktop.$("context-panel").hidden, false);
  assert.equal(desktop.$("conversation").classList.contains("context-collapsed"), false);
  assert.equal(desktop.controller.mode, "context");
  assert.equal(desktop.$("conversation").classList.contains("agents-visible"), false);

  // Enter new session draft.
  desktop.state.selected = "new-session";
  desktop.$("conversation").classList.add("session-draft");
  desktop.controller.bind();
  assert.equal(desktop.$("context-panel").hidden, true);
  assert.equal(desktop.$("conversation").classList.contains("context-collapsed"), true);
  assert.equal(desktop.$("conversation").classList.contains("agents-visible"), false);

  // First message transitions draft -> created thread: Context panel becomes available on desktop.
  desktop.state.selected = "created";
  desktop.$("conversation").classList.remove("session-draft");
  desktop.controller.bind();
  assert.equal(desktop.$("context-panel").hidden, false);
  assert.equal(desktop.$("conversation").classList.contains("context-collapsed"), false);

  // 2. Compact layout (<= 1100px, compact = true): automatic Agents opening in a parent chat does not persist a false uncollapsed preference into a new draft or a standalone conversation.
  const compact = setupController([thread("root"), thread("child", "root"), thread("solo")], "root", path => Promise.resolve(
    path.includes("solo") ? {root_thread_id: "solo", data: [thread("solo")]} : {root_thread_id: "root", data: [thread("root"), thread("child", "root")]}), {compact: true});
  compact.controller.bind(); await compact.controller.load();
  assert.equal(compact.controller.mode, "agents");
  assert.equal(compact.$("context-panel").hidden, true);
  assert.equal(compact.storage.get("agent-coord.context-collapsed"), undefined);

  // Opening a new draft from the Agents view hides the panel in compact layout too.
  compact.state.selected = "new-session";
  compact.$("conversation").classList.add("session-draft");
  compact.controller.bind();
  assert.equal(compact.$("context-panel").hidden, true);
  assert.equal(compact.$("conversation").classList.contains("context-collapsed"), true);

  // Navigating to a standalone conversation in compact layout keeps Context collapsed by default unless the user explicitly opened it.
  compact.state.selected = "solo";
  compact.$("conversation").classList.remove("session-draft");
  compact.controller.bind(); await compact.controller.load();
  assert.equal(compact.$("context-panel").hidden, true);
  assert.equal(compact.$("conversation").classList.contains("context-collapsed"), true);

  // Explicit user toggle persists across conversations, while still staying hidden on a new draft.
  compact.$("toggle-context").onclick();
  assert.equal(compact.storage.get("agent-coord.context-collapsed"), "false");
  assert.equal(compact.$("context-panel").hidden, false);
  compact.state.selected = "new-session";
  compact.$("conversation").classList.add("session-draft");
  compact.controller.bind();
  assert.equal(compact.$("context-panel").hidden, true);
  assert.equal(compact.$("conversation").classList.contains("context-collapsed"), true);
  compact.state.selected = "solo";
  compact.$("conversation").classList.remove("session-draft");
  compact.controller.bind();
  assert.equal(compact.$("context-panel").hidden, false);
});

test("both Context and Agents side panel modes support pointer and keyboard resizing with persisted widths", async () => {
  const c = setupController([thread("root"), thread("child", "root")]);
  const grip = c.$("agent-panel-resize"), conv = c.$("conversation");
  assert.equal(c.controller.mode, "context");
  assert.equal(grip.getAttribute("aria-label"), "Resize thread context panel");
  assert.equal(grip.getAttribute("aria-valuemin"), "220");
  assert.equal(grip.getAttribute("aria-valuemax"), "560");
  assert.equal(grip.getAttribute("aria-valuenow"), "340");

  // Pointer drag in Context mode updates --context-panel-width and persists to localStorage.
  grip.onpointerdown({pointerId: 1, preventDefault() {}});
  grip.onpointermove({clientX: 780});
  grip.onpointerup();
  assert.equal(conv.style.getPropertyValue("--context-panel-width"), "420px");
  assert.equal(grip.getAttribute("aria-valuenow"), "420");
  assert.equal(c.storage.get("agent-coord.context-panel-width"), "420");

  // Keyboard resize in Context mode clamps to sensible bounds.
  grip.onkeydown({key: "Home", preventDefault() {}});
  assert.equal(conv.style.getPropertyValue("--context-panel-width"), "220px");
  grip.onkeydown({key: "End", preventDefault() {}});
  assert.equal(conv.style.getPropertyValue("--context-panel-width"), "560px");

  // Switching to Agents mode switches the grip's ARIA range and resizes --agent-panel-width independently.
  c.controller.bind(); await c.controller.load();
  assert.equal(c.controller.mode, "agents");
  assert.equal(grip.getAttribute("aria-label"), "Resize agent tree panel");
  assert.equal(grip.getAttribute("aria-valuemin"), "30");
  assert.equal(grip.getAttribute("aria-valuemax"), "70");
  grip.onkeydown({key: "ArrowLeft", preventDefault() {}});
  assert.equal(conv.style.getPropertyValue("--agent-panel-width"), "57%");
  assert.equal(c.storage.get("agent-coord.agent-panel-width"), "57");
});

test("inventory records follow the current supervisor rather than the creator", () => {
  const records = [
    {thread_id: "lead", created_at: 1}, {thread_id: "next", created_at: 2},
    {thread_id: "moved", created_at: 3, creation_mode: "orchestration", created_by_thread_id: "lead", supervisor_thread_id: "next"},
    {thread_id: "kept", created_at: 4, creation_mode: "orchestration", created_by_thread_id: "lead", supervisor_thread_id: "lead"},
    {thread_id: "orphan", created_at: 5, creation_mode: "orchestration", created_by_thread_id: "lead", supervisor_thread_id: null}];
  const tree = Tree.graph(records);
  assert.deepEqual(tree.children.get("lead"), ["kept"]);
  assert.deepEqual(tree.children.get("next"), ["moved"]);
  assert.equal(tree.parents.has("orphan"), false);
});

test("closed children fold to an icon that opens in place, with connected connectors and keyboard access", () => {
  const {panel, selected, doc} = setup();
  const records = [thread("root"), thread("open", "root"), thread("closed", "root", {attention: "archived", client: "claude"}),
    thread("closed-child", "closed", {attention: "archived"})];
  const compact = new Set(["closed", "closed-child"]);
  const placed = Tree.layout(Tree.graph(records), "root", new Set(), compact);
  const at = id => placed.nodes.find(n => n.id === id);
  assert.deepEqual([at("closed").w, at("closed").h], [40, 40]);
  assert.deepEqual([at("open").w, at("open").h], [Tree.CARD_W, Tree.CARD_H]);
  assert.equal(at("closed-child").y, at("closed").y + 40 + 24, "the next row follows the compact height");
  const rail = placed.edges.find(e => e.to === "closed-child").path;
  assert.match(rail, new RegExp("^M" + (at("closed-child").x - 14) + "," + (at("closed").y + 40) + " "), "the rail leaves the icon's lower edge");
  const fromRoot = placed.edges.find(e => e.to === "closed").path;
  assert.ok(fromRoot.endsWith("H" + (at("closed").x + 20) + " V" + at("closed").y), "the root connector meets the icon's centre");

  panel.update(records, "root", "root");
  assert.equal(panel.cardEls.has("closed"), false, "closed agents stay hidden by default");
  assert.equal(panel.summary.textContent, "1 agent");
  assert.equal(panel.closedToggle.textContent, "Show closed (2)");
  panel.closedToggle.onclick();
  assert.equal(panel.closedToggle.attrs["aria-pressed"], "true");
  assert.equal(panel.summary.textContent, "1 agent", "showing history never changes the open count");
  const card = panel.cardEls.get("closed");
  assert.ok(card.classList.contains("compact"));
  assert.equal(card.title, "closed · Closed");
  assert.match(card.attrs["aria-label"], /closed: Closed\. Press Enter to show its card\./);
  assert.equal(card.querySelector(".agent-tree-task"), null, "the icon carries no card body");
  card.onclick({target: card});
  assert.deepEqual(selected, [], "opening a folded card does not navigate");
  assert.equal(card.classList.contains("compact"), false);
  assert.ok(card.querySelector(".agent-tree-task"));
  const minimize = card.children.at(-1).children.find(n => n.attrs["aria-label"] === "Minimize closed agent closed");
  assert.ok(minimize, "an opened closed card can fold again");
  card.onclick({target: card}); assert.deepEqual(selected, ["closed"], "a full card navigates");
  minimize.onclick(); assert.ok(card.classList.contains("compact"));
  panel.keydown({key: "Enter", target: card, preventDefault() {}});
  assert.equal(card.classList.contains("compact"), false); assert.equal(doc.activeElement, card);
  panel.update(records, "root", "closed-child");
  assert.equal(panel.cardEls.get("closed-child").classList.contains("compact"), false, "a selected closed agent shows its card");
  assert.equal(panel.cardEls.get("open").classList.contains("compact"), false);
});

test("inline breadcrumb hides for standalone threads and renders chain and family switcher for multi-agent trees", () => {
  const {doc} = setup();
  const container = doc.createElement("nav");
  const chosen = [];
  const soloModel = Tree.renderBreadcrumb({document: doc, container, tree: [thread("solo")], rootId: "solo", selectedId: "solo",
    onSelect: id => chosen.push(id)});
  assert.equal(soloModel.visible, false);
  assert.equal(container.hidden, true);
  assert.equal(container.children.length, 0);

  const root = thread("root", null, {title: "Root task", response_state: "working"});
  const lead = thread("lead", "root", {title: "Lead", response_state: "available"});
  const specialist = thread("specialist", "lead", {title: "Specialist", response_state: "failed"});
  const reviewer = thread("reviewer", "root", {title: "Reviewer", checkpoint: {id: 2, next_actor: "user", next_action: "Approve"}});
  const external = thread("external", "root", {title: "CLI helper", browser_session: false});
  const records = [root, lead, specialist, reviewer, external];

  const rootModel = Tree.renderBreadcrumb({document: doc, container, tree: records, rootId: "root", selectedId: "root",
    onSelect: id => chosen.push(id)});
  assert.equal(rootModel.visible, true);
  assert.equal(container.children.length, 1);
  assert.equal(container.children[0].children[0].children[1].textContent, "3 agents");

  const model = Tree.renderBreadcrumb({document: doc, container, tree: records, rootId: "root", selectedId: "specialist",
    onSelect: id => chosen.push(id)});
  assert.equal(model.visible, true);
  assert.deepEqual(model.ids, ["root", "lead", "specialist"]);
  assert.deepEqual(model.family.map(m => [m.id, m.depth]), [["root", 0], ["lead", 1], ["specialist", 2], ["reviewer", 1]]);
  assert.equal(container.hidden, false);
  assert.equal(container.attrs.role, "navigation");

  // Ancestor buttons + separators precede the active agent's <details> switcher.
  assert.equal(container.children.length, 5);
  const [rootBtn, sep1, leadBtn, sep2, menu] = container.children;
  assert.equal(rootBtn.dataset.agentId, "root");
  assert.equal(rootBtn.dataset.status, "running");
  assert.equal(sep1.textContent, "›");
  assert.equal(leadBtn.dataset.agentId, "lead");
  assert.equal(sep2.textContent, "›");
  assert.equal(menu.tagName, "details");

  leadBtn.onclick();
  assert.deepEqual(chosen, ["lead"]);

  const [summary, list] = menu.children;
  assert.equal(summary.dataset.agentId, "specialist");
  assert.equal(summary.dataset.status, "failed");
  assert.equal(summary.children.at(-1).textContent, "▾");
  assert.equal(list.children.length, 4, "only browser-accessible family members appear in the switcher");
  const specialistOpt = list.children.find(opt => opt.dataset.agentId === "specialist");
  const reviewerOpt = list.children.find(opt => opt.dataset.agentId === "reviewer");
  assert.equal(specialistOpt.attrs["aria-checked"], "true");
  assert.equal(specialistOpt.style["--agent-breadcrumb-depth"], "2");
  assert.equal(reviewerOpt.attrs["aria-checked"], "false");
  assert.equal(reviewerOpt.dataset.status, "waiting");

  menu.open = true;
  specialistOpt.onclick();
  assert.equal(menu.open, false);
  assert.deepEqual(chosen, ["lead"], "re-selecting the current agent closes the menu without redundant navigation");

  menu.open = true;
  reviewerOpt.onclick();
  assert.equal(menu.open, false);
  assert.deepEqual(chosen, ["lead", "reviewer"]);

  menu.open = true;
  let prevented = false;
  menu.onkeydown({key: "Escape", preventDefault() { prevented = true; }, stopPropagation() {}});
  assert.equal(prevented, true);
  assert.equal(menu.open, false);
  assert.equal(doc.activeElement, summary);
});

test("all conversation counts exclude the supervisor, closed descendants and terminal sessions", async () => {
  const records = [thread("root"), thread("lead", "root"), thread("nested", "lead"),
    thread("later", "root", {attention: "later"}), thread("fourth", "root"),
    thread("terminal", "root", {browser_session: false}),
    ...Array.from({length: 21}, (_, index) => thread("closed" + index, "root", {attention: "archived"}))];
  const tree = Tree.graph(records), {panel, doc} = setup(), container = doc.createElement("nav");
  assert.deepEqual(tree.openDescendants("root"), ["fourth", "later", "lead", "nested"]);
  const model = Tree.renderBreadcrumb({document: doc, container, tree, rootId: "root", selectedId: "root"});
  assert.equal(model.openDescendantCount, 4);
  assert.equal(container.children[0].children[0].children[1].textContent, "4 agents");
  assert.deepEqual(model.family.map(item => item.id), ["root", "fourth", "later", "lead", "nested"]);
  panel.update(records, "root", "root");
  assert.equal(panel.summary.textContent, "4 agents");
  assert.equal(panel.cardEls.size, 5);
  const c = setupController(records);
  c.controller.bind(); await c.controller.load();
  assert.equal(c.controller.childCount("root"), 4);
  assert.equal(c.controller.childCount("lead"), 1);
  assert.equal(c.controller.childCount("nested"), 0);
});

test("a supervisor with only historical agents has no family navigation until a closed descendant is opened", async () => {
  const records = [thread("root"), thread("closed", "root", {attention: "archived"}),
    thread("historical", "closed", {attention: "archived"}), thread("other", "root", {attention: "archived"})];
  const {doc, panel} = setup(), container = doc.createElement("nav");
  const render = selectedId => Tree.renderBreadcrumb({document: doc, container, tree: records, rootId: "root", selectedId});
  assert.equal(render("root").visible, false);
  assert.equal(container.hidden, true);
  const historical = render("historical");
  assert.equal(historical.visible, true);
  assert.equal(historical.openDescendantCount, 0);
  assert.deepEqual(historical.ids, ["root", "closed", "historical"]);
  assert.deepEqual(historical.family.map(item => item.id), ["root", "closed", "historical"]);
  panel.update(records, "root", "historical");
  assert.equal(panel.summary.textContent, "0 agents");
  assert.deepEqual([...panel.cardEls.keys()].sort(), ["closed", "historical", "root"]);
  assert.equal(panel.cardEls.get("historical").classList.contains("compact"), false);
  for (const selected of ["root", "historical"]) {
    const c = setupController(records, selected);
    c.controller.bind(); await c.controller.load();
    assert.equal(c.controller.childCount("root"), 0);
    assert.equal(c.controller.hasAgents("root"), selected !== "root");
    assert.equal(c.$("panel-agents").hidden, selected === "root");
    assert.equal(c.controller.mode, selected === "root" ? "context" : "agents");
    assert.equal(c.state.threadTabs.items[0].tree_root || null, selected === "root" ? null : "root");
  }
});

test("closing and reopening the last child updates root controls and singular breadcrumb text", async () => {
  const parent = thread("root"), child = thread("child", "root"), closed = {...child, attention: "archived"};
  let family = [parent, child];
  const c = setupController(family, "root", () => Promise.resolve({root_thread_id: "root", data: family}));
  c.controller.bind(); await c.controller.load();
  const {doc} = setup(), container = doc.createElement("nav");
  const model = Tree.renderBreadcrumb({document: doc, container, tree: family, rootId: "root", selectedId: "root"});
  assert.equal(model.openDescendantCount, 1);
  assert.equal(container.children[0].children[0].children[1].textContent, "1 agent");
  family = [parent, closed];
  c.controller.inventory([parent], [closed]); await c.controller.load();
  assert.equal(c.controller.hasAgents("root"), false);
  assert.equal(c.controller.childCount("root"), 0);
  assert.equal(c.$("panel-agents").hidden, true);
  assert.equal(c.controller.mode, "context");
  assert.equal(c.state.threadTabs.items[0].tree_root, null);
  family = [parent, child];
  c.controller.inventory(family, []); await c.controller.load();
  assert.equal(c.controller.hasAgents("root"), true);
  assert.equal(c.controller.childCount("root"), 1);
  assert.equal(c.$("panel-agents").hidden, false);
});

test("open agents below a hidden closed supervisor remain reachable by pointer and keyboard", () => {
  const records = [thread("root"), thread("closed", "root", {attention: "archived"}),
    thread("open", "closed"), thread("historical", "closed", {attention: "archived"})];
  const {panel, doc, selected} = setup();
  panel.update(records, "root", "root");
  assert.equal(panel.summary.textContent, "1 agent");
  assert.deepEqual(panel.positioned.nodes.map(item => item.id).sort(), ["open", "root"]);
  assert.deepEqual(panel.positioned.edges.map(edge => [edge.from, edge.to]), [["root", "open"]]);
  assert.equal(panel.cardEls.get("open").attrs["aria-setsize"], "1");
  panel.keydown({key: "ArrowRight", target: panel.cardEls.get("root"), preventDefault() {}});
  assert.equal(doc.activeElement.dataset.agentId, "open");
  panel.keydown({key: "ArrowLeft", target: doc.activeElement, preventDefault() {}});
  assert.equal(doc.activeElement.dataset.agentId, "root");
  panel.cardEls.get("open").onclick({target: panel.cardEls.get("open")});
  assert.deepEqual(selected, ["open"]);
  panel.update(records, "root", "open");
  assert.equal(panel.cardEls.has("closed"), true, "selection restores the actual ancestor path");
  assert.equal(panel.cardEls.has("historical"), false);
  const model = Tree.breadcrumb(records, "root", "open");
  assert.deepEqual(model.ids, ["root", "closed", "open"]);
  assert.deepEqual(model.family.map(item => item.id), ["root", "closed", "open"]);
});

test("closed history visibility is remembered per family and excludes stale attention", () => {
  const closed = thread("closed", "root", {attention: "archived", response_state: "failed"});
  assert.equal(Tree.status(closed).key, "closed");
  const {panel, selected} = setup();
  const records = [thread("root"), closed, thread("other"), thread("other-closed", "other", {attention: "archived"})];
  panel.update(records, "root", "root");
  assert.equal(panel.attention.hidden, true);
  panel.findAttention(); assert.deepEqual(selected, []);
  panel.closedToggle.onclick();
  assert.equal(panel.cardEls.has("closed"), true);
  panel.update(records, "other", "other");
  assert.equal(panel.cardEls.has("other-closed"), false);
  panel.update(records, "root", "root");
  assert.equal(panel.cardEls.has("closed"), true);
  assert.equal(panel.closedToggle.textContent, "Hide closed (1)");
  panel.closedToggle.onclick();
  assert.equal(panel.cardEls.has("closed"), false);
  panel.update([thread("root")], "root", "root");
  assert.equal(panel.closedToggle.hidden, true);
});
test("a provider's own subagent joins its parent's family as a read-only member, counted apart from app agents", () => {
  const native = (state, extra = {}) => ({browser_session: false, supervisor_thread_id: "root",
    native_subagent: {provider: "codex", name: "Faraday", role: "explorer", state, exited: state === "finished", parent_thread_id: "root"}, ...extra});
  const records = [thread("root"), thread("agent", "root"),
    thread("working", null, native("working", {status: "running", response_state: "working"})),
    thread("finished", null, native("finished", {attention: "archived"})),
    // An external conversation that is not a subagent is never a member of a family.
    thread("terminal", null, {browser_session: false, supervisor_thread_id: "root"})];
  const tree = Tree.graph(records);
  assert.equal(tree.relationships.get("working"), "subagent");
  assert.equal(tree.relationships.get("agent"), "agent");
  assert.deepEqual(tree.openDescendants("root").sort(), ["agent", "working"]);
  assert.deepEqual(tree.visibleFamily("root", "root").sort(), ["agent", "root", "working"]);
  assert.deepEqual(tree.visibleFamily("root", "root", true).sort(), ["agent", "finished", "root", "working"]);
  const model = Tree.breadcrumb(tree, "root", "working");
  assert.equal(model.familyLabel, "1 agent · 1 subagent");
  assert.deepEqual(model.family.filter(member => member.subagent).map(member => member.id), ["working"]);
  const grouping = require("../plugins/agent-coord/scripts/agent_coord/web/thread-groups.js");
  assert.equal(grouping.familyLabel([]), "0 agents");
  assert.equal(grouping.familyLabel([records[2], records[3]]), "2 subagents");
  assert.equal(grouping.familyLabel([records[1]]), "1 agent");
});

test("dock follows keyboard order and preserves focus across folding, refresh and removal", () => {
  const {panel, doc} = setup();
  const records = [thread("root"), thread("branch", "root"), thread("leaf", "branch"), thread("peer", "root")];
  panel.update(records, "root", "root");
  assert.deepEqual(panel.positioned.nodes.map(n => n.id), ["root", "branch", "leaf", "peer"]);
  const branch = panel.cardEls.get("branch");
  branch.focus();
  panel.fold("branch");
  assert.equal(doc.activeElement, branch);
  panel.fold("branch");
  panel.reveal("leaf");
  assert.equal(panel.view.x, 0);
  panel.update(records.slice(0, 2), "root", "root");
  assert.equal(doc.activeElement, panel.cardEls.get("root"));
  assert.ok(panel.inView("root"));
});

test("dock protects fully visible focus during reflow and respects deliberate clipping", () => {
  const {panel} = setup();
  panel.viewport.clientHeight = 400;
  const records = [thread("root"), thread("branch", "root"), thread("leaf", "branch"), thread("peer", "root")];
  panel.update(records, "root", "root");
  panel.reveal("leaf");
  const root = panel.cardEls.get("root");
  root.offsetHeight = 320;
  panel.render();
  assert.ok(panel.inView("leaf"));
  for (const clipped of [16, 200]) {
    const leaf = panel.positioned.nodes.find(n => n.id === "leaf");
    const y = panel.view.y = -leaf.y - clipped;
    root.offsetHeight += 40;
    panel.render();
    assert.equal(panel.view.y, y);
  }
});

test("attention follows the displayed destination, wraps and rejects a changed target during a press", () => {
  const {panel, selected} = setup();
  const failure = {response_state: "failed"};
  const records = [thread("root"), thread("a", "root", failure), thread("b", "root", failure)];
  panel.update(records, "root", "root");
  const event = {target: panel.attention, preventDefault() {}, stopPropagation() { this.stopped = true; }};
  panel.host.events.pointerdown(event);
  panel.update(records, "root", "a");
  panel.host.events.click(event);
  assert.ok(event.stopped);
  assert.deepEqual(selected, []);
  assert.equal(panel.nextAttention, "b");
  panel.attention.onclick();
  panel.update(records, "root", "b");
  panel.attention.onclick();
  assert.deepEqual(selected, ["b", "a"]);
});

test("explicit fit includes very deep families and locating the selection restores readable scale", () => {
  const {panel} = setup();
  const records = [thread("root"), ...Array.from({length: 80}, (_, i) => thread(String(i), i ? String(i - 1) : "root"))];
  panel.update(records, "root", "79");
  panel.fit();
  assert.ok(panel.view.scale * panel.positioned.height <= panel.viewport.clientHeight);
  assert.ok(panel.view.scale < .15);
  panel.locate.onclick();
  assert.equal(panel.view.scale, 1);
  assert.ok(panel.inView("79"));
});

test("refresh protects a visible branch control independently of its clipped card and respects a later pan", () => {
  for (const height of [32, 44]) for (const edge of ["top", "bottom"]) {
    const {panel, doc} = setup();
    const {viewport} = panel;
    viewport.clientHeight = 400;
    viewport.getBoundingClientRect = () => ({top: 80, left: 20, width: 900, height: 400});
    panel.update([thread("root"), thread("branch", "root"), thread("child", "branch")], "root", "root");
    const root = panel.cardEls.get("root"), button = panel.cardEls.get("branch").querySelector(".agent-tree-fold");
    button.focus();
    const top = () => panel.positioned.nodes.find(n => n.id === "branch").y + panel.view.y + Tree.CARD_H - height - 9;
    button.getBoundingClientRect = () => ({top: 80 + top(), left: 820, width: 60, height});
    const pan = margin => viewport.events.wheel({preventDefault() {}, deltaX: 0,
      deltaY: top() - (edge === "top" ? margin : 400 - height - margin)});
    const direction = edge === "top" ? -1 : 1;
    for (const margin of [6, -5, -60, 6]) {
      pan(margin);
      const camera = panel.view.y;
      assert.equal(panel.inView("branch"), false);
      for (const step of [1, 0, 1, 0, -1, 0]) {
        root.offsetHeight = Tree.CARD_H + direction * step * 42;
        panel.render();
        assert.equal(doc.activeElement, button);
        if (margin > 0) assert.ok(top() >= 0 && top() + height <= 400);
        else assert.equal(panel.view.y, camera);
      }
    }
  }
});

test("attention disclosure keeps the single shortcut and reveals only the requested path", () => {
  const {panel, selected, doc} = setup();
  const failure = {title: "Check <copies>", response_state: "failed"};
  const records = [thread("root"), thread("left", "root"), thread("right", "root")];
  panel.update(records, "root", "root");
  assert.ok(panel.attention.hidden && panel.attentionToggle.hidden);
  records.push(thread("one", "left", failure));
  panel.update(records, "root", "root");
  assert.ok(panel.attentionToggle.hidden);
  assert.equal(panel.attention.textContent, "1 needs attention  →  Check <copies>");
  records.push(thread("two", "right", failure));
  panel.update(records, "root", "root");
  panel.fold("left"); panel.fold("right");
  panel.attentionToggle.onclick();
  assert.equal(panel.attentionToggle.attrs["aria-expanded"], "true");
  assert.deepEqual(panel.attentionList.children.map(row => row.attrs["aria-label"]),
    ["Check <copies> · Failed · Under left", "Check <copies> · Failed · Under right"]);
  panel.closeAttention(true);
  assert.equal(doc.activeElement, panel.attentionToggle);
  assert.deepEqual(selected, []);
  panel.attentionToggle.onclick();
  panel.attentionList.children[1].onclick();
  assert.ok(panel.attentionList.hidden && panel.cardEls.has("two") && !panel.cardEls.has("one"));
  assert.deepEqual(selected, ["two"]);
  assert.equal(doc.activeElement, panel.cardEls.get("two"));
});

test("attention rows retain logical focus and reject a held press on an identical replacement", () => {
  const {panel, doc, selected} = setup();
  const failure = {title: "Same", response_state: "failed"};
  const records = [thread("root"), thread("a", "root", failure), thread("b", "root", failure)];
  panel.update(records, "root", "root");
  panel.openAttention();
  const [first, second] = panel.attentionList.children;
  assert.notEqual(first.attrs["aria-label"], second.attrs["aria-label"]);
  panel.host.events.pointerdown({target: first});
  records[1] = thread("replacement", "root", {...failure, created_at: 1});
  panel.update(records, "root", "root");
  assert.equal(doc.activeElement.dataset.requestId, "replacement");
  let stopped = false;
  panel.host.events.click({target: doc.activeElement, preventDefault() {}, stopPropagation() { stopped = true; }});
  assert.ok(stopped);
  first.onclick();
  assert.deepEqual(selected, []);
  records[1].created_at = 300;
  panel.update(records, "root", "root");
  assert.equal(doc.activeElement, panel.attentionList.children[1]);
  panel.update(records.slice(0, 2), "root", "root");
  assert.ok(panel.attentionList.hidden && panel.attentionToggle.hidden);
  assert.equal(doc.activeElement, panel.attention);
  panel.update(records.slice(0, 1), "root", "root");
  assert.equal(doc.activeElement, panel.cardEls.get("root"));
  assert.deepEqual(selected, []);
});

test("attention refresh preserves manual scroll and keeps visible focus reachable after resize and reorder", () => {
  const {panel, doc, selected} = setup();
  const records = [thread("root"), ...Array.from({length: 10}, (_, index) =>
    thread("row" + index, "root", {created_at: index + 1, response_state: "failed"}))];
  const refresh = () => panel.update(records, "root", "root");
  refresh();
  const list = panel.attentionList;
  list.clientHeight = 220;
  panel.openAttention();
  const camera = {...panel.view};
  for (const scroll of [21, 165, 0]) {
    list.scrollTop = scroll;
    list.events.scroll();
    records[9].title += " updated";
    refresh();
    assert.equal(list.scrollTop, scroll);
    assert.equal(doc.activeElement.dataset.requestId, "row0");
  }
  records[1].created_at = 20;
  refresh();
  assert.equal(list.scrollTop, 220);
  assert.equal(doc.activeElement.dataset.requestId, "row0");
  list.clientHeight = 100;
  refresh();
  assert.equal(list.scrollTop, 340);
  list.clientHeight = 220;
  refresh();
  assert.equal(list.scrollTop, 340);
  list.scrollTop = 0;
  list.events.scroll();
  records.splice(1, 1);
  refresh();
  assert.equal(doc.activeElement.dataset.requestId, "row9");
  assert.equal(list.scrollTop, 176);
  assert.deepEqual(panel.view, camera);
  assert.deepEqual(selected, []);
});

test("a shifted attention row requires a fresh press", () => {
  const {panel, doc} = setup();
  panel.update([thread("root"), thread("a", "root", {response_state: "failed"}),
    thread("b", "root", {response_state: "failed"})], "root", "root");
  panel.openAttention();
  const event = {target: doc.activeElement, preventDefault() {}, stopPropagation() { this.stopped = true; }};
  panel.host.events.pointerdown(event);
  panel.attentionList.scrollTop = 20;
  panel.host.events.click(event);
  assert.equal(event.stopped, true);
  event.stopped = false;
  event.key = " ";
  panel.host.events.keydown(event);
  assert.equal(event.stopped, true);
  assert.equal(panel.attentionList.scrollTop, 0);
  event.stopped = false;
  panel.host.events.keydown(event);
  panel.host.events.click(event);
  assert.equal(event.stopped, false);
});

test("dock measures variable rows, preserves literal requests and exposes provider information", () => {
  const {panel} = setup();
  const question = "Compare <source> & <copy>?\n".repeat(12);
  const failure = "Failed on <entry>. ".repeat(12);
  const records = [thread("root"), thread("child", "root", {
    client: "codex", model: "review-model", checkpoint: {id: 2, next_action: question, next_actor: "user"},
    turn_started_at: 100, turn_completion: {completed_at: 175}}),
    thread("leaf", "child", {response_state: "failed", checkpoint: {summary: failure}})];
  panel.update(records, "root", "root");
  const child = panel.cardEls.get("child");
  assert.equal(child.querySelector(".agent-tree-task").textContent, question);
  assert.equal(panel.cardEls.get("leaf").querySelector(".agent-tree-task").textContent, failure);
  assert.match(child.attrs["aria-description"], /codex · review-model · 1m 15s/);
  assert.ok(child.querySelector(".agent-tree-card-actions").querySelector(".agent-tree-fold"));
  for (const [id, height] of [["root", 62], ["child", 220], ["leaf", 135]]) panel.cardEls.get(id).offsetHeight = height;
  panel.render();
  const rows = panel.positioned.nodes;
  for (const [i, row] of rows.slice(1).entries()) {
    const gap = row.y - rows[i].y - rows[i].h;
    assert.ok(gap >= 4 && gap <= 6);
  }
  panel.update([], "root", "root");
  assert.equal(panel.cardEls.size, 0);
  assert.equal(panel.viewport.hidden, true);
});

test("moving a dock row cancels a held pointer or Space without blocking a fresh selection", () => {
  const {panel, selected} = setup();
  panel.update([thread("root"), thread("child", "root")], "root", "root");
  const card = panel.cardEls.get("child"), events = panel.host.events;
  card.focus();
  let top = 110;
  card.getBoundingClientRect = () => ({left: 24, top, width: 300, height: 62});
  const event = {target: card, key: " ", preventDefault() {}, stopPropagation() { this.stopped = true; }};
  events.pointerdown(event);
  top += 10;
  events.click(event);
  assert.ok(event.stopped);
  events.keydown(event);
  panel.keydown(event);
  top += 10;
  events.keyup(event);
  assert.deepEqual(selected, []);
  events.keydown(event);
  panel.keydown(event);
  events.keyup(event);
  assert.deepEqual(selected, ["child"]);
});

test("keyboard paging reaches the footer of a long request without changing focus or recipient", () => {
  const {panel, doc, selected} = setup();
  panel.viewport.clientHeight = 250;
  panel.update([thread("root"), thread("child", "root")], "root", "root");
  const card = panel.cardEls.get("child");
  card.offsetHeight = 600;
  panel.render();
  panel.reveal("child");
  const item = panel.positioned.nodes.find(row => row.id === "child");
  for (const [key, top] of [["PageDown", -200], ["PageDown", -350], ["PageUp", -150], ["PageUp", 0]]) {
    panel.keydown({key, target: card, preventDefault() {}});
    assert.equal(item.y + panel.view.y, top);
    assert.equal(doc.activeElement, card);
    assert.deepEqual(selected, []);
  }
});

test("phone branch controls retain the footer spacer when duration is absent", () => {
  const {panel, doc} = setup();
  doc.body = doc.createElement("body");
  doc.body.classList.add("mobile-chat");
  panel.update([thread("root"), thread("child", "root")], "root", "root");
  const footer = panel.cardEls.get("root").querySelector(".agent-tree-card-footer");
  assert.deepEqual(footer.children.map(child => child.tagName), ["span", "button"]);
  assert.equal(footer.children[0].textContent, "");
});

test("docked Space requires uninterrupted focus, position and keyboard origin", () => {
  const {panel, selected} = setup();
  panel.update([thread("root"), thread("child", "root")], "root", "root");
  const card = panel.cardEls.get("child"), events = panel.host.events;
  card.focus();
  let top = 100;
  card.getBoundingClientRect = () => ({left: 20, top, width: 280, height: 62});
  const space = {target: card, key: " ", preventDefault() {}, stopPropagation() {}};
  for (const interrupt of [
    () => events.keydown({...space, key: "Escape"}),
    () => { events.focusout(space); card.focus(); },
    () => { top++; panel.transform(); top--; panel.transform(); },
    () => events.pointerdown(space),
  ]) {
    events.keydown(space);
    interrupt();
    events.keydown({...space, repeat: true});
    events.keyup(space);
    assert.deepEqual(selected, []);
  }
  events.pointerdown(space);
  events.keyup(space);
  assert.deepEqual(selected, []);
  events.keydown(space);
  events.keydown({...space, repeat: true});
  events.keyup(space);
  events.keyup(space);
  assert.deepEqual(selected, ["child"]);
});

test("docked Enter does not consume the next assistive click on another card", () => {
  const {panel, selected} = setup();
  panel.update([thread("root"), thread("child", "root")], "root", "root");
  const target = panel.cardEls.get("child");
  target.focus();
  const enter = {key: "Enter", target, preventDefault() {}};
  panel.host.events.keydown(enter);
  panel.keydown(enter);
  assert.deepEqual(selected, ["child"]);
  panel.host.events.click({target: panel.cardEls.get("root"), preventDefault() { assert.fail("blocked click"); }});
});

let webkit;
try { ({webkit} = require("../demo/node_modules/playwright")); } catch { /* Optional browser dependency. */ }
test("docked rows keep depth insets and put disclosure below the trailing edge of the state", {skip: !webkit}, async () => {
  const browser = await webkit.launch();
  try {
    const page = await browser.newPage();
    const web = require("node:path").resolve(__dirname, "../plugins/agent-coord/scripts/agent_coord/web");
    await page.setContent('<section class="agent-tree-panel"></section>');
    await page.addStyleTag({path: web + "/dist/app.css"});
    for (const script of ["thread-groups.js", "working-set.js", "views.js", "agent-tree.js"])
      await page.addScriptTag({path: web + "/" + script});
    const rows = await page.evaluate(records => {
      const host = document.querySelector("section");
      host.style.height = "700px";
      const panel = new AgentTree.Panel({document, window, host});
      const measurements = [];
      for (const width of [520, 280]) {
        host.style.width = width + "px";
        host.style.setProperty("--text-sm", width === 280 ? "18px" : "12px");
        panel.update(records, "root", "root");
        for (const folded of [false, true]) {
          if (folded) panel.fold("parent");
          const root = panel.cardEls.get("root").getBoundingClientRect();
          for (const card of panel.cardEls.values()) {
            const box = selector => card.querySelector(selector)?.getBoundingClientRect();
            const state = box(".agent-tree-status"), button = box("button");
            const title = box("strong"), task = box("p"), footer = box(".agent-tree-card-footer");
            const depth = Number(card.getAttribute("aria-level")) - 1;
            const expected = root.left + 13 + depth * (width < 400 ? 16 : 24);
            measurements.push({
              aligned: [title, task, footer].every(r => Math.abs(r.left - expected) < 1),
              inset: root.right - state.right, offset: state.top - title.top,
              separate: !button || (button.top >= state.bottom + 2 && Math.min(button.width, button.height) >= 32 &&
                button.left > Math.max(task.right, footer.right) && button.bottom <= card.getBoundingClientRect().bottom),
            });
          }
        }
        panel.fold("parent");
      }
      return measurements;
    }, [thread("root"), thread("parent", "root", {title: "Long title ".repeat(8)}),
      thread("leaf", "parent"), thread("peer", "root")]);
    assert.equal(rows.length, 14);
    for (const row of rows) {
      assert.ok(row.aligned && row.separate && Math.abs(row.inset - 13) < 1 && Math.abs(row.offset) < 1, JSON.stringify(row));
    }
  } finally { await browser.close(); }
});

test("short dock keeps a long attention destination on one line and the sixth failure reason visible", {skip: !webkit}, async () => {
  const browser = await webkit.launch();
  try {
    const page = await browser.newPage({viewport: {width: 1360, height: 600}});
    const web = require("node:path").resolve(__dirname, "../plugins/agent-coord/scripts/agent_coord/web");
    await page.setContent('<section class="agent-tree-panel"></section>');
    await page.addStyleTag({path: web + "/dist/app.css"});
    for (const script of ["thread-groups.js", "working-set.js", "views.js", "agent-tree.js"])
      await page.addScriptTag({path: web + "/" + script});
    const records = [thread("root"), thread("parent", "root"), thread("child", "parent"),
      thread("peer", "root"), thread("other", "root"), thread("failure", "root", {
        response_state: "failed", checkpoint: {summary: "The export stopped. Shelf number is missing."},
      }), thread("last", "root", {response_state: "failed"})].map((row, created_at) => ({...row, created_at}));
    const result = await page.evaluate(records => {
      const host = document.querySelector("section");
      host.style.cssText = "width: 574px; height: 454px; flex: none"; // drift-ok: measured archive dock at 1360 by 600.
      const panel = new AgentTree.Panel({document, window, host});
      panel.update(records, "root", "root");
      const card = panel.cardEls.get("failure");
      const before = panel.toolbar.offsetHeight;
      const destination = records.find(t => t.thread_id === panel.nextAttention);
      destination.title = "Long name ".repeat(20);
      panel.update(records, "root", "root");
      const branch = panel.cardEls.get("parent").querySelector("button");
      const expanded = getComputedStyle(branch, "::before").transform;
      const next = panel.attention;
      const stable = before === panel.toolbar.offsetHeight && next.scrollWidth > next.clientWidth &&
        next.title.endsWith(destination.title) && next.getAttribute("aria-description").includes(destination.title);
      destination.title = "Check";
      panel.update(records, "root", "root");
      if (panel.positioned.nodes[5].id !== "failure") throw new Error("Expected failure in sixth row");
      const task = card.querySelector(".agent-tree-task");
      const clearance = panel.viewport.getBoundingClientRect().bottom - task.getBoundingClientRect().bottom;
      panel.fold("parent");
      const folded = panel.cardEls.get("parent").querySelector("button");
      return {stable, clearance, reason: task.textContent, expanded, folded: getComputedStyle(folded, "::before").transform,
        count: folded.textContent, label: folded.getAttribute("aria-label")};
    }, records);
    assert.ok(result.stable, JSON.stringify(result));
    assert.match(result.reason, /Shelf number/);
    assert.ok(result.clearance > 0, JSON.stringify(result));
    assert.notEqual(result.expanded, result.folded);
    assert.equal(result.count, "1");
    assert.equal(result.label, "Expand children of parent");
  } finally { await browser.close(); }
});
