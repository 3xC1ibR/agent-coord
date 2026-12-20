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

function providerQuestions(client, questions, allowCancel = false) {
  const nodes = [], buttons = [], submissions = [];
  function node(tag, text, className) {
    const item = {tag, textContent: text, className, value: "", children: [], dataset: {}, classList: {add() {}},
      setAttribute(name, value) { this[name] = value; },
      getAttribute(name) { return this[name]; },
      append(...children) {
        this.children.push(...children.map(child => typeof child === "string" ? node("#text", child) : child));
      },
      replaceChildren() { this.children = []; },
      contains(child) { return this === child || this.children.some(item => item.contains(child)); },
      scrollIntoView({block}) { this.scrollAlignment = block; },
      focus() { area.ownerDocument.activeElement = this; this.onfocus?.(); }};
    nodes.push(item);
    return item;
  }
  const area = node("div");
  Object.defineProperty(area, "childNodes", {get: () => area.children});
  area.ownerDocument = {};
  const request = {key: "q", method: "item/tool/requestUserInput", params: {allowCancel, questions}};
  const c = {node, $: () => area, state: {detail: {work_thread: {client}, requests: [request]}},
    requestButton(label, decision, request, form) {
      const button = node("button", label);
      button.onclick = () => submissions.push(decision);
      buttons.push(Object.assign(button, {decision, form}));
      return button;
    }};
  vm.runInNewContext(source.slice(source.indexOf("function renderRequests()"), source.indexOf("function applyEvent(")), c);
  c.renderRequests();
  const fields = nodes.find(n => n.className === "question-fields");
  return {nodes, buttons, submissions, inputs: nodes.filter(n => n.tag === "input"), fields, area, c,
    status: nodes.find(n => n.role === "status")};
}

test("Antigravity requires a choice and submits the native radio value", () => {
  const {inputs, buttons, fields, status} = providerQuestions("antigravity", [
    {id: "interaction_1", question: "Which?", allowCustomAnswer: false,
      options: [{value: "native-a", label: "First"}, {value: "native-b", label: "Second"}]}]);
  assert.deepEqual(fields.children[0].children[1].children.map(label =>
    [label.children[1].textContent, label.children[0].value]), [["First", "native-a"], ["Second", "native-b"]]);
  assert.ok(inputs.every(input => input.type === "radio" && input.name === inputs[0].name));
  assert.equal(buttons.length, 1);
  assert.equal(buttons[0].disabled, true);
  inputs[1].checked = true;
  fields.oninput();
  assert.equal(buttons[0].disabled, false);
  assert.equal(buttons[0].form().answers.interaction_1.answers[0], "native-b");
  assert.equal(status.textContent, "Antigravity");
});

test("keyboard focus reveals the choice row and keeps oversized choices operable", () => {
  const {inputs, fields, submissions} = providerQuestions("kimi", [false, true].map((multiSelect, i) =>
    ({id: String(i), question: "Route?", multiSelect, allowCustomAnswer: false, options: [{label: "Garden"}]})));
  fields.clientHeight = 52;
  inputs.forEach((input, i) => {
    const label = fields.children[i].children[1].children[0];
    label.offsetHeight = 44;
    input.focus();
    assert.equal(label.scrollAlignment, "nearest");
    assert.equal(input.scrollAlignment, undefined);
    label.offsetHeight = 120;
    input.focus();
    assert.equal(input.scrollAlignment, "center");
  });
  assert.deepEqual(submissions, []);
});

test("Kimi preserves distinct selections in provider order and offers cancel", () => {
  const {inputs, buttons, fields, status} = providerQuestions("kimi", [
    {id: "q0", question: "Platforms?", allowCustomAnswer: false, multiSelect: true,
      options: [{value: "macOS", label: "Mac"}, {value: "Linux", label: "Linux"}, {label: "Linux"}]}], true);
  assert.ok(inputs.every(input => input.type === "checkbox"));
  inputs.reverse().forEach(input => { input.checked = true; });
  fields.oninput();
  assert.deepEqual(Array.from(buttons[0].form().answers.q0.answers), ["macOS", "Linux"]);
  assert.equal(buttons[1].decision, "cancel");
  assert.equal(buttons[1].form, undefined);
  assert.equal(status.textContent, "Kimi · 2 selected");
});

