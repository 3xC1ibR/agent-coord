"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {createThreadHover} = require("../plugins/agent-coord/scripts/agent_coord/web/thread-hover.js");

class Element {
  constructor() { this.children = []; this.handlers = {}; this.attributes = {}; this.dataset = {}; this.style = {setProperty(key, value) { this[key] = value; }, removeProperty(key) { delete this[key]; }}; this.isConnected = true; this.offsetWidth = 420; this.offsetHeight = 400; }
  append(...items) { this.children.push(...items); for (const item of items) item.parent = this; }
  prepend(item) { this.children.unshift(item); item.parent = this; }
  replaceChildren(...items) { this.children = []; this.append(...items); }
  setAttribute(key, value) { this.attributes[key] = value; }
  removeAttribute(key) { delete this.attributes[key]; }
  addEventListener(name, fn) { this.handlers[name] = fn; }
  contains(el) { return el === this || this.children.some(child => child.contains(el)); }
  closest(selector) {
    if (selector === ".tl-options") return this.className === "tl-options" ? this : null;
    if (selector === '[hidden], [aria-hidden="true"]') return null;
    if (selector === '[data-action="peek"]') return this.dataset.action === "peek" ? this : this.parent?.closest(selector);
    return this.dataset.thread || this.dataset.threadTab !== undefined ? this : this.parent?.closest(selector);
  }
  matches(selector) { return selector === ":hover" && !!this.hovered; }
  querySelectorAll() { return []; }
  getBoundingClientRect() { return {top: 600, right: 950, bottom: 720, left: 600}; }
  get text() { return (this.textContent || "") + this.children.map(c => c.text).join("\n"); }
  get html() { return (this.innerHTML || "") + this.children.map(c => c.html).join("\n"); }
}
function setup() {
  const overview = new Element(), tabs = new Element(), document = new Element(), window = new Element();
  document.body = new Element(); document.createElement = () => new Element();
  window.innerWidth = 1000; window.innerHeight = 800;
  window.ResizeObserver = class {
    constructor(callback) { this.callback = callback; }
    observe(el) { el.notifyResize = this.callback; }
  };
  window.MutationObserver = class { constructor(callback) { window.mutation = callback; } observe() {} };
  const first = new Element(), second = new Element(); first.dataset.thread = "first"; second.dataset.thread = "second";
  overview.append(first, second);
  overview.querySelectorAll = () => overview.children;
  tabs.querySelectorAll = () => tabs.children;
  let tasks = new Map(), sequence = 0, requests = [], opened = [], delays = [];
  const threads = {};
  const result = createThreadHover({overview, tabs, document, window,
    schedule: (fn, delay) => { delays.push(delay); tasks.set(++sequence, fn); return sequence; }, cancel: id => tasks.delete(id),
    getThread: id => !id || ["new-session", "project-scratchpad"].includes(id) ? null : threads[id] || ({thread_id: id, title: id, cwd: "/workspace", checkpoint: {summary: "Saved progress"}}),
    relativeTime: () => "Just now", select: id => opened.push(id),
    loadPreview: id => new Promise((resolve, reject) => requests.push({id, resolve, reject}))});
  return {...result, overview, tabs, document, window, first, second, requests, threads, opened, delays,
    async flush() { for (const [id, fn] of [...tasks]) if (tasks.delete(id)) fn(); await Promise.resolve(); },
    enter(target, type = "pointerover") { overview.handlers[type]({target, type, pointerType: "mouse"}); },
    leave(target) { overview.handlers.pointerout({target, relatedTarget: null}); }};
}
const response = id => ({thread: {title: id, client: "codex", checkpoint: {}}, latest_message: {role: "assistant", text: "<script>literal message</script>"}});

test("preview opens at the latest pointer position and does not follow subsequent movement", async () => {
  const s = setup();
  s.overview.handlers.pointerover({target: s.first, type: "pointerover", pointerType: "mouse", clientX: 100, clientY: 120});
  s.document.handlers.pointermove({pointerType: "mouse", clientX: 260, clientY: 180});
  await s.flush();
  assert.equal(s.panel.style.left, "270px"); assert.equal(s.panel.style.top, "190px");
  s.document.handlers.pointermove({pointerType: "mouse", clientX: 400, clientY: 220});
  s.requests[0].resolve(response("first")); await Promise.resolve();
  assert.equal(s.panel.style.left, "270px"); assert.equal(s.panel.style.top, "190px");
});

test("loading growth and list refreshes preserve pointer placement and scrolling", async () => {
  const s = setup(); s.panel.offsetHeight = 160;
  s.overview.handlers.pointerover({target: s.first, type: "pointerover", pointerType: "mouse", clientX: 700, clientY: 600});
  await s.flush();
  const {left, top} = s.panel.style;
  assert.equal(left, "270px"); assert.equal(top, "610px");
  assert.equal(s.panel.style["--thread-hover-available-height"], "178px");
  s.panel.offsetHeight = 500; s.panel.scrollTop = 42;
  s.panel.notifyResize(); assert.equal(s.panel.style.top, top);
  s.requests[0].resolve(response("first")); await Promise.resolve(); s.refresh();
  assert.equal(s.panel.style.left, left); assert.equal(s.panel.style.top, top);
  assert.equal(s.panel.scrollTop, 42);
  s.panel.handlers.pointerdown(); s.window.innerHeight = 500; s.window.handlers.resize();
  assert.ok(parseFloat(s.panel.style.top) >= 12);
  assert.ok(parseFloat(s.panel.style.top) + parseFloat(s.panel.style["--thread-hover-available-height"]) <= 488);
});

