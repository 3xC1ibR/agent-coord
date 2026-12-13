"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const DispatchUI = require("../plugins/agent-coord/scripts/agent_coord/web/dispatch.js");
const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");

function setup() {
  const values = new Map(), elements = new Map(), calls = [], warnings = [], delays = [], errors = [];
  const c = {state: {busy: false, selected: "dispatcher", config: {token: "test"}, drafts: new Map(),
    closing: new Set(), commandFeedback: new Map(), detail: {running: false,
      work_thread: {browser_session: true, dispatcher: true, attention: "now"}}},
    base: "/api/browser/", listRequest: 0, location: {protocol: "http:"},
    console: {warn: (...args) => warnings.push(args)},
    showError: error => errors.push(error.message),
    setTimeout: (callback, delay) => { delays.push(delay); callback(); },
    DispatchUI, sessionStorage: {getItem: key => values.get(key), setItem: (key, value) => values.set(key, value), removeItem: key => values.delete(key)},
    $: id => { if (!elements.has(id)) elements.set(id, {value: "", checked: false}); return elements.get(id); },
    sessionPath: id => "sessions/" + id, isSessionDraft: () => false,
    renderStatus() {}, refreshDetail: async () => {}, refreshList: async () => {},
    fetch: async (path, options) => {
      calls.push({path, body: options.body && JSON.parse(options.body)});
      return typeof c.response === "function" ? c.response(calls.length) : c.response;
    },
    response: {status: 200, ok: true, headers: {get: () => "application/json"}, json: async () => ({dispatched: true})}};
  vm.createContext(c);
  vm.runInContext(source.slice(source.indexOf("async function api("), source.indexOf("async function openMentionFile(")), c);
  vm.runInContext(source.slice(source.indexOf("async function sendMessage("), source.indexOf('$("composer").onsubmit')), c);
  c.$("message").value = "Review the navigation";
  return {c, values, calls, warnings, delays, errors};
}

function withModelObservation(c, {client = "codex", model = "retired-model", catalog} = {}) {
  c.state.detail.session = {client, model};
  c.state.detail.work_thread.dispatcher = false;
  if (catalog) c.state.modelCatalogObservations = new Map([[client, {at: Date.now(), models: catalog}]]);
  vm.runInContext(source.slice(source.indexOf("const MODEL_CATALOG_MAX_AGE"), source.indexOf("function renderModelAvailability")), c);
}

test("a saved model missing from the catalog is reported and the message still sends", async () => {
  const {c, calls} = setup();
  withModelObservation(c, {catalog: [{model: "current-model", isDefault: true}]});
  assert.equal(c.unavailableSavedModel().recommended.model, "current-model");
  let catalogReads = 0;
  c.loadModelCatalog = async () => { catalogReads++; };
  await c.sendMessage();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].path, "/api/browser/sessions/dispatcher/messages");
  assert.equal(calls[0].body.message, "Review the navigation");
  assert.equal(catalogReads, 0);
  assert.equal(c.unavailableSavedModel().model, "retired-model");
});

test("an outdated catalog is refreshed beside the send and never delays it", async () => {
  const {c, calls} = setup();
  withModelObservation(c, {catalog: [{model: "retired-model"}]});
  const observation = c.state.modelCatalogObservations.get("codex");
  observation.at -= 301000;
  let catalogReads = 0, releaseCatalog;
  c.loadModelCatalog = (client, options) => {
    catalogReads++;
    assert.equal(client, "codex");
    assert.equal(options.verify, true);
    return new Promise(resolve => { releaseCatalog = resolve; });
  };
  await c.sendMessage();
  assert.equal(catalogReads, 1);
  assert.equal(calls.length, 1);
  releaseCatalog();
  c.loadModelCatalog = async () => { throw new Error("Network unavailable"); };
  c.$("message").value = "Second request";
  await c.sendMessage();
  assert.equal(calls.length, 2);
});

test("steering and queueing a running turn proceed while the saved model is missing", async () => {
  for (const mode of ["send", "queue"]) {
    const {c, calls} = setup();
    withModelObservation(c, {catalog: [{model: "current-model", isDefault: true}]});
    c.state.detail.running = true;
    c.state.detail.activeTurn = "turn-1";
    c.loadModelCatalog = async () => {};
    assert.equal(c.unavailableSavedModel().model, "retired-model");
    await c.sendMessage(mode);
    assert.equal(calls.length, 1, mode);
    assert.equal(calls[0].path, "/api/browser/sessions/dispatcher/" + (mode === "queue" ? "queue" : "messages"));
    assert.equal(calls[0].body.expectedTurnId, mode === "queue" ? undefined : "turn-1");
  }
});

