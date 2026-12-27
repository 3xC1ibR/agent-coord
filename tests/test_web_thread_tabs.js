"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm");
const {ThreadTabs} = require("../plugins/agent-coord/scripts/agent_coord/web/thread-tabs.js");
const thread = id => ({thread_id: id, title: "Thread " + id, attention: "now", response_state: "working"});

// Exercise the actual startup wiring with a new session store on every launch,
// as happens when iPadOS discards a home-screen app's browser session.
function launchBrowser(preferences, session, desktop, remote = true) {
  const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");
  const context = {state: {config: {workspaceRoot: "", remote}}, localStorage: preferences, sessionStorage: session,
    window: {agentCoordDesktop: desktop}, document: undefined, $() {}, api: async (_route, body) => ({cwd: body.path}),
    showError() {}, openProjectScratchpad() {}, persistThreadTitle() {}, ThreadTabs,
    WorkingFolders: require("../plugins/agent-coord/scripts/agent_coord/web/folders.js").WorkingFolders};
  const storageSetup = source.slice(source.indexOf("  let windowStorage, preferences;"), source.indexOf("  state.overviewPreferences ="));
  const folderSetup = source.slice(source.indexOf("  const desktop = window.agentCoordDesktop;", source.indexOf("  let windowStorage, preferences;")), source.indexOf("  const projectQuery ="));
  const tabSetup = source.slice(source.indexOf("  state.threadTabs = new ThreadTabs("), source.indexOf("  state.threadTabs.setProject("));
  vm.runInNewContext(storageSetup + folderSetup + tabSetup, context);
  return context.state;
}

const browserStorage = () => {
  const values = new Map();
  return {getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, value)};
};

test("web app relaunch retains projects, ordered tabs, and selected conversation after session storage is lost", async () => {
  for (const remote of [true, false]) {
    const preferences = browserStorage();
    const first = launchBrowser(preferences, browserStorage(), undefined, remote);
    await first.folders.open("/work"); await first.folders.open("/other"); first.folders.activate("/work");
    first.threadTabs.setProject("/work");
    first.threadTabs.open(thread("a")); first.threadTabs.open(thread("b")); first.threadTabs.move("b", 0);
    const reopened = launchBrowser(preferences, browserStorage(), undefined, remote);
    await reopened.folders.restore(); reopened.threadTabs.setProject(reopened.folders.selected.cwd);
    assert.deepEqual([...reopened.folders.snapshot().projects], ["/work", "/other"]);
    assert.equal(reopened.folders.selected.cwd, "/work");
    assert.deepEqual(reopened.threadTabs.items.map(item => item.thread_id), ["b", "a"]);
    assert.equal(reopened.threadTabs.destination(), "b");
    reopened.threadTabs.open(thread("a"));
    await reopened.threadTabs.close("b");
    const closed = launchBrowser(preferences, browserStorage(), undefined, remote);
    closed.threadTabs.setProject("/work");
    assert.deepEqual(closed.threadTabs.items.map(item => item.thread_id), ["a"]);
    assert.equal(closed.threadTabs.destination(), "a");
  }
});

test("web app migrates existing session tabs and projects before the next cold launch", async () => {
  const preferences = browserStorage(), session = browserStorage();
  session.setItem("agent-coord.folder.browser:", JSON.stringify({projects: [{cwd: "/work"}], active: "/work"}));
  session.setItem("agent-coord.thread-tabs.:browser:/work", JSON.stringify({items: [thread("legacy")], selected: "legacy"}));
  const migrated = launchBrowser(preferences, session);
  await migrated.folders.restore(); migrated.threadTabs.setProject(migrated.folders.selected.cwd); migrated.threadTabs.update([]);
  const reopened = launchBrowser(preferences, browserStorage());
  reopened.threadTabs.setProject(reopened.folders.selected.cwd);
  assert.deepEqual(reopened.threadTabs.items.map(item => item.thread_id), ["legacy"]);
  assert.equal(reopened.threadTabs.destination(), "legacy");
});

test("native conversation windows keep temporary tabs isolated from persistent main windows", async () => {
  const preferences = browserStorage(), session = browserStorage();
  const desktop = {windowId: "conversation-1", conversationWindow: true};
  const first = launchBrowser(preferences, session, desktop);
  await first.folders.open("/work"); first.threadTabs.setProject("/work"); first.threadTabs.open(thread("temporary"));
  const main = launchBrowser(preferences, session, {windowId: "main", folderSlot: "native-0"});
  main.threadTabs.setProject("/work");
  assert.deepEqual(main.threadTabs.items, []);
  const reopened = launchBrowser(preferences, browserStorage(), desktop);
  assert.equal(reopened.folders.selected, null);
  reopened.threadTabs.setProject("/work"); assert.deepEqual(reopened.threadTabs.items, []);
});

function setup(storage = new Map()) {
  const visits = [], errors = [];
  const tabs = new ThreadTabs({storage: {getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value)},
    onSelect: id => { visits.push(id); if (id) tabs.open(thread(id)); else tabs.overview(); }, onError: error => errors.push(error)});
  tabs.setProject("/work");
  return {tabs, visits, errors, storage, ids: () => tabs.items.map(item => item.thread_id)};
}

test("overview and repeated opens preserve the working set and user order", async () => {
  const {tabs, visits, ids} = setup();
  tabs.open(thread("a")); tabs.open(thread("b")); tabs.open(thread("c"));
  tabs.move("c", 0);
  await tabs.activate(null);
  assert.equal(tabs.selected, null);
  assert.deepEqual(ids(), ["c", "a", "b"]);
  await tabs.activate("a"); await tabs.activate("a");
  assert.deepEqual(visits, [null, "a"]);
  assert.deepEqual(ids(), ["c", "a", "b"]);
});

