"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/context-lifecycle.js"), "utf8");

function setup() {
  const context = vm.createContext({});
  vm.runInContext(source, context);
  const document = {createElement(tag) {
    const element = {tag, textContent: "", dataset: {}, children: [], attributes: {}, open: false,
      setAttribute(key, value) { this.attributes[key] = value; },
      append(...children) { this.children.push(...children); }, ownerDocument: document};
    Object.defineProperty(element, "innerHTML", {set() { throw new Error("Report text must stay inert"); }});
    return element;
  }};
  return {render: context.agentCoordContextLifecycle.render, host: document.createElement("div")};
}

function report(recommendation = "reuse") {
  return {recommendation, reason: "Useful debugging constraints remain here.",
    reuse_for: ["Related fixes"], fresh_for: ["Independent review"]};
}

function nodes(element) { return [element, ...element.children.flatMap(nodes)]; }
function texts(element) { return nodes(element).map(node => node.textContent).filter(Boolean); }

test("missing and unrecognized reports stay unknown without a default recommendation", () => {
  for (const value of [undefined, null, {recommendation: "unknown"}, {recommendation: "toString"}]) {
    const {render, host} = setup();
    render(host, {checkpoint: {context_lifecycle: value}});
    assert.deepEqual(texts(host), ["Context reuse", "No context reuse advice saved yet."]);
    assert.equal(host.children[0].attributes["aria-label"], "Context reuse");
  }
});

test("each recommendation has a human-readable label, reason, and task-specific guidance", () => {
  for (const [recommendation, label] of [["reuse", "Reuse this conversation"], ["fresh", "Fresh context recommended"],
    ["either", "Either context works"]]) {
    const {render, host} = setup();
    render(host, {checkpoint: {context_lifecycle: report(recommendation)}});
    const content = texts(host);
    for (const text of [label, "Useful debugging constraints remain here.", "Related fixes", "Independent review"])
      assert.ok(content.includes(text));
    assert.equal(nodes(host).filter(node => node.tag === "h3").length, 1);
  }
});

test("the panel shows the reuse advice without exposing runtime identifiers", () => {
  const {render, host} = setup();
  render(host, {checkpoint: {id: 123, context_lifecycle: {...report(), assignment_message_id: 456}}});
  const content = texts(host);
  for (const text of ["Related fixes", "Independent review"]) assert.ok(content.includes(text));
  assert.ok(!content.some(text => text.includes("123") || text.includes("456")));
});

test("a retired handover in a stored report is ignored", () => {
  const {render, host} = setup();
  render(host, {checkpoint: {context_lifecycle: {...report(), handover: {confirmed_facts: ["Old contract."]}}}});
  assert.ok(!texts(host).includes("Old contract."));
  assert.equal(nodes(host).filter(node => node.tag === "details").length, 0);
});

test("earlier-turn advice is explicitly distinguished from advice for the current turn", () => {
  for (const stale of [false, true]) {
    const {render, host} = setup();
    render(host, {checkpoint: {context_lifecycle: report()}, checkpoint_stale: stale});
    assert.equal(texts(host).includes("Saved before the current turn. Review before reusing."), stale);
  }
});

test("report strings are displayed as inert text, including malicious markup", () => {
  const {render, host} = setup();
  const text = '<img src=x onerror="alert(1)">';
  render(host, {checkpoint: {context_lifecycle: {...report(), reason: text, reuse_for: [text]}}});
  assert.equal(texts(host).filter(value => value === text).length, 2);
  assert.ok(!nodes(host).some(node => node.tag === "img" || node.tag === "script"));
});

test("empty advice lists do not produce empty sections", () => {
  const {render, host} = setup();
  render(host, {checkpoint: {context_lifecycle: {...report(), reuse_for: [], fresh_for: []}}});
  assert.equal(nodes(host).filter(node => node.tag === "details" || node.tag === "ul").length, 0);
  assert.deepEqual(texts(host), ["Context reuse", "Reuse this conversation", "Useful debugging constraints remain here."]);
});
