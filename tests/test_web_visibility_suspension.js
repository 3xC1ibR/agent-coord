"use strict";
// iOS suspends a hidden page with its sockets and timers. These cover the
// production failure where a read in flight at lock time, or one started while
// hidden, reported "Refreshing this conversation timed out." on return, and
// where a send response lost across suspension stayed "Delivery unconfirmed".
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");
const slice = (start, end) => source.slice(source.indexOf(start), source.indexOf(end));

function background() {
  const calls = {list: 0, detail: 0, metadata: 0};
  const c = {state: {}, Date, document: {hidden: false, hasFocus: () => true}, window: {},
    refreshList: async () => { calls.list++; }, refreshDetail: async () => { calls.detail++; },
    refreshThread: async () => { calls.metadata++; }, showError: assert.fail, setTimeout, clearTimeout};
  vm.createContext(c);
  vm.runInContext(slice("let listTimer, detailTimer;", "function connect("), c);
  return {c, calls};
}

test("a pending reconciliation does not start reads while the page is hidden", () => {
  const {c, calls} = background();
  c.state.backgroundDetailPending = true; c.state.backgroundListPending = true;
  c.document.hidden = true;
  c.refreshBackgroundView({reconcile: true});
  assert.deepEqual(calls, {list: 0, detail: 0, metadata: 0});
  assert.equal(c.state.backgroundDetailPending, true, "the deferred read survives until the page returns");
  c.document.hidden = false;
  c.refreshBackgroundView({reconcile: true});
  assert.deepEqual(calls, {list: 1, detail: 1, metadata: 0});
  assert.equal(c.state.backgroundDetailPending, false);
});

function detailFixture(id) {
  return {session: {cwd: "/project", client: "antigravity"}, running: false, requests: [], queuedMessages: [],
    work_thread: {thread_id: id, browser_session: true, title: id, attention: "now", checkpoint: {id: 1}, turn_completion: {id: 1}},
    thread: {turns: [{id: "turn", status: "completed", items: [{id: "answer", type: "agentMessage", text: "Saved"}]}]}};
}

// Reads wait for the test and honor their abort signal like fetch.
function conversations({now = () => Date.now(), timers = {setTimeout, clearTimeout}} = {}) {
  const requests = [], element = () => ({textContent: "", hidden: false, dataset: {}, classList: {add() {}, remove() {}, toggle() {}},
    replaceChildren() {}, append() {}, focus() {}, setAttribute() {}, querySelector() { return null; }});
  const elements = new Map();
  const c = {state: {selected: "one", detail: null, drafts: new Map(), sessions: [], config: {compositeOpen: true}, closing: new Set()},
    requests, base: "/api/browser/", AbortController, Date: {now}, ...timers,
    $: id => elements.get(id) || elements.set(id, element()).get(id), node: element, document: {hidden: false, hasFocus: () => true},
    isSessionDraft: () => false, renderThread() {}, renderRequests() {}, renderQueuedMessages() {}, renderStatus() {},
    renderTimeline() {}, refreshList: async () => {}, loadSessionModels() {}, scheduleDetail() {}, showError() {},
    sessionPath: id => "sessions/" + id, threadPath: id => "threads/" + id, window: {addEventListener() {}},
    api(path, body, options = {}) {
      if (body) return Promise.resolve({});
      let resolve, reject;
      const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
      options.signal?.addEventListener("abort", () => reject(Object.assign(new Error("The operation was aborted."), {name: "AbortError"})));
      requests.push({path, resolve, reject});
      return promise;
    }};
  vm.createContext(c);
  vm.runInContext(slice("function reconcileAttentionSnapshot(", "async function markThreadHandled("), c);
  vm.runInContext(slice("function conversationEntry(", "function renderThread("), c);
  return c;
}
const flush = async () => { for (let i = 0; i < 10; i++) await Promise.resolve(); };

test("a read in flight when the page is hidden stops quietly and is not reported as a timeout", async () => {
  const c = conversations();
  const entry = c.conversationEntry("one");
  entry.detail = detailFixture("one");
  const reading = c.refreshDetail({background: true});
  await flush();
  assert.equal(c.requests.length, 1);
  c.suspendConversationReads();
  assert.equal(await reading, false);
  assert.equal(entry.refreshError, undefined);
  assert.equal(entry.refreshFailures, undefined);
  assert.ok(!entry.retryTimer, "no failure backoff is scheduled");
  assert.equal(entry.pending, null);
  assert.equal(entry.readController, null);
  assert.equal(c.state.backgroundDetailPending, true, "the page reads the conversation again when it returns");
});

test("a deadline that fires long after it was due measures a frozen page, not a slow read", async () => {
  let now = 1_000_000;
  const scheduled = [];
  const c = conversations({now: () => now, timers: {
    setTimeout(callback, delay) { scheduled.push({callback, delay}); return scheduled.length; },
    clearTimeout(id) { if (scheduled[id - 1]) scheduled[id - 1].callback = () => {}; }}});
  const entry = c.conversationEntry("one");
  entry.detail = detailFixture("one");
  const reading = c.refreshDetail({background: true});
  await flush();
  // The device was locked for a minute; on unlock the 15-second deadline fires.
  now += 60_000;
  scheduled.find(timer => timer.delay === 15000).callback();
  assert.equal(await reading, false);
  assert.equal(entry.refreshError, undefined);
  assert.equal(c.state.backgroundDetailPending, true);
});

