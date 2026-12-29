"use strict";
const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm");
const WorkingSet = require("../plugins/agent-coord/scripts/agent_coord/web/working-set.js");
const thread = (id, extra = {}) => ({thread_id: id, title: "Thread " + id, attention: "now", cwd: "/work", project_cwd: "/work",
  work_phase: "investigation", status: "idle", response_state: "available", created_at: 100, updated_at: 200, ...extra});
const classified = choice => ({status: "classified", choice});

function setup({data = new Map(), broken = false, onGroupChange} = {}) {
  const doc = {events: {}, activeElement: null, modal: false,
    addEventListener(k, f) { this.events[k] = f; }, removeEventListener(k) { delete this.events[k]; }};
  class Element {
    constructor(tag) { Object.assign(this, {tagName: tag, children: [], attrs: {}, dataset: {}, style: {}, events: {}, className: "",
      isConnected: true, clientWidth: 1100, clientHeight: 700, scrollHeight: 700, scrollTop: 0, scrollLeft: 0}); }
    get classList() { const read = () => new Set(this.className.split(/\s+/).filter(Boolean)); return {
      contains: n => read().has(n), add: n => { const s = read(); s.add(n); this.className = [...s].join(" "); },
      toggle: (n, value) => { const s = read(); if (value ?? !s.has(n)) s.add(n); else s.delete(n); this.className = [...s].join(" "); }}; }
    remove() {
      if (this.parent) {
        const idx = this.parent.children.indexOf(this);
        if (idx >= 0) this.parent.children.splice(idx, 1);
        this.parent = null;
      }
    }
    append(...items) {
      for (const item of items) {
        if (typeof item === "object" && item) item.remove?.();
        this.children.push(item);
        if (typeof item === "object" && item) item.parent = this;
      }
    }
    replaceChildren(...items) { this.children.forEach(n => { if (typeof n === "object") n.parent = null; }); this.children = []; this.append(...items); }
    setAttribute(k, v) { this.attrs[k] = String(v); }
    getAttribute(k) { return this.attrs[k] ?? null; }
    matches(selector) {
      if (selector.includes(",")) return selector.split(",").some(s => this.matches(s.trim()));
      const attr = selector.match(/\[([^=\]]+)(?:="([^"]*)")?\]/);
      if (attr) {
        const value = attr[1].startsWith("data-") ? this.dataset[attr[1].slice(5).replace(/-([a-z])/g, (_, c) => c.toUpperCase())] : this.attrs[attr[1]];
        if (value == null || attr[2] != null && value !== attr[2]) return false;
        selector = selector.replace(attr[0], "");
      }
      return !selector || selector.startsWith(".") ? !selector || this.classList.contains(selector.slice(1)) : this.tagName === selector;
    }
    querySelectorAll(s) { return this.children.filter(n => typeof n === "object").flatMap(n => [...(n.matches(s) ? [n] : []), ...n.querySelectorAll(s)]); }
    querySelector(s) { return this.querySelectorAll(s)[0] || null; }
    closest(s) { return this.matches(s) ? this : this.parent?.closest(s) || null; }
    contains(n) { return this === n || this.children.some(c => typeof c === "object" && c.contains(n)); }
    addEventListener(k, f) { (this.events[k] ||= []).push(f); }
    emit(k, event) { for (const f of this.events[k] || []) f(event); }
    focus() { doc.activeElement = this; }
  }
  doc.createElement = tag => new Element(tag); doc.body = new Element("body");
  doc.querySelector = s => doc.modal ? {} : doc.body.querySelector(s);
  const observers = [], timers = new Map(); let timestamp = 1000, counter = 0, enabled = true;
  const win = {performance: {now: () => timestamp}, setTimeout: f => { timers.set(++counter, f); return counter; }, clearTimeout: n => timers.delete(n),
    ResizeObserver: class { constructor(f) { this.callback = f; observers.push(this); } observe() {} disconnect() { this.disconnected = true; } }};
  const host = new Element("section"); host.hidden = false; doc.body.append(host);
  const opened = [], read = [], dismissed = [], rendered = [];
  const ui = WorkingSet.create({document: doc, window: win,
    storage: {getItem(k) { if (broken) throw Error(); return data.get(k); }, setItem(k, v) { if (broken) throw Error(); data.set(k, v); }},
    isActive: () => enabled,
    renderCard(t, needs) {
      const card = new Element("div"); card.className = "thread-card";
      const b = new Element("button"); b.className = "session"; b.dataset.thread = t.thread_id; b.textContent = t.title; b.onclick = () => opened.push(t.thread_id);
      card.append(b); rendered.push([t.thread_id, needs]); return card;
    },
    onOpen: id => opened.push(id), onRead: t => read.push(t.thread_id), onDismiss: t => dismissed.push(t.thread_id), onGroupChange});
  const render = (threads, options = {}) => ui.render(threads, host, {workspace: "/work", ...options});
  const key = (value, target = doc.body, extra = {}) => { const e = {key: value, target, preventDefault() { this.prevented = true; }, ...extra}; doc.events.keydown(e); return e; };
  const page = () => host.querySelectorAll(".ws-page").find(p => p.attrs["aria-hidden"] === "false");
  const ids = () => page().querySelectorAll(".ws-card").map(n => n.dataset.cardThread);
  const selectLevel = n => host.querySelectorAll(".ws-level")[n].onclick();
  const selectGroup = key => host.querySelectorAll(".ws-cell").find(cell => cell.title.startsWith(key + " · ") && cell.dataset.level === page().dataset.level).onclick();
  const event = extra => ({target: page(), deltaX: 0, deltaY: 0, preventDefault() { this.prevented = true; }, ...extra});
  return {ui, doc, win, host, data, observers, rendered, opened, read, dismissed, render, key, page, ids, selectLevel, selectGroup, event,
    advance: n => { timestamp += n; }, enable: value => { enabled = value; }};
}

