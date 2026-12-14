"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {MessageActions} = require("../plugins/agent-coord/scripts/agent_coord/web/message-actions.js");
const {ResponseActions} = require("../plugins/agent-coord/scripts/agent_coord/web/response-actions.js");

/* A small DOM: enough tree, selector matching and event routing for the long-press controller. */
function matchesCompound(element, compound) {
  const match = /^([a-z]+)?((?:\.[\w-]+)*)((?:\[[^\]]+\])*)$/.exec(compound.trim());
  if (!match) throw new Error("Unsupported selector " + compound);
  const [, tag, classes, attributes] = match;
  if (tag && element.tagName !== tag) return false;
  for (const name of classes.split(".").filter(Boolean)) if (!element.classList.contains(name)) return false;
  for (const [, key, value] of attributes.matchAll(/\[([\w-]+)(?:=([\w-]+))?\]/g)) {
    if (!(key in element.attributes)) return false;
    if (value !== undefined && element.attributes[key] !== value) return false;
  }
  return true;
}
class Element {
  constructor(document, tag) {
    Object.assign(this, {ownerDocument: document, tagName: tag, nodeType: 1, children: [], parentElement: null,
      attributes: {}, dataset: {}, style: {}, listeners: {}, textContent: "", disabled: false, rect: {width: 160, height: 88}}); // drift-ok: fake layout box for the menu placement tests
    const names = new Set();
    this.classList = {add: name => names.add(name), remove: name => names.delete(name), contains: name => names.has(name)};
  }
  set className(value) { for (const name of value.split(" ").filter(Boolean)) this.classList.add(name); }
  append(...children) { for (const child of children) { child.remove(); child.parentElement = this; this.children.push(child); } }
  remove() {
    if (!this.parentElement) return;
    this.parentElement.children = this.parentElement.children.filter(child => child !== this);
    this.parentElement = null;
  }
  get isConnected() { let node = this; while (node.parentElement) node = node.parentElement; return node === this.ownerDocument.root; }
  setAttribute(key, value) { this.attributes[key] = String(value); }
  getAttribute(key) { return this.attributes[key] ?? null; }
  matches(selector) { return selector.split(",").some(part => matchesCompound(this, part)); }
  closest(selector) { for (let node = this; node; node = node.parentElement) if (node.matches(selector)) return node; return null; }
  contains(other) { for (let node = other; node; node = node.parentElement) if (node === this) return true; return false; }
  all() { return this.children.flatMap(child => [child, ...child.all()]); }
  querySelectorAll(selector) {
    if (selector.startsWith(":scope > ")) return this.children.filter(child => child.matches(selector.slice(9)));
    return this.all().filter(node => node.matches(selector));
  }
  querySelector(selector) { return this.querySelectorAll(selector)[0] || null; }
  addEventListener(type, listener) { (this.listeners[type] ||= []).push(listener); }
  fire(type, event) { for (const listener of this.listeners[type] || []) listener(event); }
  focus() { this.ownerDocument.activeElement = this; }
  getBoundingClientRect() { return this.rect; }
}
function setup({clipboard = "accept", execCommand = true, viewport = null, width = 1024, height = 768} = {}) {
  let clock = 0, timerId = 0;
  const timers = new Map(), errors = [], copies = [], closes = [];
  const selection = {isCollapsed: true, anchorNode: null, focusNode: null, rangeCount: 0, ranges: [],
    removeAllRanges() { this.ranges = []; this.rangeCount = 0; },
    addRange(range) { this.ranges.push(range); this.rangeCount = this.ranges.length; },
    getRangeAt(index) { return this.ranges[index]; }};
  const document = {listeners: [], activeElement: null, commands: [],
    createElement: tag => new Element(document, tag),
    createRange: () => ({selectNodeContents(node) { this.node = node; }, cloneRange() { return this; }}),
    addEventListener(type, listener, options) {
      this.listeners.push({type, listener, capture: options === true || !!options?.capture});
    },
    execCommand(command) {
      this.commands.push(command);
      const buffer = this.body.querySelector(".response-copy-buffer");
      if (execCommand && buffer) copies.push({via: "selection", text: buffer.value, selected: buffer.selection});
      return execCommand;
    }};
  document.root = new Element(document, "html");
  document.body = new Element(document, "body"); document.root.append(document.body);
  if (viewport) viewport.addEventListener = () => {};
  const view = {document, innerWidth: width, innerHeight: height, visualViewport: viewport, listeners: {},
    performance: {now: () => clock},
    setTimeout(fn, ms) { timers.set(++timerId, {fn, at: clock + ms}); return timerId; },
    clearTimeout(id) { timers.delete(id); },
    getSelection: () => selection,
    addEventListener(type, listener) { (this.listeners[type] ||= []).push(listener); },
    navigator: {}};
  if (clipboard === "accept") view.navigator.clipboard = {writeText: async text => { copies.push({via: "clipboard", text}); }};
  if (clipboard === "reject") view.navigator.clipboard = {writeText: async () => { throw new Error("NotAllowedError"); }};
  document.defaultView = view;
  const createElement = document.createElement;
  document.createElement = tag => {
    const element = createElement(tag);
    if (tag === "textarea") {
      element.select = () => { element.selection = [0, 0]; };
      element.setSelectionRange = (start, end) => { element.selection = [start, end]; };
    }
    return element;
  };
  const timeline = new Element(document, "div"); timeline.id = "timeline";
  const composer = new Element(document, "textarea");
  document.body.append(timeline, composer);
  const actions = new MessageActions({timeline, onError: error => errors.push(error.message), onClose: () => closes.push(clock)});
  const advance = ms => {
    clock += ms;
    for (const [id, timer] of [...timers].sort((a, b) => a[1].at - b[1].at)) {
      if (timer.at <= clock && timers.has(id)) { timers.delete(id); timer.fn(); }
    }
  };
  const message = (role, text, source) => {
    const article = new Element(document, "article"); article.className = "message " + role;
    const body = new Element(document, "div"); body.className = role === "agent" ? "text markdown" : "text";
    body.textContent = text; article.append(body); timeline.append(article);
    if (source !== undefined) MessageActions.remember(article, source);
    return {article, body};
  };
  // Route an event as a browser would: document capture, then the timeline, then document bubble.
  const dispatch = (type, target, properties = {}) => {
    const event = {type, target, pointerId: 1, pointerType: "touch", isPrimary: true, button: 0, clientX: 200, clientY: 300,
      defaultPrevented: false, propagationStopped: false, ...properties,
      preventDefault() { this.defaultPrevented = true; }, stopPropagation() { this.propagationStopped = true; }};
    for (const entry of document.listeners) if (entry.type === type && entry.capture) entry.listener(event);
    if (timeline.contains(target)) timeline.fire(type, event);
    for (const entry of document.listeners) if (entry.type === type && !entry.capture) entry.listener(event);
    return event;
  };
  const menu = () => document.body.querySelector(".message-action-menu");
  const items = () => menu()?.children.map(button => button.textContent) || [];
  const flush = () => new Promise(resolve => setImmediate(resolve));
  return {actions, document, view, timeline, composer, selection, message, dispatch, advance, menu, items, errors, copies,
    closes, flush, fireView: (type, event = {}) => { for (const listener of view.listeners[type] || []) listener(event); }};
}

