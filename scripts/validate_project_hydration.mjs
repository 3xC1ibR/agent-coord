#!/usr/bin/env node
// Reproduce standalone project hydration with real bundled assets and isolated storage.
import assert from "node:assert/strict";
import {spawn} from "node:child_process";
import {mkdirSync, writeFileSync} from "node:fs";
import {createRequire} from "node:module";
import {dirname, resolve} from "node:path";
import {fileURLToPath} from "node:url";
const root = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const args = Object.fromEntries(process.argv.slice(2).reduce((pairs, value, index, all) => {
  if (value.startsWith("--")) pairs.push([value.slice(2), all[index + 1]]);
  return pairs;
}, []));
const output = resolve(args.output || `${root}/build/project-hydration/report.json`);
const webRoot = resolve(args["web-root"] || `${root}/plugins/agent-coord/scripts/agent_coord/web`);
const baseline = args.baseline === "true";
const {chromium, webkit} = createRequire(`${root}/demo/package.json`)(args["playwright-module"] || "playwright");
const env = {...process.env};
for (const key of Object.keys(env)) if (/^(AGENT_COORD_|CODEX_|CLAUDE_CODE_|PYTHONPATH$)/.test(key)) delete env[key];
mkdirSync(dirname(output), {recursive: true});
const fixture = spawn(args.python || "python3", ["-B", "-c", `
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1] + '/tests')
import asks_fixture_server as fixture
import agent_coord.ui as ui
from agent_coord.jev_settings import JevSettings
ui._WEB_ROOT = Path(sys.argv[2])
fixture.seed = lambda *args: None
def seed_conversations(store, sessions, clock, directory):
    JevSettings(store.database_path).configure({'action': 'dismiss'})
    for name in ('Compiler', 'Planner'):
        path = directory / name
        path.mkdir()
        store.register(session_id=name.lower(), client='claude', cwd=str(path), name=name + ' verification')
        store.threads.checkpoint(name.lower(), {'phase': 'investigation', 'summary': 'Verify project selection and retain visible work.'})
    return 'compiler'
fixture.seed_conversations = seed_conversations
fixture.PERMITTED_POSTS += ('/api/browser/threads/', '/api/browser/activity/events', '/api/browser/desktop-projects')
fixture.PERMITTED_MESSAGES += ('/prewarm',)
sys.argv = ['project-fixture', '--port', '0']
fixture.main()
`, root, webRoot], {cwd: root, env, stdio: ["ignore", "pipe", "pipe"]});
const report = {webRoot, baseline, engine: args.engine || "chromium", cases: []};
let browser, fixtureLog = "";
fixture.stderr.on("data", data => { fixtureLog += data; });
try {
  const base = await new Promise((ready, reject) => {
    let log = "";
    const timer = setTimeout(() => reject(Error(`Fixture timeout: ${fixtureLog}`)), 30000);
    fixture.once("error", reject);
    fixture.once("exit", code => { clearTimeout(timer); reject(Error(`Fixture exited ${code}: ${fixtureLog}`)); });
    fixture.stdout.on("data", data => {
      log += data;
      const url = log.match(/Asks fixture: (http:\/\/127\.0\.0\.1:\d+)/)?.[1];
      if (url) { clearTimeout(timer); ready(url); }
    });
  });
  browser = await (report.engine === "webkit" ? webkit : chromium).launch({headless: true});
  for (const width of [390, 1440]) for (const colorScheme of ["light", "dark"]) {
    for (const scenario of args.cases ? args.cases.split(",") : baseline ? ["isolated"] : ["isolated", "desktop-shared", "saved-closed", "first-run", "local-browser", "unavailable-storage", "legacy-empty", "direct-thread", "empty-history", "inbox-sections"]) {
      const remote = scenario !== "local-browser";
      const context = await browser.newContext({viewport: {width, height: 900}, colorScheme,
        isMobile: width === 390, hasTouch: width === 390});
      const page = await context.newPage(), result = {width, colorScheme, scenario, errors: [], navigationErrors: []};
      let reloading = false;
      report.cases.push(result);
      page.on("pageerror", error => {
        // WebKit reports aborted reads from the outgoing document during reload.
        // Keep the evidence without treating that navigation cancellation as a startup failure.
        const cancelledRead = reloading && report.engine === "webkit" && /Fetch API cannot load .* due to access control checks/.test(String(error));
        (cancelledRead ? result.navigationErrors : result.errors).push(String(error));
      });
      try {
        await page.addInitScript(({scenario}) => {
          const key = "agent-coord.folder.browser:";
          if (scenario === "saved-closed") localStorage.setItem(key, JSON.stringify({projects: [], active: "", closed: true}));
          if (scenario === "legacy-empty" && !sessionStorage.getItem("hydration-seeded")) localStorage.setItem(key, JSON.stringify({projects: [], active: ""}));
          if (scenario === "unavailable-storage") {
            Storage.prototype.getItem = () => null;
            Storage.prototype.setItem = () => { throw Error("Storage unavailable"); };
          }
          try { sessionStorage.setItem("hydration-seeded", "1"); } catch {}
          const matchMedia = window.matchMedia.bind(window);
          window.matchMedia = query => query === "(display-mode: standalone)" ? {matches: true, addEventListener() {}} : matchMedia(query);
        }, {scenario});
        let directory;
        await page.route("**/api/browser/config", async route => {
          const response = await route.fetch(), config = await response.json();
          directory = config.workspaceRoot;
          await route.fulfill({response, json: {...config, workspaceRoot: null, remote}});
        });
        await page.route("**/api/browser/desktop-projects", async route => {
          await route.fulfill({json: scenario === "desktop-shared" || scenario === "saved-closed" ?
            {projects: [`${directory}/Compiler`, `${directory}/Planner`], active: `${directory}/Planner`} : {projects: [], active: ""}});
        });
        if (scenario === "first-run") await page.route("**/api/browser/threads?*", route => route.fulfill({json: {data: []}}));
        if (scenario === "direct-thread") await page.route("**/api/browser/threads?*", async route => {
          await new Promise(done => setTimeout(done, 500));
          const headers = {...route.request().headers()};
          delete headers["if-none-match"];
          const response = await route.fetch({headers});
          const inventory = await response.json();
          inventory.data.sort((a, b) => a.thread_id === "compiler" ? -1 : b.thread_id === "compiler" ? 1 : 0);
          await route.fulfill({response, json: inventory});
        });
        await page.goto(base + (scenario === "direct-thread" ? "/#planner" : ""), {waitUntil: "domcontentloaded"});
        await page.waitForFunction(() => typeof state !== "undefined" && state.dispatchReady && state.inventoryRevision > 0);
        if (scenario === "direct-thread") await page.waitForFunction(() => state.selected === "planner" && state.projectCwd.endsWith("/Planner"));
        if (scenario === "empty-history") await page.evaluate(async () => {
          await navigation.restore({directory: "", viewId: "all", filters: {}, group_by: "phase"});
        });
        if (scenario === "inbox-sections") await page.evaluate(() => {
          const cwd = state.projectCwd, now = Date.now() / 1000;
          const thread = (id, fields = {}) => ({thread_id: id, title: id, client: "claude", project_cwd: cwd,
            cwd, attention: "now", status: "idle", response_state: "available", created_at: now,
            checkpoint: {id: 1, phase: "investigation", summary: "Verify Inbox section order."}, ...fields});
          state.sessions = [thread("Pinned work", {pinned: true}), thread("Needs a decision", {open_ask: {id: 1, question: "Which project?"}}),
            thread("Working", {status: "running", response_state: "working"}), thread("Idle work"), thread("Quiet work", {quiet: true})];
          state.viewThreads = state.sessions;
          state.inventoryRevision++;
          renderList();
        });
        result.state = await page.evaluate(() => ({project: state.projectCwd, selected: state.folders.selected?.cwd || "",
          projects: state.folders.snapshot().projects, viewProject: savedViews.cwd,
          breadcrumb: document.querySelector("#back-home").textContent,
          mobileProject: document.querySelector("#mobile-project").value,
          welcome: !document.querySelector("#folder-welcome").hidden,
          sections: [...document.querySelectorAll("#thread-list-overview .tl-section")].map(section => section.dataset.section),
          visibleThreads: document.querySelectorAll("#thread-list-overview [data-action=\"open\"]").length}));
        if (scenario !== "first-run" && scenario !== "direct-thread") assert.ok(result.state.visibleThreads > 0, "fixture threads must render");
        if (!baseline && scenario === "inbox-sections") assert.deepEqual(result.state.sections, ["pinned", "attention", "working", "idle", "quiet"]);
        if (!baseline && scenario === "isolated") assert.deepEqual(result.state.sections, ["idle"]);
        if (!baseline && scenario === "first-run") assert.deepEqual(result.state.sections, []);
        const empty = baseline || ["saved-closed", "first-run"].includes(scenario);
        assert.equal(result.state.welcome, empty);
        assert.equal(Boolean(result.state.selected), !empty);
        assert.equal(result.state.project, result.state.selected);
        assert.equal(result.state.viewProject, result.state.selected);
        result.screenshot = output.replace(/\.json$/, `-${scenario}-${width}-${colorScheme}.png`);
        await page.screenshot({path: result.screenshot});
        if (!empty) {
          assert.equal(result.state.mobileProject, result.state.selected);
          assert.notEqual(result.state.breadcrumb, "Open project");
          if (scenario !== "direct-thread") assert.ok(result.state.visibleThreads > 0);
          if (scenario === "direct-thread") {
            assert.ok(result.state.project.endsWith("/Planner"));
            assert.equal(await page.evaluate(() => state.threadTabs.items.some(item => item.thread_id === "planner")), true);
          }
          // Closing every project stays authoritative through refresh and reload.
          await page.evaluate(async () => {
            for (const project of [...state.folders.projects]) await state.projectTabs.close(project.cwd);
            await refreshList();
          });
          assert.equal(await page.evaluate(() => state.folders.selected), null);
          if (!["unavailable-storage", "direct-thread"].includes(scenario)) {
            // Stop the init script from reseeding this relaunch.
            reloading = true;
            await page.reload({waitUntil: "domcontentloaded"});
            await page.waitForFunction(() => state.dispatchReady && state.inventoryRevision > 0);
            assert.equal(await page.evaluate(() => state.folders.selected), null);
            reloading = false;
          }
        }
        assert.deepEqual(result.errors, []);
        result.passed = true;
      } catch (error) {
        result.failure = String(error); result.passed = false;
        result.observed = await page.evaluate(() => ({project: state?.projectCwd, selected: state?.selected,
          folders: state?.folders?.snapshot(), ready: state?.dispatchReady, error: document.querySelector("#error")?.textContent})).catch(() => null);
        result.screenshot = output.replace(/\.json$/, `-${scenario}-${width}-${colorScheme}-failed.png`);
        await page.screenshot({path: result.screenshot}).catch(() => {});
      } finally { await page.unrouteAll({behavior: "ignoreErrors"}); await context.close(); }
      console.log(JSON.stringify({width, colorScheme, scenario, passed: result.passed, failure: result.failure}));
    }
  }
} catch (error) { report.failure = String(error); }
finally {
  await browser?.close();
  fixture.kill("SIGINT");
  await new Promise(done => { if (fixture.exitCode !== null) done(); else fixture.once("exit", done); });
  report.passed = !report.failure && report.cases.length > 0 && report.cases.every(item => item.passed);
  writeFileSync(output, JSON.stringify(report, null, 2) + "\n");
}
if (!report.passed) { console.error(report.failure || "Project hydration verification failed"); process.exitCode = 1; }
