"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {ThreadPanes} = require("../plugins/agent-coord/scripts/agent_coord/web/thread-panes.js");
const {Model, Workspace, describe} = require("../plugins/agent-coord/scripts/agent_coord/web/dispatcher-workspace.js");
require("../plugins/agent-coord/scripts/agent_coord/web/dispatch.js");

const thread = (id, values = {}) => ({thread_id: id, title: "Work " + id, attention: "now",
  project_cwd: "/work", response_state: "working", status: "running", ...values});
const handoff = (id, target, values = {}) => ({key: "request:" + id, target,
  state: "accepted", createdAt: id * 100, ...values});
const completed = (id, values = {}) => thread(id, {response_state: "update", status: "idle",
  turn_completion: {id: 20, status: "completed", completed_at: 2000}, unread_result: true,
  response_classification: {status: "classified", choice: "findings"},
  checkpoint: {summary: "The investigation found a slow dependency.", next_actor: "nobody", next_action: ""},
  ...values});

function workspaceLifecycle({width = 1080, height = 600} = {}) {
  const callbacks = {}, elements = new Map();
  const document = {
    activeElement: null, querySelector: () => null,
    addEventListener: (name, callback, capture) => {
      callbacks[name === "keydown" && capture ? "shortcut" : name] = callback;
    },
    getElementById: id => {
      if (!elements.has(id)) elements.set(id, {hidden: true,
        classList: {toggle() {}}, setAttribute() {}, focus() { document.activeElement = this; },
        contains(element) { return this === element; },
      });
      return elements.get(id);
    },
    body: {classList: {add() {}, remove() {}, toggle() {}}},
  };
  const storage = new Map(), measurements = [], focused = [], media = {matches: width <= 800};
  const panes = {records: new Map(), layouts: new Map(), active: false,
    container: {hidden: true, getBoundingClientRect() {
      measurements.push(this.hidden);
      return {width: this.hidden ? 0 : width, height: this.hidden ? 0 : height};
    }},
    get layout() { return this.layouts.get(this.viewId); },
    get selected() { return this.layout?.selected; },
    set selected(id) { this.layout.selected = id; },
    record(item) { this.records.set(item.thread_id, {...this.records.get(item.thread_id), thread: item}); },
    getDraft: () => ({text: "", images: []}), render() {}, changed() {}, onFocus() {},
    position() {}, focus(id) { this.selected = id; focused.push(id); },
  };
  const workspace = new Workspace({document, panes,
    view: {matchMedia: () => media, addEventListener: (name, callback) => { callbacks[name] = callback; }, setTimeout: callback => callback()},
    storage: {getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value)},
    fetchThread: async id => thread(id), onError: error => { throw error; }, openDispatcher() {},
  });
  workspace.render = items => { workspace.rendered = items; };
  return {workspace, callbacks, panes, storage, measurements, focused, media};
}

test("mobile keeps routed work in the list until opened and shows only one conversation", async () => {
  const {workspace, panes} = workspaceLifecycle({width: 768, height: 1024});
  workspace.show("dispatcher", "/work");
  const inventory = [thread("a"), thread("b")];
  const receipts = inventory.map((item, i) => ({id: i + 1, dispatcher_id: "dispatcher",
    target_id: item.thread_id, state: "accepted", created_at: 100}));
  workspace.update(inventory, {work_thread: {thread_id: "dispatcher"}, dispatchRequests: receipts});
  assert.equal(workspace.capacity, 1);
  assert.deepEqual(workspace.model.visible, [], "New work must not take over the mobile screen");
  assert.equal(workspace.model.items.length, 2);
  await workspace.open("a");
  assert.deepEqual(panes.layout.order, ["a"]);
  await workspace.open("b");
  assert.deepEqual(panes.layout.order, ["b"]);
  assert.equal(workspace.model.items.length, 2, "Other work remains available on return");
  workspace.update([completed("a"), completed("b")]);
  assert.deepEqual(workspace.model.visible, ["b"], "Completion must not dismiss the open conversation");
});

function renderedWorkspace() {
  const fixture = workspaceLifecycle({width: 390, height: 844}), {workspace} = fixture;
  const {document} = workspace;
  document.elementFromPoint = () => document.activeElement;
  function element(tag = "div") {
    return {tag, children: [], dataset: {}, attributes: {}, className: "", disabled: false,
      get textContent() { return (this.text || "") + this.children.map(child => child.textContent).join(""); },
      set textContent(value) { this.text = value; this.children = []; },
      ownerDocument: document,
      contains(target) { return this === target; },
      getBoundingClientRect() { return {left: 12, top: this.top ?? 40, width: 120, height: 44}; },
      focus() {
        if (document.activeElement !== this) document.activeElement?.onblur?.();
        document.activeElement = this;
      },
      scrollIntoView(options) { this.scrolled = options; },
      append(...children) { this.children.push(...children); },
      replaceChildren(...children) { this.children = children; },
      setAttribute(key, value) { this.attributes[key] = value; }};
  }
  workspace.document.createElement = element;
  const lists = {};
  for (const id of ["dispatcher-attention", "dispatcher-running", "dispatcher-results"]) {
    const list = lists[id] = element(), count = element("small");
    workspace.$(id).querySelector = selector => selector === ".dispatch-items" ? list : count;
  }
  workspace.render = Workspace.prototype.render;
  workspace.show("dispatcher", "/work");
  return {...fixture, lists};
}

test("activity previews extract text while preserving code, identifiers, failure details and source", () => {
  const checkpoint = {summary: "Import **failed** for `**literal**` in __init__ and file_name_v2.",
    next_actor: "user", next_action: "Check [logs](https://example.invalid) for <input>."};
  const original = JSON.stringify(checkpoint);
  const item = describe(completed("a", {checkpoint, response_state: "failed"}));
  assert.equal(item.summary, "Import failed for **literal** in __init__ and file_name_v2. Check logs for <input>.");
  assert.equal(JSON.stringify(checkpoint), original);
  const request = handoff(22, "a", {state: "queued", receipt: {body: {message: "Run **again**"}}});
  assert.equal(describe(completed("a", {checkpoint}), request).summary, "Run again");
});

test("an unsnoozed question takes precedence over progress and cannot be handled from the list", async () => {
  const {workspace, lists} = renderedWorkspace();
  workspace.dismissThread = () => assert.fail("A question is answered in its conversation");
  const item = thread("a", {can_handle_response: true, open_ask: {question: "Include **both** branches?"},
    checkpoint: {summary: "Comparing branches."}});
  workspace.model.ids.add("a");
  workspace.update([item]);
  assert.equal(workspace.model.items[0].summary, "Include both branches?");
  assert.equal(lists["dispatcher-attention"].children[0].children.length, 1);
  await workspace.dismiss(item);
  workspace.update([{...item, open_ask: {...item.open_ask, snoozed: true}}]);
  assert.equal(workspace.model.items[0].summary, "Comparing branches.");
});

test("delivery alone replaces first use and opens only the project dispatcher", () => {
  const {workspace, lists} = renderedWorkspace();
  let expanded = 0;
  workspace.openDispatcher = () => expanded++;
  const receipt = {id: 9, state: "failed", error: "Unknown folder", body: {message: "Find **maps**"}};
  workspace.update([], {work_thread: {thread_id: "dispatcher"}, dispatchRequests: [receipt]});
  assert.equal(workspace.$("dispatcher-empty").hidden, true);
  const button = lists["dispatcher-attention"].children[0].children[0];
  assert.deepEqual(button.children.map(span => span.textContent),
    ["Routing failed", "Unknown folder · Find maps", "Open dispatcher"]);
  button.onclick();
  assert.equal(expanded, 1);
  assert.deepEqual(workspace.model.visible, []);
});