test("pointer previews fit the bottom-right viewport edge and keyboard previews ignore old pointer coordinates", async () => {
  const s = setup();
  s.overview.handlers.pointerover({target: s.first, type: "pointerover", pointerType: "mouse", clientX: 990, clientY: 790});
  await s.flush();
  assert.equal(s.panel.style.left, "560px"); assert.equal(s.panel.style.top, "388px");
  s.hide(); s.enter(s.second, "focusin"); await s.flush();
  assert.equal(s.panel.style.left, "170px");
  assert.equal(s.panel.style["--thread-hover-available-height"], undefined);
});

test("moving across row descendants does not restart the pending hover delay", async () => {
  const s = setup(), title = new Element(); s.first.append(title);
  s.enter(s.first); s.enter(title); s.enter(s.first);
  assert.deepEqual(s.delays, [300]);
  await s.flush(); assert.equal(s.requests.length, 1);
});

test("pinning preserves the pressed control so its first click can open the thread", async () => {
  const s = setup(); s.enter(s.first); await s.flush();
  const open = find(s.panel, "hover-foot").children.at(-1);
  s.panel.handlers.pointerdown();
  assert.equal(find(s.panel, "hover-foot").children.at(-1), open);
  open.onclick({stopPropagation() {}});
  assert.deepEqual(s.opened, ["first"]); assert.equal(s.panel.hidden, true);
});

test("keyboard focus inside the panel survives row exit and closes after focus leaves", async () => {
  const s = setup(); s.enter(s.first, "focusin"); await s.flush();
  const open = find(s.panel, "hover-foot").children.at(-1);
  s.document.activeElement = open; s.leave(s.first); await s.flush();
  assert.equal(s.panel.hidden, false);
  s.document.activeElement = null; s.panel.handlers.focusout({target: open, relatedTarget: null}); await s.flush();
  assert.equal(s.panel.hidden, true);
});

test("inbox rows share the existing preview and its pinning and open action", async () => {
  const s = setup(), row = new Element(), title = new Element();
  row.className = "tl-row"; row.dataset.thread = "inbox"; row.append(title); s.overview.append(row);
  s.enter(title); await s.flush();
  assert.equal(s.requests[0].id, "inbox");
  assert.equal(row.attributes["aria-describedby"], "thread-hover");
  s.requests[0].resolve(response("Inbox conversation")); await Promise.resolve();
  assert.match(s.panel.text, /Inbox conversation/);
  s.panel.handlers.pointerdown(); s.leave(row); await s.flush();
  assert.equal(s.panel.hidden, false);
  find(s.panel, "hover-foot").children.at(-1).onclick({stopPropagation() {}});
  assert.deepEqual(s.opened, ["inbox"]); assert.equal(s.panel.hidden, true);
});

test("conversation tabs preview without activation, open below the strip and dismiss on navigation", async () => {
  const s = setup(), tab = new Element(); tab.dataset.threadTab = "first"; s.tabs.append(tab);
  tab.getBoundingClientRect = () => ({left: 300, right: 500, top: 40, bottom: 80});
  s.tabs.handlers.pointerover({target: tab, type: "pointerover", pointerType: "mouse"}); await s.flush();
  assert.equal(s.requests[0].id, "first"); assert.deepEqual(s.opened, []);
  assert.equal(s.panel.style.left, "300px"); assert.equal(s.panel.style.top, "90px");
  assert.equal(tab.attributes["aria-describedby"], "thread-hover");
  s.tabs.handlers.click({target: tab}); assert.equal(s.panel.hidden, true);
  s.tabs.handlers.focusin({target: tab, type: "focusin"}); await s.flush();
  assert.equal(s.panel.hidden, false);
  s.tabs.handlers.dragstart(); assert.equal(s.panel.hidden, true);
});

test("inbox keyboard focus keeps the preview open when the pointer leaves its row", async () => {
  const s = setup(), row = new Element(), title = new Element();
  row.dataset.thread = "inbox"; row.append(title); s.overview.append(row);
  s.document.activeElement = title; s.enter(title, "focusin"); await s.flush();
  s.leave(row); await s.flush(); assert.equal(s.panel.hidden, false);
  s.document.activeElement = null; s.leave(title); await s.flush();
  assert.equal(s.panel.hidden, true);
});

test("a tall tab preview fits below the strip in a short window", async () => {
  const s = setup(), tab = new Element(); tab.dataset.threadTab = "first"; s.tabs.append(tab);
  s.window.innerHeight = 500;
  tab.getBoundingClientRect = () => ({left: 300, right: 500, top: 40, bottom: 80});
  Object.defineProperty(s.panel, "offsetHeight", {get: () => Math.min(450, parseFloat(s.panel.style.maxHeight) || 450)});
  s.tabs.handlers.pointerover({target: tab, type: "pointerover", pointerType: "mouse"}); await s.flush();
  assert.equal(s.panel.style.top, "90px"); assert.equal(s.panel.style.maxHeight, "398px");
  s.hide(); s.enter(s.first); await s.flush();
  assert.equal(s.panel.style.maxHeight, "");
});

