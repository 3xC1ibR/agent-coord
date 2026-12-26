"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const createThreadActions = require("../plugins/agent-coord/scripts/agent_coord/web/thread-actions.js");

function setup(reduced = false) {
  const handlers = {}, timers = new Map(), animations = [];
  let now = 0, nextTimer = 0;
  function advance(milliseconds) {
    const until = now + milliseconds;
    while (true) {
      const next = [...timers].filter(([, timer]) => timer.at <= until).sort((a, b) => a[1].at - b[1].at)[0];
      if (!next) break;
      const [id, timer] = next; now = timer.at; timers.delete(id); timer.run();
    }
    now = until;
  }
  class Element {
    constructor(tag) { this.tagName = tag; this.children = []; this.attributes = {}; this.style = {}; this.dataset = {}; this.isConnected = true; this.classes = new Set(); this.classList = {add: key => this.classes.add(key), remove: key => this.classes.delete(key)}; }
    append(...items) { for (const item of items) { this.children.push(item); item.parent = this; } }
    addEventListener(name, callback) { (this.listeners ||= {})[name] = callback; }
    emit(name, event = {}) { this.listeners?.[name]?.(event); }
    setAttribute(key, value) { this.attributes[key] = value; }
    removeAttribute(key) { delete this.attributes[key]; }
    remove() { this.isConnected = false; if (this.parent) this.parent.children = this.parent.children.filter(child => child !== this); }
    contains(item) { return this === item || this.children.some(child => child.contains(item)); }
    focus() { doc.activeElement = this; }
    get firstChild() { return this.children[0]; }
    getBoundingClientRect() { return {left: 200, top: 200, right: 228, bottom: 228, width: 180, height: 90}; }
    querySelectorAll() { return []; }
    cloneNode() { return new Element(this.tagName); }
    animate(frames, timing) { const result = {frames, timing, finished: new Promise(() => {}), cancel() { this.cancelled = true; }}; animations.push(result); return result; }
  }
  const body = new Element("body"), tab = new Element("button"); tab.id = "show-closed"; body.append(tab);
  const doc = {body, createElement: tag => new Element(tag),
    getElementById: id => body.children.find(item => item.id === id),
    querySelectorAll: () => [], addEventListener: (name, fn) => { handlers["doc:" + name] = fn; }};
  const win = {innerWidth: 390, innerHeight: 500, matchMedia: () => ({matches: reduced}),
    setTimeout: (run, delay) => { const id = ++nextTimer; timers.set(id, {run, at: now + delay}); return id; },
    clearTimeout: id => timers.delete(id),
    addEventListener: (name, fn) => { handlers[name] = fn; }};
  return {ui: createThreadActions(doc, win), doc, win, handlers, timers, advance, animations, tab, Element};
}
const event = key => ({key, preventDefault() {}, stopPropagation() {}});

test("tab context menus use pointer coordinates and fall back to the trigger for keyboard access", () => {
  const {ui, doc, handlers, tab} = setup();
  const items = [{label: "Rename", run() {}}];
  for (const [type, clientX, clientY, left, top] of [
    ["contextmenu", 40, 80, "40px", "80px"],
    ["contextmenu", 380, 490, "202px", "400px"],
    ["contextmenu", 0, 0, "48px", "232px"],
    ["keydown", undefined, undefined, "48px", "232px"],
  ]) {
    ui.showMenu(tab, "Thread", items, {...event(), type, clientX, clientY});
    const panel = doc.body.children.find(item => item.className === "thread-action-menu");
    assert.equal(panel.style.left, left);
    assert.equal(panel.style.top, top);
    assert.equal(doc.activeElement, panel.firstChild);
    handlers["doc:keydown"](event("Escape"));
    assert.equal(doc.activeElement, tab);
  }
});