test("restoring on a phone starts with activity and keeps the saved desktop selection", () => {
  const {workspace, panes, storage} = workspaceLifecycle({width: 390});
  const key = "ribbon-field.dispatcher-workspace:dispatcher";
  storage.set(key, JSON.stringify({ids: ["a", "b"], visible: ["a", "b"], selected: "b"}));
  workspace.update([thread("a"), thread("b")]);
  workspace.show("dispatcher", "/work");
  assert.deepEqual(panes.layout.order, []);
  assert.deepEqual(JSON.parse(storage.get(key)).visible, ["a", "b"]);
  assert.equal(JSON.parse(storage.get(key)).selected, "b");
  assert.equal(workspace.model.items.length, 2);
});

test("the embedded phone pane uses its existing close action to return to the originating row", async () => {
  const {workspace, panes} = renderedWorkspace();
  const back = workspace.document.createElement("button");
  back.onclick = () => panes.workspaceClose("a");
  panes.container.querySelector = () => panes.layout.order.length ? back : null;
  workspace.model.ids.add("a");
  workspace.update([completed("a")]);
  await workspace.actions.get("open:a").onclick();
  assert.equal(back.attributes["aria-label"], "Back to activity");
  back.onclick();
  assert.deepEqual(panes.layout.order, []);
  assert.equal(workspace.document.activeElement, workspace.actions.get("open:a"));
});

test("restoring and replacing panes supplies the intended selection before the renderer activates a thread", async () => {
  const {workspace, panes, storage} = workspaceLifecycle({width: 920, height: 350});
  const selections = [];
  panes.render = () => assert.equal(panes.selected, null, "no recipient during attachment");
  panes.position = () => selections.push(panes.selected);
  panes.focus = id => { panes.selected = id; selections.push(id); };
  storage.set("ribbon-field.dispatcher-workspace:dispatcher", JSON.stringify({
    ids: ["a", "b", "c"], visible: ["a", "b"], selected: "b",
  }));
  workspace.update([thread("a"), thread("b"), thread("c")]);
  workspace.show("dispatcher", "/work");
  await workspace.open("c");
  assert.deepEqual(selections, ["b", "c"]);
});

test("Viewing and Focus use the current pane slot, including changes from the pane shell", async () => {
  const {workspace, panes, media, callbacks} = renderedWorkspace();
  media.matches = false;
  panes.container.getBoundingClientRect = () => ({width: 1080, height: 600});
  workspace.update([thread("a"), thread("b"), thread("c")]);
  await workspace.open("a"); await workspace.open("b");
  workspace.model.ids.add("c");
  panes.selected = "b";
  workspace.sync();
  const action = id => workspace.actions.get("open:" + id).children.at(-1).textContent;
  const numbers = () => ["a","b","c"].map(id => {
    const button = workspace.actions.get("open:" + id);
    const slots = button.children.at(-1).children;
    assert.ok(slots.length <= 1 && slots.every(slot => slot.className === "dispatch-ordinal"));
    assert.equal(button.attributes["aria-label"], action(id) + " · Work " + id);
    return slots[0]?.textContent;
  });
  assert.deepEqual(["a", "b", "c"].map(action), ["Focus 1", "Viewing 2", "Open"]);
  assert.deepEqual(numbers(), ["1","2",undefined]);
  panes.selected = "a"; callbacks["agent-coord-pane-state"]();
  assert.deepEqual(["a", "b", "c"].map(action), ["Viewing 1", "Focus 2", "Open"]);
  panes.layout.tabs.reverse(); callbacks["agent-coord-pane-state"]();
  assert.deepEqual(["a", "b", "c"].map(action), ["Viewing 2", "Focus 1", "Open"]);
  assert.deepEqual(numbers(), ["2","1",undefined]);
  media.matches = true; callbacks.resize();
  assert.deepEqual(["a", "b", "c"].map(action), ["Open", "Open", "Open"]);
  assert.deepEqual(numbers(), [undefined,undefined,undefined]);
});

// Use the shared shell's real render, position, focus and shortcut paths.
// Capture the first activation synchronously, before a later redraw can mask it.
function dispatcherPanes() {
  const {workspace: fixture, callbacks, media} = renderedWorkspace();
  media.matches = false;
  const {document, view} = fixture, create = document.createElement;
  const reads = [], seen = new Set();
  document.createElementNS = (namespace, tag) => {
    const node = document.createElement(tag);
    node.namespaceURI = namespace;
    return node;
  };
  document.createElement = tag => {
    const node = create(tag), classes = new Set();
    node.localName = tag;
    node.style = {};
    node.classList = {add: name => classes.add(name), contains: name => classes.has(name),
      toggle: (name, on) => on ? classes.add(name) : classes.delete(name)};
    node.getAttribute = key => node.attributes[key];
    node.hasAttribute = key => Object.hasOwn(node.attributes, key);
    node.removeAttribute = key => { delete node.attributes[key]; };
    node.append = (...children) => {
      for (const child of children) { child.parentElement = node; node.children.push(child); }
    };
    node.closest = selector => node.className === selector.slice(1) ? node : node.parentElement?.closest(selector);
    node.after = child => {
      child.parentElement = node.parentElement;
      const siblings = node.parentElement.children;
      siblings.splice(siblings.indexOf(node) + 1, 0, child);
    };
    node.remove = () => {
      const siblings = node.parentElement.children;
      siblings.splice(siblings.indexOf(node), 1);
    };
    node.querySelector = query => node.querySelectorAll(query)[0];
    node.querySelectorAll = query => node.children.flatMap(child => [
      ...(query === "[data-pane-thread]" ? (child.dataset.paneThread ? [child] : []) :
        (child.attributes.class || child.className) === query.slice(1) ? [child] : []),
      ...child.querySelectorAll(query),
    ]);
    return node;
  };
  const container = document.createElement("div");
  container.getBoundingClientRect = () => ({width: 1080, height: 450});
  const panes = new ThreadPanes({document, container, getDraft: () => ({text: ""}),
    onFocus: () => callbacks["agent-coord-pane-state"](),
    createPane({id, onFocus}) {
      const element = document.createElement("div"), input = document.createElement("textarea");
      element.append(input);
      return {element, input, api: {
        restoreDraft() {}, exportDraft: () => ({}),
        focus() { input.focus(); onFocus(); },
        setActive(active) {
          if (!active || seen.has(id)) return;
          seen.add(id);
          const visible = panes.slots.filter(slot => !slot.pane.hidden);
          const target = visible.find(slot => slot.body.children.includes(element));
          const tab = target?.pane.querySelectorAll("[data-pane-thread]").find(t => t.attributes["aria-selected"] === "true");
          reads.push({id, selected: panes.selected, visible: visible.map(s => s.id),
            mounted: !!target && !element.hidden, focused: target?.pane.classList.contains("pane-focused"),
            editor: document.activeElement === input, tab: tab?.dataset.paneThread, title: tab?.textContent});
        },
      }};
    }});
  const workspace = new Workspace({document, view, panes, onError: error => { throw error; }});
  workspace.show("dispatcher", "/work");
  const inventory = ["a", "b", "c"].map(id => thread(id));
  workspace.update(inventory, {work_thread: {thread_id: "dispatcher"},
    dispatchRequests: inventory.map((t, i) => ({id: i + 1, dispatcher_id: "dispatcher",
      target_id: t.thread_id, state: "accepted", created_at: i + 1}))});
  const cycle = key => {
    const event = {key, ctrlKey: true, altKey: true, preventDefault() { this.defaultPrevented = true; }};
    callbacks.shortcut(event);
    if (!document.querySelector("dialog[open]")) panes.keydown(event);
    return event.defaultPrevented;
  };
  return {workspace, panes, reads, cycle, document, inventory};
}

