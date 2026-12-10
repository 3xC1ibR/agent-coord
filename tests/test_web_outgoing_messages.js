"use strict";
// Pressing Enter must show the user's message before any network work, with
// honest sending, sent and not-sent states. These tests never resolve the
// request until they choose to, so a regression to "render after acceptance"
// fails deterministically rather than as a timing flake.
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");
// The class lives in app.js so that any runtime serving app.js also serves it.
const OutgoingMessages = vm.runInThisContext(source.slice(source.indexOf("class OutgoingMessages {"),
  source.indexOf("function renderTimeline() {")) + "; OutgoingMessages");

class FakeElement {
  constructor(tag) { this.tagName = tag.toUpperCase(); this.children = []; this.dataset = {}; this.attributes = {}; this.textContent = ""; this.className = ""; this.parent = null; }
  append(...nodes) { for (const node of nodes) { node.parent = this; this.children.push(node); } }
  remove() { if (this.parent) this.parent.children = this.parent.children.filter(node => node !== this); this.parent = null; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  get text() { return [this.textContent, ...this.children.map(node => node.text)].filter(Boolean).join(" "); }
  querySelectorAll(selector) {
    assert.equal(selector, "article[data-outgoing]");
    return this.children.filter(node => node.tagName === "ARTICLE" && node.dataset.outgoing);
  }
  querySelector() { return null; }
}
const document = {createElement: tag => new FakeElement(tag)};
const itemText = item => (item.content || []).map(part => part.text || "").join("\n");

function outgoing() { return new OutgoingMessages({itemText}); }
function detailWith(...items) { return {thread: {turns: [{id: "turn", items}]}}; }
const user = (id, text) => ({id, type: "userMessage", content: [{type: "text", text}]});

test("an outgoing message is pending until the provider's copy appears", () => {
  const messages = outgoing();
  const existing = detailWith(user("old", "Run the tests"));
  const entry = messages.add("thread", {text: "Run the tests", detail: existing});
  messages.settle("thread", existing);
  assert.deepEqual(messages.list("thread"), [entry], "an older identical message must not settle a new one");
  messages.accepted(entry);
  messages.settle("thread", existing);
  assert.equal(messages.list("thread").length, 1, "acceptance alone does not remove it before the copy arrives");
  messages.settle("thread", detailWith(user("old", "Run the tests"), user("new", "Run the tests")));
  assert.deepEqual(messages.list("thread"), []);
});

test("a stream event that arrives before the acceptance reply settles the message", () => {
  const messages = outgoing();
  messages.add("thread", {text: "Hello", detail: detailWith()});
  messages.settle("thread", detailWith(user("new", "Context\n\nHello")));
  assert.deepEqual(messages.list("thread"), []);
});

test("identical steers each retain an echo until their own provider copy arrives", () => {
  const messages = outgoing();
  const first = messages.add("thread", {text: "?", detail: detailWith()});
  const second = messages.add("thread", {text: "?", detail: detailWith()});
  messages.accepted(first); messages.accepted(second);
  const firstCopy = detailWith(user("one", "?"));
  messages.settle("thread", firstCopy);
  assert.deepEqual(messages.list("thread"), [second]);
  messages.settle("thread", firstCopy);
  assert.deepEqual(messages.list("thread"), [second], "the same copy cannot settle again on refresh");
  messages.settle("thread", detailWith(user("one", "?"), user("two", "?")));
  assert.deepEqual(messages.list("thread"), []);
});

test("whole text and image counts distinguish messages while compaction delays delivery", () => {
  const messages = outgoing(), prefix = "Long shared prefix ".repeat(20);
  const first = messages.add("thread", {text: prefix + "first", detail: detailWith()});
  const second = messages.add("thread", {text: prefix + "second", detail: detailWith()});
  messages.settle("thread", detailWith(user("two", prefix + "second")));
  assert.deepEqual(messages.list("thread"), [first]);
  const image = messages.add("thread", {text: "", images: 1, detail: detailWith()});
  messages.settle("thread", detailWith(user("other", "unrelated")));
  assert.deepEqual(messages.list("thread"), [first, image]);
  messages.settle("thread", detailWith({id: "photo", type: "userMessage", content: [{type: "image", url: "data:image/png;base64,abc"}]}));
  assert.deepEqual(messages.list("thread"), [first]);
  assert.notEqual(first.key, second.key);
});

test("dispatcher requests settle by their durable request ID", () => {
  const messages = outgoing();
  const entry = messages.add("dispatcher", {text: "Route this", requestId: "request-1", detail: detailWith()});
  messages.accepted(entry);
  messages.settle("dispatcher", {thread: {turns: []}, dispatchRequests: [{request_id: "request-0"}]});
  assert.equal(messages.list("dispatcher").length, 1);
  messages.settle("dispatcher", {thread: {turns: []}, dispatchRequests: [{request_id: "request-1"}]});
  assert.deepEqual(messages.list("dispatcher"), []);
});

test("a rejected message stays visible as not sent until the next attempt", () => {
  const messages = outgoing();
  const entry = messages.add("thread", {text: "Deploy", detail: detailWith()});
  messages.rejected(entry, "Provider unavailable.");
  messages.settle("thread", detailWith(user("new", "Deploy")));
  assert.equal(messages.list("thread")[0].status, "failed");
  const timeline = new FakeElement("div");
  messages.update(document, timeline, "thread", detailWith());
  assert.match(timeline.text, /Not sent · Provider unavailable\./);
  const retry = messages.add("thread", {text: "Deploy", detail: detailWith()});
  assert.deepEqual(messages.list("thread"), [retry]);
});

test("updating in place replaces only outgoing nodes", () => {
  const messages = outgoing();
  const timeline = new FakeElement("div");
  const history = new FakeElement("article");
  timeline.append(history);
  const entry = messages.add("thread", {text: "First", images: 2, detail: detailWith()});
  messages.update(document, timeline, "thread", detailWith());
  assert.equal(timeline.children.length, 2);
  assert.match(timeline.text, /First 2 images Sending…/);
  messages.accepted(entry);
  messages.update(document, timeline, "thread", detailWith());
  assert.equal(timeline.children.length, 2);
  assert.equal(timeline.children[0], history);
  assert.match(timeline.text, /Sent/);
});

const acceptance = (requestId, message = "Correction", extra = {}) => ({
  threadId: "thread", requestId, turnId: "turn", message, imageCount: 0, afterItemId: "old", ...extra,
});

test("other windows render durable acceptance before a withheld provider item and reconcile once", () => {
  const messages = outgoing(), timeline = new FakeElement("div");
  const detail = detailWith(user("old", "Correction"));
  const record = acceptance("request-1");
  messages.confirm("thread", [record], detail);
  messages.update(document, timeline, "thread", detail);
  assert.match(timeline.text, /Correction Sent/);
  assert.equal(messages.list("thread").length, 1, "an older identical item is not the accepted input");
  detail.thread.turns[0].items.push(user("canonical", "Correction"));
  messages.update(document, timeline, "thread", detail);
  assert.equal(messages.list("thread").length, 0);
  messages.confirm("thread", [record], detail);
  assert.equal(messages.list("thread").length, 0, "repeated SSE and snapshots cannot recreate the echo");
});

test("a fresh window restores acceptance, including images, and canonical-before-receipt never duplicates", () => {
  const record = acceptance("image-request", "", {imageCount: 1});
  const detail = detailWith(user("old", "Earlier"));
  const messages = outgoing();
  messages.settle("thread", {...detail, acceptedMessages: [record]});
  assert.equal(messages.list("thread")[0].images, 1);
  detail.thread.turns[0].items.push({id: "image", type: "userMessage", content: [{type: "image", url: "data:image/png;base64,abc"}]});
  const reconnected = outgoing();
  reconnected.settle("thread", {...detail, acceptedMessages: [record]});
  assert.deepEqual(reconnected.list("thread"), []);
});

test("receipt identities reconcile repeated text, own echoes, and different turns independently", () => {
  const messages = outgoing(), detail = detailWith(user("old", "Correction"));
  const own = messages.add("thread", {text: "Correction", submissionId: "first", detail});
  messages.confirm("thread", [acceptance("first"), acceptance("second")], detail);
  assert.equal(messages.list("thread").length, 2);
  assert.equal(messages.list("thread")[0], own);
  detail.thread.turns.push({id: "other-turn", items: [user("unrelated", "Correction")]});
  messages.settle("thread", detail);
  assert.equal(messages.list("thread").length, 2);
  detail.thread.turns[0].items.push(user("first-copy", "Correction"));
  messages.settle("thread", detail);
  assert.equal(messages.list("thread").length, 1);
  messages.settle("thread", detail);
  assert.equal(messages.list("thread").length, 1);
  detail.thread.turns[0].items.push(user("second-copy", "Correction"));
  messages.settle("thread", detail);
  assert.equal(messages.list("thread").length, 0);
});

test("a late identical acceptance cannot consume an item settled before that receipt arrived", () => {
  const messages = outgoing(), detail = detailWith(user("old", "Correction"));
  const first = acceptance("first"), second = acceptance("second");
  messages.confirm("thread", [first]);
  detail.thread.turns[0].items.push(user("first-copy", "Correction"));
  messages.settle("thread", detail);
  assert.equal(messages.list("thread").length, 0);

  messages.confirm("thread", [second]);
  messages.settle("thread", detail);
  assert.deepEqual(messages.list("thread").map(entry => entry.submissionId), ["second"],
    "copy one cannot acknowledge the second input even though no echo was pending when its receipt arrived");
  messages.confirm("thread", [first, second]);
  messages.settle("thread", detail);
  assert.deepEqual(messages.list("thread").map(entry => entry.submissionId), ["second"]);

  detail.thread.turns[0].items.push(user("second-copy", "Correction"));
  messages.settle("thread", detail);
  assert.equal(messages.list("thread").length, 0);
  messages.confirm("thread", [first, second]);
  messages.settle("thread", detail);
  assert.equal(messages.list("thread").length, 0, "settled receipt replay cannot recreate either echo");
});

test("canonical consumption is isolated by both conversation and turn", () => {
  const messages = outgoing();
  for (const [threadId, turnId] of [["thread", "turn"], ["other-thread", "turn"], ["thread", "other-turn"]]) {
    const detail = {thread: {turns: [{id: turnId, items: [user("old", "Earlier"), user("same-item-id", "Correction")]}]}};
    messages.confirm(threadId, [acceptance(threadId + turnId, "Correction", {threadId, turnId})]);
    messages.settle(threadId, detail);
    assert.equal(messages.list(threadId).length, 0, `${threadId}/${turnId} has its own canonical item`);
  }
});

test("a sender echo settled through the gateway cannot return when its acceptance event arrives", () => {
  const messages = outgoing(), detail = detailWith(user("old", "Earlier"));
  messages.add("thread", {text: "Correction", submissionId: "first", detail});
  messages.transfers("thread", [{threadId: "thread", requestId: "first", message: "Correction",
    imageCount: 0, state: "committed", sequence: 1}], detail);
  detail.thread.turns[0].items.push(user("first-copy", "Correction"));
  messages.settle("thread", detail);
  assert.equal(messages.list("thread").length, 0);
  messages.confirm("thread", [acceptance("first"), acceptance("second")]);
  messages.settle("thread", detail);
  assert.deepEqual(messages.list("thread").map(entry => entry.submissionId), ["second"]);
});

test("conversation eviction releases settled reconciliation state and snapshots reconstruct it", () => {
  const messages = outgoing(), detail = detailWith(user("old", "Earlier"), user("first-copy", "Correction"));
  const first = acceptance("first"), second = acceptance("second");
  messages.settle("thread", {...detail, acceptedMessages: [first]});
  messages.release("thread");
  assert.equal(messages.consumedItems.has("thread"), false);
  assert.equal(messages.acceptedRequests.has("thread"), false);

  messages.settle("thread", {...detail, acceptedMessages: [first, second]});
  assert.deepEqual(messages.list("thread").map(entry => entry.submissionId), ["second"]);
  messages.release("thread");
  assert.equal(messages.consumedItems.has("thread"), true, "unresolved input retains its consumption evidence");
  detail.thread.turns[0].items.push(user("second-copy", "Correction"));
  messages.settle("thread", detail);
  messages.release("thread");
  assert.equal(messages.consumedItems.size, 0);
  assert.equal(messages.acceptedRequests.size, 0);
});

test("reconciliation state follows the bounded 64-conversation cache instead of accumulating unboundedly across visits", () => {
  const messages = outgoing();
  const c = {state: {outgoing: messages, conversations: new Map(), selected: null}};
  vm.createContext(c);
  vm.runInContext(source.slice(source.indexOf("function conversationEntry("), source.indexOf("function retainConversation(")), c);
  for (let index = 0; index < 80; index++) {
    const id = "conversation-" + index;
    c.state.selected = id;
    c.conversationEntry(id);
    messages.confirm(id, [acceptance("first", "Correction", {threadId: id})]);
    messages.settle(id, detailWith(user("old", "Earlier"), user("canonical", "Correction")));
    assert.ok(messages.consumedItems.size <= 64);
    assert.ok(messages.acceptedRequests.size <= 64);
  }
});

test("acceptance event routes to its conversation without changing provider history", () => {
  const messages = outgoing(), timeline = new FakeElement("div"), detail = detailWith(user("old", "Earlier"));
  const c = {state: {selected: "thread", timelineThread: "thread", detail, outgoing: messages,
      conversations: new Map([["thread", {detail, revision: 0}]])}, document, $: () => timeline,
    renderStatus() {}, scheduleDetail() { throw new Error("acceptance must not wait for a history read"); }};
  vm.createContext(c);
  vm.runInContext(source.slice(source.indexOf("function applyEvent("), source.indexOf("let listTimer,")), c);
  c.applyEvent({method: "browser/messageAccepted", params: acceptance("first")});
  assert.match(timeline.text, /Correction Sent/);
  assert.equal(detail.thread.turns[0].items.length, 1);
  c.applyEvent({method: "browser/messageAccepted", params: acceptance("other", "Different", {threadId: "other"})});
  assert.doesNotMatch(timeline.text, /Different/);
  assert.equal(messages.acceptedRequests.has("other"), false, "unopened stream conversations do not allocate reconciliation state");
});

test("receipt text remains literal and invalid or cross-thread projections are ignored", () => {
  const messages = outgoing(), timeline = new FakeElement("div");
  const detail = detailWith(user("old", "Earlier"));
  messages.confirm("thread", [acceptance("other", "private", {threadId: "other"}),
    acceptance("invalid", "invalid", {imageCount: -1}), acceptance("markup", "<img onerror='alert(1)'>")]);
  messages.update(document, timeline, "thread", detail);
  assert.equal(messages.list("thread").length, 1);
  assert.equal(timeline.children[0].children[0].textContent, "<img onerror='alert(1)'>");
  assert.equal(timeline.children[0].children[0].children.length, 0);
});

test("another window acceptance preserves a locally rejected draft", () => {
  const messages = outgoing();
  const failed = messages.add("thread", {text: "Not submitted", submissionId: "failed"});
  messages.rejected(failed, "Rejected");
  messages.confirm("thread", [acceptance("other-window")]);
  assert.equal(messages.list("thread").length, 2);
  assert.equal(messages.list("thread")[0], failed);
  assert.equal(failed.status, "failed");
});

function composer({running = false} = {}) {
  const elements = new Map();
  const storage = new Map();
  const context = {
    document, OutgoingMessages,
    DispatchUI: require("../plugins/agent-coord/scripts/agent_coord/web/dispatch.js"),
    sessionStorage: {getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key)},
    $: id => {
      if (!elements.has(id)) elements.set(id, id === "timeline" ? new FakeElement("div") : {});
      return elements.get(id);
    },
    state: {busy: false, selected: "one", sessions: [], closing: new Set(), commandFeedback: new Map(), drafts: new Map(),
      conversations: new Map(), timelineThread: "one", timelineScroll: {latest() { context.followed = true; }},
      detail: {running, activeTurn: running ? "turn-one" : null, thread: {turns: []},
        work_thread: {client: "claude", browser_session: true, attention: "now"}}},
    conversationEntry: id => ({detail: id === "one" ? context.state.detail : null}),
    renderSessionSettings() {}, threadGrouping: {status: () => ({label: "Idle"})},
    refreshDetail: async () => {}, refreshList: async () => {}, sessionPath: id => "sessions/" + id, showError() {},
  };
  vm.createContext(context);
  vm.runInContext(source.slice(source.indexOf("function isSessionDraft()"), source.indexOf("function modelValue(")), context);
  vm.runInContext(source.slice(source.indexOf("function renderStatus("), source.indexOf("function itemText(")), context);
  vm.runInContext(source.slice(source.indexOf("async function sendMessage("), source.indexOf('$("composer").onsubmit')), context);
  context.state.outgoing = new OutgoingMessages({itemText});
  context.$("message").value = "Ship the fix";
  return context;
}

