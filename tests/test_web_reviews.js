"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {ReviewUI} = require("../plugins/agent-coord/scripts/agent_coord/web/reviews.js");

class Element {
  constructor(tag) { this.tagName = tag; this.children = []; this.dataset = {}; this.value = ""; this.attributes = {}; }
  set textContent(value) { this.text = value; this.children = []; }
  get textContent() { return this.text; }
  append(...children) {
    for (const child of children) if (typeof child === "object") child.parentElement = this;
    this.children.push(...children);
  }
  prepend(child) { this.children.unshift(child); }
  contains(child) { return walk(this).includes(child); }
  before() {}
  replaceChildren(...children) { this.children = children; }
  removeAttribute(key) { delete this.attributes[key]; }
  setAttribute(key, value) { this.attributes[key] = value; }
  showModal() { this.open = true; }
  close() { this.open = false; }
  get options() { return this.children; }
}
const document = () => {
  const nodes = new Map();
  return {body: new Element("body"), createElement: tag => new Element(tag), getElementById: id => {
    if (!nodes.has(id)) nodes.set(id, new Element("div")); return nodes.get(id);
  }};
};
const run = values => ({id: "r1", state: "active", active: true, phase: "review", owner_id: "owner", critic_id: "critic", created_at: 20,
  standard: "Check constraints", packet: {original_request: "Original request"}, draft: "Provisional answer",
  steps: [{stage: "draft", actor_id: "owner", turn_id: "draft-1", result: {draft: "Provisional answer"}}], ...values});
const walk = node => [node, ...(node.children || []).flatMap(walk)];

test("ordinary conversations retain their original turn order", () => {
  const turns = [{id: "timestamped", startedAt: 10}, {id: "legacy"}];
  assert.equal(ReviewUI.turns(turns, [], "owner"), turns);
});

test("review turns preserve chronology and tool visibility while withholding raw drafts", () => {
  const turns = [{id: "old", startedAt: 10, items: [{type: "agentMessage", text: "Previous answer"}]},
    {id: "draft-1", startedAt: 20, items: [{type: "agentMessage", text: "Provisional answer"}, {type: "commandExecution", command: "pwd"}]},
    {id: "new", startedAt: 30, items: [{type: "userMessage", content: [{text: "New request"}]}]}];
  const projected = ReviewUI.turns(turns, [run()], "owner");
  assert.deepEqual(projected.map(t => t.id), ["old", "draft-1", "review:r1", "new"]);
  assert.deepEqual(projected[1].items, [{type: "commandExecution", command: "pwd"}]);
  assert.equal(turns[1].items.length, 2, "Provider history stays intact");
});

test("starting events are gated before the refreshed review record binds the turn", () => {
  const projected = ReviewUI.turns([{id: "fresh", items: [{type: "reviewStage", runId: "r1"}, {type: "agentMessage", text: "private"}]}], [run({steps: []})], "owner");
  assert.equal(projected[0].items.length, 0);
});

test("a provisional answer is inspectable but never presented as the delivered result", () => {
  const card = ReviewUI.card(document(), run(), {render: text => text, open() {}});
  assert.equal(card.children.some(n => n.innerHTML === "Provisional answer"), false);
  const inspection = card.children.find(n => n.tagName === "details");
  assert.equal(inspection.open, false);
  assert.ok(walk(inspection).some(n => n.textContent?.includes("Provisional")));
  const complete = ReviewUI.card(document(), run({active: false, state: "complete"}), {render: text => text, open() {}});
  assert.ok(complete.children.some(n => n.innerHTML === "Provisional answer"));
});

test("findings escape markup and retain verification status and disagreement", () => {
  const review = run({active: false, state: "complete", steps: [{stage: "recheck", result: {outcome: "no_material_findings", coverage: "Limited",
    findings: [], rechecks: [{id: "F1", status: "disputed", reason: "<script>bad()</script>"}]}}]});
  const card = ReviewUI.card(document(), review, {render: text => text, open() {}});
  assert.ok(walk(card).some(n => n.textContent?.includes("disagreements remain")));
  const finding = walk(card).find(n => n.textContent?.includes("<script>"));
  assert.equal(finding.innerHTML, undefined);
});