test("Dispatcher decorates native pane actions once, tracks maximize and restores plain controls on exit", () => {
  const {workspace, panes, reads, inventory} = dispatcherPanes();
  const original = panes.selected;
  const controls = maximized => {
    const header = panes.slots.find(slot => slot.id === original).pane.querySelector(".pane-header");
    const buttons = header.children.filter(child => child.localName === "button");
    assert.deepEqual(buttons.map(b => b.title), [maximized ? "Restore panes" : "Maximize pane (Ctrl+Alt+Enter)",
      "Close pane — keep thread and draft"]);
    for (const button of buttons) {
      assert.equal(button.title, button.getAttribute("aria-label"));
      const icons = button.querySelectorAll(".dispatch-pane-icon");
      assert.equal(icons.length, 1);
      assert.equal(icons[0].namespaceURI, "http://www.w3.org/2000/svg");
      assert.equal(icons[0].getAttribute("aria-hidden"), "true");
      assert.equal(icons[0].getAttribute("focusable"), "false");
    }
    return buttons;
  };
  const initial = controls(false);
  const shape = button => button.children[0].children[0].getAttribute("d");
  assert.notEqual(shape(initial[0]), shape(initial[1]));
  workspace.update(inventory);
  assert.equal(controls(false)[0], initial[0]);
  initial[0].onclick();
  const expanded = controls(true);
  assert.equal(panes.layout.maximized, 0);
  assert.notEqual(shape(expanded[0]), shape(initial[0]));
  assert.equal(shape(expanded[1]), shape(initial[1]));
  expanded[0].onclick();
  assert.equal(panes.layout.maximized, null);
  const restored = controls(false);
  assert.equal(shape(restored[0]), shape(initial[0]));
  assert.equal(reads.length, 1);
  restored[1].onclick();
  assert.ok(!panes.layout.order.includes(original));
  assert.equal(workspace.actions.get("open:" + original).children.at(-1).textContent, "Open");
  assert.ok(panes.container.querySelectorAll(".dispatch-pane-icon").length > 0);
  workspace.hide();
  assert.equal(panes.container.querySelectorAll(".dispatch-pane-icon").length, 0);
});

test("pane and row share attention, failure and unread states without overwriting live conversation metadata", () => {
  const {workspace, panes, reads, inventory, document} = dispatcherPanes();
  const id = panes.selected;
  const base = completed(id, {work_phase: "validation", can_handle_response: true});
  const native = document.createElement("span");
  native.className = "pane-status";
  panes.records.get(id).element.append(native);
  const update = values => workspace.update(inventory.map(t => t.thread_id === id ? {...base, ...values} : t));
  const header = () => panes.slots.find(slot => slot.id === id).pane;
  const tab = () => header().querySelector("[data-pane-thread]");
  const assertState = (label, mark) => {
    const row = workspace.actions.get("open:" + id);
    const labels = header().querySelectorAll(".dispatch-pane-status");
    assert.equal(labels.length, 1);
    assert.equal(labels[0].getAttribute("role"), "status");
    assert.equal(labels[0].textContent, label);
    assert.equal(labels[0].dataset.mark, mark);
    assert.equal(row.dataset.mark, mark);
    assert.equal(row.children[1].textContent.split(" · ")[0], label);
    assert.equal(tab().attributes["aria-label"], "Work " + id);
  };
  workspace.model.manual.add(id);
  update({response_state: "action"});
  assertState("Needs your review", "request");
  assert.equal(tab().attributes["aria-description"], "Phase · validation");
  native.textContent = "Validation";
  workspace.sync();
  assertState("Needs your review", "request");
  assert.equal(native.textContent, "Validation");
  const status = header().querySelector(".dispatch-pane-status");
  update({response_state: "action", work_phase: "implementation"});
  assert.equal(header().querySelector(".dispatch-pane-status"), status);
  assert.equal(status.title, "Phase · implementation");
  update({response_state: "failed", open_ask: {question: "Continue?"}});
  assertState("Needs your answer", "question");
  update({status:"needs input", response_state:"input"});
  assertState("Needs your answer", "question");
  update({response_state:"input", open_ask:{kind:"review", question:"Approve the schedule?"}});
  assertState("Needs your review", "request");
  update({response_state: "failed"});
  panes.maximize();
  assertState("Failed", "failed");
  panes.maximize();
  update({response_state: "working", status: "running", work_phase: "working"});
  assertState("Working", undefined);
  assert.equal(tab().hasAttribute("aria-description"), false);
  update({response_state: "update", unread_result: true});
  assertState("Findings", "reply");
  update({response_state: "update", unread_result: false});
  assertState("Findings", undefined);
  assert.equal(reads.length, 1);
  workspace.hide();
  assert.equal(panes.container.querySelectorAll(".dispatch-pane-status").length, 0);
  assert.equal(tab().hasAttribute("aria-description"), false);
  assert.equal(native.textContent, "Validation");
});

test("only blocking answers use the question marker, independent of punctuation or unread status", () => {
  const checkpoint = {summary:"Question?", next_actor:"user", next_action:"Choose a date."};
  const input = completed("a", {response_state:"input", checkpoint});
  const pending = describe(input);
  assert.equal(pending.mark, "question");
  assert.equal(pending.summary, checkpoint.next_action);
  assert.equal(pending.unread, true);
  assert.equal(describe({...input, response_state:"action"}).mark, "request");
  assert.equal(describe({...input, response_state:"failed"}).mark, "failed");
  assert.equal(describe({...input, needs_attention:false, unhandled_response:false, can_handle_response:false}).mark, "reply");
  assert.equal(describe(thread("a", {open_ask:{question:"Choose a date.", snoozed:true}})).mark, "");
  assert.equal(describe(thread("a", {open_ask:{question:"Choose a date."}})).mark, "question");
});

test("stalled health overrides the synthetic action but keeps an outstanding decision and its unread state", () => {
  const stalled = completed("a", {status: "stalled", response_state: "action", attention_reason: "blocked",
    needs_attention: true, turn_active: true, can_handle_response: false, turn_health: {state: "stalled"},
    checkpoint: {next_actor: "user", next_action: "Approve the old route.", summary: "Checking the timetable."}});
  const item = describe(stalled);
  assert.equal(item.kind, "needs");
  assert.equal(item.mark, "request");
  assert.equal(item.label, "Stalled");
  assert.equal(item.summary, "Checking the timetable.");
  assert.equal(item.unread, true);
  const ask = {kind: "review", question: "Publish the new **schedule**?"};
  const decision = describe({...stalled, browser_session: false, open_ask: ask});
  assert.equal(decision.label, "Needs your review · Stalled · Read only");
  assert.equal(decision.summary, "Publish the new schedule?");
  assert.equal(describe({...stalled, open_ask: {...ask, snoozed: true}}).label, "Stalled");
  assert.equal(describe({...stalled, status: "idle"}).label, "Needs your review");
});

