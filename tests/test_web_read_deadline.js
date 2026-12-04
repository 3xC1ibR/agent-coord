"use strict";
// A conversation read on a slow link must finish while bytes keep arriving, and
// must still end when the transfer stalls. A fixed total deadline restarted
// every retry from zero bytes, so a large conversation never opened remotely.
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");

function fixture(id) {
  return {session: {cwd: "/project", client: "codex"}, running: false, requests: [], queuedMessages: [],
    work_thread: {thread_id: id, browser_session: true, title: id, attention: "now", checkpoint: {id: 1}, turn_completion: {id: 1}},
    thread: {turns: [{id: "turn", status: "completed", items: [{id: "answer", type: "agentMessage", text: "Saved ".repeat(50)}]}]}};
}

function setup() {
  let now = 0, sequence = 0;
  const timers = new Map(), elements = new Map(), reads = [];
  const element = () => ({textContent: "", value: "", dataset: {}, hidden: false, childNodes: [], scrollTop: 0,
    classList: {add() {}, remove() {}, toggle() {}}, replaceChildren(...nodes) { this.childNodes = nodes; },
    append(...nodes) { this.childNodes.push(...nodes); }, focus() {}, setAttribute() {}});
  const encoded = new TextEncoder().encode(JSON.stringify(fixture("one")));
  const chunks = [0, 1, 2, 3].map(index => encoded.slice(Math.floor(index * encoded.length / 4), Math.floor((index + 1) * encoded.length / 4)));
  const c = {state: {selected: "one", detail: null, drafts: new Map(), sessions: [], config: {compositeOpen: true}, closing: new Set()},
    base: "/api/browser/", AbortController, TextDecoder, reads,
    setTimeout(callback, delay) { timers.set(++sequence, {callback, at: now + delay}); return sequence; },
    clearTimeout(id) { timers.delete(id); },
    advance(milliseconds) {
      now += milliseconds;
      for (const [id, timer] of [...timers]) if (timer.at <= now) { timers.delete(id); timer.callback(); }
    },
    deliver() { reads.shift().resolve(chunks.length ? {done: false, value: chunks.shift()} : {done: true}); },
    persistentConversationCache: {saveDetail() {}},
    $: id => elements.get(id) || elements.set(id, element()).get(id), node: element,
    notifications: {syncFocus() {}, receive() {}}, savedViews: {remember() {}}, navigation: {remember() {}},
    setNavigation() {}, setChatExpanded() {}, isSessionDraft: () => false,
    renderTitle() {}, renderList() {}, renderThread() {}, renderRequests() {}, renderQueuedMessages() {}, renderStatus() {},
    renderTimeline() {}, refreshList: async () => {}, loadSessionModels() {}, scheduleDetail() {}, showError() {},
    sessionPath: id => "sessions/" + id, threadPath: id => "threads/" + id, window: {addEventListener() {}},
    location: {protocol: "http:"}, console,
    async fetch(address, options = {}) {
      const headers = {ETag: '"v1"'};
      return {status: 200, ok: true, headers: {get: name => headers[name] ?? null},
        body: {getReader: () => ({read: () => new Promise((resolve, reject) => {
          reads.push({resolve});
          options.signal.addEventListener("abort", () => reject(Object.assign(new Error("aborted"), {name: "AbortError"})));
        })})}};
    }};
  vm.createContext(c);
  vm.runInContext(source.slice(source.indexOf("async function api("), source.indexOf("async function openMentionFile(")), c);
  vm.runInContext(source.slice(source.indexOf("function reconcileAttentionSnapshot("), source.indexOf("async function markThreadHandled(")), c);
  vm.runInContext(source.slice(source.indexOf("function conversationEntry("), source.indexOf("function renderThread(")), c);
  return c;
}

const settle = () => new Promise(resolve => setImmediate(resolve));

test("a read that keeps receiving bytes finishes after longer than the deadline", async () => {
  const c = setup();
  const reading = c.refreshDetail({background: true});
  for (let index = 0; index < 5; ++index) {
    await settle();
    c.advance(10000);  // Forty seconds in total, never fifteen without progress.
    c.deliver();
  }
  await reading;
  assert.equal(c.state.detail.work_thread.title, "one");
});

test("a read that stops receiving bytes ends with the timeout message", async () => {
  const c = setup();
  const reading = c.refreshDetail({background: true});
  await settle();
  c.deliver();
  await settle();
  c.advance(14999);
  await settle();
  assert.equal(c.reads.length, 1, "the read is still waiting within the deadline");
  c.advance(1);
  await assert.rejects(reading, /Refreshing this conversation timed out/);
});

test("a read that trickles bytes forever still ends at the absolute limit", async () => {
  const c = setup();
  const reading = c.refreshDetail({background: true});
  let elapsed = 0;
  while (elapsed < 120000) {
    await settle();
    c.advance(10000); elapsed += 10000;
    if (elapsed < 120000) c.reads.shift().resolve({done: false, value: new Uint8Array([32])});
  }
  await assert.rejects(reading, /Refreshing this conversation timed out/);
});

test("conversation reads request image references", async () => {
  const c = setup();
  const seen = [];
  const fetch = c.fetch;
  c.fetch = async (address, options) => { seen.push(options.headers); return fetch(address, options); };
  const reading = c.refreshDetail({background: true});
  for (let index = 0; index < 5; ++index) { await settle(); c.deliver(); }
  await reading;
  assert.equal(seen[0]["X-Agent-Coord-Image-References"], "1");
});
