"use strict";
// A recent conversation open carries the checkpoint count; the history transfers on disclosure.
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");

function element(tag) {
  const el = {tag, textContent: "", dataset: {}, hidden: false, children: [], listeners: {}, open: false, scrollTop: 0,
    classList: {add() {}, remove() {}, toggle() {}, contains() { return false; }},
    get childNodes() { return el.children; },
    append(...nodes) {
      for (const value of nodes) {
        const n = typeof value === "string" ? Object.assign(element("#text"), {textContent: value}) : value;
        n.parent = el;
        el.children.push(n);
      }
    },
    replaceChildren(...nodes) { el.children = []; el.append(...nodes); },
    remove() { if (el.parent) el.parent.children = el.parent.children.filter(n => n !== el); },
    addEventListener(name, fn) { (el.listeners[name] ||= []).push(fn); },
    dispatch(name) { for (const fn of el.listeners[name] || []) fn(); },
    querySelector(selector) {
      if (selector === ".checkpoint-history-loading") return el.children.find(child => child.className?.includes("checkpoint-history-loading"));
      return el.all("button").find(button => button.className?.includes("current-checkpoint") && button.getAttribute("aria-expanded") === "true");
    },
    querySelectorAll() { return []; }, attributes: {}, focus() {},
    setAttribute(name, value) { el.attributes[name] = value; },
    getAttribute(name) { return el.attributes[name]; },
    all(tag) { const out = []; const walk = n => { for (const c of n.children) { if (c.tag === tag) out.push(c); walk(c); } }; walk(el); return out; }};
  return el;
}

function setup(work, {checkpoints = [], fail = false} = {}) {
  const elements = new Map(), calls = [];
  const c = {state: {selected: work.thread_id, detail: {work_thread: work}, updatingThreads: new Set()}, headerThread() { return work; },
    $: id => elements.get(id) || elements.set(id, element(id)).get(id),
    node: (tag, text, className) => { const el = element(tag); if (text != null) el.textContent = text; if (className) el.className = className; return el; },
    renderTitle() {}, snoozeLabel() { return ""; }, forkLinks() { return element("div"); }, action(fn) { return fn(); },
    threadPath: id => "threads/" + id, refreshThread: async () => {}, refreshList: async () => {}, select() {},
    globalThis: {}, URL, Date, JSON, Number, Boolean, console, encodeURIComponent, Array,
    async api(path) { calls.push(path); if (fail) throw new Error("offline"); return {data: checkpoints, count: checkpoints.length}; }};
  c.globalThis = c;
  vm.createContext(c);
  vm.runInContext(source.slice(source.indexOf("function renderThread()"), source.indexOf("function renderTitle()")), c);
  return {c, calls, extras: c.$("checkpoint-extras"), panel: c.$("context-info")};
}

const base = {thread_id: "thread", attention: "now", links: [], original_request: "Build it.",
  checkpoint: {id: 7, phase: "finished", summary: "Done.", refreshed_at: 1700000000, created_at: 1700000000}};
const history = [{id: 7, phase: "finished", summary: "Done.", created_at: 1700000000},
  {id: 6, phase: "validation", summary: "Tests run.", created_at: 1699999000, next_action: "Ship", next_actor: "agent"},
  {id: 5, phase: "implementation", summary: "Code written.", created_at: 1699998000}];

test("a deferred history shows its count and transfers once when the disclosure opens", async () => {
  const work = {...base, checkpoint_count: 3, checkpoints_deferred: true};
  const {c, calls, extras, panel} = setup(work, {checkpoints: history});
  c.renderThread();
  const details = extras.children.find(el => el.dataset.section === "history");
  assert.equal(details.children[0].textContent, "Checkpoint history · 3");
  assert.equal(calls.length, 0, "a closed disclosure fetches nothing");
  panel.scrollTop = 140;
  details.open = true;
  details.dispatch("toggle");
  assert.equal(details.children.at(-1).textContent, "Loading checkpoint history…");
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.deepEqual(calls, ["conversations/thread/checkpoints"]);
  const articles = details.all("article");
  assert.equal(articles.length, 3);
  assert.equal(articles[1].children[2].textContent, "Next (agent): Ship");
  assert.equal(details.children.some(el => el.textContent === "Loading checkpoint history…"), false);
  assert.equal(panel.scrollTop, 140, "filling the disclosure preserves the panel scroll position");
  details.open = false; details.dispatch("toggle"); details.open = true; details.dispatch("toggle");
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(calls.length, 1, "reopening reuses the loaded history");
});

