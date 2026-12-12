"use strict";

const {test} = require("node:test");
const assert = require("node:assert/strict");
const {createFrontendRefresh} = require("../plugins/agent-coord/scripts/agent_coord/web/frontend-refresh.js");

function page({version = "original", protectedWork = false, attempts = new Map()} = {}) {
  const view = {protectedWork, reloads: 0, prompt: {visible: false, blocked: false}};
  view.refresh = createFrontendRefresh({
    loadedVersion: version,
    storage: () => ({getItem: key => attempts.get(key), setItem: (key, value) => attempts.set(key, value)}),
    busy: () => view.protectedWork,
    showPrompt: (visible, blocked) => { view.prompt = {visible, blocked}; },
    reload: () => { view.reloads++; },
  });
  return view;
}

test("matching versions and legacy snapshots leave the page alone", () => {
  const view = page();
  view.refresh.observe(undefined);
  view.refresh.observe("original");
  assert.equal(view.reloads, 0);
  assert.equal(view.prompt.visible, false);
});

test("an idle page reloads once for the new version, even across a cached reload", () => {
  const attempts = new Map();
  const view = page({attempts});
  view.refresh.observe("updated");
  view.refresh.observe("updated");
  assert.equal(view.reloads, 1);
  const cached = page({attempts});
  cached.refresh.observe("updated");
  assert.equal(cached.reloads, 0);
  assert.deepEqual(cached.prompt, {visible: true, blocked: false});
  const current = page({attempts, version: "updated"});
  current.refresh.observe("updated");
  assert.equal(current.reloads, 0);
  assert.equal(current.prompt.visible, false);
});

test("a draft, open dialog, or recording protects work until the user can choose Reload", () => {
  const view = page({protectedWork: true});
  view.refresh.observe("updated");
  assert.deepEqual(view.prompt, {visible: true, blocked: true});
  assert.equal(view.refresh.reloadWhenReady(), false);
  assert.equal(view.reloads, 0);
  view.protectedWork = false;
  view.refresh.observe("updated");
  assert.deepEqual(view.prompt, {visible: true, blocked: false});
  assert.equal(view.reloads, 0);
  assert.equal(view.refresh.reloadWhenReady(), true);
  assert.equal(view.reloads, 1);
});

test("a rollback clears a deferred prompt and blocked storage requires manual reload", () => {
  const view = page({attempts: {get() { throw new Error("Storage blocked."); }}});
  view.refresh.observe("updated");
  assert.deepEqual(view.prompt, {visible: true, blocked: false});
  assert.equal(view.reloads, 0);
  view.refresh.observe("original");
  assert.deepEqual(view.prompt, {visible: false, blocked: false});
  assert.equal(view.refresh.reloadWhenReady(), false);
});
