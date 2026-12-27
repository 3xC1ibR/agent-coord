"use strict";
const assert = require("node:assert/strict");
const {test} = require("node:test");
const TurnNotifications = require("../plugins/agent-coord/scripts/agent_coord/web/notifications.js");

function fixture(shared = {}, controls = true) {
  shared.values ||= new Map(); shared.claims ||= new Set(); shared.approvalClaims ||= new Set(); shared.snoozeClaims ||= new Set(); shared.shown ||= [];
  const listeners = new Map(), opened = [], errors = [];
  let selected = null, focused = false, permissionRequests = 0;
  const button = {textContent: "", disabled: false, title: "", setAttribute(name, value) { this[name] = value; }};
  class Notification {
    static permission = "default";
    static async requestPermission() { permissionRequests++; return this.permission = "granted"; }
    constructor(title, options) { this.title = title; this.options = options; shared.shown.push(this); }
    close() { this.closed = true; }
  }
  const env = {
    Notification, isSecureContext: true,
    crypto: {randomUUID: () => Math.random().toString(36)},
    localStorage: {getItem: key => shared.values.get(key) ?? null, setItem: (key, value) => shared.values.set(key, value), removeItem: key => shared.values.delete(key)},
    document: {visibilityState: "visible", hasFocus: () => focused, addEventListener: (name, fn) => listeners.set(name, fn), removeEventListener() {}},
    addEventListener: (name, fn) => listeners.set(name, fn), removeEventListener() {},
    setInterval: () => 1, clearInterval() {}, focus: () => { focused = true; },
  };
  const client = new TurnNotifications({
    button: controls ? button : null,
    claim: async id => { if (shared.claims.has(id)) return false; shared.claims.add(id); return true; },
    claimApproval: async key => { if (shared.approvalClaims.has(key)) return false; shared.approvalClaims.add(key); return true; },
    claimSnooze: async id => { if (shared.snoozeClaims.has(id)) return false; shared.snoozeClaims.add(id); return true; },
    selected: () => selected, openThread: id => opened.push(id), onError: error => errors.push(error),
  }, env);
  return {client, env, button, opened, errors, shared, listeners,
    permissionRequests: () => permissionRequests,
    focus: id => { selected = id; focused = true; client.syncFocus(); },
    blur: () => { focused = false; client.syncFocus(); },
  };
}
const completion = (id = 1, values = {}) => ({id, thread_id: "thread-one", title: "Check the build", project_name: "agent-coord", status: "completed", ...values});
const approval = (key = "request-one", values = {}) => ({request_key: key, thread_id: "thread-one", title: "Check the build", project_name: "agent-coord", status: "approval", ...values});
const snooze = (id = 1, values = {}) => ({id, thread_id: "thread-one", title: "Check the build", project_name: "agent-coord", status: "snooze", ...values});

test("another window's storage event never publishes focus back to that window", () => {
  const first = fixture(), second = fixture(first.shared);
  first.focus("first");
  second.focus("second");
  const published = first.shared.values.get(second.client.focusKey);
  for (const key of [second.client.focusKey, "unrelated", second.client.preferenceKey, null]) {
    first.listeners.get("storage")({key});
    assert.equal(first.shared.values.get(second.client.focusKey), published);
  }
  first.env.Notification.permission = "granted";
  first.shared.values.set(first.client.preferenceKey, "true");
  first.listeners.get("storage")({key: first.client.preferenceKey});
  assert.equal(first.button["aria-pressed"], "true");
});

test("a live question alerts once and opens the child with the actual question", async () => {
  const f = fixture();
  await f.button.onclick();
  const question = approval("question-one", {status: "question", thread_id: "child"});
  await f.client.receive([question, question]);
  assert.equal(f.shared.shown.length, 1);
  assert.equal(f.shared.shown[0].title, "agent-coord · Answer needed");
  const intents = [];
  f.env.agentCoordActivity = {markIntent: surface => intents.push([surface, f.opened.length])};
  await f.shared.shown[0].onclick();
  assert.deepEqual(f.opened, ["child"]);
  assert.deepEqual(intents, [["notification", 0]]);
  f.client.destroy();
});

test("notification delivery works without a sidebar button and honors the Settings preference", async () => {
  const shared = {}, settings = fixture(shared), workspace = fixture(shared, false);
  await settings.button.onclick();
  workspace.env.Notification.permission = "granted";
  await workspace.client.receive([completion()]);
  assert.equal(shared.shown.length, 1);
  await shared.shown[0].onclick();
  assert.deepEqual(workspace.opened, ["thread-one"]);
  await settings.button.onclick();
  await workspace.client.receive([completion(2)]);
  assert.equal(shared.shown.length, 1);
  settings.client.destroy(); workspace.client.destroy();
});