test("health and access refresh in the row and live header without changing receipts, phase or Dismiss eligibility", () => {
  const {workspace, panes, inventory, reads} = dispatcherPanes();
  const id = panes.selected;
  workspace.model.manual.add(id);
  workspace.dismissThread = () => assert.fail("An update must never dismiss a response");
  const work = completed(id, {can_handle_response: false, unread_result: false, work_phase: "validation",
    status: "stalled", response_state: "action", attention_reason: "blocked", needs_attention: true});
  const refresh = (changes, label, mark, dismissible = false) => {
    Object.assign(work, changes);
    workspace.update(inventory.map(t => t.thread_id === id ? {...work} : t));
    const row = workspace.actions.get("open:" + id);
    const header = panes.slots.find(slot => slot.id === id).pane;
    const statuses = header.querySelectorAll(".dispatch-pane-status");
    assert.equal(statuses.length, 1);
    assert.equal(statuses[0].getAttribute("role"), "status");
    assert.equal(statuses[0].textContent, label);
    assert.equal(statuses[0].title, work.work_phase === "working" ? "" : "Phase · " + work.work_phase);
    assert.equal(statuses[0].dataset.qualified, work.browser_session === false ? "true" : undefined);
    assert.equal(statuses[0].dataset.mark, mark);
    assert.equal(row.dataset.mark, mark);
    const state = label + (work.unread_result ? " · Unread" : "");
    assert.equal(row.children[1].textContent, state);
    assert.ok(row.getAttribute("aria-description").startsWith(state + " · "));
    assert.equal(workspace.actions.has("dismiss:" + id), dismissible);
    assert.equal(panes.selected, id);
    assert.equal(reads.length, 1);
  };
  refresh({}, "Stalled", "request");
  refresh({status: "idle", response_state: "available", browser_session: false, attention_reason: "done",
    needs_attention: false, work_phase: "finished"}, "Completed · Read only", undefined);
  refresh({browser_session: true}, "Completed", undefined);
  refresh({browser_session: false, unread_result: true, can_handle_response: true, response_state: "update"},
    "Completed · Read only", "reply", true);
  refresh({response_state: "failed"}, "Failed · Read only", "failed", true);
  refresh({open_ask: {question: "Send the timetable?"}}, "Needs your answer · Read only", "question");
  refresh({status: "running", response_state: "working", open_ask: null,
    can_handle_response: false, unread_result: false, work_phase: "working"}, "Working · Read only", undefined);
  refresh({browser_session: true, work_phase: "implementation"}, "Working", undefined);
});

for (const method of ["row", "ArrowLeft", "ArrowRight"]) {
  test("maximized " + method + " mounts and focuses the destination before activation", async () => {
    const {workspace, panes, reads, cycle, document, inventory} = dispatcherPanes();
    assert.equal(reads.length, 1);
    assert.ok(reads[0].mounted && reads[0].focused);
    const [source, next, previous] = panes.layout.tabs, id = method === "ArrowLeft" ? previous : next;
    panes.records.get(source).input.value = "Preserve my draft";
    panes.maximize();
    document.querySelector = () => ({open: true});
    assert.ok(!cycle("ArrowRight"));
    await workspace.open(id);
    assert.equal(panes.selected, source);
    document.querySelector = () => null;
    if (method === "row") await workspace.actions.get("open:" + id).onclick();
    else assert.ok(cycle(method));
    assert.deepEqual(reads.slice(1), [{id, selected: id, visible: [id], mounted: true, focused: true,
      editor: true, tab: id, title: "Work " + id}]);
    await workspace.open(id);
    workspace.update([...inventory].reverse());
    assert.equal(panes.layout.maximized, panes.layout.tabs.indexOf(id));
    panes.keydown({key: "Escape", preventDefault() {}});
    assert.equal(panes.layout.maximized, null);
    assert.equal(panes.records.get(source).input.value, "Preserve my draft");
    assert.equal(document.activeElement, panes.records.get(id).input);
    assert.equal(reads.length, 2);
    for (const [index, tab] of panes.container.querySelectorAll("[data-pane-thread]").entries()) {
      assert.equal(tab.dataset.dispatchOrdinal, String(index + 1));
      assert.equal(tab.attributes["aria-label"], tab.textContent);
      const action = workspace.actions.get("open:" + tab.dataset.paneThread);
      assert.equal(action.children.at(-1).textContent, (tab.dataset.paneThread === id ? "Viewing " : "Focus ") + (index + 1));
    }
  });
}

test("a single replacement pane is mounted before activation and reuses slot one", async () => {
  const {workspace, panes, reads} = dispatcherPanes();
  const [first, next] = panes.layout.tabs;
  panes.container.getBoundingClientRect = () => ({width: 500, height: 400});
  panes.onResize();
  assert.deepEqual(panes.layout.tabs, [first]);
  assert.equal(workspace.actions.get("open:" + next).children.at(-1).textContent, "Open");
  await workspace.open(next);
  assert.deepEqual(reads.slice(1), [{id: next, selected: next, visible: [next], mounted: true, focused: true,
    editor: true, tab: next, title: "Work " + next}]);
  assert.equal(workspace.actions.get("open:" + next).children.at(-1).textContent, "Viewing 1");
  panes.close(0);
  assert.equal(workspace.actions.get("open:" + next).children.at(-1).textContent, "Open");
  assert.equal(reads.length, 2);
});

test("a stale press cannot dismiss a replacement version and removal restores visible focus", async () => {
  const {workspace} = renderedWorkspace(), calls = [];
  workspace.dismissThread = item => calls.push(item.checkpoint.id);
  const first = completed("a", {can_handle_response: true, checkpoint: {id: 12}});
  const second = completed("b");
  workspace.model.ids = new Set(["a", "b"]);
  workspace.update([first, second]);
  const old = workspace.actions.get("dismiss:a");
  old.focus();
  workspace.update([{...first, checkpoint: {id: 13}}, second]);
  await old.onclick();
  assert.deepEqual(calls, []);
  assert.equal(workspace.document.activeElement, workspace.actions.get("dismiss:a"));
  workspace.update([second]);
  assert.equal(workspace.document.activeElement, workspace.actions.get("open:b"));
  assert.equal(workspace.document.activeElement.scrolled.block, "nearest");
});

function focusedDismissal() {
  const {workspace, callbacks} = renderedWorkspace(), calls = [];
  const result = completed("a", {can_handle_response: true, checkpoint: {id: 12}});
  workspace.dismissThread = item => calls.push([item.thread_id, item.checkpoint.id]);
  workspace.model.ids.add("a");
  workspace.update([result]);
  const button = workspace.actions.get("dismiss:a");
  button.focus();
  const key = (type, key, repeat = false) => {
    const event = {key, repeat, preventDefault() { this.defaultPrevented = true; }};
    workspace.document.activeElement[type](event);
    return !event.defaultPrevented;
  };
  return {workspace, callbacks, result, button, calls, key};
}

