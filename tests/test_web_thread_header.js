"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const TurnWork = require("../plugins/agent-coord/scripts/agent_coord/web/turn-work.js");
const grouping = require("../plugins/agent-coord/scripts/agent_coord/web/thread-groups.js");
const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");

function setup() {
  const elements = new Map();
  const c = {
    $: id => {
      if (!elements.has(id)) elements.set(id, {
        value: "", focus() { c.focused = id; }, select() { c.selectedText = id; },
        replaceChildren(...children) { this.children = children; },
        append(...children) { this.children.push(...children); },
        setCustomValidity(message) { this.validationMessage = message; },
        reportValidity() { this.reported = true; },
      });
      return elements.get(id);
    },
    state: {selected: "one", titleEdit: null, sessions: [], closing: new Set(),
      detail: {session: {}, work_thread: {thread_id: "one", title: "Original title", browser_session: true, attention: "now", response_state: "reply"}}},
    threadPath: id => "threads/" + id, threadGrouping: grouping,
    node: (tag, text) => ({tag, textContent: text}),
    renderSessionSettings() {}, refreshThread: async () => {}, refreshList: async () => {},
  };
  vm.createContext(c);
  vm.runInContext(source.slice(source.indexOf("function isSessionDraft()"), source.indexOf("function modelValue(")), c);
  vm.runInContext(source.slice(source.indexOf("function renderTitle("), source.indexOf("function renderSessionSettings(")), c);
  vm.runInContext(source.slice(source.indexOf("function renderStatus("), source.indexOf("function itemText(")), c);
  vm.runInContext(source.slice(source.indexOf("function applyEvent("), source.indexOf("let listTimer, detailTimer;")), c);
  return c;
}

test("title editing preserves a draft through metadata refresh and supports cancellation", () => {
  const c = setup();
  c.startTitleEdit();
  assert.equal(c.$("rename-name").value, "Original title");
  assert.equal(c.focused, "rename-name");
  assert.equal(c.selectedText, "rename-name");
  c.$("rename-name").value = "Unsaved draft";
  c.state.detail.work_thread.title = "Updated elsewhere";
  c.renderTitle();
  assert.equal(c.$("rename-name").value, "Unsaved draft");
  c.cancelTitleEdit();
  assert.equal(c.state.titleEdit, null);
  assert.equal(c.$("rename-form").hidden, true);
  assert.equal(c.$("session-name").textContent, "Updated elsewhere");
  assert.equal(c.focused, "session-name");
});

test("saving an inline title persists trimmed text and returns focus to the title", async () => {
  const c = setup();
  c.startTitleEdit();
  c.$("rename-name").value = "  New title  ";
  c.api = async (path, body) => {
    assert.equal(path, "threads/one");
    assert.equal(body.title, "New title");
    c.refreshThread = async () => { c.state.detail.work_thread.title = body.title; };
  };
  await c.saveTitleEdit();
  assert.equal(c.state.titleEdit, null);
  assert.equal(c.$("rename-form").hidden, true);
  assert.equal(c.$("session-name").textContent, "New title");
  assert.equal(c.focused, "session-name");
});

test("blank titles stay editable without making a request", async () => {
  const c = setup();
  c.startTitleEdit();
  c.$("rename-name").value = "   ";
  c.api = async () => assert.fail("Blank titles must not be saved");
  await c.saveTitleEdit();
  assert.equal(c.$("rename-form").hidden, false);
  assert.ok(c.$("rename-name").validationMessage);
  assert.equal(c.$("rename-name").reported, true);
});

test("failed renames retain the draft and allow retrying", async () => {
  const c = setup();
  c.startTitleEdit();
  c.$("rename-name").value = "Keep this draft";
  c.api = async () => { throw new Error("Connection lost"); };
  await assert.rejects(c.saveTitleEdit(), /Connection lost/);
  assert.equal(c.$("rename-name").value, "Keep this draft");
  assert.equal(c.$("rename-name").disabled, false);
  assert.match(c.$("rename-hint").textContent, /Couldn’t save the title.*Connection lost/);
  assert.equal(c.$("rename-form").hidden, false);
});