test("snooze expiry alerts once across tabs with thread context and opens its conversation", async () => {
  const shared = {}, first = fixture(shared), second = fixture(shared);
  await first.button.onclick();
  second.env.Notification.permission = "granted";
  await Promise.all([first.client.receive([snooze()]), second.client.receive([snooze()])]);
  await first.client.receive([snooze()]);
  assert.equal(shared.shown.length, 1);
  const notice = shared.shown[0];
  assert.equal(notice.title, "agent-coord · Reminder");
  assert.equal(notice.options.body, "Check the build");
  assert.equal(notice.options.tag, "agent-coord-snooze-1");
  await notice.onclick();
  assert.deepEqual(first.opened, ["thread-one"]);
  assert.equal(notice.closed, true);
  await first.client.receive([completion(1), snooze(2)]);
  assert.equal(shared.shown.length, 3, "snooze and turn receipts have independent identities");
  first.client.destroy(); second.client.destroy();
});

test("snooze expiry respects opt-in, focused-thread suppression and cancelled claims", async () => {
  const f = fixture();
  await f.client.receive([snooze()]);
  assert.equal(f.shared.snoozeClaims.size, 0);
  await f.button.onclick();
  f.focus("thread-one");
  await f.client.receive([snooze()]);
  f.blur();
  await f.client.receive([snooze()]);
  assert.equal(f.shared.shown.length, 0);
  await f.client.receive([snooze(2, {project_name: null, repository_name: "repo"})]);
  assert.equal(f.shared.shown[0].title, "repo · Reminder");
  f.client.claimSnooze = async () => false;
  await f.client.receive([snooze(3)]);
  assert.equal(f.shared.shown.length, 1);
  f.client.destroy();
});

test("approval requests notify once across tabs and clicking opens their conversation", async () => {
  const shared = {}, first = fixture(shared), second = fixture(shared);
  await first.button.onclick();
  second.env.Notification.permission = "granted";
  await Promise.all([first.client.receive([approval()]), second.client.receive([approval()])]);
  await first.client.receive([approval()]);
  assert.equal(shared.shown.length, 1);
  const notice = shared.shown[0];
  assert.equal(notice.title, "agent-coord · Codex is requesting approval");
  assert.equal(notice.options.body, "Check the build");
  assert.equal(notice.options.tag, "agent-coord-approval-request-one");
  await notice.onclick();
  assert.deepEqual(first.opened, ["thread-one"]);
  assert.equal(notice.closed, true);
  await first.client.receive([approval("request-two"), completion()]);
  assert.equal(shared.shown.length, 3, "new approvals and turn completion get independent alerts");
  first.client.destroy(); second.client.destroy();
});

test("approval notifications respect opt-in and focused conversations", async () => {
  const f = fixture();
  await f.client.receive([approval()]);
  assert.equal(f.shared.approvalClaims.size, 0);
  await f.button.onclick();
  f.focus("thread-one");
  await f.client.receive([approval()]);
  f.blur();
  await f.client.receive([approval()]);
  assert.equal(f.shared.shown.length, 0, "a focused approval stays consumed");
  await f.client.receive([approval("new-request")]);
  assert.equal(f.shared.shown.length, 1);
  f.client.destroy();
});

test("resolved approval requests remain quiet when their claim fails", async () => {
  const f = fixture();
  await f.button.onclick();
  f.client.claimApproval = async () => false;
  await f.client.receive([approval()]);
  assert.equal(f.shared.shown.length, 0);
  f.client.destroy();
});

test("permission is requested only by the enable action, and can be turned off", async () => {
  const f = fixture();
  assert.equal(f.permissionRequests(), 0);
  await f.client.receive([completion()]);
  assert.equal(f.shared.shown.length, 0);
  await f.button.onclick();
  assert.equal(f.permissionRequests(), 1);
  assert.equal(f.button.textContent, "Notifications on");
  await f.client.receive([completion()]);
  assert.equal(f.shared.shown.length, 1);
  await f.button.onclick();
  assert.equal(f.button.textContent, "Enable notifications");
  await f.client.receive([completion(2)]);
  assert.equal(f.shared.shown.length, 1);
  f.client.destroy();
});

test("a background tab notifies and clicking opens the matching thread", async () => {
  const f = fixture();
  await f.button.onclick();
  f.env.document.visibilityState = "hidden";
  await f.client.receive([completion()]);
  const notice = f.shared.shown[0];
  assert.equal(notice.title, "agent-coord · Turn finished");
  assert.equal(notice.options.body, "Check the build");
  await notice.onclick();
  assert.deepEqual(f.opened, ["thread-one"]);
  assert.equal(notice.closed, true);
  f.client.destroy();
});