test("Space release requires the same visible, stationary activity action and uninterrupted focus", () => {
  const {workspace, button, key} = focusedDismissal();
  assert.ok(key("onkeydown", " "));
  button.top = 32;
  assert.ok(!key("onkeyup", " "));
  assert.ok(key("onkeydown", " "));
  workspace.actions.get("open:a").focus();
  button.focus();
  assert.ok(!key("onkeyup", " "));
  assert.ok(key("onkeydown", " "));
  workspace.document.elementFromPoint = () => null;
  assert.ok(!key("onkeyup", " "));
});

for (const activation of ["Enter", " "]) {
  test("a hidden action stays out of view through refresh and needs a fresh " +
       (activation === " " ? "Space" : activation) + " press", async () => {
    const {workspace, result, key, calls} = focusedDismissal();
    const list = workspace.$("dispatcher-workspace");
    assert.ok(key("onkeydown", " "));
    list.scrollTop = 500;
    workspace.document.elementFromPoint = () => null;
    workspace.update([{...result, checkpoint: {id: 13}}]);
    const next = workspace.actions.get("dismiss:a");
    assert.equal(workspace.document.activeElement, next);
    assert.equal(list.scrollTop, 500);
    assert.equal(next.scrolled, undefined);
    assert.ok(!key("onkeyup", " "), "release cannot transfer to a replacement");
    assert.ok(!key("onkeydown", activation));
    assert.equal(next.scrolled.block, "center");
    workspace.document.elementFromPoint = () => next;
    assert.ok(!key("onkeydown", activation, true));
    if (activation === " ") assert.ok(!key("onkeyup", activation));
    assert.deepEqual(calls, []);
    assert.ok(key("onkeydown", activation));
    assert.ok(!key("onkeydown", activation, true));
    if (activation === " ") assert.ok(key("onkeyup", activation));
    await next.onclick();
    assert.deepEqual(calls, [["a", 13]]);
  });
}

test("activity pointer clicks reject movement, occlusion and replacement without intercepting text entry", () => {
  const {workspace, button, callbacks} = focusedDismissal();
  const press = target => callbacks.pointerdown({target: {closest: () => target}});
  const click = target => {
    const event = {target, detail: 1, clientX: 40, clientY: 52,
      preventDefault() { this.defaultPrevented = true; }, stopImmediatePropagation() { this.stopped = true; }};
    callbacks.click(event);
    assert.equal(event.defaultPrevented, event.stopped);
    return !event.defaultPrevented;
  };
  press(button);
  button.top = 42;
  assert.ok(!click(button));
  press(button);
  assert.ok(!click(workspace.actions.get("open:a")));
  press(button);
  assert.ok(click(button));
  press(button);
  workspace.document.elementFromPoint = () => null;
  assert.ok(!click(button));
  press(null);
  assert.ok(click(workspace.$("message")));
});

test("after a read moves the last unread result beyond the page, Back still finds its row", async () => {
  const {workspace} = renderedWorkspace();
  const items = Array.from({length: 15}, (_, i) => completed(String(i), {unread_result: i === 14}));
  workspace.model.ids = new Set(items.map(item => item.thread_id));
  workspace.update(items);
  assert.ok(workspace.actions.has("more"));
  await workspace.actions.get("open:14").onclick();
  workspace.update(items.map(item => ({...item, unread_result: false})));
  workspace.remove("14");
  assert.equal(workspace.document.activeElement.dataset.dispatchThread, "14");
  assert.equal(workspace.actions.has("more"), false);
});

function desktopHistory() {
  const {workspace, panes, media, callbacks} = renderedWorkspace();
  media.matches = false;
  const list = workspace.$("dispatcher-workspace"), editor = workspace.document.createElement("textarea");
  list.scrollTop = 327;
  panes.focus = id => {
    panes.selected = id;
    panes.records.get(id).input = editor;
    editor.focus();
    callbacks["agent-coord-pane-state"]();
  };
  const items = Array.from({length: 15}, (_, index) => completed(String(index), {
    unread_result: index === 12, checkpoint: {id: 100 + index},
  }));
  workspace.model.ids = new Set(items.map(item => item.thread_id));
  workspace.update(items);
  const row = id => workspace.actions.get("open:" + id);
  return {workspace, list, editor, items, row};
}

test("unread results precede eight history entries and pagination retains the full response and accessible state", () => {
  const {workspace, items, row} = desktopHistory();
  const text = "The catalogue has been reconciled. ".repeat(12).trim();
  items[12].checkpoint.summary = text;
  workspace.update(items);
  const order = () => [...workspace.actions.values()].map(button => button.dataset.dispatchThread).filter(Boolean);
  assert.deepEqual(order(), ["12", "0", "1", "2", "3", "4", "5", "6", "7"]);
  assert.equal(row("12").children[2].textContent, text);
  assert.equal(row("12").attributes["aria-description"], "Findings · Unread · " + text);
  assert.equal(row("0").children[1].textContent, "Findings");
  workspace.actions.get("more").onclick();
  assert.equal(order().length, items.length);
  assert.equal(order().at(-1), "14");
  assert.equal(row("12").children[2].textContent, text);
  assert.equal(workspace.actions.has("more"), false);
});

test("opening the last result reveals its replacement in the narrow list without taking editor focus", async () => {
  const {workspace, list, editor, items, row} = desktopHistory();
  workspace.actions.get("more").onclick();
  const last = row("14");
  last.focus();
  workspace.document.elementFromPoint = () => null; // The focused row moved below the new scrollport.
  await last.onclick();
  assert.notEqual(row("14"), last);
  assert.equal(row("14").dataset.selected, "true");
  assert.equal(row("14").scrolled?.block, "nearest");
  assert.equal(workspace.document.activeElement, editor);
  list.scrollTop = 0;
  workspace.update([{...items[0], title: "New title"}, ...items.slice(1)]);
  assert.equal(row("14").scrolled, undefined);
  assert.equal(list.scrollTop, 0);
});

test("an unread result follows its own read once unless the reader scrolls, changes focus or gets a new version", async () => {
  for (const change of ["read", "scroll", "focus", "version"]) {
    const {workspace, list, editor, items, row} = desktopHistory();
    await row("12").onclick();
    assert.equal(row("12").scrolled?.block, "nearest");
    if (change === "scroll") list.scrollTop = 0;
    if (change === "focus") workspace.$("message").focus();
    const read = {...items[12], unread_result: false};
    if (change === "version") read.checkpoint = {id: 200};
    items[12] = read;
    workspace.update(items);
    assert.equal(row("12").scrolled?.block, change === "read" ? "nearest" : undefined, change);
    assert.equal(workspace.document.activeElement, change === "focus" ? workspace.$("message") : editor);
    workspace.update([{...items[0], title: "New title"}, ...items.slice(1)]);
    assert.equal(row("12").scrolled, undefined, change);
  }
});

