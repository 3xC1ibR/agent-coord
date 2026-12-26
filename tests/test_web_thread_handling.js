"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const grouping = require("../plugins/agent-coord/scripts/agent_coord/web/thread-groups.js");
const {threadViews} = require("../plugins/agent-coord/scripts/agent_coord/web/views.js");
const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");

function response(extra = {}) {
  return {thread_id: "one", title: "Recommendation", attention: "now", response_state: "reply",
    checkpoint: {id: 12, phase: "finished"}, turn_completion: {id: 8},
    can_handle_response: true, needs_attention: true, unhandled_response: true, ...extra};
}
function setup(item = response()) {
  const c = {listRequest: 0, state: {sessions: [item], detail: null, selected: null, updatingThreads: new Set()},
    threadPath: id => "threads/" + id, renderList() {}, renderThread() {}, refreshList: async () => {}};
  vm.createContext(c);
  vm.runInContext(source.slice(source.indexOf("async function updateThreadAttention("), source.indexOf("function threadCard(")), c);
  return c;
}

function cardSetup(item) {
  class Element {
    constructor(tag, text = null, className = "") {
      this.tagName = tag; this.textContent = text; this.className = className;
      this.children = []; this.dataset = {}; this.attributes = {};
    }
    append(...children) { this.children.push(...children); }
    setAttribute(key, value) { this.attributes[key] = value; }
    get lastChild() { return this.children.at(-1); }
    insertBefore(child, before) { this.children.splice(this.children.indexOf(before), 0, child); }
    replaceChildren(...children) { this.children = children; }
  }
  const c = setup(item);
  Object.assign(c, {threadGrouping: grouping, node: (...args) => new Element(...args),
    document: {createElementNS: (_, tag) => new Element(tag), createTextNode: text => new Element("text", text)},
    associationLabel: () => "Workspace", relativeTime: () => "now",
    action: callback => callback(), select: () => assert.fail("Dismiss must not open the card")});
  c.state.closing = new Set(); c.state.pinning = new Set();
  const moveHelper = source.indexOf("function threadMoveUnavailable(");
  vm.runInContext(source.slice(moveHelper, source.indexOf("\n}", moveHelper) + 2), c);
  vm.runInContext(source.slice(source.indexOf("function threadCard("), source.indexOf("function groupHeading(")), c);
  return c;
}

test("Dismiss handles replies and saved blockers without opening the card", async () => {
  for (const inAttention of [true, false]) {
    for (const response_state of ["reply", "action", "input"]) {
      const item = response({links: [], status: "idle", response_state}), c = cardSetup(item);
      c.api = async (path, body) => {
        assert.equal(path, "threads/one");
        assert.equal(body.handled, true);
        assert.equal(body.handled_checkpoint_id, 12);
        assert.equal(body.handled_completion_id, 8);
        return {...item, can_handle_response: false};
      };
      const card = c.threadCard(item, false, inAttention);
      const controls = card.children.find(child => child.className === "card-actions");
      const endActions = controls.children.find(child => child.className === "card-end-actions");
      const dismiss = endActions.children.find(child => child.dataset.action === "handle");
      assert.deepEqual(Array.from(endActions.children, child => child.dataset.action), ["handle"]);
      const more = card.children.find(child => child.className === "card-title-actions").children.find(child => child.dataset.action === "more");
      assert.equal(more.textContent, "…");
      let menu;
      c.state.threadActions = {notify() {}, showMenu: (trigger, title, items) => { menu = items; }};
      more.onclick({stopPropagation() {}});
      assert.deepEqual(Array.from(menu, item => item.label), ["Add to group", "Move to project…", "Move working directory…", "Pin", "Make quiet", "Move to Later…"]);
      assert.ok(dismiss);
      assert.equal(dismiss.textContent, "Dismiss");
      assert.equal(dismiss.attributes["aria-label"], "Dismiss · Recommendation");
      let stopped = false;
      await dismiss.onclick({stopPropagation() { stopped = true; }});
      assert.equal(stopped, true);
      assert.equal(c.state.selected, null);
    }
  }
});

