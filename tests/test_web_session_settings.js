"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");

function setup() {
  const elements = new Map();
  const context = {listRequest: 0, $: id => { if (!elements.has(id)) elements.set(id, {setAttribute(key, value) { this[key] = value; }, getBoundingClientRect() { return {width: 100}; }}); return elements.get(id); },
    state: {busy: false, selected: "one", sessions: [{thread_id: "one"}], detail: {session: {client: "codex", model: "test-model", effort: "high", yolo: 1}, work_thread: {thread_id: "one", browser_session: true, attention: "now", title: "One"}, running: false}, commandFeedback: new Map(), drafts: new Map(), closing: new Set()},
    renderModelPicker() {}, renderStatus() {}, refreshDetail: async () => {}, refreshList: async () => {}, sessionPath: id => "sessions/" + id,
    threadPath: id => "threads/" + id, renderList() {}, showError(error) { throw error; },
    select: async id => { context.state.selected = id; },
    goHome: () => { context.state.selected = null; context.state.detail = null; }};
  const storage = new Map();
  context.DispatchUI = require("../plugins/agent-coord/scripts/agent_coord/web/dispatch.js");
  context.sessionStorage = {getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key)};
  vm.createContext(context);
  vm.runInContext(source.slice(source.indexOf("function isSessionDraft()"), source.indexOf("function sessionModelClients(")), context);
  vm.runInContext(source.slice(source.indexOf("function sessionPermissionsUnavailable("), source.indexOf("function renderStatus(")), context);
  vm.runInContext(source.slice(source.indexOf("async function sendMessage("), source.indexOf('$("composer").onsubmit')), context);
  vm.runInContext(source.slice(source.indexOf("async function toggleThreadClosed("), source.indexOf('$("close-thread").onclick')), context);
  vm.runInContext(source.slice(source.indexOf("async function forkThread("), source.indexOf("async function boot(")), context);
  return context;
}

test("status line shows group and native permission choice without duplicating model or effort", () => {
  const c = setup();
  c.state.organization = {projects: [{id: "group-one", name: "Release work"}]};
  c.state.detail.work_thread.project_id = "group-one";
  c.state.detail.session.permission_mode = "native-choice";
  c.state.detail.session.permission_modes = [{id: "native-choice", label: "Native choice"}];
  c.renderSessionSettings();
  assert.equal(c.$("status-group").textContent, "Release work");
  assert.equal(c.$("status-group").hidden, false);
  assert.equal(c.$("edit-permissions").textContent, "Permissions · Native choice");
  assert.equal(c.$("session-model").textContent, undefined);
  assert.equal(c.$("session-effort").textContent, undefined);
  c.state.detail.work_thread.project_id = null;
  c.state.detail.work_thread.browser_session = false;
  c.renderSessionSettings();
  assert.equal(c.$("status-group").hidden, true);
  assert.equal(c.$("session-settings").hidden, true);
});

test("opening a permissions menu preserves the actual saved provider choice", async () => {
  const c = setup(); let options;
  Object.assign(c.state.detail.session, {permission_mode: "provider/native", permission_modes: [
    {id: "provider/native", label: "Native choice"}, {id: "provider/other", label: "Another choice"}]});
  c.state.permissionMenu = {open: async (_, value) => { options = value; }};
  c.api = async () => assert.fail("Catalog in session should not need a request or mutation");
  await c.openSessionPermissions();
  const catalog = await options.load();
  assert.equal(catalog.permission_mode, "provider/native");
  assert.equal(c.state.detail.session.permission_mode, "provider/native");
  assert.equal(c.state.detail.session.yolo, 1);
});