test("dispatcher result Dismiss handles the displayed response without opening or removing its conversation", async () => {
  const {workspace, lists, panes} = renderedWorkspace();
  const item = completed("a", {can_handle_response: true, checkpoint: {id: 12}, turn_completion: {id: 8}});
  workspace.model.ids.add("a");
  let resolve, calls = 0;
  workspace.dismissThread = async displayed => {
    calls++; assert.equal(displayed, item);
    await new Promise(done => { resolve = done; });
    workspace.update([{...item, can_handle_response: false, unhandled_response: false}]);
  };
  workspace.update([item]);
  const card = () => lists["dispatcher-results"].children[0];
  const dismiss = () => card().children.find(child => child.dataset.dispatchAction === "dismiss");
  assert.equal(dismiss().textContent, "Dismiss");
  assert.equal(dismiss().title, "Mark this response handled and keep the conversation");
  assert.equal(dismiss().attributes["aria-label"], "Dismiss · Work a");
  assert.equal(card().tag, "div", "The two buttons are siblings, never nested");
  assert.deepEqual(card().children.map(child => child.tag), ["button","button"]);
  assert.deepEqual(card().children[0].children.map(child => child.className),
    ["dispatch-item-title","dispatch-item-state","dispatch-item-summary","dispatch-item-action"]);
  assert.equal(card().children[1], dismiss());
  const saving = dismiss().onclick();
  assert.equal(dismiss().disabled, true);
  await dismiss().onclick();
  assert.equal(calls, 1);
  resolve(); await saving;
  assert.equal(dismiss(), undefined);
  assert.equal(card().children[0].tag, "button", "Dismissed results remain available");
  assert.deepEqual(workspace.model.visible, []);
  assert.deepEqual(panes.layout.order, []);
  assert.equal(workspace.threads[0].attention, "now");
});

test("dispatcher dismissal survives failure and cannot acknowledge required input or a newer response", async () => {
  const {workspace, lists} = renderedWorkspace();
  const item = completed("a", {can_handle_response: true, turn_completion: {id: 8}});
  workspace.model.ids.add("a"); workspace.model.ids.add("blocked");
  const blocked = thread("blocked", {response_state: "input", can_handle_response: false});
  const errors = []; workspace.onError = error => errors.push(error.message);
  workspace.dismissThread = async () => { throw new Error("Offline"); };
  workspace.update([item, blocked]);
  const dismiss = () => lists["dispatcher-results"].children[0].children.find(child => child.dataset.dispatchAction === "dismiss");
  assert.equal(lists["dispatcher-attention"].children[0].children.length, 1);
  await workspace.dismiss(blocked);
  assert.deepEqual(errors, []);
  await dismiss().onclick();
  assert.deepEqual(errors, ["Offline"]);
  assert.equal(dismiss().disabled, false, "A failed request can be retried");
  workspace.dismissThread = async displayed => {
    assert.equal(displayed.turn_completion.id, 8);
    workspace.update([{...item, turn_completion: {id: 9}}, blocked]);
  };
  await dismiss().onclick();
  assert.equal(dismiss().disabled, false, "The new notification still offers Dismiss");
  assert.equal(workspace.threads[0].turn_completion.id, 9);
});

test("dismissed blockers leave dispatcher attention while retaining their explanation", async () => {
  for (const response_state of ["action", "input"]) {
    const {workspace, lists} = renderedWorkspace();
    const item = completed("blocked", {response_state, attention_reason: "blocked",
      needs_attention: true, unhandled_response: true, can_handle_response: true,
      response_classification: {status: "classified", choice: "blocked"},
      checkpoint: {id: 12, next_actor: "user", next_action: "Sign in to deploy.", summary: "Deployment is paused."}});
    workspace.model.ids.add(item.thread_id);
    workspace.dismissThread = async displayed => {
      assert.equal(displayed, item);
      workspace.update([{...item, needs_attention: false, unhandled_response: false, can_handle_response: false}]);
    };
    workspace.update([item]);
    const card = lists["dispatcher-attention"].children[0];
    await card.children.find(child => child.dataset.dispatchAction === "dismiss").onclick();
    assert.equal(lists["dispatcher-attention"].children.length, 0);
    assert.equal(lists["dispatcher-results"].children.length, 1);
    const saved = describe(workspace.threads[0]);
    assert.equal(saved.kind, "results");
    assert.equal(saved.label, "Blocked");
    assert.equal(saved.summary, "Sign in to deploy.");
    assert.equal(saved.thread.attention, "now");
    workspace.update([{...item, checkpoint: {...item.checkpoint, id: 13}}]);
    assert.equal(lists["dispatcher-attention"].children.length, 1);
  }
});

test("resizing to mobile retains the selected conversation even when geometry capacity is unchanged", async () => {
  const {workspace, panes, media, callbacks} = workspaceLifecycle({width: 800, height: 700});
  media.matches = false;
  workspace.show("dispatcher", "/work");
  workspace.update([thread("a"), thread("b")]);
  await workspace.open("a"); await workspace.open("b");
  panes.selected = "b";
  media.matches = true; callbacks.resize();
  assert.deepEqual(workspace.model.visible, ["b"]);
  assert.deepEqual(panes.layout.order, ["b"]);
  media.matches = false; callbacks.resize();
  assert.equal(workspace.capacity, 4);
  await workspace.open("a");
  assert.deepEqual(workspace.model.visible, ["b", "a"]);
});

test("workspace inventory updates are safe before opt-in with absent or unrelated detail", () => {
  const {workspace} = workspaceLifecycle();
  const inventory = [thread("a")];
  for (const detail of [undefined, null, {}, {work_thread: {}}, {work_thread: {thread_id: "unrelated"}}]) {
    assert.doesNotThrow(() => workspace.update(inventory, detail));
    assert.equal(workspace.threads, inventory);
    assert.deepEqual(workspace.entries, []);
    assert.equal(workspace.active, false);
    assert.equal(workspace.model, undefined, "Overview loading must not initialize dispatcher view state");
  }
  workspace.update(null, null);
  assert.equal(workspace.threads, inventory, "A detail-only refresh preserves the inventory");
});

test("resize, focus, hide, and sync are harmless before the workspace is opened", () => {
  const {workspace, callbacks, panes} = workspaceLifecycle();
  assert.doesNotThrow(() => {
    callbacks.resize(); callbacks.focusin(); panes.onResize(); workspace.sync(); workspace.hide();
  });
  assert.equal(workspace.active, false);
  assert.equal(workspace.model, undefined);
});

test("workspace consumes only its selected dispatcher's detail and preserves receipts during inventory refresh", () => {
  const {workspace} = workspaceLifecycle();
  let syncs = 0;
  workspace.sync = () => { syncs++; };
  workspace.show("dispatcher", "/work");
  const receipt = {id: 7, dispatcher_id: "dispatcher", target_id: "a", target_title: "Work a",
    state: "queued", created_at: 100, body: {message: "Do the work"}};
  const inventory = [thread("a")];
  workspace.update(inventory, {work_thread: {thread_id: "dispatcher"}, dispatchRequests: [receipt]});
  assert.equal(workspace.entries.length, 1);
  assert.equal(workspace.entries[0].target, "a");
  assert.equal(workspace.entries[0].state, "queued");
  const accepted = workspace.entries;
  workspace.update(null, null);
  workspace.update(undefined, {work_thread: {thread_id: "worker"}, dispatchRequests: []});
  assert.equal(workspace.entries, accepted);
  assert.equal(workspace.threads, inventory);
  assert.equal(syncs, 4, "Opening and each refresh request synchronize the view");
  workspace.update(undefined, {work_thread: {thread_id: "dispatcher"}, dispatchRequests: []});
  assert.deepEqual(workspace.entries, [], "An authoritative empty dispatcher detail can clear old receipts");
});

