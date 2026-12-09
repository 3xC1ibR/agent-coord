#!/usr/bin/env node
// Real browser check of the "history couldn't be fully loaded" notice, using the
// real HTTP server and page with disposable fake providers.
//
// A process registered from the command line (the "Stoic Personal Inbox"
// listener) has coordination messages and no transcript: its conversation must
// open with its message cards and no notice. An app conversation whose saved
// transcript cannot be read must still show the notice.
//
// node scripts/validate_history_load_notice.mjs --python /path/to/python3 --output /tmp/history-notice.json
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
const webRoot = resolve(args["web-root"] || `${root}/plugins/agent-coord/scripts/agent_coord/web`);
const output = resolve(args.output || "/tmp/ribbon-history-load-notice.json");
mkdirSync(dirname(output), {recursive: true});
const {chromium} = createRequire(`${root}/demo/package.json`)("playwright");
const NOTICE = "Conversation history couldn’t be fully loaded. Reload to try again.";
const LISTENER = "stoic-personal-inbox-listener";
const report = {webRoot, at: new Date().toISOString(), cases: []};
const env = {...process.env};
for (const key of Object.keys(env)) {
  if (/^(AGENT_COORD_|CODEX_|CLAUDE_CODE_|PYTHONPATH$)/.test(key)) delete env[key];
}
const fixture = spawn(args.python || "python3", ["-B", "-c", `
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1] + '/tests')
import asks_fixture_server as fixture
import agent_coord.ui as ui
import agent_coord.codex_app_server as app_server
from agent_coord.jev_settings import JevSettings
ui._WEB_ROOT = Path(sys.argv[2])
listener = sys.argv[3]
fixture.seed = lambda *args: None
def seed_conversations(store, sessions, clock, directory):
    JevSettings(store.database_path).configure({'action': 'dismiss'})
    store.register(session_id=listener, client='codex', cwd=str(directory), name='Stoic Personal Inbox')
    store.register(session_id='inbox-peer', client='claude', cwd=str(directory), name='Inbox peer')
    store.send_message(sender_session_id=listener, recipient_session_id='inbox-peer', body='New inbox entry for review.')
    store.send_message(sender_session_id='inbox-peer', recipient_session_id=listener, body='Inbox entry handled.')
    unreadable = sessions.create({'name': 'Unreadable saved transcript', 'cwd': str(directory)})['session']['thread_id']
    with sessions.lock:
        sessions.histories.pop(unreadable, None)
    read_history = app_server.read_history
    def failing_read(store, thread_id, **options):
        return None if thread_id == unreadable else read_history(store, thread_id, **options)
    app_server.read_history = failing_read
    return unreadable
fixture.seed_conversations = seed_conversations
sys.argv = ['history-notice-fixture', '--port', '0']
fixture.main()
`, root, webRoot, LISTENER], {cwd: root, env, stdio: ["ignore", "pipe", "pipe"]});
let fixtureLog = "";
fixture.stderr.on("data", data => { fixtureLog += data; });
let browser;
try {
  const {base, unreadable} = await new Promise((resolveReady, reject) => {
    let text = "";
    const timer = setTimeout(() => reject(new Error(`Fixture startup timed out: ${fixtureLog}`)), 30000);
    fixture.once("error", reject);
    fixture.once("exit", code => { clearTimeout(timer); reject(new Error(`Fixture exited ${code}: ${fixtureLog}`)); });
    fixture.stdout.on("data", data => {
      text += data;
      const base = text.match(/Asks fixture: (http:\/\/127\.0\.0\.1:\d+)/)?.[1];
      const unreadable = text.match(/Browser conversation: (\S+)/)?.[1];
      if (base && unreadable) { clearTimeout(timer); resolveReady({base, unreadable}); }
    });
  });
  browser = await chromium.launch({headless: true, ...(args.executable ? {executablePath: args.executable} : {})});
  const open = async (name, thread) => {
    const context = await browser.newContext({viewport: {width: 1440, height: 900}});
    const page = await context.newPage();
    const result = {name, thread, errors: []};
    report.cases.push(result);
    page.setDefaultTimeout(10000);
    page.on("pageerror", error => result.errors.push(String(error)));
    const opened = page.waitForResponse(response =>
      response.url().includes(`/api/browser/conversations/${encodeURIComponent(thread)}/open`));
    await page.goto(`${base}/#${encodeURIComponent(thread)}`, {waitUntil: "commit"});
    result.open = (await (await opened).json()).thread;
    await page.waitForFunction(id => typeof state !== "undefined" && state.selected === id &&
      state.detail?.work_thread?.thread_id === id && !document.querySelector("#conversation").hidden &&
      document.querySelector("#timeline").childNodes.length > 0, thread, {polling: 20});
    result.timeline = await page.locator("#timeline").evaluate(timeline => ({
      notices: [...timeline.querySelectorAll('p[role="status"]')].map(node => node.textContent),
      cards: [...timeline.querySelectorAll("article.agent-message")].map(node => node.textContent),
      text: timeline.innerText,
    }));
    result.screenshot = output.replace(/\.json$/, "") + `-${name}.png`;
    await page.screenshot({path: result.screenshot});
    await context.close();
    return result;
  };

  const listener = await open("registered-process", LISTENER);
  assert.equal(listener.open.historyUnavailable, false, "no transcript existed, so no read failed");
  assert.equal(listener.timeline.cards.length, 2, "both coordination message cards are shown");
  assert.ok(listener.timeline.cards.some(text => text.includes("New inbox entry for review.")));
  assert.ok(listener.timeline.cards.some(text => text.includes("Inbox entry handled.")));
  assert.deepEqual(listener.timeline.notices, [], "no status notice above the message cards");
  assert.ok(!listener.timeline.text.includes("couldn’t be fully loaded"), "no history failure notice");
  assert.deepEqual(listener.errors, []);

  const failed = await open("unreadable-transcript", unreadable);
  assert.equal(failed.open.historyUnavailable, true, "the saved transcript of an app conversation could not be read");
  assert.deepEqual(failed.timeline.notices, [NOTICE], "a failed read is still reported");
  assert.deepEqual(failed.errors, []);
  report.result = "passed";
} catch (error) {
  report.result = "failed";
  report.error = String(error?.stack || error);
  process.exitCode = 1;
} finally {
  await browser?.close();
  fixture.removeAllListeners("exit");
  fixture.kill("SIGINT");
  writeFileSync(output, JSON.stringify(report, null, 2) + "\n");
  console.log(JSON.stringify({result: report.result, error: report.error, output,
    cases: report.cases.map(({name, open, timeline, screenshot}) =>
      ({name, historyUnavailable: open?.historyUnavailable, notices: timeline?.notices, cards: timeline?.cards?.length, screenshot}))}, null, 2));
}