test("multiple tabs and repeated event delivery claim only one desktop alert", async () => {
  const shared = {}, first = fixture(shared), second = fixture(shared);
  await first.button.onclick();
  second.env.Notification.permission = "granted";
  await Promise.all([first.client.receive([completion()]), second.client.receive([completion()])]);
  await first.client.receive([completion()]);
  assert.equal(shared.shown.length, 1);
  first.client.destroy(); second.client.destroy();
});

test("viewing the conversation in another focused tab suppresses all alerts", async () => {
  const shared = {}, first = fixture(shared), second = fixture(shared);
  await first.button.onclick();
  second.env.Notification.permission = "granted";
  second.focus("thread-one");
  await first.client.receive([completion()]);
  await second.client.receive([completion()]);
  assert.equal(shared.shown.length, 0);
  second.blur();
  await first.client.receive([completion()]);
  assert.equal(shared.shown.length, 0, "a suppressed completion stays consumed");
  await first.client.receive([completion(2)]);
  assert.equal(shared.shown.length, 1);
  first.client.destroy(); second.client.destroy();
});

test("visible overview and other conversations still receive notifications", async () => {
  const f = fixture();
  await f.button.onclick();
  f.focus(null);
  await f.client.receive([completion()]);
  f.focus("different-thread");
  await f.client.receive([completion(2)]);
  assert.equal(f.shared.shown.length, 2);
  f.client.destroy();
});

test("failed turns are labeled accurately and interrupted turns stay quiet", async () => {
  const f = fixture();
  await f.button.onclick();
  await f.client.receive([completion(1, {status: "failed"}), completion(2, {status: "interrupted"})]);
  assert.equal(f.shared.shown.length, 1);
  assert.equal(f.shared.shown[0].title, "agent-coord · Turn failed");
  f.client.destroy();
});

test("threads without a named project use their repository or the app name", async () => {
  const f = fixture();
  await f.button.onclick();
  await f.client.receive([completion(1, {project_name: null, repository_name: "repository"}), completion(2, {project_name: null})]);
  assert.equal(f.shared.shown[0].title, "repository · Turn finished");
  assert.equal(f.shared.shown[1].title, "Ribbon Field · Turn finished");
  f.client.destroy();
});

test("blocked or unsupported notifications never request permission on load", async () => {
  const f = fixture();
  f.env.Notification.permission = "denied";
  f.client.render();
  assert.equal(f.button.disabled, true);
  assert.equal(f.button.textContent, "Notifications blocked");
  assert.equal(f.permissionRequests(), 0);
  f.env.Notification = undefined;
  f.client.render();
  assert.equal(f.button.textContent, "Notifications unavailable");
  await f.client.receive([completion()]);
  assert.equal(f.shared.shown.length, 0);
  f.client.destroy();
});

test("declining the permission prompt leaves notifications off", async () => {
  const f = fixture();
  f.env.Notification.requestPermission = async () => f.env.Notification.permission = "denied";
  await f.button.onclick();
  assert.equal(f.button.textContent, "Notifications blocked");
  assert.equal(f.button["aria-pressed"], "false");
  await f.client.receive([completion()]);
  assert.equal(f.shared.shown.length, 0);
  f.client.destroy();
});

test("opening the thread while its claim is in flight suppresses the alert", async () => {
  const f = fixture();
  await f.button.onclick();
  let resolve;
  f.client.claim = () => new Promise(done => { resolve = done; });
  const delivery = f.client.receive([completion()]);
  await Promise.resolve();
  f.focus("thread-one");
  resolve(true);
  await delivery;
  assert.equal(f.shared.shown.length, 0);
  f.client.destroy();
});

test("turning notifications off in another tab is respected immediately", async () => {
  const shared = {}, first = fixture(shared), second = fixture(shared);
  await first.button.onclick();
  second.env.Notification.permission = "granted";
  await second.button.onclick();
  await first.client.receive([completion()]);
  assert.equal(shared.shown.length, 0);
  first.client.destroy(); second.client.destroy();
});

test("restricted storage still permits notifications for the current page", async () => {
  const f = fixture();
  f.env.localStorage.getItem = f.env.localStorage.setItem = () => { throw new Error("Storage unavailable"); };
  await f.button.onclick();
  await f.client.receive([completion()]);
  assert.equal(f.shared.shown.length, 1);
  assert.deepEqual(f.errors, []);
  f.client.destroy();
});

