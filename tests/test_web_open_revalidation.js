"use strict";
// Revalidating an open conversation and repainting tool rows must not redo work for unchanged content.
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");

function fixture(id) {
  return {session: {cwd: "/project", client: "codex"}, running: false, requests: [], queuedMessages: [],
    work_thread: {thread_id: id, browser_session: true, title: id, attention: "now", checkpoint: {id: 1}, turn_completion: {id: 1}},
    thread: {turns: [{id: "turn", status: "completed", items: [{id: "answer", type: "agentMessage", text: "Saved"}]}]}};
}

function setup() {
  const elements = new Map(), calls = [], saves = [];
  const element = () => ({textContent: "", value: "", dataset: {}, hidden: false, childNodes: [], scrollTop: 0,
    classList: {add() {}, remove() {}, toggle() {}}, replaceChildren(...nodes) { this.childNodes = nodes; },
    append(...nodes) { this.childNodes.push(...nodes); }, focus() {}, setAttribute() {}});
  const c = {state: {selected: "one", detail: null, drafts: new Map(), sessions: [], config: {compositeOpen: true}, closing: new Set()},
    calls, saves, base: "/api/browser/", AbortController, setTimeout, clearTimeout,
    persistentConversationCache: {saveDetail(id, detail) { saves.push(detail); }},
    $: id => elements.get(id) || elements.set(id, element()).get(id), node: element,
    notifications: {syncFocus() {}, receive() {}}, savedViews: {remember() {}}, navigation: {remember() {}},
    setNavigation() {}, setChatExpanded() {}, isSessionDraft: () => false,
    renderTitle() {}, renderList() {}, renderThread() {}, renderRequests() {}, renderQueuedMessages() {}, renderStatus() {},
    renderTimeline() {}, refreshList: async () => {}, loadSessionModels() {}, scheduleDetail() {}, showError() {},
    sessionPath: id => "sessions/" + id, threadPath: id => "threads/" + id, window: {addEventListener() {}},
    unchanged: false, location: {protocol: "http:"}, console,
    // The application's own api(), against a server that honors If-None-Match.
    async fetch(address, options = {}) {
      const tag = '"v' + (calls.filter(call => call.status === 200).length + 1) + '"';
      const status = c.unchanged && options.headers?.["If-None-Match"] ? 304 : 200;
      calls.push({path: address, tag: options.headers?.["If-None-Match"], status});
      c.duringFetch?.();
      const body = JSON.stringify(fixture("one"));
      const headers = status === 200 ? {ETag: tag, ...c.headers200} : {...c.headers304};
      return {status, ok: status === 200, headers: {get: name => headers[name] ?? null},
        async text() { return body; }, async json() { return JSON.parse(body); }};
    }};
  vm.createContext(c);
  vm.runInContext(source.slice(source.indexOf("async function api("), source.indexOf("async function openMentionFile(")), c);
  vm.runInContext(source.slice(source.indexOf("function reconcileAttentionSnapshot("), source.indexOf("async function markThreadHandled(")), c);
  vm.runInContext(source.slice(source.indexOf("function conversationEntry("), source.indexOf("function renderThread(")), c);
  return c;
}

test("an unchanged open conversation revalidates, skips the cache write and discards local edits", async () => {
  const c = setup();
  await c.refreshDetail({background: true});
  assert.equal(c.saves.length, 1);
  assert.equal(c.calls[0].tag, undefined);
  c.state.detail.running = true;  // A stream event changed the displayed copy in place.
  c.unchanged = true;
  await c.refreshDetail({background: true});
  assert.equal(c.calls[1].tag, '"v1"', "the second read sends the validator");
  assert.equal(c.calls[1].status, 304);
  assert.equal(c.state.detail.running, false, "a 304 restores the server snapshot, not the edited copy");
  assert.equal(c.state.detail.work_thread.title, "one");
  assert.equal(c.saves.length, 1, "an unchanged snapshot is not written again");
  await c.refreshDetail({background: true});
  assert.equal(c.calls[2].tag, '"v1"', "the validator survives a 304");
  c.unchanged = false;
  await c.refreshDetail({background: true});
  assert.equal(c.calls[3].status, 200);
  assert.equal(c.saves.length, 2);
});

test("the open response text is retained in one state slot", async () => {
  const c = setup();
  await c.refreshDetail({background: true});
  assert.equal(c.state.openRevalidation.id, "one");
  assert.equal(typeof c.state.openRevalidation.text, "string");
});

test("a 304 keeps the validated response's header metadata", async () => {
  const c = setup();
  c.headers200 = {"X-Ribbon-Untargeted-Input": "1", "X-Ribbon-Transfer-Read-Source": "serving"};
  await c.refreshDetail({background: true});
  assert.equal(c.state.detail.acceptsUntargetedInput, true);
  c.unchanged = true;
  await c.refreshDetail({background: true});
  assert.equal(c.calls[1].status, 304);
  assert.equal(c.state.detail.acceptsUntargetedInput, true, "a starting turn keeps Send enabled");
  assert.equal(c.state.detail.transferReadSource, "serving");
});