test("overflow menu skips disabled fork actions when focusing and navigating", () => {
  const {ui, doc} = setup();
  const trigger = ui.menu("Working thread", [
    {label: "Fork", disabled: true, run() {}},
    {label: "Add to group", run() {}},
    {label: "Pin", run() {}},
  ]);
  trigger.onclick(event());
  const panel = doc.body.children.find(item => item.className === "thread-action-menu");
  assert.equal(panel.children[0].disabled, true);
  assert.equal(doc.activeElement, panel.children[1]);
  panel.onkeydown(event("ArrowUp"));
  assert.equal(doc.activeElement, panel.children[2]);
  panel.onkeydown(event("ArrowDown"));
  assert.equal(doc.activeElement, panel.children[1]);
  panel.onkeydown(event("End"));
  assert.equal(doc.activeElement, panel.children[2]);
  panel.onkeydown(event("Home"));
  assert.equal(doc.activeElement, panel.children[1]);
});

test("overflow menu opens without opening the card, supports keyboard navigation and restores focus", () => {
  const {ui, doc, handlers} = setup(); let called = 0;
  const trigger = ui.menu("HPA", [{label: "Move to Later…", run: () => called++}, {label: "Move to Now", run() {}}]);
  doc.body.append(trigger); trigger.onclick(event());
  const panel = doc.body.children.find(item => item.className === "thread-action-menu");
  assert.equal(trigger.attributes["aria-expanded"], "true");
  assert.equal(doc.activeElement, panel.firstChild);
  panel.onkeydown(event("ArrowDown")); assert.equal(doc.activeElement, panel.children[1]);
  panel.onkeydown(event("Home")); assert.equal(doc.activeElement, panel.firstChild);
  handlers["doc:keydown"](event("Escape")); assert.equal(doc.activeElement, trigger);
  assert.equal(trigger.attributes["aria-expanded"], "false");
  trigger.onclick(event()); doc.activeElement.onclick(event()); assert.equal(called, 1);
  assert.equal(trigger.attributes["aria-expanded"], "false");
});

test("close notices retain independent Undo actions and a failed undo remains retryable", async () => {
  const {ui, doc, timers, advance} = setup(); let failures = true, restored = 0;
  ui.notify("one", "First closed", async () => { if (failures) throw new Error("Offline"); restored++; });
  ui.notify("two", "Second closed", async () => { restored++; });
  advance(9000);
  const region = doc.getElementById("thread-feedback"), first = region.children[0], second = region.children[1];
  await first.children[1].onclick();
  assert.equal(first.children[1].disabled, false);
  assert.match(first.firstChild.textContent, /Offline.*Undo again/);
  await second.children[1].onclick(); assert.equal(region.children.length, 1);
  failures = false; await first.children[1].onclick();
  assert.equal(region.children.length, 0); assert.equal(restored, 2);
  assert.equal(timers.size, 0);
});

test("close notifications expire independently after a usable Undo interval", () => {
  const {ui, doc, advance} = setup();
  const undo = () => assert.fail("expiration must not undo the close");
  ui.notify("one", "First closed", undo);
  const region = doc.getElementById("thread-feedback");
  advance(4000); ui.notify("two", "Second closed", undo);
  advance(5999); assert.equal(region.children.length, 2);
  advance(1); assert.equal(region.children.length, 1);
  assert.equal(region.firstChild.firstChild.textContent, "Second closed");
  advance(4000); assert.equal(region.children.length, 0);
});

test("hover and keyboard focus pause Undo expiration until interaction ends", () => {
  const {ui, doc, advance, tab} = setup();
  ui.notify("one", "Closed", () => {});
  const region = doc.getElementById("thread-feedback"), notice = region.firstChild;
  advance(9000); notice.emit("pointerenter"); advance(20000);
  assert.equal(region.children.length, 1);
  notice.emit("focusin"); notice.emit("pointerleave"); advance(20000);
  assert.equal(region.children.length, 1);
  notice.emit("focusout", {relatedTarget: notice.children[1]}); advance(20000);
  assert.equal(region.children.length, 1);
  notice.emit("focusout", {relatedTarget: tab}); advance(9999);
  assert.equal(region.children.length, 1);
  advance(1); assert.equal(region.children.length, 0);
});

test("an in-flight Undo survives its deadline and a failure gets a fresh retry interval", async () => {
  const {ui, doc, advance} = setup(); let rejectUndo;
  ui.notify("one", "Closed", () => new Promise((_, reject) => { rejectUndo = reject; }));
  const region = doc.getElementById("thread-feedback"), notice = region.firstChild, undo = notice.children[1];
  advance(9000); const pending = undo.onclick(); advance(20000);
  assert.equal(region.children.length, 1); assert.equal(undo.disabled, true);
  rejectUndo(new Error("Offline")); await pending;
  assert.equal(undo.disabled, false); assert.match(notice.firstChild.textContent, /Try Undo again/);
  advance(9999); assert.equal(region.children.length, 1);
  advance(1); assert.equal(region.children.length, 0);
});