test("a pending rename cannot be submitted twice or overwrite another thread editor", async () => {
  const c = setup();
  c.startTitleEdit();
  c.$("rename-name").value = "Saved on one";
  let resolve, requests = 0;
  c.api = () => { requests++; return new Promise(done => { resolve = done; }); };
  const saving = c.saveTitleEdit();
  await c.saveTitleEdit();
  assert.equal(requests, 1);
  c.state.selected = "two";
  c.state.detail.work_thread = {thread_id: "two", title: "Second thread"};
  c.state.titleEdit = null;
  c.startTitleEdit();
  c.$("rename-name").value = "Second thread draft";
  c.refreshThread = async () => assert.fail("Must not refresh the newly selected thread");
  resolve();
  await saving;
  assert.equal(c.state.titleEdit.id, "two");
  assert.equal(c.$("rename-name").value, "Second thread draft");
  assert.equal(c.$("rename-form").hidden, false);
  assert.equal(c.focused, "rename-name");
});

test("the header omits Your turn, Working, and work phases while preserving actionable status", () => {
  const c = setup();
  c.renderStatus();
  assert.equal(c.$("status").textContent, "");
  assert.equal(c.$("status").hidden, true);
  assert.equal(grouping.awaitsUser(c.state.detail.work_thread), true);
  for (const phase of ["new", "discussion", "investigation", "planning", "orchestrating", "implementation", "validation", "deployment", "finished"]) {
    Object.assign(c.state.detail.work_thread, {response_state: "available", work_phase: phase, checkpoint: {phase}});
    c.renderStatus();
    assert.equal(c.$("status").textContent, "");
    assert.equal(c.$("status").hidden, true);
  }
  Object.assign(c.state.detail.work_thread, {response_state: "action", attention_reason: "review"});
  c.renderStatus();
  assert.equal(c.$("status").textContent, "Review requested");
  assert.equal(c.$("status").hidden, false);
  Object.assign(c.state.detail.work_thread, {response_state: "interrupted"});
  c.renderStatus();
  assert.equal(c.$("status").textContent, "Stopped");
  assert.equal(c.$("status").hidden, false);
  Object.assign(c.state.detail.work_thread, {response_state: "available"});
  c.state.detail.requests = [{}];
  c.renderStatus();
  assert.equal(c.$("status").textContent, "Needs input");
  assert.equal(c.$("status").hidden, false);
  c.state.detail.requests = [];
  c.state.detail.running = true;
  c.renderStatus();
  assert.equal(c.$("status").textContent, "");
  assert.equal(c.$("status").hidden, true);
});

test("elapsed time uses the current turn start across refreshes, steering and unit boundaries", () => {
  const c = setup(), started = 1800000000;
  Object.assign(c.state.detail, {running: true, activeTurn: "current", thread: {turns: [
    {id: "old", status: "inProgress", startedAt: started - 1000},
    {id: "current", status: "inProgress", startedAt: started},
  ]}});
  for (const [elapsed, expected] of [[0, "0s"], [59, "59s"], [60, "1m 0s"], [134, "2m 14s"], [3661, "1h 1m 1s"]]) {
    c.renderTurnElapsed(started + elapsed);
    assert.equal(c.$("turn-elapsed").hidden, false);
    assert.equal(c.$("turn-elapsed").textContent, "Working · " + expected);
  }
  c.state.detail = JSON.parse(JSON.stringify(c.state.detail));
  c.state.detail.thread.turns[1].items = [{type: "userMessage", content: [{text: "Steer this turn"}]}];
  c.renderTurnElapsed(started + 135);
  assert.equal(c.$("turn-elapsed").textContent, "Working · 2m 15s");
  c.state.detail.requests = [{}];
  c.renderTurnElapsed(started + 136);
  assert.equal(c.$("turn-elapsed").hidden, true); // "Needs input" owns the slot; the wait is not work.
});