test("the menu writes a native mode ID and retains state on failure", async () => {
  const c = setup(); c.state.detail.session.permission_mode = "before";
  c.api = async (path, body) => {
    assert.equal(path, "sessions/one");
    assert.equal(JSON.stringify(body), JSON.stringify({permission_mode: "provider/native"}));
    return {...c.state.detail.session, permission_mode: "provider/native"};
  };
  await c.saveSessionPermissions({id: "provider/native"});
  assert.equal(c.state.detail.session.permission_mode, "provider/native");
  c.api = async () => {throw new Error("Could not save");};
  await assert.rejects(c.saveSessionPermissions({id: "other"}), /Could not save/);
  assert.equal(c.state.detail.session.permission_mode, "provider/native");
});

test("running sessions, disabled modes and stale menus cannot change settings", async () => {
  const c = setup(); c.api = async () => assert.fail("Must not mutate");
  c.state.permissionMenu = {open: () => assert.fail("Running sessions cannot open the menu"), sync() {}};
  c.state.detail.running = true;
  c.renderSessionSettings(); assert.equal(c.$("edit-permissions").disabled, true);
  c.openSessionPermissions();
  await assert.rejects(c.saveSessionPermissions({id: "native"}), /conversation changed/);
  c.state.detail.running = false;
  await assert.rejects(c.saveSessionPermissions({id: "native", available: false}), /unavailable/);
  await assert.rejects(c.saveSessionPermissions({id: "native"}, {id: "previous", client: "codex"}), /conversation changed/);
});

test("missing catalogs load lazily and preserve an unavailable saved selection", async () => {
  const c = setup();
  Object.assign(c.state.detail.session, {cwd: "/project/child", permission_mode: "saved-exception", permission_modes: [], permission_mode_effective: "observed-native"});
  c.api = async path => {
    assert.equal(path, "permission-modes?client=codex&yolo=true&cwd=%2Fproject%2Fchild");
    return {permission_mode: "legacy-mapped", permission_modes: [{id: "offered", label: "Offered choice"}]};
  };
  const catalog = await c.sessionPermissionCatalog(c.state.detail.session);
  assert.equal(catalog.permission_mode, "saved-exception");
  assert.equal(catalog.permission_mode_effective, "observed-native");
  assert.equal(catalog.permission_modes.at(-1).id, "saved-exception");
  assert.equal(catalog.permission_modes.at(-1).available, false);
  assert.equal(c.state.detail.session.permission_mode, "saved-exception");
});

test("slash command feedback appears without fabricating conversation items", async () => {
  const c = setup();
  c.$("message").value = "/effort high";
  c.api = async (path, body) => {
    assert.equal(path, "sessions/one/messages");
    assert.equal(body.message, "/effort high");
    return {command: {message: "Next message: test-model · high reasoning."}};
  };
  await c.sendMessage();
  c.renderSessionSettings();
  assert.match(c.$("command-feedback").textContent, /high reasoning/);
  assert.equal(c.$("message").value, "");
  assert.equal(c.state.busy, false);
  c.state.selected = "two";
  c.renderSessionSettings();
  assert.equal(c.$("command-feedback").hidden, true);
});

test("a /model command shows the saved model before the detail refresh, as the picker does", async () => {
  const c = setup();
  c.refreshDetail = () => new Promise(() => {});
  c.$("message").value = "/model other-model";
  c.api = async () => ({command: {name: "/model", message: "Next message: other-model · low reasoning."},
    session: {thread_id: "one", client: "codex", model: "other-model", effort: "low", yolo: 1}});
  await c.sendMessage();
  assert.equal(c.state.detail.session.model, "other-model");
  assert.equal(c.state.detail.session.effort, "low");
});

test("a command result for another thread leaves the selected session unchanged", async () => {
  const c = setup();
  c.$("message").value = "/model other-model";
  c.api = async () => { c.state.selected = "two"; c.state.detail = {session: {model: "two-model"}}; return {command: {message: "ok"}, session: {thread_id: "one", model: "other-model"}}; };
  await c.sendMessage();
  assert.equal(c.state.detail.session.model, "two-model");
});