test("Dismiss is absent for live input and disabled while the card is saving or closing", () => {
  const item = response({links: []}), c = cardSetup(item);
  const control = () => c.threadCard(item, false, true).children
    .find(child => child.className === "card-actions")?.children.find(child => child.className === "card-end-actions")
    ?.children.find(child => child.dataset.action === "handle");
  c.state.updatingThreads.add(item.thread_id);
  assert.equal(control().disabled, true);
  c.state.updatingThreads.clear(); c.state.closing.add(item.thread_id);
  assert.equal(control().disabled, true);
  item.can_handle_response = false;
  assert.equal(control(), undefined);
});

test("detail and roll-up actions use consistent Dismiss terminology", () => {
  const html = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/index.html"), "utf8");
  assert.match(html, /id="handle-response"[^>]*>Dismiss<\/button>/);
  assert.match(html, /id="roll-up-handle"[^>]*>Dismiss &amp; next<\/button>/);
  assert.doesNotMatch(source + html, /Mark handled|Mark reviewed|Handled &amp; next/);
});

test("handling a card acknowledges only its displayed response and leaves navigation alone", async () => {
  const item = response({pinned: true}), c = setup(item);
  c.state.selected = "other"; c.state.detail = {work_thread: {thread_id: "other"}};
  c.api = async (path, body) => {
    assert.equal(path, "threads/one");
    assert.deepEqual(JSON.parse(JSON.stringify(body)), {handled: true, handled_checkpoint_id: 12, handled_completion_id: 8});
    return {...item, response_state: "available", unhandled_response: false, needs_attention: false, can_handle_response: false};
  };
  await c.markThreadHandled(item);
  assert.equal(c.state.selected, "other");
  assert.equal(c.state.detail.work_thread.thread_id, "other");
  assert.equal(c.state.sessions[0].pinned, true);
  assert.equal(c.state.sessions[0].attention, "now");
  assert.deepEqual(grouping.groupThreads(c.state.sessions).phases.flatMap(g => g.threads).map(t => t.thread_id), ["one"]);
});

test("dismissing a failed agent's paused inbox names the displayed pause; other receipts stay unchanged", async () => {
  const key = "wake:one:1795824219.969116";
  const item = response({response_state: "failed", attention_key: key, wake_paused: true, wake_pause_kind: "failure"}), c = setup(item);
  const bodies = [];
  c.api = async (path, body) => { bodies.push(JSON.parse(JSON.stringify(body))); return {...item, response_state: "action", needs_attention: false, can_handle_response: false}; };
  await c.markThreadHandled(item);
  // Older runtimes reject unknown fields, so only a paused inbox sends its key.
  await c.markThreadHandled(response({attention_key: "completion:8:checkpoint:12"}));
  assert.deepEqual(bodies, [
    {handled: true, handled_attention_key: key, handled_checkpoint_id: 12, handled_completion_id: 8},
    {handled: true, handled_checkpoint_id: 12, handled_completion_id: 8},
  ]);
});

test("failed handling keeps the response pending and releases its controls", async () => {
  const item = response(), c = setup(item);
  c.api = async () => { throw new Error("Connection lost"); };
  await assert.rejects(c.markThreadHandled(item), /Connection lost/);
  assert.equal(c.state.sessions[0], item);
  assert.equal(grouping.awaitsUser(item), true);
  assert.equal(c.state.updatingThreads.size, 0);
});

test("repeated clicks submit once, and a newer response returned by the API remains pending", async () => {
  const item = response(), c = setup(item);
  let finish, requests = 0;
  c.api = () => { requests++; return new Promise(resolve => { finish = resolve; }); };
  const saving = c.markThreadHandled(item);
  await c.markThreadHandled(item);
  assert.equal(requests, 1);
  finish(response({turn_completion: {id: 9}}));
  await saving;
  assert.equal(c.state.sessions[0].turn_completion.id, 9);
  assert.equal(grouping.awaitsUser(c.state.sessions[0]), true);
});

