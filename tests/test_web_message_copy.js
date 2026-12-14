"use strict";
// The quiet Copy icon beside a message's time copies the whole message without intercepting text selection.
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const {ResponseActions} = require("../plugins/agent-coord/scripts/agent_coord/web/response-actions.js");
const {render} = require("../plugins/agent-coord/scripts/agent_coord/web/markdown.js");
const WEB = "../plugins/agent-coord/scripts/agent_coord/web/";
const APP_SOURCE = fs.readFileSync(require.resolve(WEB + "app.js"), "utf8");
const TURN_WORK_SOURCE = fs.readFileSync(require.resolve(WEB + "turn-work.js"), "utf8");

// A small element model: enough structure for className selectors and node replacement.
function element(tag, text, className = "") {
  const self = {tag, textContent: text, className, dataset: {}, childNodes: [], attributes: {}, parent: null,
    append(...children) { for (const child of children) { child.parent = self; self.childNodes.push(child); } },
    replaceChildren(fragment) { self.childNodes = fragment ? [...fragment.childNodes] : []; },
    replaceWith(next) {
      const siblings = self.parent.childNodes; next.parent = self.parent;
      siblings[siblings.indexOf(self)] = next;
    },
    setAttribute(name, value) { self.attributes[name] = String(value); },
    getAttribute(name) { return self.attributes[name] ?? null; },
    // Supports ":scope > .a > .b" chains and a lone ".a" descendant search.
    querySelector(selector) {
      if (selector.startsWith(":scope")) {
        let current = [self];
        for (const part of selector.split(">").slice(1).map(value => value.trim().slice(1))) {
          current = current.flatMap(node => node.childNodes.filter(child => String(child.className).split(" ").includes(part)));
        }
        return current[0] || null;
      }
      return null;
    },
    querySelectorAll() { return []; },
    get outerHTML() { return JSON.stringify([tag, self.textContent, self.className, self.dateTime, self.hidden, self.title]); },
    scrollHeight: 100, scrollTop: 0, clientHeight: 100};
  return self;
}
const fakeDocument = {
  createElement: tag => element(tag),
  createElementNS: (_, tag) => element(tag),
  createDocumentFragment: () => element("fragment"),
};

function copier({clipboard} = {}) {
  const actions = Object.create(ResponseActions.prototype), errors = [], timers = [];
  let updates = 0;
  Object.assign(actions, {
    document: fakeDocument, status: {}, onError: (error, cause) => errors.push([error.message, cause?.message]),
    update() { updates++; },
    view: {navigator: clipboard ? {clipboard} : {}, getSelection: () => null,
      setTimeout: (run, delay) => { timers.push({run, delay}); return timers.length; }, clearTimeout() {}},
  });
  return {actions, errors, timers, updates: () => updates};
}

test("the Copy control is an accessible icon button that keeps the exact text it copies", () => {
  const button = ResponseActions.messageCopy(fakeDocument, "## Notes\n\n- **one**");
  assert.equal(button.tag, "button"); assert.equal(button.type, "button");
  assert.equal(button.className, "message-copy");
  assert.equal(button.getAttribute("aria-label"), "Copy message"); assert.equal(button.title, "Copy message");
  assert.equal(button.textContent, undefined, "no visible text joins a native selection");
  assert.deepEqual(button.childNodes.map(icon => [icon.tag, icon.dataset.icon, icon.getAttribute("aria-hidden")]),
    [["svg", "copy", "true"], ["svg", "copied", "true"]]);
  assert.equal(ResponseActions.messageText(button), "## Notes\n\n- **one**");
  assert.equal(ResponseActions.messageText(ResponseActions.messageCopy(fakeDocument, undefined)), "");
});

test("Copy writes the message, confirms briefly and announces the result", async () => {
  const written = [];
  const {actions, errors, timers} = copier({clipboard: {writeText: async text => { written.push(text); }}});
  const button = ResponseActions.messageCopy(fakeDocument, "**Result**\n\n```js\nconst x = 1;\n```");
  await actions.copyMessage(button);
  assert.deepEqual(written, ["**Result**\n\n```js\nconst x = 1;\n```"]);
  assert.equal(button.dataset.copied, ""); assert.equal(button.title, "Copied");
  assert.equal(actions.status.textContent, "Message copied.");
  assert.equal(button.dataset.copying, undefined); assert.equal(actions.copying, false);
  assert.deepEqual(errors, []);
  assert.equal(timers.at(-1).delay, ResponseActions.MESSAGE_COPIED_MS);
  timers.at(-1).run();
  assert.equal(button.dataset.copied, undefined); assert.equal(button.title, "Copy message");
});

test("Copy falls back to a selected buffer when the asynchronous clipboard is missing or refuses", async () => {
  for (const clipboard of [undefined, {writeText: async () => { throw new Error("NotAllowedError"); }}]) {
    const {actions, errors} = copier({clipboard}); const fallback = [];
    actions.copyFallback = text => fallback.push(text);
    const button = ResponseActions.messageCopy(fakeDocument, "Plain request");
    await actions.copyMessage(button);
    assert.deepEqual(fallback, ["Plain request"]);
    assert.equal(button.dataset.copied, ""); assert.deepEqual(errors, []);
  }
});