test("agent-tree selection keeps the original tab identity and persists its displayed conversation", () => {
  const {tabs, ids, storage} = setup();
  tabs.open(thread("orchestrator")); tabs.setTree("orchestrator", true);
  assert.equal(tabs.selectConversation("orchestrator", "child"), true);
  assert.deepEqual(ids(), ["orchestrator"]);
  assert.equal(tabs.selected, "orchestrator");
  assert.equal(tabs.items[0].title, "Thread orchestrator");
  assert.equal(tabs.conversationFor("orchestrator"), "child");
  tabs.update([{...thread("child"), title: "Renamed child"}]);
  assert.equal(tabs.items[0].title, "Thread orchestrator");
  const restored = setup(storage).tabs;
  assert.equal(restored.destination(), "orchestrator");
  assert.equal(restored.conversationFor("orchestrator"), "child");
  assert.equal(restored.items[0].tree_root, "orchestrator");
  assert.equal(restored.items[0].tree_open, true);
  assert.equal(restored.selectConversation("missing", "child"), false);
  assert.equal(restored.conversationFor("missing"), "missing");
});

test("a child can have its own tab and closing the family tab keeps that child tab", async () => {
  const {tabs, ids, visits} = setup();
  tabs.open(thread("root")); tabs.open(thread("child"));
  tabs.selectConversation("root", "child");
  await tabs.close("root");
  assert.deepEqual(ids(), ["child"]);
  assert.equal(tabs.selected, "child");
  assert.deepEqual(visits, ["child"]);
});

test("project scratchpad starts closed and persists explicit opens and closes", async () => {
  const {tabs, ids, visits, storage} = setup();
  tabs.onScratchpad = () => tabs.scratchpad();
  tabs.open(thread("one"));
  const focused = [];
  tabs.reveal = id => focused.push(id);
  const arrow = {key: "ArrowRight", preventDefault() {}};
  tabs.keydown(arrow, null);
  assert.deepEqual(focused, ["one"]);
  assert.equal(tabs.scratchpadOpen, false);
  await tabs.activate("project-scratchpad");
  assert.equal(tabs.selected, "project-scratchpad");
  assert.equal(tabs.scratchpadOpen, true);
  assert.deepEqual(ids(), ["one"]);
  const reopened = setup(storage); reopened.tabs.onScratchpad = () => {};
  assert.equal(reopened.tabs.scratchpadOpen, true);
  assert.equal(reopened.tabs.destination(), "project-scratchpad");
  focused.length = 0; tabs.keydown(arrow, null);
  assert.deepEqual(focused, ["project-scratchpad"]);
  await tabs.close("project-scratchpad");
  assert.equal(tabs.selected, "one");
  assert.equal(tabs.scratchpadOpen, false);
  assert.deepEqual(visits, ["one"]);
  const closed = setup(storage); closed.tabs.onScratchpad = () => {};
  assert.equal(closed.tabs.scratchpadOpen, false);
  assert.equal(closed.tabs.destination(), "one");
});

test("scratchpad closes in the background without navigation and respects the navigation guard", async () => {
  const {tabs, visits} = setup(); tabs.onScratchpad = () => tabs.scratchpad();
  tabs.scratchpad(); tabs.open(thread("one"));
  tabs.canNavigate = () => false;
  await tabs.close("project-scratchpad"); assert.equal(tabs.scratchpadOpen, true);
  tabs.canNavigate = () => true;
  await tabs.close("project-scratchpad");
  assert.equal(tabs.selected, "one"); assert.deepEqual(visits, []);
  tabs.scratchpad(); await tabs.close("one");
  await tabs.close("project-scratchpad");
  assert.equal(tabs.selected, null); assert.deepEqual(visits, [null]);
});

test("scratchpad visibility stays with its project and defaults closed for older saved tabs", async () => {
  const {tabs, storage} = setup(); tabs.onScratchpad = () => tabs.scratchpad();
  tabs.scratchpad(); tabs.setProject("/other");
  assert.equal(tabs.scratchpadOpen, false);
  tabs.scratchpad(); await tabs.close("project-scratchpad");
  tabs.setProject("/work"); assert.equal(tabs.scratchpadOpen, true);
  tabs.setProject("/other"); assert.equal(tabs.scratchpadOpen, false);
  storage.set("agent-coord.thread-tabs.:/work", JSON.stringify({items: [], selected: "project-scratchpad"}));
  const legacy = setup(storage); legacy.tabs.onScratchpad = () => {};
  assert.equal(legacy.tabs.scratchpadOpen, false); assert.equal(legacy.tabs.destination(), null);
});

test("closing tabs only navigates, preserves thread lifecycle, and returns to overview after the last", async () => {
  const {tabs, visits, ids} = setup(), a = thread("a"), b = thread("b"), c = thread("c");
  tabs.open(a); tabs.open(b); tabs.open(c); tabs.open(b);
  await tabs.close("a");
  assert.deepEqual(visits, []);
  assert.equal(tabs.selected, "b");
  await tabs.close("b");
  assert.deepEqual(ids(), ["c"]); assert.equal(tabs.selected, "c");
  await tabs.close("c");
  assert.deepEqual(visits, ["c", null]); assert.deepEqual(ids(), []);
  assert.deepEqual([a, b, c], [thread("a"), thread("b"), thread("c")]);
  await tabs.close(null); assert.deepEqual(visits, ["c", null]);
});

test("project changes and reload retain tab order without automatically opening conversations", () => {
  const {tabs, storage, ids, visits} = setup();
  tabs.open(thread("a")); tabs.open(thread("b")); tabs.move("b", 0);
  tabs.setProject("/other"); tabs.open(thread("other"));
  tabs.setProject("/work"); assert.deepEqual(ids(), ["b", "a"]); assert.equal(tabs.selected, null);
  const restored = setup(storage);
  assert.deepEqual(restored.ids(), ["b", "a"]); assert.deepEqual(visits, []);
  assert.equal(restored.tabs.selected, null);
});

test("inventory updates and filters do not remove, reorder, or open tabs", () => {
  const {tabs, ids} = setup();
  tabs.open(thread("a")); tabs.open(thread("b")); tabs.overview();
  tabs.update([{...thread("a"), title: "Renamed", attention: "later"}, thread("extra")]);
  assert.deepEqual(ids(), ["a", "b"]); assert.equal(tabs.selected, null);
  assert.equal(tabs.items[0].title, "Renamed");
  tabs.update([]); assert.deepEqual(ids(), ["a", "b"]);
});