test("live input cannot be dismissed with the generic handled action", async () => {
  const c = setup(); c.api = () => assert.fail("must not submit");
  await c.markThreadHandled(response({response_state: "input", can_handle_response: false}));
});

test("parking defers attention while preserving the response, and returning restores it", async () => {
  const item = response(), c = setup(item), calls = [];
  c.api = async (path, body) => { calls.push(JSON.parse(JSON.stringify(body))); return {...item, ...body, needs_attention: body.attention === "now"}; };
  await c.toggleThreadLater(item);
  assert.equal(grouping.awaitsUser(c.state.sessions[0]), false);
  assert.equal(c.state.sessions[0].unhandled_response, true);
  await c.toggleThreadLater(c.state.sessions[0]);
  assert.equal(grouping.awaitsUser(c.state.sessions[0]), true);
  assert.deepEqual(calls, [{attention: "later"}, {attention: "now"}]);
});

test("handled responses leave attention and remain in their work stage", () => {
  const pending = response({unread: false}), handled = response({thread_id: "handled", response_state: "available",
    can_handle_response: false, needs_attention: false, unhandled_response: false, unread: true});
  const input = [pending, handled];
  assert.equal(threadViews.badges(input, {}).attention, 1);
  assert.deepEqual(input.filter(t => threadViews.matches(t, {show: "completed"})), [pending, handled]);
  assert.deepEqual(grouping.groupThreads(input).phases.find(g => g.key === "finished").threads, [handled]);
});

test("Planning, Validating and Deploying remain separate columns beneath attention", () => {
  const input = ["planning", "validation", "deployment"].map((phase, i) => response({thread_id: phase,
    response_state: "working", needs_attention: false, checkpoint: {phase}}));
  input.push(response());
  const groups = grouping.groupThreads(input);
  assert.deepEqual(groups.phases.filter(g => g.threads.length).map(g => g.label), ["Planning", "Validating", "Deploying"]);
  assert.deepEqual(groups.priority.map(t => t.thread_id), ["one"]);
});

test("updates share the attention queue and read responses remain in their stage", () => {
  const unread = response({thread_id: "update", response_state: "update", needs_attention: true, attention_reason: "update"});
  const read = response({thread_id: "read", response_state: "available", needs_attention: false});
  const groups = grouping.groupThreads([unread, read]);
  assert.deepEqual(groups.priority, [unread]);
  assert.deepEqual(groups.phases.find(g => g.key === "finished").threads, [read]);
  assert.equal(threadViews.badges([unread], {}).attention, 1);
  assert.equal(threadViews.matches(unread, {show: "attention"}), true);
});