test("tab refresh stays on the same surface when the same thread also has a card", async () => {
  const s = setup(), tab = new Element(); tab.dataset.threadTab = "first"; s.tabs.append(tab);
  s.tabs.handlers.pointerover({target: tab, type: "pointerover", pointerType: "mouse"}); await s.flush();
  s.panel.handlers.pointerdown();
  const replacement = new Element(); replacement.dataset.threadTab = "first";
  tab.isConnected = false; s.tabs.children[0] = replacement; s.window.mutation();
  assert.equal(s.panel.hidden, false);
  assert.equal(replacement.attributes["aria-describedby"], "thread-hover");
  assert.equal(s.first.attributes["aria-describedby"], undefined);
  s.requests[0].resolve(response("Refreshed conversation")); await Promise.resolve();
  assert.match(s.panel.text, /Refreshed conversation/);
  replacement.isConnected = false; s.tabs.children = []; s.window.mutation();
  assert.equal(s.panel.hidden, true);
});

test("overview, scratchpad and draft tabs have no thread preview, and touch does not hover", async () => {
  const s = setup();
  for (const id of ["", "project-scratchpad", "new-session"]) {
    const tab = new Element(); tab.dataset.threadTab = id; s.tabs.append(tab);
    s.tabs.handlers.pointerover({target: tab, type: "pointerover", pointerType: "mouse"});
    s.tabs.handlers.focusin({target: tab, type: "focusin"});
  }
  const tab = new Element(); tab.dataset.threadTab = "first"; s.tabs.append(tab);
  s.tabs.handlers.pointerover({target: tab, type: "pointerover", pointerType: "touch"});
  await s.flush(); assert.equal(s.panel.hidden, true); assert.equal(s.requests.length, 0);
});

test("brief hover makes no request; focus opens and Escape dismisses", async () => {
  const s = setup(); s.enter(s.first); s.leave(s.first); await s.flush();
  assert.equal(s.requests.length, 0);
  s.document.activeElement = s.first; s.enter(s.first, "focusin"); await s.flush();
  assert.equal(s.requests.length, 1); assert.equal(s.panel.hidden, false);
  assert.equal(s.first.attributes["aria-describedby"], "thread-hover");
  s.document.handlers.keydown({key: "Escape"});
  assert.equal(s.panel.hidden, true); assert.equal(s.first.attributes["aria-describedby"], undefined);
  s.requests[0].resolve(response("first")); await Promise.resolve();
  assert.equal(s.panel.hidden, true);
});

test("a focused List row reserves space above or below without covering its title", async () => {
  for (const [top, available, previewTop] of [[216, 194, 12], [64, 259, 119]]) {
    const s = setup();
    s.window.innerWidth = 844;
    s.window.innerHeight = 390;
    // Model the browser applying the CSS height constraint to a tall preview.
    Object.defineProperty(s.panel, "offsetHeight", {
      get: () => Math.min(400, parseFloat(s.panel.style["--thread-hover-available-height"] ?? "400")),
    });
    s.first.matches = selector => selector === ".tl-row";
    s.first.getBoundingClientRect = () => ({top, bottom: top + 45, left: 24, right: 820});
    s.document.activeElement = s.first;
    s.enter(s.first, "focusin");
    await s.flush();
    assert.equal(s.panel.style["--thread-hover-available-height"], available + "px");
    assert.equal(s.panel.style.top, previewTop + "px");
    s.document.handlers.keydown({key: "Escape"});
    assert.equal(s.panel.style["--thread-hover-available-height"], undefined);
  }
});

test("repeated card exits and unrelated Focus controls cannot cancel a new preview", async () => {
  const s = setup();
  s.enter(s.first);
  s.leave(s.first); s.leave(s.first);
  s.enter(s.second);
  s.leave(s.first); // A focusout from a previous card/control can follow pointerover.
  await s.flush();
  assert.equal(s.panel.hidden, false);
  assert.equal(s.requests.length, 1);
  assert.equal(s.requests[0].id, "second");
  assert.equal(s.second.attributes["aria-describedby"], "thread-hover");
});

test("returning from a card control before the preview opens restarts its hover delay", async () => {
  const s = setup();
  s.enter(s.first); s.leave(s.first); s.enter(s.first);
  await s.flush();
  assert.equal(s.panel.hidden, false);
  assert.equal(s.requests.length, 1);
  assert.equal(s.requests[0].id, "first");
});

test("late responses cannot overwrite another card and raw HTML is escaped", async () => {
  const s = setup(); s.enter(s.first); await s.flush(); s.enter(s.second); await s.flush();
  s.requests[1].resolve(response("second")); await Promise.resolve();
  s.requests[0].resolve(response("first")); await Promise.resolve();
  assert.match(s.panel.text, /second/); assert.doesNotMatch(s.panel.text, /first/);
  assert.equal(find(s.panel, "hover-reading").children[0].className, "hover-title");
  assert.equal(find(s.panel, "hover-status"), undefined);
  assert.match(find(s.panel, "hover-message-text").text, /<script>literal message<\/script>/); // textContent, never HTML
  assert.doesNotMatch(s.panel.html, /<script>/);
  assert.equal(s.panel.style.left, "170px"); assert.equal(s.panel.style.top, "388px");
});