test("a submitted draft keeps its tab position and cannot duplicate the created thread", () => {
  const {tabs, ids, storage} = setup();
  tabs.open(thread("a")); tabs.open(thread("new-session")); tabs.open(thread("b"));
  tabs.open(thread("new-session"));
  assert.deepEqual(setup(storage).ids(), ["a", "b"]);
  tabs.replace("new-session", thread("created"));
  assert.deepEqual(ids(), ["a", "created", "b"]); assert.equal(tabs.selected, "created");
});

test("navigation guards protect drafts during sending and failures remain visible", async () => {
  const {tabs, ids, visits, errors} = setup(); tabs.open(thread("a")); tabs.open(thread("b"));
  tabs.canNavigate = () => false;
  await tabs.close("b"); await tabs.activate("a");
  assert.deepEqual(ids(), ["a", "b"]); assert.deepEqual(visits, []);
  tabs.canNavigate = () => true;
  tabs.onSelect = async () => { throw new Error("Unavailable"); };
  await tabs.activate("a"); assert.equal(errors[0].message, "Unavailable");
});

test("keyboard reordering cannot move Overview and ignores composition", () => {
  const {tabs, ids} = setup(); tabs.open(thread("a")); tabs.open(thread("b"));
  const event = {key: "ArrowLeft", altKey: true, shiftKey: true, preventDefault() {}};
  tabs.keydown({...event, isComposing: true}, "b"); assert.deepEqual(ids(), ["a", "b"]);
  tabs.keydown(event, "b"); assert.deepEqual(ids(), ["b", "a"]);
  tabs.keydown(event, null); assert.deepEqual(ids(), ["b", "a"]);
});

test("unavailable or malformed storage does not prevent opening conversations", () => {
  for (const stored of ["null", "{}", "invalid", '[null,{}, {"thread_id":"a"},{"thread_id":"a"}]']) {
    const {tabs} = setup(new Map([["agent-coord.thread-tabs.:/work", stored]]));
    tabs.open(thread("b")); assert.equal(tabs.selected, "b");
    assert.equal(new Set(tabs.items.map(item => item.thread_id)).size, tabs.items.length);
  }
});

test("status refreshes retain the dragged DOM tab until drop or cancellation", () => {
  const element = () => ({children: [], dataset: {}, scrollLeft: 0, classList: {add() {}},
    append(child) { this.children.push(child); }, replaceChildren() { this.children = []; },
    setAttribute() {}, contains: () => false, querySelectorAll: () => []});
  const container = element(), document = {createElement: element};
  const tabs = new ThreadTabs({container, document}); tabs.setProject("/work");
  tabs.open(thread("a")); tabs.open(thread("b"));
  const source = container.children[1], ends = [];
  tabs.onDragEnd = () => ends.push(true);
  source.ondragstart({dataTransfer: {setData() {}}});
  tabs.update([{...thread("a"), title: "Streaming update"}]);
  assert.equal(container.children[1], source, "streaming must not detach the native drag source");
  source.ondragend();
  assert.deepEqual(ends, [true]); assert.equal(tabs.dragging, null);
  assert.equal(container.children[1].children[0].textContent, "Streaming update");
  let prevented = false;
  tabs.onDragStart = () => false;
  container.children[1].ondragstart({preventDefault() { prevented = true; }});
  assert.equal(prevented, true); assert.equal(tabs.dragging, null);
});

test("Shift-click closes a conversation tab without selecting it", async () => {
  const element = () => ({children: [], dataset: {}, scrollLeft: 0, classList: {add() {}},
    append(child) { this.children.push(child); }, replaceChildren() { this.children = []; },
    setAttribute() {}, contains: () => false, querySelectorAll: () => []});
  const container = element(), visits = [], closed = [];
  const tabs = new ThreadTabs({container, document: {createElement: element}, onSelect: id => visits.push(id)});
  tabs.onClose = id => closed.push(id);
  tabs.setProject("/work"); tabs.open(thread("a")); tabs.open(thread("b"));
  await container.children[1].children[0].onclick({shiftKey: true});
  assert.deepEqual(tabs.items.map(item => item.thread_id), ["b"]);
  assert.equal(tabs.selected, "b");
  assert.deepEqual(closed, ["a"]); assert.deepEqual(visits, []);
  await container.children[1].children[0].onclick({shiftKey: false});
  assert.deepEqual(tabs.items.map(item => item.thread_id), ["b"]);
});

test("conversation tabs keep action dots through reading and refresh when blockers are handled", () => {
  const element = () => ({children: [], dataset: {}, attributes: {}, scrollLeft: 0, classList: {add() {}},
    append(child) { this.children.push(child); }, replaceChildren() { this.children = []; },
    setAttribute(key, value) { this.attributes[key] = value; }, contains: () => false, querySelectorAll: () => []});
  const container = element(), tabs = new ThreadTabs({container, document: {createElement: element}});
  tabs.setProject("/work");
  const approval = {...thread("approval"), response_state: "input", needs_attention: true, unread_result: true};
  tabs.open(approval);
  const tab = () => container.children[1].children[0];
  assert.equal(tab().dataset.needsAction, "true");
  assert.match(tab().attributes["aria-label"], /Action required/);
  tabs.update([{...approval, unread_result: false}]);
  assert.equal(tab().dataset.needsAction, "true", "reading must not clear a pending approval");
  tabs.update([{...approval, response_state: "working", needs_attention: false}]);
  assert.equal(tab().dataset.needsAction, "false"); assert.equal(tab().dataset.status, "working");
  const blocker = {...approval, response_state: "action", attention_reason: "blocked"};
  tabs.update([blocker]); assert.equal(tab().dataset.needsAction, "true");
  tabs.update([{...blocker, needs_attention: false}]); assert.equal(tab().dataset.needsAction, "false");
  assert.doesNotMatch(tab().attributes["aria-label"], /Action required/);
});