test("a failed Copy reports durably, shows no false confirmation and releases held paints", async () => {
  const {actions, errors, updates} = copier({clipboard: {writeText: async () => { throw new Error("Denied"); }}});
  actions.copyFallback = () => { throw new Error("Clipboard unavailable"); };
  const button = ResponseActions.messageCopy(fakeDocument, "Words");
  await actions.copyMessage(button);
  assert.deepEqual(errors, [[ResponseActions.MESSAGE_COPY_FAILED, "Clipboard unavailable"]]);
  assert.equal(button.dataset.copied, undefined); assert.equal(button.title, "Copy message");
  assert.equal(button.dataset.copying, undefined); assert.equal(actions.copying, false);
  assert.equal(updates(), 1, "a paint deferred during the copy runs afterwards");
});

test("a second activation during a pending Copy and an empty message write nothing", async () => {
  let release; const written = [];
  const {actions} = copier({clipboard: {writeText: text => { written.push(text); return new Promise(done => { release = done; }); }}});
  const button = ResponseActions.messageCopy(fakeDocument, "Once");
  const first = actions.copyMessage(button);
  assert.equal(actions.copying, true, "paints wait while the clipboard write is pending");
  await actions.copyMessage(button);
  release(); await first;
  assert.deepEqual(written, ["Once"]);
  await actions.copyMessage(ResponseActions.messageCopy(fakeDocument, ""));
  assert.deepEqual(written, ["Once"]);
});

test("timeline rows copy Markdown source or displayed words, and a reused row keeps its Copy while its time refreshes", () => {
  const timeline = element("div");
  const user = {type: "userMessage", timelineAt: 1793030400, content: [{text: "**literal** request"}]};
  const agent = {type: "agentMessage", timelineAt: 1793030460, text: "**Result**\n\n- one"};
  const turn = {id: "turn", items: [user, agent]}, entry = {};
  const context = {state: {selected: "thread", detail: {thread: {turns: [turn]}}}, $: () => timeline, node: element,
    document: fakeDocument, messageMarkdown: {render}, conversationEntry: () => entry,
    // The real Copy control and buffer; the commit's live-node reordering is covered in test_response_actions.js.
    ResponseActions: {messageCopy: ResponseActions.messageCopy, enhance: ResponseActions.enhance, buffer: ResponseActions.buffer,
      commit: (container, buffer) => container.replaceChildren(buffer)},
    ThreadMentions: {displayMessage: text => ({text: text.replace("**literal**", "Literal"), refs: []})}};
  context.globalThis = context;
  vm.createContext(context);
  vm.runInContext(TURN_WORK_SOURCE, context);
  vm.runInContext(APP_SOURCE.slice(APP_SOURCE.indexOf("function itemText("), APP_SOURCE.indexOf("function requestButton(")), context);
  vm.runInContext("renderTimeline()", context);
  const [request, response] = timeline.childNodes;
  const footerOf = message => message.childNodes.find(child => child.className === "message-footer");
  const parts = message => footerOf(message).childNodes.map(child => child.className);
  assert.deepEqual(parts(request), ["message-time", "message-copy"]);
  assert.deepEqual(parts(response), ["message-time", "message-copy"]);
  assert.equal(ResponseActions.messageText(footerOf(request).childNodes[1]), "Literal request");
  assert.equal(ResponseActions.messageText(footerOf(response).childNodes[1]), "**Result**\n\n- one");

  // A later message in the same minute hides the response's time; the row and its Copy stay.
  const copy = footerOf(response).childNodes[1];
  copy.dataset.copied = "";
  // The request moves into the response's minute; the response item itself is unchanged.
  user.timelineAt = 1793030470;
  vm.runInContext("renderTimeline()", context);
  assert.equal(timeline.childNodes[1], response, "the unchanged row is reused");
  assert.equal(footerOf(response).childNodes[1], copy, "the Copy control and its confirmation survive the refresh");
  assert.equal(footerOf(response).childNodes[0].hidden, true, "same-minute time is hidden");
  assert.equal(footerOf(response).childNodes.length, 2);
});

test("outgoing echoes place their delivery status beside Copy of the words being sent", () => {
  const start = APP_SOURCE.indexOf("class OutgoingMessages {");
  const end = APP_SOURCE.indexOf("\n}\n", start) + 2;
  const context = {ResponseActions}; context.globalThis = context;
  vm.createContext(context);
  vm.runInContext(APP_SOURCE.slice(start, end) + "\nglobalThis.OutgoingMessages = OutgoingMessages;", context);
  const messages = Object.create(context.OutgoingMessages.prototype);
  const message = messages.node(fakeDocument, {key: "k", status: "failed", error: "Offline", text: "Please retry this"});
  const footer = message.childNodes[1];
  assert.equal(footer.className, "message-footer");
  assert.equal(footer.childNodes[0].className, "message-time outgoing-status");
  assert.equal(footer.childNodes[0].getAttribute("role"), "status");
  assert.equal(footer.childNodes[0].textContent, "Not sent · Offline");
  assert.equal(ResponseActions.messageText(footer.childNodes[1]), "Please retry this");
});