test("replacing a notice cancels its timer and a late Undo result cannot affect the replacement", async () => {
  const {ui, doc, advance, timers} = setup(); let rejectUndo;
  ui.notify("one", "Original", () => new Promise((_, reject) => { rejectUndo = reject; }));
  const region = doc.getElementById("thread-feedback"), pending = region.firstChild.children[1].onclick();
  ui.notify("one", "Replacement", () => {});
  rejectUndo(new Error("Offline")); await pending;
  assert.equal(timers.size, 1);
  advance(9000); ui.notify("one", "Latest", () => {});
  assert.equal(region.children.length, 1); assert.equal(region.firstChild.firstChild.textContent, "Latest");
  advance(1000); assert.equal(region.children.length, 1);
  advance(9000); assert.equal(region.children.length, 0); assert.equal(timers.size, 0);
});

test("close feedback indicates Closed without motion under reduced-motion preferences", () => {
  const {ui, tab, animations, Element} = setup(true);
  ui.closed({copy: new Element("div"), rect: {left: 0, top: 0, width: 100, height: 100}});
  assert.equal(tab.classes.has("thread-destination"), true);
  assert.equal(animations.length, 0);
});

test("close animation heads toward Closed and is removed on viewport changes", () => {
  const {ui, tab, animations, Element, handlers} = setup();
  const copy = new Element("div");
  ui.closed({copy, rect: {left: 0, top: 0, width: 100, height: 100}});
  assert.equal(tab.classes.has("thread-destination"), true);
  assert.equal(copy.inert, true); assert.equal(copy.attributes["aria-hidden"], "true");
  assert.match(animations[0].frames[1].transform, /scale\(\.08\)/);
  handlers.resize(); assert.equal(copy.isConnected, false); assert.equal(animations[0].cancelled, true);
});

test("List menu keeps internal scrolling local and dismisses on outside scroll", () => {
  const {ui, doc, handlers, Element} = setup();
  const trigger = new Element("button");
  const open = () => ui.showMenu(trigger, "Target", [{label: "Pin"}], event(), {list: true});
  open();
  handlers.scroll({target: doc.activeElement});
  assert.equal(trigger.attributes["aria-expanded"], "true");
  handlers.scroll({target: doc.body});
  assert.equal(trigger.attributes["aria-expanded"], "false");
});

test("List menu restores keyboard focus while the trigger is still exposed", () => {
  const {ui, doc, handlers, Element} = setup();
  const trigger = new Element("button");
  trigger.focus = () => {
    if (trigger.attributes["aria-expanded"] === "true") doc.activeElement = trigger;
  };
  ui.showMenu(trigger, "Target", [{label: "Pin"}], event(), {list: true});
  handlers["doc:keydown"](event("Escape"));
  assert.ok(doc.activeElement === trigger);
  assert.equal(trigger.attributes["aria-expanded"], "false");
});

test("List menu fits the visual viewport and releases its listeners on dismissal", () => {
  const {ui, doc, handlers, Element, win} = setup();
  const listeners = new Map();
  win.visualViewport = {
    width: 210, height: 130, offsetLeft: 60, offsetTop: 40,
    addEventListener: (name, handler) => listeners.set(name, handler),
    removeEventListener: (name, handler) => {
      assert.equal(listeners.get(name), handler);
      listeners.delete(name);
    },
  };
  ui.showMenu(new Element("button"), "Target", [{label: "Close"}], event(), {list: true});
  const panel = doc.body.children.at(-1);
  assert.equal(panel.style.maxHeight, "114px");
  assert.equal(panel.style.maxWidth, "194px");
  assert.equal(panel.style.left, "68px");
  win.visualViewport.offsetLeft += 20;
  listeners.get("scroll")();
  assert.equal(panel.style.left, "88px");
  handlers["doc:keydown"](event("Escape"));
  assert.equal(listeners.size, 0);
});

