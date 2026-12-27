"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const ChatImageAttachments = require("../plugins/agent-coord/scripts/agent_coord/web/image-attachments.js");
const TURN_WORK_SOURCE = require("node:fs").readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/turn-work.js"), "utf8");
const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");
const url = "data:image/png;base64,iVBORw0KGgo=";
const file = (name = "screenshot.png", extra = {}) => ({name, type: "image/png", size: 100, ...extra});

function element(tag, text, className) {
  return {tag, textContent: text, className, childNodes: [], hidden: false, dataset: {},
    append(...children) { this.childNodes.push(...children); },
    replaceChildren(...children) { this.childNodes = children.flatMap(child => child.tag === "fragment" ? child.childNodes : [child]); },
    setAttribute(name, value) { this[name] = value; }, querySelectorAll() { return []; },
    contains(target) { return target === this || this.childNodes.some(child => child.contains?.(target)); },
    classList: {toggle() {}}, scrollHeight: 100, scrollTop: 0, clientHeight: 100};
}
function setup(readFile = async () => url) {
  const elements = new Map(), listeners = new Map(), errors = [];
  const c = {selected: "one", enabled: true, changes: 0, errors, listeners,
    $: id => { if (!elements.has(id)) elements.set(id, element("div")); return elements.get(id); }};
  c.document = {createElement: element, createDocumentFragment: () => element("fragment"), getElementById: c.$,
    addEventListener(type, callback) { listeners.set(type, callback); }};
  c.attachments = new ChatImageAttachments({document: c.document, getThread: () => c.selected,
    canAttach: () => c.enabled, onChange: () => { c.changes++; }, onError: error => errors.push(error.message), readFile});
  return c;
}

test("dropped images stay in their original draft when reading finishes after switching threads", async () => {
  let finish;
  const c = setup(() => new Promise(resolve => { finish = resolve; }));
  const reading = c.attachments.add([file()]);
  assert.equal(c.attachments.pending(), true);
  await Promise.resolve();
  c.selected = "two";
  finish(url); await reading;
  assert.equal(c.attachments.items().length, 0);
  c.selected = "one";
  assert.equal(c.attachments.pending(), false);
  assert.equal(c.attachments.snapshot()[0].url, url);
  c.attachments.render();
  const card = c.$("image-attachments").childNodes[0];
  assert.equal(card.childNodes[0].src, url);
  assert.equal(card.childNodes[2]["aria-label"], "Remove screenshot.png");
  card.childNodes[2].onclick();
  assert.equal(c.attachments.items().length, 0);
});

test("validation rejects unsupported, empty and oversized files and bounds concurrent reads", async () => {
  const c = setup();
  await c.attachments.add([file("bad.svg", {type: "image/svg+xml"}), file("empty.png", {size: 0}), file("large.png", {size: 5 * 1024 * 1024 + 1})]);
  assert.equal(c.attachments.items().length, 0);
  assert.match(c.errors[0], /PNG, JPEG, WebP, or GIF/);
  assert.match(c.errors[0], /5 MiB/);
  await Promise.all([c.attachments.add([file(), file(), file()]), c.attachments.add([file(), file()])]);
  assert.equal(c.attachments.items().length, 4);
  assert.match(c.errors.at(-1), /at most 4/);
});

test("missing browser MIME types use extensions and read errors do not leave a pending attachment", async () => {
  const c = setup(async file => { if (file.name === "broken.png") throw new Error("Read failed"); return url; });
  await c.attachments.add([file("Screenshot.PNG", {type: ""}), file("broken.png")]);
  assert.equal(c.attachments.items().length, 1);
  assert.equal(c.attachments.snapshot()[0].url, url);
  assert.equal(c.attachments.pending(), false);
  assert.deepEqual(c.errors, ["Read failed"]);
});

test("browser-generated filenames from data URLs get a readable attachment name", async () => {
  const c = setup();
  await c.attachments.add([file("data".repeat(100))]);
  assert.equal(c.attachments.items()[0].name, "Image.png");
});

