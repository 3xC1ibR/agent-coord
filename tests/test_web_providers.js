"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");

function composer(client, thread = {}) {
  const elements = new Map(), calls = [];
  const c = {$: id => { if (!elements.has(id)) elements.set(id, {value: "follow up"}); return elements.get(id); },
    state: {selected: "one", detail: {running: true, activeTurn: "turn", work_thread: {client, browser_session: true, ...thread}},
      drafts: new Map(), commandFeedback: new Map(), closing: new Set()},
    sessionPath: id => "sessions/" + id, renderStatus() {}, refreshDetail: async () => {}, refreshList: async () => {},
    api: async (path, body) => { calls.push({path, body}); return {}; }};
  const storage = new Map();
  c.DispatchUI = require("../plugins/agent-coord/scripts/agent_coord/web/dispatch.js");
  c.sessionStorage = {getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value), removeItem: key => storage.delete(key)};
  vm.createContext(c);
  vm.runInContext(source.slice(source.indexOf("function isSessionDraft()"), source.indexOf("function modelValue(")), c);
  vm.runInContext(source.slice(source.indexOf("async function sendMessage("), source.indexOf('$("composer").onsubmit')), c);
  return {c, calls};
}

const contract = require("./fixtures/provider_contract/displays.json");
for (const client of Object.keys(contract).filter(key => !contract[key].can_steer)) test(`sending during a ${client} turn queues instead of issuing unsupported steering`, async () => {
  const {c, calls} = composer(client);
  await c.sendMessage();
  assert.equal(calls[0].path, "sessions/one/queue");
  assert.equal(calls[0].body.expectedTurnId, undefined);
});

for (const client of Object.keys(contract).filter(key => contract[key].can_steer)) test(`sending during a ${client} turn steers the expected turn`, async () => {
  const {c, calls} = composer(client);
  await c.sendMessage();
  assert.equal(calls[0].path, "sessions/one/messages");
  assert.equal(calls[0].body.expectedTurnId, "turn");
});

for (const client of ["kimi", "antigravity"]) test(`sending on a steerable ${client} channel addresses the active turn`, async () => {
  const {c, calls} = composer(client, {can_steer: true});
  await c.sendMessage();
  assert.equal(calls[0].path, "sessions/one/messages");
  assert.equal(calls[0].body.expectedTurnId, "turn");
});

for (const client of ["claude", "muse"]) test(`${client} explicit queue keeps the message for after the turn`, async () => {
  const {c, calls} = composer(client);
  await c.sendMessage("queue");
  assert.equal(calls[0].path, "sessions/one/queue");
  assert.equal(calls[0].body.expectedTurnId, undefined);
});

test("Antigravity fixed questions render a select and submit the native option ID", () => {
  const nodes = [];
  const node = (tag, text) => {
    const item = {tag, textContent: text, children: [], dataset: {},
      append(...children) { this.children.push(...children); }, replaceChildren() { this.children = []; }};
    nodes.push(item); return item;
  };
  const area = node("div");
  const c = {node, $: () => area,
    state: {detail: {work_thread: {client: "antigravity"}, requests: [{key: "q", method: "item/tool/requestUserInput", params: {
      questions: [{id: "interaction_1", question: "Which?", allowCustomAnswer: false,
        options: [{value: "native-a", label: "First"}, {value: "native-b", label: "Second"}]}]}}]}},
    requestButton: (label, decision, request, form) => { c.form = form; return node("button", label); }};
  vm.createContext(c);
  vm.runInContext(source.slice(source.indexOf("function renderRequests()"), source.indexOf("function applyEvent(")), c);
  c.renderRequests();
  const select = nodes.find(n => n.tag === "select");
  assert.deepEqual(select.children.map(n => [n.textContent, n.value]), [["First", "native-a"], ["Second", "native-b"]]);
  select.value = "native-b";
  assert.equal(c.form().answers.interaction_1.answers[0], "native-b");
  assert.equal(nodes.find(n => n.tag === "h3").textContent, "Antigravity has a question");
});


