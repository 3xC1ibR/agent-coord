"use strict";
// A page that stays open across a backend restart holds a change token the new
// backend refuses. The refusal precedes any work, so the page reads the current
// token from its own origin and repeats the refused change exactly once.
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");
const REFUSAL = "Reload Ribbon Field before making changes.";

// A backend that accepts changes only with `current`, and serves `served` as the configuration.
function backend({current = "current", served = {status: 200, body: {token: current}}, refusal = REFUSAL} = {}) {
  const calls = [];
  const reply = (status, body) => ({status, ok: status < 300, headers: {get: () => null}, json: async () => body});
  const state = {config: {token: "stale", interactionContinuity: true, visitTransport: {origin: "http://127.0.0.1:2431", token: "visits"}}};
  const fetch = async (url, options = {}) => {
    calls.push({url, method: options.method || "GET", token: options.headers?.["X-Agent-Coord-Token"], body: options.body});
    if (url === "/api/browser/config") {
      if (served.error) throw served.error;
      return reply(served.status, served.body);
    }
    if (options.method !== "POST") return reply(200, {});
    return options.headers["X-Agent-Coord-Token"] === current ? reply(200, {accepted: true}) : reply(403, {error: refusal});
  };
  const api = vm.runInNewContext(source.slice(source.indexOf("async function api("), source.indexOf("async function openMentionFile(")) + ";api",
    {base: "/api/browser/", state, fetch, location: {protocol: "https:", reload() { throw new Error("unexpected reload"); }}});
  return {api, calls, state};
}
const posts = calls => calls.filter(call => call.method === "POST");

test("a change refused for a stale token is repeated once with the token the origin now serves", async () => {
  const {api, calls, state} = backend();
  const result = await api("sessions/one/messages", {message: "Keep this draft"});
  assert.equal(result.accepted, true);
  assert.deepEqual(calls.map(call => [call.method, call.url, call.token]), [
    ["POST", "/api/browser/sessions/one/messages", "stale"],
    ["GET", "/api/browser/config", undefined],
    ["POST", "/api/browser/sessions/one/messages", "current"]]);
  assert.equal(calls[0].body, calls[2].body);
  assert.equal(state.config.token, "current");
  // Later changes use the replaced token without another configuration read.
  await api("sessions/one/messages", {message: "Next"});
  assert.equal(calls.length, 4);
  assert.equal(calls[3].token, "current");
});

test("a change is never repeated more than once", async () => {
  // The origin serves a different token that the backend also refuses.
  const {api, calls} = backend({served: {status: 200, body: {token: "also-refused"}}});
  await assert.rejects(api("sessions/one/title", {title: "Mine"}), {message: REFUSAL, status: 403});
  assert.deepEqual(posts(calls).map(call => call.token), ["stale", "also-refused"]);
  assert.equal(calls.filter(call => call.url === "/api/browser/config").length, 1);
});

test("a refusal is reported unchanged when the origin offers no different token", async () => {
  const unavailable = [
    {status: 200, body: {token: "stale"}},                 // The token is current; the refusal has another cause.
    {status: 200, body: {token: ""}},
    {status: 200, body: {}},
    {status: 401, body: {error: "Pair this device."}},     // This device is no longer authorized.
    {error: new TypeError("Load failed")},
  ];
  for (const served of unavailable) {
    const {api, calls, state} = backend({served});
    await assert.rejects(api("sessions/one/messages", {message: "Work"}), {message: REFUSAL, status: 403});
    assert.equal(posts(calls).length, 1, JSON.stringify(served));
    assert.equal(state.config.token, "stale");
  }
});

test("other refusals and other transports do not read the configuration", async () => {
  const forbidden = backend({refusal: "This device cannot change settings."});
  await assert.rejects(forbidden.api("settings", {theme: "dark"}), {status: 403});
  assert.deepEqual(forbidden.calls.map(call => call.url), ["/api/browser/settings"]);
  // Visit reports carry their own token to an isolated origin.
  const visits = backend();
  await assert.rejects(visits.api("activity/events", {events: []}, {keepalive: true}), {status: 403});
  assert.deepEqual(visits.calls.map(call => [call.url, call.token]), [["http://127.0.0.1:2431/api/browser/activity/events", "visits"]]);
  // A page that is closing cannot wait for a second request.
  const closing = backend();
  closing.state.config.visitTransport = null;
  await assert.rejects(closing.api("desktop-projects", {projects: []}, {keepalive: true}), {status: 403});
  assert.equal(closing.calls.length, 1);
});

test("concurrent refused changes share one configuration read and each is repeated once", async () => {
  const {api, calls} = backend();
  const results = await Promise.all([api("sessions/one/messages", {message: "First"}), api("sessions/two/messages", {message: "Second"})]);
  assert.deepEqual(results.map(result => result.accepted), [true, true]);
  assert.equal(calls.filter(call => call.url === "/api/browser/config").length, 1);
  assert.deepEqual(posts(calls).map(call => call.token).sort(), ["current", "current", "stale", "stale"]);
});