function waitingSetup(started) {
  const c = setup();
  Object.assign(c.state.detail, {running: true, activeTurn: "current", requests: [], thread: {turns: [
    {id: "current", status: "inProgress", startedAt: started},
  ]}});
  Object.assign(c.state.detail.work_thread, {turn_id: "current", turn_started_at: started});
  return c;
}
function waitEvent(c, params) {
  c.applyEvent({method: "turn/wait/updated", params: {threadId: "one", turnId: "current", ...params}});
}

test("the active turn names its background command wait and clears it on tool completion", () => {
  const c = waitingSetup(1800000000);
  c.state.detail.thread.turns[0].items = [];
  c.scheduleTimelineRender = () => {};
  c.state.detail.work_thread.turn_health = {turn_id: "old", background_commands: 1};
  c.renderTurnElapsed(1800000005);
  assert.equal(c.$("turn-elapsed").textContent, "Working · 5s");
  for (const [count, label] of [[1, "Waiting for background command"], [0, "Working"]]) {
    c.applyEvent({method: "item/started", params: {threadId: "one", turnId: "current", backgroundCommandCount: count,
      item: {id: "reply", type: "agentMessage", text: "Ready."}}});
    c.renderTurnElapsed(1800000010);
    assert.equal(c.$("turn-elapsed").textContent, label + " · 10s");
  }
});

test("live conversation status reports provider silence, tools and transport recovery", () => {
  const started = 1800000000;
  const c = waitingSetup(started);
  c.TurnWork = TurnWork;
  const work = c.state.detail.work_thread;
  work.turn_health = {turn_id: "current", provider_output_at: started};
  c.renderTurnElapsed(started + 179);
  assert.equal(c.$("turn-elapsed").textContent, "Working · 2m 59s");
  c.renderTurnElapsed(started + 180);
  assert.equal(c.$("turn-elapsed").textContent, "No provider output for 3m");
  c.requestListPaint = () => {};
  c.applyEvent({method: "turn/heartbeat", params: {threadId: "one", turnId: "current"},
    turnActivity: {turn_id: "current", provider_output_at: started + 180, tool_active: true}});
  c.renderTurnElapsed(started + 180);
  assert.equal(c.$("turn-elapsed").textContent, "Running a tool · 3m 0s");
  c.state.transport = {status: () => "offline"};
  c.renderTurnElapsed(started + 181);
  assert.equal(c.$("turn-elapsed").textContent, "Network offline");
  c.state.transport.status = () => "connected";
  c.applyEvent({method: "turn/heartbeat", params: {threadId: "one", turnId: "current"},
    turnActivity: {turn_id: "current", provider_output_at: started + 181, tool_active: false}});
  c.renderTurnElapsed(started + 181);
  assert.equal(c.$("turn-elapsed").textContent, "Working · 3m 1s");
});

test("an overnight request wait is excluded from the Working timer", () => {
  const started = 1800000000, asked = started + 14, answered = asked + 24 * 3600;
  const c = waitingSetup(started);
  c.renderTurnElapsed(started + 14);
  assert.equal(c.$("turn-elapsed").textContent, "Working · 14s");
  assert.equal(c.$("turn-elapsed").title, "Active working time in the current turn, excluding time waiting for your input");
  waitEvent(c, {turnWaitSeconds: 0, turnWaitingSince: asked});
  c.state.detail.requests = [{key: "request", method: "item/tool/requestUserInput"}];
  c.renderTurnElapsed(asked + 3600);
  assert.equal(c.$("turn-elapsed").hidden, true);
  c.state.detail.requests = [];
  // The resolution event can trail the local removal; the open interval freezes, never jumps.
  c.renderTurnElapsed(answered + 1);
  assert.equal(c.$("turn-elapsed").textContent, "Working · 14s");
  waitEvent(c, {turnWaitSeconds: 24 * 3600, turnWaitingSince: null});
  c.renderTurnElapsed(answered + 17);
  assert.equal(c.$("turn-elapsed").textContent, "Working · 31s");
  assert.equal(c.$("turn-elapsed").title,
    "Active working time in the current turn, excluding time waiting for your input (24h 0m 0s excluded)");
});