test("a family tab shows the displayed agent's state, not its root's pending request", () => {
  const element = () => ({children: [], dataset: {}, attributes: {}, scrollLeft: 0, classList: {add() {}},
    append(child) { this.children.push(child); }, replaceChildren() { this.children = []; },
    setAttribute(key, value) { this.attributes[key] = value; }, contains: () => false, querySelectorAll: () => []});
  const storage = new Map();
  const make = () => {
    const container = element(), tabs = new ThreadTabs({container, document: {createElement: element},
      storage: {getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value)}});
    tabs.setProject("/work");
    return {tabs, tab: () => container.children[1].children[0]};
  };
  // The root lead asked the user for input; its child previously reported a result.
  const lead = {...thread("lead"), title: "Lead", response_state: "input", needs_attention: true,
    attention_reason: "blocked", unread_result: false};
  const owner = {...thread("owner"), title: "Owner", response_state: "reply", needs_attention: true,
    attention_reason: "reply", unread_result: true};
  const {tabs, tab} = make();
  tabs.open(lead); tabs.setTree("lead", true);
  assert.equal(tab().dataset.needsAction, "true", "the root's own request marks its tab while displayed");
  tabs.selectConversation("lead", "owner");
  assert.equal(tab().dataset.needsAction, "false", "a not-yet-loaded agent must not inherit the root's request");
  tabs.update([lead, owner]);
  assert.equal(tab().dataset.needsAction, "false"); assert.equal(tab().dataset.unread, "true");
  // The user continues the displayed agent, which starts tool work.
  const working = {...owner, response_state: "working", needs_attention: false, attention_reason: null, unread_result: false};
  tabs.update([working]);
  assert.equal(tab().dataset.needsAction, "false"); assert.equal(tab().dataset.status, "working");
  assert.match(tab().attributes["aria-label"], /^Lead · Showing Owner · Lead needs action in its own conversation$/);
  // Inventory refreshes and reload keep the displayed agent's state.
  tabs.update([lead, working]);
  assert.equal(tab().dataset.needsAction, "false"); assert.equal(tab().dataset.status, "working");
  const reloaded = make();
  assert.equal(reloaded.tabs.conversationFor("lead"), "owner");
  assert.equal(reloaded.tab().dataset.needsAction, "false");
  reloaded.tabs.update([lead, working]);
  assert.equal(reloaded.tab().dataset.needsAction, "false"); assert.equal(reloaded.tab().dataset.status, "working");
  // A real request from the displayed agent still marks the tab.
  reloaded.tabs.update([{...working, response_state: "input", needs_attention: true, attention_reason: "blocked"}]);
  assert.equal(reloaded.tab().dataset.needsAction, "true");
  assert.match(reloaded.tab().attributes["aria-label"], /Showing Owner · Action required/);
  // Returning to the root shows its own outstanding request again.
  reloaded.tabs.selectConversation("lead", "lead");
  assert.equal(reloaded.tab().dataset.needsAction, "true"); assert.equal(reloaded.tab().dataset.status, "input");
  assert.equal(reloaded.tab().attributes["aria-label"], "Lead · Action required");
  reloaded.tabs.update([{...lead, needs_attention: false}]);
  assert.equal(reloaded.tab().dataset.needsAction, "false");
});

test("restart preserves tab order and selection through the initial inventory refresh", async () => {
  const {tabs, storage} = setup();
  tabs.open(thread("a")); tabs.open(thread("b")); tabs.move("b", 0); tabs.open(thread("a"));
  const reopened = setup(storage);
  reopened.tabs.update([{...thread("a"), title: "Renamed"}]);
  assert.deepEqual(reopened.ids(), ["b", "a"]);
  assert.equal(reopened.tabs.destination(), "a");
  await reopened.tabs.activate(reopened.tabs.destination());
  assert.equal(reopened.tabs.selected, "a");
  await reopened.tabs.close("a");
  assert.equal(setup(storage).tabs.destination(), "b");
  await reopened.tabs.close("b");
  assert.equal(setup(storage).tabs.destination(), null);
  assert.deepEqual(setup(storage).ids(), []);
});

test("Overview, Scratchpad and temporary destinations survive restart safely", () => {
  const {tabs, storage} = setup();
  tabs.onScratchpad = () => {};
  tabs.open(thread("a")); tabs.overview();
  assert.equal(setup(storage).tabs.destination(), null);
  tabs.scratchpad();
  const reopened = setup(storage); reopened.tabs.onScratchpad = () => {};
  assert.equal(reopened.tabs.destination(), "project-scratchpad");
  tabs.open(thread("new-session"));
  assert.equal(setup(storage).tabs.destination(), null);
  tabs.replace("new-session", thread("created"));
  assert.equal(setup(storage).tabs.destination(), "created");
  tabs.suspend();
  assert.equal(setup(storage).tabs.destination(), null);
});

test("each window and project keeps its own saved selection", () => {
  const values = new Map(), storage = {getItem: key => values.get(key), setItem: (key, value) => values.set(key, value)};
  const windowTabs = scope => new ThreadTabs({storage, scope});
  const first = windowTabs("native-0"), second = windowTabs("native-1");
  first.setProject("/work"); first.open(thread("a"));
  first.overview({remember: false}); first.setProject("/other"); first.open(thread("b"));
  second.setProject("/work"); second.open(thread("c"));
  const reopened = windowTabs("native-0");
  reopened.setProject("/work"); assert.equal(reopened.destination(), "a");
  reopened.setProject("/other"); assert.equal(reopened.destination(), "b");
  const other = windowTabs("native-1"); other.setProject("/work");
  assert.equal(other.destination(), "c");
});

test("legacy session tabs migrate once without reviving a closed persistent tab set", () => {
  const key = "agent-coord.thread-tabs.:/work", values = new Map();
  const storage = {getItem: key => values.get(key), setItem: (key, value) => values.set(key, value)};
  const fallbackStorage = {getItem: () => JSON.stringify([thread("legacy")])};
  const tabs = new ThreadTabs({storage, fallbackStorage}); tabs.setProject("/work"); tabs.update([]);
  assert.deepEqual(JSON.parse(values.get(key)).items, [{thread_id: "legacy", title: "Thread legacy"}]);
  values.set(key, JSON.stringify({items: [], selected: null}));
  const reopened = new ThreadTabs({storage, fallbackStorage}); reopened.setProject("/work");
  assert.deepEqual(reopened.items, []);
  values.set(key, JSON.stringify({items: [thread("a")], selected: "missing"}));
  const stale = new ThreadTabs({storage}); stale.setProject("/work");
  assert.equal(stale.destination(), null);
});