test("suggestions remain editable, reject blanks and retain drafts across sibling changes", () => {
  const {area, c, inputs, fields, nodes, buttons, status} = providerQuestions("codex", [
    {id: "route", question: "Which route?", options: [{label: "River", value: "native"}]},
    {id: "name", question: "Name?"}]);
  const suggestion = nodes.find(n => n.textContent === "River");
  suggestion.onclick();
  assert.equal(suggestion["aria-pressed"], "true");
  assert.equal(buttons[0].form().answers.route.answers[0], "River");
  inputs[1].value = "   ";
  fields.oninput();
  assert.equal(buttons[0].disabled, true);
  assert.equal(status.textContent, "Codex · 1 of 2 answered");
  inputs[0].value = "  Park  ";
  inputs[0].oninput();
  inputs[1].value = "Map";
  fields.oninput();
  assert.equal(suggestion["aria-pressed"], "false");
  assert.equal(buttons[0].disabled, false);
  assert.equal(buttons[0].form().answers.route.answers[0], "  Park  ");
  c.state.detail.requests.unshift({key: "another", method: "unsupported"});
  c.renderRequests();
  assert.equal(area.children[1].children[0], fields);
  assert.equal(area.ownerDocument.activeElement, inputs[0]);
});

test("single suggestions precede the labelled answer and reflect only exact matches", () => {
  const {area, inputs, buttons, submissions, fields} = providerQuestions("claude", [
    {id: "route", question: "Which route?", options: [
      {label: "River", description: "By the water"}, {label: "Garden"}]}]);
  const [legend, response] = fields.children[0].children;
  assert.equal(legend.textContent, "Which route?");
  assert.equal(legend.children[0].textContent, "Choose or type your answer");
  const [choices, field] = response.children;
  const [river, garden] = choices.children;
  const [answer] = inputs;
  assert.equal(river.children[0].textContent, "By the water");
  assert.equal(field, answer);
  assert.equal(answer["aria-label"], "Your answer · Which route?");
  assert.equal(buttons[0].disabled, true);
  river.onclick();
  assert.equal(area.ownerDocument.activeElement, answer);
  assert.equal(answer.value, "River");
  assert.equal(river["aria-pressed"], "true");
  for (const value of ["River ", "Garden", ""]) {
    answer.value = value;
    answer.oninput();
    fields.oninput();
    assert.equal(river["aria-pressed"], "false");
    assert.equal(garden["aria-pressed"], String(value === "Garden"));
    assert.equal(buttons[0].disabled, !value);
    assert.deepEqual(submissions, []);
  }
});

test("multi-question legends identify unanswered groups without moving or replacing controls", () => {
  const {fields, nodes, inputs, submissions, buttons} = providerQuestions("claude", [
    {id: "a", question: "Name?", options: [{label: "Garden"}]},
    {id: "b", question: "Maps?", multiSelect: true, options: [{label: "Local"}]},
    {id: "c", question: "Path?", allowCustomAnswer: false, options: [{label: "West"}]}
  ]);
  const legends = fields.children.map(group => group.children[0]);
  const labels = legends.map(legend => legend.children.find(child => child.className === "question-required"));
  assert.deepEqual(legends.map(legend => legend.textContent), ["Name?", "Maps?", "Path?"]);
  assert.deepEqual(legends.map(legend => legend.children.length), [2, 1, 1]);
  assert.ok(labels.every(label => label.textContent === "Required"));
  function check(...answered) {
    fields.oninput();
    assert.deepEqual(labels.map(label => label["aria-hidden"]), answered.map(String));
    assert.equal(buttons[0].disabled, !answered.every(Boolean));
    assert.deepEqual(submissions, []);
  }
  const [name, map, custom, path] = inputs;
  name.value = "   ";
  check(false, false, false);
  nodes.find(n => n.textContent === "Garden").onclick();
  check(true, false, false);
  custom.value = "Atlas";
  path.checked = true;
  check(true, true, true);
  custom.value = "";
  check(true, false, true);
  map.checked = true;
  name.value = "Garden ";
  name.oninput();
  check(true, true, true);
  assert.equal(nodes.find(n => n.textContent === "Garden")["aria-pressed"], "false");
  name.value = "";
  name.oninput();
  check(false, true, true);
  assert.ok(inputs.every(input => fields.contains(input)));
  const single = providerQuestions("codex", [{id: "s", question: "Name?"}]);
  assert.equal(single.fields.children[0].children[0].children.length, 0);
});