test("a 304 rewrites the cache when the cached copy carried stream overlays", async () => {
  const c = setup();
  c.duringFetch = () => {  // A usage event arrives while the first read is in flight.
    const entry = c.state.conversations.get("one");
    if (entry.detail) { entry.streamedUsage = true; entry.detail.work_thread.usage = {tokens: 99}; }
  };
  await c.refreshDetail({background: true});
  await c.refreshDetail({background: true});
  assert.equal(c.saves.at(-1).work_thread.usage?.tokens, 99, "the overlaid copy was persisted");
  const saved = c.saves.length;
  c.duringFetch = null;
  c.unchanged = true;
  await c.refreshDetail({background: true});
  assert.equal(c.calls.at(-1).status, 304);
  assert.equal(c.saves.length, saved + 1, "the validated representation replaces the overlaid copy");
  assert.equal(c.saves.at(-1).work_thread.usage, undefined);
  await c.refreshDetail({background: true});
  assert.equal(c.saves.length, saved + 1, "then an unchanged conversation is not written again");
});

test("metadata first supplied by a 304 is kept and persisted", async () => {
  const c = setup();
  await c.refreshDetail({background: true});
  assert.equal(c.state.detail.acceptsUntargetedInput, undefined);
  c.unchanged = true;
  c.headers304 = {"X-Ribbon-Untargeted-Input": "1"};
  await c.refreshDetail({background: true});
  assert.equal(c.state.detail.acceptsUntargetedInput, true);
  assert.equal(c.saves.length, 2, "changed metadata is written to the cache");
  assert.equal(c.saves.at(-1).acceptsUntargetedInput, true);
  c.headers304 = {};
  await c.refreshDetail({background: true});
  assert.equal(c.state.detail.acceptsUntargetedInput, true, "a later 304 keeps the capability");
  assert.equal(c.saves.length, 2);
});

test("a pending attention change is an overlay the next 304 corrects in the cache", async () => {
  const c = setup();
  c.state.attentionMutations = new Map([["one", {pending: {attention: "later"}}]]);
  await c.refreshDetail({background: true});
  assert.equal(c.saves.at(-1).work_thread.attention, "later");
  c.state.attentionMutations.clear();  // The change failed and was withdrawn.
  c.unchanged = true;
  await c.refreshDetail({background: true});
  assert.equal(c.state.detail.work_thread.attention, "now");
  assert.equal(c.saves.length, 2);
  assert.equal(c.saves.at(-1).work_thread.attention, "now", "the cache no longer holds the withdrawn change");
});

test("a validator is discarded when the displayed snapshot came from elsewhere", async () => {
  const c = setup();
  await c.refreshDetail({background: true});
  c.state.conversations.get("one").detail = structuredClone(fixture("one"));
  c.unchanged = true;
  await c.refreshDetail({background: true});
  assert.equal(c.calls[1].tag, undefined, "no validator for a snapshot this read did not produce");
  assert.equal(c.calls[1].status, 200);
});

test("tool row signatures change only with item content", () => {
  // The renderer's own signature function, evaluated in isolation.
  const body = source.slice(source.indexOf("  const toolHashes = conversation.toolHashes"), source.indexOf("    return content + \":\""));
  const c = {conversation: {}};
  vm.createContext(c);
  vm.runInContext(body + '    return content + ":" + (item.text?.length ?? -1) + ":" + (item.aggregatedOutput?.length ?? -1);\n  };\nglobalThis.toolSignature = toolSignature;', c);
  const item = {id: "run", type: "commandExecution", status: "inProgress", aggregatedOutput: "one"};
  const first = c.toolSignature(item);
  assert.equal(c.toolSignature(item), first);
  item.aggregatedOutput += " two";  // A streaming delta extends output in place.
  const extended = c.toolSignature(item);
  assert.notEqual(extended, first);
  const replaced = {...item, status: "completed"};  // An item update replaces the object.
  assert.notEqual(c.toolSignature(replaced), extended);
  assert.equal(c.toolSignature({...replaced}), c.toolSignature(replaced), "equal content has an equal signature");
});

test("switching between recent tabs retains per-conversation validators and hits 304 on return", async () => {
  const c = setup();
  c.fetch = async (address, options = {}) => {
    const id = address.includes("/one/") ? "one" : "two";
    const expectedTag = '"' + id + '-v1"';
    const status = c.unchanged && options.headers?.["If-None-Match"] === expectedTag ? 304 : 200;
    c.calls.push({id, tag: options.headers?.["If-None-Match"], status});
    const body = JSON.stringify(fixture(id));
    const headers = status === 200 ? {ETag: expectedTag} : {};
    return {status, ok: status === 200, headers: {get: name => headers[name] ?? null},
      async text() { return body; }, async json() { return JSON.parse(body); }};
  };
  c.state.selected = "one";
  await c.refreshDetail({background: true});
  c.state.selected = "two";
  await c.refreshDetail({background: true});
  assert.equal(c.state.openRevalidation.id, "two");
  c.unchanged = true;
  c.state.selected = "one";
  await c.refreshDetail({background: true});
  assert.equal(c.calls.at(-1).status, 304, "returning to tab one reuses its retained ETag validator");
  assert.equal(c.state.openRevalidation.id, "one");
});
