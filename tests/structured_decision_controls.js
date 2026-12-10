"use strict";
/* The 17-field structured decision shared by the conversation strip and asks view tests, and the
   steps a user takes to fill it through the rendered controls of the DOM stub. */
const schema = require("./structured_decision_schema.json");

/* Fill every field of `row` through its own control, as the user would. `prefix` is the row's field ID prefix. */
function fillStructuredDecision(row, prefix, fields = schema.fields, values = schema.values) {
  const byId = id => row.all().find(node => node.id === id);
  fields.forEach((field, index) => {
    const value = values[field.id];
    if (field.type === "boolean" || field.type === "rating" && field.max - field.min <= 12) {
      const text = field.type === "boolean" ? (value ? "Yes" : "No") : String(value);
      const choice = row.byTag("button").find(button => button.getAttribute("aria-label") === field.label + ": " + text);
      choice.onclick();
    } else if (field.type === "select") {
      const select = byId(`${prefix}-field-${index}`);
      select.value = String(field.options.indexOf(value));
      select.onchange();
    } else {
      const input = byId(`${prefix}-field-${index}`);
      input.value = String(value);
      input.oninput();
    }
  });
}

/* True when no element between `node` and `root` is hidden. */
function shownWithin(node, root) {
  for (let current = node; current && current !== root; current = current.parent) if (current.hidden) return false;
  return true;
}

module.exports = {schema, fillStructuredDecision, shownWithin};
