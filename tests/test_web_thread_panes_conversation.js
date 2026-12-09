"use strict";
// Split-pane conversations: grouped turn work, on-demand deferred work, and
// image attachments (button, clipboard, drop) that share the primary composer's
// validation and per-thread drafts.
const test = require("node:test");
const assert = require("node:assert/strict");
const ChatImageAttachments = require("../plugins/agent-coord/scripts/agent_coord/web/image-attachments.js");
require("../plugins/agent-coord/scripts/agent_coord/web/turn-work.js");
const {createPaneConversation} = require("../plugins/agent-coord/scripts/agent_coord/web/thread-panes.js");

function makeDocument() {
  const docListeners = new Map();
  function makeNode(tag) {
    const listeners = new Map();
    const node = {
      tagName: tag, hidden: false, disabled: false, open: false, value: "", textContent: "", title: "",
      scrollTop: 0, scrollHeight: 400, clientHeight: 200, children: [], parentNode: null,
      dataset: {}, attributes: {}, style: {}, clicks: 0,
      set className(value) { this._classes = new Set(String(value || "").split(/\s+/).filter(Boolean)); },
      get className() { return [...this._classes].join(" "); },
      classList: {
        add: (...names) => names.forEach(name => node._classes.add(name)),
        remove: (...names) => names.forEach(name => node._classes.delete(name)),
        toggle(name, on) { if (on ?? !node._classes.has(name)) node._classes.add(name); else node._classes.delete(name); },
        contains: name => node._classes.has(name),
      },
      append(...kids) {
        for (const kid of kids) {
          if (kid.parentNode) kid.parentNode.children = kid.parentNode.children.filter(child => child !== kid);
          kid.parentNode = this; this.children.push(kid);
        }
      },
      replaceChildren(...kids) { for (const kid of this.children) kid.parentNode = null; this.children = []; this.append(...kids); },
      contains(other) { for (let current = other; current; current = current.parentNode) if (current === this) return true; return false; },
      setAttribute(name, value) { this.attributes[name] = String(value); },
      getAttribute(name) { return this.attributes[name]; },
      addEventListener(type, fn) { if (!listeners.has(type)) listeners.set(type, []); listeners.get(type).push(fn); },
      dispatch(type, event = {}) { for (const fn of listeners.get(type) || []) fn({target: this, ...event}); },
      click() { this.clicks++; },
      focus() {}, scrollIntoView() {},
      matches(selector) {
        if (selector.startsWith(".")) return node._classes.has(selector.slice(1));
        return this.tagName === selector;
      },
      querySelectorAll(selector) {
        const found = [];
        for (const child of this.children) { if (child.matches(selector)) found.push(child); found.push(...child.querySelectorAll(selector)); }
        return found;
      },
      querySelector(selector) { return this.querySelectorAll(selector)[0] || null; },
    };
    node._classes = new Set();
    return node;
  }
  return {
    createElement: makeNode,
    hasFocus: () => true,
    querySelector: () => null,
    getElementById: () => null,
    addEventListener(type, fn) { if (!docListeners.has(type)) docListeners.set(type, []); docListeners.get(type).push(fn); },
    fire(type, event) { for (const fn of docListeners.get(type) || []) fn(event); },
  };
}

const flush = () => new Promise(resolve => setImmediate(resolve));
const png = (name = "screen.png", size = 1024) => ({name, type: "image/png", size});
const text = node => [node.textContent, ...node.children.map(text)].join(" ");

function setup({turns = [], fullTurns = {}, failSend = false} = {}) {
  const document = makeDocument(), calls = [], errors = [];
  const attachments = new ChatImageAttachments({document, getThread: () => "primary", canAttach: () => true,
    onChange() {}, onError: error => errors.push(error), readFile: file => Promise.resolve("data:" + file.type + ";base64,QUJD")});
  const state = {attachments, drafts: new Map(), conversations: new Map()};
  const api = async (path, body) => {
    calls.push({path, body});
    if (path.endsWith("/open")) return {work_thread: {thread_id: "a", browser_session: true}, recent_turns: structuredClone(turns), running: false};
    const full = path.match(/\/turns\/([^/]+)\/full$/);
    if (full) {
      const result = fullTurns[decodeURIComponent(full[1])];
      if (result instanceof Error) throw result;
      return {turn: result};
    }
    if (path.endsWith("/messages") && failSend) throw new Error("Offline");
    return {ok: true};
  };
  const drafts = [];
  const pane = createPaneConversation({id: "a", thread: {thread_id: "a", title: "A", browser_session: true}, document, state, api,
    onDraft: draft => drafts.push(draft), onError: error => errors.push(error)});
  const find = selector => pane.element.querySelector(selector);
  return {document, pane, state, attachments, calls, errors, drafts, find,
    timeline: () => find(".pane-timeline"), composer: () => find(".pane-composer")};
}