test("tabs expose active, blocked, unread-response, and idle indicators", () => {
  const element = () => ({children: [], dataset: {}, scrollLeft: 0, classList: {add() {}},
    append(child) { this.children.push(child); }, replaceChildren() { this.children = []; },
    setAttribute() {}, contains: () => false, querySelectorAll: () => []});
  const container = element(), document = {createElement: element};
  const tabs = new ThreadTabs({container, document}); tabs.setProject("/work");
  tabs.open({...thread("run"), response_state: "working", unread_result: true});
  tabs.open({...thread("blocked"), response_state: "input"});
  tabs.open({...thread("failed"), response_state: "failed"});
  tabs.open({...thread("answered"), response_state: "reply", unread_result: true});
  tabs.open({...thread("calm"), response_state: "available"});
  const state = id => {
    const wrapper = container.children.find(child => child.children[0].dataset.threadTab === id);
    return wrapper && {status: wrapper.children[0].dataset.status, unread: wrapper.children[0].dataset.unread};
  };
  assert.deepEqual(state("run"), {status: "working", unread: "true"});
  assert.deepEqual(state("blocked"), {status: "input", unread: "false"});
  assert.deepEqual(state("failed"), {status: "failed", unread: "false"});
  assert.deepEqual(state("answered"), {status: "reply", unread: "true"});
  assert.deepEqual(state("calm"), {status: "available", unread: "false"});
  tabs.update([{...thread("answered"), response_state: "reply", unread_result: false}]);
  assert.deepEqual(state("answered"), {status: "reply", unread: "false"});
});

test("startup restores the saved tab only when no explicit destination was requested", async () => {
  const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");
  const startup = source.slice(source.indexOf("  if (initialNavigation) await navigation.open"), source.indexOf("  state.dispatchReady = true;"));
  for (const destination of [{}, {initialNavigation: "agentcoord://overview"}, {initialThread: "linked"},
    {initialDispatcher: "dispatcher"}, {scratchpad: "1"}]) {
    const calls = [];
    const context = {initialNavigation: null, initialThread: "", initialDispatcher: null, initialMessage: null,
      state: {threadTabs: {destination: () => null}},
      ...destination, projectQuery: new URLSearchParams(destination.scratchpad ? "scratchpad=1" : ""),
      navigation: {open: async () => calls.push("link")}, select: async id => calls.push(id),
      openProjectScratchpad: () => calls.push("scratchpad"), restoreProjectTab: async () => calls.push("restore"), showError() {}};
    await vm.runInNewContext("(async () => {" + startup + "})()", context);
    assert.deepEqual(calls, [destination.initialNavigation ? "link" : destination.initialThread || destination.initialDispatcher
      || (destination.scratchpad ? "scratchpad" : "restore")]);
  }
});

test("a direct conversation opens while the initial overview request is outstanding", async () => {
  const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");
  const beforeRouting = source.slice(source.indexOf("  window.addEventListener", source.indexOf("  setupRollUp({document")),
    source.indexOf("  navigation = new agentCoordNavigation.Router"));
  const destination = source.slice(source.indexOf("  if (initialNavigation) await navigation.open"),
    source.indexOf("  state.dispatchReady = true;"));
  let releaseInventory;
  const calls = [];
  const context = {
    window: {addEventListener() {}}, state: {threadTabs: {destination: () => null}},
    savedViews: {restoreScroll: () => calls.push("scroll")}, connect() {},
    refreshList: () => new Promise(resolve => { releaseInventory = resolve; }),
    initialThread: "linked", initialMessage: null, initialNavigation: null, initialDispatcher: null,
    projectQuery: new URLSearchParams(), select: async id => calls.push(id), showError: assert.fail,
  };
  const boot = vm.runInNewContext("(async () => {" + beforeRouting + destination + "})()", context);
  await new Promise(resolve => setImmediate(resolve));
  try {
    assert.deepEqual(calls, ["linked"]);
  } finally {
    releaseInventory();
    await boot;
  }
  assert.deepEqual(calls, ["linked", "scroll"]);
});

test("reload of a selected child restores the family tab instead of creating a child tab", async () => {
  const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");
  const startup = source.slice(source.indexOf("  if (initialNavigation) await navigation.open"), source.indexOf("  state.dispatchReady = true;"));
  const calls = [], context = {initialNavigation: null, initialThread: "child", initialDispatcher: null, initialMessage: null,
    state: {threadTabs: {destination: () => "root", conversationFor: () => "child"}},
    projectQuery: new URLSearchParams(), select: async (id, options) => calls.push([id, options.tabId])};
  await vm.runInNewContext("(async () => {" + startup + "})()", context);
  assert.deepEqual(calls, [["child", "root"]]);
});

test("a background draft completion updates only its original project's tabs and saved destination", () => {
  const {tabs, storage} = setup();
  tabs.open(thread("new-session"));
  tabs.setProject("/other"); tabs.open(thread("new-session"));
  tabs.replace("new-session", thread("created"), {cwd: "/work"});
  assert.equal(tabs.cwd, "/other");
  assert.equal(tabs.selected, "new-session");
  assert.deepEqual(tabs.items.map(item => item.thread_id), ["new-session"]);
  assert.deepEqual(tabs.projects.get("/work").map(item => item.thread_id), ["created"]);
  const reopened = setup(storage);
  assert.equal(reopened.tabs.destination(), "created");
  assert.deepEqual(reopened.ids(), ["created"]);
});