test("Claude multi-select accepts choices and optional custom text as distinct ordered answers", () => {
  const {inputs, buttons, submissions, fields, nodes} = providerQuestions("claude", [
    {id: "0", question: "Which paths?", multiSelect: true, options: [
      {label: "Garden", value: "east", description: "Through the garden"}, {label: "River"}]}]);
  assert.deepEqual(inputs.map(i => i.type), ["checkbox", "checkbox", "text"]);
  assert.ok(nodes.some(n => n.textContent === "Through the garden"));
  const [garden, river, custom] = inputs;
  assert.ok(!custom.required);
  assert.match(custom["aria-label"], /Custom answer \(optional\)/);
  const [send] = buttons;
  function check(...expected) {
    fields.oninput();
    assert.equal(send.disabled, !expected.length);
    assert.deepEqual(Array.from(send.form().answers["0"].answers), expected);
    assert.deepEqual(submissions, []);
  }
  check();
  custom.value = "   ";
  check();
  river.checked = true;
  garden.checked = true;
  check("east", "River");
  custom.value = "east";
  check("east", "River");
  custom.value = "  River  ";
  check("east", "River", "  River  ");
  garden.checked = false;
  check("River", "  River  ");
  river.checked = false;
  check("  River  ");
  custom.value = "";
  check();
});

test("secret multi-select prompts expose only a password field", () => {
  const {inputs, nodes} = providerQuestions("claude", [{id: "0", question: "Code?", isSecret: true,
    multiSelect: true, options: [{label: "Example", description: "Description"}]}]);
  assert.deepEqual(inputs.map(i => i.type), ["password"]);
  assert.ok(!nodes.some(n => ["Example", "Description"].includes(n.textContent)));
});

test("question drafts survive sibling changes but never replacement, resolution or a session switch", () => {
  const question = {id: "0", question: "Routes?", multiSelect: true, options: [{label: "River"}]};
  const {inputs, area, c, fields, buttons, nodes} = providerQuestions("claude", [question, {...question, id: "1"}]);
  const [first, text, second, other] = inputs;
  assert.notEqual(first.name, second.name);
  first.checked = true;
  text.value = "  Park  ";
  other.value = "Bridge";
  text.focus();
  fields.oninput();
  assert.deepEqual(Array.from(buttons[0].form().answers["1"].answers), ["Bridge"]);
  const requests = c.state.detail.requests;
  const original = requests[0];
  requests.unshift({...original, key: "sibling"});
  c.renderRequests();
  assert.equal(area.children[1].children[0], fields);
  assert.equal(area.ownerDocument.activeElement, text);
  requests.shift();
  c.renderRequests();
  assert.equal(area.children[0].children[0], fields);
  assert.equal(area.ownerDocument.activeElement, text);
  assert.deepEqual(Array.from(buttons[0].form().answers["0"].answers), ["River", "  Park  "]);
  function checkFresh() {
    c.renderRequests();
    const current = buttons.at(-1);
    assert.equal(current.disabled, true);
    assert.deepEqual(Array.from(current.form().answers["0"].answers), []);
    const checkbox = nodes.find(n => n.type === "checkbox" && area.contains(n));
    checkbox.checked = true;
    assert.deepEqual(Array.from(current.form().answers["0"].answers), ["River"]);
  }
  requests[0] = {...original, params: {questions: [{...question, question: "Replacement?"}]}};
  checkFresh();
  c.state.selected = "another";
  checkFresh();
  const resolved = requests.pop();
  c.renderRequests();
  requests.push(resolved);
  checkFresh();
});