test("finished turns group reasoning and tool calls into one work drawer; running work stays visible", async () => {
  const turns = [
    {id: "t1", status: "completed", items: [
      {id: "u1", type: "userMessage", content: [{type: "text", text: "Fix it"}]},
      {id: "r1", type: "reasoning", summary: ["Inspecting the pane"]},
      {id: "c1", type: "commandExecution", command: "/bin/zsh -lc 'rg createPane'", aggregatedOutput: "thread-panes.js", status: "completed"},
      {id: "m1", type: "agentMessage", text: "Found it."},
      {id: "f1", type: "fileChange", changes: [{path: "thread-panes.js", diff: "+fix"}], status: "completed"},
      {id: "m2", type: "agentMessage", text: "Fixed."},
    ]},
    {id: "t2", status: "inProgress", items: [
      {id: "u2", type: "userMessage", content: [{type: "text", text: "Again"}]},
      {id: "c2", type: "commandExecution", command: "make test", status: "inProgress"},
    ]},
  ];
  const c = setup({turns});
  await flush();
  const top = c.timeline().children;
  assert.deepEqual(top.map(node => node.tagName + "." + node.className), [
    "article.message user", "details.turn-work", "article.message agent", "article.message agent",
    "article.message user", "details.tool"]);
  const drawer = top[1];
  assert.equal(drawer.dataset.id, "turn-work:t1");
  assert.equal(drawer.dataset.status, "completed");
  assert.match(text(drawer.children[0]), /Tool calls · 2/);
  assert.match(text(drawer.children[0]), /✓/);
  const rows = drawer.children.slice(1);
  assert.deepEqual(rows.map(row => row.dataset.id), ["r1", "c1", "f1"]);
  assert.match(text(rows[0]), /Thinking/);
  assert.match(text(rows[1]), /Terminal \(cmd: \/bin\/zsh\)/);
  assert.match(text(rows[1]), /thread-panes\.js/);
  assert.match(text(rows[2]), /File changes/);
  // Nothing renders a bare item type such as "reasoning" or "commandExecution".
  assert.doesNotMatch(top.map(node => node.children[0] ? text(node.children[0]) : "").join(" "), /\breasoning\b|commandExecution/);
  assert.match(text(top[5]), /Terminal/);

  // The drawer's expansion survives a re-render.
  drawer.open = true;
  await c.pane.api.refresh();
  assert.equal(c.timeline().children[1].open, true);
});