test("checkpoint bodies render safe Markdown; the message excerpt is plain text with truncation preserved", async () => {
  const s = setup(); s.enter(s.first); await s.flush();
  s.requests[0].resolve({
    thread: {title: "Preview", client: "claude", checkpoint: {
      summary: "## Progress\n\n**Ready** and *verified*.\n\n- First\n- Second",
      next_action: "Open [review](https://example.com) and run `check`.", next_actor: "user"
    }},
    latest_message: {role: "assistant", text: "#### Details\n\n**Bold** and `code`.\n\n```js\nconst ready = true;\n```\n\n[unsafe](javascript:alert(1))", truncated: true}
  });
  await Promise.resolve();
  const summary = find(s.panel, "hover-summary");
  assert.equal(summary.className, "hover-summary markdown");
  assert.match(summary.innerHTML, /<h2>Progress<\/h2>/);
  assert.match(summary.innerHTML, /<strong>Ready<\/strong> and <em>verified<\/em>/);
  assert.match(summary.innerHTML, /<ul><li><p>First<\/p><\/li><li><p>Second<\/p><\/li><\/ul>/);
  const next = find(s.panel, "hover-next");
  assert.equal(next.dataset.actor, "user");
  assert.equal(find(next, "hover-next-actor").textContent, "Your next step");
  assert.match(find(next, "hover-next-text").innerHTML, /href="https:\/\/example.com"/);
  assert.match(find(next, "hover-next-text").innerHTML, /<code>check<\/code>/);
  const body = find(s.panel, "hover-message-text");
  assert.equal(body.text, "Claude: \nDetails Bold and code. const ready = true; unsafe…");
  assert.doesNotMatch(s.panel.text, /Open the thread to read more|Most recent message|Where things stand/);
});

test("stale checkpoint requests are not presented as the current user next step", async () => {
  const s = setup(); s.enter(s.first); await s.flush();
  s.requests[0].resolve({thread: {title: "Calendar editing", checkpoint_stale: true,
    checkpoint: {summary: "Waiting for credentials.", next_actor: "user", next_action: "Run aws login."}},
    latest_message: null});
  await Promise.resolve();
  assert.match(s.panel.html, /Waiting for credentials/);
  assert.match(s.panel.text, /New activity since this checkpoint/);
  assert.doesNotMatch(s.panel.text, /Your next step/);
  assert.doesNotMatch(s.panel.html, /Run aws login/);
});

test("preview stays open while moving onto it and closes after leaving", async () => {
  const s = setup(); s.enter(s.first); await s.flush();
  s.leave(s.first); s.panel.handlers.pointerenter(); await s.flush();
  assert.equal(s.panel.hidden, false);
  s.panel.handlers.pointerleave(); await s.flush(); assert.equal(s.panel.hidden, true);
});

test("overview refresh keeps the preview anchored to the hovered replacement card", async () => {
  const s = setup(); s.enter(s.first); await s.flush();
  const replacement = new Element(); replacement.dataset.thread = "first";
  // A newly inserted card may not match :hover until the next browser paint.
  s.document.handlers.pointermove({clientX: 50, clientY: 60, pointerType: "mouse"});
  s.document.elementFromPoint = () => replacement;
  s.first.isConnected = false; s.overview.children[0] = replacement;
  s.refresh(); s.window.mutation();
  assert.equal(s.panel.hidden, false);
  assert.equal(replacement.attributes["aria-describedby"], "thread-hover");
  s.requests[0].resolve(response("updated")); await Promise.resolve();
  assert.match(s.panel.text, /updated/);
  s.leave(replacement); await s.flush(); assert.equal(s.panel.hidden, true);
});

test("replacement before the hover delay opens only if the same card remains hovered", async () => {
  const s = setup(); s.enter(s.first);
  const replacement = new Element(); replacement.dataset.thread = "first"; replacement.hovered = true;
  s.first.isConnected = false; s.overview.children[0] = replacement; s.window.mutation();
  await s.flush(); assert.equal(s.panel.hidden, false); assert.equal(s.requests[0].id, "first");
  replacement.isConnected = false;
  const unhovered = new Element(); unhovered.dataset.thread = "first"; s.overview.children[0] = unhovered;
  s.window.mutation(); assert.equal(s.panel.hidden, true);
});

test("failed requests retain useful context without global errors; click dismisses", async () => {
  const s = setup(); s.enter(s.first); await s.flush(); s.requests[0].reject(new Error("offline")); await Promise.resolve();
  assert.match(s.panel.html, /<p>Saved progress<\/p>/); assert.match(s.panel.text, /Latest message unavailable/);
  s.overview.handlers.click({target: s.overview}); assert.equal(s.panel.hidden, true);
});

const find = (el, cls) => (el.className || "").split(" ").includes(cls) ? el : el.children.map(child => find(child, cls)).find(Boolean);
const findAll = (el, cls) => ((el.className || "").split(" ").includes(cls) ? [el] : []).concat(...el.children.map(child => findAll(child, cls)));