test("a replayed wait event for another turn does not change the displayed turn", () => {
  const started = 1800000000;
  const c = waitingSetup(started);
  waitEvent(c, {turnWaitSeconds: 600, turnWaitingSince: null});
  c.applyEvent({method: "turn/wait/updated", params: {threadId: "one", turnId: "previous", turnWaitSeconds: 0, turnWaitingSince: null}});
  c.renderTurnElapsed(started + 631);
  assert.equal(c.$("turn-elapsed").textContent, "Working · 31s");
});

test("a reloaded client applies the durable wait supplied with the conversation", () => {
  const started = 1800000000;
  for (const since of [null, new Date((started + 14) * 1000).toISOString()]) {
    const c = waitingSetup(started); // Answered (closed interval) or still recorded open.
    c.state.detail.work_thread.execution = {turn_wait_turn_id: "current", turn_wait_seconds: since ? 0 : 88200, turn_waiting_since: since};
    c.renderTurnElapsed(started + 14 + 88200 + 17);
    assert.equal(c.$("turn-elapsed").textContent, since ? "Working · 14s" : "Working · 31s");
  }
  const c = waitingSetup(started);
  c.state.detail.work_thread.execution = {turn_wait_turn_id: "previous", turn_wait_seconds: 88200, turn_waiting_since: null};
  c.renderTurnElapsed(started + 31);
  assert.equal(c.$("turn-elapsed").textContent, "Working · 31s"); // Another turn's wait never applies.
});

test("the timer does not regress for small clock skew but accepts real corrections", () => {
  const started = 1800000000;
  const c = waitingSetup(started);
  c.renderTurnElapsed(started + 20);
  c.renderTurnElapsed(started + 17);
  assert.equal(c.$("turn-elapsed").textContent, "Working · 20s");
  waitEvent(c, {turnWaitSeconds: 600, turnWaitingSince: null});
  c.renderTurnElapsed(started + 605);
  assert.equal(c.$("turn-elapsed").textContent, "Working · 5s"); // A real correction is shown.
  c.renderTurnElapsed(started + 630);
  c.renderTurnElapsed(started + 627);
  assert.equal(c.$("turn-elapsed").textContent, "Working · 30s");
});

test("runtime clock offset from response Date headers corrects a fast device clock", () => {
  const started = 1800000000;
  const c = waitingSetup(started);
  vm.runInContext(source.slice(source.indexOf("const RUNTIME_CLOCK_RESOLUTION_SECONDS"), source.indexOf("async function openMentionFile(")), c);
  const response = runtime => ({headers: {get: name => name === "Date" ? new Date(runtime * 1000).toUTCString() : null}});
  c.noteRuntimeClock(response(started + 31), started + 31 + 120); // This device runs two minutes fast.
  assert.equal(c.state.runtimeClockOffset, 120);
  c.renderTurnElapsed(started + 31 + 120 - c.state.runtimeClockOffset);
  assert.equal(c.$("turn-elapsed").textContent, "Working · 31s");
  c.noteRuntimeClock(response(started + 40), started + 41.5); // Within header resolution.
  assert.equal(c.state.runtimeClockOffset, 0);
  c.noteRuntimeClock({headers: {get: () => null}}, started + 50);
  assert.equal(c.state.runtimeClockOffset, 0);
  assert.match(source, /function renderTurnElapsed\(now = Date\.now\(\) \/ 1000 - \(state\.runtimeClockOffset \|\| 0\)\)/);
});

