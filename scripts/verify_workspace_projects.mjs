#!/usr/bin/env node
// Exercise real Project navigation and assignment in disposable fake-provider servers.
import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {createInterface} from 'node:readline';
import {createRequire} from 'node:module';
import {mkdir, writeFile} from 'node:fs/promises';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
const require = createRequire(import.meta.url), root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const argument = name => {const index = process.argv.indexOf(name); return index < 0 ? null : process.argv[index + 1];};
const playwright = require(argument('--playwright-module') || 'playwright');
const output = path.resolve(argument('--output') || path.join(root, 'build/workspace-project-verification'));
const environment = Object.fromEntries(Object.entries(process.env).filter(([key]) => !/^(AGENT_COORD_|CLAUDE_CODE_|DYLD_|PYTHON|XPC_)/.test(key) && !['CODEX_THREAD_ID', 'VIRTUAL_ENV'].includes(key)));
await mkdir(output, {recursive: true});
const results = [];
for (const engine of ['chromium', 'webkit']) {
  const fixture = spawn(argument('--python') || 'python3', ['tests/workspace_projects_fixture.py'], {cwd: root, env: environment, stdio: ['ignore', 'pipe', 'pipe']});
  let stderr = ''; fixture.stderr.on('data', data => stderr += data);
  const lines = createInterface({input: fixture.stdout});
  let browser;
  try {
    const firstLine = await Promise.race([once(lines, 'line').then(([line]) => line), once(fixture, 'exit').then(() => {throw new Error(stderr || 'Fixture stopped before readiness.');})]);
    const f = JSON.parse(firstLine);
    const config = await (await fetch(f.url + '/api/browser/config')).json();
    const api = async (route, body) => {
      const response = await fetch(f.url + '/api/browser/' + route, body === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json', 'X-Agent-Coord-Token': config.token}, body: JSON.stringify(body)});
      const value = await response.json(); assert.ok(response.ok, JSON.stringify(value)); return value;
    };
    browser = await playwright[engine].launch({headless: true});
    const page = await browser.newPage({viewport: {width: 1400, height: 950}}), errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.addInitScript(({root, holdco}) => localStorage.setItem('agent-coord.folder.browser:', JSON.stringify({workspaceProjectsVersion: 1, projects: [{cwd: root}, {cwd: holdco}], active: root})), f);
    await page.goto(f.url + '/?directory=' + encodeURIComponent(f.root), {waitUntil: 'domcontentloaded'});
    await page.locator('#thread-list-overview [data-thread="thread-1"]').first().waitFor();
    await page.getByRole('button', {name: 'Skip for now', exact: true}).click();
    assert.equal(await page.locator('#thread-list-overview [data-thread="thread-2"]').count(), 0);
    assert.equal(await page.locator('#thread-list-overview [data-thread="thread-3"]').count(), 0);
    const family = f.threads['Project family'], outsideAgent = f.threads['Other Project agent'];
    const familyControl = page.locator(`#thread-list-overview .tl-agents[data-thread="${family}"]`);
    assert.match(await familyControl.innerText(), /^1 agent/);
    assert.equal(await page.locator(`#thread-list-overview .tl-row[data-thread="${outsideAgent}"]`).count(), 0);
    assert.equal(await page.locator(`#sessions [data-action="agents"][data-thread="${family}"]`).innerText(), '1 agent');
    await page.screenshot({path: path.join(output, engine + '-family-count-desktop.png')});
    await familyControl.click();
    await page.locator('#agent-tree-panel .agent-tree-summary').filter({hasText: /^1 agent$/}).waitFor();
    await page.locator('#conversation-tabs .overview-tab [role="tab"]').click();
    const choose = async cwd => {
      if (await page.locator('#mobile-project').isVisible()) await page.locator('#mobile-project').selectOption(cwd);
      else await page.locator('#view-tabs button.view-tab').filter({has: page.locator('span.view-tab-name', {hasText: cwd === f.root ? /^projects$/ : /^HoldCo$/})}).click();
    };
    await page.screenshot({path: path.join(output, engine + '-projects-desktop.png')});
    await choose(f.holdco);
    await page.locator('#thread-list-overview [data-thread="thread-3"]').first().waitFor();
    assert.equal(await page.locator('#thread-list-overview [data-thread="thread-1"]').count(), 0);
    await page.screenshot({path: path.join(output, engine + '-holdco-desktop.png')});
    // The row menu changes only the foreign key, even for an arbitrary cwd.
    await page.locator('#thread-list-overview [data-thread="thread-3"]').first().hover();
    await page.getByRole('button', {name: 'Thread options · HoldCo arbitrary directory', exact: true}).click();
    await page.getByRole('menuitem', {name: 'Move to project…', exact: true}).click();
    await page.locator('#workspace-project-choice').selectOption(f.projects.id);
    assert.equal(await page.locator('#workspace-project-thread').innerText(), 'HoldCo arbitrary directory');
    await page.screenshot({path: path.join(output, engine + '-move-desktop.png')});
    await page.locator('#save-workspace-project').click();
    await page.locator('#workspace-project-dialog').waitFor({state: 'hidden'});
    let moved = await api('threads/thread-3');
    assert.equal(moved.workspace_project_id, f.projects.id);
    assert.equal(moved.cwd, f.outside); assert.equal(moved.project_id, f.group.id);
    await choose(f.root);
    await page.locator('#thread-list-overview [data-thread="thread-3"]').first().waitFor();
    await api('sessions/thread-3/messages', {message: 'Continue the campaign.'});
    await page.setViewportSize({width: 390, height: 844});
    await page.locator('#thread-list-overview [data-thread="thread-3"]').first().hover();
    await page.getByRole('button', {name: 'Thread options · HoldCo arbitrary directory', exact: true}).click();
    await page.getByRole('menuitem', {name: 'Move to project…', exact: true}).click();
    await page.locator('#workspace-project-choice').selectOption(f.campaign.id);
    assert.ok((await page.locator('#workspace-project-choice').boundingBox()).height >= 44);
    await page.screenshot({path: path.join(output, engine + '-move-mobile.png')});
    await page.locator('#save-workspace-project').click();
    await page.locator('#workspace-project-dialog').waitFor({state: 'hidden'});
    moved = await api('threads/thread-3');
    assert.equal(moved.workspace_project_id, f.campaign.id); assert.equal(moved.cwd, f.outside);
    assert.equal(Boolean(moved.turn_active), true); assert.equal(moved.project_id, f.group.id);
    await choose(f.holdco);
    assert.ok((await page.locator('#mobile-project').boundingBox()).height >= 44);
    await page.locator('#thread-list-overview [data-thread="thread-3"]').first().waitFor();
    await page.screenshot({path: path.join(output, engine + '-holdco-mobile.png')});
    // The conversation header exposes the same action while its provider is running.
    await page.locator('#thread-list-overview .tl-open[data-thread="thread-3"]').click();
    await page.locator('#conversation:not([hidden])').waitFor();
    await page.locator('#mobile-chat-actions').click();
    await page.locator('#assign-workspace-project').click();
    await page.locator('#workspace-project-choice').selectOption(f.projects.id);
    await page.locator('#save-workspace-project').click();
    await page.locator('#workspace-project-dialog').waitFor({state: 'hidden'});
    assert.equal((await api('threads/thread-3')).workspace_project_id, f.projects.id);
    // An explicit creation uses the Project default, and an override stays there.
    const created = await api('sessions', {workspace_project_id: f.campaign.id, cwd: f.outside, name: 'Project creation'});
    const newThread = await api('threads/' + created.session.thread_id);
    assert.equal(newThread.workspace_project_id, f.campaign.id); assert.equal(newThread.cwd, f.outside);
    const specific = await api('workspaces/open', {path: f.specific});
    assert.equal((await api('threads/thread-4')).workspace_project_id, specific.id);
    assert.equal((await api('threads/thread-1')).workspace_project_id, f.projects.id);
    // Create through the composer in the selected Project, overriding only cwd.
    await page.setViewportSize({width: 1400, height: 950});
    await choose(f.holdco);
    await page.locator('#welcome-new').click();
    await page.locator('#draft-working-directory').click();
    await page.locator('#folder-path').fill(f.outside);
    await page.locator('#folder-submit').click();
    await page.locator('#folder-dialog').waitFor({state: 'hidden'});
    await page.screenshot({path: path.join(output, engine + '-draft-directory-desktop.png')});
    await page.setViewportSize({width: 390, height: 844});
    await page.screenshot({path: path.join(output, engine + '-draft-directory-mobile.png')});
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    await page.locator('#message').fill('Create a campaign thread from this Project.');
    await page.locator('#send').click();
    await page.waitForFunction(() => !document.querySelector('#conversation').classList.contains('session-draft'));
    const inventory = await api('threads');
    const composed = inventory.data.filter(thread => thread.original_request === 'Create a campaign thread from this Project.');
    assert.equal(composed.length, 1); assert.equal(composed[0].workspace_project_id, f.campaign.id);
    assert.equal(composed[0].cwd, f.outside);
    assert.equal((await api('workspace-projects')).data.some(project => project.default_cwd === f.outside), false);
    const freshPage = await browser.newPage();
    await freshPage.goto(f.url, {waitUntil: 'domcontentloaded'});
    await freshPage.locator('#welcome-new').waitFor();
    assert.equal(await freshPage.locator('#view-tabs .project-tab').count(), 0, 'a new window must not adopt another window’s Projects');
    await freshPage.close();
    assert.deepEqual(errors, []);
    results.push({engine, passed: true, checks: ['desktop exclusive tabs', 'idle row move', 'mobile running move', 'running header move', 'legacy Group retained', 'explicit creation with cwd override', 'most-specific root re-homing']});
  } finally {
    await browser?.close(); lines.close();
    if (fixture.exitCode === null && fixture.signalCode === null) { fixture.kill('SIGTERM'); await once(fixture, 'exit'); }
  }
}
await writeFile(path.join(output, 'report.json'), JSON.stringify({results}, null, 2) + '\n');
console.log(JSON.stringify({results, output}));