test("inbox row menus offer Dismiss from Attention and Mark as read only where they apply", async () => {
  const WorkingSet = require("../plugins/agent-coord/scripts/agent_coord/web/working-set.js");
  const item = response({links: [], status: "idle", response_state: "input", unread_result: true,
    checkpoint: {id: 12, phase: "planning", next_actor: "user", next_action: "Choose"}});
  const c = cardSetup(item);
  c.WorkingSet = WorkingSet;
  vm.runInContext(source.slice(source.indexOf("async function markThreadRead("), source.indexOf("async function toggleThreadLater(")), c);
  const labels = (thread, options) => Array.from(c.threadMenuItems(thread, options), entry => entry.label);
  const readAction = response => c.threadMenuItems({...item, can_handle_response: false}, {inbox: true, response})
    .find(entry => entry.label === "Mark as read");
  assert.equal(readAction("Answer").secondary, true);
  assert.equal(readAction(null).secondary, false);
  assert.equal(labels(item, {inbox: true}).at(-1), "Close thread");
  assert.ok(!labels(item).includes("Close thread"));
  for (const status of ["running", "needs input"]) {
    assert.equal(labels({...item, status}, {inbox: true}).at(-1), "Stop and close");
    assert.equal(labels({...item, status, native_subagent: true}, {inbox: true}).at(-1), "Close thread");
  }
  assert.deepEqual(labels(item, {inbox: true}).slice(0, 2), ["Dismiss from Attention", "Mark as read"]);
  assert.ok(!labels(item).includes("Dismiss from Attention"), "cards keep their own Dismiss button");
  assert.ok(!labels(item).includes("Mark as read"));
  assert.ok(!labels({...item, unread_result: false, unread: false}, {inbox: true}).includes("Mark as read"));
  assert.ok(!labels({...item, can_handle_response: false}, {inbox: true}).includes("Dismiss from Attention"));
  for (const live of [{status: "needs input"}, {open_ask: {id: 3}}])
    assert.ok(!labels({...item, ...live}, {inbox: true}).includes("Dismiss from Attention"), JSON.stringify(live) + " resolves only by answering");
  for (const blocked of [{status: "needs input"}, {open_ask: {id: 3}}, {status: "stalled"},
    {response_state: "failed"}, {attention_reason: "blocked"}, {response_classification: {status: "classified", choice: "blocked"}}])
    assert.ok(!labels({...item, ...blocked}, {inbox: true}).includes("Mark as read"), JSON.stringify(blocked));
  assert.deepEqual(labels({...item, attention: "archived"}, {inbox: true}).filter(l => /Dismiss|Mark as read/.test(l)), []);
  const calls = [];
  c.api = async (path, body) => { calls.push([path, body]); return {...item, can_handle_response: false}; };
  c.state.rollUp = null; c.state.threadActions = {notify() {}};
  const menu = c.threadMenuItems(item, {inbox: true});
  await menu.find(entry => entry.label === "Dismiss from Attention").run();
  assert.equal(calls[0][1].handled, true, "Dismiss uses the thread view's handled receipt");
  assert.equal(calls[0][1].handled_checkpoint_id, 12);
  await menu.find(entry => entry.label === "Mark as read").run();
  assert.equal(JSON.stringify(calls.at(-1)), JSON.stringify(["threads/one", {seen: true, auto_handle: true, seen_checkpoint_id: 12, seen_completion_id: 8}]));
});

test("supervisor assignment is offered on every open app conversation", () => {
  const c = cardSetup(response({links: [], status: "idle", browser_session: true}));
  const labels = thread => Array.from(c.threadMenuItems(thread), entry => entry.label);
  const app = {...response({links: [], status: "idle"}), browser_session: true};
  assert.ok(labels(app).includes("Assign supervisor…"), "a user-started top-level conversation can be placed under another");
  assert.ok(labels({...app, supervisor_thread_id: "lead"}).includes("Change supervisor…"));
  assert.ok(labels({...app, created_by_thread_id: "lead"}).includes("Change supervisor…"));
  assert.ok(labels({...app, browser_session: false, supervised_by_user: true}).includes("Assign supervisor…"));
  assert.deepEqual(labels({...app, browser_session: false}).filter(label => /supervisor/.test(label)), []);
  assert.deepEqual(labels({...app, attention: "archived"}).filter(label => /supervisor/.test(label)), []);
});

