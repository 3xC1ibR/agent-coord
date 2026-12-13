#!/usr/bin/env node
// Exercises the Inspector in the real app with a disposable HTTP and SSE fixture.
import assert from "node:assert/strict";
import {spawn} from "node:child_process";
import {mkdir, writeFile} from "node:fs/promises";
import {createRequire} from "node:module";
import {join, resolve} from "node:path";
import {fileURLToPath} from "node:url";

const root = fileURLToPath(new URL("../", import.meta.url));
const [python = "python3", destination = "/tmp/ribbon-asks-inspector-verification", moduleName = "playwright"] = process.argv.slice(2);
const output = resolve(destination);
const {chromium, webkit, devices} = createRequire(new URL("../demo/package.json", import.meta.url))(moduleName);
const env = Object.fromEntries(Object.entries(process.env).filter(([name]) =>
  !/^(AGENT_COORD_|CODEX_|CLAUDE_CODE_|PYTHONPATH$|PYTHONHOME$)/.test(name)));
const cases = [
  {engine: "chromium", name: "desktop-light", viewport: {width: 1440, height: 900}, colorScheme: "light"},
  {engine: "chromium", name: "desktop-dark", viewport: {width: 1440, height: 900}, colorScheme: "dark"},
  {engine: "chromium", name: "iphone-light", device: "iPhone 13", viewport: {width: 390, height: 844}, colorScheme: "light"},
  {engine: "chromium", name: "iphone-dark", device: "iPhone 13", viewport: {width: 390, height: 844}, colorScheme: "dark"},
  {engine: "webkit", name: "ipad-light", device: "iPad (gen 7)", viewport: {width: 810, height: 1080}, colorScheme: "light"},
  {engine: "webkit", name: "desktop-webkit-dark", viewport: {width: 1440, height: 900}, colorScheme: "dark"},
  {engine: "webkit", name: "iphone-webkit-dark", device: "iPhone 13", viewport: {width: 390, height: 844}, colorScheme: "dark"},
];

function startFixture() {
  const fixture = spawn(python, ["-u", "-B", "-c", `
import sys
sys.path.insert(0, 'tests')
import asks_fixture_server as fixture
from agent_coord.jev_settings import JevSettings
seed_conversations = fixture.seed_conversations
def seed(store, sessions, clock, root):
    thread = seed_conversations(store, sessions, clock, root)
    JevSettings(store.database_path).configure({'action': 'dismiss'})
    store.asks.create(thread, "Choose the pilot region", options=["West (recommended)", "East"], blocking=False,
                      context="West has a prepared test account. East has broader coverage.",
                      link="https://example.test/status/reports/pilot")
    return thread
fixture.seed_conversations = seed
fixture.PERMITTED_POSTS += ("/api/browser/session-defaults", "/api/browser/sessions/thread-1/prewarm",
                            "/api/browser/activity/events", "/api/browser/diagnostics/errors")
sys.argv = ['asks-inspector-fixture', '--port', '0']
fixture.main()
`], {cwd: root, env, stdio: ["ignore", "pipe", "pipe"]});
  let stdout = "", stderr = "";
  fixture.stderr.on("data", data => { stderr += data; });
  const ready = new Promise((fulfill, reject) => {
    const timeout = setTimeout(() => reject(new Error(`Could not start ask fixture: ${stderr}`)), 15000);
    fixture.once("error", error => { clearTimeout(timeout); reject(error); });
    fixture.once("exit", code => { clearTimeout(timeout); reject(new Error(`Fixture exited ${code}: ${stderr}`)); });
    fixture.stdout.on("data", data => {
      stdout += data;
      const base = stdout.match(/Asks fixture: (http:\/\/127\.0\.0\.1:\d+\/)/)?.[1];
      const thread = stdout.match(/Browser conversation: (\S+)/)?.[1];
      if (base && thread) { clearTimeout(timeout); fulfill({base, thread}); }
    });
  });
  return {ready, stop: () => fixture.kill("SIGINT")};
}