test("a held touch opens Copy and Select text only after the press threshold", () => {
  const t = setup(), {article, body} = t.message("user", "Ship it");
  t.dispatch("pointerdown", body);
  assert.equal(article.classList.contains("message-pressing"), true, "native callout is suppressed for the gesture");
  t.advance(MessageActions.PRESS_DELAY_MS - 1);
  assert.equal(t.menu(), null);
  t.advance(1);
  assert.deepEqual(t.items(), ["Copy", "Select text"]);
  assert.equal(t.menu().attributes.role, "menu");
  assert.equal(t.menu().attributes["aria-label"], "Message actions");
  assert.equal(article.dataset.messageMenu, "open");
  assert.notEqual(t.document.activeElement, t.menu().children[0], "touch keeps focus where it was, so an open keyboard stays open");
});

test("movement beyond the tolerance, scrolling, cancellation and a second finger each cancel a press", () => {
  const cases = {
    move: t => t.dispatch("pointermove", t.timeline, {clientX: 200 + MessageActions.MOVE_TOLERANCE_PX + 1}),
    scroll: t => t.document.listeners.filter(entry => entry.type === "scroll").forEach(entry => entry.listener({})),
    pointercancel: t => t.dispatch("pointercancel", t.timeline),
    release: t => t.dispatch("pointerup", t.timeline),
    secondFinger: t => t.dispatch("pointerdown", t.timeline, {pointerId: 2, isPrimary: false}),
    blur: t => t.fireView("blur"),
    resize: t => t.fireView("resize"),
  };
  for (const [name, interrupt] of Object.entries(cases)) {
    const t = setup(), {article, body} = t.message("agent", "Long answer");
    t.dispatch("pointerdown", body); t.advance(200); interrupt(t); t.advance(1000);
    assert.equal(t.menu(), null, name);
    assert.equal(article.classList.contains("message-pressing"), false, name + " restores native selection");
  }
  const t = setup(), {body} = t.message("agent", "Long answer");
  t.dispatch("pointerdown", body);
  t.dispatch("pointermove", t.timeline, {clientX: 206, clientY: 306});
  t.advance(MessageActions.PRESS_DELAY_MS);
  assert.ok(t.menu(), "a small tremor inside the tolerance is still a press");
});

