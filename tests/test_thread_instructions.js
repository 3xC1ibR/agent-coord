"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const ThreadInstructions = require("../plugins/agent-coord/scripts/agent_coord/web/thread-instructions.js");

const roles = (overrides = {}) => ({client: "claude", supports_system_instructions: true, supports_primary_agent: true,
  maximum_bytes: 32768, primary_agents: [{name: "reviewer"}], rule_files: [], summary: "", primary_agent_note: "", ...overrides});

test("selections are normalized and blank values mean a standard thread", () => {
  assert.deepEqual(ThreadInstructions.normalized({system_instructions: "  Review.  ", primary_agent: " "}), {system_instructions: "Review."});
  assert.deepEqual(ThreadInstructions.normalized(null), {});
  assert.equal(ThreadInstructions.label({}), "Instructions…");
  assert.equal(ThreadInstructions.label({system_instructions: "Review."}), "Custom instructions");
  assert.equal(ThreadInstructions.label({primary_agent: "reviewer"}), "Agent: reviewer");
  assert.equal(ThreadInstructions.label({primary_agent: "reviewer", system_instructions: "x"}), "reviewer + instructions");
  assert.equal(ThreadInstructions.label({system_instructions: "x"}, "Not supported"), "Instructions unavailable");
});

test("switching to an incompatible provider or folder is reported, never dropped", () => {
  const binding = {system_instructions: "Review.", primary_agent: "reviewer"};
  assert.equal(ThreadInstructions.problem(binding, roles()), null);
  assert.match(ThreadInstructions.problem(binding, roles({client: "kimi", supports_system_instructions: false, supports_primary_agent: false})),
    /^Kimi Code can't use thread instructions/);
  assert.match(ThreadInstructions.problem({primary_agent: "reviewer"}, roles({client: "codex", supports_primary_agent: false})),
    /^Codex can't use a primary agent/);
  assert.match(ThreadInstructions.problem({primary_agent: "reviewer"}, roles({primary_agents: []})), /No agent named reviewer/);
  assert.match(ThreadInstructions.problem({system_instructions: "é".repeat(20000)}, roles()), /too long/);
});

test("a pinned thread's label never includes its instruction text", () => {
  assert.equal(ThreadInstructions.pinnedLabel({has_system_instructions: true, primary_agent: null}), "Custom instructions");
  assert.equal(ThreadInstructions.pinnedLabel({has_system_instructions: false, primary_agent: "auditor"}), "Agent: auditor");
  assert.equal(ThreadInstructions.pinnedLabel(null), "");
});

test("roles are cached per provider and folder and require a current backend", async () => {
  const requests = [];
  const view = new ThreadInstructions({document: {}, api: async path => { requests.push(path); return roles(); }});
  await view.roles("claude", "/work"); await view.roles("claude", "/work");
  assert.deepEqual(requests, ["roles?client=claude&cwd=%2Fwork"]);
  const older = new ThreadInstructions({document: {}, api: async () => ({data: []})});
  await assert.rejects(older.roles("codex", "/work"), /Update Ribbon Field/);
  const draft = {session: {client: "claude", cwd: "/work"}, binding: {primary_agent: "missing"}};
  assert.match(await view.check(draft), /No agent named missing/);
  assert.equal(await view.check({session: {client: "claude"}, binding: {}}), null);
});