test("Kimi questions preserve multiple selections and offer cancel", () => {
  const nodes = [], buttons = [];
  const node = (tag, text) => {
    const item = {tag, textContent: text, children: [], dataset: {},
      append(...children) { this.children.push(...children); }, replaceChildren() { this.children = []; }};
    nodes.push(item); return item;
  };
  const area = node("div");
  const c = {node, $: () => area,
    state: {detail: {work_thread: {client: "kimi"}, requests: [{key: "q", method: "item/tool/requestUserInput", params: {
      allowCancel: true, questions: [{id: "q0", question: "Platforms?", allowCustomAnswer: false, multiSelect: true,
        options: [{value: "macOS", label: "Mac"}, {value: "Linux", label: "Linux"}]}]}}]}},
    requestButton: (label, decision, request, form) => { buttons.push({label, decision, form}); return node("button", label); }};
  vm.createContext(c);
  vm.runInContext(source.slice(source.indexOf("function renderRequests()"), source.indexOf("function applyEvent(")), c);
  c.renderRequests();
  const select = nodes.find(n => n.tag === "select");
  assert.equal(select.multiple, true);
  select.selectedOptions = [{value: "macOS"}, {value: "Linux"}];
  assert.deepEqual(Array.from(buttons[0].form().answers.q0.answers), ["macOS", "Linux"]);
  assert.equal(buttons[1].decision, "cancel");
  assert.equal(nodes.find(n => n.tag === "h3").textContent, "Kimi has a question");
});

function approvalRenderer() {
  function node(tag, text) {
    return {tag, text, children: [], classList: {add() {}}, setAttribute(name, value) { this[name] = value; },
      append(...items) { this.children.push(...items); },
      get childElementCount() { return this.children.length; }};
  }
  const c = {node, state: {detail: {work_thread: {client: "codex"}}},
    requestButton: (label, decision) => node(decision, label)};
  vm.runInNewContext(source.slice(source.indexOf("function approvalCommand("), source.indexOf("function renderRequests(")), c);
  return {c, node};
}

test("approval decisions retain provider order and name the Codex permission duration", () => {
  const {c, node} = approvalRenderer();
  function decisions(client, availableDecisions) {
    c.state.detail.work_thread.client = client;
    const actions = node("div");
    c.renderApproval({method: "item/permissions/requestApproval", params: {permissions: {}, availableDecisions}}, node("section"), actions);
    return actions.children.map(button => [button.tag, button.text]);
  }
  assert.deepEqual(decisions("codex"), [["accept", "Allow for this turn"], ["decline", "Decline"]]);
  assert.deepEqual(decisions("claude", ["cancel", {}, "accept", "other", "acceptForSession"]),
    [["cancel", "Cancel"], ["accept", "Allow once"], ["acceptForSession", "Allow for this session"]]);
  assert.deepEqual(decisions("codex", []), []);
  const permissions = {fileSystem: {read: ["/demo"]}, extra: {unknown: true}};
  const raw = c.approvalDetails("Permission details", permissions);
  assert.equal(raw.tag, "pre");
  assert.equal(raw.text, JSON.stringify(permissions, null, 2));
});

test("only Claude with both refusal choices describes the interruption within each request", () => {
  const {c, node} = approvalRenderer();
  function controls(client, availableDecisions, position) {
    c.state.detail.work_thread.client = client;
    const actions = node("div");
    c.renderApproval({method: "item/commandExecution/requestApproval", params: {availableDecisions}},
      node("section"), actions, position);
    return actions.children;
  }
  const pair = ["decline", "cancel"];
  const [grant, decline, cancel, note] = controls("claude", ["accept", ...pair], 0);
  assert.equal(note.text, "Cancel also interrupts Claude.");
  assert.ok(note.id);
  assert.equal(grant["aria-describedby"], undefined);
  assert.equal(decline["aria-describedby"], note.id);
  assert.equal(cancel["aria-describedby"], note.id);
  const second = controls("claude", pair, 1);
  assert.notEqual(second[2].id, note.id);
  assert.equal(second[0]["aria-describedby"], second[2].id);
  for (const [client, choices] of [["codex", pair], ["claude", ["decline"]], ["claude", ["cancel"]]]) {
    const buttons = controls(client, choices, 2);
    assert.deepEqual(buttons.map(button => button.tag), choices);
    assert.ok(buttons.every(button => !button["aria-describedby"]));
  }
});