test("deferred turn work hydrates from /full when its drawer opens and is reused after refresh", async () => {
  const turns = [{id: "t9", status: "completed", items: [
    {id: "u9", type: "userMessage", content: [{type: "text", text: "Deploy"}]},
    {id: "d9", type: "deferredTurnWork", toolCallCount: 2, workItemCount: 3, unknownToolCount: 0},
    {id: "m9", type: "agentMessage", text: "Deployed."},
  ]}];
  const fullTurns = {t9: {id: "t9", status: "completed", items: [
    {id: "u9", type: "userMessage", content: [{type: "text", text: "Deploy"}]},
    {id: "r9", type: "reasoning", summary: ["Plan the deploy"]},
    {id: "c9", type: "commandExecution", command: "make deploy", aggregatedOutput: "ok", status: "completed"},
    {id: "x9", type: "mcpToolCall", tool: "Read", arguments: {path: "a"}, status: "completed"},
    {id: "m9", type: "agentMessage", text: "Deployed."},
  ]}};
  const c = setup({turns, fullTurns});
  await flush();
  let drawer = c.timeline().children[1];
  assert.equal(drawer.className, "turn-work");
  assert.match(text(drawer), /Tool calls · 2/);
  assert.match(text(drawer), /Loading tool calls…/);
  assert.equal(c.calls.filter(call => call.path.endsWith("/full")).length, 0, "collapsed drawers load nothing");

  drawer.open = true;
  drawer.dispatch("toggle");
  await flush(); await flush();
  assert.deepEqual(c.calls.filter(call => call.path.endsWith("/full")).map(call => call.path), ["sessions/a/turns/t9/full"]);
  drawer = c.timeline().children[1];
  assert.equal(drawer.open, true);
  assert.deepEqual(drawer.children.slice(1).map(row => row.dataset.id), ["r9", "c9", "x9"]);
  assert.match(text(drawer.children[0]), /Tool calls · 2/, "the loaded drawer counts its loaded tool calls");

  // A refreshed read returns the placeholder again; the loaded work is reused.
  await c.pane.api.refresh();
  drawer = c.timeline().children[1];
  assert.deepEqual(drawer.children.slice(1).map(row => row.dataset.id), ["r9", "c9", "x9"]);
  assert.equal(c.calls.filter(call => call.path.endsWith("/full")).length, 1);
  assert.equal(c.state.conversations.size, 0);
});

test("a failed deferred-work load shows the error and retries", async () => {
  const turns = [{id: "t5", status: "failed", items: [{id: "d5", type: "deferredTurnWork", toolCallCount: 1, unknownToolCount: 1}]}];
  const fullTurns = {t5: new Error("Runtime unavailable")};
  const c = setup({turns, fullTurns});
  await flush();
  let drawer = c.timeline().children[0];
  assert.equal(drawer.dataset.status, "failed");
  assert.match(text(drawer.children[0]), /Tool calls · 1/);
  assert.equal(drawer.children[0].querySelector(".work-state").title, "Turn failed · 1 tool outcome unknown");
  drawer.open = true; drawer.dispatch("toggle");
  await flush(); await flush();
  drawer = c.timeline().children[0];
  assert.match(text(drawer), /Runtime unavailable/);
  const retry = drawer.querySelector(".tool-complete");
  assert.equal(retry.textContent, "Retry");
  fullTurns.t5 = {id: "t5", status: "failed", items: [{id: "c5", type: "commandExecution", command: "deploy", status: "unknown"}]};
  retry.onclick();
  await flush(); await flush();
  drawer = c.timeline().children[0];
  assert.deepEqual(drawer.children.slice(1).map(row => row.dataset.id), ["c5"]);
  assert.match(text(drawer.children[1]), /Outcome unknown/);
  assert.equal(c.calls.filter(call => call.path.endsWith("/full")).length, 2);
});

test("the + button opens an image picker whose files attach with shared validation and previews", async () => {
  const c = setup();
  await flush();
  const button = c.find(".pane-attach"), picker = c.find(".pane-image-picker");
  assert.equal(button.hidden, false);
  assert.equal(button.disabled, false);
  assert.equal(picker.type, "file");
  assert.equal(picker.accept, "image/png,image/jpeg,image/webp,image/gif");
  assert.equal(picker.multiple, true);
  assert.equal(picker.hidden, true);
  button.onclick();
  assert.equal(picker.clicks, 1);
  picker.files = [png("one.png"), {name: "notes.pdf", type: "application/pdf", size: 10}, {name: "huge.png", type: "image/png", size: 6 * 1024 * 1024}];
  picker.onchange();
  await flush(); await flush();
  assert.deepEqual(c.attachments.items("a").map(item => item.name), ["one.png"]);
  assert.equal(c.attachments.items("primary").length, 0, "pane images never land in the primary draft");
  assert.match(c.errors.map(error => error.message).join("\n"), /notes\.pdf: choose a PNG, JPEG, WebP, or GIF image/);
  assert.match(c.errors.map(error => error.message).join("\n"), /huge\.png: images must be nonempty and at most 5 MiB/);
  const area = c.find(".pane-image-attachments");
  assert.equal(area.hidden, false);
  assert.equal(area.children.length, 1);
  assert.equal(area.children[0].querySelector("img").src, "data:image/png;base64,QUJD");
  assert.equal(c.drafts.at(-1).images.length, 1, "the draft observer receives image changes");

  // Remove control.
  area.children[0].querySelector("button").onclick();
  assert.equal(c.attachments.items("a").length, 0);
  assert.equal(area.hidden, true);

  // At most four images.
  picker.files = [png("1.png"), png("2.png"), png("3.png"), png("4.png"), png("5.png")];
  button.onclick(); picker.onchange();
  await flush(); await flush();
  assert.equal(c.attachments.items("a").length, 4);
  assert.match(c.errors.at(-1).message, /Attach at most 4 images per message/);
});