test("switching dispatcher identity ignores a late detail response from the previous workspace", () => {
  const {workspace} = workspaceLifecycle();
  workspace.sync = () => {};
  workspace.show("first", "/work");
  workspace.model.open("a");
  const original = workspace.model;
  workspace.hide(); workspace.show("second", "/other");
  workspace.update([], {work_thread: {thread_id: "first"}, dispatchRequests: [
    {id: 1, dispatcher_id: "first", target_id: "a", state: "accepted", created_at: 100}]});
  assert.deepEqual(workspace.entries, []);
  assert.deepEqual(workspace.model.visible, []);
  workspace.hide(); workspace.show("first", "/work");
  assert.equal(workspace.model, original);
  assert.deepEqual(workspace.model.visible, ["a"]);
});

test("restoring several tiles measures the visible container before applying capacity", () => {
  const {workspace, panes, storage, measurements} = workspaceLifecycle({width: 1080, height: 350});
  const ids = ["a", "b", "c"];
  storage.set("ribbon-field.dispatcher-workspace:dispatcher", JSON.stringify({ids, visible: ids}));
  workspace.update(ids.map(id => thread(id)));
  assert.equal(panes.container.hidden, true);
  workspace.show("dispatcher", "/work");
  assert.equal(panes.container.hidden, false);
  assert.ok(measurements.length > 0);
  assert.equal(measurements.includes(true), false, "Hidden zero-size geometry must not shrink restored work");
  assert.equal(workspace.capacity, 3);
  assert.deepEqual(workspace.model.visible, ids);
  assert.deepEqual(panes.layout.order, ids);
});

test("restored queued work survives an older result until dispatcher receipts arrive", () => {
  const {workspace, storage} = workspaceLifecycle();
  storage.set("ribbon-field.dispatcher-workspace:dispatcher", JSON.stringify({
    ids: ["a"], visible: ["a"], seen: ["request:1:a", "request:2:a"], pending: [],
  }));
  const oldResult = completed("a");
  workspace.update([oldResult]);
  workspace.show("dispatcher", "/work");
  assert.equal(workspace.receiptsReady, false);
  assert.deepEqual(workspace.model.visible, ["a"], "The old result cannot retire a retained tile before receipt load");
  workspace.update([oldResult], {work_thread: {thread_id: "unrelated"}, dispatchRequests: []});
  assert.equal(workspace.receiptsReady, false);
  assert.deepEqual(workspace.model.visible, ["a"]);
  const receipt = {id: 2, dispatcher_id: "dispatcher", target_id: "a", state: "queued", created_at: 3000};
  workspace.update([oldResult], {work_thread: {thread_id: "dispatcher"}, dispatchRequests: [receipt]});
  assert.equal(workspace.receiptsReady, true);
  assert.deepEqual(workspace.model.visible, ["a"]);
  assert.equal(workspace.model.items[0].label, "Queued");
  workspace.update([oldResult], {work_thread: {thread_id: "dispatcher"}, dispatchRequests: [{...receipt, state: "accepted"}]});
  assert.deepEqual(workspace.model.visible, ["a"]);
  assert.equal(workspace.model.items[0].label, "Starting");
  workspace.update([completed("a", {turn_completion: {id: 21, status: "completed", completed_at: 4000}})]);
  assert.deepEqual(workspace.model.visible, [], "Only the new completed assignment settles into Results");
  assert.equal(workspace.model.items[0].kind, "results");
});

test("an authoritative empty receipt list releases restoration protection", () => {
  const {workspace, storage} = workspaceLifecycle();
  storage.set("ribbon-field.dispatcher-workspace:dispatcher", JSON.stringify({ids: ["a"], visible: ["a"]}));
  workspace.update([completed("a")]);
  workspace.show("dispatcher", "/work");
  assert.deepEqual(workspace.model.visible, ["a"]);
  workspace.update(null, {work_thread: {thread_id: "dispatcher"}, dispatchRequests: []});
  assert.equal(workspace.receiptsReady, true);
  assert.deepEqual(workspace.model.visible, []);
  assert.equal(workspace.model.items[0].kind, "results");
});

test("a delayed open cannot resurrect a click after leaving and reentering the same dispatcher", async () => {
  const {workspace, focused} = workspaceLifecycle();
  let resolveThread;
  workspace.fetchThread = () => new Promise(resolve => { resolveThread = resolve; });
  workspace.show("dispatcher", "/work");
  const pending = workspace.open("late");
  workspace.hide(); workspace.show("dispatcher", "/work");
  resolveThread(thread("late"));
  await pending;
  assert.deepEqual(workspace.model.visible, []);
  assert.equal(workspace.model.ids.has("late"), false);
  assert.equal(workspace.threads.some(item => item.thread_id === "late"), false);
  assert.deepEqual(focused, []);
});

test("a dispatcher starts empty without importing arbitrary project conversations", () => {
  const model = new Model();
  model.update([thread("existing"), completed("old-result")], [], {capacity: 4});
  assert.deepEqual(model.items, []);
  assert.deepEqual(model.visible, []);
  model.update([thread("existing"), thread("routed")], [handoff(1, "routed")], {capacity: 4});
  assert.deepEqual(model.items.map(item => item.thread.thread_id), ["routed"]);
  assert.deepEqual(model.visible, ["routed"]);
});

test("a routing receipt can arrive before its conversation inventory", () => {
  const model = new Model(), receipt = handoff(1, "new-agent");
  model.update([], [receipt], {capacity: 2});
  assert.deepEqual(model.visible, []);
  model.update([thread("new-agent")], [receipt], {capacity: 2});
  assert.deepEqual(model.visible, ["new-agent"]);
  model.update([thread("new-agent")], [receipt], {capacity: 2});
  assert.deepEqual(model.visible, ["new-agent"], "Polling does not duplicate the pane");
});

test("reusing a destination preserves one tile and its position", () => {
  const model = new Model(), threads = [thread("a"), thread("b")];
  model.update(threads, [handoff(1, "a"), handoff(2, "b")], {capacity: 2});
  model.update(threads, [handoff(1, "a"), handoff(2, "b"), handoff(3, "a")], {capacity: 2});
  assert.deepEqual(model.visible, ["a", "b"]);
  assert.equal(model.items.length, 2);
});

test("removing a tile survives polling while a new assignment can reopen it", () => {
  const model = new Model(), threads = [thread("a")], first = handoff(1, "a");
  model.update(threads, [first]);
  model.remove("a");
  model.update(threads, [first]);
  assert.deepEqual(model.visible, []);
  assert.equal(model.items[0].thread.thread_id, "a", "The conversation remains accessible in the rail");
  model.update(threads, [first, handoff(2, "a")]);
  assert.deepEqual(model.visible, ["a"]);
  assert.equal(threads[0].attention, "now");
});

test("background completion moves to Results without closing its session", () => {
  const model = new Model(), receipt = handoff(1, "a");
  model.update([thread("a")], [receipt]);
  const result = completed("a");
  model.update([result], [receipt]);
  assert.deepEqual(model.visible, []);
  assert.equal(model.items[0].kind, "results");
  assert.equal(model.items[0].label, "Findings");
  assert.equal(model.items[0].summary, result.checkpoint.summary);
  assert.equal(model.items[0].unread, true);
  assert.equal(result.attention, "now");
});