test("terminal sessions keep the start-relative copy and hide while needing input", () => {
  const started = 1800000000;
  const c = setup();
  c.state.detail.work_thread = {thread_id: "one", browser_session: false, status: "running", turn_started_at: started};
  c.renderTurnElapsed(started + 5);
  assert.equal(c.$("turn-elapsed").textContent, "Working · 5s");
  assert.equal(c.$("turn-elapsed").title, "Time since the current turn started, including time waiting for input");
  c.state.detail.work_thread.status = "needs input";
  c.renderTurnElapsed(started + 6);
  assert.equal(c.$("turn-elapsed").hidden, true);
});

test("elapsed time clears at completion, failure, stop and navigation, and resets for the next turn", () => {
  const c = setup(), started = 1800000000;
  Object.assign(c.state.detail, {running: true, activeTurn: "current", thread: {turns: [
    {id: "current", status: "inProgress", startedAt: started},
  ]}});
  c.state.sessions = [{thread_id: "one", status: "running"}]; // Inventory can lag behind streamed completion.
  c.renderTurnElapsed(started + 134);
  c.state.detail.running = false;
  c.renderTurnElapsed(started + 135);
  assert.equal(c.$("turn-elapsed").hidden, true);
  assert.equal(c.$("turn-elapsed").textContent, "");
  c.state.detail.running = true;
  for (const status of ["completed", "failed", "interrupted"]) {
    c.state.detail.thread.turns[0].status = status;
    c.renderTurnElapsed(started + 136);
    assert.equal(c.$("turn-elapsed").hidden, true);
  }
  c.state.detail.activeTurn = "next";
  c.renderTurnElapsed(started + 137);
  assert.equal(c.$("turn-elapsed").hidden, true); // Never borrow the previous turn's time.
  c.state.detail.thread.turns.push({id: "next", status: "inProgress", startedAt: started + 137});
  c.renderTurnElapsed(started + 138);
  assert.equal(c.$("turn-elapsed").textContent, "Working · 1s");
  c.state.detail = null;
  c.renderTurnElapsed(started + 139);
  assert.equal(c.$("turn-elapsed").hidden, true);
});

test("elapsed time handles persisted timestamps and hides missing or invalid timing", () => {
  const c = setup(), started = 1800000000;
  Object.assign(c.state.detail, {running: true, activeTurn: "current", thread: {turns: [
    {id: "current", status: "inProgress"},
  ]}});
  for (const value of [started, started * 1000, new Date(started * 1000).toISOString()]) {
    c.state.detail.thread.turns[0].startedAt = value;
    c.renderTurnElapsed(started + 134);
    assert.equal(c.$("turn-elapsed").textContent, "Working · 2m 14s");
  }
  for (const value of [undefined, null, "", "invalid", NaN, Infinity]) {
    c.state.detail.thread.turns[0].startedAt = value;
    c.renderTurnElapsed(started + 134);
    assert.equal(c.$("turn-elapsed").hidden, true);
  }
  delete c.state.detail.thread.turns[0].startedAt;
  Object.assign(c.state.detail.work_thread, {turn_id: "current", turn_started_at: started});
  c.renderTurnElapsed(started + 134);
  assert.equal(c.$("turn-elapsed").textContent, "Working · 2m 14s");
  c.state.detail.work_thread.turn_id = "old";
  c.renderTurnElapsed(started + 134);
  assert.equal(c.$("turn-elapsed").hidden, true);
  c.state.detail.thread.turns[0].startedAt = started + 140;
  c.renderTurnElapsed(started + 134);
  assert.equal(c.$("turn-elapsed").textContent, "Working · 0s");
});

test("fork availability follows backend eligibility and live activity", () => {
  const c = setup();
  Object.assign(c.state.detail.work_thread, {client: "codex", can_fork: true});
  c.renderStatus();
  assert.equal(c.$("fork-thread").hidden, false);
  assert.equal(!!c.$("fork-thread").disabled, false);
  c.state.detail.running = true;
  c.renderStatus();
  assert.equal(c.$("fork-thread").disabled, true);
  c.state.detail.running = false;
  c.state.detail.work_thread.can_fork = false;
  c.renderStatus();
  assert.equal(c.$("fork-thread").disabled, true);
  c.state.detail.work_thread.client = "claude";
  c.state.detail.work_thread.can_fork = true;
  c.renderStatus();
  assert.equal(c.$("fork-thread").hidden, false);
  assert.equal(!!c.$("fork-thread").disabled, false);
  c.state.detail.running = true;
  c.renderStatus();
  assert.equal(c.$("fork-thread").disabled, true);
  c.state.detail.work_thread.client = "kimi";
  c.renderStatus();
  assert.equal(c.$("fork-thread").hidden, true);
});