test("pasting an image attaches it, while pasted text stays text", async () => {
  const c = setup();
  await flush();
  const input = c.find(".pane-message");
  let prevented = 0;
  input.dispatch("paste", {clipboardData: {getData: () => "", files: [png("clip.png")], items: []}, preventDefault() { prevented++; }});
  await flush(); await flush();
  assert.equal(prevented, 1);
  assert.deepEqual(c.attachments.items("a").map(item => item.name), ["clip.png"]);
  // Items-only clipboards (some browsers) also attach.
  input.dispatch("paste", {clipboardData: {getData: () => "", files: [], items: [{kind: "file", getAsFile: () => png("item.png")}]}, preventDefault() { prevented++; }});
  await flush(); await flush();
  assert.equal(c.attachments.items("a").length, 2);
  // Text with a rendered image (spreadsheets) is a text paste.
  input.dispatch("paste", {clipboardData: {getData: type => type === "text/plain" ? "A1\tB1" : "", files: [png("cells.png")]},
    preventDefault() { assert.fail("text paste intercepted"); }});
  assert.equal(c.attachments.items("a").length, 2);
});

test("dropping images on the pane highlights it and attaches only to that pane's thread", async () => {
  const c = setup();
  const other = createPaneConversation({id: "b", thread: {thread_id: "b", browser_session: true}, document: c.document, state: c.state,
    api: async path => path.endsWith("/open") ? {work_thread: {thread_id: "b", browser_session: true}, recent_turns: []} : {}});
  await flush();
  const hint = c.find(".pane-drop-hint"), target = c.find(".pane-timeline");
  assert.equal(hint.hidden, true);
  let prevented = 0;
  const event = {target, dataTransfer: {types: ["Files"], files: [png("drop.png")]}, preventDefault() { prevented++; }};
  c.document.fire("dragover", event);
  assert.equal(event.dataTransfer.dropEffect, "copy");
  assert.equal(hint.hidden, false);
  assert.ok(c.pane.element.classList.contains("image-drag-over"));
  assert.equal(other.element.querySelector(".pane-drop-hint").hidden, true);
  c.document.fire("drop", event);
  await flush(); await flush();
  assert.equal(hint.hidden, true);
  assert.deepEqual(c.attachments.items("a").map(item => item.name), ["drop.png"]);
  assert.equal(c.attachments.items("b").length, 0);
  // A drop outside every composer is blocked from navigating but attaches nothing.
  const outside = {target: c.document.createElement("div"), dataTransfer: {types: ["Files"], files: [png()]}, preventDefault() { prevented++; }};
  c.document.fire("dragover", outside);
  assert.equal(outside.dataTransfer.dropEffect, "none");
  c.document.fire("drop", outside);
  assert.equal(c.attachments.items("a").length, 1);
  assert.equal(prevented, 4);
});

test("sending from a pane submits its images, clears the draft, and restores it when the send fails", async () => {
  const c = setup();
  await flush();
  const input = c.find(".pane-message"), send = c.find(".pane-send");
  assert.equal(send.disabled, true);
  await c.attachments.add([png("shot.png")], "a", () => true);
  await flush();
  assert.equal(send.disabled, false, "an image alone can be sent");
  input.value = "See screenshot";
  input.dispatch("input");
  c.composer().onsubmit({preventDefault() {}});
  assert.equal(c.attachments.items("a").length, 0, "the composer clears immediately");
  await flush(); await flush();
  const sent = c.calls.find(call => call.path === "sessions/a/messages");
  assert.equal(sent.body.message, "See screenshot");
  assert.deepEqual(sent.body.images, [{name: "shot.png", url: "data:image/png;base64,QUJD"}]);
  assert.equal(c.find(".pane-image-attachments").hidden, true);

  const failing = setup({failSend: true});
  await flush();
  await failing.attachments.add([png("keep.png")], "a", () => true);
  failing.find(".pane-message").value = "Retry me";
  failing.composer().onsubmit({preventDefault() {}});
  await flush(); await flush();
  assert.deepEqual(failing.attachments.items("a").map(item => item.name), ["keep.png"]);
  assert.equal(failing.find(".pane-message").value, "Retry me");
  assert.equal(failing.find(".pane-image-attachments").hidden, false);
  assert.match(failing.errors.at(-1).message, /Offline/);
});