test("the lens says what the agent is doing now, what came earlier, and lists its agents; a child can be peeked", async () => {
  const s = setup(); s.enter(s.first); await s.flush();
  s.requests[0].resolve({
    thread: {thread_id: "first", title: "Parent", client: "claude", status: "running", response_state: "working", updated_at: 10,
      checkpoint: {summary: "Halfway there.", next_action: "Run the suite", next_actor: "agent"}, last_tool: {name: "Bash", kind: "run", label: "python3 -m unittest", at: 11}},
    latest_message: null, previous_checkpoint: {phase: "planning", summary: "Planned the change.", created_at: 5},
    children: [{thread_id: "kid", title: "Explorer", client: "codex", status: "idle", response_state: "available", checkpoint: {summary: "Mapped the files.", phase: "finished"}, last_tool: null}]});
  await Promise.resolve();
  assert.equal(find(s.panel, "hover-reading").children[0].className, "hover-title");
  assert.equal(find(s.panel, "hover-activity").textContent, "Running “python3 -m unittest”");
  assert.equal(find(s.panel, "hover-state-time").textContent, "· Just now");
  assert.equal(find(s.panel, "hover-earlier").textContent, "Earlier, planning Just now: Planned the change.");
  assert.equal(find(s.panel, "hover-agents").attributes["aria-label"], "1 agent"); assert.match(s.panel.text, /Explorer/);
  assert.equal(s.isPinned(), false); assert.equal(s.panel.attributes.role, "tooltip");
  find(s.panel, "hover-agent").onclick({stopPropagation() {}});
  assert.equal(s.isPinned(), true); assert.equal(s.panel.attributes.role, "dialog");
  assert.equal(s.requests[1].id, "kid");
  assert.match(s.panel.text, /Explorer/); assert.match(s.panel.html, /Mapped the files/); // Markdown bodies render into innerHTML
  const back = find(s.panel, "hover-back"); assert.match(back.textContent, /Parent/);
  back.onclick({stopPropagation() {}});
  assert.equal(find(s.panel, "hover-reading").children[0].textContent, "Parent");
});

test("clicking inside pins the lens, Peek opens it pinned, and a refresh re-renders fresh list data", async () => {
  const s = setup(); s.enter(s.first); await s.flush(); s.requests[0].resolve(response("first")); await Promise.resolve();
  s.leave(s.first); await s.flush(); assert.equal(s.panel.hidden, true);
  s.enter(s.first); await s.flush(); await Promise.resolve(); // served from the short-lived cache
  assert.equal(s.requests.length, 1);
  s.panel.handlers.pointerdown({}); s.leave(s.first); await s.flush();
  assert.equal(s.panel.hidden, false); assert.equal(s.panel.attributes.role, "dialog");
  assert.ok(find(s.panel, "hover-close"));
  s.threads.first = {thread_id: "first", title: "first", status: "running", response_state: "working", checkpoint: {summary: "Saved progress"}, last_tool: {kind: "edit", label: "app.js", at: 1}};
  s.refresh(); assert.match(s.panel.text, /Editing “app.js”/);
  find(s.panel, "hover-close").onclick({stopPropagation() {}});
  assert.equal(s.panel.hidden, true); assert.equal(s.isPinned(), false);
  const button = s.document.createElement("button"); button.dataset.thread = "second"; s.overview.append(button);
  s.open(button, "second"); assert.equal(s.isPinned(), true); assert.equal(s.panel.hidden, false);
  assert.equal(s.requests.at(-1).id, "second");
  s.overview.handlers.click({target: {closest: () => button}}); assert.equal(s.panel.hidden, false);
  s.overview.handlers.click({target: {closest: () => null}}); assert.equal(s.panel.hidden, true);
});

test("Open thread hands off to the app and closes the lens", async () => {
  const s = setup(); s.enter(s.first); await s.flush(); s.requests[0].resolve(response("first")); await Promise.resolve();
  const foot = find(s.panel, "hover-foot"); assert.ok(foot);
  assert.equal(foot.children[0].textContent, "/workspace");
  foot.children.at(-1).onclick({stopPropagation() {}});
  assert.deepEqual(s.opened, ["first"]); assert.equal(s.panel.hidden, true);
});

test("the lens states status once and omits an earlier checkpoint from the same phase", async () => {
  const s = setup(); s.enter(s.first); await s.flush();
  s.requests[0].resolve({
    thread: {title: "Idle thread", client: "codex", status: "idle", response_state: "available", updated_at: 1,
      project_cwd: "/Users/someone/projects", cwd: "/Users/someone/projects", checkpoint: {phase: "discussion", summary: "Current direction."}},
    previous_checkpoint: {phase: "discussion", summary: "Same direction, earlier draft.", created_at: 0},
    latest_message: null});
  await Promise.resolve();
  assert.equal(findAll(s.panel, "hover-state-label").length, 1);
  assert.equal(find(s.panel, "hover-activity"), undefined);
  assert.equal(find(s.panel, "hover-earlier"), undefined);
  assert.doesNotMatch(s.panel.text, /Project:|Workspace:|Updated/);
  assert.equal(find(s.panel, "hover-path").textContent, "~/projects");
  assert.equal(find(s.panel, "hover-path").title, "/Users/someone/projects");
});

test("restoring List options focus after refresh leaves adjacent controls available", async () => {
  const s = setup(), options = new Element(), title = new Element();
  options.className = "tl-options";
  s.first.append(options, title);
  s.enter(options, "focusin"); await s.flush();
  assert.equal(s.panel.hidden, true);
  assert.equal(s.requests.length, 0);
  s.enter(title, "focusin"); await s.flush();
  assert.equal(s.panel.hidden, false);
});