test("links, buttons, disclosures, attachments and embedded interfaces keep their own press behaviour", () => {
  for (const [tag, attributes, className] of [["a", {href: "#"}], ["button", {}], ["summary", {}], ["img", {}],
    ["span", {role: "button"}], ["div", {}, "openui-block"], ["input", {}]]) {
    const t = setup(), {body} = t.message("agent", "See the link");
    const control = new Element(t.document, tag); Object.assign(control.attributes, attributes);
    if (className) control.className = className;
    const inner = new Element(t.document, "span"); control.append(inner); body.append(control);
    t.dispatch("pointerdown", inner); t.advance(1000);
    assert.equal(t.menu(), null, tag + " " + (className || JSON.stringify(attributes)));
  }
});

test("secondary mouse buttons, modified presses, empty messages and rows outside messages never open the menu", () => {
  const presses = [
    {pointerType: "mouse", button: 2}, {pointerType: "mouse", button: 0, shiftKey: true},
    {pointerType: "touch", metaKey: true}, {isPrimary: false},
  ];
  for (const properties of presses) {
    const t = setup(), {body} = t.message("user", "Hello");
    t.dispatch("pointerdown", body, properties); t.advance(1000);
    assert.equal(t.menu(), null, JSON.stringify(properties));
  }
  const empty = setup(), {body} = empty.message("user", "", "");
  empty.dispatch("pointerdown", body); empty.advance(1000);
  assert.equal(empty.menu(), null, "an image-only message has nothing to copy");
  const tool = setup(), row = new Element(tool.document, "details"); tool.timeline.append(row);
  tool.dispatch("pointerdown", row); tool.advance(1000);
  assert.equal(tool.menu(), null);
});

test("an existing text selection keeps its native handles and a drag that selects text cancels the press", () => {
  const t = setup(), {body} = t.message("agent", "Selected words");
  Object.assign(t.selection, {isCollapsed: false, anchorNode: body, focusNode: body});
  t.dispatch("pointerdown", body); t.advance(1000);
  assert.equal(t.menu(), null);
  Object.assign(t.selection, {isCollapsed: true, anchorNode: null, focusNode: null});
  t.dispatch("pointerdown", body, {pointerType: "mouse"}); t.advance(100);
  Object.assign(t.selection, {isCollapsed: false, anchorNode: body, focusNode: body});
  t.document.listeners.filter(entry => entry.type === "selectionchange").forEach(entry => entry.listener({}));
  t.advance(1000);
  assert.equal(t.menu(), null, "desktop click-drag selection is never hijacked");
});

test("a row replaced by a live update cancels its pending press, and an open menu closes with its row", () => {
  const t = setup(), {article, body} = t.message("agent", "Streaming");
  t.dispatch("pointerdown", body); t.advance(100);
  article.remove();
  t.advance(1000);
  assert.equal(t.menu(), null);
  assert.equal(article.classList.contains("message-pressing"), false);

  const open = setup(), second = open.message("agent", "Streaming");
  open.dispatch("pointerdown", second.body); open.advance(MessageActions.PRESS_DELAY_MS);
  assert.ok(open.menu());
  open.actions.reconcile();
  assert.ok(open.menu(), "an unchanged row keeps its menu across renders");
  second.article.remove(); open.actions.reconcile();
  assert.equal(open.menu(), null);
  assert.equal(open.closes.length, 1, "closing releases held renders");
});