test("Overview offers one dropdown/context menu without navigating until a layout is selected", () => {
  const element = () => ({children: [], dataset: {}, attributes: {}, scrollLeft: 0, classList: {add() {}},
    append(child) { this.children.push(child); }, replaceChildren() { this.children = []; },
    setAttribute(k, v) { this.attributes[k] = v; }, contains: () => false, querySelectorAll: () => []});
  const container = element(), opened = [], visits = [];
  const tabs = new ThreadTabs({container, document: {createElement: element}, onOverviewMenu: (anchor, event) => opened.push({anchor,event}), onSelect: id => visits.push(id)});
  tabs.setProject('/work');
  const overview = container.children[0], [tab, arrow] = overview.children;
  assert.equal(tab.attributes['aria-label'],'Overview'); assert.match(tab.innerHTML, /<svg[^>]*aria-hidden="true"/);
  assert.equal(arrow.attributes['aria-haspopup'],'menu');
  arrow.onclick({type:'click'}); overview.oncontextmenu({type:'contextmenu'});
  tab.onkeydown({key:'F10',shiftKey:true}); tab.onkeydown({key:'ArrowDown',altKey:true});
  assert.equal(opened.length,4); assert(opened.every(call => call.anchor === arrow)); assert.deepEqual(visits,[]);
  tab.onclick(); assert.deepEqual(visits,[null]);
});

test("tab ownership includes saved project working sets this window has not displayed", () => {
  const values = new Map();
  const storage = {getItem: key => values.get(key) ?? null, setItem: (key, value) => values.set(key, value),
    get length() { return values.size; }, key: index => [...values.keys()][index] ?? null};
  const saved = new ThreadTabs({storage, scope: ":0"});
  saved.setProject("/billing"); saved.open(thread("owned"));
  saved.setProject("/other"); saved.open(thread("visible"));
  new ThreadTabs({storage, scope: ":1"}).setProject("/billing");
  values.set("agent-coord.thread-tabs.:10:/billing", JSON.stringify({items: [thread("other-window")]}));
  const restored = new ThreadTabs({storage, scope: ":1"});
  restored.setProject("/billing");
  assert.equal(restored.has("owned"), false);
  const reopened = new ThreadTabs({storage, scope: ":0"});
  reopened.setProject("/other");
  assert.equal(reopened.has("visible"), true);
  assert.equal(reopened.has("owned"), true);
  assert.equal(reopened.has("other-window"), false);
  assert.equal(reopened.has(""), false);
});

test("a parent tab dot clears when its child's request is dismissed and stays blue while the parent works", () => {
  const element = () => ({children: [], dataset: {}, attributes: {}, scrollLeft: 0, classList: {add() {}},
    append(child) { this.children.push(child); }, replaceChildren() { this.children = []; },
    setAttribute(key, value) { this.attributes[key] = value; }, contains: () => false, querySelectorAll: () => []});
  const container = element(), tabs = new ThreadTabs({container, document: {createElement: element}});
  tabs.setProject("/work");
  // The backend rolls the child's request into the parent's needs_attention.
  const parent = {...thread("parent"), response_state: "available", needs_attention: true, attention_reason: "review",
    attention_items: [{thread_id: "child", reason: "review"}]};
  const child = {...thread("child"), response_state: "input", needs_attention: true, attention_reason: "review",
    supervisor_thread_id: "parent", attention_owner_thread_id: "child", can_handle_response: true,
    checkpoint: {id: 9, next_actor: "user", next_action: "Choose a plan"}};
  tabs.open(parent);
  const tab = () => container.children[1].children[0];
  tabs.update([parent, child]);
  assert.equal(tab().dataset.needsAction, "false", "a child's saved request is not the parent's need");
  const dismissed = {...child, handled_checkpoint_id: 9, needs_attention: false, can_handle_response: false};
  tabs.update([{...parent, needs_attention: false, attention_items: undefined}, dismissed]);
  assert.equal(tab().dataset.needsAction, "false");
  const failed = {...child, response_state: "failed", status: "idle", needs_attention: true};
  tabs.update([parent, failed]);
  assert.equal(tab().dataset.needsAction, "true", "a failed child escalates to its parent");
  tabs.update([{...parent, response_state: "working", status: "running"}, failed]);
  assert.equal(tab().dataset.needsAction, "false", "running outranks a child's failure");
  assert.equal(tab().dataset.status, "working");
  tabs.update([{...parent, response_state: "working", status: "running"}, {...child, status: "needs input"}]);
  assert.equal(tab().dataset.needsAction, "true", "a child's live approval outranks the parent's running state");
});

test("opening delegated child threads reuses the root family tab and preserves the root title", () => {
  const {tabs, ids} = setup();
  const root = {...thread("root"), title: "Root implementation"};
  const lead = {...thread("lead"), title: "Lead planner", creation_mode: "orchestration", created_by_thread_id: "root"};
  const specialist = {...thread("specialist"), title: "Database specialist", creation_mode: "orchestration", created_by_thread_id: "lead"};
  tabs.update([root, lead, specialist]);

  tabs.open(root);
  assert.equal(tabs.items[0].root_thread_id, "root");
  assert.equal(tabs.items[0].title, "Root implementation");

  // Opening a child with explicit rootThread reuses the root tab without renaming it.
  tabs.open(lead, {rootThread: root});
  assert.deepEqual(ids(), ["root"]);
  assert.equal(tabs.selected, "root");
  assert.equal(tabs.conversationFor("root"), "lead");
  assert.equal(tabs.items[0].title, "Root implementation");

  // Opening a deeper descendant from inventory lineage also reuses the root tab.
  tabs.open(specialist);
  assert.deepEqual(ids(), ["root"]);
  assert.equal(tabs.selected, "root");
  assert.equal(tabs.conversationFor("root"), "specialist");
  assert.equal(tabs.items[0].title, "Root implementation");

  // Refreshing inventory when child titles change never mutates the root tab's title.
  tabs.update([root, {...lead, title: "Renamed lead"}, {...specialist, title: "Renamed specialist"}]);
  assert.equal(tabs.items[0].title, "Root implementation");
  assert.equal(tabs.conversationFor("root"), "specialist");
});