test("a stalled read on a running page still reports its timeout after the silent retry", async () => {
  let now = 1_000_000;
  const scheduled = [];
  const c = conversations({now: () => now, timers: {
    setTimeout(callback, delay) { scheduled.push({callback, delay}); return scheduled.length; },
    clearTimeout(id) { if (scheduled[id - 1]) scheduled[id - 1].callback = () => {}; }}});
  const entry = c.conversationEntry("one");
  entry.detail = detailFixture("one");
  const reading = c.refreshDetail({background: true});
  await flush();
  now += 15_000;
  scheduled.find(timer => timer.delay === 15000).callback();
  assert.equal(await reading, false, "one background failure of a displayed conversation is not surfaced");
  assert.equal(entry.refreshError, null);
  assert.equal(entry.refreshFailures, 1);
  const retry = scheduled.find(timer => timer.delay === 1000);
  assert.ok(retry, "the silent failure is retried");
  retry.callback();
  await flush();
  const deadline = scheduled.filter(timer => timer.delay === 15000).at(-1);
  now += 15_000;
  deadline.callback();
  await assert.rejects(entry.pending || Promise.reject(new Error("Refreshing this conversation timed out.")), /timed out/);
  await flush();
  assert.equal(entry.refreshError, "Refreshing this conversation timed out.");
  assert.equal(entry.refreshFailures, 2);
});

test("an unloaded conversation reports its first failed read", async () => {
  const c = conversations();
  const entry = c.conversationEntry("one");
  const reading = c.refreshDetail({background: true});
  await flush();
  c.requests[0].reject(new Error("Load failed"));
  await assert.rejects(reading, /Load failed/);
  assert.equal(entry.refreshError, "Load failed");
  clearTimeout(entry.retryTimer);
});

test("returning to the page starts recovery afresh", async () => {
  const c = conversations();
  const entry = c.conversationEntry("one");
  entry.refreshFailures = 3; entry.retryTimer = setTimeout(assert.fail, 10_000);
  c.resetConversationRecovery();
  assert.equal(entry.refreshFailures, 0);
  assert.equal(entry.retryTimer, null);
});

test("an unconfirmed send is reconciled by later reads of the conversation", async () => {
  const scheduled = [];
  const c = {state: {selected: "one", conversations: new Map([["one", {}]]), timelineThread: "one"},
    document: {hidden: false, createElement: () => ({className: "", dataset: {}, setAttribute() {}, append() {}})}, $: () => ({querySelectorAll: () => [], querySelector: () => null, append() {}}),
    setTimeout(callback, delay) { scheduled.push({callback, delay}); return scheduled.length; }, clearTimeout() {},
    itemText: item => item.content.map(part => part.text).join("")};
  vm.createContext(c);
  vm.runInContext(slice("class OutgoingMessages {", "// The normal provider stream invalidates"), c);
  vm.runInContext("state.outgoing = new OutgoingMessages({itemText});", c);
  vm.runInContext(slice("const UNCERTAIN_DELIVERY_READS", '$("composer").onsubmit'), c);
  const before = detailFixture("one");
  const echo = c.state.outgoing.add("one", {text: "Ship it", submissionId: "request-1", detail: before});
  echo.status = "uncertain";
  let reads = 0;
  c.refreshDetail = async () => {
    reads++;
    // The second read finds the accepted turn the lost response would have reported.
    c.state.detail = reads < 2 ? before : {...before, thread: {turns: [...before.thread.turns, {id: "next", items: [
      {id: "sent", type: "userMessage", content: [{type: "text", text: "Ship it"}]}]}]}};
  };
  c.reconcileUncertainDelivery("one");
  for (let attempt = 0; attempt < 2; attempt++) {
    await scheduled[attempt].callback();
  }
  assert.equal(reads, 2);
  assert.equal(c.state.outgoing.list("one").length, 0, "the provider's copy settles the unconfirmed echo");
  assert.equal(scheduled.length, 2, "reads stop once the delivery is confirmed");
});

test("entering the composer prewarms any idle app conversation once in five minutes", () => {
  let now = 1_000_000;
  const posted = [];
  const c = {state: {selected: "one", detail: detailFixture("one")}, Date: {now: () => now}, Map,
    isSessionDraft: () => false, $: () => ({value: ""}), sessionPath: id => "sessions/" + id,
    api: (path, body) => { posted.push(path); return Promise.resolve({started: true}); }};
  vm.createContext(c);
  vm.runInContext(slice("const PREWARM_INTERVAL", '$("message").addEventListener("input"'), c);
  c.prewarmConversation();
  c.prewarmConversation({typed: true});
  assert.deepEqual(posted, ["sessions/one/prewarm"], "Antigravity is prewarmed, like Claude Code");
  c.prewarmConversation({typed: true});
  now += 300_001;
  c.prewarmConversation({typed: true});
  assert.equal(posted.length, 1, "typing whitespace only is not a signal");
  c.prewarmConversation();
  assert.equal(posted.length, 2);
  now += 300_001;
  c.state.detail.running = true;
  c.prewarmConversation();
  c.state.detail.running = false; c.state.detail.work_thread.attention = "archived";
  c.prewarmConversation();
  assert.equal(posted.length, 2, "a running or archived conversation is not prewarmed");
});