test("a subagent's header names the conversation it reports to and never offers to stop it", async () => {
  const c = setup();
  Object.assign(c.state.detail.work_thread, {browser_session: false, status: "running", response_state: "working",
    native_subagent: {provider: "codex", name: "Faraday", role: "explorer", state: "working", exited: false, parent_thread_id: "parent"}});
  c.state.sessions = [{thread_id: "parent", title: "Lead conversation"}];
  c.renderTitle();
  assert.equal(c.$("thread-origin").hidden, false);
  assert.equal(c.$("thread-origin").children[0], "Subagent of ");
  assert.equal(c.$("thread-origin").children[1].textContent, "Lead conversation");
  assert.equal(c.$("thread-origin").children[1].href, "#parent");
  assert.equal(c.$("thread-origin").children[2], " · Read only");
  // The parent may be outside the loaded list.
  c.state.sessions = [];
  c.renderTitle();
  assert.equal(c.$("thread-origin").children[1].textContent, "its parent conversation");
});

test("fork origin is a navigable text link and clears on thread changes", async () => {
  const c = setup();
  c.state.detail.work_thread.forked_from = {thread_id: "parent", title: "<Original>"};
  c.renderTitle();
  assert.equal(c.$("thread-origin").hidden, false);
  assert.equal(c.$("thread-origin").children[0], "Forked from ");
  const link = c.$("thread-origin").children[1];
  assert.equal(link.textContent, "<Original>");
  assert.equal(link.href, "#parent");
  c.action = fn => fn();
  c.select = async id => { c.navigated = id; };
  link.onclick({preventDefault() {}});
  assert.equal(c.navigated, "parent");
  c.state.detail.work_thread.forked_from.title = "Renamed source";
  c.renderTitle();
  assert.equal(c.$("thread-origin").children[1].textContent, "Renamed source");
  c.state.detail = null;
  c.renderTitle();
  assert.equal(c.$("thread-origin").hidden, true);
  assert.equal(c.$("thread-origin").children.length, 0);
});

test("fork action prevents duplicate requests and does not steal changed selection", async () => {
  const c = setup();
  Object.assign(c.state.detail.work_thread, {client: "codex", can_fork: true});
  c.action = fn => fn();
  let resolve, requests = 0;
  c.api = (path, body) => {
    assert.equal(path, "threads/one/fork");
    assert.equal(Object.keys(body).length, 0);
    requests++;
    return new Promise(done => { resolve = done; });
  };
  c.select = async id => { c.navigated = id; };
  vm.runInContext(source.slice(source.indexOf('$("fork-thread").onclick'), source.indexOf("async function boot(")), c);
  c.renderStatus();
  const pending = c.$("fork-thread").onclick();
  await c.$("fork-thread").onclick();
  assert.equal(requests, 1);
  c.state.selected = "two";
  resolve({thread_id: "fork"});
  await pending;
  assert.equal(c.navigated, undefined);
  assert.equal(c.state.forking, false);
  c.state.selected = "one";
  c.renderStatus();
  const next = c.$("fork-thread").onclick();
  resolve({thread_id: "fork-two"});
  await next;
  assert.equal(c.navigated, "fork-two");
});