for (const running of [false, true]) {
  test(`Enter shows the message before the request settles (${running ? "steering" : "new turn"})`, async () => {
    const c = composer({running});
    let accept;
    c.api = (path, body) => {
      assert.equal(path, "sessions/one/messages");
      assert.equal(body.message, "Ship the fix");
      // Synchronously visible, composer already cleared, nothing awaited yet.
      assert.match(c.$("timeline").text, /Ship the fix Sending…/);
      assert.equal(c.$("message").value, "");
      assert.equal(c.followed, true);
      return new Promise(resolve => { accept = resolve; });
    };
    const sending = c.sendMessage();
    assert.equal(typeof accept, "function", "the request starts without waiting for any other work");
    c.$("message").value = "Next thought";
    accept(running ? {turnId: "turn-one"} : {turn: {id: "turn-two"}});
    await sending;
    assert.match(c.$("timeline").text, /Ship the fix Sent/);
    assert.equal(c.$("message").value, "Next thought", "text typed while sending is kept");
  });
}

test("a rejected send is marked not sent and its text returns to the composer", async () => {
  const c = composer();
  c.api = async () => { throw Object.assign(new Error("Claude Code disconnected."), {status: 400}); };
  await assert.rejects(c.sendMessage(), /disconnected/);
  assert.match(c.$("timeline").text, /Ship the fix Not sent · Claude Code disconnected\./);
  assert.equal(c.$("message").value, "Ship the fix");
  assert.equal(c.state.sending.size, 0);
});