test("a re-render with the disclosure open refills from the cache until the checkpoint changes", async () => {
  const work = {...base, checkpoint_count: 3, checkpoints_deferred: true};
  const {c, calls, extras} = setup(work, {checkpoints: history});
  c.renderThread();
  const first = extras.children.find(el => el.dataset.section === "history");
  first.open = true; first.dispatch("toggle");
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(calls.length, 1);
  // The context panel reports the disclosure open; the record changed in an unrelated field.
  c.$("context-info").querySelectorAll = () => [first];
  c.state.detail.work_thread = {...work, title: "Renamed"};
  c.renderThread();
  await new Promise(resolve => setTimeout(resolve, 0));
  const second = extras.children.find(el => el.dataset.section === "history");
  assert.equal(second.open, true);
  assert.equal(second.all("article").length, 3);
  assert.equal(calls.length, 1, "an unchanged history is not fetched again");
  c.state.detail.work_thread = {...work, checkpoint_count: 4, checkpoint: {...work.checkpoint, id: 8}};
  c.renderThread();
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.equal(calls.length, 2, "a new checkpoint fetches the history again");
});

test("a failed transfer reports in place and allows another attempt", async () => {
  const work = {...base, checkpoint_count: 2, checkpoints_deferred: true};
  const {c, extras} = setup(work, {fail: true});
  c.renderThread();
  const details = extras.children.find(el => el.dataset.section === "history");
  details.open = true; details.dispatch("toggle");
  await new Promise(resolve => setTimeout(resolve, 0));
  assert.match(details.children.at(-1).textContent, /^Checkpoint history is unavailable\. offline/);
  assert.equal(details.dataset.filled, undefined);
});

test("a complete history from an older or full open renders without a fetch", () => {
  const {c, calls, extras} = setup({...base, checkpoints: history});
  c.renderThread();
  const details = extras.children.find(el => el.dataset.section === "history");
  assert.equal(details.children[0].textContent, "Checkpoint history · 3");
  assert.equal(details.all("article").length, 3);
  assert.equal(calls.length, 0);
});

test("a refresh follows the focused destination and respects partial and full scroll-away", () => {
  const {c, panel} = setup({...base});
  const link = (href, top) => ({
    closest: () => null, matches: () => false, dataset: {}, getAttribute: () => href,
    getClientRects: () => [1], getBoundingClientRect: () => ({top, bottom: top + 32, height: 32}),
    focus(options) { assert.equal(options.preventScroll, true); c.document.activeElement = this; }
  });
  c.getComputedStyle = () => ({overflowY: "auto"});
  panel.closest = () => panel;
  panel.getBoundingClientRect = () => ({top: 10, bottom: 200});
  const other = link("#other", 40), replacement = link("#source", 320);
  // The viewport spans 10..200. A 32px control can start at 10..168,
  // with up to half a pixel of scroll rounding at either boundary.
  for (const [top, expectedScroll] of [
    [40, 380], [9.5, 410], [168.203125, 252], [168.5, 252],
    [9, 100], [169, 100], [175, 100], [250, 100]
  ]) {
    panel.scrollTop = 100;
    const original = link("#source", top);
    c.document = {activeElement: original};
    let controls = [original, other];
    panel.contains = el => controls.includes(el);
    panel.querySelectorAll = () => controls;
    const restore = c.captureContextFocus();
    controls = [other, replacement];
    restore();
    assert.equal(c.document.activeElement, replacement);
    assert.equal(panel.scrollTop, expectedScroll, "original control top " + top);
    const remove = c.captureContextFocus();
    c.$("thread-context").focus = () => { c.document.activeElement = c.$("thread-context"); };
    controls = [other];
    remove();
    assert.equal(c.document.activeElement, c.$("thread-context"));
  }
});