for (const variant of ["list", "header"]) {
  test(`repeating Home or End reveals the focused ${variant} command after manual scrolling`, () => {
    const {ui, doc, Element, handlers} = setup();
    const trigger = new Element("button");
    ui.showMenu(trigger, "Target", [{label: "Fork"}, {label: "Stop and close"}], event(), {[variant]: true});
    const panel = doc.body.children.at(-1), viewport = variant === "list" ? panel.children[1] : panel;
    assert.equal(panel.style.maxHeight, "484px");
    viewport.getBoundingClientRect = () => ({top: 50});
    viewport.clientTop = 1;
    viewport.clientHeight = 100;
    for (const [key, offset, manual, expected] of [["Home", 0, 100, 0], ["End", 156, 0, 100]]) {
      if (key === "End") panel.onkeydown(event(key));
      const target = doc.activeElement;
      target.getBoundingClientRect = () => {
        const top = 51 + offset - viewport.scrollTop;
        return {top, bottom: top + 44};
      };
      viewport.scrollTop = manual;
      handlers.scroll({target: viewport});
      assert.equal(trigger.attributes["aria-expanded"], "true");
      assert.equal(viewport.scrollTop, manual);
      panel.onkeydown(event(key));
      assert.equal(viewport.scrollTop, expected);
      assert.equal(doc.activeElement, target);
    }
    handlers["doc:keydown"](event("Escape"));
    assert.equal(doc.activeElement, trigger);
  });
}

test("compact List backdrop consumes dismissal through click and returns focus without a command", () => {
  const {ui, doc, win, Element, handlers} = setup();
  win.matchMedia = query => ({matches: query === "(max-width: 760px)"});
  const trigger = new Element("button");
  const items = [{label: "Close thread", run: () => assert.fail("unexpected activation")}];
  ui.showMenu(trigger, "Target", items, event(), {list: true});
  const backdrop = doc.body.children.find(item => item.className === "list-options-backdrop");
  assert.ok(backdrop);
  assert.equal(backdrop.tagName, "div");
  handlers["doc:pointerdown"]({target: backdrop});
  assert.equal(backdrop.isConnected, true);
  backdrop.onclick(event());
  assert.equal(backdrop.isConnected, false);
  assert.equal(doc.activeElement, trigger);
  assert.equal(trigger.attributes["aria-expanded"], "false");
  ui.showMenu(trigger, "Card", items, event());
  assert.ok(!doc.body.children.some(item => item.className === "list-options-backdrop"));
  handlers["doc:pointerdown"]({target: doc.body});
  assert.equal(trigger.attributes["aria-expanded"], "false");
});

test("compact dismissal is a separate button reachable without changing command navigation", () => {
  const {ui, doc, win, Element, handlers} = setup();
  win.matchMedia = () => ({matches: true});
  let cancelled = 0;
  win.threadHover = {isPinned: () => false, hide: () => cancelled++};
  const trigger = new Element("button"), title = "Long title ".repeat(18);
  const items = [{label: "Fork", disabled: true}, {label: "Pin"}, {label: "Close thread"}];
  ui.showMenu(trigger, title, items, event(), {list: true});
  const sheet = doc.body.children.at(-1);
  const dismiss = sheet.children.find(child => child.attributes["aria-label"] === "Dismiss thread options");
  const menu = sheet.children.find(child => child.attributes.role === "menu");
  assert.ok(dismiss && menu);
  assert.equal(dismiss.tagName, "button");
  assert.equal(sheet.attributes["aria-hidden"], undefined);
  assert.equal(menu.attributes["aria-label"], "Thread options · " + title);
  assert.equal(doc.activeElement.textContent, "Pin");
  menu.onkeydown(event("ArrowUp"));
  assert.equal(doc.activeElement.textContent, "Close thread");
  menu.onkeydown({...event("Tab"), shiftKey: true});
  assert.equal(doc.activeElement, dismiss);
  handlers["doc:pointerdown"]({target: dismiss});
  assert.ok(sheet.isConnected);
  dismiss.onclick(event());
  assert.equal(doc.activeElement, trigger);
  assert.equal(sheet.isConnected, false);
  assert.equal(cancelled, 1);
  win.threadHover.isPinned = () => true;
  ui.showMenu(trigger, title, items, event(), {list: true});
  handlers["doc:keydown"](event("Escape"));
  assert.equal(cancelled, 1);
  assert.equal(trigger.attributes["aria-expanded"], "false");
});