for (const error of [
  Object.assign(new Error("Provider acknowledgement lost."), {status: 409, code: "submission_uncertain"}),
  Object.assign(new Error("This submission has an unconfirmed outcome."), {status: 400}),
  new Error("Network connection lost."),
  Object.assign(new Error("Gateway unavailable."), {status: 502}),
]) {
  test(`uncertain input is not labelled unsent or offered as a new draft: ${error.message}`, async () => {
    const c = composer();
    let requests = 0;
    c.api = async () => { requests++; throw error; };
    await assert.rejects(c.sendMessage(), error);
    assert.equal(requests, 1);
    assert.match(c.$("timeline").text, /Ship the fix Delivery unconfirmed/);
    assert.doesNotMatch(c.$("timeline").text, /Not sent/);
    assert.equal(c.$("message").value, "");
    assert.equal(c.state.sending.size, 0);
    c.$("message").value = "Ship the fix";
    await assert.rejects(c.sendMessage(), error);
    assert.equal(c.state.outgoing.list("one").length, 1, "manual retry retains one echo and the original receipt identity");
    c.state.outgoing.confirm("one", [acceptance(c.state.outgoing.list("one")[0].submissionId,
      "Ship the fix", {threadId: "one", afterItemId: null})]);
    assert.equal(c.state.outgoing.list("one")[0].status, "sent", "a later durable receipt resolves uncertainty");
  });
}