test("Send quietly is spent on the message it sends, with the saved model missing", async () => {
  const {c, calls} = setup();
  withModelObservation(c, {catalog: [{model: "current-model", isDefault: true}]});
  c.loadModelCatalog = async () => {};
  c.state.quietNext = true;
  await c.sendMessage();
  assert.equal(calls.length, 1);
  assert.equal(calls[0].body.quiet, true);
  assert.equal(c.state.quietNext, false);
  c.$("message").value = "Second request";
  await c.sendMessage();
  assert.equal(calls[1].body.quiet, undefined);
});

test("the notice offers one action when the model can change and none during a turn", () => {
  const {c} = setup();
  withModelObservation(c, {catalog: [{model: "current-model", displayName: "Current", isDefault: true}]});
  vm.runInContext(source.slice(source.indexOf("function renderModelAvailability"), source.indexOf("function renderModelPicker")), c);
  c.renderModelAvailability();
  assert.equal(c.$("model-availability").hidden, false);
  assert.equal(c.$("model-availability-text").textContent,
    "retired-model is not in the current model list and may be retired. You can still send.");
  assert.equal(c.$("model-availability-action").textContent, "Switch to Current");
  assert.equal(c.$("model-availability-action").hidden, false);
  c.$("model-picker").disabled = true;
  c.renderModelAvailability();
  assert.equal(c.$("model-availability").hidden, false);
  assert.equal(c.$("model-availability-action").hidden, true);
  c.state.modelCatalogObservations.get("codex").models = [{model: "older-model"}];
  c.$("model-picker").disabled = false;
  c.renderModelAvailability();
  assert.equal(c.$("model-availability-action").textContent, "Choose model");
  c.state.detail.session.model = "older-model";
  c.renderModelAvailability();
  assert.equal(c.$("model-availability").hidden, true);
});

test("catalog errors, empty results, stale results, and available aliases do not establish retirement", () => {
  const {c} = setup();
  withModelObservation(c, {client: "claude", model: "exact-version[1m]",
    catalog: [{model: "family-alias", resolvedModel: "exact-version"}]});
  assert.equal(c.unavailableSavedModel(), null);
  c.state.detail.session.model = "older-version";
  assert.equal(c.unavailableSavedModel().recommended, undefined);
  c.state.modelErrors = new Map([["claude", "Network unavailable"]]);
  assert.equal(c.unavailableSavedModel(), null);
  c.state.modelErrors.clear();
  const observation = c.state.modelCatalogObservations.get("claude");
  observation.at -= 301000;
  assert.equal(c.unavailableSavedModel(), null);
  observation.at = Date.now();
  observation.models.length = 0;
  assert.equal(c.unavailableSavedModel(), null);
});

test("ordinary conversation retry retains its request ID across provider and window changes", async () => {
  const {c, calls, values} = setup();
  c.state.detail.work_thread.dispatcher = false;
  c.response.json = async () => { throw new SyntaxError("Incomplete response"); };
  await assert.rejects(c.sendMessage(), /check the conversation before sending again/);
  c.state.sourceWindowId = "replacement-window";
  c.state.detail.running = true;
  c.state.detail.activeTurn = "possibly-accepted-turn";
  c.response.json = async () => ({turnId: "possibly-accepted-turn"});
  await c.sendMessage();
  assert.equal(calls[1].body.requestId, calls[0].body.requestId);
  assert.equal(values.has("dispatch-request:dispatcher"), false);
});

test("unreadable send response preserves draft and reuses the same dispatcher request ID", async () => {
  const {c, calls, values, warnings} = setup();
  c.response.json = async () => { throw new SyntaxError("The string did not match the expected pattern."); };
  await assert.rejects(c.sendMessage(), /check the conversation before sending again/);
  assert.equal(c.$("message").value, "Review the navigation");
  assert.equal(c.state.busy, false);
  assert.equal(calls.length, 1, "No automatic send retry");
  assert.ok(values.has("dispatch-request:dispatcher"));
  assert.equal(warnings[0][1].path, "sessions/dispatcher/messages");
  c.response.json = async () => ({dispatched: true});
  await c.sendMessage();
  assert.equal(calls.length, 2);
  assert.equal(calls[1].body.requestId, calls[0].body.requestId, "Manual retry recovers the existing receipt");
  assert.equal(c.$("message").value, "");
  assert.equal(values.has("dispatch-request:dispatcher"), false);
});