test("tool providers preserve exact input and reason without deriving the tool or permissions", () => {
  const {c, node} = approvalRenderer();
  const reason = "  Review <input>\nwithout changes";
  function review(client, command, method = "commandExecution") {
    c.state.detail.work_thread.client = client;
    const box = node("section");
    c.renderApproval({method: "item/" + method + "/requestApproval", params: {command, reason}},
      box, node("div"), 0);
    return box.children[0].children;
  }
  const input = ' { "tool": "arbitrary", "path": "<file>" } ';
  for (const [client, name] of Object.entries({kimi: "Kimi", antigravity: "Antigravity", muse: "Muse Code", claude: "Claude"})) {
    const [heading, rationale, fields] = review(client, input);
    assert.equal(heading.text, "Allow " + name + " to use this tool?");
    assert.equal(rationale.text, reason);
    assert.equal(fields.children[0].tag, "dl");
    assert.equal(fields.children[1].children[1].text, input);
    const missing = review(client, "");
    assert.equal(missing[0].text, heading.text);
    assert.equal(missing[2].text, "No operation details provided.");
    for (const raw of ['{"network":{"enabled":true}}', '[{"unknown":1}]', "not JSON"]) {
      const fallback = review(client, raw)[2];
      assert.equal(fallback.tag, "pre");
      assert.equal(fallback.text, raw);
    }
  }
  assert.equal(review("muse", "echo hello")[2].text, "echo hello");
  assert.equal(review("muse", {args: [1]})[2].text, JSON.stringify({args: [1]}, null, 2));
  assert.equal(review("codex")[2].text, "No operation details provided.");
  assert.equal(review("codex", undefined, "fileChange")[2].text, "Apply the file changes shown above.");
});

test("approval command wrapping retains literal paths, whitespace and bounded rendering", () => {
  const {c} = approvalRenderer();
  const text = part => typeof part === "string" ? part : (part.text || "") + part.children.map(text).join("");
  const command = "  run\t--target  /demo/a-b.svg\n'other path' / <tag>  ";
  const operation = c.approvalCommand(command);
  assert.equal(text(operation), command);
  assert.ok(operation.children.some(child => text(child) === "/demo/a-b.svg"));
  for (const script of ["x ".repeat(400), "y".repeat(5000)]) {
    const raw = c.approvalCommand(script);
    assert.equal(raw.children.length, 0);
    assert.equal(raw.text, script);
  }
});

for (const [description, raw] of [
  ["rounded integer", ' { "record_id": 9007199254740993 }\n'],
  ["rounded decimal", '{"amount":0.123456789012345678901}'],
  ["overflowing exponent", '{"amount":1e999}'],
  ["duplicate field", '{\n  "path": "first", "path": "second"\n}'],
]) test("approval shows only the exact source for ambiguous input — " + description, () => {
  const {c} = approvalRenderer();
  const operation = c.approvalDetails("Tool input", raw);
  assert.equal(operation.tag, "pre");
  assert.equal(operation.text, raw);
});

test("approval summarizes pretty JSON without removing whitespace from keys or values", () => {
  const {c} = approvalRenderer();
  const fields = {"file  name": '  a "quoted"  path\\folder  ', width: 1200};
  const raw = "\n " + JSON.stringify(fields, null, "\t") + "\n";
  const [rows, details] = c.approvalDetails("Tool input", raw).children;
  assert.equal(rows.tag, "dl");
  assert.deepEqual(rows.children.map(child => child.text), ["file  name", fields["file  name"], "width", "1200"]);
  assert.equal(details.children[1].text, raw);
});