test("notification delivery failures do not break subsequent completion handling", async () => {
  const f = fixture();
  await f.button.onclick();
  f.client.claim = async () => { throw new Error("Connection lost"); };
  await f.client.receive([completion()]);
  assert.equal(f.errors.length, 1);
  f.client.claim = async () => true;
  await f.client.receive([completion(2)]);
  assert.equal(f.shared.shown.length, 1);
  f.client.destroy();
});

test("stall escalation has its own receipt and opens the affected conversation", async () => {
  const f = fixture();
  await f.button.onclick();
  const event = approval("stall:12", {status: "stalled", classification: "stalled", body: "Review the agent without confirmed progress"});
  await f.client.receive([event, event]);
  assert.equal(f.shared.shown.length, 1);
  assert.equal(f.shared.shown[0].title, "agent-coord · Agent needs progress review");
  assert.match(f.shared.shown[0].options.body, /Review/);
  await f.shared.shown[0].onclick();
  assert.deepEqual(f.opened, ["thread-one"]);
  await f.client.receive([{...event, request_key: "stall:13", classification: "waiting_for_approval"}]);
  assert.equal(f.shared.shown.length, 2);
  assert.equal(f.shared.shown[1].title, "agent-coord · Approval still waiting");
  f.client.destroy();
});

test("all incident descriptions and queued ages pass through with shared Settings opt-in", async () => {
  const shared = {}, settings = fixture(shared), workspace = fixture(shared, false);
  workspace.env.Notification.permission = "granted";
  const cases = [
    ["stalled", "Agent needs progress review", "No confirmed progress."],
    ["unverified_tool", "Tool status unverified", "Tool execution could not be verified."],
    ["long_running_tool", "Tool still running", "A tool is confirmed running."],
    ["waiting_for_approval", "Approval still waiting", "An approval remains unanswered."],
  ];
  const events = cases.map(([classification, label, explanation], i) => approval(`stall:${100 + i}`, {
    status: "stalled", classification, label,
    body: `${explanation} Review the affected agent. 2 queued actionable requests; oldest 10 min.`,
  }));
  await workspace.client.receive(events);
  assert.equal(shared.approvalClaims.size, 0, "Settings off leaves incident receipts available");
  await settings.button.onclick();
  assert.match(settings.button.title, /progress reviews/);
  await workspace.client.receive(events);
  assert.equal(shared.shown.length, 4);
  shared.shown.forEach((notice, i) => {
    assert.equal(notice.title, `agent-coord · ${cases[i][1]}`);
    assert.equal(notice.options.body, `Check the build. ${events[i].body}`);
  });
  await settings.button.onclick();
  const next = {...events[2], request_key: "stall:104"};
  await workspace.client.receive([next]);
  assert.equal(shared.shown.length, 4);
  assert.equal(shared.approvalClaims.has(next.request_key), false);
  await settings.button.onclick();
  await workspace.client.receive([next, next]);
  assert.equal(shared.shown.length, 5);
  await shared.shown[4].onclick();
  assert.deepEqual(workspace.opened, ["thread-one"]);
  settings.client.destroy(); workspace.client.destroy();
});

test("role and pinned notification titles respect the presentation preference", async () => {
  const f = fixture();
  await f.button.onclick();
  const role = {kind: "role", name: "Release coordinator"};
  const pinned = {kind: "pinned"};
  await f.client.receive([completion(71, {notification_source: role}), completion(72, {notification_source: pinned})]);
  f.client.distinguish = () => false;
  await f.client.receive([completion(73, {notification_source: role})]);
  assert.deepEqual(f.shared.shown.map(notice => notice.title),
    ["Role · Release coordinator · Turn finished", "Pinned · Turn finished", "agent-coord · Turn finished"]);
  assert.equal(TurnNotifications.sourceLabel({notification_source: role}, false), "");
  assert.equal(TurnNotifications.sourceLabel({pinned: true, role: {name: "Release coordinator"}}), "Role · Release coordinator");
  assert.equal(TurnNotifications.sourceLabel({pinned: true, supervisor_thread_id: "parent"}), "");
  assert.equal(TurnNotifications.sourceLabel({pinned: true}), "Pinned");
  f.client.destroy();
});

test("a tab entering a device pause stops claiming or displaying desktop notifications", async () => {
  const {client, env, shared} = fixture();
  await client.toggle();
  env.document.documentElement = {dataset: {devicePaused: "true"}};
  await client.receive([completion()]);
  assert.equal(shared.claims.size, 0);
  assert.equal(shared.shown.length, 0);
});