test("state membership separates unread findings from actual requests, ignores stale asks and preserves Later", () => {
  const input = thread("ask", {checkpoint: {next_actor: "user", next_action: "Choose a name"}, unread_result: true});
  const list = [thread("run", {status: "running", response_state: "working", unread_result: true}), input,
    thread("approval", {status: "needs input", response_state: "input"}), thread("findings", {response_state: "update", needs_attention: true, unread_result: true}),
    thread("checkpoint", {unread: true}), thread("stale", {...input, thread_id: "stale", checkpoint_stale: true}),
    thread("parked", {attention: "later", unread_result: true}), thread("snoozed", {snoozed: true, unread_result: true}),
    thread("later-run", {attention: "later", response_state: "working"}), thread("closed", {attention: "archived", status: "running"}),
    thread("failure", {response_state: "failed", unread_result: true})];
  assert.deepEqual(list.map(WorkingSet.levelOf), [0, 0, 0, 1, 2, 1, 2, 2, 0, 2, 0]);
  const before = JSON.stringify(list), groups = WorkingSet.derive(list);
  assert.deepEqual(groups[0].levels.flat().map(t => t.thread_id).sort(), list.map(t => t.thread_id).sort());
  assert.equal(JSON.stringify(list), before);
});
test("group IDs distinguish equal names, children inherit root groups, missing parents and cycles remain navigable", () => {
  const list = [thread("root", {project_id: "one", project_name: "Launch"}),
    thread("child", {creation_mode: "orchestration", created_by_thread_id: "root"}),
    thread("explicit", {creation_mode: "orchestration", created_by_thread_id: "root", project_id: "two", project_name: "Launch"}),
    thread("orphan", {creation_mode: "orchestration", created_by_thread_id: "missing"}),
    thread("a", {creation_mode: "orchestration", created_by_thread_id: "b"}), thread("b", {creation_mode: "orchestration", created_by_thread_id: "a"})];
  const groups = WorkingSet.derive(list);
  assert.deepEqual(groups.find(g => g.key === "group:one").levels.flat().map(t => t.thread_id).sort(), ["child", "root"]);
  assert.equal(groups.find(g => g.key === "group:two").levels.flat().length, 1);
  assert.equal(groups.slice(1).flatMap(g => g.levels.flat()).length, list.length);
});
test("child findings stay in Attention after reading until dismissed", () => {
  const c = setup(), parent = thread("parent", {project_id: "evaluations", project_name: "Evaluations"});
  const child = thread("child", {creation_mode: "orchestration", created_by_thread_id: "parent", response_state: "update",
    attention_reason: "findings", needs_attention: true, unread_result: true, unhandled_response: true});
  c.render([parent, child]);
  assert.deepEqual(c.ids(), ["child"]);
  c.selectLevel(1); assert.deepEqual(c.ids(), ["child"]); c.selectLevel(0);
  c.selectGroup("Evaluations"); assert.deepEqual(c.ids(), ["child"]);
  c.render([parent, {...child, unread_result: false}]); assert.deepEqual(c.ids(), ["child"]);
  c.selectLevel(1); assert.deepEqual(c.ids(), []); c.selectLevel(0);
  c.page().querySelector('[data-action="dismiss"]').onclick({stopPropagation() {}}); assert.deepEqual(c.dismissed, ["child"]);
  c.render([parent, {...child, unread_result: false, unhandled_response: false, needs_attention: false}]);
  assert.deepEqual(c.ids(), []); c.selectLevel(2); assert.deepEqual(c.ids().sort(), ["child", "parent"]);
});
test("attention sorts stakes-first with single contextual row actions and keeps read responses until dismissal", () => {
  const c = setup(), items = [
    thread("old-blocker", {status: "needs input", turn_started_at: 100}),
    thread("new-findings", {unhandled_response: true, unread_result: true, response_classification: classified("findings"), turn_completion: {completed_at: 300}}),
    thread("middle-review", {unhandled_response: true, unread_result: true, response_classification: classified("review"), turn_completion: {completed_at: 200}}),
    thread("pinned-old", {pinned: true, unhandled_response: true, response_classification: classified("done"), turn_completion: {completed_at: 150}})];
  c.render(items);
  assert.deepEqual(c.ids(), ["old-blocker", "middle-review", "new-findings", "pinned-old"]);
  const cardFor = id => c.page().querySelectorAll(".ws-card").find(n => n.dataset.cardThread === id);
  // Sticky review shows Dismiss, never both Mark read and Dismiss.
  assert.ok(cardFor("middle-review").querySelector('[data-action="dismiss"]'));
  assert.equal(cardFor("middle-review").querySelector('[data-action="read"]'), null);
  // Unread informational findings shows Mark read first, never both.
  assert.ok(cardFor("new-findings").querySelector('[data-action="read"]'));
  assert.equal(cardFor("new-findings").querySelector('[data-action="dismiss"]'), null);
  cardFor("new-findings").querySelector('[data-action="read"]').onclick();
  assert.deepEqual(c.read, ["new-findings"]);
  c.render(items.map(t => t.thread_id === "new-findings" ? {...t, unread_result: false} : t));
  assert.deepEqual(c.ids(), ["old-blocker", "middle-review", "new-findings", "pinned-old"]);
  cardFor("new-findings").querySelector('[data-action="dismiss"]').onclick({stopPropagation() {}});
  assert.deepEqual(c.dismissed, ["new-findings"]);
});
test("empty attention columns remain visible, and running work takes precedence over prior input", () => {
  const c = setup(); c.render([]);
  assert(c.page().querySelector(".ws-empty"));
  assert.equal(WorkingSet.columnOf(thread("resumed", {response_state: "working", checkpoint: {next_actor: "user", next_action: "Old question"}})), "working");
  assert.equal(WorkingSet.columnOf(thread("handled", {work_phase: "finished", unhandled_response: false, unread_result: true})), null);
  assert.equal(WorkingSet.columnOf(thread("classified-done", {response_classification: classified("done"), unhandled_response: true, unread_result: false})), "working");
});
test("unhandled responses stay in Attention across classifications and phases", () => {
  const unread = {unread_result: true, unhandled_response: true};
  for (const phase of ["investigation", "planning", "implementation", "deployment", "finished"]) {
    const answer = thread("answer", {...unread, work_phase: phase, response_classification: classified("findings")});
    assert.equal(WorkingSet.levelOf(answer), 0, phase);
    assert.equal(WorkingSet.levelOf({...answer, unread_result: false}), 0, phase);
    const delivery = {...answer, response_classification: classified("done")};
    assert.equal(WorkingSet.levelOf(delivery), 0, phase);
    assert.equal(WorkingSet.levelOf({...delivery, unread_result: false}), 0, phase);
    assert.equal(WorkingSet.levelOf({...delivery, unhandled_response: false}), 2, phase);
    const update = {...answer, response_classification: classified("update")};
    assert.equal(WorkingSet.columnOf(update), "working", phase);
    assert.equal(WorkingSet.levelOf({...update, unread_result: false}), 0, phase);
  }
  for (const status of ["pending", "uncertain", "unavailable"]) {
    const unknown = thread("unknown", {...unread, response_classification: {status, choice: "done"}});
    assert.equal(WorkingSet.levelOf(unknown), 0, status);
    assert.equal(WorkingSet.levelOf({...unknown, work_phase: "finished"}), 0, status);
    assert.equal(WorkingSet.levelOf({...unknown, work_phase: "finished", checkpoint_stale: true}), 0, status);
  }
  assert.equal(WorkingSet.levelOf(thread("missing", unread)), 0);
});
test("classified blockers and required reviews stay above ordinary replies until handled", () => {
  const c = setup();
  for (const choice of ["blocked", "review"]) {
    const t = thread(choice, {unread_result: true, unhandled_response: true, response_classification: classified(choice)});
    c.render([t]); c.selectLevel(0);
    assert.deepEqual(c.ids(), [choice]);
    assert.equal(c.page().querySelector('[data-section="attention"]').querySelector(".ws-card").dataset.cardThread, choice);
    c.render([{...t, unread_result: false}]); assert.deepEqual(c.ids(), [choice]);
    c.render([{...t, unread_result: false, unhandled_response: false}]); assert.deepEqual(c.ids(), []);
    c.selectLevel(2); assert.deepEqual(c.ids(), [choice]);
  }
  const request = thread("permission", {status: "needs input", response_state: "input", unhandled_response: false,
    response_classification: classified("findings")});
  assert.equal(WorkingSet.columnOf(request), "blocked");
});
test("dismissed saved requests leave Focus attention and its map until new input is needed", () => {
  for (const reason of ["review", "blocked"]) {
    const c = setup(), request = thread("request", {response_state: "input", attention_reason: reason,
      work_phase: "validation", checkpoint: {next_actor: "user", next_action: "Check the Phone board."},
      needs_attention: true, unhandled_response: true, can_handle_response: true, unread_result: true});
    c.render([request]);
    assert.deepEqual(c.ids(), ["request"]);
    const dismissed = {...request, needs_attention: false, unhandled_response: false, can_handle_response: false};
    c.render([dismissed]);
    assert.deepEqual(c.ids(), []);
    assert.equal(WorkingSet.needsReply(dismissed), false);
    const cell = c.host.querySelectorAll(".ws-cell").find(n => n.dataset.group === "overview:all" && n.dataset.level === "0");
    assert.equal(cell.querySelector(".ws-cell-count").textContent, "");
    assert.equal(cell.querySelector(".ws-cell-action"), null);
    c.selectLevel(2);
    assert.deepEqual(c.ids(), ["request"]);
    assert.ok(c.page().querySelector('[data-section="phase-validation"]'));
    c.render([request]); c.selectLevel(0);
    assert.deepEqual(c.ids(), ["request"], "A changed request surfaces again");
    assert.equal(WorkingSet.columnOf({...dismissed, status: "needs input", needs_attention: true}), "blocked",
      "Live approval is independent of the saved request receipt");
    assert.equal(WorkingSet.columnOf({...dismissed, status: "running", response_state: "working"}), "working");
  }
});
test("due reminders and new Later activity remain visible in Attention", () => {
  const c = setup();
  const reminder = thread("reminder", {snooze_due: true, needs_attention: true, unhandled_response: false});
  const later = thread("later", {attention: "later", needs_attention: true, response_state: "reply", unhandled_response: true, can_handle_response: true});
  const stalled = thread("stalled", {status: "stalled", response_state: "action", needs_attention: true, unhandled_response: false});
  c.render([reminder, later, stalled]);
  assert.deepEqual(c.ids().sort(), ["later", "reminder", "stalled"]);
  assert.equal(WorkingSet.levelOf({...later, needs_attention: false}), 2);
  assert.equal(WorkingSet.levelOf({...reminder, snooze_due: false, needs_attention: false}), 2);
});
test("a response remains in Attention when read and leaves when handled", () => {
  const c = setup(), answer = thread("question", {unread_result: true, unhandled_response: true, response_classification: classified("findings")});
  c.render([{...answer, status: "running", response_state: "working"}]); assert.deepEqual(c.ids(), ["question"]);
  c.render([answer]); assert.deepEqual(c.ids(), ["question"]);
  c.page().querySelector('[data-action="read"]').onclick(); assert.deepEqual(c.read, ["question"]);
  c.render([{...answer, unread_result: false}]); assert.deepEqual(c.ids(), ["question"]);
  c.render([{...answer, unread_result: false, unhandled_response: false}]); assert.deepEqual(c.ids(), []);
  c.selectLevel(2); assert.deepEqual(c.ids(), ["question"]);
});
test("saved positions preserve all original levels and migrate two-level Idle to level three", () => {
  for (const [version, oldLevel, newLevel] of [[1, 0, 0], [1, 1, 1], [1, 2, 2], [2, 0, 0], [2, 1, 2]]) {
    const key = 'agent-coord.working-set:v' + version + ':["/work","all","active"]';
    const c = setup({data: new Map([[key, JSON.stringify({level: oldLevel, dimension: "domain", pageKey: "overview:all"})]])});
    c.render([thread("a")]); assert.equal(c.page().dataset.level, String(newLevel));
    assert.equal(c.host.querySelector("select").children.find(o => o.selected).value, "domain");
  }
});
test("groups initially sort by user work recency and keep position through completion and metadata changes", () => {
  const a = thread("a", {project_id: "a", project_name: "A", turn_started_at: 1000, updated_at: 999999});
  const b = thread("b", {project_id: "b", project_name: "B", turn_started_at: 2000});
  const groups = WorkingSet.derive([a, b]); assert.deepEqual(groups.map(g => g.key), ["overview:all", "group:b", "group:a"]);
  const next = WorkingSet.derive([{...a, turn_completion: {completed_at: 3000}}, b], {order: groups.slice(1).map(g => g.key)});
  assert.deepEqual(next.map(g => g.key), groups.map(g => g.key));
  const restarted = WorkingSet.derive([{...a, turn_started_at: 4000, turn_completion: {completed_at: 500}}, b]);
  assert.equal(restarted[1].key, "group:a");
});
test("pins follow recency without duplicating a thread", () => {
  const c = setup(), list = Array.from({length: 14}, (_, n) => thread(String(n), {created_at: 200 + n}));
  list[0].pinned = true; c.render(list); c.selectLevel(2);
  assert.equal(c.ids()[0], "13"); c.page().querySelector(".ws-more").onclick(); assert.equal(c.page().querySelectorAll(".ws-pin").length, 1);
});
test("fresh visits start at All groups / Attention; each child appears independently in its own state", () => {
  const c = setup(); c.render([thread("parent"), thread("child", {creation_mode: "orchestration", created_by_thread_id: "parent", unread_result: true}), thread("run", {response_state: "working"})]);
  assert.deepEqual(c.ids(), ["run"]); assert.equal(c.page().querySelector(".ws-page-title").textContent, "All groups");
  c.selectLevel(1); assert.deepEqual(c.ids(), ["child"]);
  assert.equal(c.page().querySelector(".ws-parent"), null, "creator identity belongs to the shared card renderer");
  c.selectLevel(0); assert.deepEqual(c.ids(), ["run"]);
  c.selectLevel(2); assert.deepEqual(c.ids(), ["parent"]); assert(c.page().querySelector(".ws-phase-board"));
});
test("read receipts move responses to Idle without changing phase or dismissing required input", () => {
  const c = setup(), t = thread("findings", {unread_result: true}); c.render([t]); c.selectLevel(1);
  c.page().querySelector(".ws-read").onclick(); assert.deepEqual(c.read, ["findings"]);
  c.render([{...t, unread_result: false}]); assert.deepEqual(c.ids(), []);
  c.selectLevel(2); assert.deepEqual(c.ids(), ["findings"]);
  assert.equal(c.page().querySelector(".ws-section-title").querySelector("h4").textContent, "Investigating");
  c.render([{...t, unread_result: false, checkpoint: {next_actor: "user", next_action: "Review"}}]);
  c.selectLevel(0); assert.deepEqual(c.ids(), ["findings"]);
});
test("aggregate cards omit group labels, and groups keep the level when their current state is empty", () => {
  const c = setup(); c.render([thread("a", {project_id: "a", project_name: "A", unread_result: true}), thread("b", {project_id: "b", project_name: "B"})]);
  c.selectLevel(1); assert.deepEqual(c.ids(), ["a"]);
  assert.equal(c.page().querySelector(".ws-group-link"), null);
  c.selectGroup("A"); assert.deepEqual(c.ids(), ["a"]);
  assert.equal(c.page().querySelector(".ws-page-title").textContent, "A");
  c.selectGroup("B"); assert.deepEqual(c.ids(), []); assert(c.page().querySelector(".ws-empty"));
  c.selectLevel(2); assert.deepEqual(c.ids(), ["b"]);
});
test("map cells count every idle thread, read or unread", () => {
  const c = setup(); c.render([thread("a", {project_id: "a", project_name: "A"}), thread("b", {project_id: "a", project_name: "A"})]);
  const idle = c.host.querySelectorAll(".ws-cell").find(n => n.dataset.group === "group:a" && n.dataset.level === "2");
  assert.equal(idle.querySelector(".ws-cell-count").textContent, "2"); assert.equal(idle.title, "A · Idle · 2 conversations");
});
test("Attention map totals include working and completed cards independently of unread and action counts", () => {
  const c = setup(), working = thread("working", {response_state: "working"});
  const done = thread("done", {work_phase: "finished", unhandled_response: true});
  const cell = () => c.host.querySelectorAll(".ws-cell").find(n => n.dataset.group === "overview:all" && n.dataset.level === "0");
  c.render([working, done]);
  assert.equal(c.ids().length, 2);
  assert.equal(cell().querySelector(".ws-cell-count").textContent, "2");
  assert.equal(cell().title, "All groups · Attention · 2 conversations");
  assert.equal(cell().querySelector(".ws-cell-unread"), null);
  assert.equal(cell().querySelector(".ws-cell-need"), null);
  assert.equal(cell().querySelector(".ws-cell-need-mark"), null);
  const blocked = thread("blocked", {status: "needs input", unread_result: true});
  const review = thread("review", {unhandled_response: true, response_classification: classified("review")});
  c.render([working, {...done, unread_result: true}, blocked, review]);
  assert.equal(cell().querySelector(".ws-cell-count").textContent, "4");
  assert.equal(cell().title, "All groups · Attention · 4 conversations · 2 unread · 1 blocked · 1 needing attention");
  assert.equal(cell().attrs["aria-label"], cell().title);
  assert(cell().classList.contains("ws-selected"));
  assert.equal(cell().querySelector(".ws-cell-unread").attrs["aria-hidden"], "true");
  assert.equal(cell().querySelector(".ws-cell-need").textContent, "2 need you");
  assert.equal(cell().querySelector(".ws-cell-need-mark"), null, "no orange diamond mark that could be confused with failure");
  c.render([working, done, {...blocked, unread_result: false}, review]);
  assert.equal(cell().querySelector(".ws-cell-count").textContent, "4");
  assert.equal(cell().querySelector(".ws-cell-unread"), null);
  assert.equal(cell().querySelector(".ws-cell-need").textContent, "2 need you", "reading a request does not resolve it");
  c.render([working, done, thread("blocked"), {...review, unhandled_response: false}]);
  assert.equal(cell().querySelector(".ws-cell-count").textContent, "2");
  assert.equal(cell().querySelector(".ws-cell-need"), null);
  assert.equal(cell().querySelector(".ws-cell-need-mark"), null);
});
test("map signals stay local to each group and state, including unread checkpoints and empty cells", () => {
  const c = setup(), a = {project_id: "a", project_name: "A"}, b = {project_id: "b", project_name: "B"};
  const answer = thread("answer", {...a, unread_result: true});
  const checkpoint = thread("checkpoint", {...a, unread: true});
  const cell = (group, level) => c.host.querySelectorAll(".ws-cell").find(n => n.dataset.group === group && n.dataset.level === String(level));
  c.render([answer, checkpoint, thread("read", b)]);
  assert.equal(cell("group:a", 1).querySelector(".ws-cell-count").textContent, "1");
  assert.equal(cell("group:a", 1).title, "A · Replies to read · 1 conversation · 1 unread");
  assert(cell("group:a", 1).querySelector(".ws-cell-unread"));
  assert.equal(cell("group:a", 1).querySelector(".ws-cell-action"), null);
  assert.equal(cell("group:a", 2).title, "A · Idle · 1 conversation · 1 unread");
  assert(cell("group:a", 2).querySelector(".ws-cell-unread"));
  assert.equal(cell("group:b", 2).querySelector(".ws-cell-unread"), null);
  assert.equal(cell("group:b", 1).querySelector(".ws-cell-count").textContent, "");
  assert.equal(cell("group:b", 1).title, "B · Replies to read · Empty");
  assert.equal(cell("group:b", 1).querySelector(".ws-cell-unread"), null);
  assert.equal(cell("group:b", 1).querySelector(".ws-cell-action"), null);
  c.render([{...answer, unread_result: false}, {...checkpoint, unread: false}, thread("read", b)]);
  assert.equal(cell("group:a", 1).title, "A · Replies to read · Empty");
  assert.equal(cell("group:a", 2).title, "A · Idle · 2 conversations");
  assert.equal(cell("group:a", 2).querySelector(".ws-cell-unread"), null);
  assert.equal(cell("overview:all", 2).querySelector(".ws-cell-count").textContent, "3");
});
test("top tabs and map cells share group selection without resetting the level", () => {
  const list = [thread("a", {project_id: "a", project_name: "A"}), thread("b", {project_id: "b", project_name: "B"})];
  const changes = [], c = setup({onGroupChange: id => changes.push(id)});
  c.render(list, {selectedGroup: "a", view: "group-a"});
  assert.equal(c.page().dataset.key, "group:a");
  assert.equal(c.host.querySelector(".ws-group-nav"), null);
  assert.equal(c.host.querySelector('[aria-label="Choose group"]'), null);
  c.selectLevel(2); assert.deepEqual(changes, []);
  c.render(list, {selectedGroup: "b", view: "group-b"});
  assert.deepEqual(c.ids(), ["b"]); assert.equal(c.page().dataset.level, "2");
  assert.deepEqual(changes, []); // Rendering a tab selection must not activate it again.
  c.selectGroup("A"); assert.deepEqual(changes, ["a"]);
  c.render(list, {selectedGroup: "a", view: "group-a"});
  assert.deepEqual(c.ids(), ["a"]); assert.equal(c.page().dataset.level, "2");
  c.selectGroup("All groups"); assert.deepEqual(changes, ["a", null]);
  c.render(list, {selectedGroup: null, view: "all"});
  assert.equal(c.page().dataset.key, "overview:all");
  c.key("ArrowRight"); assert.equal(changes.at(-1), "a");
});
test("selected empty groups stay selected, and top tabs override a restored map position", () => {
  const c = setup(); c.render([thread("a", {project_id: "a", project_name: "A"})]); c.selectGroup("A");
  const reload = setup({data: c.data});
  reload.render([], {selectedGroup: "empty", groupName: "Empty group", view: "group-empty"});
  assert.equal(reload.page().dataset.key, "group:empty");
  assert.equal(reload.page().querySelector(".ws-page-title").textContent, "Empty group");
  assert(reload.page().querySelector(".ws-empty"));
  reload.render([], {selectedGroup: null, view: "all"});
  assert.equal(reload.page().dataset.key, "overview:all");
});
test("Ungrouped remains reachable under the All conversations tab", () => {
  const changes = [], c = setup({onGroupChange: id => changes.push(id)});
  const list = [thread("a", {project_id: "a", project_name: "A"}), thread("loose")];
  c.render(list, {selectedGroup: "a", view: "group-a"}); c.selectGroup("Ungrouped");
  assert.deepEqual(changes, [null]);
  c.render(list, {selectedGroup: null, view: "all"});
  assert.equal(c.page().dataset.key, "ungrouped:/work");
});
test("domain and workspace maps use All conversations; choosing a group tab returns to groups", () => {
  const changes = [], c = setup({onGroupChange: id => changes.push(id)});
  const list = [thread("a", {project_id: "a", project_name: "A", domain: "web"})];
  c.render(list, {selectedGroup: "a", view: "group-a"});
  c.key("g"); assert.deepEqual(changes, [null]);
  c.render(list, {selectedGroup: null, view: "all"});
  c.key("ArrowRight"); assert.equal(c.page().dataset.key, "domain:web");
  assert.deepEqual(changes, [null]);
  c.render(list, {selectedGroup: "a", view: "group-a"});
  assert.equal(c.page().dataset.key, "group:a");
});
test("saved navigation survives reload, remains workspace-specific, and removed groups fall back to All groups", () => {
  const c = setup(), list = [thread("a", {project_id: "a", project_name: "A"})]; c.render(list); c.selectLevel(2); c.selectGroup("A");
  const reloaded = setup({data: c.data}); reloaded.render(list); assert.deepEqual(reloaded.ids(), ["a"]);
  assert.equal(reloaded.page().querySelector(".ws-page-title").textContent, "A");
  reloaded.render([thread("other", {unread_result: true})], {workspace: "/other"});
  assert.equal(reloaded.page().dataset.level, "0"); reloaded.selectLevel(1); assert.deepEqual(reloaded.ids(), ["other"]);
  reloaded.render(list); assert.equal(reloaded.page().querySelector(".ws-page-title").textContent, "A");
  reloaded.render([thread("replacement")]); assert.equal(reloaded.page().querySelector(".ws-page-title").textContent, "All groups");
});
test("Later and Closed open Idle initially; corrupt or unavailable storage leaves navigation usable", () => {
  for (const placement of ["later", "archived"]) { const c = setup(); c.render([thread("parked", {attention: placement})], {placement}); assert.deepEqual(c.ids(), ["parked"]); }
  const c = setup({broken: true}); c.render([thread("a")]); c.selectLevel(2); c.render([thread("b")], {workspace: "/other"}); c.render([thread("a")]); assert.deepEqual(c.ids(), ["a"]);
  const bad = setup({data: new Map([['agent-coord.working-set:v1:["/work","all","active"]', 'null']])}); bad.render([]); assert.equal(bad.page().dataset.level, "0");
});
test("per-section caps expand and collapse without hiding groups or losing membership", () => {
  const c = setup(), list = Array.from({length: 16}, (_, n) => thread(String(n), {project_id: "a", project_name: "A", unread_result: true}));
  c.render(list); c.selectLevel(1); assert.equal(c.ids().length, 12); c.page().querySelector(".ws-more").onclick(); assert.equal(c.ids().length, 16);
  c.page().querySelector(".ws-more").onclick(); assert.equal(c.ids().length, 12);
  assert.equal(c.host.querySelectorAll(".ws-cell").length, 6);
});
test("polling retains page scroll and focus, and unchanged renders keep the DOM", () => {
  const c = setup(), t = thread("reply", {unread_result: true}); c.render([t]); c.selectLevel(1);
  const oldPage = c.page(); oldPage.scrollTop = 145; const control = oldPage.querySelector("button"); control.focus();
  c.render([t]); assert.equal(c.page(), oldPage);
  c.render([{...t, title: "Updated"}]); assert.equal(c.page().scrollTop, 145); assert.equal(c.doc.activeElement.dataset.thread, "reply");
  c.selectLevel(2); c.selectLevel(1); assert.equal(c.page().scrollTop, 145);
  assert.equal(c.observers.length, 1);
});
test("keyboard navigation is scoped to the visible overview and leaves forms, menus and modifiers alone", () => {
  const c = setup(); c.render([thread("a")]); assert(c.key("ArrowDown").prevented); assert.deepEqual(c.ids(), ["a"]);
  assert(c.key("ArrowDown").prevented); assert.deepEqual(c.ids(), ["a"]);
  for (const tag of ["input", "textarea", "button", "select", "summary", "a"]) assert(!c.key("ArrowUp", c.doc.createElement(tag)).prevented);
  assert(!c.key("ArrowUp", c.doc.body, {ctrlKey: true}).prevented);
  c.doc.modal = true; assert(!c.key("ArrowUp").prevented); c.doc.modal = false;
  c.enable(false); assert(!c.key("ArrowUp").prevented); c.enable(true);
  c.host.hidden = true; assert(!c.key("ArrowUp").prevented); c.host.hidden = false;
  c.key("g"); assert(c.data.values().some(v => JSON.parse(v).dimension === "domain"));
});
test("up/down skips empty Replies only in the current group and filtered view", () => {
  const c = setup(), reply = thread("reply", {project_id: "a", project_name: "A", unread_result: true});
  const idle = thread("idle", {project_id: "b", project_name: "B"});
  c.render([reply, idle]);
  c.key("ArrowDown"); assert.equal(c.page().dataset.level, "1");
  c.key("ArrowDown"); assert.equal(c.page().dataset.level, "2");
  c.key("ArrowUp"); assert.equal(c.page().dataset.level, "1");
  c.selectGroup("B"); c.selectLevel(0);
  c.key("ArrowDown"); assert.equal(c.page().dataset.level, "2");
  c.key("ArrowDown"); assert.equal(c.page().dataset.level, "2");
  c.key("ArrowUp"); assert.equal(c.page().dataset.level, "0");
  c.key("ArrowUp"); assert.equal(c.page().dataset.level, "0");
  c.selectGroup("A"); c.key("ArrowDown"); assert.deepEqual(c.ids(), ["reply"]);
  c.render([idle], {view: "filtered"});
  c.key("ArrowDown"); assert.equal(c.page().dataset.level, "2");
  c.key("ArrowUp"); assert.equal(c.page().dataset.level, "0");
});
test("reading the last reply stays on Replies and empty map cells remain selectable", () => {
  const c = setup(), reply = thread("reply", {unread_result: true});
  c.render([reply]); c.key("ArrowDown"); assert.equal(c.page().dataset.level, "1");
  c.render([{...reply, unread_result: false}]);
  assert.equal(c.page().dataset.level, "1"); assert.deepEqual(c.ids(), []);
  assert.equal(c.host.querySelectorAll(".ws-level").length, 3);
  c.key("ArrowUp"); assert.equal(c.page().dataset.level, "0");
  const emptyCell = c.host.querySelectorAll(".ws-cell").find(n => n.dataset.group === "overview:all" && n.dataset.level === "1");
  emptyCell.onclick(); assert.equal(c.page().dataset.level, "1");
  c.key("ArrowDown"); assert.equal(c.page().dataset.level, "2");
  c.selectLevel(1); assert.equal(c.page().dataset.level, "1");
  c.key("ArrowDown"); assert.equal(c.page().dataset.level, "2");
  c.key("ArrowUp"); assert.equal(c.page().dataset.level, "0");
});
test("wheel gestures scroll cards before switching states, honor cooldown and preserve browser zoom", () => {
  const c = setup(); c.render([thread("a", {unread_result: true})]);
  const page = c.page(), viewport = c.host.querySelector(".ws-viewport"); page.scrollHeight = 1500;
  const native = c.event({deltaY: 200}); viewport.emit("wheel", native); assert(!native.prevented); assert.equal(c.page().dataset.level, "0");
  page.scrollTop = 800; c.advance(400); viewport.emit("wheel", c.event({deltaY: 10, deltaMode: 1})); assert.equal(c.page().dataset.level, "1");
  c.advance(1000); viewport.emit("wheel", c.event({deltaY: -250, ctrlKey: true})); assert.equal(c.page().dataset.level, "1");
  viewport.emit("wheel", c.event({deltaY: -250})); assert.equal(c.page().dataset.level, "0");
});
test("touch scroll does not unexpectedly change levels; an edge swipe does", () => {
  const c = setup(); c.render([thread("a", {unread_result: true})]); const viewport = c.host.querySelector(".ws-viewport");
  c.selectLevel(1);
  const start = () => viewport.emit("touchstart", {target: c.page(), touches: [{clientX: 100, clientY: 300}]});
  const end = () => viewport.emit("touchend", {changedTouches: [{clientX: 100, clientY: 450}]});
  start(); c.page().scrollTop = 100; end(); assert.equal(c.page().dataset.level, "1");
  c.page().scrollTop = 0; start(); end(); assert.equal(c.page().dataset.level, "0");
});
test("horizontal gestures navigate groups from the attention list", () => {
  const c = setup(); c.render([thread("a", {project_id: "a", project_name: "A", unhandled_response: true})]);
  const viewport = c.host.querySelector(".ws-viewport");
  viewport.emit("touchstart", {target: c.page(), touches: [{clientX: 300, clientY: 100}]});
  viewport.emit("touchend", {changedTouches: [{clientX: 100, clientY: 100}]});
  assert.equal(c.page().querySelector(".ws-page-title").textContent, "A");
});
test("grouping changes reset to the aggregate and restore on reload; large inventories build only neighbors", () => {
  const c = setup(), list = Array.from({length: 40}, (_, n) => thread("t" + n, {project_id: String(n), project_name: "G" + n, domain: "d" + n}));
  c.render(list); assert.equal(c.host.querySelectorAll(".ws-page").length, 6); assert.equal(c.host.querySelectorAll(".ws-cell").length, 123);
  c.key("g"); const reload = setup({data: c.data}); reload.render(list);
  assert.equal(reload.host.querySelector("select").children.find(o => o.selected).value, "domain");
  c.ui.destroy(); assert.equal(c.observers[0].disconnected, true); assert.equal(c.host.children.length, 0); assert.equal(c.doc.events.keydown, undefined);
});
test("production integration shares cards and uses seen receipt IDs without marking a request handled", async () => {
  const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");
  const nodes = {"atlas-overview": {hidden: false}, "working-set-overview": {hidden: true}, overview: {classList: {toggle() {}}}, welcome: {hidden: false}, view: {value: "active"}};
  let config, options, rendered; const calls = [], state = {overviewLayout: {mode: "working-set"}, projectCwd: "/work", listSignature: "rev"};
  const c = {state, document: {}, window: {}, savedViews: {activeId: "all", openGroup: id => calls.push(["group", id])}, $: id => nodes[id],
    WorkingSet: {create(value) { config = value; return {render(t, host, opts) { options = opts; rendered = t; }}; }},
    threadCard: (...args) => calls.push(args), action: f => f(), select: id => calls.push(["open", id]),
    threadPath: id => "threads/" + id, api: async (...args) => calls.push(args), refreshList: async () => calls.push(["refresh"]),
    markThreadHandled: async item => calls.push(["dismiss", item])};
  vm.createContext(c); vm.runInContext(source.slice(source.indexOf("function renderOverviewLayout("), source.indexOf("function upcomingSchedules(")), c);
  vm.runInContext(source.slice(source.indexOf("async function markThreadRead("), source.indexOf("async function toggleThreadLater(")), c);
  c.renderOverviewLayout([]); assert.equal(nodes["atlas-overview"].hidden, true); assert.equal(nodes["working-set-overview"].hidden, false); assert.equal(nodes.overview.hidden, true);
  assert.equal(options.workspace, "/work");
  assert.equal(options.selectedGroup, null);
  const inventory = [thread("a"), thread("b")];
  c.savedViews.activeId = "group-a";
  c.renderOverviewLayout([inventory[0]], [], inventory);
  assert.equal(rendered, inventory); assert.equal(options.selectedGroup, "a");
  await config.onGroupChange("b"); assert.deepEqual(calls.pop(), ["group", "b"]);
  await config.onGroupChange(null); assert.deepEqual(calls.pop(), ["group", null]);
  const t = thread("a", {attention_target_thread_id: "parent", checkpoint: {id: 8}, turn_completion: {id: 12}});
  config.renderCard(t, true); assert.equal(calls[0][0].attention_target_thread_id, null); assert.equal(calls[0][2], true);
  assert.equal(calls[0][0].can_handle_response, false);
  await config.onRead(t); assert.equal(calls[1][0], "threads/a");
  assert.equal(JSON.stringify(calls[1][1]), JSON.stringify({seen: true, auto_handle: true, seen_checkpoint_id: 8, seen_completion_id: 12}));
  assert(!Object.hasOwn(calls[1][1], "handled"));
  calls.length = 0; await config.onDismiss(t);
  assert.deepEqual(calls[0], ["dismiss", t]);
});
test("Focus cleans literal Markdown in previews, deduplicates pins, distinguishes update reasons, and suppresses repeated Idle phase labels", () => {
  const c = setup();
  const doc = c.doc;
  const richUi = WorkingSet.create({
    document: doc,
    window: {performance: {now: () => 1000}, setTimeout: () => 1, clearTimeout() {}, ResizeObserver: class { observe() {} disconnect() {} }},
    storage: null,
    renderCard(t, needs) {
      const card = doc.createElement("div"); card.className = "thread-card";
      const btn = doc.createElement("button"); btn.className = "session"; btn.dataset.thread = t.thread_id;
      const title = doc.createElement("div"); title.className = "session-title";
      const state = doc.createElement("span");
      state.className = t.response_state === "working" ? "sr-only" : "card-state";
      state.textContent = t.response_state === "working" ? "Working" : t.work_phase === "finished" ? "Done" : "Planning";
      title.append(state);
      const summary = doc.createElement("p"); summary.className = "work-summary";
      summary.textContent = t.checkpoint?.summary || ""; summary.title = summary.textContent;
      const next = doc.createElement("div"); next.className = "next-action";
      const copy = doc.createElement("span"); copy.className = "next-copy";
      const textNode = {nodeType: 3, textContent: t.checkpoint?.next_action || ""};
      copy.childNodes = [textNode]; next.title = t.checkpoint?.next_action || ""; next.append(copy);
      const meta = doc.createElement("div"); meta.className = "card-meta";
      if (t.pinned && needs) {
        const pin = doc.createElement("span"); pin.className = "placement-label"; pin.textContent = "Pinned"; meta.append(pin);
      }
      btn.append(title, summary, next, meta);
      card.append(btn);
      return card;
    },
    onRead() {}, onDismiss() {},
  });
  const host = doc.createElement("section"); host.hidden = false; doc.body.append(host);
  const items = [
    thread("review", {project_id: "g1", project_name: "Ops", pinned: true, attention_reason: "review", unhandled_response: true, unread_result: true,
      checkpoint: {next_actor: "user", next_action: "Approve **Saturday** hours", summary: "Covers **six branches** and `rota.csv`."}}),
    thread("update", {project_id: "g2", project_name: "Events", work_phase: "finished", attention_reason: "update", unhandled_response: true, unread_result: true,
      checkpoint: {summary: "Completed **all** deliveries."}}),
    thread("active", {project_id: "g1", project_name: "Ops", status: "running", response_state: "working", checkpoint: {summary: "Importing `records.json`"}}),
    thread("idle", {project_id: "g2", project_name: "Events", work_phase: "planning", pinned: true, checkpoint: {summary: "Draft ready."}}),
  ];
  richUi.render(items, host, {workspace: "/work"});
  const activePage = () => host.querySelectorAll(".ws-page").find(p => p.attrs["aria-hidden"] === "false");
  const reviewCard = activePage().querySelector('[data-card-thread="review"]');
  assert.equal(reviewCard.dataset.wsTier, "review");
  assert.equal(reviewCard.querySelector(".work-summary").textContent, "Covers six branches and rota.csv.");
  assert.equal(reviewCard.querySelector(".next-copy").childNodes[0].textContent, "Approve Saturday hours");
  assert.equal(reviewCard.querySelectorAll(".ws-pin").length, 1);
  assert.equal(reviewCard.querySelector(".ws-card-group").textContent, "Ops");
  const updateCard = activePage().querySelector('[data-card-thread="update"]');
  assert.equal(updateCard.dataset.wsTier, "update");
  assert.equal(updateCard.querySelector(".card-state").textContent, "Unread update");
  assert.equal(updateCard.querySelector(".ws-meta-phase").textContent, "Done");
  assert.ok(updateCard.querySelector(".card-actions").querySelector('[data-action="read"]'), "Mark read lives inside card-actions");
  assert.equal(updateCard.querySelector(".ws-card-links"), null);
  const workingCard = activePage().querySelector('[data-card-thread="active"]');
  assert.equal(workingCard.dataset.wsTier, "working");
  assert.ok(workingCard.querySelector(".card-state").classList.contains("ws-state-working"));
  host.querySelectorAll(".ws-level")[2].onclick();
  const idleCard = activePage().querySelector('[data-card-thread="idle"]');
  assert.equal(idleCard.dataset.wsTier, "idle");
  assert.equal(idleCard.querySelector(".card-state").hidden, true, "Redundant Idle phase badge is hidden");
  assert.equal(idleCard.querySelectorAll(".ws-pin").length, 1);
  richUi.destroy();
});
test("Focus marks neighbor pages inert, preserves nav focus and scroll on refresh, and guards shifted clicks", () => {
  const c = setup();
  const list = [
    thread("a", {project_id: "g1", project_name: "Alpha", unhandled_response: true, attention_reason: "blocked"}),
    thread("b", {project_id: "g2", project_name: "Beta", unhandled_response: true, attention_reason: "review"}),
  ];
  c.render(list);
  const neighbor = c.host.querySelectorAll(".ws-page").find(p => p.attrs["aria-hidden"] === "true");
  assert.equal(neighbor.inert, true, "Neighbor scrollable pages stay inert out of Tab order");
  const cell = c.host.querySelectorAll(".ws-cell").find(n => n.dataset.group === "group:g1" && n.dataset.level === "0");
  cell.focus();
  c.page().scrollTop = 90;
  c.render(list.map(t => ({...t, updated_at: t.updated_at + 60})));
  assert.equal(c.doc.activeElement.dataset.group, "group:g1");
  assert.equal(c.doc.activeElement.dataset.level, "0");
  assert.equal(c.page().scrollTop, 90);
  // Shifted pressed target: pointerdown on thread a dismiss, click lands on thread b dismiss -> suppressed
  const btnA = c.page().querySelector('[data-card-thread="a"]').querySelector('[data-action="dismiss"]');
  const btnB = c.page().querySelector('[data-card-thread="b"]').querySelector('[data-action="dismiss"]');
  c.host.emit("pointerdown", {target: btnA});
  let prevented = false, stopped = false;
  c.host.emit("click", {detail: 1, target: btnB, preventDefault() { prevented = true; }, stopPropagation() { stopped = true; }});
  assert.equal(prevented, true);
  assert.equal(stopped, true);
  // Boundary wheel upward at Attention (level 0) passes through without preventDefault
  const upAtTop = c.event({deltaY: -180});
  c.host.querySelector(".ws-viewport").emit("wheel", upAtTop);
  assert.equal(upAtTop.prevented, undefined);
});
test("Focus keyboard activation reveals obscured actions before activating, guards repeats and stale releases, and preserves visible single-press and native select", () => {
  const c = setup();
  const list = [
    thread("dismissable", {unhandled_response: true, attention_reason: "blocked"}),
    thread("readable", {unhandled_response: true, unread_result: true, attention_reason: "update"}),
  ];
  c.render(list);
  let visibleTarget = null;
  c.doc.elementFromPoint = () => visibleTarget;
  const makeRect = () => ({left: 10, top: 10, width: 80, height: 36, right: 90, bottom: 46});
  const wireControl = el => {
    el.getBoundingClientRect = makeRect;
    el.scrolledIntoView = 0;
    el.scrollIntoView = () => { el.scrolledIntoView++; visibleTarget = el; };
    return el;
  };
  const keyEvt = (key, target, extra = {}) => ({
    key, target, repeat: false, metaKey: false, ctrlKey: false, altKey: false, isComposing: false,
    prevented: false, stopped: false,
    preventDefault() { this.prevented = true; },
    stopPropagation() { this.stopped = true; },
    ...extra,
  });
  const clickEvt = target => ({
    detail: 0, target, prevented: false, stopped: false,
    preventDefault() { this.prevented = true; },
    stopPropagation() { this.stopped = true; },
  });

  // 1. Obscured Dismiss: first Enter reveals only; repeat Enter stays blocked; fresh Enter activates; same for Space.
  const dismissBtn = wireControl(c.page().querySelector('[data-card-thread="dismissable"]').querySelector('[data-action="dismiss"]'));
  dismissBtn.focus();
  visibleTarget = null;
  const firstEnter = keyEvt("Enter", dismissBtn);
  c.host.emit("keydown", firstEnter);
  assert.equal(firstEnter.prevented, true);
  assert.equal(dismissBtn.scrolledIntoView, 1);
  assert.equal(c.doc.activeElement, dismissBtn);
  const repeatEnter = keyEvt("Enter", dismissBtn, {repeat: true});
  c.host.emit("keydown", repeatEnter);
  assert.equal(repeatEnter.prevented, true, "Held Enter repeat must not activate after reveal");
  const blockedClick = clickEvt(dismissBtn);
  c.host.emit("click", blockedClick);
  assert.equal(blockedClick.prevented, true);
  c.host.emit("keyup", keyEvt("Enter", dismissBtn));
  // Fresh Enter now sees visibleTarget === dismissBtn -> single-press allowed
  const secondEnter = keyEvt("Enter", dismissBtn);
  c.host.emit("keydown", secondEnter);
  assert.equal(secondEnter.prevented, false);
  const allowedClick = clickEvt(dismissBtn);
  c.host.emit("click", allowedClick);
  assert.equal(allowedClick.prevented, false);
  c.host.emit("keyup", keyEvt("Enter", dismissBtn));

  // 2. Obscured Mark read and thread open (.session) with Space: first press reveals, keyup blocked, second press activates.
  for (const target of [
    wireControl(c.page().querySelector('[data-card-thread="readable"]').querySelector('[data-action="read"]')),
    wireControl(c.page().querySelector('[data-card-thread="dismissable"]').querySelector(".session")),
  ]) {
    target.focus();
    visibleTarget = null;
    const d1 = keyEvt(" ", target);
    c.host.emit("keydown", d1);
    assert.equal(d1.prevented, true);
    assert.equal(target.scrolledIntoView, 1);
    const u1 = keyEvt(" ", target);
    c.host.emit("keyup", u1);
    assert.equal(u1.prevented, true);
    const c1 = clickEvt(target);
    c.host.emit("click", c1);
    assert.equal(c1.prevented, true);
    // Simulate timer flush (new fresh press resets prior state)
    const d2 = keyEvt(" ", target);
    c.host.emit("keydown", d2);
    assert.equal(d2.prevented, false);
    const u2 = keyEvt(" ", target);
    c.host.emit("keyup", u2);
    assert.equal(u2.prevented, false);
    const c2 = clickEvt(target);
    c.host.emit("click", c2);
    assert.equal(c2.prevented, false);
  }

  // 3. Stale Space release after a live refresh invalidates the held press.
  const openBtn = wireControl(c.page().querySelector('[data-card-thread="dismissable"]').querySelector(".session"));
  openBtn.focus();
  visibleTarget = openBtn;
  const downBeforeRefresh = keyEvt(" ", openBtn);
  c.host.emit("keydown", downBeforeRefresh);
  assert.equal(downBeforeRefresh.prevented, false);
  c.render(list.map(t => ({...t, updated_at: t.updated_at + 10})));
  const refreshedBtn = wireControl(c.page().querySelector('[data-card-thread="dismissable"]').querySelector(".session"));
  visibleTarget = refreshedBtn;
  const staleUp = keyEvt(" ", refreshedBtn);
  c.host.emit("keyup", staleUp);
  assert.equal(staleUp.prevented, true, "Release after refresh must not fire a stale activation");
  const staleClick = clickEvt(refreshedBtn);
  c.host.emit("click", staleClick);
  assert.equal(staleClick.prevented, true);

  // 4. Native grouping <select> is never intercepted by keyboard activation guards.
  const selectEl = c.host.querySelector(".ws-map-foot").querySelector("select");
  visibleTarget = null;
  const selectSpace = keyEvt(" ", selectEl);
  c.host.emit("keydown", selectSpace);
  assert.equal(selectSpace.prevented, false);
});
test("Focus navigator distinguishes independent needs-you and unread counts without repeating summaries and updates live across read and dismiss", () => {
  const c = setup();
  const list = [
    thread("ask", {project_id: "g1", project_name: "Branch operations", status: "needs input", response_state: "input"}),
    thread("review", {project_id: "g1", project_name: "Branch operations", unhandled_response: true, unread_result: true, attention_reason: "review"}),
    thread("failed", {project_id: "g2", project_name: "Reader services", response_state: "failed", unhandled_response: true, unread_result: true, attention_reason: "blocked"}),
    thread("update", {project_id: "g2", project_name: "Reader services", unhandled_response: true, unread_result: true, attention_reason: "update"}),
    thread("working", {project_id: "g3", project_name: "Collections", status: "running", response_state: "working"}),
    thread("idle-one", {project_id: "g3", project_name: "Collections"}),
  ];
  c.render(list);
  const levels = () => c.host.querySelectorAll(".ws-level");
  const paneSummaryText = idx => {
    const page = c.host.querySelectorAll(".ws-page").find(p => p.dataset.level === String(idx) && p.dataset.index === String(c.page().dataset.index));
    return page.querySelector(".ws-level-summary").querySelectorAll(".ws-need-text, .ws-unread-text").map(n => n.textContent);
  };
  // Unified desktop navigator places the 3 .ws-level controls directly in .ws-matrix-head without a duplicate .ws-labels list
  assert.equal(c.host.querySelector(".ws-labels"), null, "desktop omits duplicated .ws-labels list");
  assert.equal(c.host.querySelector(".ws-matrix-head").querySelectorAll(".ws-level").length, 3);
  // All groups Attention: 5 total (3 need you, 3 unread -> 3+3=6 > 5 proving independence); Replies to read: 3 total (2 need you)
  assert.equal(levels()[0].querySelector(".ws-level-count").textContent, "5");
  assert.deepEqual(paneSummaryText(0), ["3 need you", "3 unread"]);
  assert.match(levels()[0].getAttribute("aria-label"), /5 conversations · 3 need you · 3 unread/);
  assert.equal(levels()[1].querySelector(".ws-level-count").textContent, "3");
  assert.deepEqual(paneSummaryText(1), ["2 need you"]);
  assert.match(levels()[1].getAttribute("aria-label"), /3 conversations · 2 need you/);
  assert.equal(levels()[2].querySelector(".ws-level-count").textContent, "1");
  assert.deepEqual(paneSummaryText(2), []);
  // Named group cells carry explicit short language ("2 need you") and non-color unread/action cues without cryptic "!N" codes
  const cellOf = (g, l) => c.host.querySelectorAll(".ws-cell").find(n => n.dataset.group === g && n.dataset.level === String(l));
  const cellNeedText = cell => cell.querySelector(".ws-cell-need")?.textContent || "";
  assert.equal(cellNeedText(cellOf("group:g1", 0)), "2 need you");
  assert.equal(cellOf("group:g1", 0).querySelector(".ws-cell-need-mark"), null);
  assert.equal(cellNeedText(cellOf("group:g2", 0)), "1 needs you");
  assert.equal(cellOf("group:g3", 0).querySelector(".ws-cell-need"), null);
  assert.equal(cellOf("group:g3", 1).querySelector(".ws-cell-unread"), null, "working-only group has no unread cue in Replies");
  // Replies cells avoid repeating orange need-you phrases (communicated in selected Replies summary, cell aria-label, and concise key)
  assert.equal(cellNeedText(cellOf("overview:all", 1)), "");
  assert.ok(cellOf("overview:all", 1).querySelector(".ws-cell-unread"));
  assert.match(cellOf("overview:all", 1).getAttribute("aria-label"), /1 blocked · 1 needing attention/);
  assert.equal(cellNeedText(cellOf("group:g2", 1)), "");
  assert.ok(cellOf("group:g2", 1).querySelector(".ws-cell-unread"));
  assert.match(cellOf("group:g2", 1).getAttribute("aria-label"), /1 blocked/);
  assert.ok(c.host.querySelector(".ws-matrix-head").querySelector("select"), "desktop combines native Group by selector in sticky header");
  const chooser = c.host.querySelector(".ws-chooser");
  const matrixIdx = chooser.children.findIndex(n => n.classList?.contains("ws-matrix"));
  const legendIdx = chooser.children.findIndex(n => n.classList?.contains("ws-map-legend"));
  assert.equal(legendIdx, matrixIdx + 1, "inline table key sits immediately after the group table");
  assert.equal(c.host.querySelector(".ws-matrix").dataset.selectedLevel, "0");
  assert.equal(c.host.querySelector(".ws-map-shortcuts").textContent, "↑↓ states · ←→ groups · g group by · / search");
  // Running thread with unread=true and zero Replies marks data-attn-only-unread so unread cue stays visible
  c.render([...list, thread("run-unread", {project_id: "g4", project_name: "Alerts", status: "running", response_state: "working", unread: true})]);
  assert.equal(cellOf("group:g4", 0).dataset.attnOnlyUnread, "true");
  assert.ok(cellOf("group:g4", 0).querySelector(".ws-cell-unread"));
  c.render(list);
  // Switching selected group to Reader services shows 2 total, 1 needs you, 2 unread (1+2 > 2)
  cellOf("group:g2", 0).onclick();
  assert.equal(levels()[0].querySelector(".ws-level-count").textContent, "2");
  assert.deepEqual(paneSummaryText(0), ["1 needs you", "2 unread"]);
  // Switching to working-only Collections shows neutral total with zero sublines
  cellOf("group:g3", 0).onclick();
  assert.equal(levels()[0].querySelector(".ws-level-count").textContent, "1");
  assert.deepEqual(paneSummaryText(0), []);
  // Return to All groups and verify Dismiss vs Mark read live updates
  cellOf("overview:all", 0).onclick();
  const afterDismiss = list.map(t => t.thread_id === "failed" ? {...t, response_state: "idle", unhandled_response: false, unread_result: false, attention_reason: null} : t);
  c.render(afterDismiss);
  assert.equal(levels()[0].querySelector(".ws-level-count").textContent, "4");
  assert.deepEqual(paneSummaryText(0), ["2 need you", "2 unread"]);
  assert.equal(cellOf("group:g2", 0).querySelector(".ws-cell-need"), null);
  const afterRead = afterDismiss.map(t => t.thread_id === "update" ? {...t, unhandled_response: false, unread_result: false, attention_reason: null} : t);
  c.render(afterRead);
  assert.equal(levels()[0].querySelector(".ws-level-count").textContent, "3");
  assert.deepEqual(paneSummaryText(0), ["2 need you", "1 unread"]);
});
test("Focus compact disclosure and accessible Group Chooser manage modal inertness, dismissal, removed destinations and viewport transitions", () => {
  const c = setup();
  c.win.innerWidth = 390;
  c.win.innerHeight = 844;
  const list = [
    thread("ask", {project_id: "g1", project_name: "Branch operations", domain: "ops", status: "needs input", response_state: "input"}),
    thread("upd", {project_id: "g2", project_name: "Public programs", domain: "events", unhandled_response: true, unread_result: true, attention_reason: "update"}),
  ];
  c.render(list);
  const toggle = () => c.host.querySelector(".ws-group-toggle");
  const chooser = () => c.host.querySelector(".ws-chooser");
  const backdrop = () => c.host.querySelector(".ws-chooser-backdrop");
  const done = () => c.host.querySelector(".ws-chooser-close");
  const viewport = () => c.host.querySelector(".ws-viewport");
  const labels = () => c.host.querySelector(".ws-labels");

  // Closed by default on phones with explicit group + independent counts summary
  assert.equal(toggle().getAttribute("aria-expanded"), "false");
  assert.equal(toggle().getAttribute("aria-haspopup"), "dialog");
  assert.match(toggle().getAttribute("aria-label"), /All groups · 1 needs you · 1 unread · Switch group or grouping/);
  assert.equal(chooser().inert, true);
  assert.equal(chooser().getAttribute("aria-hidden"), "true");
  assert.equal(viewport().inert, false);

  // Open chooser -> dialog modal, background inert, focus enters current cell
  toggle().onclick();
  assert.equal(c.host.classList.contains("ws-chooser-open"), true);
  assert.equal(toggle().getAttribute("aria-expanded"), "true");
  assert.equal(chooser().getAttribute("role"), "dialog");
  assert.equal(chooser().getAttribute("aria-modal"), "true");
  assert.equal(viewport().inert, true);
  assert.equal(labels().inert, true);
  assert.equal(c.doc.activeElement.dataset.group, "overview:all");

  // Escape dismisses chooser and returns focus to disclosure
  const esc = c.key("Escape", c.doc.activeElement, {stopPropagation() { this.stopped = true; }});
  assert.equal(esc.prevented, true);
  assert.equal(c.host.classList.contains("ws-chooser-open"), false);
  assert.equal(c.doc.activeElement, toggle());

  // Done and backdrop each dismiss and return focus to disclosure
  toggle().onclick();
  done().onclick();
  assert.equal(c.host.classList.contains("ws-chooser-open"), false);
  assert.equal(c.doc.activeElement, toggle());
  toggle().onclick();
  backdrop().onclick();
  assert.equal(c.host.classList.contains("ws-chooser-open"), false);
  assert.equal(c.doc.activeElement, toggle());

  // Choosing a destination navigates, closes chooser, updates toggle, returns focus
  toggle().onclick();
  const eventsCell = c.host.querySelectorAll(".ws-cell").find(n => n.dataset.group === "group:g2" && n.dataset.level === "0");
  eventsCell.onclick();
  assert.equal(c.host.classList.contains("ws-chooser-open"), false);
  assert.equal(c.page().dataset.key, "group:g2");
  assert.match(toggle().getAttribute("aria-label"), /Public programs · 1 unread/);
  assert.equal(c.doc.activeElement, toggle());

  // Live refresh removing the selected domain while chooser is open falls back to All groups without stranding focus
  toggle().onclick();
  const sel = chooser().querySelector("select");
  sel.value = "domain"; sel.onchange();
  const domEvents = c.host.querySelectorAll(".ws-cell").find(n => n.dataset.group === "domain:events" && n.dataset.level === "0");
  domEvents.onclick();
  toggle().onclick();
  c.render([list[0]]);
  assert.equal(c.host.classList.contains("ws-chooser-open"), true);
  assert.equal(c.page().dataset.key, "overview:all");
  assert.equal(chooser().contains(c.doc.activeElement), true);
  assert.equal(c.doc.activeElement.dataset.group, "overview:all");

  // Resizing compact (open chooser, browser drops focus to body) -> desktop closes chooser and restores rail focus
  c.doc.activeElement = c.doc.body;
  c.win.innerWidth = 1360; c.win.innerHeight = 850;
  c.observers[0].callback();
  assert.equal(c.host.classList.contains("ws-chooser-open"), false);
  assert.equal(c.doc.activeElement.classList.contains("ws-cell"), true);
  // Resizing desktop -> compact moves focus cleanly from hidden cell to .ws-group-toggle
  c.win.innerWidth = 390; c.win.innerHeight = 844;
  c.observers[0].callback();
  assert.equal(c.doc.activeElement, toggle());
});
test("Focus compact modal isolates background siblings, shortcuts and external focus without leaking inert state or capturing focus after leaving Focus", () => {
  const c = setup();
  c.win.innerWidth = 390;
  c.win.innerHeight = 844;
  const searchBar = c.doc.createElement("div");
  const searchInput = c.doc.createElement("input");
  searchBar.append(searchInput);
  const preInert = c.doc.createElement("div");
  preInert.inert = true;
  c.doc.body.append(searchBar, preInert);

  const list = [
    thread("ask", {project_id: "g1", project_name: "Branch operations", status: "needs input", response_state: "input"}),
    thread("upd", {project_id: "g2", project_name: "Public programs", unhandled_response: true, unread_result: true, attention_reason: "update"}),
  ];
  c.render(list);
  const toggle = () => c.host.querySelector(".ws-group-toggle");
  const chooser = () => c.host.querySelector(".ws-chooser");

  // Open modal -> background sibling becomes inert, pre-existing inert node preserved
  toggle().onclick();
  assert.equal(searchBar.inert, true);
  assert.equal(preInert.inert, true);

  // Slash on a chooser cell is isolated (prevented + stopped), while native <select> keys are not prevented
  const currentCell = chooser().querySelector('.ws-cell[aria-current="true"]');
  const slashEvt = {key: "/", target: currentCell, prevented: false, stopped: false,
    preventDefault() { this.prevented = true; }, stopPropagation() { this.stopped = true; }};
  chooser().emit("keydown", slashEvt);
  assert.equal(slashEvt.prevented, true);
  assert.equal(slashEvt.stopped, true);
  const sel = chooser().querySelector("select");
  const selectKey = {key: "d", target: sel, prevented: false, stopped: false,
    preventDefault() { this.prevented = true; }, stopPropagation() { this.stopped = true; }};
  chooser().emit("keydown", selectKey);
  assert.equal(selectKey.prevented, false, "Native select typing must not be prevented");
  assert.equal(selectKey.stopped, true, "Select typing stays isolated inside modal");

  // External focus attempt while modal is open is pulled back inside the chooser
  c.doc.activeElement = searchInput;
  c.doc.events.focusin({target: searchInput});
  assert.equal(chooser().contains(c.doc.activeElement), true);

  // Live refresh keeps background inert and modal focus contained
  c.render(list.map(t => ({...t, updated_at: t.updated_at + 10})));
  assert.equal(searchBar.inert, true);
  assert.equal(chooser().contains(c.doc.activeElement), true);

  // Escape dismisses modal, restores background inert=false without clobbering preInert, returns focus to disclosure
  const esc = c.key("Escape", c.doc.activeElement, {stopPropagation() { this.stopped = true; }});
  assert.equal(esc.prevented, true);
  assert.equal(searchBar.inert, false);
  assert.equal(preInert.inert, true);
  assert.equal(c.doc.activeElement, toggle());

  // Leaving Focus while modal is open releases inert state and never captures external focus
  toggle().onclick();
  assert.equal(searchBar.inert, true);
  c.enable(false);
  c.doc.activeElement = searchInput;
  c.doc.events.focusin({target: searchInput});
  assert.equal(searchBar.inert, false);
  assert.equal(c.host.classList.contains("ws-chooser-open"), false);
  assert.equal(c.doc.activeElement, searchInput, "Leaving Focus must never steal focus back");

  // Re-open then destroy cleans up listeners and inert state cleanly
  c.enable(true);
  toggle().onclick();
  assert.equal(searchBar.inert, true);
  c.ui.destroy();
  assert.equal(searchBar.inert, false);
  assert.equal(preInert.inert, true);
  assert.equal(c.doc.events.keydown, undefined);
  assert.equal(c.doc.events.focusin, undefined);
});
test("WorkingSet closeOperation and live currentThread track Focus eligibility across status, group, filter and visibility changes", () => {
  assert.equal(WorkingSet.closeOperation(thread("idle")), "close");
  assert.equal(WorkingSet.closeOperation(thread("failed", {response_state: "failed"})), "close");
  assert.equal(WorkingSet.closeOperation(thread("run", {status: "running"})), "stop-and-close");
  assert.equal(WorkingSet.closeOperation(thread("ask", {status: "needs input"})), "stop-and-close");
  assert.equal(WorkingSet.closeOperation(thread("sub", {status: "running", native_subagent: true})), "close");
  assert.equal(WorkingSet.closeOperation(thread("arch", {attention: "archived"})), null);
  assert.equal(WorkingSet.closeOperation(null), null);

  const c = setup();
  const a = thread("a", {project_id: "g1", project_name: "Alpha"});
  const b = thread("b", {project_id: "g2", project_name: "Beta"});
  c.render([a, b]);
  assert.equal(c.ui.currentThread("a").thread_id, "a");
  assert.equal(c.ui.currentThread("missing"), null);
  const initialCtx = c.ui.contextKey();
  // Switching to Alpha excludes Beta from currentThread
  c.selectGroup("Alpha");
  assert.equal(c.ui.currentThread("a").thread_id, "a");
  assert.equal(c.ui.currentThread("b"), null);
  // Filtered render removing Alpha makes currentThread return null
  c.render([b]);
  assert.equal(c.ui.currentThread("a"), null);
  // Context change updates contextKey, and leaving Focus returns null
  c.render([a, b], {placement: "later"});
  assert.notEqual(c.ui.contextKey(), initialCtx);
  c.enable(false);
  assert.equal(c.ui.currentThread("a"), null);
});