test("a pointer press cannot cross a refresh, movement or replacement", () => {
  const {c, panel} = setup({...base});
  panel.closest = () => panel;
  c.guardContextPress(panel);
  let top = 10;
  const control = {closest: () => control, contains: target => target === control,
    getBoundingClientRect: () => ({top})};
  const press = () => panel.listeners.pointerdown[0]({target: control});
  const click = (target, detail = 1) => {
    let prevented = false, stopped = false;
    panel.listeners.click[0]({target, detail, preventDefault() { prevented = true; }, stopImmediatePropagation() { stopped = true; }});
    assert.equal(prevented, stopped);
    return prevented;
  };
  press(); assert.equal(click(control), false);
  press(); top++; assert.equal(click(control), true);
  press(); c.$("checkpoint").dataset.signature = "updated"; assert.equal(click(control), true);
  press(); assert.equal(click({}), true);
  press(); top++; assert.equal(click(control, 0), false, "keyboard activation is independent");
});

test("same-thread updates identify the saved instruction and owner only while stale", () => {
  const work = {...base, checkpoint: {...base.checkpoint}};
  const {c} = setup(work);
  const checkpoint = c.$("checkpoint");
  const instruction = "<strong>Do not publish</strong>\n" + "A".repeat(500);
  for (const [stale, actor, owner, action] of [
    [true, "user", "You", instruction],
    [false, "agent", "Agent", "Check the catalog."],
    [true, "external", "External", "Return the draft."],
    [true, "agent", "Agent", instruction],
    [true, "constructor", null, instruction],
    [true, undefined, null, instruction],
    [true, "user", "You", ""],
    [false, "user", "You", "Approve."],
  ]) {
    work.checkpoint_stale = stale;
    Object.assign(work.checkpoint, {next_actor: actor, next_action: action});
    c.renderThread();
    const rows = checkpoint.children.filter(el => el.className === "checkpoint-next");
    assert.equal(rows.length, action ? 1 : 0);
    const warning = checkpoint.children.findIndex(el => el.className === "stale-checkpoint");
    assert.equal(warning, stale ? 1 : -1);
    if (!action) continue;
    const labels = rows[0].children.filter(el => el.className === "previous-instruction");
    assert.deepEqual(labels.map(el => el.textContent.trim()),
      stale ? [owner ? "Previous instruction (" + owner + ")" : "Previous instruction"] : []);
    if (!stale) assert.equal(rows[0].children[0].textContent, owner + " next: ");
    assert.equal(rows[0].children.at(-1).textContent, action);
    assert.equal(rows[0].children.filter(el => el.textContent === action).length, 1);
  }
});

test("same-label reference controls keep their removal identity after reordering", async () => {
  const file = {id: 41, kind: "file", label: "Branch report", target: "/Reports/catalog.csv"};
  const url = {id: 42, kind: "document", label: file.label, target: "https://example.org/report"};
  const work = {...base, links: [file, url]};
  const {c, extras} = setup(work);
  const create = c.node, removals = [];
  c.node = (...args) => {
    const el = create(...args);
    el.setAttribute = (name, value) => { el[name] = value; };
    return el;
  };
  c.api = async (path, body) => removals.push([path, body.remove]);
  c.renderThread();
  work.links.reverse();
  c.renderThread();
  const buttons = extras.all("button");
  assert.deepEqual(buttons.map(button => button["aria-label"]), ["Remove Branch report", "Remove Branch report"]);
  for (const button of buttons) await button.onclick();
  assert.deepEqual(removals, [["threads/thread/links", url.id], ["threads/thread/links", file.id]]);
});