function mobileSwitcher() {
  const {makeDocument, Element} = require("./web_dom_stub.js");
  const document = makeDocument(["conversation-tabs"]), container = document.getElementById("conversation-tabs");
  document.createTextNode = textContent => Object.assign(new Element("#text"), {textContent});
  document.defaultView = {matchMedia: () => ({addEventListener() {}, removeEventListener() {}})};
  document.createElement = tag => {
    const node = new Element(tag);
    Object.defineProperty(node, "parentElement", {get: () => node.parent});
    node.classList.add = name => node.classList.toggle(name, true);
    node.focus = () => { document.activeElement = node; };
    node.remove = () => node.parent.children.splice(node.parent.children.indexOf(node), 1);
    node.insertBefore = (child, before) => {
      if (child.parent) child.remove();
      child.parent = node;
      node.children.splice(before ? node.children.indexOf(before) : node.children.length, 0, child);
    };
    node.getBoundingClientRect = () => ({top: 0, bottom: 100});
    node.scrollIntoView = () => { node.revealed = true; };
    return node;
  };
  container.querySelectorAll = () => [];
  container.querySelector = selector => container.all().find(node =>
    selector === '[aria-controls="' + node.getAttribute("aria-controls") + '"]');
  const visits = [];
  const tabs = new ThreadTabs({document, container, onSelect: id => visits.push(id), onScratchpad() {}});
  tabs.setProject("/work");
  const open = () => {
    tabs.overview();
    tabs.switcher.onclick();
    return document.body.byTag("dialog")[0];
  };
  return {tabs, document, visits, open};
}

test("open switcher updates names and status, revealing only previously visible focus", () => {
  const {tabs, document, open} = mobileSwitcher();
  tabs.open(thread("a")); tabs.open(thread("b"));
  const dialog = open(), focused = dialog.byClass("list-tab-close")[1];
  focused.focus();
  const title = "Revised <literal> title";
  tabs.update([{...thread("a"), title, response_state: "idle", unread_result: true}]);
  assert.equal(dialog.byClass("list-tab-select")[0].text, title + " Unread result");
  assert.equal(dialog.byClass("list-tab-close")[0].getAttribute("aria-label"), "Close tab · " + title);
  assert.equal(document.activeElement, focused);
  assert.equal(dialog.byClass("list-tab-close")[1], focused);
  assert.ok(focused.revealed);
  focused.revealed = false;
  focused.getBoundingClientRect = () => ({top: -80, bottom: -36});
  tabs.update([thread("a")]);
  assert.equal(focused.revealed, false);
});

test("removed tabs, replaced child destinations and other projects invalidate old switcher actions", async () => {
  const {tabs, visits, open} = mobileSwitcher();
  tabs.open(thread("child"), {rootThread: thread("a")}); tabs.open(thread("b"));
  const dialog = open(), [family, other] = dialog.byClass("list-tab-row");
  tabs.update([{...thread("child"), title: "Updated child"}]);
  assert.equal(family.byClass("list-tab-prefix")[0].textContent + family.byClass("list-tab-child-title")[0].textContent,
    "Showing Updated child");
  tabs.items[0].conversation_id = "replacement";
  tabs.update([thread("replacement")]);
  for (const button of family.children) button.onclick({detail: 0});
  assert.ok(dialog.open);
  assert.equal(tabs.items.length, 2);
  await tabs.close("b");
  for (const button of other.children) button.onclick({detail: 0});
  assert.ok(dialog.open);
  assert.equal(dialog.byClass("list-tab-row").length, 1);
  const remaining = dialog.byClass("list-tab-row")[0];
  tabs.projects.set("/other", tabs.items.map(item => ({...item})));
  tabs.setProject("/other");
  assert.equal(dialog.open, false);
  for (const button of remaining.children) button.onclick({detail: 0});
  assert.equal(tabs.items.length, 1);
  assert.deepEqual(visits, []);
});

test("sole scratchpad is named by its switcher and final removal dismisses the sheet", async () => {
  const {tabs, open} = mobileSwitcher();
  tabs.scratchpad();
  const dialog = open();
  assert.match(tabs.switcher.getAttribute("aria-label"), /Scratchpad/);
  await tabs.close("project-scratchpad");
  assert.equal(dialog.open, false);
  assert.equal(tabs.switcher, null);
});


test("touch adjustment cannot turn a gap press or a shifted row into a tab close", () => {
  const {tabs, open} = mobileSwitcher();
  tabs.open(thread("a"));
  const dialog = open(), close = dialog.byClass("list-tab-close")[0];
  close.getBoundingClientRect = () => ({left: 100, right: 144, top: 0, bottom: 44});
  for (const [start, end] of [[96, 102], [102, 96]]) {
    close.onpointerdown({clientX: start, clientY: 20});
    close.onpointerup({clientX: end, clientY: 20});
    close.onclick({detail: 1});
    assert.ok(dialog.open);
    assert.equal(tabs.items.length, 1);
  }
  close.onpointerdown({clientX: 120, clientY: 20});
  close.onpointerup({clientX: 120, clientY: 20});
  close.onclick({detail: 1});
  assert.equal(tabs.items.length, 0);
});

test("switcher permits native keyboard activation across fractional scroll edges only", () => {
  const {tabs, open} = mobileSwitcher();
  tabs.open(thread("a"));
  const dialog = open(), row = dialog.byClass("list-tab-row")[0];
  dialog.byClass("list-tab-choices")[0].clientHeight = 100;
  for (const target of row.children) {
    target.offsetHeight = 44;
    for (const key of ["Enter", " "]) {
      for (const top of [-0.4375, 56.40625, -4, 60, 120]) {
        target.getBoundingClientRect = () => ({top, bottom: top + 44});
        target.revealed = false;
        let prevented = false;
        row.onkeydown({key, target, preventDefault() { prevented = true; }});
        const clipped = top < -1 || top > 57;
        assert.equal(prevented, clipped, key + " at " + top);
        assert.equal(target.revealed, clipped);
      }
    }
  }
});