test("Copy writes the remembered source, confirms briefly, then closes", async () => {
  const t = setup(), {article, body} = t.message("agent", "Rendered heading", "## Heading\n\n- **bold** item\n");
  t.dispatch("pointerdown", body); t.advance(MessageActions.PRESS_DELAY_MS);
  const copy = t.menu().children[0];
  copy.fire("click", {stopPropagation() {}});
  await t.flush();
  assert.deepEqual(t.copies, [{via: "clipboard", text: "## Heading\n\n- **bold** item\n"}]);
  assert.equal(copy.textContent, "Copied");
  assert.equal(t.actions.status.textContent, "Message copied.");
  t.advance(MessageActions.CONFIRMATION_MS - 1); assert.ok(t.menu());
  t.advance(1); assert.equal(t.menu(), null);
  assert.equal(article.classList.contains("message-pressing"), false);
  assert.equal(article.dataset.messageMenu, undefined);
});

test("without the asynchronous clipboard, Copy selects a hidden buffer inside the gesture and restores the selection", async () => {
  const t = setup({clipboard: "missing"}), {body} = t.message("user", "Plain words");
  const kept = {startContainer: body, cloneRange() { return this; }};
  t.dispatch("pointerdown", body); t.advance(MessageActions.PRESS_DELAY_MS);
  t.selection.ranges = [kept]; t.selection.rangeCount = 1;
  t.menu().children[0].fire("click", {stopPropagation() {}});
  await t.flush();
  assert.deepEqual(t.copies, [{via: "selection", text: "Plain words", selected: [0, "Plain words".length]}]);
  assert.equal(t.document.body.querySelector(".response-copy-buffer"), null, "the buffer is removed");
  assert.deepEqual(t.selection.ranges, [kept]);
  assert.equal(t.errors.length, 0);
});

test("a refused clipboard falls back, and a failed fallback closes the menu and reports durably", async () => {
  const fallback = setup({clipboard: "reject"}), first = fallback.message("user", "Words");
  fallback.dispatch("pointerdown", first.body); fallback.advance(MessageActions.PRESS_DELAY_MS);
  fallback.menu().children[0].fire("click", {stopPropagation() {}});
  await fallback.flush();
  assert.equal(fallback.copies[0].via, "selection");

  const failed = setup({clipboard: "reject", execCommand: false}), second = failed.message("user", "Words");
  failed.dispatch("pointerdown", second.body); failed.advance(MessageActions.PRESS_DELAY_MS);
  failed.menu().children[0].fire("click", {stopPropagation() {}});
  await failed.flush();
  assert.equal(failed.menu(), null);
  assert.deepEqual(failed.errors, [MessageActions.COPY_FAILED]);
  assert.equal(failed.actions.status.textContent, "", "no false confirmation");
});

test("Select text closes the menu and selects the message body", () => {
  const t = setup(), {article, body} = t.message("agent", "Partial copy");
  t.dispatch("pointerdown", body); t.advance(MessageActions.PRESS_DELAY_MS);
  t.menu().children[1].fire("click", {stopPropagation() {}});
  assert.equal(t.menu(), null);
  assert.equal(t.selection.ranges[0].node, body);
  assert.equal(article.classList.contains("message-pressing"), false, "native selection handles work again");
});

test("Escape and a press outside dismiss the menu; a press inside it does not", () => {
  const t = setup(), {body} = t.message("user", "Hello");
  t.dispatch("pointerdown", body); t.advance(MessageActions.PRESS_DELAY_MS); t.dispatch("pointerup", body);
  t.dispatch("pointerdown", t.menu().children[0], {pointerId: 3});
  assert.ok(t.menu());
  t.dispatch("pointerup", t.menu().children[0], {pointerId: 3});
  const escape = t.dispatch("keydown", t.document.body, {key: "Escape"});
  assert.equal(t.menu(), null); assert.equal(escape.defaultPrevented, true);

  t.dispatch("pointerdown", body, {pointerId: 4}); t.advance(MessageActions.PRESS_DELAY_MS); t.dispatch("pointerup", body, {pointerId: 4});
  assert.ok(t.menu());
  t.dispatch("pointerdown", body, {pointerId: 5});
  assert.equal(t.menu(), null);
  t.advance(1000);
  assert.equal(t.menu(), null, "the dismissing tap does not start another press");
  t.dispatch("pointerup", body, {pointerId: 5});
});

test("the release that ends a long press is not also a click, and later clicks pass through", () => {
  const t = setup(), {body} = t.message("user", "Hello");
  t.dispatch("pointerdown", body); t.advance(MessageActions.PRESS_DELAY_MS);
  t.dispatch("pointerup", body);
  const suppressed = t.dispatch("click", body);
  assert.equal(suppressed.defaultPrevented, true); assert.equal(suppressed.propagationStopped, true);
  t.dispatch("keydown", t.document.body, {key: "Escape"});
  t.advance(1000);
  assert.equal(t.dispatch("click", body).defaultPrevented, false);
  t.dispatch("pointerdown", body, {pointerId: 9}); t.dispatch("pointerup", body, {pointerId: 9});
  assert.equal(t.dispatch("click", body).defaultPrevented, false, "a short tap is an ordinary click");
});