test("pin and close share a target without closing on the first press", async () => {
  const s = setup();
  s.enter(s.first); await s.flush();
  const toggle = find(s.panel, "hover-close");
  assert.equal(toggle.textContent, "Pin preview");
  s.panel.handlers.pointerdown({target: toggle});
  toggle.onclick({stopPropagation() {}});
  assert.equal(s.panel.attributes["aria-label"], "first");
  assert.equal(s.panel.attributes.role, "dialog");
  assert.equal(toggle.textContent, "Close");
  toggle.onclick({stopPropagation() {}});
  assert.equal(s.panel.hidden, true);
});

test("pinned refresh retains the reading offset and focused action under a revised name", async () => {
  const s = setup();
  s.open(s.first, "first");
  s.requests[0].resolve(response("first")); await s.flush();
  find(s.panel, "hover-reading").scrollTop = 93;
  s.document.activeElement = find(s.panel, "hover-open");
  s.panel.querySelectorAll = () => [find(s.panel, "hover-open")];
  const create = s.document.createElement;
  s.document.createElement = () => {
    const el = create();
    el.focus = () => { s.document.activeElement = el; };
    return el;
  };
  s.threads.first = {thread_id: "first", title: "Revised"};
  s.refresh();
  assert.equal(s.panel.attributes["aria-label"], "Revised");
  assert.equal(find(s.panel, "hover-reading").scrollTop, 93);
  assert.equal(s.document.activeElement, find(s.panel, "hover-open"));
});

test("freshness precedes stale figures and attention survives a short reading area", async () => {
  const s = setup();
  s.open(s.first, "first");
  s.requests[0].resolve({
    thread: {checkpoint_stale: true, checkpoint: {summary: "Old total", next_action: "Publish", next_actor: "user"}},
    children: [{thread_id: "review", title: "Check records", response_state: "input"}]
  });
  await s.flush();
  const reading = find(s.panel, "hover-reading");
  const summary = find(reading, "hover-summary");
  assert.match(summary.innerHTML, /Old total/);
  assert.ok(find(reading, "hover-stale"));
  assert.ok(reading.children.indexOf(find(reading, "hover-stale")) < reading.children.indexOf(summary));
  assert.equal(find(reading, "hover-next"), undefined);
  assert.match(find(reading, "hover-family").text, /1 agent needs attention/);
  assert.equal(reading.contains(find(s.panel, "hover-open")), false);
  assert.equal(reading.contains(find(s.panel, "hover-close")), false);
});

test("plain Tab follows the workspace and Alt+Down enters the preview deliberately", async () => {
  const s = setup();
  s.enter(s.first, "focusin"); await s.flush();
  const reading = find(s.panel, "hover-reading"), open = find(s.panel, "hover-open");
  find(s.panel, "hover-close").parentElement = {lastElementChild: open};
  for (const el of [s.first, reading, open]) el.focus = () => { s.document.activeElement = el; };
  const key = (key, modifiers = {}) => {
    let prevented = false;
    s.document.handlers.keydown({key, target: s.document.activeElement, ...modifiers, preventDefault() { prevented = true; }});
    return prevented;
  };
  for (const pinned of [false, true]) {
    if (pinned) s.pin();
    s.first.focus();
    assert.equal(key("Tab"), false);
    assert.equal(key("Tab", {shiftKey: true}), false);
    assert.equal(key("ArrowDown"), false);
    assert.equal(key("ArrowDown", {altKey: true}), true);
    assert.equal(s.document.activeElement, reading);
    assert.equal(key("Tab", {shiftKey: true}), true);
    assert.equal(s.document.activeElement, s.first);
    open.focus();
    assert.equal(key("Tab"), false);
    assert.equal(s.document.activeElement, s.first);
  }
});

test("refresh follows visible agent focus through growth and respects partial or full scrolling away", async () => {
  const s = setup();
  const reading = () => find(s.panel, "hover-reading"), agent = () => find(s.panel, "hover-agent");
  let contentTop = 200;
  s.panel.querySelectorAll = () => [agent()];
  s.document.createElement = () => {
    const el = new Element();
    el.focus = () => { s.document.activeElement = el; };
    el.getBoundingClientRect = () => {
      if (el === reading()) return {top: 0, bottom: 180, height: 180};
      const top = el.contentTop - reading().scrollTop;
      return {top, bottom: top + 44, height: 44};
    };
    el.contentTop = contentTop;
    return el;
  };
  s.open(s.first, "first");
  s.requests[0].resolve({children: [{thread_id: "child", title: "Review"}]});
  await s.flush();
  reading().scrollTop = 120;
  agent().focus();
  for (const growth of [210, 110]) {
    contentTop += growth;
    s.refresh();
    assert.equal(s.document.activeElement, agent());
    assert.equal(agent().getBoundingClientRect().top, 80);
  }
  for (const top of [145, 270, -9, -120]) {
    const offset = contentTop - top;
    reading().scrollTop = offset;
    s.refresh();
    assert.equal(s.document.activeElement, agent());
    assert.equal(reading().scrollTop, offset);
  }
});