async function verify(browser, specification) {
  const {device, name, viewport, colorScheme} = specification;
  const profile = device ? devices[device] : {};
  const fixture = startFixture();
  let context;
  const result = {name, viewport, colorScheme, errors: [], measurements: []};
  try {
    const {base, thread} = await fixture.ready;
    context = await browser.newContext({...profile, viewport, colorScheme, deviceScaleFactor: 1, reducedMotion: "reduce"});
    const page = await context.newPage();
    page.setDefaultTimeout(10000);
    page.on("console", message => { if (message.type() === "error") result.errors.push([message.text(), message.location().url].filter(Boolean).join(" ")); });
    page.on("pageerror", error => result.errors.push(String(error)));
    await page.goto(base + "#" + thread);
    const toggle = page.locator("#thread-asks-toggle");
    const dialog = page.locator("#thread-asks");
    const row = dialog.locator(".ask-row");
    const button = (label, exact = true) => dialog.getByRole("button", {name: label, exact});
    const marker = title => page.locator("#timeline").getByRole("button", {name: title});
    const composer = page.locator("#message");
    const note = dialog.locator(".ask-note");
    const title = async text => {
      await page.waitForFunction(expected => document.querySelector("#thread-asks .ask-title")?.textContent === expected, text);
    };
    const measure = async (stage, modal) => {
      const dimensions = await page.evaluate(() => {
        const d = document.getElementById("thread-asks"), main = document.querySelector(".conversation-main");
        const body = d.querySelector(".ask-inspector-body");
        const {left, right, top, bottom} = d.getBoundingClientRect();
        return {width: innerWidth, height: innerHeight, left, right, top, bottom,
          documentOverflow: document.documentElement.scrollWidth - innerWidth,
          conversationOverflow: main.scrollWidth - main.clientWidth,
          inspectorOverflow: d.scrollWidth - d.clientWidth, bodyOverflow: body ? body.scrollWidth - body.clientWidth : 0,
          composerRight: main.getBoundingClientRect().right, modal: d.matches(":modal")};
      });
      result.measurements.push({stage, ...dimensions});
      assert.ok(dimensions.documentOverflow <= 0 && dimensions.conversationOverflow <= 0 &&
        dimensions.inspectorOverflow <= 0 && dimensions.bodyOverflow <= 0, JSON.stringify(dimensions));
      if (modal == null) return;
      assert.equal(dimensions.modal, modal);
      if (modal) {
        assert.equal(dimensions.left, 0);
        assert.equal(dimensions.right, dimensions.width);
        assert.equal(dimensions.bottom, dimensions.height);
        assert.ok(dimensions.top > 0);
      } else {
        assert.ok(Math.abs(dimensions.left - dimensions.composerRight) < 1);
        assert.ok(dimensions.right <= dimensions.width);
      }
    };
    await toggle.waitFor();
    await composer.fill("Conversation draft retained");
    await page.waitForFunction(() => window.agentCoordEventsConnected === true);
    await page.waitForFunction(theme => document.documentElement.dataset.theme === theme, colorScheme);
    assert.equal(await dialog.isVisible(), false);
    assert.equal(await toggle.locator(".asks-count").textContent(), "3");
    await measure("closed");
    await page.screenshot({path: join(output, `after-${name}-closed.png`)});

    await marker("Blocking ask: Which plan should the pricing page lead with?").click();
    await title("Which plan should the pricing page lead with?");
    await measure("opened", Boolean(device));
    assert.equal(await button("Answer").isDisabled(), true);
    await button("Annual").press("Space");
    assert.equal(await button("Annual").getAttribute("aria-pressed"), "true");
    await note.fill("First only for new accounts");
    if (!device) {
      await composer.fill("Conversation draft while Inspector is open");
      await composer.press("Escape");
      await dialog.waitFor({state: "hidden"});
      await toggle.click();
    } else {
      // Native modal semantics keep the background composer outside the focus order.
      // Focus can move without changing the selected option.
      await button("Both, side by side").focus();
      assert.equal(await dialog.evaluate(d => d.contains(document.activeElement)), true);
      assert.equal(await button("Annual").getAttribute("aria-pressed"), "true");
    }
    await title("Which plan should the pricing page lead with?");
    assert.equal(await note.inputValue(), "First only for new accounts");
    await page.screenshot({path: join(output, `after-${name}-selected.png`)});
    if (!device) {
      await page.setViewportSize({width: 800, height: 844});
      await page.waitForFunction(() => document.querySelector("#thread-asks").matches(":modal"));
      await measure("resized-narrow", true);
      await page.setViewportSize(viewport);
      await page.waitForFunction(() => !document.querySelector("#thread-asks").matches(":modal"));
      await measure("resized-wide", false);
      assert.equal(await note.inputValue(), "First only for new accounts");
      assert.equal(await button("Annual").getAttribute("aria-pressed"), "true");
    }
    await button("Answer").click();
    await title("Provide a Stripe test key for the checkout preview");
    assert.equal(await toggle.locator(".asks-count").textContent(), "2");
    await button("More options for this ask").click();
    await button(/^Snooze:/, false).click();
    await button("In 1 hour").click();
    await title("Choose the pilot region");
    assert.equal(await dialog.getByRole("link", {name: "Open Status report"}).count(), 1);
    assert.equal(await dialog.getByText("Recommended", {exact: true}).count(), 1);

    // A second client acts over HTTP; this page sees the event without a reload.
    const session = await context.request.get(base + "api/browser/config");
    const {token} = await session.json();
    const log = await context.request.get(base + "api/browser/asks?status=resolved", {headers: {"X-Agent-Coord-Token": token}});
    const receipt = (await log.json()).data.find(item => item.question === "Which plan should the pricing page lead with?");
    assert.equal(receipt.answer, "Annual");
    assert.equal(receipt.note, "First only for new accounts");
    const asks = await context.request.get(base + "api/browser/asks", {headers: {"X-Agent-Coord-Token": token}});
    const snoozed = (await asks.json()).data.find(item => item.question.startsWith("Provide a Stripe test key"));
    assert.ok(snoozed.snoozed_until);
    const unsnooze = await context.request.post(base + `api/browser/asks/${snoozed.id}/snooze`, {
      headers: {"X-Agent-Coord-Token": token}, data: {until: null},
    });
    assert.ok(unsnooze.ok(), await unsnooze.text());
    await page.waitForFunction(() => document.querySelector("#thread-asks-count")?.textContent === "2");
    await title("Choose the pilot region");
    await button("More options for this ask").click();
    await page.keyboard.press("Escape");
    assert.equal(await dialog.isVisible(), true);
    await button("More options for this ask").click();
    await button("Dismiss").click();
    await row.getByText("Dismissed", {exact: true}).waitFor();
    await button(/^Undo dismissal:/, false).click();
    await title("Choose the pilot region");
    await dialog.locator(".ask-note").fill("Neither, use the pilot sandbox");
    await button("Answer").click();
    await title("Provide a Stripe test key for the checkout preview");
    await page.keyboard.press("Escape");
    await dialog.waitFor({state: "hidden"});
    await toggle.click();
    await button("Close asks").click();
    assert.equal(await toggle.evaluate(node => node === document.activeElement), true);
    assert.match(await composer.inputValue(), /^Conversation draft/);
    await measure("finished");
    assert.deepEqual(result.errors, []);
    result.passed = true;
  } catch (error) {
    result.error = String(error.stack || error);
  } finally {
    try { await context?.close(); } finally { fixture.stop(); }
  }
  return result;
}

await mkdir(output, {recursive: true});
const results = [];
for (const [name, engine] of Object.entries({chromium, webkit})) {
  const browser = await engine.launch();
  try {
    for (const specification of cases.filter(item => item.engine === name)) {
      const result = await verify(browser, specification);
      results.push(result);
      if (result.passed) console.log(`${specification.name}: passed`);
      else console.error(`${specification.name}: ${result.error}`);
    }
  } finally { await browser.close(); }
}
await writeFile(join(output, "verification.json"), JSON.stringify(results, null, 2) + "\n");
if (results.some(item => !item.passed)) process.exitCode = 1;