test("a successful send removes only its snapshot and preserves later attachments and other drafts", async () => {
  const c = setup();
  await c.attachments.add([file("old.png")]);
  const sent = c.attachments.snapshot();
  await c.attachments.add([file("new.png")]);
  c.selected = "two";
  await c.attachments.add([file("other.png")]);
  c.attachments.sent("one", sent);
  assert.deepEqual(c.attachments.items("one").map(x => x.name), ["new.png"]);
  assert.deepEqual(c.attachments.items("two").map(x => x.name), ["other.png"]);
});

test("file drops prevent browser navigation and attach only inside an enabled chat", async () => {
  const c = setup(); c.attachments.bind();
  let prevented = 0;
  const event = {target: c.$("conversation"), dataTransfer: {types: ["Files"], files: [file()]}, preventDefault() { prevented++; }};
  c.listeners.get("dragover")(event);
  assert.equal(event.dataTransfer.dropEffect, "copy");
  assert.equal(c.$("image-drop-hint").hidden, false);
  c.listeners.get("dragleave")({relatedTarget: null});
  assert.equal(c.$("image-drop-hint").hidden, true);
  c.listeners.get("drop")(event);
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(c.attachments.items().length, 1);
  assert.equal(c.$("image-drop-hint").hidden, true);
  c.enabled = false;
  c.listeners.get("drop")(event);
  c.enabled = true; event.target = element("outside");
  c.listeners.get("dragover")(event);
  assert.equal(event.dataTransfer.dropEffect, "none");
  c.listeners.get("drop")(event);
  assert.equal(c.attachments.items().length, 1);
  assert.equal(prevented, 5);
  c.listeners.get("drop")({dataTransfer: {types: ["text/plain"]}, preventDefault() { assert.fail("Text drop intercepted"); }});
});

function appSetup() {
  const c = setup();
  c.state = {selected: "one", sessions: [], closing: new Set(), commandFeedback: new Map(), drafts: new Map(), attachments: c.attachments,
    detail: {running: false, activeTurn: null, work_thread: {browser_session: true, attention: "now"}, thread: {turns: []}}};
  c.attachments.getThread = () => c.state.selected;
  Object.assign(c, {ChatImageAttachments, node: element, renderSessionSettings() {},
    threadGrouping: {status: () => ({label: "Idle"})}, messageMarkdown: {render: text => text},
    refreshDetail: async () => {}, refreshList: async () => {}, sessionPath: id => "sessions/" + id});
  const disclosureEntry = {};
  c.conversationEntry = () => disclosureEntry;
  const storage = new Map();
  c.DispatchUI = require("../plugins/agent-coord/scripts/agent_coord/web/dispatch.js");
  c.sessionStorage = {getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key)};
  vm.createContext(c);
  vm.runInContext(source.slice(source.indexOf("function isSessionDraft()"), source.indexOf("function modelValue(")), c);
  vm.runInContext(TURN_WORK_SOURCE, c);
  vm.runInContext(source.slice(source.indexOf("function renderStatus("), source.indexOf("function requestButton(")), c);
  vm.runInContext(source.slice(source.indexOf("async function sendMessage("), source.indexOf('$("composer").onsubmit')), c);
  vm.runInContext(source.slice(source.indexOf("function composerKeydown("), source.indexOf('$("message").onkeydown')), c);
  c.$("message").value = "";
  return c;
}

test("image-only send, steering, and queue use attachment inputs and clear successful drafts", async () => {
  for (const mode of ["send", "steer", "queue"]) {
    const c = appSetup();
    c.state.detail.running = mode !== "send"; c.state.detail.activeTurn = mode === "send" ? null : "active";
    await c.attachments.add([file()]);
    let called = false;
    c.api = async (path, body) => {
      called = true;
      assert.equal(path, "sessions/one/" + (mode === "queue" ? "queue" : "messages"));
      assert.equal(body.images[0].url, url);
      assert.equal(body.message, "");
      assert.equal(body.expectedTurnId, mode === "steer" ? "active" : undefined);
      return {};
    };
    await c.sendMessage(mode);
    assert.equal(called, true, mode);
    assert.equal(c.attachments.items().length, 0);
  }
});

