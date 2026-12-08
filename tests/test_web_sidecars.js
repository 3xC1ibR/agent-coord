"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {SidecarsUI} = require("../plugins/agent-coord/scripts/agent_coord/web/sidecars.js");

class Element {
  constructor(tag) { this.tagName = tag; this.children = []; this.attributes = {}; this.dataset = {}; this.value = ""; this.hidden = false; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  setAttribute(key, value) { this.attributes[key] = value; }
  showModal() { this.open = true; }
  find(className) {
    for (const child of this.children) {
      if (String(child.className || "").split(" ").includes(className)) return child;
      const found = child.find?.(className); if (found) return found;
    }
    return null;
  }
  close() { this.open = false; }
  focus() {}
  querySelectorAll(selector) {
    const tags = selector.split(",").map(value => value.trim());
    return this.children.flatMap(child => [...(tags.includes(child.tagName) ? [child] : []), ...child.querySelectorAll(selector)]);
  }
}
function setup(api, threads = []) {
  const opened = [], errors = [];
  const document = {body: new Element("body"), createElement: tag => new Element(tag)};
  const ui = new SidecarsUI({document, api, getThreads: () => threads, openThread: id => opened.push(id), onError: error => errors.push(error)});
  clearInterval(ui.timer);
  return {ui, opened, errors, container: new Element("button")};
}
const watch = {id: "watch-1", target_id: "target", sidecar_id: "sidecar", sidecar_title: "Completion watcher", target_title: "Checkout", state: "active", status: "watching", finding: "<script>unsafe()</script>"};
const target = {thread_id: "target", title: "Checkout", browser_session: true, client: "codex", cwd: "/project"};

test("new conversation drafts never load, poll, or attach sidecars", async () => {
  const calls = [];
  const {ui, container, errors} = setup(async path => { calls.push(path); throw new Error("Work thread not found."); });
  const draft = {...target, thread_id: "new-session"};
  ui.showThread(draft, container);
  await ui.refresh(); // Same refresh used by the five-second poll.
  await ui.open(draft);
  assert.equal(ui.thread, null);
  assert.equal(container.hidden, true);
  assert.equal(ui.dialog.open, undefined);
  assert.deepEqual(calls, []);
  assert.deepEqual(errors, []);
});

test("switching to a draft cancels sidecar rendering and polling until a real thread opens", async () => {
  let resolve;
  const calls = [];
  const {ui, container, errors} = setup(path => {
    calls.push(path);
    return new Promise(yes => { resolve = yes; });
  });
  ui.showThread(target, container);
  ui.showThread({...target, thread_id: "new-session"}, container);
  resolve({watches: [watch], requests: []});
  await Promise.resolve();
  await ui.refresh();
  assert.equal(container.hidden, true);
  assert.equal(container.onclick, null);
  assert.deepEqual(calls, ["threads/target/sidecars"]);
  ui.showThread({...target, thread_id: "created"}, container);
  resolve({watches: [], requests: []});
  await Promise.resolve();
  assert.equal(ui.thread, "created");
  assert.deepEqual(calls, ["threads/target/sidecars", "threads/created/sidecars"]);
  assert.deepEqual(errors, []);
});

test("sidecars appear as a header indicator whose dialog renders text safely and controls the captured target", async () => {
  const calls = [];
  const {ui, opened, container} = setup(async (path, body) => { calls.push({path, body}); return {watches: [watch], requests: []}; });
  ui.container = container; ui.thread = "target"; ui.threadRecord = target;
  ui.render({watches: [watch], requests: []});
  // The indicator takes no timeline space: it is one header icon with a status and label.
  assert.equal(container.hidden, false);
  assert.equal(container.children.length, 0);
  assert.equal(container.dataset.status, "watching");
  assert.equal(container.attributes["aria-label"], "Attached sidecars (Watching)");
  assert.equal(ui.list.open, undefined);
  container.onclick();
  assert.equal(ui.list.open, true);
  const row = ui.list.find("sidecar-row"), controls = ui.list.find("sidecar-controls");
  const finding = ui.list.find("sidecar-finding");
  assert.equal(finding.textContent, watch.finding);
  assert.equal(finding.innerHTML, undefined);
  assert.equal(row.children[0].children[1], controls);
  assert.deepEqual(controls.children.map(button => button.textContent), ["Open", "Pause", "Detach"]);
  await controls.children[1].onclick();
  assert.deepEqual(calls[0], {path: "threads/target/sidecars", body: {action: "pause", id: "watch-1"}});
  await controls.children[0].onclick(); assert.deepEqual(opened, ["sidecar"]);
  assert.equal(ui.list.open, false);
  ui.thread = "sidecar"; ui.render({watches: [watch], requests: []});
  assert.equal(container.attributes["aria-label"], "Sidecar of Checkout (Watching)");
  ui.showList();
  assert.deepEqual(ui.list.find("sidecar-controls").children.map(button => button.textContent), ["Open target"]);
});

test("attention, waiting and failed requests mark the indicator; finished watches hide it", () => {
  const {ui, container} = setup(async () => {});
  ui.container = container; ui.thread = "target"; ui.threadRecord = target;
  ui.render({watches: [watch, {...watch, id: "watch-2", status: "needs_attention", finding: "Tests were never run."}], requests: []});
  assert.equal(container.dataset.status, "needs_attention");
  assert.equal(container.attributes["aria-label"], "Attached sidecars (Needs attention)");
  ui.render({watches: [{...watch, waiting_reason: "Waiting for the target to finish."}], requests: []});
  assert.equal(container.dataset.status, "needs_attention");
  ui.render({watches: [], requests: [{request_id: "r1", status: "failed", error: "Attachment failed."}]});
  assert.equal(container.dataset.status, "needs_attention");
  ui.render({watches: [], requests: [{request_id: "r1", status: "queued"}]});
  assert.equal(container.dataset.status, "attaching");
  assert.equal(container.hidden, false);
  ui.render({watches: [{...watch, state: "paused", status: "paused"}], requests: []});
  assert.equal(container.dataset.status, "paused");
  ui.render({watches: [{...watch, state: "complete", status: "complete"}, {...watch, id: "watch-2", state: "detached", status: "detached"}], requests: []});
  assert.equal(container.hidden, true);
  assert.equal(container.onclick, null);
});

test("an open sidecar dialog refreshes only when its data changes and can attach another sidecar", async () => {
  const {ui, container} = setup(async path => {
    if (path.startsWith("models")) return {data: [{model: "m", supportedReasoningEfforts: []}]};
    return {watches: [watch], requests: []};
  });
  ui.container = container; ui.thread = "target"; ui.threadRecord = target;
  ui.render({watches: [watch], requests: []});
  ui.showList();
  const first = ui.list.find("sidecar-row");
  ui.render({watches: [watch], requests: []});
  assert.equal(ui.list.find("sidecar-row"), first);
  ui.render({watches: [{...watch, finding: "Updated finding"}], requests: []});
  assert.notEqual(ui.list.find("sidecar-row"), first);
  assert.equal(ui.list.find("sidecar-finding").textContent, "Updated finding");
  const actions = ui.list.find("dialog-actions");
  assert.deepEqual(actions.children.map(button => button.textContent), ["Attach sidecar…", "Close"]);
  await actions.children[0].onclick();
  assert.equal(ui.list.open, false);
  assert.equal(ui.dialog.open, true);
  assert.equal(ui.target, target);
});

test("late refresh cannot replace another conversation's sidecars", async () => {
  const pending = [];
  const {ui, container} = setup(path => new Promise(resolve => pending.push({path, resolve})));
  ui.showThread(target, container);
  ui.showThread({...target, thread_id: "other"}, container);
  pending[1].resolve({watches: [], requests: []});
  await Promise.resolve();
  pending[0].resolve({watches: [watch], requests: []});
  await Promise.resolve();
  assert.equal(container.hidden, true);
  assert.equal(container.onclick, null);
});

test("attachment transport retry preserves its request key and exact payload", async () => {
  const calls = [];
  let fail = true;
  const {ui} = setup(async (path, body) => {
    if (path.startsWith("models")) return {data: [{model: "test-model", supportedReasoningEfforts: []}]};
    calls.push({path, body: structuredClone(body)});
    if (fail) throw new Error("Connection lost");
    return {status: "queued"};
  });
  await ui.open(target);
  const controls = ui.form.querySelectorAll("input, select, textarea, button");
  const model = controls.filter(item => item.tagName === "select")[3]; model.value = "test-model";
  await ui.form.onsubmit({preventDefault() {}});
  const first = calls[0];
  assert.ok(first.body.request_id);
  assert.equal(first.path, "threads/target/sidecars");
  assert.equal(first.body.max_interventions, 2);
  assert.equal(ui.dialog.open, true);
  fail = false;
  await ui.form.onsubmit({preventDefault() {}});
  assert.deepEqual(calls[1], first);
  assert.equal(ui.dialog.open, false);
});

test("completed and detached watches retain open links without action buttons", () => {
  const {ui, container} = setup(async () => {});
  ui.container = container; ui.thread = "target";
  ui.render({watches: [{...watch, state: "complete", status: "complete"}, {...watch, id: "watch-2", state: "detached", status: "detached"}], requests: []});
  ui.showList();
  const rows = ui.list.children[1].children;
  assert.equal(rows.length, 2);
  for (const row of rows) assert.deepEqual(row.children[0].children[1].children.map(button => button.textContent), ["Open"]);
});

test("preloaded sidecars and zero-sidecar threads avoid extra HTTP fetches and SSE suppresses interval polling", async () => {
  const calls = [];
  let intervalTick = null;
  const origSetInterval = globalThis.setInterval;
  globalThis.setInterval = fn => { intervalTick = fn; return 1; };
  try {
    const document = {body: new Element("body"), hidden: false, createElement: tag => new Element(tag)};
    const ui = new SidecarsUI({
      document,
      api: async path => { calls.push(path); return {watches: [watch], requests: []}; },
      getThreads: () => [],
      openThread: () => {},
      onError: error => { throw error; },
    });
    const container = new Element("button");

    // Preloaded composite /open sidecars render immediately without fetching /sidecars.
    ui.showThread(target, container, {watches: [watch], requests: []});
    assert.equal(container.hidden, false);
    assert.equal(container.dataset.status, "watching");
    assert.deepEqual(calls, []);

    // While SSE is connected, the 5s timer does not poll HTTP.
    globalThis.agentCoordEventsConnected = true;
    intervalTick();
    await Promise.resolve();
    assert.deepEqual(calls, []);

    // When SSE disconnects, active watches resume fallback polling.
    globalThis.agentCoordEventsConnected = false;
    intervalTick();
    await Promise.resolve();
    assert.deepEqual(calls, ["threads/target/sidecars"]);

    // Threads with sidecar_count === 0 skip both initial fetch and fallback polling.
    ui.showThread({...target, thread_id: "zero", sidecar_count: 0}, container);
    assert.equal(container.hidden, true);
    intervalTick();
    await Promise.resolve();
    assert.deepEqual(calls, ["threads/target/sidecars"]);
  } finally {
    globalThis.setInterval = origSetInterval;
    delete globalThis.agentCoordEventsConnected;
  }
});

test("sidecar dialog exposes context mode selector and unbounded review limits", async () => {
  const submissions = [];
  const {ui} = setup(async (path, body) => {
    if (path.startsWith("models")) return {data: [{model: "critic-model", supportedReasoningEfforts: []}]};
    submissions.push({path, body: structuredClone(body)});
    return {status: "queued"};
  });
  await ui.open(target);
  const selects = ui.form.querySelectorAll("select");
  const contextSelect = selects[5];
  assert.deepEqual(
    contextSelect.children.map(option => [option.value, option.textContent]),
    [
      ["delta", "Stateful delta (daily rotation when continuous)"],
      ["stateless", "Fresh critic per review (stateless)"],
    ],
  );
  assert.equal(contextSelect.value, "delta");

  const numberInputs = ui.form.querySelectorAll("input").filter(input => input.type === "number");
  assert.equal(numberInputs.length, 2);
  const [reviewsInput, interventionsInput] = numberInputs;
  assert.equal(reviewsInput.value, "20");
  assert.equal(interventionsInput.value, "2");
  assert.equal(reviewsInput.min, "0");
  assert.equal(interventionsInput.min, "0");
  assert.equal(reviewsInput.max, undefined);
  assert.equal(interventionsInput.max, undefined);

  selects[3].value = "critic-model";
  contextSelect.value = "stateless";
  reviewsInput.value = "0";
  interventionsInput.value = "250";
  await ui.form.onsubmit({preventDefault() {}});

  assert.equal(submissions.length, 1);
  assert.equal(submissions[0].body.context_mode, "stateless");
  assert.equal(submissions[0].body.max_reviews, 0);
  assert.equal(submissions[0].body.max_interventions, 250);
});