test("Android's long-press context menu becomes this menu, while mouse context menus stay native", () => {
  const t = setup(), {body} = t.message("user", "Hello");
  t.dispatch("pointerdown", body); t.advance(300);
  const native = t.dispatch("contextmenu", body);
  assert.equal(native.defaultPrevented, true); assert.ok(t.menu());
  assert.equal(t.dispatch("contextmenu", body).defaultPrevented, true, "a repeat while open is also absorbed");
  t.dispatch("keydown", t.document.body, {key: "Escape"});
  assert.equal(t.dispatch("contextmenu", body, {pointerType: "mouse"}).defaultPrevented, false);
});

test("a mouse long press opens beside the pointer, takes focus for the keyboard and returns it on Escape", () => {
  const t = setup(), {article, body} = t.message("agent", "Desktop");
  t.composer.focus();
  t.dispatch("pointerdown", body, {pointerType: "mouse", clientX: 300, clientY: 200});
  assert.equal(article.classList.contains("message-pressing"), false, "desktop selection stays available");
  t.advance(MessageActions.PRESS_DELAY_MS);
  assert.deepEqual(t.items(), ["Copy"]);
  assert.deepEqual([t.menu().style.left, t.menu().style.top], ["300px", "200px"]);
  assert.equal(t.document.activeElement, t.menu().children[0]);
  t.dispatch("keydown", t.document.body, {key: "Escape"});
  assert.equal(t.document.activeElement, t.composer);
});

test("a release lost outside the page does not block the next gesture", () => {
  const t = setup(), {body} = t.message("user", "Hello");
  t.dispatch("pointerdown", body, {pointerId: 7}); t.advance(100);
  t.dispatch("pointerdown", body, {pointerId: 8, isPrimary: false}); t.advance(1000);
  assert.equal(t.menu(), null, "a second finger cancels");
  // Neither finger's release reached the page.
  t.dispatch("pointerdown", body, {pointerId: 9}); t.advance(MessageActions.PRESS_DELAY_MS);
  assert.ok(t.menu());
});

test("menus stay inside the visible viewport", () => {
  const place = (options, press) => {
    const t = setup(options), {body} = t.message("user", "Hello");
    t.dispatch("pointerdown", body, press); t.advance(MessageActions.PRESS_DELAY_MS);
    return [Number.parseFloat(t.menu().style.left), Number.parseFloat(t.menu().style.top)];
  };
  // 160 x 88 menu; 8 px edge; 12 px gap above a finger.
  assert.deepEqual(place({}, {clientX: 200, clientY: 300}), [120, 200], "centred above the finger");
  assert.deepEqual(place({}, {clientX: 200, clientY: 40}), [120, 64], "below the finger near the top edge");
  assert.deepEqual(place({}, {clientX: 1020, clientY: 300}), [856, 200], "clamped at the right edge");
  assert.deepEqual(place({}, {clientX: 2, clientY: 300}), [8, 200], "clamped at the left edge");
  assert.deepEqual(place({}, {pointerType: "mouse", clientX: 900, clientY: 740}), [856, 652], "flipped above the pointer at the bottom");
  assert.deepEqual(place({width: 390, height: 844, viewport: {offsetLeft: 0, offsetTop: 400, width: 390, height: 300}},
    {clientX: 380, clientY: 420}), [222, 444], "below the finger in a keyboard-shortened visual viewport");
});

test("conversation paints wait while the message menu is open and flush when it closes", () => {
  const actions = Object.create(ResponseActions.prototype);
  let open = true, renders = 0;
  Object.assign(actions, {thread: "one", pointing: false, copying: false, button: {hidden: true},
    selecting: () => false, selected: () => null, canDiscuss: () => true, onHold() {}, holds: () => open,
    view: {requestAnimationFrame: fn => fn()}});
  assert.equal(actions.deferRender("one", () => renders++), true);
  actions.update(); assert.equal(renders, 0);
  open = false; actions.update(); assert.equal(renders, 1);
  assert.equal(actions.deferRender("two", () => {}), false, "switching threads still paints immediately");
});