test("failed sends keep images and text available for retry; reads block incomplete submissions", async () => {
  const c = appSetup(); await c.attachments.add([file()]);
  c.$("message").value = "Review this screenshot";
  c.api = async () => { throw new Error("Send failed"); };
  await assert.rejects(c.sendMessage(), /Send failed/);
  assert.equal(c.attachments.items().length, 1);
  assert.equal(c.$("message").value, "Review this screenshot");
  c.attachments.items()[0].url = null;
  c.api = async () => assert.fail("Partial draft sent");
  c.renderStatus();
  assert.equal(c.$("send").disabled, true);
  await c.sendMessage();
});

test("image-only Tab queues while running and preserves images added during the request", async () => {
  const c = appSetup(); await c.attachments.add([file("sent.png")]);
  c.state.detail.running = true; c.state.detail.activeTurn = "active";
  c.renderStatus();
  let operation, prevented = false;
  c.action = callback => { operation = callback(); };
  c.api = async () => { await c.attachments.add([file("next.png")]); return {}; };
  c.composerKeydown({key: "Tab", preventDefault() { prevented = true; }});
  await operation;
  assert.equal(prevented, true);
  assert.deepEqual(c.attachments.items().map(x => x.name), ["next.png"]);
});

test("history and queued messages render image thumbnails without loading remote or SVG URLs", () => {
  const c = appSetup();
  c.state.detail.thread.turns = [{items: [{type: "userMessage", content: [
    {type: "text", text: "Compare"}, {type: "image", url},
    {type: "image", url: "https://example.com/private.png"}, {type: "image", url: "data:image/svg+xml;base64,PHN2Zz4="},
  ]}]}];
  c.renderTimeline();
  const body = c.$("timeline").childNodes[0].childNodes[0];
  assert.match(body.textContent, /Compare/);
  const gallery = body.childNodes[0];
  assert.equal(gallery.childNodes.length, 1);
  assert.equal(gallery.childNodes[0].src, url);
  c.state.detail.queuedMessages = [{id: "q", message: "", images: [{name: "shot.png", url}], state: "queued"}];
  c.renderQueuedMessages();
  const queued = c.$("queued-messages").childNodes[1];
  assert.equal(queued.childNodes[1].childNodes[0].src, url);
});

test("saved images render from their conversation image route; other paths never load", () => {
  const c = appSetup();
  const reference = "/api/browser/conversations/thread%2F1/turns/turn-1/images/" + "a".repeat(64);
  c.state.detail.thread.turns = [{items: [{type: "userMessage", content: [
    {type: "text", text: "Compare"}, {type: "image", url: reference, mediaType: "image/jpeg", byteLength: 4000000},
    {type: "image", url: "/api/browser/conversations/x/turns/y/images/short"},
    {type: "image", url: "/api/browser/conversations/x/turns/y/images/" + "a".repeat(64) + "?redirect=https://example.com"},
    {type: "image", url: "/api/browser/config"},
  ]}]}];
  c.renderTimeline();
  const body = c.$("timeline").childNodes[0].childNodes[0];
  // Only the three rejected paths fall back to the textual placeholder.
  assert.equal(body.textContent, "Compare\n[Image]\n[Image]\n[Image]");
  const gallery = body.childNodes[0];
  assert.deepEqual(gallery.childNodes.map(image => [image.src, image.loading, image.decoding]), [[reference, "lazy", "async"]]);
  assert.equal(ChatImageAttachments.isImageReference(reference), true);
  assert.equal(ChatImageAttachments.isImageURL(reference), false, "a reference is never accepted as a new attachment");
});

test("mobile chooser reuses attachment validation, supports reselection, and ignores a stale thread", async () => {
  const c = setup(); c.attachments.bind();
  const picker = c.$("image-picker"), button = c.$("attach-image");
  let clicks = 0; picker.click = () => { clicks++; };
  button.onclick(); assert.equal(clicks, 1);
  picker.files = [file("photo.png")]; picker.value = "photo.png"; picker.onchange();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(c.attachments.snapshot()[0].name, "photo.png");
  assert.equal(picker.value, "");
  c.attachments.sent("one", c.attachments.snapshot());
  button.onclick(); picker.onchange();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(c.attachments.snapshot().length, 1);
  button.onclick(); c.selected = "two"; picker.onchange();
  assert.equal(c.attachments.items().length, 0);
  c.enabled = false; c.attachments.render(); button.onclick();
  assert.equal(button.disabled, true); assert.equal(clicks, 3);
});