// List overview: Attention, Working and Idle rows over the same grouping as Focus.
const NOW = 1_000_000;
const listThread = (id, extra = {}) => thread(id, {created_at: NOW - 5000, updated_at: NOW - 4000, ...extra});
const placed = (threads, id) => WorkingSet.placementOf(threads.find(t => t.thread_id === id), new Map(threads.map(t => [t.thread_id, t])), NOW);
test("list placement keeps requests, drains read replies, and leaves agent replies to their orchestrator", () => {
  const parent = listThread("parent");
  const agent = (id, extra) => listThread(id, {creation_mode: "orchestration", created_by_thread_id: "parent", ...extra});
  const threads = [parent,
    listThread("approval", {status: "needs input", attention: "later"}), listThread("question", {open_ask: {id: 1, question: "Which?"}}),
    listThread("failed", {response_state: "failed", unread_result: false}),
    listThread("reply", {unread_result: true, attention_since: NOW - 60}), listThread("read", {unread_result: false, attention_since: NOW - 60}),
    listThread("aged", {unread_result: true, attention_since: NOW - 90000}),
    listThread("asks", {unread: true, checkpoint: {id: 4, next_actor: "user", next_action: "Choose", created_at: NOW - 30}, attention_since: NOW - 30}),
    listThread("asked", {unread: false, checkpoint: {id: 4, next_actor: "user", next_action: "Choose"}, attention_since: NOW - 30}),
    listThread("handled", {unread: true, handled_checkpoint_id: 4, checkpoint: {id: 4, next_actor: "user", next_action: "Choose"}}),
    listThread("running", {status: "running", response_state: "working", unread_result: true}),
    listThread("later", {attention: "later", unread_result: true}), listThread("closed", {attention: "archived"}),
    agent("agent-reply", {unread_result: true, attention_since: NOW - 10}), agent("agent-failed", {response_state: "failed"}),
    agent("agent-approval", {status: "needs input"}), agent("agent-asks", {unread: true, attention_since: NOW - 10,
      checkpoint: {id: 2, next_actor: "user", next_action: "Approve the plan"}})];
  const expected = {approval: "attention", question: "attention", failed: "attention", reply: "attention", read: "idle", aged: "idle",
    asks: "attention", asked: "idle", handled: "idle", running: "working", later: "later", closed: null,
    "agent-reply": "nested", "agent-failed": "nested", "agent-approval": "nested", "agent-asks": "nested"};
  for (const [id, place] of Object.entries(expected)) assert.equal(placed(threads, id), place, id);
  assert.equal(WorkingSet.requestOf(threads.find(t => t.thread_id === "asks")), "needs-you");
  assert.equal(WorkingSet.requestOf(threads.find(t => t.thread_id === "stale") || listThread("stale", {checkpoint_stale: true,
    checkpoint: {id: 9, next_actor: "user", next_action: "Old"}})), null);
});
test("a silent completion retains an older unread reply's age and escalates required agent input", () => {
  const old = listThread("old", {turn_completion: {completed_at: NOW}, unread_result: true,
    prior_response: {turn_completion: {completed_at: NOW - 90000}}});
  const blocked = listThread("child", {creation_mode: "orchestration", created_by_thread_id: "parent",
    needs_attention: true, open_ask: {id: 8}, notification_context: {silent_requested: 1}});
  const {sections} = WorkingSet.listSections([listThread("parent"), old, blocked], {now: NOW});
  assert.deepEqual(sections.attention.map(t => t.thread_id), ["child"]);
  assert.ok(sections.idle.some(t => t.thread_id === "old"));
  assert.equal(WorkingSet.escalates({...blocked, open_ask: null, checkpoint_stale: true, prior_response: {
    checkpoint: {id: 4, next_actor: "user", next_action: "Choose a target."}, checkpoint_stale: false}}), true);
});
test("an orchestrator works while its agents run, but its own unread reply still reaches Attention", () => {
  const agent = listThread("agent", {creation_mode: "orchestration", created_by_thread_id: "lead", status: "running", response_state: "working"});
  const quiet = WorkingSet.listSections([listThread("lead"), agent], {now: NOW, workspace: "/work"});
  assert.deepEqual(quiet.sections.working.map(t => t.thread_id), ["lead"]);
  assert.deepEqual(quiet.agents.get("lead").map(t => t.thread_id), ["agent"]);
  const replied = WorkingSet.listSections([listThread("lead", {unread_result: true, attention_since: NOW - 5}), agent], {now: NOW, workspace: "/work"});
  assert.deepEqual(replied.sections.attention.map(t => t.thread_id), ["lead"]);
});
test("list order puts requests first, then follows the user's own last message, with pins first and empty threads apart", () => {
  const threads = [
    listThread("new-reply", {unread_result: true, attention_since: NOW - 10}), listThread("old-reply", {unread_result: true, attention_since: NOW - 900}),
    listThread("failed", {response_state: "failed", attention_since: NOW - 5000, checkpoint: {id: 1}}),
    listThread("mine-recent", {last_user_message_at: NOW - 20, turn_started_at: NOW - 3000, checkpoint: {id: 2}}),
    listThread("agent-woke", {last_user_message_at: NOW - 2000, turn_started_at: NOW - 5, checkpoint: {id: 3}}),
    listThread("turn-only", {turn_started_at: NOW - 100, checkpoint: {id: 4}}),
    listThread("pinned", {pinned: true, last_user_message_at: NOW - 4000, checkpoint: {id: 5}}),
    listThread("blank", {created_at: NOW - 1})];
  const {sections} = WorkingSet.listSections(threads, {now: NOW, workspace: "/work"});
  assert.deepEqual(sections.attention.map(t => t.thread_id), ["failed", "new-reply", "old-reply"]);
  assert.deepEqual(sections.pinned.map(t => t.thread_id), ["pinned"], "a pin leaves the stages for Pinned");
  assert.deepEqual(sections.idle.map(t => t.thread_id), ["mine-recent", "turn-only", "agent-woke"]);
  assert.deepEqual(sections.empty.map(t => t.thread_id), ["blank"]);
});
test("a fork that has not run a turn is Idle, because it inherits its source's history", () => {
  const threads = [
    listThread("fork-by-id", {created_at: NOW - 3, forked_from_thread_id: "source"}),
    listThread("fork-by-record", {created_at: NOW - 2, forked_from: {thread_id: "source", title: "Source"}}),
    listThread("blank", {created_at: NOW - 1, forked_from_thread_id: null, forked_from: null})];
  const {sections} = WorkingSet.listSections(threads, {now: NOW, workspace: "/work"});
  assert.deepEqual(sections.idle.map(t => t.thread_id).sort(), ["fork-by-id", "fork-by-record"]);
  assert.deepEqual(sections.empty.map(t => t.thread_id), ["blank"]);
});
test("list groups count Attention per group, filter by the chosen group, and show parked threads as one list", () => {
  const threads = [listThread("a", {project_id: "g1", project_name: "One", unread_result: true, attention_since: NOW - 1}),
    listThread("b", {project_id: "g2", project_name: "Two", checkpoint: {id: 1}}), listThread("c", {checkpoint: {id: 2}})];
  const all = WorkingSet.listSections(threads, {now: NOW, workspace: "/work"});
  assert.deepEqual(all.groups.map(g => [g.key, g.attention]), [["overview:all", 1], ["group:g1", 1], ["group:g2", 0], ["ungrouped:/work", 0]]);
  const one = WorkingSet.listSections(threads, {now: NOW, workspace: "/work", pageKey: "group:g2"});
  assert.equal(one.selected, "group:g2"); assert.deepEqual(one.sections.idle.map(t => t.thread_id), ["b"]); assert.equal(one.sections.attention.length, 0);
  const empty = WorkingSet.listSections(threads, {now: NOW, pageKey: "group:empty"});
  assert.equal(empty.selected, "group:empty");
  assert.equal(Object.values(empty.sections).flat().length, 0, "an empty shared group never widens to other groups");
  const later = WorkingSet.listSections([listThread("l", {attention: "later", checkpoint: {id: 3}})], {now: NOW, view: "later"});
  assert.deepEqual(later.sections.idle.map(t => t.thread_id), ["l"]);
  const domains = WorkingSet.listSections(threads.map(t => ({...t, domain: t.thread_id === "c" ? "ui" : null})), {now: NOW, dimension: "domain"});
  assert.deepEqual(domains.groups.map(g => g.name).sort(), ["All groups", "No domain", "ui"]);
});