test("family switcher anchors its single close control to the root tab above the displayed child", () => {
  const {tabs, open, visits} = mobileSwitcher();
  tabs.open(thread("child"), {rootThread: thread("root")});
  tabs.open(thread("other"));
  const dialog = open(), row = dialog.byClass("list-tab-row")[0];
  assert.equal(row.byClass("list-tab-child").length, 1);
  assert.equal(row.byClass("list-tab-close").length, 1);
  const close = row.byClass("list-tab-close")[0];
  assert.equal(close.getAttribute("aria-label"), "Close tab · Thread root");
  assert.equal(close.parent, row);
  const css = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/working-set.css"), "utf8");
  assert.match(css, /\.list-tab-row:has\(\.list-tab-child\) > \.list-tab-close\s*\{\s*align-self: start;/);
  close.onclick({detail: 0});
  assert.deepEqual(tabs.items.map(item => item.thread_id), ["other"]);
  assert.deepEqual(visits, []);
});

test("switcher provides optional breaks between identifier components without changing literal names", () => {
  const {tabs, open} = mobileSwitcher();
  const root = "  Catalog___export_2026/東京  <b>&  ", child = "Inventory__approved.csv";
  tabs.open({...thread("child"), title: child}, {rootThread: {...thread("root"), title: root}});
  const row = open().byClass("list-tab-row")[0];
  const parts = node => [node.textContent, ...node.children.map(child =>
    child.tagName === "wbr" ? "|" : child.tagName === "#text" ? child.textContent : "")].join("");
  const title = row.byClass("list-tab-title")[0];
  assert.equal(parts(title), "  Catalog___|export_|2026/|東京  <b>&  ");
  assert.equal(row.byClass("list-tab-prefix")[0].textContent + parts(row.byClass("list-tab-child-title")[0]),
    "Showing Inventory__|approved.csv");
  assert.equal(row.byClass("list-tab-close")[0].getAttribute("aria-label"), "Close tab · " + root);
  assert.equal(row.byTag("b").length, 0);
  tabs.update([{...thread("root"), title: "Annual report"}, {...thread("child"), title: "Current review"}]);
  assert.equal(row.byTag("wbr").length, 0);
  assert.equal(row.byClass("list-tab-prefix")[0].textContent + row.byClass("list-tab-child-title")[0].textContent,
    "Showing Current review");
});

test("family navigation accepts the child below Close and excludes the gap throughout a press", () => {
  const {tabs, document, open, visits} = mobileSwitcher();
  tabs.open(thread("child"), {rootThread: thread("root")});
  const dialog = open(), row = dialog.byClass("list-tab-row")[0];
  const [select, close] = row.children;
  select.getBoundingClientRect = () => ({left: 0, right: 420, top: 0, bottom: 120});
  const child = select.byClass("list-tab-child")[0];
  close.getBoundingClientRect = () => ({left: 376, bottom: 44});
  document.defaultView.getComputedStyle = () => ({columnGap: "8px"});
  document.elementFromPoint = (x, y) => y >= 52 ? child : x <= 368 ? select : x >= 376 && y < 44 ? close : row;
  const trailing = {clientX: 400, clientY: 70};
  const press = (start, end) => {
    select.onpointerdown(start);
    select.onpointerup(end);
    select.onclick({detail: 1});
  };
  for (const outside of [{clientX: 368, clientY: 20}, {clientX: 372, clientY: 20}, {clientX: 400, clientY: 48}, {clientX: 400, clientY: 20}]) {
    press(outside, trailing);
    press(trailing, outside);
    assert.ok(dialog.open);
    assert.deepEqual(visits, []);
  }
  press(trailing, trailing);
  assert.deepEqual(visits, ["root"]);
  assert.equal(tabs.conversationFor("root"), "child");
});

test("only the switcher prefix is secondary when a child title also starts with Showing", () => {
  const {tabs, open} = mobileSwitcher();
  const title = "Showing  <current> & previous";
  tabs.open({...thread("child"), title}, {rootThread: thread("root")});
  const row = open().byClass("list-tab-row")[0];
  const [prefix, name, status] = row.byClass("list-tab-child")[0].children[0].children;
  assert.equal(prefix.className, "list-tab-prefix");
  assert.equal(prefix.textContent, "Showing ");
  assert.equal(name.textContent, title);
  assert.equal(status.dataset.state, "working");
  assert.equal(row.byTag("current").length, 0);
  assert.equal(row.byClass("list-tab-close")[0].getAttribute("aria-label"), "Close tab · Thread root");
});

test("the only tab has an explicit Close tab label that follows inventory and root title changes", async () => {
  const {tabs, open, document} = mobileSwitcher();
  tabs.scratchpad();
  const dialog = open(), close = dialog.byClass("list-tab-close")[0];
  const check = (button, label, title) => {
    assert.equal(button.text, label);
    assert.equal(button.title, "Close tab · " + title);
    assert.equal(button.getAttribute("aria-label"), button.title);
  };
  check(close, "Close tab", "Scratchpad");
  close.focus();
  tabs.items.push(thread("root"));
  tabs.render();
  check(close, "×", "Scratchpad");
  assert.equal(document.activeElement, close);
  const root = dialog.byClass("list-tab-close")[0];
  check(root, "×", "Thread root");
  await tabs.close("project-scratchpad");
  check(root, "Close tab", "Thread root");
  tabs.update([{...thread("root"), title: "New <name>"}]);
  check(root, "Close tab", "New <name>");
  tabs.items[0].conversation_id = "child";
  tabs.update([thread("child")]);
  assert.equal(dialog.byClass("list-tab-child").length, 1);
  check(dialog.byClass("list-tab-close")[0], "Close tab", "New <name>");
});

test("switcher spacing varies continuously with height and orientation outside families", () => {
  const css = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/working-set.css"), "utf8");
  const rule = css.match(/\.list-tab-row \.list-tab-select:not\(:has\(\.list-tab-child\)\)\s*\{([^}]+)\}/)[1];
  assert.match(rule, /padding-block: clamp\(var\(--space-1\),[\s\S]*dvh[\s\S]*dvw\), var\(--space-2\)\)/);
  assert.doesNotMatch(css, /@media [^{]*(?:orientation|max-height)[^{]*\{\s*\.list-tab-row/);
  assert.match(css, /\.list-tab-choices:has\(> \.list-tab-row:last-child :focus-visible\)[^}]+scroll-padding-bottom: var\(--space-0-5\)/);
  assert.match(css, /\.list-tab-row button\s*\{\s*min-height: var\(--hit-target\);/);
});