test("request IDs remain stable on transport retry and differ for changed input", () => {
  const ui = new ReviewUI({document: document()});
  ui.settings.set("owner", {client: "kimi", standard: "Check constraints"});
  const first = {message: "My task"}; ui.decorate(first, "owner");
  const second = {message: "My task"}; ui.decorate(second, "owner");
  assert.equal(first.requestId, second.requestId);
  assert.equal(first.review.client, "kimi");
  const third = {message: "Changed task"}; ui.decorate(third, "owner");
  assert.notEqual(first.requestId, third.requestId);
  ui.sent("owner"); assert.equal(ui.settings.size, 0);
});

test("all supported critic providers appear and unavailable catalogs disable enable", async () => {
  const ui = new ReviewUI({document: document(), api: async () => ({data: []}), changed() {}});
  ui.render({session: {client: "muse"}, work_thread: {browser_session: true}}, "owner");
  await ui.configure();
  const nodes = walk(ui.dialog);
  const provider = nodes.find(n => n.tagName === "select");
  assert.deepEqual(provider.options.map(o => o.value), ["codex", "claude", "antigravity", "kimi", "muse"]);
  assert.equal(provider.value, "muse");
  assert.equal(nodes.find(n => n.textContent === "Enable review").disabled, true);
});

function reviewFixture() {
  const reports = [], pending = [];
  const ui = new ReviewUI({document: document(), changed() {}, reportError: error => reports.push(error),
    api: path => new Promise((resolve, reject) => pending.push({path, resolve, reject}))});
  ui.render({session: {client: "codex", model: "current"}, work_thread: {browser_session: true}}, "owner");
  const open = () => {
    const ready = ui.configure(), nodes = walk(ui.dialog);
    const [provider, model, effort] = nodes.filter(n => n.tagName === "select");
    const standard = nodes.find(n => n.tagName === "textarea");
    const save = nodes.find(n => n.type === "submit");
    const retry = nodes.find(n => n.textContent === "Retry");
    const submit = () => nodes.find(n => n.tagName === "form").onsubmit({preventDefault() {}});
    const change = value => { provider.value = value; return provider.onchange(); };
    return {ready, provider, model, effort, standard, save, retry, submit, change};
  };
  return {ui, open, reports, pending};
}
const catalog = (...names) => ({data: names.map(model => ({model, supportedReasoningEfforts: [{reasoningEffort: "high"}]}))});

for (const state of ["pending", "empty", "failed"]) {
  test("review clears dependent choices while catalog is " + state, async () => {
    const {open, pending, ui} = reviewFixture();
    const form = open();
    pending.shift().resolve(catalog("first", "current"));
    await form.ready;
    assert.equal(form.model.value, "current");
    form.effort.value = "high";
    const loading = form.change("kimi");
    if (state === "failed") pending.shift().reject(new Error("offline"));
    if (state === "empty") pending.shift().resolve(catalog());
    if (state !== "pending") await loading;
    for (const control of [form.model, form.effort]) {
      assert.equal(control.value, "");
      assert.equal(control.disabled, true);
      assert.ok(control.options.every(item => !item.value));
    }
    assert.ok(form.save.disabled);
    form.submit();
    assert.equal(ui.settings.size, 0);
  });
}

test("catalog failures report once without draft content and retry preserves the standard", async () => {
  const {open, reports, pending} = reviewFixture();
  const form = open();
  form.standard.value = "Synthetic edit";
  pending.shift().reject(Object.assign(new Error(form.standard.value), {status: 503}));
  await form.ready;
  assert.equal(reports.length, 1);
  assert.equal(reports[0].status, 503);
  assert.doesNotMatch(JSON.stringify(reports), /Synthetic edit/);
  const recorded = form.retry.onclick();
  pending.shift().reject({alertRecorded: true});
  await recorded;
  assert.equal(reports.length, 1);
  const empty = form.retry.onclick();
  pending.shift().resolve(catalog());
  await empty;
  assert.equal(reports.length, 2);
  const retry = form.retry.onclick();
  pending.shift().resolve(catalog("current"));
  await retry;
  assert.equal(form.standard.value, "Synthetic edit");
  assert.equal(form.save.disabled, false);
});

