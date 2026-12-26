"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const source = require("node:fs").readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");

function composer(createdId = null) {
  const state = {selected: "new-session", newSessionDraft: {draftId: "local", createdId},
    detail: {session: {cwd: "/workspace", client: "claude"}, work_thread: {project_id: "project"}}};
  const editor = {value: "Next steps"}, cleared = [];
  const context = {state, $: () => editor, renderStatus() {}, ThreadInstructions: {normalized: binding => binding || {}},
    persistentConversationCache: {saveDraft: (id, text) => cleared.push([id, text])}};
  vm.createContext(context);
  for (const name of ["isSessionDraft", "composerDraftId", "composerScheduleRecipient"]) {
    const start = source.indexOf("function " + name + "(");
    vm.runInContext(source.slice(start, source.indexOf("\nfunction ", start)), context);
  }
  const start = source.indexOf("getDraft:", source.indexOf("state.schedules = new ScheduledPromptsUI"));
  const options = vm.runInContext("({" + source.slice(start, source.indexOf("});\n  state.mentions", start)) + "})", context);
  return {state, editor, cleared, ...options};
}

for (const recipient of [null, "created", "existing"]) {
  test("Schedule separates composer identity from recipient " + recipient, () => {
    const c = composer(recipient);
    if (recipient === "existing") c.state.selected = recipient;
    const draft = c.getDraft();
    assert.equal(draft.source, recipient);
    assert.equal(draft.settings.cwd, "/workspace");
    assert.equal(draft.settings.project_id, "project");
    c.onSaved(draft);
    assert.equal(c.editor.value, "");
    assert.deepEqual(c.cleared, [[c.state.selected, ""]]);
  });
}

test("Late schedule success preserves edits, other drafts and other conversations", () => {
  for (const change of [c => c.editor.value += " edited", c => c.state.newSessionDraft.draftId = "another",
    c => c.state.selected = "other", c => c.state.newSessionDraft.createdId = "created"]) {
    const c = composer(), draft = c.getDraft();
    change(c);
    c.onSaved(draft);
    assert.ok(c.editor.value);
    assert.deepEqual(c.cleared, []);
  }
});

test("Pending custom instructions still block scheduling", () => {
  const c = composer();
  c.state.newSessionDraft.binding = {system_instructions: "Check permissions"};
  assert.throws(c.getDraft, /without custom instructions/);
});

test("Escape lets the native Message options popover dismiss before collapsing chat", () => {
  let handler;
  const start = source.indexOf('document.addEventListener("keydown", event => {', source.indexOf("state.mobileChat = new MobileChat"));
  const document = {addEventListener: (_, fn) => handler = fn, querySelector: selector => selector.includes(":popover-open"),
    body: {classList: {contains: name => name === "chat-expanded"}}};
  vm.runInNewContext(source.slice(start, source.indexOf('  if (document.body.classList.contains("navigation-open"))', start)) + "});", {document});
  handler({key: "Escape", preventDefault: () => assert.fail("intercepted native dismissal")});
});