test("an image read failure after draft promotion removes only that image from its new owner", async () => {
  let fail;
  const c = setup(() => new Promise((resolve, reject) => { fail = reject; }));
  const reading = c.attachments.add([file("pending.png")]); await Promise.resolve();
  c.attachments.move("one", "created");
  c.selected = "two";
  c.attachments.readFile = async () => url;
  await c.attachments.add([file("other.png")]);
  fail(new Error("Read failed")); await reading;
  assert.equal(c.attachments.pending("created"), false);
  assert.equal(c.attachments.items("created").length, 0);
  assert.equal(c.attachments.snapshot()[0].name, "other.png");
});

test("mobile Enter keeps native newline editing, desktop Enter submits, and IME never submits", () => {
  const c = appSetup(); let submitted = 0;
  c.$("composer").requestSubmit = () => submitted++;
  c.$("send").disabled = false;
  const enter = extra => { const event = {key: "Enter", preventDefault() { this.prevented = true; }, ...extra}; c.composerKeydown(event); return event; };
  c.matchMedia = query => ({matches: query === "(hover: none) and (pointer: coarse)"});
  assert.equal(enter().prevented, undefined); assert.equal(submitted, 0);
  c.matchMedia = () => ({matches: false});
  assert.equal(enter().prevented, true); assert.equal(submitted, 1);
  for (const extra of [{shiftKey: true}, {isComposing: true}, {keyCode: 229}]) assert.equal(enter(extra).prevented, undefined);
  c.state.slashCommands = {composing: true}; assert.equal(enter().prevented, undefined);
  assert.equal(submitted, 1);
});

test("a saved image that changes representation repaints the cached timeline", () => {
  const source = require("node:fs").readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");
  const c = {};
  vm.createContext(c);
  vm.runInContext(source.slice(source.indexOf("function sameConversation("), source.indexOf("async function select(")), c);
  const detail = image => ({work_thread: {client: "codex", browser_session: true}, thread: {turns: [{id: "turn", status: "completed",
    items: [{id: "user", type: "userMessage", content: [{type: "text", text: "Look"}, {type: "image", url: image}]}]}]}});
  const reference = "/api/browser/conversations/thread/turns/turn/images/" + "a".repeat(64);
  assert.equal(c.sameConversation(detail(url), detail(url)), true);
  assert.equal(c.sameConversation(detail(reference), detail(reference)), true);
  // A rollback restores inline data; an upgrade replaces it with a route.
  assert.equal(c.sameConversation(detail(reference), detail(url)), false);
  assert.equal(c.sameConversation(detail(url), detail(reference)), false);
  assert.equal(c.sameConversation(detail(reference), detail(reference.replace(/a{64}$/, "b".repeat(64)))), false);
});

test("snapshots that may address images never share a database with earlier clients", async () => {
  const source = require("node:fs").readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");
  const opened = [];
  const c = {state: {drafts: new Map()}, MAX_CACHED_CONVERSATIONS: 5, setTimeout, clearTimeout,
    indexedDB: {open(name) { opened.push(name); const request = {}; setImmediate(() => request.onerror?.()); return request; }}};
  vm.createContext(c);
  vm.runInContext(source.slice(source.indexOf("const persistentConversationCache = (() => {"), source.indexOf("window.HTMLPreview?.bind(")) +
    "\nthis.cache = persistentConversationCache;", c);
  assert.equal(await c.cache.loadDetail("thread"), null);
  // Earlier clients render only inline images and read "agent-coord-conversations".
  assert.deepEqual(opened, ["agent-coord-conversation-snapshots"]);
});