test("card fork uses its source and opens the result unless the user navigates away", async () => {
  for (const initial of [null, "another"]) {
    for (const navigate of [false, true]) {
      const c = setup();
      c.state.selected = initial;
      c.select = async id => { c.navigated = id; };
      let finish;
      c.api = (path, body) => {
        assert.equal(path, "threads/card/fork");
        assert.equal(Object.keys(body).length, 0);
        return new Promise(resolve => { finish = resolve; });
      };
      vm.runInContext(source.slice(source.indexOf("async function forkThread("), source.indexOf("async function boot(")), c);
      const pending = c.forkThread(undefined, "card");
      if (navigate) c.state.selected = "elsewhere";
      finish({thread_id: "fork"});
      await pending;
      assert.equal(c.navigated, navigate ? undefined : "fork");
      assert.equal(c.state.forking, false);
    }
  }
});


test("blur saving leaves focus at the user's chosen destination", async () => {
  const c = setup(); c.startTitleEdit(); c.$("rename-name").value = "Autosaved title";
  c.focused = "composer"; c.api = async () => {};
  await c.saveTitleEdit({focus: false});
  assert.equal(c.focused, "composer"); assert.equal(c.$("session-name").textContent, "Autosaved title");
});

test("a failed title draft survives navigation and can be explicitly discarded", async () => {
  const c = setup(); c.startTitleEdit(); c.$("rename-name").value = "Keep failed draft";
  c.api = async () => {throw Error("Offline");};
  await assert.rejects(c.saveTitleEdit({focus: false}), /Offline/);
  c.state.titleEdit = null; c.startTitleEdit();
  assert.equal(c.$("rename-name").value, "Keep failed draft");
  assert.match(c.$("rename-hint").textContent, /Offline/);
  c.cancelTitleEdit(); c.startTitleEdit(); assert.equal(c.$("rename-name").value, "Original title");
});

test("leaving an unchanged title does not issue a save request", async () => {
  const c = setup(); c.startTitleEdit(); c.api = async () => assert.fail("No change");
  await c.saveTitleEdit({focus: false}); assert.equal(c.state.titleEdit, null);
});


test("a navigation save completing later cannot erase or replace a newer draft for that thread", async () => {
  for (const fails of [false, true]) {
    const c = setup(); c.startTitleEdit(); c.$("rename-name").value = "First save";
    let resolve, reject;
    c.api = () => new Promise((done, fail) => { resolve = done; reject = fail; });
    const saving = c.saveTitleEdit({focus: false});
    c.state.titleEdit = null; // Navigate away, then reopen the same thread before save resolves.
    c.startTitleEdit(); c.$("rename-name").value = "Newer draft";
    const newer = {value: "Newer draft"}; c.state.titleDrafts.set("one", newer);
    if (fails) { reject(new Error("First save failed")); await assert.rejects(saving, /First save failed/); }
    else { resolve(); await saving; }
    assert.equal(c.state.titleDrafts.get("one"), newer);
    assert.equal(c.$("rename-name").value, "Newer draft");
    assert.equal(c.$("rename-form").hidden, false);
  }
});


test("the header menu lists visible thread actions and runs the original controls", () => {
  const buttons = [
    {textContent: "Fork", title: "Copy", hidden: false, disabled: true, click() {}},
    {textContent: "Move to Later", hidden: true, disabled: false, click() {}},
    {textContent: "Close thread", title: "", hidden: false, disabled: false, clicks: 0, click() { this.clicks++; }},
  ];
  buttons.unshift({textContent: "↗", hidden: false, disabled: false, getAttribute: () => "Open thread in new window", click() {}});
  for (const button of buttons) button.getAttribute ||= () => null;
  const c = setup();
  c.document = {querySelectorAll: selector => selector === ".session-actions .thread-menu-action, #desktop-new-window" ? buttons : []};
  c.renderStatus();
  vm.runInContext(source.slice(source.indexOf("function headerMenuItems("), source.indexOf('$("thread-actions").onclick')), c);
  const items = c.headerMenuItems(c.state.headerTarget);
  assert.equal(JSON.stringify(items.map(item => [item.label, item.disabled])), JSON.stringify([["Open thread in new window", false], ["Fork", true], ["Close thread", false]]));
  assert.equal(items[1].title, "Copy");
  items[2].run();
  assert.equal(buttons[3].clicks, 1);
  c.state.selected = "two";
  c.state.detail.work_thread.thread_id = "two";
  c.state.navigationRevision = 1;
  c.renderStatus();
  items[2].run();
  assert.equal(buttons[3].clicks, 1);
});