test("permissions feedback stays compact while retaining the full explanation", () => {
  const c = setup();
  for (const [mode, expected] of [["yolo", "YOLO · Full access, no approvals"], ["default", "Permissions · Approval prompts enabled"]]) {
    const message = `Permissions: ${mode} — full explanation and command instructions.`;
    c.state.commandFeedback.set("one", message);
    c.renderSessionSettings();
    assert.equal(c.$("command-feedback").textContent, expected);
    assert.equal(c.$("command-feedback").title, message);
  }
  c.state.selected = "new-session";
  c.state.newSessionDraft = {commandFeedback: "Permissions: yolo — full machine access without approval prompts."};
  c.renderSessionSettings();
  assert.equal(c.$("command-feedback").textContent, "YOLO · Full access, no approvals");
  c.state.newSessionDraft.commandFeedback = "Available models: first, second";
  c.renderSessionSettings();
  assert.equal(c.$("command-feedback").textContent, "Available models: first, second");
  assert.equal(c.$("command-feedback").title, "");
  c.state.newSessionDraft.commandFeedback = null;
  c.renderSessionSettings();
  assert.equal(c.$("command-feedback").hidden, true);
});

test("failed commands keep the draft and running sessions cannot change settings", async () => {
  const c = setup();
  c.$("message").value = "/effort invalid";
  c.api = async () => { throw new Error("Unsupported effort"); };
  await assert.rejects(c.sendMessage(), /Unsupported/);
  assert.equal(c.$("message").value, "/effort invalid");
  assert.equal(c.state.busy, false);
  c.state.detail.running = true;
  c.state.detail.activeTurn = "turn-one";
  c.api = async () => { throw new Error("Wait for the running turn to finish before changing model or effort."); };
  await assert.rejects(c.sendMessage(), /Wait for the running turn/);
  assert.equal(c.$("message").value, "/effort invalid");
});

test("permission and settings commands restore composer focus after refreshing", async () => {
  for (const command of ["/yolo", "/permissions yolo", "/permissions default", "/model", "/effort high", "/cd", "/help"]) {
    const c = setup(), input = c.$("message");
    const doc = {body: {}, documentElement: {}, activeElement: input, hasFocus: () => true, querySelector: () => null};
    input.ownerDocument = doc; input.value = command;
    input.focus = options => { assert.equal(options.preventScroll, true); doc.activeElement = input; };
    c.api = async () => ({command: {message: "Settings updated"}});
    c.refreshDetail = async () => { doc.activeElement = doc.body; };
    await c.sendMessage();
    assert.equal(input.value, "");
    assert.equal(doc.activeElement, input, command + " leaves the composer ready to type");
  }
});

test("command completion respects deliberate focus changes and navigation", async () => {
  for (const destination of ["other control", "other thread", "overview and back", "dialog", "other window", "hidden composer", "disabled input", "unfocused submission"]) {
    const c = setup(), input = c.$("message");
    const doc = {body: {}, documentElement: {}, activeElement: input, hasFocus: () => true, querySelector: () => null};
    input.ownerDocument = doc; input.value = "/permissions yolo";
    input.focus = () => assert.fail("Must preserve " + destination);
    if (destination === "unfocused submission") doc.activeElement = {};
    c.api = async () => ({command: {message: "Settings updated"}});
    c.refreshDetail = async () => {
      doc.activeElement = doc.body;
      if (destination === "other control") doc.activeElement = {};
      if (destination === "other thread") c.state.selected = "two";
      if (destination === "overview and back") c.state.navigationRevision = 2;
      if (destination === "dialog") doc.querySelector = () => ({});
      if (destination === "other window") doc.hasFocus = () => false;
      if (destination === "hidden composer") c.$("composer").hidden = true;
      if (destination === "disabled input") input.disabled = true;
    };
    await c.sendMessage();
  }
});