test("List interruption status describes the menu without renaming or adding commands", () => {
  const {ui, doc, Element} = setup();
  const trigger = new Element("button");
  for (const interruptStatus of ["Working", "Needs input", ""]) {
    const label = interruptStatus ? "Stop and close" : "Close thread";
    ui.showMenu(trigger, "Recipient", [{label, interruptStatus}], event(), {list: true});
    const menu = doc.body.children.at(-1);
    assert.equal(menu.attributes["aria-label"], "Thread options · Recipient");
    assert.equal(menu.attributes["aria-description"], interruptStatus || undefined);
    assert.equal(doc.activeElement.textContent, label);
    assert.equal(doc.activeElement.classes.has("list-options-stop"), Boolean(interruptStatus));
    ui.closeMenu();
  }
});

test("List directory move retains its own description and is skipped in both directions", () => {
  const {ui, doc, Element} = setup();
  const title = "Wait for this turn to finish.";
  ui.showMenu(new Element("button"), "Working", [
    {label: "Move to project…", section: "organization"},
    {label: "Move to Later…", section: "organization"},
    {label: "Move working directory…", section: "organization", disabled: true, title},
    {label: "Pin", section: "attention"},
  ], event(), {list: true});
  const panel = doc.body.children.at(-1), project = doc.activeElement;
  const row = project.parent.children[2];
  const [directory, reason] = row.children;
  let prevented = false;
  row.onpointerdown({preventDefault() { prevented = true; }});
  assert.equal(prevented, true, "a disabled tap must not blur the current command");
  assert.equal(directory.disabled, true);
  assert.equal(directory.textContent, "Move working directory…");
  assert.equal(directory.attributes["aria-describedby"], reason.id);
  assert.equal(reason.textContent, title);
  assert.equal(project.attributes["aria-describedby"], undefined);
  panel.onkeydown(event("ArrowDown"));
  assert.equal(doc.activeElement.textContent, "Move to Later…");
  panel.onkeydown(event("ArrowDown"));
  assert.equal(doc.activeElement.textContent, "Pin");
  panel.onkeydown(event("ArrowUp"));
  assert.equal(doc.activeElement.textContent, "Move to Later…");
  panel.onkeydown(event("ArrowUp"));
  assert.equal(doc.activeElement, project);
});

test("header guards native activation at key press and release without changing focus or scroll", () => {
  const {ui, doc, Element} = setup();
  const trigger = new Element("button");
  ui.showMenu(trigger, "Target", [{label: "Rename"}, {label: "Stop and close"}], event(), {header: true});
  const panel = doc.body.children.at(-1);
  panel.getBoundingClientRect = () => ({top: 50});
  panel.clientTop = 1;
  panel.clientHeight = 100;
  panel.onkeydown(event("End"));
  const close = doc.activeElement;
  close.getBoundingClientRect = () => ({top: 207 - panel.scrollTop, bottom: 251 - panel.scrollTop});
  function blocked(phase, key) {
    let prevented = false;
    panel[phase]({...event(key), type: phase.slice(2), target: close, preventDefault() { prevented = true; }});
    return prevented;
  }
  for (const key of ["Enter", " "]) {
    panel.scrollTop = 0;
    assert.equal(blocked("onkeydown", key), true);
    assert.equal(panel.scrollTop, 0);
    assert.equal(doc.activeElement, close);
    panel.onkeydown(event("End"));
    assert.equal(panel.scrollTop, 100);
    if (key === " ") assert.equal(blocked("onkeyup", key), true);
    assert.equal(blocked("onkeydown", key), false);
    panel.scrollTop = 200;
    assert.equal(blocked("onkeyup", key), true);
    assert.equal(panel.scrollTop, 200);
    assert.equal(doc.activeElement, close);
    panel.onkeydown(event("End"));
    assert.equal(blocked("onkeydown", key), false);
    assert.equal(blocked("onkeyup", key), false);
  }
});