test("a committed acceptance event resolves a lost HTTP response without replaying", async () => {
  const c = composer();
  let requests = 0;
  c.api = async (path, body) => {
    requests++;
    c.state.outgoing.confirm("one", [acceptance(body.requestId, body.message, {threadId: "one", afterItemId: null})]);
    throw new Error("Response disconnected.");
  };
  await c.sendMessage();
  assert.equal(requests, 1);
  assert.match(c.$("timeline").text, /Ship the fix Sent/);
  assert.equal(c.$("message").value, "");
});

test("acceptance for an evicted pending send still resolves a lost HTTP response", async () => {
  const c = composer();
  vm.runInContext(source.slice(source.indexOf("function conversationEntry("), source.indexOf("function retainConversation(")), c);
  vm.runInContext(source.slice(source.indexOf("function applyEvent("), source.indexOf("let listTimer,")), c);
  c.conversationEntry("one").detail = c.state.detail;
  let rejectResponse, submitted, requests = 0;
  c.api = (path, body) => {
    requests++;
    submitted = body;
    return new Promise((resolve, reject) => { rejectResponse = reject; });
  };
  const sending = c.sendMessage();
  c.state.maxCachedConversations = 4;
  for (let index = 0; index < 5; index++) {
    c.state.selected = "visited-" + index;
    c.conversationEntry(c.state.selected);
  }
  assert.equal(c.state.conversations.has("one"), false);
  assert.equal(c.state.outgoing.list("one").length, 1, "eviction retains the unresolved sender echo");
  c.$("message").value = "Draft in the selected conversation";
  c.applyEvent({method: "browser/messageAccepted", params: acceptance(submitted.requestId, submitted.message,
    {threadId: "one", afterItemId: null})});
  rejectResponse(new Error("Response disconnected after acceptance."));
  await assert.doesNotReject(sending);
  assert.equal(requests, 1);
  assert.equal(c.state.outgoing.list("one")[0].status, "sent");
  assert.equal(c.state.outgoing.list("one")[0].acceptance.requestId, submitted.requestId);
  assert.equal(c.state.drafts.has("one"), false, "accepted input is not restored as an unsent draft");
  assert.equal(c.$("message").value, "Draft in the selected conversation");
});