test("saved reference wrapping preserves literal text and keeps nonweb targets inert", () => {
  const targets = [
    "/Users/reader/North_and_East/branch_comparison_report_2026-11-24.csv",
    "https://example.org/東京/Report%20A.pdf?item=1&name=A_B#section",
    "C:\\Reports\\North  East\\A_B.txt",
    "javascript:<em>literal</em>",
    "http://example.org/" + "X".repeat(480) + ".tar.gz",
  ];
  const links = targets.map((target, id) => ({id, target, kind: "document", label: "Report"}));
  const {c, extras} = setup({...base, links});
  c.renderThread();
  const destinations = extras.all("code");
  assert.equal(destinations.length, targets.length);
  for (const [index, code] of destinations.entries()) {
    assert.ok(code.children.every(n => n.tag === "#text" || n.tag === "wbr"));
    assert.equal(code.children.map(n => n.textContent).join(""), targets[index]);
  }
  assert.deepEqual(destinations[0].all("#text").map(n => n.textContent),
    ["/", "Users/", "reader/", "North_and_East/", "branch_", "comparison_", "report_", "2026-11-24.csv"]);
  assert.equal(destinations[1].all("#text")[0].textContent, "https://");
  assert.deepEqual(extras.all("a").map(a => a.title), [targets[1], targets[4]]);
});

test("only a verified, fresh first checkpoint gets a reversible disclosure", () => {
  const current = {...base.checkpoint, next_actor: "user", next_action: "Review the original."};
  const work = {...base, checkpoint: current, checkpoints: [{...current}, history[1], {...current}]};
  const {c, extras} = setup(work);
  c.renderThread();
  assert.equal(extras.all("article").length, 3);
  assert.equal(extras.all("button").length, 1);
  const first = extras.all("article")[0];
  const toggle = first.children[0];
  assert.equal(toggle.textContent, "Current checkpoint");
  assert.equal(toggle.dataset.checkpointId, String(current.id));
  assert.equal(toggle.getAttribute("aria-expanded"), "false");
  toggle.onclick();
  assert.equal(toggle.getAttribute("aria-expanded"), "true");
  assert.equal(first.children[2].textContent, current.summary);
  assert.equal(first.children[3].textContent, "Next (user): Review the original.");
  work.title = "Renamed";
  c.renderThread();
  const replacement = extras.all("button")[0];
  assert.equal(replacement.getAttribute("aria-expanded"), "true");
  replacement.onclick();
  assert.equal(replacement.getAttribute("aria-expanded"), "false");
  for (const difference of [{id: 6}, {id: undefined}, {phase: "planning"}, {summary: "Done. "},
    {next_actor: "agent"}, {next_action: "Review."}, {created_at: current.created_at - 1}]) {
    work.checkpoints[0] = {...current, ...difference};
    c.renderThread();
    assert.equal(extras.all("button").length, 0, JSON.stringify(difference));
    assert.equal(extras.all("article").length, 3);
  }
  work.checkpoints[0] = {...current};
  work.checkpoint_stale = true;
  c.renderThread();
  assert.equal(extras.all("button").length, 0);
  work.checkpoint_stale = false;
  work.checkpoint = undefined;
  c.renderThread();
  assert.equal(extras.all("button").length, 0);
  work.checkpoint = work.checkpoints[0] = {...current, id: undefined};
  c.renderThread();
  assert.equal(extras.all("button").length, 0);
});

test("a refresh during a deferred history read shares the request and retries failures", async () => {
  const work = {...base, checkpoints_deferred: true, checkpoint_count: history.length};
  const {c, extras, panel} = setup(work);
  let requests = 0, rejectRead;
  c.api = () => {
    requests++;
    return new Promise((resolve, reject) => { rejectRead = reject; });
  };
  c.renderThread();
  const first = extras.all("details")[0];
  first.open = true;
  first.dispatch("toggle");
  panel.querySelectorAll = () => [first];
  work.title = "Renamed";
  c.renderThread();
  const refreshed = extras.all("details")[0];
  assert.equal(requests, 1);
  rejectRead(new Error("offline"));
  await new Promise(resolve => setImmediate(resolve));
  assert.match(refreshed.children.at(-1).textContent, /offline/);
  assert.equal(c.state.pendingCheckpointHistories.size, 0);
  c.api = async () => { requests++; return {data: history}; };
  refreshed.open = false;
  refreshed.dispatch("toggle");
  refreshed.open = true;
  refreshed.dispatch("toggle");
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(requests, 2);
  assert.equal(refreshed.all("article").length, history.length);
  assert.equal(refreshed.all("button").length, 1);
  assert.equal(refreshed.children.some(el => el.textContent.includes("offline")), false);
});