test("child exceptions precede routine progress without changing the parent or duplicating rows", async () => {
  const s = setup();
  const parent = s.threads.first = {
    thread_id: "first", title: "Parent", status: "running", last_tool: {name: "Check", kind: "run"},
    checkpoint: {summary: "Progress", next_actor: "agent", next_action: "Compare"}
  };
  const children = [
    {thread_id: "running", title: "Import", status: "running"},
    {thread_id: "waiting", title: "<Review>", response_state: "input"},
    {thread_id: "failed", title: "Export", response_state: "failed"}
  ];
  s.open(s.first, "first");
  s.requests[0].resolve({children}); await s.flush();
  const position = name => {
    const reading = find(s.panel, "hover-reading");
    const index = reading.children.indexOf(find(reading, name));
    assert.ok(index >= 0, name);
    return index;
  };
  assert.equal(find(s.panel, "hover-state-label").textContent, "Working");
  assert.equal(find(s.panel, "hover-attention").textContent, "2 agents need attention");
  assert.deepEqual(findAll(s.panel, "hover-agent").map(el => el.dataset.agent), ["waiting", "failed", "running"]);
  assert.equal(find(s.panel, "hover-agent-title").textContent, "<Review>");
  assert.ok(position("hover-exceptions") < position("hover-activity"));
  assert.ok(position("hover-exceptions") < position("hover-summary"));
  parent.checkpoint.next_actor = "user";
  s.refresh();
  assert.ok(position("hover-next") < position("hover-exceptions"));
  parent.checkpoint_stale = true;
  s.refresh();
  assert.equal(find(s.panel, "hover-next"), undefined);
  assert.ok(position("hover-exceptions") < position("hover-stale"));
  children[1].response_state = "available";
  children.pop();
  s.refresh();
  assert.equal(find(s.panel, "hover-attention"), undefined);
  assert.equal(find(s.panel, "hover-family").textContent, "2 agents");
  assert.ok(position("hover-summary") < position("hover-agents"));
  children.length = 0;
  s.refresh();
  assert.equal(find(s.panel, "hover-family"), undefined);
  assert.equal(find(s.panel, "hover-agents"), undefined);
});

test("a replacement child cannot inherit a press in progress across refresh", async () => {
  const s = setup();
  s.document.createElement = () => {
    const el = new Element();
    el.focus = () => { s.document.activeElement = el; };
    return el;
  };
  const children = ["first-child", "second-child"].map(thread_id => ({thread_id, title: "Review", response_state: "input"}));
  s.open(s.first, "first");
  s.requests[0].resolve({children}); await s.flush();
  const reading = () => find(s.panel, "hover-reading");
  const rows = () => findAll(s.panel, "hover-agent");
  const target = row => ({closest: () => row});
  const original = rows()[0];
  s.panel.handlers.pointerdown({target: target(original)});
  children.reverse();
  s.refresh();
  reading().querySelectorAll = rows;
  const [replacement] = rows();
  let stopped = false, prevented = false;
  s.panel.handlers.click({detail: 1, target: target(replacement),
    preventDefault() { prevented = true; }, stopPropagation() { stopped = true; }});
  assert.ok(stopped && prevented);
  assert.equal(s.document.activeElement.dataset.agent, "first-child");
  original.onclick();
  assert.equal(s.requests.length, 1);
  s.panel.handlers.pointerdown({target: target(replacement)});
  s.panel.handlers.click({detail: 1, target: target(replacement)});
  replacement.onclick();
  assert.equal(s.requests[1].id, "second-child");
});

// The test DOM has no HTML parser. Supply text for simple paragraphs only.
function requestPreview() {
  const s = setup();
  const create = s.document.createElement;
  s.document.createElement = tag => {
    if (tag !== "template") return create(tag);
    return {
      set innerHTML(value) {
        this.content = {textContent: value.replace(/<\/?p>/g, ""), querySelector: () => null};
      }
    };
  };
  return s;
}

test("each waiting child carries its own current user request on a single navigation target", async () => {
  const s = requestPreview();
  const children = ["North", "South"].map((title, i) => ({
    title, thread_id: "child-" + i, response_state: "input", checkpoint_stale: false,
    checkpoint: {id: 4, next_actor: "user", next_action: "  Confirm  " + title + ".  "}
  }));
  s.threads.first = {thread_id: "first", title: "Parent", checkpoint_stale: true};
  s.open(s.first, "first");
  s.requests[0].resolve({children}); await s.flush();
  const rows = () => findAll(s.panel, "hover-agent");
  assert.equal(rows().length, 2);
  assert.equal(find(rows()[0], "hover-agent-request").textContent, "Confirm North.");
  assert.match(rows()[1].attributes["aria-label"], /Confirm South\./);
  children[0].checkpoint.next_action = "Choose the entrance.";
  children[1].checkpoint_stale = true;
  s.refresh();
  assert.equal(find(rows()[0], "hover-agent-request").textContent, "Choose the entrance.");
  assert.equal(find(rows()[1], "hover-agent-request"), undefined);
  assert.doesNotMatch(s.panel.text, /Confirm/);
  rows()[0].onclick();
  assert.equal(s.requests[1].id, "child-0");
  assert.deepEqual(s.opened, []);
});