test("queued and command input keep their own displays", async () => {
  for (const [mode, text] of [["queue", "Later"], ["steer", "/compact"]]) {
    const c = composer({running: mode === "queue"});
    c.state.detail.thread.turns.push({id: "previous", status: "completed", items: []});
    c.$("message").value = text;
    c.api = async () => ({queued: true, command: mode === "steer" ? {message: "Compacted"} : null});
    await c.sendMessage(mode);
    assert.equal(c.$("timeline").children.length, 0, mode);
  }
});

test("compaction guards preserve the draft and send no request", async () => {
  // A running turn is not a guard: the server queues compaction until it ends.
  for (const [running, images, error] of [[true, [{name: "image"}], /Remove attached images/], [false, [], /Send a message/],
    [false, [{name: "image"}], /Remove attached images/]]) {
    const c = composer({running});
    c.$("message").value = "/compact";
    c.state.attachments = {snapshot: () => images};
    c.api = () => assert.fail("Unexpected submission");
    await assert.rejects(c.sendMessage("send"), error);
    assert.equal(c.$("message").value, "/compact");
  }
});

test("a message the runtime queued is withdrawn from the outgoing echoes", () => {
  const messages = outgoing();
  const kept = messages.add("thread", {text: "Earlier"});
  const queued = messages.add("thread", {text: "Wait for compaction"});
  messages.withdraw("thread", queued);
  assert.deepEqual(messages.list("thread"), [kept]);
  messages.withdraw("thread", queued);
  assert.deepEqual(messages.list("thread"), [kept]);
});