test("attachment review retains focus while reading and removes only the focused file", async () => {
  let finish;
  const c = setup(() => new Promise(resolve => { finish = resolve; }));
  const area = c.$("image-attachments"), editor = c.$("message");
  area.parentElement = {querySelector: () => editor};
  const focus = function () { c.document.activeElement = this; };
  editor.focus = focus;
  c.document.createElement = tag => ({...element(tag), focus});
  const store = c.attachments;
  store.onChange = () => store.render();
  const names = ["north", "south"].map(region => "report ".repeat(10) + region + " version".repeat(8) + ".png");
  const first = store.add([file(names[0])]);
  await Promise.resolve();
  const resolveFirst = finish;
  const second = store.add([file(names[1])]);
  await Promise.resolve();
  const buttons = () => area.childNodes.map(card => card.childNodes[2]);
  const [a, b] = buttons();
  assert.match(area.childNodes[0].childNodes[1].textContent, /north/);
  assert.match(area.childNodes[1].childNodes[1].textContent, /south/);
  assert.equal(b["aria-label"], "Remove " + names[1]);
  a.focus();
  finish(url); await second;
  assert.equal(buttons()[0], a);
  assert.equal(buttons()[1], b);
  a.onclick();
  assert.equal(c.document.activeElement, buttons()[0]);
  assert.deepEqual(store.snapshot().map(item => item.name), [names[1]]);
  buttons()[0].onclick();
  assert.equal(c.document.activeElement, editor);
  resolveFirst(url); await first;
  assert.equal(store.items().length, 0);
  assert.equal(c.document.activeElement, editor);
});

test("removal requires one visible press through release and accepts assistive clicks", async () => {
  for (const key of ["Enter", " "]) {
    const c = setup(), area = c.$("image-attachments");
    await c.attachments.add([file()]);
    c.attachments.render();
    const button = area.childNodes[0].childNodes[2];
    area.id = "image-attachments";
    c.document.activeElement = button;
    let visible = false, covered = false;
    c.document.elementFromPoint = (x, y) => !covered && x === 22 && y === 22 ? button : area;
    area.getBoundingClientRect = () => ({top: 0, bottom: 80, left: 0, right: 200});
    button.getBoundingClientRect = () => ({top: visible ? 0 : -60, bottom: visible ? 44 : -16, left: 0, right: 44});
    let clicks = 0;
    button.click = () => { clicks++; button.onclick(); };
    const event = {key, preventDefault() {}};
    button.onkeydown(event);
    visible = true;
    button.onkeydown({...event, repeat: true});
    button.onkeyup(event);
    button.onkeydown(event);
    visible = false;
    button.onkeyup(event);
    assert.equal(c.attachments.items().length, 1);
    visible = true;
    for (const [start, end] of [[-43, -43], [-43, 0], [0, -43]]) {
      let top = start;
      button.getBoundingClientRect = () => ({top, bottom: top + 44, left: 0, right: 44});
      button.onkeydown(event);
      top = end;
      button.onkeyup(event);
      assert.equal(c.attachments.items().length, 1, "one visible pixel cannot authorize removal");
    }
    button.getBoundingClientRect = () => ({top: 0, bottom: 44, left: 0, right: 44});
    button.onkeydown(event);
    covered = true;
    button.onkeyup(event);
    covered = false;
    button.onkeydown(event);
    c.document.activeElement = area;
    button.onkeyup(event);
    assert.equal(c.attachments.items().length, 1, "covered or unfocused release must cancel");
    c.document.activeElement = button;
    button.onkeydown(event);
    button.onkeydown({...event, repeat: true});
    assert.equal(c.attachments.items().length, 1);
    button.onkeyup(event);
    assert.equal(c.attachments.items().length, 0);
    assert.equal(clicks, 1);
    c.document.activeElement = null;
    await c.attachments.add([file()]);
    c.attachments.render();
    area.childNodes[0].childNodes[2].onclick({detail: 0});
    assert.equal(c.attachments.items().length, 0);
  }
});