test("switching threads during a command preserves the new thread draft", async () => {
  const c = setup();
  c.$("message").value = "/model";
  c.api = async () => {
    c.state.selected = "two"; c.$("message").value = "draft two";
    return {command: {message: "Available models"}};
  };
  await c.sendMessage();
  assert.equal(c.$("message").value, "draft two");
  assert.equal(c.state.commandFeedback.get("one"), "Available models");
});

test("fork command uses the thread endpoint, clears the command and opens the fork", async () => {
  const c = setup();
  c.$("message").value = "  /FORK "; c.state.drafts.set("one", "  /FORK ");
  c.state.commandFeedback.set("one", "Old feedback");
  c.state.rollUp = {ticket() {}, responded() { assert.fail("A thread command must not count as a reply"); }};
  c.api = async (path, body) => {
    assert.equal(path, "threads/one/fork");
    assert.deepEqual(Object.keys(body), []);
    return {thread_id: "child"};
  };
  c.select = async id => {
    assert.equal(c.$("message").value, "", "Clear the command before navigation saves the source draft");
    c.state.selected = id;
  };
  await c.sendMessage();
  assert.equal(c.state.selected, "child");
  assert.equal(c.state.drafts.has("one"), false);
  assert.equal(c.state.commandFeedback.has("one"), false);
  assert.equal(c.state.forking, false);
  assert.equal(c.state.busy, false);
});

test("close commands run immediately for both providers even when queueing", async () => {
  for (const client of ["codex", "claude"]) {
    const c = setup();
    c.state.detail.work_thread.client = client;
    c.state.detail.running = true; c.state.detail.activeTurn = "turn";
    c.$("message").value = "/close";
    c.api = async (path, body) => {
      assert.equal(path, "threads/one/close");
      assert.deepEqual(Object.keys(body), []);
    };
    await c.sendMessage("queue");
    assert.equal(c.state.selected, null);
    assert.equal(c.state.sessions.length, 0);
    assert.equal(c.$("view").value, "active");
    assert.equal(c.$("message").value, "");
    assert.equal(c.state.closing.size, 0);
    assert.equal(c.state.busy, false);
  }
});

test("thread command errors preserve drafts and never fall through to model prompts", async () => {
  for (const command of ["/fork", "/close"]) {
    const c = setup();
    c.$("message").value = command; c.state.drafts.set("one", command);
    let calls = 0;
    c.api = async path => {
      assert.equal(path, "threads/one" + command); calls++;
      throw new Error(command === "/fork" ? "Fork requires an open, idle Codex thread" : "The turn is still stopping");
    };
    await assert.rejects(c.sendMessage(), /Fork requires|still stopping/);
    assert.equal(calls, 1);
    assert.equal(c.$("message").value, command);
    assert.equal(c.state.drafts.get("one"), command);
    assert.equal(c.state.selected, "one");
    assert.equal(c.state.busy, false);
    assert.equal(c.state.closing.size, 0);
  }
});

test("thread commands reject extra arguments and attachments without taking action", async () => {
  for (const command of ["/fork", "/close"]) {
    const c = setup();
    c.api = async () => assert.fail("Invalid command must not invoke an action or send a message");
    c.$("message").value = command + " extra";
    await assert.rejects(c.sendMessage(), /without arguments/);
    assert.equal(c.$("message").value, command + " extra");
    c.$("message").value = command;
    c.state.attachments = {snapshot: () => [{name: "image.png", url: "image"}], pending: () => false};
    await assert.rejects(c.sendMessage(), /Remove attached images/);
    assert.equal(c.$("message").value, command);
  }
});

test("navigation during thread commands preserves the new thread and draft", async () => {
  for (const command of ["/fork", "/close"]) {
    const c = setup();
    c.$("message").value = command; c.state.drafts.set("one", command);
    c.api = async path => {
      assert.equal(path, "threads/one" + command);
      c.state.selected = "two"; c.$("message").value = "Draft two";
      return {thread_id: "child"};
    };
    await c.sendMessage();
    assert.equal(c.state.selected, "two");
    assert.equal(c.$("message").value, "Draft two");
    assert.equal(c.state.drafts.has("one"), false);
  }
});

