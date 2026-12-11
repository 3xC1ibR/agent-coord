"use strict";
// Header thread actions change only the conversation the header shows.
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const grouping = require("../plugins/agent-coord/scripts/agent_coord/web/thread-groups.js");
const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");

const HEADER_ACTIONS = ["quiet-thread", "park", "snooze-thread-button", "resume-snooze", "handle-response",
  "assign-workspace-project", "close-thread", "fork-thread"];

function conversation(id) {
  return {session: {client: "codex"}, work_thread: {thread_id: id, browser_session: true, attention: "now", client: "codex",
    can_fork: true, can_handle_response: true}};
}

function setup() {
  const elements = new Map(), calls = [];
  const c = {listRequest: 0, calls, $: id => { if (!elements.has(id)) elements.set(id, {setAttribute() {}}); return elements.get(id); },
    state: {selected: "one", detail: conversation("one"), sessions: [{thread_id: "one"}, {thread_id: "two"}],
      closing: new Set(), updatingThreads: new Set(), detailRefreshing: false},
    threadGrouping: grouping, renderSessionSettings() {}, renderList() {}, threadPath: id => "threads/" + id,
    action: fn => fn()};
  for (const name of ["toggleThreadQuiet", "toggleThreadLater", "openThreadSnooze", "resumeThreadSnooze", "markThreadHandled",
    "openWorkspaceProjectMove", "openThreadMove", "organizeThread", "toggleThreadClosed"])
    c[name] = thread => { calls.push([name, thread?.thread_id]); };
  c.forkThread = () => { calls.push(["forkThread", c.state.selected]); };
  c.toggleCloseWhenDone = () => { calls.push(["toggleCloseWhenDone", c.state.selected]); };
  vm.createContext(c);
  vm.runInContext(source.slice(source.indexOf("function isSessionDraft()"), source.indexOf("function modelValue(")), c);
  vm.runInContext(source.slice(source.indexOf("function renderStatus("), source.indexOf("function itemText(")), c);
  for (const [start, end] of [
    ['$("assign-workspace-project").onclick', '$("workspace-project-form").onsubmit'],
    ['$("move-thread").onclick', '$("move-thread-form").onsubmit'],
    ['$("organize-thread").onclick', "// Roles: the user names positions"],
    ['$("close-when-done").onclick', "async function toggleThreadClosed("],
    ['$("close-thread").onclick', '$("snooze-duration").onchange'],
    ['$("handle-response").onclick', "\n"],
    ['$("fork-thread").onclick', "async function forkThread("],
  ]) {
    const from = source.indexOf(start);
    vm.runInContext(source.slice(from, source.indexOf(end, from + start.length)), c);
  }
  return c;
}

function clickAll(c) {
  for (const id of [...HEADER_ACTIONS, "organize-thread", "move-thread", "close-when-done"]) c.$(id).onclick();
  return c.calls.splice(0);
}

test("actions reach the shown conversation and do nothing while detail belongs to the previous one", () => {
  const c = setup();
  c.renderStatus();
  for (const id of [...HEADER_ACTIONS, "organize-thread", "move-thread"]) assert.equal(c.$(id).disabled, false, id);
  const reached = clickAll(c);
  assert.equal(reached.length, 11);
  assert.ok(reached.every(([, id]) => id === "one"), JSON.stringify(reached));

  // Navigation selected "two" while the header still holds "one".
  c.state.selected = "two";
  c.renderStatus();
  for (const id of [...HEADER_ACTIONS, "organize-thread", "move-thread"]) assert.equal(c.$(id).disabled, true, id);
  assert.deepEqual(clickAll(c), []);
});

test("a new-session draft allows only its group and working-directory choices", () => {
  const c = setup();
  c.state.newSessionDraft = {draftId: "new-session:1", session: {client: "codex"},
    work_thread: {thread_id: "new-session", browser_session: true, attention: "now", client: "codex", links: []}};
  c.state.selected = "new-session";
  c.state.detail = c.state.newSessionDraft;
  c.renderStatus();
  for (const id of HEADER_ACTIONS) assert.equal(c.$(id).disabled, true, id);
  assert.equal(c.$("organize-thread").disabled, false);
  assert.equal(c.$("move-thread").disabled, false);
  assert.deepEqual(clickAll(c), [["organizeThread", "new-session"], ["openThreadMove", "new-session"]]);
});

test("a retained draft does not disable an ordinary conversation's actions", () => {
  const c = setup();
  c.state.newSessionDraft = {draftId: "new-session:1", session: {}, work_thread: {thread_id: "new-session"}};
  c.renderStatus();
  for (const id of [...HEADER_ACTIONS, "organize-thread"]) assert.equal(c.$(id).disabled, false, id);
});

test("a menu target cannot act after navigation even if the same conversation returns", () => {
  const c = setup();
  c.renderStatus();
  const target = c.state.headerTarget;
  c.state.detail = conversation("two");
  c.state.selected = "two";
  c.state.navigationRevision = 1;
  c.renderStatus();
  c.state.headerActivation = target;
  assert.deepEqual(clickAll(c), []);
  c.state.selected = "one";
  c.state.detail = conversation("one");
  c.state.navigationRevision = 2;
  c.renderStatus();
  assert.deepEqual(clickAll(c), []);
});

test("a header pointer gesture that spans navigation cannot activate the new selection", () => {
  const c = setup();
  c.renderStatus();
  const button = c.$("quiet-thread");
  button.matches = () => true;
  const event = {target: {closest: () => button}, detail: 1,
    preventDefault() { this.prevented = true; }, stopImmediatePropagation() { this.stopped = true; }};
  c.guardHeaderGesture({...event, type: "pointerdown"});
  c.state.selected = "two";
  c.state.detail = conversation("two");
  c.state.navigationRevision = 1;
  c.renderStatus();
  c.guardHeaderGesture({...event, type: "click", stopImmediatePropagation: () => { event.stopped = true; }});
  assert.equal(event.stopped, true);
});