test("a pending answer blocks duplicate sends and cancellation until the action settles", async () => {
  const {inputs, buttons, fields, submissions} = providerQuestions("claude", [{id: "reply", question: "Name?"}], true);
  const [send, cancel] = buttons;
  inputs[0].value = "Park";
  fields.oninput();
  const pending = send.onclick();
  send.onclick();
  cancel.onclick();
  assert.deepEqual(submissions, ["accept"]);
  assert.equal(fields.inert, true);
  await pending;
  assert.equal(fields.inert, false);
  assert.equal(send.disabled, false);
  assert.equal(cancel.disabled, false);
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

function toolInput(params) {
  const {area, c} = providerQuestions("codex", []);
  area.replaceChildren = () => {
    area.ownerDocument.activeElement = null;
    area.children = [];
  };
  const writes = [], errors = [];
  Object.assign(c, {URL, document: {createElementNS: (_, tag) => c.node(tag)}, sessionPath: id => "sessions/" + id,
    api: async (path, body) => { writes.push({path, body}); },
    refreshDetail: async () => {}, refreshList: async () => {}, showError: error => errors.push(error)});
  vm.runInNewContext(source.slice(source.indexOf("function requestButton("), source.indexOf("function approvalCommand("))
    + source.match(/async function action\(fn, button\).*/)[0], c);
  const request = {key: "form/1", method: "mcpServer/elicitation/request", params};
  c.state.selected = "one";
  c.state.detail.requests = [request];
  c.renderRequests();
  function elements(tag, root = area) {
    return root.children.flatMap(child => child.tag === tag ? [child] : elements(tag, child));
  }
  return {area, c, request, writes, errors, elements};
}

test("tool drafts and focus survive sibling changes only within the same definition and session", () => {
  const {area, c, request, elements, writes} = toolInput({message: "Title", requestedSchema: {properties: {title: {type: "string"}}}});
  const field = elements("input")[0];
  field.value = "Draft";
  field.focus();
  const sibling = {key: "other", method: "unsupported", params: {}};
  for (const requests of [[sibling, structuredClone(request)], [request]]) {
    c.state.detail.requests = requests;
    c.renderRequests();
    assert.equal(elements("input")[0], field);
    assert.equal(area.ownerDocument.activeElement, field);
    assert.equal(field.value, "Draft");
  }
  c.state.selected = "two";
  c.renderRequests();
  assert.equal(elements("input")[0].value, "");
  elements("input")[0].value = "Replacement";
  request.params.message = "Different title";
  c.renderRequests();
  assert.equal(elements("input")[0].value, "");
  assert.equal(writes.length, 0);
});

test("sign-in attribution separates the requesting server from the message and destination", () => {
  const message = "Sign in to view the map.";
  const {c, request, elements} = toolInput({mode: "url", message, serverName: "map-library", url: "https://identity.example.test/"});
  assert.equal(elements("h3")[0].textContent, message);
  const attribution = elements("span").find(item => item.className === "tool-attribution");
  assert.equal(attribution.textContent, "Requested by ");
  assert.equal(elements("bdi", attribution)[0].textContent, "map-library");
  assert.equal(elements("a")[0].textContent, "Sign in at identity.example.test");
  delete request.params.serverName;
  c.renderRequests();
  assert.equal(elements("span").some(item => item.className === "tool-attribution"), false);
  assert.equal(elements("bdi").length, 0);
  assert.equal(elements("h3")[0].textContent, message);
});

test("reused sign-in keys replace destinations and discard invalid links", async () => {
  const {c, request, elements, writes} = toolInput({mode: "url", url: "https://first.example.test/path"});
  const link = elements("a")[0];
  assert.equal(link.href, request.params.url);
  assert.equal(link.target, "_blank");
  assert.equal(link.rel, "noopener noreferrer");
  assert.equal(link["aria-label"], "Sign in at first.example.test (opens in a new tab or window)");
  assert.equal(elements("svg")[0]["aria-hidden"], "true");
  request.params.url = "http://second.example.test/";
  c.renderRequests();
  assert.equal(elements("a")[0].href, request.params.url);
  for (const url of ["javascript:void(0)", "invalid", undefined]) {
    request.params.url = url;
    c.renderRequests();
    assert.equal(elements("a").length, 0);
  }
  assert.equal(writes.length, 0);
  await elements("button")[0].onclick();
  assert.deepEqual(JSON.parse(JSON.stringify(writes[0].body)), {decision: "accept", content: {}});
});

test("tool decisions exclude each other during submission and allow deliberate retry", async () => {
  const {c, elements, writes, errors} = toolInput({requestedSchema: {properties: {
    copies: {type: "integer"}, scale: {type: "number"}, enabled: {type: "boolean"}
  }}});
  const [copies, scale, enabled] = elements("input");
  copies.value = "3";
  scale.value = "1.25";
  enabled.checked = false;
  const [accept, cancel] = elements("button");
  const send = c.api;
  c.api = async (...args) => { await send(...args); throw new Error("Unavailable"); };
  const pending = accept.onclick();
  cancel.onclick();
  accept.onclick();
  assert.equal(writes.length, 1);
  assert.ok(accept.disabled && cancel.disabled);
  await pending;
  assert.equal(errors.length, 1);
  assert.ok(!accept.disabled && !cancel.disabled);
  c.api = send;
  await accept.onclick();
  await cancel.onclick();
  const response = {decision: "accept", content: {copies: 3, scale: 1.25, enabled: false}};
  assert.deepEqual(JSON.parse(JSON.stringify(writes)), [response, response, {decision: "cancel"}]
    .map(body => ({path: "sessions/one/requests/form%2F1", body})));
});

for (const fail of [false, true]) test(`tool decision survives remount until ${fail ? "failure" : "success"}`, async () => {
  const {c, request, elements, writes, errors} = toolInput({mode: "url"});
  const send = c.api;
  let settle;
  const response = new Promise(resolve => { settle = resolve; });
  c.api = async (...args) => {
    await send(...args);
    await response;
    if (fail) throw new Error("Unavailable");
  };
  function render(session, ...requests) {
    c.state.selected = session;
    c.state.detail.requests = requests;
    c.renderRequests();
    return elements("button");
  }
  const pending = elements("button")[0].onclick();
  render("one");
  const restored = render("one", structuredClone(request));
  restored[1].onclick();
  assert.equal(writes.length, 1);
  assert.ok(restored.every(button => button.disabled));
  assert.ok(render("two", request).every(button => !button.disabled));
  const [accept, cancel, otherAccept, otherCancel] = render("one", request, {...request, key: "other"});
  assert.ok(accept.disabled && cancel.disabled);
  assert.ok(!otherAccept.disabled && !otherCancel.disabled);
  settle();
  await pending;
  assert.equal(errors.length, Number(fail));
  assert.ok(!accept.disabled && !cancel.disabled);
  assert.equal(writes.length, 1);
  c.api = send;
  await cancel.onclick();
  assert.equal(writes.length, 2);
  assert.equal(writes[1].body.decision, "cancel");
});

test("each tool form describes only its own response and recipient", () => {
  const {c, request, elements} = toolInput({serverName: "map-library", requestedSchema: {properties: {title: {type: "string"}}}});
  c.state.detail.requests.push({...request, key: "second", params: {}});
  c.renderRequests();
  const [first, second] = elements("span").filter(item => item.className === "tool-effect");
  const [accept, cancel, otherAccept, otherCancel] = elements("button");
  assert.notEqual(first.id, second.id);
  assert.equal(accept["aria-describedby"], first.id);
  assert.equal(otherAccept["aria-describedby"], second.id);
  assert.equal(cancel["aria-describedby"], undefined);
  assert.equal(otherCancel["aria-describedby"], undefined);
  assert.equal(first.textContent, "Continue sends your input");
  assert.equal(elements("bdi", first)[0].textContent, "map-library");
  assert.equal(second.textContent, "Continue sends your acceptance");
  assert.equal(elements("bdi", second).length, 0);
});

test("native tool choices preserve distinct scalar types even with identical display strings", async () => {
  const choices = [0, false, "0"];
  const {elements, writes} = toolInput({requestedSchema: {properties: {value: {enum: choices}}}});
  const select = elements("select")[0];
  for (const index of choices.keys()) {
    select.selectedIndex = index;
    await elements("button")[0].onclick();
  }
  assert.deepEqual(writes.map(write => write.body.content.value), choices);
});
