"use strict";
const {test} = require("node:test"), assert = require("node:assert/strict");
const {structuredAskForm} = require("../plugins/agent-coord/scripts/agent_coord/web/asks.js");
const {makeDocument} = require("./web_dom_stub.js");
test("compact scales toggle and clear; a wide scale has one slider and preserves unset", () => {
  const document = makeDocument([]), values = {};
  const form = structuredAskForm(document, [
    {id: "energy", type: "rating", min: 1, max: 10},
    {id: "percent", type: "rating", min: 0, max: 100, unit: "%"},
    {id: "dose", type: "number", default: 50, unit: "mg"},
    {id: "food", type: "boolean"}], values);
  assert.equal(form.controls.filter(input => input.type === "range").length, 1);
  assert.equal(form.controls.filter(input => input.type === "button").length, 13);
  assert.deepEqual(values, {energy: null, percent: null, dose: 50, food: null});
  const seven = form.controls.find(input => input.textContent === "7");
  seven.onclick(); assert.equal(values.energy, 7); assert.equal(seven.getAttribute("aria-pressed"), "true");
  seven.onclick(); assert.equal(values.energy, null);
  const slider = form.controls.find(input => input.type === "range");
  slider.value = "75"; slider.oninput(); assert.equal(values.percent, 75);
  form.controls.find(input => input.textContent === "Clear").onclick(); assert.equal(values.percent, null);
  form.controls.find(input => input.textContent === "No").onclick(); assert.equal(values.food, false);
  assert.equal(form.validate(), true);
});
test("required fields fail visibly without dropping zero or false", () => {
  const form = structuredAskForm(makeDocument([]), [
    {id: "text", type: "text", required: true}, {id: "flag", type: "boolean", required: true},
    {id: "count", type: "number", required: true, min: 0}], {text: "", flag: false, count: 0});
  assert.equal(form.validate(), false);
  form.values.text = "Filled"; assert.equal(form.validate(), true);
});

test("ratings without a complete range retain an unrestricted numeric input", () => {
  const form = structuredAskForm(makeDocument([]), [{id: "score", type: "rating"}], {});
  const input = form.controls.find(control => control.type === "number");
  assert.ok(input); assert.equal(form.controls.some(control => control.type === "range"), false);
  input.value = "25"; input.oninput(); assert.equal(form.values.score, 25);
  assert.equal(form.validate(), true);
});