test("the visible primary image tray keeps its adjacent editor label out of the scrollable tab order", () => {
  const read = name => fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/" + name), "utf8");
  const markup = read("index.html");
  assert.match(markup, /<section id="image-attachments"[^>]*><\/section>\s*<label id="message-label" class="sr-only" for="message">/);
  assert.match(read("image-attachments.css"),
    /#image-attachments:not\(\[hidden\]\)\s*\+\s*#message-label\.sr-only\s*\{[^}]*overflow:\s*clip;/);
});

test("primary image review keeps compact rows and legible filenames without changing split previews", async t => {
  let webkit;
  try { ({webkit} = require("../demo/node_modules/playwright")); }
  catch (error) {
    if (error.code !== "MODULE_NOT_FOUND") throw error;
    return t.skip("Playwright is optional");
  }
  const browser = await webkit.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({viewport: {width: 1160, height: 740}});
  await page.setContent('<section id="image-attachments" class="image-attachments"></section>');
  for (const name of ["tokens", "styles", "image-attachments"]) {
    await page.addStyleTag({path: require.resolve("../plugins/agent-coord/scripts/agent_coord/web/" + name + ".css")});
  }
  await page.addStyleTag({content: "body { display: block; }"});
  const tray = page.locator("section");
  await tray.evaluate(area => {
    for (const name of ["Regional review east.png", "Regional review west.png", "Regional overview.png"]) {
      const row = document.createElement("div");
      row.className = "image-attachment";
      row.innerHTML = '<span>Reading…</span><span></span><button type="button">×</button>';
      if (!area.childElementCount) {
        const image = document.createElement("img");
        image.src = document.createElement("canvas").toDataURL();
        row.firstChild.replaceWith(image);
      }
      row.children[1].textContent = name;
      area.append(row);
    }
  });
  const measure = width => tray.evaluate((area, width) => {
    area.style.width = width + "px";
    const [preview, caption, remove] = area.firstChild.children;
    return {height: area.offsetHeight, width: preview.offsetWidth, target: remove.offsetHeight,
      lines: Math.round(caption.offsetHeight / parseFloat(getComputedStyle(caption).lineHeight))};
  }, width);
  const laptop = await measure(542);
  assert.equal(laptop.target, 44);
  assert.equal(laptop.height, 152);
  const narrow = await measure(304);
  assert.equal(narrow.width, 64);
  assert.equal(narrow.lines, 1);
  assert.equal((await measure(374)).width, 80);
  assert.equal((await measure(726)).width, 112);
  const buttons = tray.locator("button");
  const markedRows = () => tray.evaluate(area => [...area.children].map(row =>
    getComputedStyle(row).outlineStyle !== "none"));
  const initial = await tray.boundingBox();
  assert.deepEqual(await markedRows(), [false, false, false]);
  await buttons.nth(1).focus();
  assert.deepEqual(await markedRows(), [false, true, false]);
  assert.equal(await buttons.nth(1).evaluate(button => getComputedStyle(button).outlineWidth), "2px");
  await buttons.last().hover();
  assert.deepEqual(await markedRows(), [false, true, false], "keyboard focus takes precedence");
  assert.deepEqual(await tray.boundingBox(), initial);
  await buttons.nth(1).evaluate(button => button.blur());
  if (await page.evaluate(() => matchMedia("(hover: hover) and (pointer: fine)").matches)) {
    assert.deepEqual(await markedRows(), [false, false, true]);
  }
  await page.mouse.move(0, 400);
  assert.deepEqual(await markedRows(), [false, false, false]);
  // Enlarged reading text can wrap onto two lines in a phone preview.
  await tray.evaluate(area => {
    area.style.setProperty("--text-sm", "24px");
    area.firstChild.firstChild.replaceWith(area.lastChild.firstChild.cloneNode(true));
  });
  const pending = await measure(304);
  await tray.evaluate(area => {
    const image = document.createElement("img");
    image.src = document.createElement("canvas").toDataURL();
    for (const row of area.children) row.firstChild.replaceWith(image.cloneNode());
  });
  assert.equal((await measure(304)).height, pending.height);
  await tray.evaluate(area => { area.removeAttribute("id"); area.classList.add("pane-image-attachments"); });
  assert.ok((await measure(542)).height > laptop.height);
  await buttons.first().focus();
  assert.deepEqual(await markedRows(), [false, false, false], "split styles stay unchanged");
});
