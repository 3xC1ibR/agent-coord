"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs/promises");
const path = require("node:path");
const {chromium} = require("../demo/node_modules/playwright");
const fixtures = require("../tests/fixtures/provider_contract/displays.json");

const web = path.resolve(__dirname, "../plugins/agent-coord/scripts/agent_coord/web");
const output = path.resolve(process.argv[2] || "build/provider-displays");
const names = {codex: "Codex", claude: "Claude Code", antigravity: "Antigravity", muse: "Muse Code", kimi: "Kimi"};
const now = Date.UTC(2026, 11, 11, 9);
const providers = Object.entries(fixtures).map(([provider, record]) => ({
  provider, name: names[provider], state: "ready", plan: "Fixture plan", checked_at: now / 1000,
  observed_at: now / 1000, next_refresh_at: now / 1000 + 120,
  windows: [{id: "five_hour", label: "5 hours", used_percent: record.observed_percent, resets_at: now / 1000 + 3600}],
}));

async function verify() {
  await fs.mkdir(output, {recursive: true});
  const browser = await chromium.launch();
  try {
    for (const [name, width, height, colorScheme] of [["desktop", 1180, 820, "dark"], ["mobile", 390, 844, "light"]]) {
      const page = await browser.newPage({viewport: {width, height}, colorScheme, timezoneId: "America/Chicago"});
      await page.clock.install({time: new Date(now)});
      await page.route("**/*", async route => {
        const address = new URL(route.request().url());
        assert.equal(address.origin, "http://fixture.test");
        if (address.pathname === "/api/browser/config") return route.fulfill({json: {token: "fixture"}});
        if (address.pathname === "/api/browser/provider-usage") return route.fulfill({json: {providers}});
        const file = address.pathname === "/usage" ? "provider-usage.html" : path.basename(address.pathname);
        if (!/^[a-z-]+\.(css|js|html)$/.test(file)) return route.abort();
        return route.fulfill({path: path.join(web, file)});
      });
      await page.goto("http://fixture.test/usage");
      for (const provider of providers) {
        const section = page.getByRole("region", {name: provider.name, exact: true});
        await section.getByText("75% remaining", {exact: true}).waitFor();
        assert.equal(await section.getByRole("button").isDisabled(), true);
        assert.equal(await section.locator("time").getAttribute("datetime"), "2026-12-11T10:00:00.000Z");
      }
      assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
      await page.screenshot({path: path.join(output, name + ".png"), fullPage: true});
      await page.close();
    }
  } finally {
    await browser.close();
  }
}
verify().catch(error => { process.exitCode = 1; console.error(error); });