test("child status cannot substitute for an explicit fresh unhandled user request", async () => {
  const s = requestPreview();
  const checkpoint = {id: 2, next_actor: "user", next_action: "Review this."};
  const children = [
    {checkpoint_stale: true}, {checkpoint_stale: undefined}, {checkpoint: null},
    {checkpoint: {...checkpoint, next_action: " \n\t "}}, {checkpoint: {...checkpoint, next_action: 4}},
    ...["agent", "external", "nobody", undefined].map(next_actor => ({checkpoint: {...checkpoint, next_actor}})),
    {handled_checkpoint_id: 2}, {handled_checkpoint_id: 3}, {handled_checkpoint_id: 1, checkpoint: {...checkpoint, id: undefined}},
    {response_state: "failed", checkpoint: {summary: "Failed."}}, {response_state: "working"},
    {response_state: "available"}, {snoozed: true}, {status: "stalled"}
  ].map((fields, i) => ({title: "Child", thread_id: String(i), response_state: "input", checkpoint_stale: false, checkpoint, ...fields}));
  s.open(s.first, "first");
  s.requests[0].resolve({children}); await s.flush();
  assert.equal(findAll(s.panel, "hover-agent").length, children.length);
  assert.equal(findAll(s.panel, "hover-agent-request").length, 0);
  assert.doesNotMatch(s.panel.text, /Review this/);
  children[0].checkpoint_stale = false;
  children[0].handled_checkpoint_id = 1;
  s.refresh();
  assert.equal(findAll(s.panel, "hover-agent-request").length, 1);
});

test("runtime height changes constrain the preview without rebuilding or losing its preferred position", async () => {
  const s = setup();
  s.panel.offsetHeight = 140;
  s.open(s.first, "first");
  s.requests[0].resolve(response("first")); await s.flush();
  const reading = find(s.panel, "hover-reading"), button = find(s.panel, "hover-open");
  reading.scrollTop = 36;
  s.document.activeElement = button;
  for (const [height, top] of [[150, 600], [560, 228], [560, 228], [140, 600]]) {
    s.panel.offsetHeight = height;
    s.panel.notifyResize();
    assert.equal(s.panel.style.top, top + "px");
    assert.equal(s.panel.style.left, "170px");
    assert.equal(find(s.panel, "hover-reading").scrollTop, 36);
    assert.equal(find(s.panel, "hover-open"), s.document.activeElement);
  }
  s.hide();
  s.panel.offsetHeight = 0; s.panel.notifyResize();
  assert.equal(s.panel.style.top, "600px");
});

test("touch previews stay bottom aligned and a press cannot transfer to Open after text shrinks", () => {
  const s = setup();
  s.window.innerWidth = 390;
  s.open(s.first, "first");
  const target = {closest: () => null}, open = find(s.panel, "hover-open");
  s.panel.handlers.pointerdown({target});
  for (const height of [550, 240]) {
    s.panel.offsetHeight = height;
    s.panel.notifyResize();
    assert.equal(s.panel.style.top, (788 - height) + "px");
  }
  let stopped = false, prevented = false;
  s.panel.handlers.click({detail: 1, target: {closest: () => open},
    preventDefault() { prevented = true; }, stopPropagation() { stopped = true; }});
  assert.ok(stopped && prevented);
  s.panel.handlers.pointerdown({target: {closest: () => open}});
  s.panel.handlers.click({detail: 1, target: {closest: () => open}});
});

test("the attention count includes family context and only exceptions offer View agent", async () => {
  const s = setup(), children = [{thread_id: "review", title: "Review", response_state: "input"}];
  s.open(s.first, "first");
  s.requests[0].resolve({children}); await s.flush();
  assert.equal(find(s.panel, "hover-attention").textContent, "1 agent needs attention");
  assert.equal(find(s.panel, "hover-agent-cue").textContent, "View agent");
  assert.match(find(s.panel, "hover-agent").attributes["aria-label"], /^View agent Review · /);
  children.push({thread_id: "audit", title: "Audit"}, {thread_id: "export", title: "Export"});
  s.refresh();
  assert.equal(find(s.panel, "hover-total").textContent, " · 3 total");
  assert.equal(findAll(s.panel, "hover-agent-cue").length, 1);
  assert.equal(findAll(s.panel, "hover-agent").length, 3);
  assert.equal(find(s.panel, "hover-open").textContent, "Open thread");
  children[1].response_state = "failed";
  s.refresh();
  assert.equal(find(s.panel, "hover-attention").textContent, "2 agents need attention");
  assert.equal(find(s.panel, "hover-total").textContent, " · 3 total");
  assert.equal(findAll(s.panel, "hover-agent-cue").length, 2);
  children.length = 0;
  s.refresh();
  assert.equal(find(s.panel, "hover-total"), undefined);
  assert.equal(find(s.panel, "hover-agent-cue"), undefined);
});

test("optional breaks preserve literal inline code and leave preformatted blocks alone", () => {
  const s = setup(), create = s.document.createElement;
  const literal = "first__part/path-to/file.ext";
  const inline = new Element(), block = new Element();
  inline.textContent = block.textContent = literal;
  block.closest = selector => selector === "pre" ? new Element() : null;
  s.document.createElement = tag => {
    const node = create(tag);
    node.tag = tag;
    if (tag === "div") node.querySelectorAll = selector => selector === "code" ? [inline, block] : [];
    return node;
  };
  s.document.createTextNode = textContent => ({textContent});
  s.open(s.first, "first");
  assert.equal(inline.textContent, "first__");
  assert.equal(inline.children.filter(node => node.tag === "wbr").length, 5);
  assert.equal(inline.textContent + inline.children.map(node => node.textContent).join(""), literal);
  assert.equal(block.textContent, literal);
  assert.equal(block.children.length, 0);
});