test("fork preserves text entered while the command runs", async () => {
  const c = setup();
  c.$("message").value = "/fork";
  c.api = async () => { c.$("message").value = "New source draft"; return {thread_id: "child"}; };
  c.select = async () => assert.equal(c.$("message").value, "New source draft");
  await c.sendMessage();
});

test("permission focus follows the visible entry across compact and desktop layouts", async () => {
  const c = setup();
  let visible = "composer-more", anchor;
  for (const id of ["composer-more", "edit-permissions", "mobile-chat-actions"])
    c.$(id).getBoundingClientRect = () => ({width: id === visible ? 44 : 0});
  c.state.permissionMenu = {open(trigger, options) {
    assert.equal(trigger, c.$("composer-more"));
    anchor = options.anchor;
  }};
  await c.openSessionPermissions();
  for (visible of ["mobile-chat-actions", "edit-permissions", "composer-more"])
    assert.equal(anchor(), c.$(visible));
});

test("keyboard permission changes require a fresh press on the visible target", () => {
  const {PermissionMenu} = require("../plugins/agent-coord/scripts/agent_coord/web/permission-menu.js");
  let visible = false, clicks = 0;
  const button = {
    tagName: "BUTTON", click() { clicks++; }, querySelector: () => null,
    getBoundingClientRect: () => ({left: 5, top: 10, width: 90, height: 44}),
    contains: target => target === button,
  };
  const doc = {activeElement: button, addEventListener() {}, elementFromPoint(x, y) {
    assert.deepEqual([x, y], [50, 32]);
    return visible ? button : null;
  }};
  const menu = new PermissionMenu({document: doc, view: {addEventListener() {}}});
  menu.reveal = () => { visible = true; };
  function keyEvent(key, release = false, repeat = false) {
    let prevented = false;
    menu.activate({key, target: button, repeat, preventDefault() { prevented = true; }}, release);
    assert.ok(prevented);
  }
  for (const key of ["Enter", " "]) {
    visible = false;
    keyEvent(key);
    keyEvent(key, false, true);
    keyEvent(key, true);
    assert.equal(clicks, 0);
  }
  keyEvent(" ");
  visible = false;
  keyEvent(" ", true);
  assert.equal(clicks, 0);
  keyEvent(" ");
  doc.activeElement = null;
  keyEvent(" ", true);
  assert.equal(clicks, 0);
  doc.activeElement = button;
  keyEvent(" ");
  keyEvent(" ", true);
  keyEvent("Enter");
  keyEvent("Enter", false, true);
  assert.equal(clicks, 2);
});

test("a reachable permission description cannot authorize a choice behind the sticky summary", () => {
  const {PermissionMenu} = require("../plugins/agent-coord/scripts/agent_coord/web/permission-menu.js");
  let top = 30, clicks = 0;
  const label = {
    getBoundingClientRect: () => ({left: 10, width: 80, top, height: 16, bottom: top + 16}),
    contains: node => node === label,
  };
  const button = {
    tagName: "BUTTON", querySelector: () => label,
    getBoundingClientRect: () => ({left: 0, width: 100, top: top - 4, height: 60}),
    contains: node => node === button || node === label,
    click() { clicks++; },
  };
  const doc = {addEventListener() {}, activeElement: button,
    elementFromPoint: (x, y) => y < 50 ? null : y < top + 16 ? label : button};
  const menu = new PermissionMenu({document: doc, view: {addEventListener() {}}});
  const panelTop = 10;
  menu.panel = {
    clientTop: 0, clientHeight: 200, style: {scrollPaddingTop: "40px"},
    getBoundingClientRect: () => ({top: panelTop}),
  };
  menu.reveal = () => { top = 54; };
  const press = (key, release = false) => menu.activate({target: button, key, preventDefault() {}}, release);
  press("Enter");
  assert.equal(clicks, 0);
  top = 30;
  press(" ");
  press(" ", true);
  assert.equal(clicks, 0);
  press(" ");
  top = 30;
  press(" ", true);
  assert.equal(clicks, 0);
  press("Enter");
  assert.equal(clicks, 1);
});