function listSetup({data = new Map()} = {}) {
  const doc = {activeElement: null};
  class Node {
    constructor(tag) { Object.assign(this, {tagName: tag, children: [], attrs: {}, dataset: {}, className: "", textContent: "",
      style: {setProperty(key, value) { this[key] = value; }}}); }
    get classList() { const read = () => new Set(this.className.split(/\s+/).filter(Boolean)); return {
      add: n => { const s = read(); s.add(n); this.className = [...s].join(" "); },
      toggle: (n, on) => { const s = read(); if (on ?? !s.has(n)) s.add(n); else s.delete(n); this.className = [...s].join(" "); },
      contains: n => read().has(n)}; }
    remove() {
      if (this.parent) {
        const idx = this.parent.children.indexOf(this);
        if (idx >= 0) this.parent.children.splice(idx, 1);
        this.parent = null;
      }
    }
    append(...items) {
      for (const item of items) {
        if (typeof item === "object" && item) item.remove?.();
        this.children.push(item);
        if (typeof item === "object" && item) item.parent = this;
      }
    }
    replaceChildren(...items) { this.children = []; this.append(...items); }
    setAttribute(k, v) { this.attrs[k] = String(v); }
    matches(s) {
      if (s.startsWith("[data-")) { const [, k, v] = s.match(/\[data-([a-z]+)(?:="([^"]*)")?\]/); return this.dataset[k] != null && (v == null || this.dataset[k] === v); }
      if (s.startsWith("button:not(")) return this.tagName === "button" && !this.classList.contains(s.slice(12, -1));
      return s.startsWith(".") ? this.classList.contains(s.slice(1)) : this.tagName === s;
    }
    querySelectorAll(s) { return this.children.filter(n => typeof n === "object").flatMap(n => [...(n.matches(s) ? [n] : []), ...n.querySelectorAll(s)]); }
    closest(s) { return this.matches(s) ? this : this.parent?.closest?.(s) || null; }
    contains(n) { return this === n || this.children.some(c => typeof c === "object" && c.contains(n)); }
    focus() { doc.activeElement = this; }
    get text() { return this.children.map(c => typeof c === "object" ? c.text : String(c)).join("") || this.textContent; }
  }
  doc.createElement = tag => new Node(tag); doc.createTextNode = text => text;
  const calls = [], host = new Node("section");
  const ui = WorkingSet.createList({document: doc, now: () => NOW,
    storage: {getItem: k => data.get(k), setItem: (k, v) => data.set(k, v)},
    onOpen: id => calls.push(["open", id]), onShowAgents: id => calls.push(["agents", id]), onRead: t => calls.push(["read", t.thread_id]),
    onDismiss: data.has("withDismiss") ? t => calls.push(["dismiss", t.thread_id]) : undefined,
    onClose: t => calls.push(["close", t.thread_id]),
    onMenu: (t, anchor) => calls.push(["menu", t.thread_id, anchor.dataset.action]), onGroupChange: id => calls.push(["group", id])});
  const rows = name => host.querySelectorAll(".tl-section").find(s => s.dataset.section === name)?.querySelectorAll(".tl-row").map(r => r.dataset.thread) || [];
  const control = (id, action) => host.querySelectorAll("[data-thread]").find(n => n.dataset.thread === id && n.dataset.action === action);
  return {ui, doc, host, calls, rows, control, data, render: (threads, options = {}) => ui.render(threads, host, {workspace: "/work", revision: Math.random(), ...options})};
}
test("Project rows count the complete open family while retaining exclusive inline membership", () => {
  const c = listSetup();
  const parent = listThread("parent", {checkpoint: {id: 1}, workspace_project_id: "root"});
  const inside = listThread("inside", {supervisor_thread_id: "parent", workspace_project_id: "root", browser_session: true});
  const outside = listThread("outside", {supervisor_thread_id: "parent", workspace_project_id: "other", browser_session: true});
  const closed = listThread("closed", {supervisor_thread_id: "parent", attention: "archived", browser_session: true});
  const terminal = listThread("terminal", {supervisor_thread_id: "parent", browser_session: false});
  const tree = require("../plugins/agent-coord/scripts/agent_coord/web/agent-tree.js").graph([parent, inside, outside, closed, terminal]);
  c.render([parent, inside], {agentTree: tree});
  assert.match(c.control("parent", "agents").text, /^2 agents/);
  assert.deepEqual(c.host.querySelectorAll(".tl-row").map(row => row.dataset.thread), ["parent", "inside"]);
  c.control("parent", "agents").onclick();
  assert.deepEqual(c.calls, [["agents", "parent"]]);
  c.render([{...parent, checkpoint: null}], {agentTree: tree});
  assert.deepEqual(c.rows("idle"), ["parent"]);
  assert.match(c.control("parent", "agents").text, /^2 agents/);
  c.render([parent], {revision: "unchanged", agentRevision: 1, agentTree: tree});
  const updated = require("../plugins/agent-coord/scripts/agent_coord/web/agent-tree.js").graph([parent, inside, {...outside, attention: "archived"}, closed, terminal]);
  c.render([parent], {revision: "unchanged", agentRevision: 2, agentTree: updated});
  assert.match(c.control("parent", "agents").text, /^1 agent/);
});
test("on a phone a family reaching beyond the list folds its listed agents instead of opening the tree", () => {
  const c = listSetup();
  const parent = listThread("parent", {checkpoint: {id: 1}, workspace_project_id: "root"});
  const inside = listThread("inside", {supervisor_thread_id: "parent", workspace_project_id: "root", browser_session: true});
  const outside = listThread("outside", {supervisor_thread_id: "parent", workspace_project_id: "other", browser_session: true});
  const graph = require("../plugins/agent-coord/scripts/agent_coord/web/agent-tree.js").graph;
  const tree = graph([parent, inside, outside]);
  const ids = () => c.host.querySelectorAll(".tl-row").map(row => row.dataset.thread);
  c.render([parent, inside], {agentTree: tree, foldFamilies: true});
  assert.deepEqual(ids(), ["parent", "inside"]);
  assert.equal(c.control("parent", "agents").attrs["aria-expanded"], "true");
  c.control("parent", "agents").onclick();
  assert.deepEqual(ids(), ["parent"]);
  assert.equal(c.control("parent", "agents").attrs["aria-expanded"], "false");
  c.control("parent", "agents").onclick();
  assert.deepEqual(ids(), ["parent", "inside"]);
  assert.deepEqual(c.calls, []);
  // With no agent listed here, the disclosure is the only way to the others and still opens the tree.
  c.render([parent], {agentTree: graph([parent, outside]), agentRevision: 1, foldFamilies: true});
  assert.equal(c.control("parent", "agents").attrs["aria-expanded"], undefined);
  c.control("parent", "agents").onclick();
  assert.deepEqual(c.calls, [["agents", "parent"]]);
  // A wider window returns the family to the tree, open in the list.
  c.render([parent, inside], {agentTree: tree, agentRevision: 2});
  assert.deepEqual(ids(), ["parent", "inside"]);
  assert.equal(c.control("parent", "agents").attrs["aria-expanded"], undefined);
});
test("working rows defer earlier unread results until execution and supervised work finish", () => {
  const c = listSetup();
  const root = listThread("root", {unread_result: true, attention_since: NOW - 60});
  const worker = listThread("worker", {supervisor_thread_id: "root", unread_result: true,
    status: "running", response_state: "working"});
  const row = id => c.host.querySelectorAll(".tl-row").find(entry => entry.dataset.thread === id);
  function assertWorking(id, label) {
    const entry = row(id);
    assert.ok(entry.classList.contains("tl-working"));
    for (const cls of ["tl-reply", "tl-unread", "tl-request"]) assert.ok(!entry.classList.contains(cls));
    assert.equal(entry.querySelectorAll(".tl-label")[0]?.text, label);
    assert.equal(c.control(id, "read"), undefined);
  }
  for (const pinned of [false, true]) {
    c.render([{...root, quiet: true, pinned}, worker]);
    assert.ok(c.rows(pinned ? "pinned" : "working").includes("root"));
    assertWorking("root", undefined);
    assert.match(c.control("root", "agents").text, /1 working/);
    if (!row("worker")) c.control("root", "agents").onclick();
    assertWorking("worker", "Working");
  }
  c.render([{...root, status: "running", response_state: "working"}]);
  assertWorking("root", "Working");
  c.render([root]);
  assert.deepEqual(c.rows("attention"), ["root"]);
  assert.ok(row("root").classList.contains("tl-reply"));
  assert.equal(row("root").querySelectorAll(".tl-label")[0].text, "Unread result");
  assert.ok(c.control("root", "read"));
  assert.deepEqual(c.calls, []);
});
test("list rows open, read, close and open the thread menu without opening the row", () => {
  const c = listSetup();
  c.render([listThread("reply", {unread_result: true, attention_since: NOW - 60, checkpoint: {id: 1, summary: "Done"}}),
    listThread("quiet", {checkpoint: {id: 2, summary: "Earlier"}}), listThread("busy", {status: "running", response_state: "working"})]);
  assert.deepEqual([c.rows("attention"), c.rows("working"), c.rows("idle")], [["reply"], ["busy"], ["quiet"]]);
  assert.equal(c.control("quiet", "read"), undefined);
  for (const action of ["read", "more", "close"]) c.control("reply", action).onclick({stopPropagation() {}});
  c.control("reply", "open").onclick({stopPropagation() {}});
  const row = c.host.querySelectorAll(".tl-row").find(r => r.dataset.thread === "quiet");
  row.onclick({target: row.children[0]}); row.onclick({target: c.control("quiet", "more")});
  assert.deepEqual(c.calls, [["read", "reply"], ["menu", "reply", "more"], ["close", "reply"], ["open", "reply"], ["open", "quiet"]]);
});
test("list agents start collapsed beneath their parent; an approval gives the agent its own Attention row", () => {
  const c = listSetup();
  const agent = (id, extra) => listThread(id, {creation_mode: "orchestration", created_by_thread_id: "lead", ...extra});
  c.render([listThread("lead", {title: "Lead", checkpoint: {id: 1}}), agent("worker", {unread_result: true, checkpoint: {id: 2}}),
    agent("blocked", {status: "needs input", title: "Blocked agent", attention_since: NOW - 120})]);
  assert.deepEqual(c.rows("attention"), ["blocked"]); assert.deepEqual(c.rows("idle"), ["lead"]);
  assert.equal(c.control("blocked", "open").text, "Blocked agent");
  assert.match(c.host.querySelectorAll(".tl-row").find(row => row.dataset.thread === "blocked").text, /App agent of Lead/);
  assert.equal(c.host.querySelectorAll(".tl-row").find(row => row.dataset.thread === "blocked").querySelectorAll(".tl-time")[0].textContent, "2m");
  const toggle = c.control("lead", "agents"); assert.equal(toggle.attrs["aria-expanded"], "false");
  assert.match(toggle.text, /2 agents.*1 needs you/);
  toggle.onclick({stopPropagation() {}});
  assert.deepEqual(c.rows("idle"), ["lead", "blocked", "worker"]);
  assert.equal(c.control("lead", "agents").attrs["aria-expanded"], "true");
  const nested = c.host.querySelectorAll(".tl-row").filter(row => row.dataset.thread === "blocked");
  assert.equal(nested.length, 2); assert.doesNotMatch(nested[1].text, /App agent of/);
  c.control("blocked", "more").onclick({stopPropagation() {}});
  c.control("worker", "open").onclick({stopPropagation() {}});
  assert.deepEqual(c.calls, [["menu", "blocked", "more"], ["open", "worker"]]);
  c.control("lead", "agents").onclick({stopPropagation() {}});
  assert.deepEqual(c.rows("idle"), ["lead"]);
  assert.equal(c.control("lead", "agents").attrs["aria-expanded"], "false");
});
test("list starts every depth collapsed and remembers expanded branches through refresh", () => {
  const c = listSetup();
  const records = [listThread("lead", {checkpoint: {id: 1}}),
    listThread("worker", {creation_mode: "orchestration", created_by_thread_id: "lead", checkpoint: {id: 2}}),
    listThread("validator", {creation_mode: "orchestration", created_by_thread_id: "worker", status: "running", response_state: "working"})];
  c.render(records);
  assert.deepEqual(c.rows("working"), ["lead"]);
  c.control("lead", "agents").onclick({stopPropagation() {}});
  assert.deepEqual(c.rows("working"), ["lead", "worker"]);
  assert.equal(c.control("worker", "agents").attrs["aria-expanded"], "false");
  c.control("worker", "agents").onclick({stopPropagation() {}});
  assert.deepEqual(c.rows("working"), ["lead", "worker", "validator"]);
  assert.deepEqual(c.host.querySelectorAll(".tl-row").map(row => row.attrs["aria-level"]), ["1", "2", "3"]);
  c.render(records.map(t => ({...t, updated_at: NOW})));
  assert.deepEqual(c.rows("working"), ["lead", "worker", "validator"]);
  assert.equal(c.control("worker", "agents").attrs["aria-expanded"], "true");
  c.control("worker", "agents").onclick({stopPropagation() {}});
  c.render(records);
  assert.deepEqual(c.rows("working"), ["lead", "worker"]);
  assert.equal(c.control("worker", "agents").attrs["aria-expanded"], "false");
  c.control("worker", "agents").onclick({stopPropagation() {}});
  assert.deepEqual(c.rows("working"), ["lead", "worker", "validator"]);
  c.render([...records, listThread("new-lead", {checkpoint: {id: 3}}),
    listThread("new-worker", {supervisor_thread_id: "new-lead", checkpoint: {id: 4}})]);
  assert.deepEqual(c.rows("idle"), ["new-lead"]);
  assert.equal(c.control("new-lead", "agents").attrs["aria-expanded"], "false");
  c.render(records, {workspace: "/another-workspace"});
  assert.deepEqual(c.rows("working"), ["lead"], "a different inbox context resets expansion");
});
test("list uses the current supervisor, respects release to the user and leaves dispatch provenance independent", () => {
  const c = listSetup();
  c.render([listThread("old", {project_id: "old-group", checkpoint: {id: 1}}), listThread("current", {project_id: "current-group", checkpoint: {id: 2}}),
    listThread("moved", {creation_mode: "orchestration", created_by_thread_id: "old", supervisor_thread_id: "current"}),
    listThread("released", {creation_mode: "orchestration", created_by_thread_id: "old", supervisor_thread_id: null, checkpoint: {id: 3}}),
    listThread("dispatch", {created_by_thread_id: "old", checkpoint: {id: 4}})]);
  assert.deepEqual(c.rows("idle"), ["current", "dispatch", "old", "released"]);
  assert.equal(c.control("old", "agents"), undefined);
  assert.equal(c.control("current", "agents").attrs["aria-expanded"], "false");
  c.control("current", "agents").onclick({stopPropagation() {}});
  assert.deepEqual(c.rows("idle"), ["current", "moved", "dispatch", "old", "released"]);
  const records = [listThread("old", {project_id: "old-group", checkpoint: {id: 1}}),
    listThread("released", {creation_mode: "orchestration", created_by_thread_id: "old", supervisor_thread_id: null, checkpoint: {id: 2}})];
  c.render(records, {selectedGroup: "old-group"});
  assert.deepEqual(c.rows("idle"), ["old"], "released agents no longer inherit the creator group");
});
test("list keeps matching agents visible when search or group selection excludes their parent", () => {
  const c = listSetup(), child = listThread("child", {creation_mode: "orchestration", created_by_thread_id: "parent",
    supervisor_thread_id: "parent", project_id: "child-group", project_name: "Child group", checkpoint: {id: 1}});
  c.render([listThread("parent", {project_id: "parent-group", checkpoint: {id: 2}}), child], {selectedGroup: "child-group"});
  assert.deepEqual(c.rows("idle"), ["child"]);
  c.render([child]);
  assert.deepEqual(c.rows("idle"), ["child"]);
  c.control("child", "open").onclick({stopPropagation() {}});
  assert.deepEqual(c.calls, [["open", "child"]]);
});
test("list shows historical cycles, self links and missing parents exactly once without mutating records", () => {
  const c = listSetup();
  const records = [listThread("a", {supervisor_thread_id: "b"}), listThread("b", {supervisor_thread_id: "a"}),
    listThread("deep", {supervisor_thread_id: "b"}), listThread("missing", {supervisor_thread_id: "absent", checkpoint: {id: 1}}),
    listThread("self", {supervisor_thread_id: "self", checkpoint: {id: 2}})];
  const before = JSON.stringify(records);
  c.render(records);
  c.control("a", "agents").onclick({stopPropagation() {}});
  c.control("b", "agents").onclick({stopPropagation() {}});
  assert.deepEqual(c.rows("idle").sort(), ["a", "b", "deep", "missing", "self"]);
  assert.equal(JSON.stringify(records), before);
});
test("a descendant's question goes to its supervisor, not to Attention", () => {
  const c = listSetup();
  const records = [listThread("lead", {checkpoint: {id: 1}}), listThread("worker", {supervisor_thread_id: "lead"}),
    listThread("question", {supervisor_thread_id: "worker", open_ask: {id: 1, question: "Which target?"}}),
    listThread("reply", {unread_result: true, attention_since: NOW - 5})];
  c.render(records);
  assert.deepEqual(c.rows("attention"), ["reply"]);
  assert.deepEqual(c.rows("idle"), ["lead"]);
  assert.doesNotMatch(c.control("lead", "agents").text, /needs? you/);
  c.control("lead", "agents").onclick({stopPropagation() {}});
  c.control("worker", "agents").onclick({stopPropagation() {}});
  assert.deepEqual(c.rows("idle"), ["lead", "worker", "question"]);
});
test("app agents reach Attention only on failure, stall or approval, named as their supervisor's agent", () => {
  const lead = listThread("lead", {title: "Lead", checkpoint: {id: 1}});
  const agent = (id, extra) => listThread(id, {title: "Agent " + id, supervisor_thread_id: "lead", ...extra});
  const cases = {
    failed: [agent("failed", {response_state: "failed", attention_since: NOW - 30}), true],
    stalled: [agent("stalled", {status: "stalled", attention_since: NOW - 30}), true],
    approval: [agent("approval", {status: "needs input", attention_since: NOW - 30}), true],
    question: [agent("question", {open_ask: {id: 3, question: "Which?"}}), false],
    "needs-you": [agent("needs-you", {unread: true, attention_since: NOW - 30, checkpoint: {id: 2, next_actor: "user", next_action: "Approve"}}), false],
    reply: [agent("reply", {unread_result: true, attention_since: NOW - 30}), false],
  };
  for (const [name, [child, surfaces]] of Object.entries(cases)) {
    assert.equal(WorkingSet.escalates(child), surfaces, name);
    const {sections} = WorkingSet.listSections([lead, child], {now: NOW, workspace: "/work"});
    assert.deepEqual(sections.attention.map(t => t.thread_id), surfaces ? [name] : [], name);
    assert.deepEqual(sections.idle.map(t => t.thread_id), ["lead"], name);
  }
  // A closed or deferred agent does not resurface.
  const closed = WorkingSet.listSections([lead, agent("failed", {response_state: "failed", attention: "archived"})], {now: NOW, workspace: "/work"});
  assert.deepEqual(closed.sections.attention, []);
});
test("quiet threads stay out of Attention except for failures, stalls and requests that need the user", () => {
  const quiet = (id, extra) => listThread(id, {quiet: true, ...extra});
  const threads = [
    quiet("result", {unread_result: true, attention_since: NOW - 10, checkpoint: {id: 1, phase: "finished", next_actor: "nobody"}}),
    quiet("running", {status: "running", response_state: "working"}),
    quiet("failed", {response_state: "failed", attention_since: NOW - 10, checkpoint: {id: 2}}),
    quiet("stalled", {status: "stalled", checkpoint: {id: 3}}),
    quiet("approval", {status: "needs input"}),
    quiet("question", {open_ask: {id: 4, question: "Which?"}}),
    quiet("needs-you", {unread: true, attention_since: NOW - 10, checkpoint: {id: 5, next_actor: "user", next_action: "Choose"}}),
    quiet("later", {attention: "later", unread_result: true}),
    listThread("ordinary", {unread_result: true, attention_since: NOW - 20}),
  ];
  const {sections} = WorkingSet.listSections(threads, {now: NOW, workspace: "/work"});
  assert.deepEqual(new Set(sections.attention.map(t => t.thread_id)),
    new Set(["failed", "stalled", "approval", "question", "needs-you", "ordinary"]));
  assert.deepEqual(sections.working.map(t => t.thread_id), ["running"]);
  assert.deepEqual(sections.quiet.map(t => t.thread_id), ["result"]);
  assert.deepEqual(sections.idle, []);
  // A quiet orchestrator whose agents work stays in Working.
  const family = WorkingSet.listSections([quiet("lead", {checkpoint: {id: 6}}),
    listThread("agent", {supervisor_thread_id: "lead", status: "running", response_state: "working"})], {now: NOW, workspace: "/work"});
  assert.deepEqual(family.sections.working.map(t => t.thread_id), ["lead"]);
});
test("the Quiet section follows Idle and empty active sections are absent", () => {
  const c = listSetup();
  const headings = () => c.host.querySelectorAll(".tl-section").map(node => node.dataset.section);
  c.render([listThread("plain", {checkpoint: {id: 1}})]);
  assert.deepEqual(headings(), ["idle"]);
  c.render([listThread("plain", {checkpoint: {id: 1}}), listThread("writer", {quiet: true, unread_result: true, checkpoint: {id: 2}})]);
  assert.deepEqual(headings(), ["idle", "quiet"]);
  assert.deepEqual(c.rows("attention"), []);
  const heading = c.host.querySelectorAll(".tl-section").find(node => node.dataset.section === "quiet").querySelectorAll(".tl-heading")[0];
  assert.equal(heading.text, "Quiet1");
  c.host.querySelectorAll("[data-fold]").find(node => node.dataset.fold === "quiet").onclick();
  assert.deepEqual(c.rows("quiet"), ["writer"]);
});
const quietSection = c => c.host.querySelectorAll(".tl-section").find(node => node.dataset.section === "quiet");
const quietToggle = c => c.host.querySelectorAll("[data-fold]").find(node => node.dataset.fold === "quiet");
test("the Quiet section starts folded behind a disclosure that names it and counts its threads", () => {
  const c = listSetup();
  c.render([listThread("plain", {checkpoint: {id: 1}}),
    listThread("writer", {quiet: true, unread_result: true, checkpoint: {id: 2}}), listThread("digest", {quiet: true, checkpoint: {id: 3}})]);
  const section = quietSection(c), toggle = quietToggle(c);
  assert.equal(toggle.tagName, "button");
  assert.equal(toggle.parent.className, "tl-heading");
  assert.equal(toggle.attrs["aria-expanded"], "false");
  assert.equal(toggle.text, "Quiet2");
  assert.equal(toggle.querySelectorAll(".tl-count")[0].text, "2");
  assert.equal(toggle.querySelectorAll(".tl-glyph-disclosure")[0].attrs["aria-hidden"], "true");
  assert.equal(section.attrs["aria-label"], "Quiet");
  assert.deepEqual([section.querySelectorAll(".tl-rows").length, section.querySelectorAll(".tl-row").length], [0, 0]);
  assert.deepEqual(c.rows("idle"), ["plain"]);
  // Other sections keep a plain heading.
  const idle = c.host.querySelectorAll(".tl-section").find(node => node.dataset.section === "idle");
  assert.equal(idle.querySelectorAll("[data-fold]").length, 0);
  assert.equal(idle.querySelectorAll(".tl-heading")[0].textContent, "Idle");
});
test("opening Quiet shows every quiet row and its agent families, and closing it folds them again", () => {
  const c = listSetup();
  const many = Array.from({length: 60}, (_, i) => listThread("writer-" + String(i).padStart(2, "0"), {quiet: true, checkpoint: {id: i + 1},
    last_user_message_at: NOW - 100 - i}));
  const lead = listThread("lead", {quiet: true, checkpoint: {id: 99}, last_user_message_at: NOW - 10});
  const helper = listThread("helper", {supervisor_thread_id: "lead", checkpoint: {id: 100}});
  c.render([lead, helper, ...many]);
  quietToggle(c).onclick();
  assert.equal(quietToggle(c).attrs["aria-expanded"], "true");
  // Quiet has no Idle cap: all 61 roots are listed, led by the most recently engaged.
  assert.equal(c.rows("quiet").length, 61); assert.equal(c.rows("quiet")[0], "lead");
  assert.equal(quietSection(c).querySelectorAll(".tl-more").length, 0);
  assert.equal(c.control("lead", "agents").attrs["aria-expanded"], "false");
  c.control("lead", "agents").onclick();
  assert.deepEqual(c.rows("quiet").slice(0, 2), ["lead", "helper"]);
  quietToggle(c).onclick();
  assert.equal(quietToggle(c).attrs["aria-expanded"], "false");
  assert.deepEqual(c.rows("quiet"), []); assert.equal(quietToggle(c).text, "Quiet61");
  // Reopening keeps the family the user opened.
  quietToggle(c).onclick();
  assert.deepEqual(c.rows("quiet").slice(0, 2), ["lead", "helper"]);
});
test("an open Quiet section and keyboard focus survive background refreshes, and a new view folds it again", () => {
  const c = listSetup();
  const threads = [listThread("writer", {quiet: true, checkpoint: {id: 1}}), listThread("plain", {checkpoint: {id: 2}})];
  c.render(threads);
  quietToggle(c).focus(); quietToggle(c).onclick();
  // Toggling repaints, and focus returns to the new disclosure.
  assert.equal(c.doc.activeElement, quietToggle(c)); assert.equal(c.doc.activeElement.attrs["aria-expanded"], "true");
  for (let refresh = 0; refresh < 3; refresh++) {
    c.render([...threads, listThread("digest-" + refresh, {quiet: true, checkpoint: {id: 10 + refresh}})]);
    assert.equal(quietToggle(c).attrs["aria-expanded"], "true");
    assert.equal(c.doc.activeElement, quietToggle(c));
    assert.ok(c.rows("quiet").includes("digest-" + refresh));
  }
  // Focus on a quiet row's control is restored as well.
  c.control("writer", "more").focus(); c.render(threads);
  assert.equal(c.doc.activeElement, c.control("writer", "more"));
  // Collapsing from the keyboard keeps focus on the disclosure.
  quietToggle(c).focus(); quietToggle(c).onclick();
  assert.equal(c.doc.activeElement, quietToggle(c)); assert.equal(c.doc.activeElement.attrs["aria-expanded"], "false");
  quietToggle(c).onclick(); c.render(threads, {workspace: "/elsewhere"}); c.render(threads);
  assert.equal(quietToggle(c).attrs["aria-expanded"], "false");
});
test("quiet threads that run, fail, stall or need the user appear in Working or Attention while Quiet is folded", () => {
  const c = listSetup();
  const quiet = (id, extra) => listThread(id, {quiet: true, ...extra});
  c.render([
    quiet("idle", {checkpoint: {id: 1}}),
    quiet("running", {status: "running", response_state: "working", checkpoint: {id: 2}}),
    quiet("failed", {response_state: "failed", attention_since: NOW - 10, checkpoint: {id: 3}}),
    quiet("stalled", {status: "stalled", checkpoint: {id: 4}}),
    quiet("approval", {status: "needs input"}),
    quiet("question", {open_ask: {id: 5, question: "Which?"}}),
    quiet("needs-you", {unread: true, attention_since: NOW - 10, checkpoint: {id: 6, next_actor: "user", next_action: "Choose"}}),
    quiet("lead", {checkpoint: {id: 7}}),
    listThread("blocked-agent", {supervisor_thread_id: "lead", status: "stalled", checkpoint: {id: 8}}),
  ]);
  assert.equal(quietToggle(c).attrs["aria-expanded"], "false");
  assert.deepEqual(c.rows("working"), ["running"]);
  assert.deepEqual(new Set(c.rows("attention")), new Set(["failed", "stalled", "approval", "question", "needs-you", "blocked-agent"]));
  // Only the idle quiet threads are folded: the plain one and the supervisor of the stalled agent.
  assert.equal(quietToggle(c).text, "Quiet2");
  quietToggle(c).onclick();
  assert.deepEqual(c.rows("quiet").sort(), ["idle", "lead"]);
});
test("Show all and the empty-thread fold keep keyboard focus when they repaint the List", () => {
  const c = listSetup();
  const idle = Array.from({length: 55}, (_, i) => listThread("idle-" + i, {checkpoint: {id: i + 1}}));
  c.render([...idle, listThread("blank")]);
  const fold = name => c.host.querySelectorAll("[data-fold]").find(node => node.dataset.fold === name);
  fold("idle").focus(); fold("idle").onclick();
  assert.equal(c.doc.activeElement, fold("idle")); assert.equal(fold("idle").text, "Show recent");
  fold("empty").focus(); fold("empty").onclick();
  assert.equal(c.doc.activeElement, fold("empty")); assert.equal(fold("empty").attrs["aria-expanded"], "true");
});
test("Later and Closed retain nested families without adding active sections", () => {
  for (const attention of ["later", "archived"]) {
    const c = listSetup();
    c.render([listThread("parent", {attention}), listThread("child", {attention, supervisor_thread_id: "parent"})], {placement: attention});
    assert.deepEqual(c.rows("parked"), ["parent"]);
    c.control("parent", "agents").onclick({stopPropagation() {}});
    assert.deepEqual(c.rows("parked"), ["parent", "child"]);
    assert.deepEqual(c.rows("attention"), []);
  }
});
test("list follows shared group selection without restoring a second group filter", () => {
  const key = 'agent-coord.thread-list:v1:["/work","groups","active"]';
  const c = listSetup({data: new Map([[key, JSON.stringify({dimension: "domain", pageKey: "domain:old"})]])});
  const threads = [listThread("a", {project_id: "g1", project_name: "One", checkpoint: {id: 1}}), listThread("b", {checkpoint: {id: 2}})];
  c.render(threads, {selectedGroup: "g1", view: "group-g1"});
  assert.deepEqual(c.rows("idle"), ["a"]);
  assert.equal(c.host.querySelectorAll(".tl-group").length, 0);
  assert.equal(c.host.querySelectorAll(".tl-bar").length, 0);
  c.render(threads, {selectedGroup: "empty", view: "group-empty"});
  assert.deepEqual(c.rows("idle"), []);
  c.render(threads, {selectedGroup: null, view: "all"});
  assert.deepEqual(c.rows("idle"), ["a", "b"]);
  c.render(threads.filter(t => !t.project_id), {selectedGroup: null, view: "all"});
  assert.deepEqual(c.rows("idle"), ["b"], "the shared No group filter remains effective");
  const again = listSetup({data: c.data}); again.render(threads);
  assert.deepEqual(again.rows("idle"), ["a", "b"], "legacy List preferences cannot hide rows on return");
});
test("a background repaint keeps the reader's place in the overview scroller", () => {
  const c = listSetup();
  const threads = Array.from({length: 30}, (_, i) => listThread("t" + i, {checkpoint: {id: i + 1}}));
  c.render(threads);
  // WebKit resets the scrolled ancestor when the list's rows are replaced by new nodes.
  const scroller = {scrollTop: 900, scrollLeft: 0, parentElement: null};
  c.host.parentElement = scroller;
  const replace = c.host.replaceChildren.bind(c.host);
  c.host.replaceChildren = (...items) => { replace(...items); scroller.scrollTop = 0; };
  c.render(threads.map(t => ({...t, checkpoint: {...t.checkpoint, summary: "Updated"}})));
  assert.equal(scroller.scrollTop, 900);
  assert.equal(c.rows("idle").length, 30);
});
test("Idle shows fifty rows until asked, and empty threads collapse into one control", () => {
  const c = listSetup();
  const many = Array.from({length: 55}, (_, i) => listThread("t" + i, {last_user_message_at: NOW - i, checkpoint: {id: i + 1}}));
  c.render([...many, listThread("blank")]);
  assert.equal(c.rows("idle").length, 50); assert.equal(c.rows("empty").length, 0);
  const more = c.host.querySelectorAll(".tl-more"); assert.equal(more[0].textContent, "Show all 55"); assert.equal(more[1].textContent, "1 empty thread");
  more[0].onclick({stopPropagation() {}}); more[1].onclick({stopPropagation() {}});
  c.render([...many, listThread("blank")]);
  assert.equal(c.rows("idle").length, 55); assert.deepEqual(c.rows("empty"), ["blank"]);
});
test("production integration renders the list beside Focus with the shared thread menu", async () => {
  const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");
  const nodes = {"atlas-overview": {hidden: false}, "working-set-overview": {hidden: false}, "thread-list-overview": {hidden: true},
    overview: {classList: {toggle() {}}}, welcome: {hidden: false}, view: {value: "active"}};
  let config, options; const calls = [];
  const c = {state: {overviewLayout: {mode: "list"}, projectCwd: "/work", listSignature: "rev",
      threadActions: {showMenu: (anchor, title, items, event, options) => calls.push(["menu", anchor, title, items, event, options.list])}},
    document: {}, window: {}, savedViews: {activeId: "all", openGroup: id => calls.push(["group", id])}, $: id => nodes[id],
    WorkingSet: {createList(value) { config = value; return {render(t, host, opts) { options = opts; }}; }},
    threadMenuItems: t => [{label: "Pin " + t.thread_id}], action: f => f(), select: id => calls.push(["open", id]),
    toggleThreadClosed: t => calls.push(["close", t.thread_id]), threadPath: id => "threads/" + id,
    api: async (...args) => calls.push(args), refreshList: async () => calls.push(["refresh"])};
  vm.createContext(c); vm.runInContext(source.slice(source.indexOf("function renderOverviewLayout("), source.indexOf("function upcomingSchedules(")), c);
  vm.runInContext(source.slice(source.indexOf("async function markThreadRead("), source.indexOf("async function toggleThreadLater(")), c);
  c.renderOverviewLayout([]);
  assert.equal(nodes["thread-list-overview"].hidden, false); assert.equal(nodes["working-set-overview"].hidden, true); assert.equal(nodes.overview.hidden, true);
  assert.equal(options.selectedGroup, null); assert.equal(options.placement, "active"); assert.equal(options.revision, "rev");
  const t = thread("a", {checkpoint: {id: 8}, turn_completion: {id: 12}});
  config.onOpen("a"); config.onClose(t); config.onMenu(t, "anchor", "event"); await config.onRead(t);
  assert.deepEqual(calls.slice(0, 3), [["open", "a"], ["close", "a"], ["menu", "anchor", "Thread a", [{label: "Pin a"}], "event", true]]);
  assert.equal(JSON.stringify(calls[3]), JSON.stringify(["threads/a", {seen: true, auto_handle: true, seen_checkpoint_id: 8, seen_completion_id: 12}]));
});

test("Pinned leads the inbox: every pinned thread or app agent appears once, needs-you first, then working, then recency", () => {
  const parent = listThread("parent", {checkpoint: {id: 1}});
  const threads = [parent,
    listThread("pin-idle", {pinned: true, last_user_message_at: NOW - 10, checkpoint: {id: 2}}),
    listThread("pin-old", {pinned: true, last_user_message_at: NOW - 3000, checkpoint: {id: 3}}),
    listThread("pin-working", {pinned: true, status: "running", response_state: "working"}),
    listThread("pin-needs", {pinned: true, status: "needs input", attention_since: NOW - 60, checkpoint: {id: 4}}),
    listThread("pin-later", {pinned: true, attention: "later", checkpoint: {id: 5}}),
    listThread("pin-closed", {pinned: true, attention: "archived", checkpoint: {id: 6}}),
    listThread("pin-snoozed", {pinned: true, snoozed: true, attention: "later", checkpoint: {id: 7}}),
    listThread("pin-agent", {pinned: true, agent_parent_id: "parent", status: "stalled", checkpoint: {id: 8}}),
    listThread("agent", {agent_parent_id: "parent", status: "stalled", checkpoint: {id: 9}})];
  const {sections, groups} = WorkingSet.listSections(threads, {now: NOW, workspace: "/work"});
  assert.deepEqual(sections.pinned.map(t => t.thread_id), ["pin-agent", "pin-needs", "pin-working", "pin-idle", "pin-old", "pin-later"]);
  const elsewhere = ["attention", "working", "quiet", "idle", "empty"].flatMap(name => sections[name].map(t => t.thread_id));
  for (const id of sections.pinned.map(t => t.thread_id)) assert.ok(!elsewhere.includes(id), id + " appears only in Pinned");
  assert.ok(sections.attention.some(t => t.thread_id === "agent"), "an unpinned escalating agent keeps its Attention row");
  assert.ok(!sections.pinned.some(t => ["pin-closed", "pin-snoozed"].includes(t.thread_id)), "closed and snoozed pins wait in their views");
  assert.equal(groups[0].attention, 3, "Attention counts still include pinned threads that need you");
  const parked = WorkingSet.listSections(threads, {now: NOW, workspace: "/work", view: "later"});
  assert.deepEqual(parked.sections.pinned, [], "Later and Closed stay single lists");
});
test("the Pinned section renders first and only when something is pinned", () => {
  const c = listSetup();
  c.render([listThread("reply", {unread_result: true, attention_since: NOW - 60, checkpoint: {id: 1}}), listThread("idle", {checkpoint: {id: 2}})]);
  assert.equal(c.host.querySelectorAll(".tl-section").some(s => s.dataset.section === "pinned"), false);
  c.render([listThread("reply", {unread_result: true, attention_since: NOW - 60, checkpoint: {id: 1}}), listThread("idle", {pinned: true, checkpoint: {id: 2}})]);
  assert.equal(c.host.querySelectorAll(".tl-section")[0].dataset.section, "pinned");
  assert.deepEqual([c.rows("pinned"), c.rows("idle")], [["idle"], []]);
  assert.ok(c.control("idle", "more"), "pinned rows keep their row actions");
});
test("List and Focus share stakes-first Attention ordering and single-action List rows", () => {
  const items = [
    listThread("done-recent", {unread_result: true, attention_reason: "done", attention_since: NOW - 5}),
    listThread("reply-recent", {unread_result: true, attention_reason: "reply", attention_since: NOW - 10}),
    listThread("reminder-mid", {snooze_due: true, attention_since: NOW - 50}),
    listThread("review-older", {unread: true, checkpoint: {id: 3, next_actor: "user", next_action: "Review PR"}, attention_since: NOW - 200}),
    listThread("stalled-oldest", {status: "stalled", attention_since: NOW - 900}),
  ];
  const {sections} = WorkingSet.listSections(items, {now: NOW, workspace: "/work"});
  assert.deepEqual(sections.attention.map(t => t.thread_id), [
    "stalled-oldest",
    "review-older",
    "reminder-mid",
    "reply-recent",
    "done-recent",
  ]);
  const c = listSetup({data: new Map([["withDismiss", true]])});
  c.render([
    listThread("sticky-review", {unread: true, unread_result: true, can_handle_response: true, checkpoint: {id: 2, next_actor: "user", next_action: "Approve design"}, attention_since: NOW - 20}),
    listThread("info-reply", {unread_result: true, can_handle_response: true, attention_reason: "reply", attention_since: NOW - 10}),
    listThread("live-approval", {status: "needs input", unread_result: true, attention_since: NOW - 5}),
  ]);
  assert.ok(c.control("sticky-review", "dismiss"));
  assert.equal(c.control("sticky-review", "read"), undefined);
  assert.ok(c.control("info-reply", "read"));
  assert.equal(c.control("info-reply", "dismiss"), undefined);
  assert.equal(c.control("live-approval", "dismiss"), undefined);
  assert.equal(c.control("live-approval", "read"), undefined);
  c.control("sticky-review", "dismiss").onclick({stopPropagation() {}});
  assert.deepEqual(c.calls, [["dismiss", "sticky-review"]]);
});

test("the inbox row Dismiss action and the row menu share one dismissible rule", () => {
  // A failed or needs-you result can be dismissed when the backend has not decided otherwise.
  assert.equal(WorkingSet.dismissible(thread("failed", {response_state: "failed", unhandled_response: true})), true);
  assert.equal(WorkingSet.dismissible(thread("needs", {checkpoint: {id: 2, next_actor: "user", next_action: "Choose", phase: "validation"}})), true);
  // The backend's explicit answer wins either way.
  assert.equal(WorkingSet.dismissible(thread("denied", {response_state: "failed", can_handle_response: false})), false);
  assert.equal(WorkingSet.dismissible(thread("allowed", {can_handle_response: true})), true);
  // Live approvals, open questions, running work and closed threads resolve only by answering or reopening.
  assert.equal(WorkingSet.dismissible(thread("approval", {status: "needs input", can_handle_response: true})), false);
  assert.equal(WorkingSet.dismissible(thread("question", {open_ask: {question: "Which?"}, can_handle_response: true})), false);
  assert.equal(WorkingSet.dismissible(thread("running", {status: "running", response_state: "working", can_handle_response: true})), false);
  assert.equal(WorkingSet.dismissible(thread("closed", {attention: "archived", can_handle_response: true})), false);
  // The menu derives its item from the same function the row uses.
  const app = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");
  assert.match(app, /if \(WorkingSet\.dismissible\(thread\)\)\s*items\.unshift\(\{label: "Dismiss from Attention"/);
});


function emptyOverviewFixture() {
  const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");
  const controls = {"folder-welcome": {hidden: false}, view: {value: "active"}, search: {value: ""}};
  const state = {folders: {}, viewThreads: []};
  const context = {state, controls, view: {id: "all"}, savedViews: {current: () => context.view}, $: id => controls[id], closedOverviewCount: () => 0,
    node: (tag, textContent) => ({textContent, children: [], setAttribute(key, value) { this[key] = value; }, append(...items) { this.children.push(...items); }})};
  vm.runInNewContext(source.slice(source.indexOf("function overviewEmptyState("), source.indexOf("function closedOverviewCount(")), context);
  return context;
}

test("the Send work prerequisite focuses a project or the folder action without invoking the palette", () => {
  const {state, controls, overviewEmptyState} = emptyOverviewFixture();
  const calls = [];
  const target = name => ({focus() { calls.push(name); }, scrollIntoView() { calls.push("scroll"); }});
  const chooser = controls["folder-welcome"];
  chooser.id = "folder-welcome";
  chooser.querySelector = () => null;
  controls["welcome-folder"] = target("folder");
  controls["send-work-mobile-open"] = {onclick: () => calls.push("palette")};
  const command = () => overviewEmptyState().children[1].children[1];
  const prerequisite = command();
  assert.deepEqual(prerequisite.children.map(part => part.textContent), ["Choose a project", "to send work"]);
  assert.equal(prerequisite["aria-controls"], chooser.id);
  prerequisite.onclick();
  chooser.querySelector = () => target("project");
  prerequisite.onclick();
  assert.deepEqual(calls, ["folder", "scroll", "project", "scroll"]);
  assert.equal(state.folders.selected, undefined);
  state.folders.selected = {name: "Catalog"};
  chooser.hidden = true;
  assert.equal(command().textContent, "Send work");
  command().onclick();
  assert.equal(calls.at(-1), "palette");
  state.folders.selected = null;
  chooser.hidden = false;
  command().onclick();
  assert.deepEqual(calls.slice(-2), ["project", "scroll"]);
});

test("only the unfiltered project chooser labels an empty open conversation inventory", () => {
  const context = emptyOverviewFixture();
  const {state, controls} = context;
  const heading = () => context.overviewEmptyState().children[0].textContent;
  assert.equal(heading(), "No open conversations");
  controls.search.value = "release";
  assert.equal(heading(), "No conversations match these filters");
  controls.search.value = "";
  controls.view.value = "archived";
  assert.equal(heading(), "Nothing open");
  controls.view.value = "active";
  state.viewThreads = [thread("later", {attention: "later"})];
  assert.equal(heading(), "Nothing open");
  state.viewThreads = [];
  context.view = {id: "group-1", kind: "group", name: "Research"};
  assert.equal(heading(), "Nothing open in Research");
  context.view = {id: "all"};
  controls["folder-welcome"].hidden = true;
  assert.equal(heading(), "Nothing open");
  state.folders.selected = {name: "Catalog"};
  assert.equal(heading(), "Nothing open in Catalog");
});

test("an empty active list shows the app's overview empty state; parked lists keep their messages", () => {
  const c = listSetup();
  const statement = {tagName: "section", className: "overview-empty", children: [], dataset: {}, textContent: "Nothing open in work",
    contains: () => false, querySelectorAll: () => [], matches: () => false};
  let calls = 0;
  c.render([], {emptyState: () => { calls++; return statement; }});
  assert.equal(calls, 1);
  assert.equal(c.host.children.length, 1);
  assert.equal(c.host.children[0], statement);
  c.render([], {placement: "archived", emptyState: () => { calls++; return statement; }});
  assert.equal(calls, 1, "Closed keeps its own message");
  assert.equal(c.host.querySelectorAll(".tl-empty")[0].textContent, "No closed threads.");
});

test("a fully empty active list has one message and parked lists retain their messages", () => {
  const c = listSetup();
  c.render([]);
  assert.equal(c.host.querySelectorAll(".tl-section").length, 0);
  assert.equal(c.host.querySelectorAll(".tl-empty").length, 1);
  assert.equal(c.host.querySelectorAll(".tl-empty")[0].textContent, "No threads in this view.");
  for (const [placement, message] of [["later", "Nothing set aside."], ["archived", "No closed threads."]]) {
    c.render([], {placement});
    assert.equal(c.host.querySelectorAll(".tl-section").length, 1);
    assert.equal(c.host.querySelectorAll(".tl-empty").length, 1);
    assert.equal(c.host.querySelectorAll(".tl-empty")[0].textContent, message);
  }
});

test("every populated active section retains its order with Quiet above the empty-thread fold", () => {
  const c = listSetup();
  c.render([
    listThread("pinned", {pinned: true, checkpoint: {id: 1}}),
    listThread("request", {open_ask: {id: 2, question: "Which project?"}, checkpoint: {id: 2}}),
    listThread("running", {status: "running", response_state: "working", checkpoint: {id: 3}}),
    listThread("idle", {checkpoint: {id: 4}}),
    listThread("quiet", {quiet: true, checkpoint: {id: 5}}),
    listThread("blank"),
  ]);
  assert.deepEqual(c.host.querySelectorAll(".tl-section").map(node => node.dataset.section),
    ["pinned", "attention", "working", "idle", "quiet"]);
  assert.equal(c.host.children.at(-1).classList.contains("tl-fold"), true);
});
test("a provider's own subagent is listed beneath its parent and named a Subagent, never an App agent", () => {
  const c = listSetup();
  const subagent = (id, extra) => listThread(id, {browser_session: false, supervisor_thread_id: "lead",
    native_subagent: {provider: "codex", name: "Faraday", role: "explorer", state: "working", exited: false, parent_thread_id: "lead"},
    status: "running", response_state: "working", ...extra});
  c.render([listThread("lead", {title: "Lead", status: "running", response_state: "working"}),
    listThread("worker", {creation_mode: "orchestration", created_by_thread_id: "lead", supervisor_thread_id: "lead", checkpoint: {id: 2}}),
    subagent("explorer", {title: "Survey the parsers"}), subagent("pinned", {title: "Pinned survey", pinned: true})]);
  assert.deepEqual(c.rows("working"), ["lead"]);
  assert.deepEqual(c.rows("pinned"), ["pinned"]);
  const toggle = c.control("lead", "agents");
  assert.match(toggle.text, /1 agent · 2 subagents · 2 working/);
  toggle.onclick({stopPropagation() {}});
  const row = id => c.host.querySelectorAll(".tl-row").filter(item => item.dataset.thread === id);
  assert.match(row("explorer")[0].querySelectorAll(".tl-label")[0].text, /^Subagent · Working/);
  assert.doesNotMatch(row("worker")[0].text, /Subagent/);
  // On a row of its own the relationship line names the parent.
  assert.match(row("pinned")[0].text, /Subagent of Lead/);
  assert.doesNotMatch(row("pinned")[0].text, /App agent of/);
});

test("List previews share plain emphasis, inline code and link labels without altering the checkpoint", () => {
  const c = listSetup();
  const summary = "Imported **4,280 records**. See [*report*](https://example.org/log) and `a_b_c <img>`.";
  const t = listThread("library", {checkpoint: {id: 2, summary}});
  c.render([t]);
  const visible = "Imported 4,280 records. See report and a_b_c <img>.";
  assert.equal(c.host.querySelectorAll(".tl-text")[0].text, visible);
  const tooltip = c.host.querySelectorAll(".tl-summary")[0].title;
  assert.ok(tooltip.endsWith(visible));
  assert.equal(c.control("library", "open").attrs["aria-description"], tooltip);
  assert.equal(c.host.querySelectorAll("img").length, 0);
  assert.equal(c.host.querySelectorAll("a").length, 0);
  assert.equal(t.checkpoint.summary, summary);
});

test("List previews keep literals, commands, deletions and incomplete markup readable", () => {
  const c = listSetup();
  const summary = "Use src/**/*.js, __init__.py, a*b*c, log_file_name and `**literal**`. ~~Cancelled~~ **unfinished";
  c.render([listThread("files", {checkpoint: {id: 3, summary}})]);
  assert.equal(c.host.querySelectorAll(".tl-text")[0].text, summary.replaceAll("`", ""));
});

test("List search highlights cleaned summaries and preserves literal Markdown matches", () => {
  const c = listSetup();
  const summary = "Imported **4,280 records**.";
  const t = listThread("library", {checkpoint: {id: 2, summary}});
  for (const query of ["4,280", "**4,280"]) {
    c.render([t], {search: {query, status: "ready", items: new Map()}});
    const text = c.host.querySelectorAll(".tl-text")[0];
    assert.equal(text.text, query.startsWith("*") ? summary : "Imported 4,280 records.");
    assert.equal(text.querySelectorAll("mark")[0].text, query);
  }
});

test("List previews retain the matching destination and accessible evidence under an active request", () => {
  const c = listSetup();
  const thread = listThread("archive", {open_ask: {question: "Approve **export**?"}});
  const excerpt = "See [audit](https://example.org/catalog).";
  const items = new Map([["archive", {matches: [{excerpt}]}]]);
  for (const query of ["audit", "catalog"]) {
    c.render([thread], {search: {query, status: "ready", items}});
    assert.equal(c.host.querySelectorAll(".tl-text")[0].text, "Approve export?");
    const description = c.control("archive", "open").attrs["aria-description"];
    assert.ok(description.endsWith("Saved message: " + (query === "audit" ? "See audit." : excerpt)));
  }
});

test("filtered List counts one thread for a matching title and multiple passages", () => {
  const c = listSetup();
  const title = "Collection ".repeat(20) + "catalog";
  const thread = listThread("archive", {title, checkpoint: {id: 1, summary: "Index verified."}});
  const search = {query: "catalog", status: "ready", items: new Map([
    ["archive", {matches: [{excerpt: "The catalog includes <old> records."}, {excerpt: "A catalog update."}]}],
  ])};
  c.render([thread], {search});
  assert.equal(c.host.querySelectorAll(".tl-row").length, 1);
  assert.equal(c.host.querySelectorAll("strong")[0].text, "1 thread found");
  assert.equal(c.host.querySelectorAll(".tl-text")[0].text, "The catalog includes <old> records.");
  assert.equal(c.host.querySelectorAll(".tl-source")[0].text, "Saved message");
  c.render([thread], {search: {...search, serial: 2, includesSaved: true,
    compactCoverage: "Searched 1 thread & saved messages"}});
  assert.equal(c.host.querySelectorAll(".tl-coverage")[0].text, "Searched 1 thread & saved messages");
  assert.equal(c.host.querySelectorAll(".tl-source")[0].text, "Message");
  const open = c.control("archive", "open");
  assert.equal(open.text, title);
  assert.equal(open.title, title);
  assert.equal(open.querySelectorAll("mark")[0].text, "catalog");
  assert.match(open.attrs["aria-description"], /Saved message: The catalog includes <old> records/);
});

test("only successful single-section results move a redundant heading count to accessible text", () => {
  const c = listSetup();
  const thread = listThread("a", {title: "Catalog", checkpoint: {id: 1}});
  const search = {query: "catalog", status: "ready", items: new Map()};
  const count = () => c.host.querySelectorAll(".tl-count")[0];
  c.render([thread], {search});
  assert.equal(count().text, "1");
  assert.ok(count().classList.contains("sr-only"));
  for (const status of ["limited", "failed", "pending", "truncated"]) {
    c.render([thread], {search: {...search, status}});
    assert.ok(!count().classList.contains("sr-only"));
  }
  c.render([{...thread, quiet: true}], {search});
  assert.ok(!count().classList.contains("sr-only"));
  assert.equal(quietToggle(c).text, "Quiet1");
  c.render([thread]);
  assert.ok(!count().classList.contains("sr-only"));
});

test("matching saved passages retain distinct subjects and accessible text under identical titles", () => {
  const c = listSetup();
  const passages = ["The accessibility audit of the new catalog found missing labels.", "The library catalog export includes <North>."];
  const threads = passages.map((_, i) => listThread(String(i), {title: "Release", checkpoint: {id: i + 1}}));
  const items = new Map(passages.map((excerpt, i) => [String(i), {matches: [{excerpt}]}]));
  c.render(threads, {search: {query: "catalog", status: "ready", items}});
  assert.equal(c.host.querySelectorAll(".tl-saved-passage").length, 2);
  for (const t of threads) {
    const text = passages[t.thread_id];
    const row = c.host.querySelectorAll(".tl-row").find(row => row.dataset.thread === t.thread_id);
    assert.equal(row.querySelectorAll(".tl-text")[0].text, text);
    assert.equal(c.control(t.thread_id, "open").attrs["aria-description"], "Saved message: " + text);
  }
});

test("filtered List announces all threads found as Quiet expands and collapses", () => {
  const c = listSetup();
  const threads = ["a", "b", "c"].map(id =>
    listThread(id, {title: "Catalog " + id, quiet: id === "c", checkpoint: {id: 1}}));
  const compactCoverage = "Searched 5 threads & saved messages";
  c.render(threads, {search: {query: "catalog", status: "ready", items: new Map(), compactCoverage}});
  function check(expanded) {
    assert.equal(quietToggle(c).attrs["aria-expanded"], String(expanded));
    assert.ok(c.host.querySelectorAll(".tl-count").every(n => !n.classList.contains("sr-only")));
    assert.equal(c.host.querySelectorAll(".tl-row").length, expanded ? 3 : 2);
    const feedback = c.host.querySelectorAll(".tl-search-feedback")[0];
    assert.equal(feedback.attrs.role, "status");
    assert.equal(feedback.querySelectorAll("strong")[0].text, "3 threads found");
    assert.equal(feedback.querySelectorAll(".tl-coverage")[0].text, compactCoverage);
  }
  check(false);
  quietToggle(c).onclick();
  check(true);
  quietToggle(c).onclick();
  check(false);
});

test("filtered List labels only initial failures as local and keeps scope explicit when empty", () => {
  const c = listSetup();
  const thread = listThread("archive", {title: "Catalog", checkpoint: {id: 1}});
  const search = {query: "catalog", status: "failed", items: new Map(), pages: 0};
  const feedback = () => c.host.querySelectorAll(".tl-search-feedback")[0].text;
  c.render([thread], {search});
  assert.match(feedback(), /1 local thread found.*failed.*incomplete/);
  search.pages = 1;
  search.coverage = "5 threads in scope";
  search.compactCoverage = "Searched 5 threads & saved messages";
  c.render([thread], {search});
  assert.match(feedback(), /1 thread found.*5 threads in scope.*failed.*incomplete/);
  assert.doesNotMatch(feedback(), /local/);
  c.render([], {search: {...search, status: "ready"}});
  assert.match(feedback(), /5 threads in scope/);
});

test("saved passage refreshes without changing thread identity and never displaces a request", () => {
  const c = listSetup();
  const thread = listThread("a", {checkpoint: {id: 1, summary: "Export verified."}});
  const search = {query: "catalog", serial: 1, status: "pending", items: new Map()};
  c.render([thread], {search, revision: 1});
  search.status = "ready";
  search.items.set("a", {matches: [{excerpt: "A catalog <img>"}]});
  c.render([thread], {search, revision: 1});
  assert.equal(c.host.querySelectorAll(".tl-text")[0].text, "A catalog <img>");
  assert.equal(c.host.querySelectorAll("img").length, 0);
  c.render([{...thread, open_ask: {question: "Approve export?"}}, listThread("b", {title: "catalog"})],
    {search: {...search, status: "failed"}});
  assert.equal(c.host.querySelectorAll("strong")[0].text, "2 threads found");
  assert.match(c.host.querySelectorAll(".tl-summary")[0].text, /Approve export/);
  assert.match(c.control("a", "open").attrs["aria-description"], /Saved message: A catalog/);
});

test("filtered List keeps unread and stalled summaries ahead of historical passages", () => {
  for (const state of [{unread_result: true}, {status: "stalled"}]) {
    const c = listSetup();
    const result = listThread("report", {...state, checkpoint: {id: 4, summary: "Review the export."}});
    const search = {query: "catalog", status: "ready", items: new Map([
      ["report", {matches: [{excerpt: "Old catalog entry."}]}],
    ])};
    c.render([result], {search});
    assert.equal(c.host.querySelectorAll(".tl-text")[0].text, "Review the export.");
    assert.match(c.control("report", "open").attrs["aria-description"], /Saved message: Old catalog entry/);
  }
});

test("phone search reserves the shared column for every rendered mark and folded family", () => {
  const css = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/working-set.css"), "utf8");
  const rule = css.match(/\.thread-list:has\(> \.tl-search\):not\(:has\(\.tl-row:is\(([^)]+)\)\)\) \.tl-row\s*\{([^}]+)\}/);
  assert.ok(rule);
  assert.match(rule[2], /--tl-mark: 0/);
  const protectedClasses = rule[1].split(",").map(selector => selector.trim().slice(1));
  const c = listSetup();
  const root = listThread("root", {pinned: true, checkpoint: {id: 1}});
  const search = {query: "thread", status: "ready", items: new Map()};
  const render = extra => {
    c.render([root, listThread("other", {checkpoint: {id: 2}, ...extra})], {search});
    return c.host.querySelectorAll(".tl-row").filter(row => protectedClasses.some(cls => row.classList.contains(cls)));
  };
  assert.equal(render({}).length, 0);
  for (const state of [{response_state: "working"}, {response_state: "failed"}, {unread_result: true},
    {open_ask: {question: "Approve?"}}, {status: "stalled"}]) {
    assert.deepEqual(render(state).map(row => row.dataset.thread), ["other"]);
  }
  assert.deepEqual(render({supervisor_thread_id: "root"}).map(row => row.dataset.thread), ["root"]);
  c.control("root", "agents").onclick();
  assert.ok(c.host.querySelectorAll(".tl-agent").some(row => protectedClasses.some(cls => row.classList.contains(cls))));
  assert.equal(render({}).length, 0);
  c.render([root]);
  assert.equal(c.host.querySelectorAll(".tl-search").length, 0);
});

test("Focus unread indicator appears consistently by every unread title including Failed/Blocked/Review, clears on read, and orders Peek at trailing edge", () => {
  const c = setup();
  const doc = c.doc;
  const ui = WorkingSet.create({
    document: doc,
    window: {performance: {now: () => 1000}, setTimeout: () => 1, clearTimeout() {}, ResizeObserver: class { observe() {} disconnect() {} }},
    storage: null,
    renderCard(t) {
      const card = doc.createElement("div"); card.className = "thread-card";
      const btn = doc.createElement("button"); btn.className = "session"; btn.dataset.thread = t.thread_id;
      const title = doc.createElement("div"); title.className = "session-title";
      const nameSpan = doc.createElement("span"); nameSpan.textContent = t.title;
      const state = doc.createElement("span"); state.className = "card-state";
      state.textContent = t.response_state === "failed" ? "Failed" : t.status === "needs input" ? "Blocked" : t.attention_reason === "review" ? "Review requested" : "Done";
      title.append(nameSpan, state);
      const meta = doc.createElement("div"); meta.className = "card-meta";
      const time = doc.createElement("span"); time.className = "card-time"; time.textContent = "5m ago";
      meta.append(time);
      btn.append(title, meta);
      const actions = doc.createElement("div"); actions.className = "card-actions";
      const peek = doc.createElement("button"); peek.className = "quiet card-peek"; peek.dataset.action = "peek"; peek.textContent = "Peek";
      actions.append(peek);
      card.append(btn, actions);
      return card;
    },
    onRead() {}, onDismiss() {},
  });
  const host = doc.createElement("section"); host.hidden = false; doc.body.append(host);
  const items = [
    thread("failed-unread", {project_id: "g1", project_name: "Ops", response_state: "failed", unhandled_response: true, unread_result: true, attention_reason: "blocked"}),
    thread("blocked-unread", {project_id: "g1", project_name: "Ops", status: "needs input", response_state: "input", unread_result: true}),
    thread("review-unread", {project_id: "g1", project_name: "Ops", unhandled_response: true, unread_result: true, attention_reason: "review"}),
    thread("update-unread", {project_id: "g2", project_name: "Events", unhandled_response: true, unread_result: true, attention_reason: "update"}),
    thread("blocked-read", {project_id: "g1", project_name: "Ops", status: "needs input", response_state: "input", unread_result: false}),
    thread("working-active", {project_id: "g2", project_name: "Events", status: "running", response_state: "working", unread_result: false}),
    thread("idle-read", {project_id: "g2", project_name: "Events", work_phase: "planning"}),
  ];
  ui.render(items, host, {workspace: "/work"});
  const activePage = () => host.querySelectorAll(".ws-page").find(p => p.attrs["aria-hidden"] === "false");
  for (const id of ["failed-unread", "blocked-unread", "review-unread", "update-unread"]) {
    const card = activePage().querySelector(`[data-card-thread="${id}"]`);
    const mark = card.querySelector(".ws-unread-mark");
    assert.ok(mark, `${id} renders a consistent unread indicator`);
    assert.equal(mark.getAttribute("role"), "img");
    assert.equal(mark.getAttribute("aria-label"), "Unread");
    assert.equal(card.dataset.wsUnread, "true");
    assert.ok(card.querySelector(".card-state"), `${id} keeps its single explicit reason`);
    assert.ok(card.querySelector(".ws-card-foot"), `${id} pairs metadata and actions in ws-card-foot`);
  }
  for (const id of ["blocked-read", "working-active"]) {
    const card = activePage().querySelector(`[data-card-thread="${id}"]`);
    assert.equal(card.querySelector(".ws-unread-mark"), null, `${id} omits unread indicator when read/working`);
    assert.equal(card.dataset.wsUnread, "false");
  }
  // Peek sits at the trailing end of .card-end-actions, strictly after Dismiss / Mark read
  const failedEnd = activePage().querySelector('[data-card-thread="failed-unread"]').querySelector(".card-end-actions");
  assert.deepEqual(failedEnd.children.map(n => n.dataset.action), ["dismiss", "peek"]);
  const updateEnd = activePage().querySelector('[data-card-thread="update-unread"]').querySelector(".card-end-actions");
  assert.deepEqual(updateEnd.children.map(n => n.dataset.action), ["read", "peek"]);
  const blockedEnd = activePage().querySelector('[data-card-thread="blocked-read"]').querySelector(".card-end-actions");
  assert.deepEqual(blockedEnd.children.map(n => n.dataset.action), ["peek"]);

  // Marking failed-unread and review-unread read clears their unread indicators while keeping their sticky requests in Attention
  ui.render(items.map(t => (t.thread_id === "failed-unread" || t.thread_id === "review-unread") ? {...t, unread_result: false} : t), host, {workspace: "/work"});
  for (const id of ["failed-unread", "review-unread"]) {
    const card = activePage().querySelector(`[data-card-thread="${id}"]`);
    assert.ok(card, `${id} remains in Attention after read`);
    assert.equal(card.querySelector(".ws-unread-mark"), null, `${id} clears unread indicator on read`);
    assert.equal(card.dataset.wsUnread, "false");
  }
  // Switching to Replies sets matrix data-selected-level="1"
  host.querySelectorAll(".ws-level")[1].onclick();
  assert.equal(host.querySelector(".ws-matrix").dataset.selectedLevel, "1");
  // Idle keeps card-meta inside .session for title-row proximity
  host.querySelectorAll(".ws-level")[2].onclick();
  const idleCard = activePage().querySelector('[data-card-thread="idle-read"]');
  assert.equal(idleCard.querySelector(".ws-card-foot"), null);
  assert.ok(idleCard.querySelector(".session").querySelector(".card-meta"));
  ui.destroy();
});

test("Focus unread predicate stays consistent across counts and title marks for running unseen checkpoints, idle checkpoints and archived threads", () => {
  const c = setup();
  const doc = c.doc;
  const ui = WorkingSet.create({
    document: doc,
    window: {performance: {now: () => 1000}, setTimeout: () => 1, clearTimeout() {}, ResizeObserver: class { observe() {} disconnect() {} }},
    storage: null,
    renderCard(t) {
      const card = doc.createElement("div"); card.className = "thread-card";
      const btn = doc.createElement("button"); btn.className = "session"; btn.dataset.thread = t.thread_id;
      const title = doc.createElement("div"); title.className = "session-title";
      const nameSpan = doc.createElement("span"); nameSpan.textContent = t.title;
      const state = doc.createElement("span"); state.className = t.status === "running" ? "sr-only" : "card-state";
      state.textContent = t.status === "running" ? "Working" : "Done";
      title.append(nameSpan, state);
      btn.append(title);
      card.append(btn);
      return card;
    },
    onRead() {}, onDismiss() {},
  });
  const host = doc.createElement("section"); host.hidden = false; doc.body.append(host);
  const runUnread = thread("run-cp", {project_id: "g1", project_name: "Ops", status: "running", response_state: "working", unread: true, unread_result: false});
  const idleUnread = thread("idle-cp", {project_id: "g1", project_name: "Ops", unread: true, unread_result: false});
  const closedUnread = thread("closed-cp", {project_id: "g1", project_name: "Ops", attention: "archived", unread: true, unread_result: true});
  assert.equal(WorkingSet.isUnread(runUnread), true);
  assert.equal(WorkingSet.isUnread(idleUnread), true);
  assert.equal(WorkingSet.isUnread(closedUnread), false);

  ui.render([runUnread, idleUnread], host, {workspace: "/work"});
  const activePage = () => host.querySelectorAll(".ws-page").find(p => p.attrs["aria-hidden"] === "false");
  const levels = () => host.querySelectorAll(".ws-level");
  // Running unseen checkpoint: counted in Attention unread AND marked on card title, stays Working with zero Mark read/Dismiss and zero Replies membership
  assert.match(levels()[0].getAttribute("aria-label"), /1 unread/);
  assert.equal(levels()[1].querySelector(".ws-level-count").textContent, "0", "running unseen checkpoint does not enter Replies");
  const runCard = activePage().querySelector('[data-card-thread="run-cp"]');
  assert.ok(runCard.querySelector(".ws-unread-mark"), "running unseen checkpoint displays title unread indicator");
  assert.equal(runCard.querySelector(".card-state").textContent, "Working");
  assert.equal(runCard.querySelector('[data-action="read"]'), null);
  assert.equal(runCard.querySelector('[data-action="dismiss"]'), null);
  // Idle unseen checkpoint: counted in Idle unread AND marked on Idle card title
  assert.match(levels()[2].getAttribute("aria-label"), /1 unread/);
  levels()[2].onclick();
  assert.ok(activePage().querySelector('[data-card-thread="idle-cp"]').querySelector(".ws-unread-mark"));

  // Clearing unread on refresh clears both count and title mark for running and idle threads
  levels()[0].onclick();
  ui.render([{...runUnread, unread: false}, {...idleUnread, unread: false}], host, {workspace: "/work"});
  assert.doesNotMatch(levels()[0].getAttribute("aria-label"), /unread/);
  assert.equal(activePage().querySelector('[data-card-thread="run-cp"]').querySelector(".ws-unread-mark"), null);
  assert.doesNotMatch(levels()[2].getAttribute("aria-label"), /unread/);

  // Archived (Closed) threads never count or mark unread
  ui.render([closedUnread], host, {workspace: "/work", placement: "archived"});
  assert.doesNotMatch(levels()[2].getAttribute("aria-label"), /unread/);
  assert.equal(activePage().querySelector('[data-card-thread="closed-cp"]').querySelector(".ws-unread-mark"), null);
  ui.destroy();
});

test("Focus table renders state-invariant cell format across Attention, Replies and Idle without orange diamonds or bare bang codes", () => {
  const c = setup();
  const list = [
    thread("ask", {project_id: "g1", project_name: "Branch operations", status: "needs input", response_state: "input"}),
    thread("review", {project_id: "g1", project_name: "Branch operations", unhandled_response: true, unread_result: true, attention_reason: "review"}),
    thread("update", {project_id: "g2", project_name: "Public programs", unhandled_response: true, unread_result: true, attention_reason: "update"}),
    thread("idle-1", {project_id: "g2", project_name: "Public programs"}),
  ];
  c.render(list);
  const snapshotCells = () => c.host.querySelectorAll(".ws-cell").map(cell => ({
    group: cell.dataset.group,
    level: cell.dataset.level,
    count: cell.querySelector(".ws-cell-count")?.textContent || "",
    need: cell.querySelector(".ws-cell-need")?.textContent || "",
    hasUnread: Boolean(cell.querySelector(".ws-cell-unread")),
    hasDiamond: Boolean(cell.querySelector(".ws-cell-need-mark")),
    ariaLabel: cell.getAttribute("aria-label"),
  }));
  const onAttn = snapshotCells();
  c.selectLevel(1);
  const onReplies = snapshotCells();
  c.selectLevel(2);
  const onIdle = snapshotCells();
  assert.deepEqual(onReplies, onAttn, "switching to Replies does not change any cell format or content");
  assert.deepEqual(onIdle, onAttn, "switching to Idle does not change any cell format or content");
  assert.equal(onAttn.some(x => x.hasDiamond), false, "no orange diamond marks exist in the table");
  assert.equal(onAttn.some(x => x.need.includes("!")), false, "no cryptic !N codes exist in the table");
  const legendText = c.host.querySelector(".ws-map-legend")?.querySelectorAll("span, p").map(n => n.textContent).join(" ");
  assert.match(legendText, /Unread/i);
  assert.match(legendText, /Some unread replies also need you\./);
  // Unified desktop header keeps .ws-level buttons directly in .ws-matrix-head with zero .ws-labels duplication
  assert.equal(c.host.querySelector(".ws-labels"), null);
  const headLevels = () => c.host.querySelector(".ws-matrix-head").querySelectorAll(".ws-level");
  assert.equal(headLevels().length, 3);
  assert.deepEqual(headLevels().map(b => b.getAttribute("aria-pressed")), ["false", "false", "true"]);
  // Switching to an empty destination via the sticky column heading still works and announces Empty
  c.selectGroup("Public programs");
  c.render([thread("read-idle", {project_id: "g2", project_name: "Public programs"})]);
  headLevels()[1].onclick();
  assert.equal(c.page().dataset.level, "1");
  assert.equal(headLevels()[1].getAttribute("aria-pressed"), "true");
  assert.match(headLevels()[1].getAttribute("aria-label"), /Replies to read · Empty/);
});

test("Focus surfaces Open conversation inside the single conversation button only for blocking questions and review requests while preserving authored summaries", () => {
  const c = setup();
  const doc = c.doc;
  const opened = [];
  const ui = WorkingSet.create({
    document: doc,
    window: {innerWidth: 1360, innerHeight: 850, performance: {now: () => 1000}, setTimeout: () => 1, clearTimeout() {}, ResizeObserver: class { observe() {} disconnect() {} }},
    storage: null,
    renderCard(t) {
      const card = doc.createElement("div"); card.className = "thread-card";
      const btn = doc.createElement("button"); btn.type = "button"; btn.className = "session"; btn.dataset.thread = t.thread_id;
      btn.onclick = () => opened.push(t.attention_target_thread_id || t.thread_id);
      const copy = doc.createElement("div"); copy.className = "attention-copy";
      const title = doc.createElement("div"); title.className = "session-title";
      const nameSpan = doc.createElement("span"); nameSpan.textContent = t.title;
      const state = doc.createElement("span"); state.className = "card-state"; state.textContent = "Blocked";
      title.append(nameSpan, state);
      const summary = doc.createElement("p"); summary.className = "work-summary"; summary.textContent = t.summaryText;
      copy.append(title, summary);
      if (t.nextStep) {
        const next = doc.createElement("div"); next.className = "next-action"; next.textContent = t.nextStep;
        copy.append(next);
      }
      const meta = doc.createElement("div"); meta.className = "card-meta";
      copy.append(meta);
      btn.append(copy);
      card.append(btn);
      return card;
    },
    onRead() {}, onDismiss() {},
  });
  const host = doc.createElement("section"); host.hidden = false; doc.body.append(host);
  const items = [
    thread("ask", {project_id: "g1", project_name: "Ops", status: "needs input", response_state: "input", summaryText: "Two branches use the old catalog.", nextStep: "Should both stay online?"}),
    thread("review", {project_id: "g1", project_name: "Ops", unhandled_response: true, unread_result: true, attention_reason: "review", summaryText: "Rota covers six branches.", nextStep: "Approve Saturday hours."}),
    thread("failed", {project_id: "g1", project_name: "Ops", response_state: "failed", unhandled_response: true, unread_result: true, summaryText: "Failed: Calendar export stopped."}),
    thread("update", {project_id: "g1", project_name: "Ops", unhandled_response: true, unread_result: true, attention_reason: "update", summaryText: "Completed: New route reaches all schools."}),
    thread("working", {project_id: "g1", project_name: "Ops", status: "running", response_state: "working", summaryText: "Indexing records."}),
    thread("idle-1", {project_id: "g1", project_name: "Ops", summaryText: "Completed: Archive verified."}),
  ];
  ui.render(items, host, {workspace: "/work"});
  const activePage = () => host.querySelectorAll(".ws-page").find(p => p.attrs["aria-hidden"] === "false");
  for (const id of ["ask", "review"]) {
    const wrap = activePage().querySelector(`[data-card-thread="${id}"]`);
    const btn = wrap.querySelector(".session");
    assert.equal(btn.tagName, "button");
    const cue = btn.querySelector(".ws-open-cue");
    assert.ok(cue, `${id} renders Open conversation inside the single conversation button`);
    assert.match(cue.textContent, /^Open conversation/);
    assert.equal(btn.querySelectorAll("button").length, 0, `${id} has no nested buttons`);
    assert.equal(wrap.querySelectorAll(".session").length, 1, `${id} has no duplicate tab stop`);
    btn.onclick();
  }
  assert.deepEqual(opened, ["ask", "review"]);
  for (const id of ["failed", "update", "working"]) {
    const wrap = activePage().querySelector(`[data-card-thread="${id}"]`);
    assert.equal(wrap.querySelector(".ws-open-cue"), null, `${id} does not show Open conversation cue`);
  }
  // Preserves authored prefixes verbatim (Failed:, Completed:)
  assert.equal(activePage().querySelector('[data-card-thread="failed"]').querySelector(".work-summary").textContent, "Failed: Calendar export stopped.");
  assert.equal(activePage().querySelector('[data-card-thread="update"]').querySelector(".work-summary").textContent, "Completed: New route reaches all schools.");
  // Idle cards also never render Open conversation and preserve Completed: prefix
  host.querySelectorAll(".ws-level")[2].onclick();
  const idleWrap = activePage().querySelector('[data-card-thread="idle-1"]');
  assert.equal(idleWrap.querySelector(".ws-open-cue"), null);
  assert.equal(idleWrap.querySelector(".work-summary").textContent, "Completed: Archive verified.");
  ui.destroy();
});

test("Focus compact selector reflects selected-state counts, empty Replies routes to Attention with real request count, and aggregate labels match grouping", () => {
  const c = setup();
  c.win.innerWidth = 390;
  c.win.innerHeight = 844;
  const list = [
    thread("ask1", {project_id: "g1", project_name: "Ops", domain: "ops", status: "needs input", response_state: "input"}),
    thread("ask2", {project_id: "g1", project_name: "Ops", domain: "ops", status: "needs input", response_state: "input"}),
    thread("idle1", {project_id: "g1", project_name: "Ops", domain: "ops"}),
  ];
  c.render(list);
  const toggle = () => c.host.querySelector(".ws-group-toggle");
  // Attention selected -> shows Attention's 2 need you
  assert.match(toggle().getAttribute("aria-label"), /All groups · 2 need you · Switch group or grouping/);
  // Switch to empty Replies to read -> shows 0 replies (never Attention's 2 need you) and first empty action is Review 2 requests in Attention
  c.selectLevel(1);
  assert.match(toggle().getAttribute("aria-label"), /All groups · 0 replies · Switch group or grouping/);
  assert.doesNotMatch(toggle().getAttribute("aria-label"), /need you/);
  const emptyBtns = c.page().querySelector(".ws-empty-links").querySelectorAll("button");
  assert.equal(emptyBtns[0].textContent, "Review 2 requests in Attention");
  assert.equal(emptyBtns[1].textContent, "Idle (1)");
  // Clicking Review 2 requests opens Attention for the same group without mutating
  emptyBtns[0].onclick();
  assert.equal(c.page().dataset.level, "0");
  // Switch to Idle -> shows Idle's 1 conversation, not Attention's 2 need you
  c.selectLevel(2);
  assert.match(toggle().getAttribute("aria-label"), /All groups · 1 conversation · Switch group or grouping/);
  // Switch grouping to Domain -> All domains; Workspace -> All workspaces
  c.selectLevel(1);
  const sel = c.host.querySelector("select");
  sel.value = "domain"; sel.onchange();
  assert.equal(c.page().querySelector(".ws-level-scope").textContent, "All domains");
  assert.match(c.page().querySelector(".ws-empty").textContent, /across these domains\./);
  assert.match(toggle().getAttribute("aria-label"), /^All domains · 0 replies · Grouped by Domain · Switch domain or grouping$/);
  const sel2 = c.host.querySelector("select");
  sel2.value = "workspace"; sel2.onchange();
  assert.equal(c.page().querySelector(".ws-level-scope").textContent, "All workspaces");
  assert.match(c.page().querySelector(".ws-empty").textContent, /across these workspaces\./);
  assert.match(toggle().getAttribute("aria-label"), /^All workspaces · 0 replies · Grouped by Workspace · Switch workspace or grouping$/);
});
