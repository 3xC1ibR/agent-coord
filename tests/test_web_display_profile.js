"use strict";
const assert = require("node:assert/strict");
const {test} = require("node:test");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/theme.js"), "utf8");

async function profile(cookie, model, userAgent = "") {
  const root = {dataset: {}, style: {}};
  const document = {cookie, documentElement: root, querySelectorAll: () => [], addEventListener() {}};
  const window = {navigator: {userAgent, userAgentData: {platform: "Android",
    async getHighEntropyValues() { if (!model) throw Error("unavailable"); return {model}; }}},
    matchMedia: () => ({matches: true, addEventListener() {}}), addEventListener() {}};
  vm.runInNewContext(source, {window, document});
  await new Promise(resolve => setImmediate(resolve));
  return [root.dataset.display, root.dataset.theme];
}

test("only known readers and explicit opt-in override the system theme", async () => {
  const reader = ["eink", "light"], normal = [undefined, "dark"];
  assert.deepEqual(await profile("", "Palma2"), reader);
  assert.deepEqual(await profile("", "", "(Linux; Android 13; Palma 2 Build/abc)"), reader);
  assert.deepEqual(await profile("app_reader=1", ""), reader);
  assert.deepEqual(await profile("app_reader=1; app_display=standard", "Palma2"), normal);
  assert.deepEqual(await profile("app_display=eink", "Pixel"), reader);
  assert.deepEqual(await profile("other_app_reader=1", "PalmPhone"), normal);
  assert.deepEqual(await profile("", ""), normal);
});
