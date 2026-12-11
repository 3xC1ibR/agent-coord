"use strict";
const assert = require("node:assert/strict");
const test = require("node:test");
const createErrorAlertReporter = require("../plugins/agent-coord/scripts/agent_coord/web/error-alerts.js");

function fixture(options = {}) {
  const sent = []; let clock = 0;
  const reporter = createErrorAlertReporter({
    send: alert => { sent.push(alert); return options.send?.(alert); },
    context: () => ({threadId: "thread-1", page: "/"}), now: () => clock, ...options.reporter});
  return {sent, reporter, advance: milliseconds => { clock += milliseconds; }};
}

test("a banner the server did not record is reported with its request and conversation", () => {
  const h = fixture();
  const error = Object.assign(new Error("no rollout found for thread id 019f"), {status: 400, path: "sessions/019f/messages"});
  assert.equal(h.reporter.toast(error), true);
  assert.equal(h.sent.length, 1);
  const [alert] = h.sent;
  assert.equal(alert.source, "client_toast");
  assert.equal(alert.message, "no rollout found for thread id 019f");
  assert.equal(alert.route, "/api/browser/sessions/019f/messages");
  assert.equal(alert.http_status, 400);
  assert.equal(alert.thread_id, "thread-1");
  assert.equal(alert.details.page, "/");
});

test("a response the server recorded and an access refusal are not reported again", () => {
  const h = fixture();
  assert.equal(h.reporter.toast(Object.assign(new Error("Recorded"), {status: 400, alertRecorded: true})), false);
  assert.equal(h.reporter.toast(Object.assign(new Error("Reload Ribbon Field before making changes."), {status: 403})), false);
  assert.equal(h.reporter.toast(Object.assign(new Error("Pair this device."), {status: 401})), false);
  assert.equal(h.sent.length, 0);
});

test("a repeating alert is reported once per interval, whatever identifiers it names", () => {
  const h = fixture();
  assert.equal(h.reporter.toast(new Error("Turn 12 failed for 0199aa11-2222-3333-4444-555566667777")), true);
  assert.equal(h.reporter.toast(new Error("Turn 13 failed for 0199bb11-2222-3333-4444-555566667777")), false);
  assert.equal(h.reporter.toast(new Error("A different failure")), true);
  h.advance(60000);
  assert.equal(h.reporter.toast(new Error("Turn 14 failed for 0199cc11-2222-3333-4444-555566667777")), true);
  assert.equal(h.sent.length, 3);
});

test("the remembered alerts are bounded", () => {
  const h = fixture({reporter: {limit: 2}});
  for (const name of ["Alpha", "Beta", "Gamma"]) assert.equal(h.reporter.toast(new Error(name + " failed")), true);
  // The oldest entry was displaced, so it is reported again; the newest is still remembered.
  assert.equal(h.reporter.toast(new Error("Alpha failed")), true);
  assert.equal(h.reporter.toast(new Error("Gamma failed")), false);
});

test("an uncaught exception is reported with its origin and browser noise is ignored", () => {
  const h = fixture();
  const error = new TypeError("Cannot read properties of undefined (reading 'turns')");
  assert.equal(h.reporter.exception({message: "Uncaught TypeError: " + error.message, error,
    filename: "http://127.0.0.1:4000/dist/app.js?v=abc", lineno: 12, colno: 7}), true);
  assert.equal(h.sent[0].source, "client_exception");
  assert.equal(h.sent[0].error_class, "TypeError");
  assert.deepEqual([h.sent[0].details.file, h.sent[0].details.line, h.sent[0].details.column], ["app.js", 12, 7]);
  assert.equal(h.reporter.exception({message: "Script error."}), false);
  assert.equal(h.reporter.exception({message: "ResizeObserver loop completed with undelivered notifications."}), false);
  assert.equal(h.reporter.exception({target: {}}), false);
  assert.equal(h.sent.length, 1);
});

test("an unhandled rejection is reported unless it is a cancellation or already recorded", () => {
  const h = fixture();
  assert.equal(h.reporter.rejection({reason: Object.assign(new Error("Stopped"), {name: "AbortError"})}), false);
  assert.equal(h.reporter.rejection({reason: Object.assign(new Error("Recorded"), {alertRecorded: true})}), false);
  assert.equal(h.reporter.rejection({reason: null}), false);
  assert.equal(h.reporter.rejection({reason: new RangeError("Invalid array length")}), true);
  assert.equal(h.reporter.rejection({reason: "plain text reason"}), true);
  assert.deepEqual(h.sent.map(alert => [alert.source, alert.error_class]),
    [["client_exception", "RangeError"], ["client_exception", "UnhandledRejection"]]);
});

test("a failed report is silent", async () => {
  const rejected = fixture({send: () => Promise.reject(new Error("offline"))});
  assert.equal(rejected.reporter.toast(new Error("First failure")), true);
  const thrown = fixture({send: () => { throw new Error("no transport"); }});
  assert.equal(thrown.reporter.toast(new Error("Second failure")), false);
  const absent = fixture({send: () => undefined});
  assert.equal(absent.reporter.toast(new Error("Third failure")), true);
  await new Promise(resolve => setImmediate(resolve));
});