test("accepted dispatch followed by refresh failure reports receipt without replaying", async () => {
  const {c, calls, values, errors} = setup();
  c.refreshDetail = async () => { throw new SyntaxError("The string did not match the expected pattern."); };
  await c.sendMessage(); await new Promise(resolve => setImmediate(resolve));
  assert.match(errors[0], /message was received.*view could not refresh/);
  assert.equal(calls.length, 1);
  assert.equal(c.$("message").value, "");
  assert.equal(values.has("dispatch-request:dispatcher"), false);
  assert.equal(c.state.busy, false);
});

test("typing a new draft during an accepted send survives a failed refresh", async () => {
  const {c, errors} = setup();
  c.response.json = async () => {
    c.$("message").value = "A different request";
    return {dispatched: true};
  };
  c.refreshList = async () => { throw new Error("Disconnected"); };
  await c.sendMessage(); await new Promise(resolve => setImmediate(resolve));
  assert.match(errors[0], /message was received/);
  assert.equal(c.$("message").value, "A different request");
  assert.equal(c.state.drafts.get("dispatcher"), "A different request");
});

test("persistent invalid refresh JSON gives useful context after one delayed retry", async () => {
  const {c, calls, delays} = setup();
  c.response.json = async () => { throw new SyntaxError("The string did not match the expected pattern."); };
  await assert.rejects(c.api("threads?archived=false"), /Could not refresh the workspace/);
  assert.equal(calls.length, 2);
  assert.deepEqual(delays, [250]);
});

test("a refresh recovers from an interrupted body or proxy HTML without surfacing an error", async () => {
  for (const failure of [new SyntaxError("Unexpected token '<'"), new TypeError("Load failed")]) {
    const {c, calls, warnings} = setup(), valid = c.response;
    c.response = attempt => attempt === 1 ? {...valid, json: async () => { throw failure; }} : valid;
    assert.equal((await c.api("threads?archived=false")).dispatched, true);
    assert.equal(calls.length, 2);
    assert.equal(warnings.length, 1, "retain diagnostics for the failed read");
  }
});

test("a refresh retries transport errors and temporary server failures once", async () => {
  for (const status of [null, 502, 503, 504]) {
    const {c, calls} = setup(), valid = c.response;
    c.response = attempt => {
      if (attempt > 1) return valid;
      if (status === null) throw new TypeError("Failed to fetch");
      return {...valid, status, ok: false, json: async () => ({error: "Temporarily unavailable"})};
    };
    assert.equal((await c.api("organization")).dispatched, true);
    assert.equal(calls.length, 2);
  }
});

test("persistent temporary server failures retain their status and message", async () => {
  const {c, calls} = setup();
  Object.assign(c.response, {status: 503, ok: false, json: async () => ({error: "Ribbon Field is busy."})});
  await assert.rejects(c.api("views"), error => error.status === 503 && /busy/.test(error.message));
  assert.equal(calls.length, 2);
});

test("ordinary server errors and cancelled requests are not retried", async () => {
  for (const status of [400, 401, 403, 404, 500]) {
    const {c, calls} = setup();
    Object.assign(c.response, {status, ok: false, json: async () => ({error: "Rejected"})});
    await assert.rejects(c.api("views"), error => error.status === status);
    assert.equal(calls.length, 1);
  }
  const {c, calls} = setup();
  c.response = () => { throw Object.assign(new Error("Cancelled"), {name: "AbortError"}); };
  await assert.rejects(c.api("views"), /Cancelled/);
  assert.equal(calls.length, 1);
});

test("a cancelled body read and unreadable authentication response are not retried", async () => {
  for (const cancelled of [true, false]) {
    const {c, calls} = setup();
    c.response.status = cancelled ? 200 : 401;
    c.response.json = async () => { throw new TypeError("Load failed"); };
    await assert.rejects(c.api("views", undefined, {signal: {aborted: cancelled}}), /Could not refresh/);
    assert.equal(calls.length, 1);
  }
});

test("unreadable changes and explicit non-GET requests are never replayed", async () => {
  for (const body of [undefined, {pinned: true}]) {
    const {c, calls} = setup();
    c.response.json = async () => { throw new SyntaxError("Unexpected end of JSON input"); };
    await assert.rejects(c.api("threads/dispatcher", body, {method: "POST"}), /Could not/);
    assert.equal(calls.length, 1);
  }
});

test("structured server errors retain their message and the unsent draft", async () => {
  const {c, calls} = setup();
  c.response.ok = false;
  c.response.status = 503;
  c.response.json = async () => ({error: "Ribbon Field is busy. Check the conversation before sending again."});
  await assert.rejects(c.sendMessage(), /Ribbon Field is busy/);
  assert.equal(c.$("message").value, "Review the navigation");
  assert.equal(calls.length, 1);
});