test("permission summary distinguishes an unavailable request from a known native mode", () => {
  const {PermissionMenu} = require("../plugins/agent-coord/scripts/agent_coord/web/permission-menu.js");
  const doc = {addEventListener() {}, createElement() {
    return {children: [], append(...nodes) { this.children.push(...nodes); }};
  }};
  const menu = new PermissionMenu({document: doc, view: {addEventListener() {}}});
  const modes = [
    {id: "review", label: "Review", available: false, reason: "Excluded by policy."},
    {id: "manual", label: "Manual"},
  ];
  const lines = (selected, effective) => menu.summary(modes, selected, effective).children
    .map(row => row.children.map(node => node.textContent));
  const request = ["Requested for next message", "Review", "Unavailable"];
  assert.deepEqual(lines("review", "manual"), [request, ["Current native mode", "Manual"]]);
  assert.deepEqual(lines("review", "review"), [request]);
  assert.deepEqual(lines("review", null), [request]);
  for (const current of ["manual", null, undefined, ""])
    assert.deepEqual(lines("manual", current), [["Next message", "Manual"]]);
  assert.deepEqual(lines("manual", "review"), [["Requested for next message", "Manual"], ["Current native mode", "Review"]]);
  assert.deepEqual(lines("manual", "custom"), [["Requested for next message", "Manual"], ["Current native mode", "custom"]]);
});

test("permission menu clears the draft toolbar while retaining the More anchor", () => {
  const {PermissionMenu} = require("../plugins/agent-coord/scripts/agent_coord/web/permission-menu.js");
  const viewport = {offsetLeft: 20, offsetTop: 30, width: 340, height: 570, addEventListener() {}};
  const view = {visualViewport: viewport, addEventListener() {},
    getComputedStyle: () => ({getPropertyValue: key => key === "--chat-menu-edge" ? "12px" : "8px"})};
  const menu = new PermissionMenu({document: {addEventListener() {}}, view});
  const divider = {top: 527, height: 53};
  const trigger = {
    getBoundingClientRect: () => ({top: 536, bottom: 580, right: 295}),
    closest: selector => selector === ".session-draft .composer-toolbar" ? {getBoundingClientRect: () => divider} : null,
  };
  let rowReads = 0;
  const row = {classList: {toggle() {}}, get offsetHeight() { rowReads++; return 60; }};
  const panelWidth = 240;
  const style = {setProperty() {}};
  menu.trigger = trigger;
  menu.panel = {
    style, classList: {toggle() {}}, querySelector: () => null, querySelectorAll: () => [row], contains: () => false,
    clientWidth: panelWidth, scrollHeight: 500, get clientHeight() { return parseFloat(style.maxHeight); },
    getBoundingClientRect: () => ({width: panelWidth, height: Math.min(500, parseFloat(style.maxHeight))}),
  };
  menu.position();
  assert.equal(menu.trigger, trigger);
  assert.equal(style.left, "55px");
  assert.equal(style.top, "42px");
  assert.equal(parseFloat(style.top) + parseFloat(style.maxHeight), divider.top - 8);
  viewport.offsetLeft += 5;
  menu.position();
  assert.equal(rowReads, 1, "horizontal movement does not remeasure every choice");
  divider.height = 0; // A display:contents wrapper supplies no layout box.
  menu.position();
  assert.equal(parseFloat(style.top) + parseFloat(style.maxHeight), 536 - 8);
  assert.equal(rowReads, 2, "available height changes invalidate row measurements");
});