test("reading or editing freezes the whole layout as other work finishes or arrives", () => {
  const model = new Model(), initial = [handoff(1, "reading"), handoff(2, "background")];
  model.update([thread("reading"), thread("background")], initial, {capacity: 2});
  const next = [...initial, handoff(3, "new")];
  const inventory = [completed("reading"), completed("background"), thread("new")];
  model.update(inventory, next, {capacity: 1, protectedIds: ["reading"]});
  assert.deepEqual(model.visible, ["reading", "background"], "No shrinking, removal, or replacement while protected");
  assert.equal(model.items.find(item => item.thread.thread_id === "new").kind, "running");
  model.update(inventory, next, {capacity: 2});
  assert.deepEqual(model.visible, ["new"], "Deferred layout changes apply once reading or editing ends");
});

test("opening a result keeps it readable across future inventory updates", () => {
  const model = new Model(), receipt = handoff(1, "a"), result = completed("a");
  model.update([result], [receipt]);
  model.open("a");
  model.update([result], [receipt]);
  assert.deepEqual(model.visible, ["a"]);
  assert.equal(model.items[0].kind, "results");
  model.remove("a");
  model.update([result], [receipt]);
  assert.deepEqual(model.visible, []);
});

test("tile capacity stays bounded while overflow remains available", () => {
  const model = new Model(), threads = Array.from({length: 10}, (_, i) => thread(String(i)));
  const receipts = threads.map((item, i) => handoff(i + 1, item.thread_id));
  model.update(threads, receipts, {capacity: 3});
  assert.deepEqual(model.visible, ["0", "1", "2"]);
  assert.equal(model.items.length, 10);
  model.open("9", 3);
  model.update(threads, receipts, {capacity: 3});
  assert.deepEqual(model.visible, ["1", "2", "9"]);
  assert.equal(model.items.length, 10, "Explicit focus does not discard displaced work");
});

test("input, required review, failure, interruption, and uncertain responses stay visible", () => {
  for (const state of ["input", "action", "failed", "interrupted", "reply"]) {
    const result = completed(state, {response_state: state,
      response_classification: {status: "uncertain", choice: "done"}});
    assert.equal(describe(result).kind, "needs", state + " must not settle as a successful result");
    assert.notEqual(describe(result).label, "Completed");
  }
  const request = completed("approval", {response_state: "input", status: "running",
    checkpoint: {next_actor: "user", next_action: "Approve the deployment.", summary: "The patch is ready."}});
  assert.equal(describe(request).kind, "needs", "A real approval takes priority over runtime activity");
  assert.equal(describe(request).summary, "Approve the deployment.");
});

test("uncertain and failed delivery receipts remain actionable without creating a success tile", () => {
  const model = new Model(), receipts = ["uncertain", "failed", "paused"].map((state, i) => handoff(i, "a", {state}));
  model.update([completed("a")], receipts);
  assert.deepEqual(model.visible, []);
  assert.deepEqual(model.items, []);
  assert.deepEqual(model.receipts.map(receipt => receipt.state), ["uncertain", "failed", "paused"]);
});

test("pending routing is visible before a destination exists", () => {
  const model = new Model(), receipts = ["pending", "routing", "creating"].map((state, i) => handoff(i, null, {state}));
  model.update([], receipts);
  assert.deepEqual(model.visible, []);
  assert.equal(model.receipts.length, 3);
});

test("read state updates without mutating thread placement or implying a handled commitment", () => {
  const model = new Model(), receipt = handoff(1, "a");
  const original = completed("a", {attention: "later", handled_completion_id: 0, seen_completion_id: 0});
  const before = JSON.stringify(original);
  model.update([original], [receipt]);
  model.open("a");
  assert.equal(JSON.stringify(original), before);
  const read = {...original, unread_result: false, seen_completion_id: 20};
  model.update([read], [receipt]);
  assert.equal(model.items[0].unread, false);
  assert.equal(read.attention, "later");
  assert.equal(read.handled_completion_id, 0);
  model.remove("a");
  assert.equal(read.attention, "later");
});

test("saved workspace visibility restores without reviving dismissed tiles", () => {
  const original = new Model(), receipts = [handoff(1, "a"), handoff(2, "b")];
  const inventory = [completed("a"), thread("b")];
  original.update(inventory, receipts, {capacity: 2});
  original.open("a", 2); original.remove("b");
  const restored = new Model(JSON.parse(JSON.stringify(original.snapshot())));
  restored.update(inventory, receipts, {capacity: 2});
  assert.deepEqual(restored.visible, ["a"]);
  assert.equal(restored.manual.has("a"), true);
  assert.equal(restored.dismissed.has("b"), true);
  assert.equal(restored.items.length, 2);
});

test("restoring after a receipt precedes inventory still opens the eventual destination", () => {
  const original = new Model(), receipt = handoff(1, "arriving");
  original.update([], [receipt]);
  const restored = new Model(JSON.parse(JSON.stringify(original.snapshot())));
  restored.update([thread("arriving")], [receipt]);
  assert.deepEqual(restored.visible, ["arriving"]);
});

test("a new queued or accepted request cannot be mistaken for the previous completed result", () => {
  const old = completed("a", {turn_completion: {id: 1, status: "completed", completed_at: 50}});
  assert.equal(describe(old, handoff(1, "a", {state: "queued"})).label, "Queued");
  assert.equal(describe(old, handoff(1, "a", {state: "sending"})).label, "Starting");
  assert.equal(describe(old, handoff(1, "a")).kind, "running");
  const finished = completed("a", {turn_completion: {id: 2, status: "completed", completed_at: 150}});
  assert.equal(describe(finished, handoff(1, "a")).kind, "results");
});

test("stale checkpoints do not repeat an obsolete requested action", () => {
  const item = describe(completed("a", {response_state: "reply", checkpoint_stale: true,
    checkpoint: {next_actor: "user", next_action: "Answer the old question.", summary: "Obsolete result."}}));
  assert.equal(item.kind, "needs");
  assert.equal(item.summary.includes("old question"), false);
  assert.equal(item.summary.includes("Obsolete result"), false);
});

test("an archived session stops occupying a tile without changing its saved placement", () => {
  const model = new Model(), receipt = handoff(1, "a"), archived = thread("a", {attention: "archived"});
  model.update([thread("a")], [receipt]);
  model.update([archived], [receipt]);
  assert.deepEqual(model.visible, []);
  assert.deepEqual(model.items, []);
  assert.equal(archived.attention, "archived");
});


test("Escape dismisses mobile options with focus return but does not intercept desktop input", () => {
  const {workspace, callbacks} = workspaceLifecycle();
  workspace.show("dispatcher", "/work");
  workspace.options(true);
  const composer = workspace.$("composer"), trigger = workspace.$("dispatcher-options-toggle");
  composer.focus();
  let prevented = 0;
  const escape = {key: "Escape", preventDefault() { prevented++; }};
  trigger.offsetHeight = 0; // Disclosure hidden after resizing to desktop.
  callbacks.keydown(escape);
  assert.equal(workspace.optionsOpen, true);
  assert.equal(workspace.document.activeElement, composer);
  assert.equal(prevented, 0);
  trigger.offsetHeight = 44;
  callbacks.keydown(escape);
  assert.equal(workspace.optionsOpen, false);
  assert.equal(workspace.document.activeElement, trigger);
  assert.equal(prevented, 1);
});