test("provider retry and sleep gaps are never labelled continuous working time", () => {
  const c = setup(), started = 1800000000;
  c.state.detail.running = true; c.state.detail.activeTurn = "retry";
  c.state.detail.thread = {turns: [{id: "retry", status: "inProgress", startedAt: started,
    retryObserved: true, retryDiagnostic: {turnId: "retry", willRetry: true}}]};
  c.renderTurnElapsed(started + 208039);
  assert.equal(c.$("turn-elapsed").textContent, "Provider reconnecting…");
  assert.ok(!c.$("turn-elapsed").textContent.includes("208039"));
  c.state.detail.thread.turns[0].retryDiagnostic = null;
  c.renderTurnElapsed(started + 208040);
  assert.match(c.$("turn-elapsed").textContent, /^Elapsed/);
  assert.match(c.$("turn-elapsed").title, /may include computer sleep/);
});

test("header menu status follows the current controls even when the thread refreshes during a gesture", () => {
  const c = setup();
  const buttons = ["park", "snooze-thread-button", "close-when-done", "close-thread"].map(id => {
    const button = c.$(id);
    button.id = id;
    button.getAttribute = key => key === "aria-pressed" ? button.pressed : null;
    return button;
  });
  c.document = {querySelectorAll: () => buttons};
  let result;
  c.state.threadActions = {showMenu(trigger, title, items, event, options) {
    result = {title, status: options.headerStatus, ...Object.fromEntries(items.map(item => [item.sourceAction, item]))};
  }};
  vm.runInContext(source.slice(source.indexOf("function snoozeLabel("), source.indexOf("function openThreadSnooze(")), c);
  vm.runInContext(source.slice(source.indexOf("function headerMenuItems("), source.indexOf('document.addEventListener("pointerdown", guardHeaderGesture')), c);
  const work = c.state.detail.work_thread;
  const open = changes => {
    Object.assign(work, changes);
    c.renderStatus();
    c.$("thread-actions").onclick({});
    return result;
  };
  c.renderStatus();
  c.state.headerPointerActivation = c.state.headerTarget;
  const deadline = Math.floor(Date.now() / 1000) + 86400;
  const later = open({title: "Updated", attention: "later", snoozed: true, snoozed_until: deadline});
  assert.equal(later.title, "Updated");
  assert.equal(later.status, "Later");
  assert.equal(later["snooze-thread-button"].note, c.snoozeLabel(work));
  for (const invalid of [undefined, null, 100, Infinity, Number.MAX_VALUE]) {
    assert.equal(open({snoozed_until: invalid})["snooze-thread-button"].note, "");
  }
  assert.equal(open({snoozed_until: deadline, snooze_due: true})["snooze-thread-button"].note, "");
  const parked = open({snoozed: false, snooze_due: false});
  assert.equal(parked.park.note, "No return time");
  assert.equal(parked["snooze-thread-button"].label, "Set return time…");
  const waiting = open({attention: "now", status: "needs input"});
  assert.equal(waiting.status, "Needs input");
  assert.equal(waiting["close-thread"].note, "Ends the waiting turn");
  assert.equal(open({native_subagent: true}).status, "");
  c.state.detail.running = true;
  const active = open({native_subagent: false, status: "running"});
  assert.equal(active.status, "Working");
  assert.equal(active["close-thread"].note, "Interrupts the current turn");
  assert.equal(active["close-when-done"].note, "On success only");
  c.state.detail.close_when_done = {success_only: true, status: "queued"};
  c.$("close-when-done").pressed = "true";
  assert.equal(open({})["close-when-done"].note, "Cancel close on success");
  c.state.navigationRevision = 2;
  result = null;
  assert.equal(open({}), null);
});