test("an unread image blocks sending until it finishes reading", async () => {
  const c = setup();
  await flush();
  let finish;
  c.attachments.readFile = () => new Promise(resolve => { finish = resolve; });
  const reading = c.attachments.add([png("slow.png")], "a", () => true);
  await flush();
  c.find(".pane-message").value = "with image";
  c.find(".pane-message").dispatch("input");
  assert.equal(c.find(".pane-send").disabled, true);
  assert.equal(c.pane.api.canTransfer(), false);
  c.composer().onsubmit({preventDefault() {}});
  assert.equal(c.calls.filter(call => call.path.endsWith("/messages")).length, 0);
  finish("data:image/png;base64,QUJD");
  await reading; await flush();
  assert.equal(c.find(".pane-send").disabled, false);
});

test("pane drafts keep text, mentions and images across pane switches", async () => {
  const c = setup();
  await flush();
  await c.attachments.add([png("keep.png")], "a", () => true);
  c.find(".pane-message").value = "Draft text";
  c.find(".pane-message").dispatch("input");
  const draft = c.pane.api.exportDraft();
  assert.equal(draft.text, "Draft text");
  assert.deepEqual(draft.images.map(item => item.name), ["keep.png"]);

  // Moving the conversation to another pane restores the same draft.
  const moved = createPaneConversation({id: "a", thread: {thread_id: "a", browser_session: true}, document: c.document, state: c.state,
    api: async path => path.endsWith("/open") ? {work_thread: {thread_id: "a", browser_session: true}, recent_turns: []} : {}});
  await flush();
  moved.api.restoreDraft({...draft, images: []});
  assert.equal(c.attachments.items("a").length, 0);
  moved.api.restoreDraft(draft);
  assert.equal(moved.input.value, "Draft text");
  assert.deepEqual(c.attachments.items("a").map(item => item.name), ["keep.png"]);
  assert.equal(moved.element.querySelector(".pane-image-attachments").children.length, 1);
  assert.equal(c.state.drafts.get("a"), "Draft text");

  // A discarded pane stops accepting drops.
  moved.api.destroy();
  const event = {target: moved.element.querySelector(".pane-timeline"), dataTransfer: {types: ["Files"], files: [png("late.png")]}, preventDefault() {}};
  c.document.fire("dragover", event);
  assert.equal(event.dataTransfer.dropEffect, "none");
  assert.equal(moved.element.querySelector(".pane-drop-hint").hidden, true);
});

test("read-only panes hide the composer and refuse attachments", async () => {
  const document = makeDocument(), errors = [];
  const attachments = new ChatImageAttachments({document, getThread: () => "x", canAttach: () => true, onChange() {}, onError: e => errors.push(e)});
  const pane = createPaneConversation({id: "r", thread: {thread_id: "r", browser_session: false}, document,
    state: {attachments, drafts: new Map(), conversations: new Map()},
    api: async path => path.endsWith("/open") ? {work_thread: {thread_id: "r", browser_session: false}, recent_turns: []} : {}});
  await flush();
  assert.equal(pane.element.querySelector(".pane-composer").hidden, true);
  assert.equal(pane.element.querySelector(".pane-attach").disabled, true);
  const event = {target: pane.element.querySelector(".pane-timeline"), dataTransfer: {types: ["Files"], files: [png()]}, preventDefault() {}};
  document.fire("dragover", event);
  assert.equal(event.dataTransfer.dropEffect, "none");
  document.fire("drop", event);
  await flush();
  assert.equal(attachments.items("r").length, 0);
});