test("Open options follow a smaller, offset visual viewport and stop tracking on close", () => {
  const listeners = new Map();
  const viewport = {width: 1024, height: 768, offsetLeft: 0, offsetTop: 0,
    addEventListener: (name, fn) => listeners.set(name, fn),
    removeEventListener: name => listeners.delete(name)};
  const panel = {offsetWidth: 220, offsetHeight: 186, style: {}, matches: () => true,
    addEventListener: (name, fn) => listeners.set(name, fn)};
  const trigger = {getBoundingClientRect: () => ({top: 640, left: 810, right: 854}), setAttribute() {}};
  const composer = {getBoundingClientRect: () => ({left: 400, right: 940})};
  const editor = {value: "Draft", getBoundingClientRect: () => ({left: 416, top: 608})};
  let textWidth = 150, allocations = 0, measurements = 0;
  const canvas = {getContext: () => ({measureText() { measurements++; return {width: textWidth}; }})};
  const start = source.indexOf("function positionComposerTools(");
  const end = source.indexOf('$("composer-tools").addEventListener("click"', start);
  vm.runInNewContext(source.slice(start, end), {
    $: id => ({"composer-tools": panel, "composer-more": trigger, composer, message: editor})[id],
    document: {createElement() { allocations++; return canvas; }},
    getComputedStyle: () => ({getPropertyValue: () => "8px"}),
    window: {visualViewport: viewport, addEventListener() {}, removeEventListener() {}},
    ResizeObserver: class { observe() {} disconnect() {} },
  });
  listeners.get("toggle")({newState: "open", currentTarget: panel});
  assert.equal(panel.style.top, "446px");
  assert.equal(panel.style.left, "634px", "align the right edge to More");
  textWidth = 260;
  listeners.get("resize")();
  assert.equal(panel.style.left, "684px", "clear the text while staying inside the composer");
  assert.equal(panel.style.top, "446px");
  textWidth = 480;
  listeners.get("resize")();
  assert.equal(panel.style.left, "634px");
  assert.equal(panel.style.top, "414px", "clear the editor when a horizontal shift cannot fit");
  const work = [allocations, measurements];
  for (const value of ["x".repeat(100000), "two\nlines"]) {
    editor.value = value;
    textWidth = 1;
    for (let i = 0; i < 10; i++) {
      listeners.get("scroll")();
      listeners.get("resize")();
    }
    assert.deepEqual([allocations, measurements], work, "long and multiline drafts skip canvas work");
    assert.equal(panel.style.top, "414px");
  }
  Object.assign(viewport, {width: 320, height: 240, offsetTop: 20, offsetLeft: 60});
  listeners.get("resize")();
  assert.equal(panel.style.left, "152px");
  assert.equal(panel.style.top, "66px");
  listeners.get("beforetoggle")();
  assert.equal(listeners.has("resize"), false);
  assert.equal(listeners.has("scroll"), false);
});

let webkit;
try { ({webkit} = require("../demo/node_modules/playwright")); } catch { /* Optional browser dependency. */ }

test("mobile message options keep the Queue shortcut beside its label above the delivery note", {skip: !webkit}, async () => {
  const {readFileSync} = require("node:fs");
  const {resolve} = require("node:path");
  const web = resolve(__dirname, "../plugins/agent-coord/scripts/agent_coord/web");
  const browser = await webkit.launch();
  try {
    const page = await browser.newPage({viewport: {width: 844, height: 390}});
    const markup = readFileSync(resolve(web, "index.html"), "utf8")
      .replace(/<script\b[^>]*>[\s\S]*?<\/script>/g, "")
      .replace(/<link\b[^>]*>/g, "");
    await page.setContent(markup);
    await page.addStyleTag({path: resolve(web, "dist/app.css")});
    const geometry = await page.evaluate(() => {
      document.body.classList.add("mobile-chat");
      const sheet = document.getElementById("mobile-thread-sheet");
      const composer = document.getElementById("mobile-sheet-composer");
      composer.append(document.getElementById("composer-options"));
      const queue = document.getElementById("queue");
      queue.hidden = false;
      queue.dataset.sheetNote = "After this turn";
      sheet.showModal();
      const label = queue.firstElementChild.getBoundingClientRect();
      const key = queue.querySelector(".queue-key").getBoundingClientRect();
      return {labelTop: label.top, keyTop: key.top, keyWidth: key.width, height: queue.offsetHeight,
        note: getComputedStyle(queue, "::after").content};
    });
    assert.ok(geometry.keyWidth > 0);
    assert.ok(Math.abs(geometry.labelTop - geometry.keyTop) < 1, JSON.stringify(geometry));
    assert.ok(geometry.height >= 44);
    assert.match(geometry.note, /After this turn/);
  } finally {
    await browser.close();
  }
});