test("review blocks whitespace on submission and preserves valid text exactly", async () => {
  const {open, pending, ui} = reviewFixture();
  const form = open();
  pending.shift().resolve(catalog("current"));
  await form.ready;
  form.standard.value = "  \n ";
  form.standard.oninput?.();
  form.submit();
  assert.equal(ui.settings.size, 0);
  assert.ok(form.save.disabled);
  form.standard.value = "  Check distances.\n";
  form.standard.oninput();
  form.submit();
  assert.equal(ui.settings.get("owner").standard, form.standard.value);
});

test("only the latest catalog in the open dialog may change choices or report errors", async () => {
  const {open, pending, reports, ui} = reviewFixture();
  const first = open();
  const previous = first.change("kimi");
  ui.dialog.close();
  const second = open();
  const latest = second.change("muse");
  pending[3].resolve(catalog("ember"));
  await latest;
  pending[0].reject(new Error("closed"));
  pending[1].resolve(catalog("obsolete"));
  pending[2].reject(new Error("superseded"));
  await Promise.all([first.ready, previous, second.ready]);
  assert.equal(first.model.value, "");
  assert.equal(second.model.value, "ember");
  assert.deepEqual(reports, []);
});

test("a missing saved model requires an explicit replacement and a compatible effort", async () => {
  const {open, pending, ui} = reviewFixture();
  const saved = {client: "codex", model: "removed", effort: "high", standard: "Saved text"};
  ui.settings.set("owner", saved);
  const form = open();
  pending.shift().resolve(catalog("replacement"));
  await form.ready;
  assert.equal(form.model.value, "");
  assert.ok(form.save.disabled && form.effort.disabled);
  assert.equal(form.standard.value, saved.standard);
  form.model.value = "replacement";
  form.model.onchange();
  form.effort.value = "unsupported";
  form.submit();
  assert.equal(ui.settings.get("owner"), saved);
  form.effort.value = "high";
  form.submit();
  assert.equal(ui.settings.get("owner").model, "replacement");
});

test("review opens on the heading with keyboard focus visible and the standard first in tab order", async () => {
  const {open, pending, ui} = reviewFixture();
  const form = open();
  pending.shift().resolve(catalog("current"));
  await form.ready;
  const nodes = walk(ui.dialog);
  const heading = nodes.find(node => node.autofocus);
  assert.equal(heading.tagName, "h2");
  assert.equal(heading.tabIndex, -1);
  assert.equal(nodes.find(node => ["textarea", "select", "button"].includes(node.tagName)), form.standard);
  const styles = require("node:fs").readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/reviews.css"), "utf8");
  assert.doesNotMatch(styles, /h2:focus(?:-visible)?\s*\{[^}]*outline:\s*(?:none|0)/);
});

test("Message options names the review dialog action without changing the shared compact button", () => {
  const ui = new ReviewUI({document: document(), api: () => assert.fail("launcher fetched data")});
  const detail = {work_thread: {browser_session: true}};
  const button = ui.button;
  let open = false;
  button.closest = () => open;
  ui.render(detail, "owner");
  assert.equal(button.textContent, "Review");
  assert.equal(button.attributes["aria-pressed"], "false");
  open = true;
  ui.renderLauncher(true);
  assert.equal(button.textContent, "Set up review…");
  assert.equal(button.attributes["aria-haspopup"], "dialog");
  assert.equal(button.attributes["aria-pressed"], undefined);
  ui.settings.set("owner", {standard: "Check assumptions"});
  for (let i = 0; i < 3; i++) ui.render(detail, "owner");
  assert.equal(ui.button, button);
  assert.equal(button.textContent, "Edit review…");
  assert.equal(button.children.length, 1);
  assert.equal(button.children[0].textContent, "On");
  ui.render({...detail, running: true}, "owner");
  assert.equal(button.disabled, true);
  assert.equal(button.dataset.unavailable, "Turn in progress");
  ui.render({...detail, reviews: [{active: true}]}, "owner");
  assert.equal(button.dataset.unavailable, "Review in progress");
  ui.render({work_thread: {...detail.work_thread, attention: "archived"}}, "owner");
  assert.equal(button.dataset.unavailable, "Archived");
  open = false;
  ui.renderLauncher(false);
  assert.equal(button.textContent, "Review on ✓");
  assert.equal(button.attributes["aria-pressed"], "true");
  ui.render(detail, "other");
  assert.equal(button.textContent, "Review");
  assert.equal(ui.settings.get("owner").standard, "Check assumptions");
});
