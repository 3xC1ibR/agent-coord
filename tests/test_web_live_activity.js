"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {activity, browserTransport} = require("../plugins/agent-coord/scripts/agent_coord/web/turn-work.js");

test("transport distinguishes loss of network from repeated backend transport failures", () => {
  let online = true;
  const changes = [], transport = browserTransport(status => changes.push(status), () => online);
  transport.received();
  transport.failed();
  assert.equal(transport.status(), "connected");
  transport.failed();
  assert.equal(activity(null, null, 0, transport.status()), "Reconnecting to Ribbon Field…");
  transport.received();
  online = false;
  transport.refresh();
  assert.equal(activity(null, null, 0, transport.status()), "Network offline");
  online = true;
  transport.refresh();
  assert.deepEqual(changes, ["connected", "reconnecting", "connected", "offline", "connected"]);
});

test("provider silence uses turn-scoped output and yields to live tools and jobs", () => {
  const thread = {turn_id: "current", turn_health: {turn_id: "current", provider_output_at: 1000}};
  const label = (now, turn = "current") => activity(thread, turn, now);
  assert.equal(label(1179), "");
  assert.equal(label(1180), "No provider output for 3m");
  assert.equal(label(1240), "No provider output for 4m");
  assert.equal(label(1240, "previous"), "");
  thread.turn_health.tool_active = true;
  assert.equal(label(1240), "Running a tool");
  thread.turn_health.tool_active = false;
  thread.turn_health.job_active = true;
  assert.equal(label(1240), "Running a job");
  thread.turn_health.job_active = false;
  thread.turn_health.provider_output_at = 1240;
  assert.equal(label(1240), "");
});