test("List interruption status follows the close snapshot and stale navigation prevents activation", () => {
  const item = response({status: "running", browser_session: true});
  const c = cardSetup(item), calls = [];
  c.WorkingSet = require("../plugins/agent-coord/scripts/agent_coord/web/working-set.js");
  c.toggleThreadClosed = thread => calls.push([thread.thread_id, thread.status]);
  c.state.navigationRevision = 1;
  const close = () => c.threadMenuItems(item, {inbox: true}).at(-1);
  const running = close();
  item.status = "needs input";
  const waiting = close();
  item.status = "idle";
  assert.equal(running.interruptStatus, "Working");
  assert.equal(waiting.interruptStatus, "Needs input");
  assert.equal(close().interruptStatus, "");
  item.native_subagent = true;
  for (const status of ["running", "needs input"]) {
    item.status = status;
    assert.equal(close().interruptStatus, "");
    assert.equal(close().label, "Close thread");
  }
  running.run();
  assert.deepEqual(calls, [["one", "running"]]);
  c.state.selected = "another";
  waiting.run();
  c.state.selected = null;
  c.state.navigationRevision++;
  running.run();
  assert.equal(calls.length, 1);
});

test("List directory move guidance is local to the unavailable command and respects provider precedence", () => {
  const item = response({browser_session: true, client: "codex", status: "idle"});
  const c = cardSetup(item);
  c.WorkingSet = require("../plugins/agent-coord/scripts/agent_coord/web/working-set.js");
  const directory = changes => {
    const items = c.threadMenuItems({...item, ...changes}, {inbox: true});
    const project = items.find(entry => entry.label === "Move to project…");
    assert.ok(!project.disabled && !project.title);
    return items.find(entry => entry.label === "Move working directory…");
  };
  assert.equal(directory({}).disabled, false);
  for (const state of [{status: "running"}, {status: "needs input"}, {turn_active: true}]) {
    assert.equal(directory(state).disabled, true);
    assert.equal(directory(state).title, "Wait for this turn to finish.");
    assert.equal(c.threadMoveUnavailable({...item, ...state}), "Wait for this turn to finish before moving the thread.");
    assert.equal(directory({...state, client: "other"}).title, "This provider requires a new conversation in the destination directory.");
    assert.equal(directory({...state, browser_session: false}).title, "Only app conversations can change working directories.");
  }
});

test("List pairs project and return time in reading order without changing card commands", () => {
  const c = cardSetup(response()), calls = [];
  c.WorkingSet = require("../plugins/agent-coord/scripts/agent_coord/web/working-set.js");
  c.openWorkspaceProjectMove = thread => calls.push(["project", thread.thread_id]);
  c.openThreadSnooze = thread => calls.push(["return", thread.thread_id]);
  c.toggleThreadLater = thread => calls.push(["now", thread.thread_id]);
  c.state.navigationRevision = 1;
  for (const later of [false, true]) for (const fork of [false, true]) {
    const item = {thread_id: "target", status: "running", client: fork ? "codex" : "other",
      can_fork: fork, attention: later ? "later" : "now", project_id: later ? "group" : null};
    const list = c.threadMenuItems(item, {inbox: true, response: "Answer"});
    const group = later ? "Change group" : "Add to group";
    const schedule = later ? "Change return time…" : "Move to Later…";
    const prefix = [...(later ? ["Move to Now"] : []), ...(fork ? ["Fork"] : []), group];
    assert.deepEqual(Array.from(list, entry => entry.label), ["Answer", ...prefix, "Move to project…",
      schedule, "Move working directory…", "Pin", "Make quiet", "Stop and close"]);
    assert.deepEqual(Array.from(c.threadMenuItems(item), entry => entry.label), [...prefix,
      "Move to project…", "Move working directory…", "Pin", "Make quiet", schedule]);
    const find = label => list.find(entry => entry.label === label);
    assert.equal(Boolean(find(group).wide), !fork);
    assert.ok(find("Move working directory…").wide);
    for (const label of ["Move to project…", schedule]) {
      assert.equal(find(label).section, "organization");
      assert.ok(!find(label).wide);
      find(label).run();
    }
    if (later) {
      assert.ok(find("Move to Now").wide);
      find("Move to Now").run();
    }
    c.state.navigationRevision++;
    find("Move to project…").run();
    find(schedule).run();
    assert.deepEqual(calls.splice(0), [["project", "target"], ["return", "target"], ...(later ? [["now", "target"]] : [])]);
  }
});
