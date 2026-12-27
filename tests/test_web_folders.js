"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {WorkingFolders, ProjectTabs, FolderPicker, newThreadContext, inProject, inDirectory} = require("../plugins/agent-coord/scripts/agent_coord/web/folders.js");
const rig = {id: "rig", root: "/projects/rig"};
const stoic = {id: "stoic", root: "/projects/stoic"};
const organization = {repositories: [rig, stoic], projects: [{id: "evaluation"}]};
const storage = () => {
  const values = new Map();
  return {getItem: key => values.get(key), setItem: (key, value) => values.set(key, value), removeItem: key => values.delete(key)};
};
const api = async (route, body) => {
  assert.equal(route, "workspaces/open");
  if (body.path === "/missing") throw Object.assign(new Error("Folder unavailable"), {status: 400});
  return {id: body.path, cwd: body.path, repository: body.path.startsWith(rig.root) ? rig : null};
};

test("inProject matches empty/all workspace filters, subdirectories, orchestration workspaces, and workspace_cwds", () => {
  const child = {project_cwd: "/projects/foobar", cwd: "/projects/foobar/src",
    orchestration_workspaces: ["/another-repo"], workspace_cwds: ["/shared-workspace"]};
  assert.equal(inDirectory(child, "/projects"), true);
  assert.equal(inDirectory(child, "/projects/"), true);
  assert.equal(inDirectory(child, "/another-repo"), true);
  assert.equal(inDirectory(child, "/another"), false);
  assert.equal(inDirectory(child, "/shared-workspace"), true);
  assert.equal(inDirectory(child, "/projects/foobar"), true);
  assert.equal(inDirectory(child, "/projects/foobar/src"), false);
  assert.equal(inDirectory(child, "/"), false);
  assert.equal(inDirectory(child, ""), true);
  assert.equal(inDirectory(child, "all"), true);
  assert.equal(inDirectory({cwd: "/projects-other"}, "/projects"), false);
});

test("project dots identify the project needing action and update when only the blocker reason changes", async () => {
  global.threadViews = require("../plugins/agent-coord/scripts/agent_coord/web/views.js").threadViews;
  try {
    const folders = new WorkingFolders({storage: storage(), api});
    await folders.open("/a"); await folders.open("/b"); folders.activate("/a");
    const element = () => ({children: [], dataset: {}, attributes: {}, hidden: false,
      append(...items) { this.children.push(...items); }, replaceChildren() { this.children = []; },
      setAttribute(key, value) { this.attributes[key] = value; }, contains: () => false});
    const controls = Object.fromEntries(["view-tabs", "mobile-project", "mobile-project-attention", "mobile-project-activity"].map(id => [id, element()]));
    const tabs = Object.assign(Object.create(ProjectTabs.prototype), {folders,
      doc: {getElementById: id => controls[id], createElement: element}});
    const running = {thread_id: "running", workspace_project_id: "/a", project_cwd: "/a", attention: "now", response_state: "working"};
    const blocked = {thread_id: "blocked", workspace_project_id: "/b", project_cwd: "/b", attention: "now", response_state: "action", needs_attention: true, attention_reason: "blocked"};
    const dot = index => controls["view-tabs"].children[index].children[0].children.find(child => /view-(action|active|completed)$/.test(child.className));
    tabs.render([running, blocked]);
    assert.equal(dot(0).className, "view-active"); assert.equal(dot(1).className, "view-action");
    folders.activate("/b"); tabs.render();
    assert.equal(controls["mobile-project-activity"].className, "view-action");
    assert.equal(controls["mobile-project-activity"].hidden, false);
    blocked.attention_reason = "reply"; tabs.render();
    assert.equal(dot(1), undefined, "a reason change must invalidate the render cache");
    blocked.attention_reason = "blocked"; tabs.render(); assert.equal(dot(1).className, "view-action");
    blocked.needs_attention = false; tabs.render(); assert.equal(dot(1), undefined);
    assert.equal(controls["mobile-project-activity"].hidden, true);
  } finally { delete global.threadViews; }
});

test("a project tab badge counts its overview's Attention for the active layout", async () => {
  global.threadViews = require("../plugins/agent-coord/scripts/agent_coord/web/views.js").threadViews;
  try {
    const folders = new WorkingFolders({storage: storage(), api});
    await folders.open("/a"); folders.activate("/a");
    const element = () => ({children: [], dataset: {}, attributes: {}, hidden: false,
      append(...items) { this.children.push(...items); }, replaceChildren() { this.children = []; },
      setAttribute(key, value) { this.attributes[key] = value; }, contains: () => false});
    const controls = Object.fromEntries(["view-tabs", "mobile-project", "mobile-project-attention", "mobile-project-activity"].map(id => [id, element()]));
    let layout = "list";
    const tabs = Object.assign(Object.create(ProjectTabs.prototype), {folders, getLayout: () => layout,
      doc: {getElementById: id => controls[id], createElement: element}});
    const now = Date.now() / 1000, day = 86400;
    const threads = [
      // A live question is in Attention under every rule.
      {thread_id: "question", workspace_project_id: "/a", project_cwd: "/a", attention: "now", status: "idle", response_state: "input", needs_attention: true,
        open_ask: {id: 1, question: "Which release?"}, created_at: now - 3600},
      // An undismissed result from three days ago has left the List's Attention.
      {thread_id: "stale", workspace_project_id: "/a", project_cwd: "/a", attention: "now", status: "idle", response_state: "reply", needs_attention: true,
        unhandled_response: true, unread_result: true, attention_since: now - 3 * day, turn_completion: {id: 4, completed_at: now - 3 * day}},
      // An app agent's reply belongs to its supervisor's row.
      {thread_id: "lead", workspace_project_id: "/a", project_cwd: "/a", attention: "now", status: "idle", response_state: "available", needs_attention: false, created_at: now - day},
      {thread_id: "agent", workspace_project_id: "/a", project_cwd: "/a", supervisor_thread_id: "lead", attention: "now", status: "idle", response_state: "reply",
        needs_attention: true, unhandled_response: true, unread_result: true, attention_since: now - 60, turn_completion: {id: 5, completed_at: now - 60}},
    ];
    const badge = () => controls["view-tabs"].children[0].children[0].children.find(child => child.className === "view-attention")?.textContent;
    tabs.render(threads);
    assert.equal(badge(), String(threadViews.badges(threads, {}, {layout: "list", workspace: "/a"}).attention));
    assert.equal(badge(), "1");
    assert.equal(controls["mobile-project-attention"].textContent, "1");
    layout = "working-set"; tabs.render();
    assert.equal(badge(), "3", "a layout change must invalidate the render cache");
  } finally { delete global.threadViews; }
});

test("views allow cross-repo groups regardless of project.cwd and fall back to group cwd when no folder is open", () => {
  const crossOrg = {repositories: [rig, stoic], projects: [{id: "evaluation"}, {id: "rig-group", cwd: rig.root}]};
  const folder = {cwd: "/projects/stoic", repository: stoic};
  assert.deepEqual(newThreadContext(crossOrg, {repository: "rig", project: "__none__"}, folder),
    {cwd: stoic.root, project_id: null});
  assert.deepEqual(newThreadContext(crossOrg, {repository: "rig", project: "evaluation"}, folder),
    {cwd: stoic.root, project_id: "evaluation"});
  assert.deepEqual(newThreadContext(crossOrg, {project: "rig-group"}, folder),
    {cwd: stoic.root, project_id: "rig-group"});
  assert.deepEqual(newThreadContext(crossOrg, {project: "rig-group"}, null),
    {cwd: rig.root, project_id: "rig-group"});
});

test("views preserve exact project subfolders and worktrees", () => {
  for (const cwd of [rig.root + "/src", "/worktrees/feature"]) {
    const folder = {cwd, repository: rig};
    assert.equal(newThreadContext(organization, {repository: "rig"}, folder).cwd, cwd);
    assert.equal(newThreadContext(organization, {repository: "stoic"}, folder).cwd, cwd);
  }
});

test("All work and ordinary folders use the window default; missing selections never broaden filters", () => {
  assert.deepEqual(newThreadContext(organization, {}, {cwd: "/notes", repository: null}), {cwd: "/notes", project_id: null});
  assert.equal(newThreadContext(organization, {}, null).cwd, "");
  assert.throws(() => newThreadContext(organization, {project: "deleted"}, null), /group is unavailable/);
  assert.equal(newThreadContext(organization, {repository: "deleted"}, null).cwd, "");
});

test("window selections restore independently while recent folders are shared and deduplicated", async () => {
  const preferences = storage();
  const one = new WorkingFolders({storage: preferences, preferences, key: "native-0", api});
  const two = new WorkingFolders({storage: preferences, preferences, key: "native-1", api});
  await one.open(rig.root); await two.open("/notes"); await one.open(rig.root);
  assert.equal(two.selected.cwd, "/notes");
  assert.deepEqual(one.recent(), [rig.root, "/notes"]);
  const reopened = new WorkingFolders({storage: preferences, preferences, key: "native-1", api});
  await reopened.restore();
  assert.equal(reopened.selected.cwd, "/notes");
  assert.equal(one.selected.cwd, rig.root);
});

test("legacy session projects migrate without reviving a closed persistent project set", async () => {
  const preferences = storage(), session = storage();
  const legacy = new WorkingFolders({storage: session, api});
  await legacy.open("/first"); await legacy.open("/second"); legacy.activate("/first");
  const migrated = new WorkingFolders({storage: preferences, fallbackStorage: session, api});
  await migrated.restore();
  assert.deepEqual(migrated.snapshot(), {projects: ["/first", "/second"], active: "/first"});
  const reopened = new WorkingFolders({storage: preferences, api});
  assert.deepEqual(reopened.snapshot(), migrated.snapshot());
  migrated.reset();
  const closed = new WorkingFolders({storage: preferences, fallbackStorage: session, api});
  assert.deepEqual(closed.snapshot(), {projects: [], active: ""});
});

test("first run has no process-directory default and rejected or missing folders cannot become defaults", async () => {
  const preferences = storage();
  const folders = new WorkingFolders({storage: preferences, preferences, api});
  await folders.restore(); assert.equal(folders.selected, null);
  await folders.open(rig.root);
  await assert.rejects(folders.open("/missing"), /unavailable/);
  assert.equal(folders.selected.cwd, rig.root);
  folders.projects = [folders.selected = {cwd: "/missing"}];
  await assert.rejects(folders.restore(), /unavailable/);
  assert.equal(folders.selected, null);
  assert.equal(new WorkingFolders({storage: preferences, preferences, api}).selected, null);
});

test("a restore that cannot reach the backend keeps the saved projects and never records a close", async () => {
  const memory = storage(), key = "agent-coord.folder.browser:";
  const first = new WorkingFolders({storage: memory, api});
  await first.open("/first"); await first.open("/second"); first.activate("/second");
  const before = memory.getItem(key);
  let reachable = false;
  const published = [];
  const flaky = async (route, body) => {
    // A restart, a maintenance pause and a lost connection all reach the page this way.
    if (!reachable) throw Object.assign(new Error("Runtime maintenance is pausing new work. Try again shortly."),
      body.path === "/first" ? {status: 503} : {});
    return api(route, body);
  };
  const reopened = new WorkingFolders({storage: memory, api: flaky, onChange: snapshot => published.push(snapshot)});
  await assert.rejects(reopened.restore("/work"), /maintenance/);
  assert.deepEqual(reopened.snapshot(), {projects: ["/first", "/second"], active: "/second"});
  assert.equal(memory.getItem(key), before, "the saved snapshot is untouched");
  assert.deepEqual(published, [], "unconfirmed projects are not published");
  assert.equal(reopened.closedByUser, false);
  // The next load restores the same projects once the backend answers.
  reachable = true;
  const later = new WorkingFolders({storage: memory, api: flaky});
  assert.equal(later.hasSavedState, true);
  await later.restore("/work");
  assert.deepEqual(later.snapshot(), {projects: ["/first", "/second"], active: "/second"});
});

test("a restore drops only the projects the server refuses", async () => {
  const memory = storage();
  const first = new WorkingFolders({storage: memory, api});
  await first.open("/kept"); await first.open("/gone"); await first.open("/unreached"); first.activate("/gone");
  const partial = async (route, body) => {
    if (body.path === "/gone") throw Object.assign(new Error("This folder is unavailable. Choose an existing folder."), {status: 400});
    if (body.path === "/unreached") throw new TypeError("Load failed");
    return api(route, body);
  };
  const reopened = new WorkingFolders({storage: memory, api: partial});
  await assert.rejects(reopened.restore());
  assert.deepEqual(reopened.snapshot(), {projects: ["/kept", "/unreached"], active: "/kept"});
  for (const status of [400, 404, 422]) assert.equal(WorkingFolders.refused({status}), true);
  for (const error of [{}, null, {status: 401}, {status: 403}, {status: 408}, {status: 429}, {status: 500}, {status: 503}, {code: "coordinator_offline"}])
    assert.equal(WorkingFolders.refused(error), false);
});

test("a first-use restore that fails leaves first use available, and a refused set is not a close", async () => {
  const memory = storage(), key = "agent-coord.folder.browser:";
  const offline = async () => { throw new TypeError("Load failed"); };
  const fresh = new WorkingFolders({storage: memory, api: offline});
  await assert.rejects(fresh.restore("/work"));
  assert.equal(memory.getItem(key), undefined);
  assert.equal(new WorkingFolders({storage: memory, api}).hasSavedState, false);
  const saved = new WorkingFolders({storage: memory, api});
  saved.projects = [saved.selected = {cwd: "/missing"}]; saved.save();
  const gone = new WorkingFolders({storage: memory, api});
  await assert.rejects(gone.restore(), /unavailable/);
  assert.deepEqual(JSON.parse(memory.getItem(key)), {workspaceProjectsVersion: 1, projects: [], active: "", closed: false, closedByUser: false});
  const next = new WorkingFolders({storage: memory, api});
  assert.equal(next.hasSavedState, false, "the server default and the desktop's projects can seed the device again");
  await next.restore("/work");
  assert.equal(next.selected.cwd, "/work");
});

test("an empty snapshot is authoritative only when the user closed the last project", async () => {
  const key = "agent-coord.folder.browser:";
  // What a failed restore wrote before this distinction existed.
  const stuck = storage();
  stuck.setItem(key, JSON.stringify({workspaceProjectsVersion: 1, projects: [], active: "", closed: true}));
  const recovered = new WorkingFolders({storage: stuck, api});
  assert.equal(recovered.hasSavedState, false);
  assert.equal(recovered.closedByUser, false);
  await recovered.restore("/work");
  assert.equal(recovered.selected.cwd, "/work");
  recovered.close("/work");
  assert.equal(JSON.parse(stuck.getItem(key)).closedByUser, true);
  const closed = new WorkingFolders({storage: stuck, api});
  assert.equal(closed.hasSavedState, true);
  assert.equal(closed.closedByUser, true);
  await closed.restore("/work");
  assert.equal(closed.selected, null);
  await closed.open("/work");
  assert.equal(closed.closedByUser, false);
  assert.equal(JSON.parse(stuck.getItem(key)).closedByUser, false);
});

test("replacing projects keeps the current selection when none can be opened", async () => {
  const memory = storage(), folders = new WorkingFolders({storage: memory, api});
  await folders.open("/current");
  const snapshot = memory.getItem("agent-coord.folder.browser:");
  folders.api = async () => { throw Object.assign(new Error("Runtime maintenance is pausing new work."), {status: 503}); };
  await assert.rejects(folders.replace(["/a", "/b"], "/a"));
  assert.deepEqual(folders.snapshot(), {projects: ["/current"], active: "/current"});
  assert.equal(memory.getItem("agent-coord.folder.browser:"), snapshot);
  folders.api = api;
  await folders.replace(["/a", "/missing", "/b"], "/b").catch(() => {});
  assert.deepEqual(folders.snapshot(), {projects: ["/a", "/b"], active: "/b"});
});

test("folder selection works with unavailable storage and explicit UI workspace seeds first use", async () => {
  const unavailable = {getItem() { throw Error(); }, setItem() { throw Error(); }};
  const folders = new WorkingFolders({storage: unavailable, preferences: unavailable, api});
  await folders.restore(rig.root);
  assert.equal(folders.selected.cwd, rig.root);
  assert.deepEqual(folders.recent(), []);
});

function pickerFixture() {
  const elements = new Map();
  const document = {getElementById(id) {
    if (!elements.has(id)) elements.set(id, {value: "", replaceChildren(...children) { this.children = children; }});
    return elements.get(id);
  }};
  const preferences = storage();
  const folders = new WorkingFolders({storage: preferences, preferences, api});
  let picked = "/chosen", calls = 0, opened = 0;
  const errors = [];
  const windows = [];
  const picker = new FolderPicker({document, folders, api,
    desktop: {newWindow: async url => windows.push(url), chooseFolder: async () => { calls++; return picked; }},
    onOpened: async () => { opened++; }, onError: error => errors.push(error)});
  return {picker, folders, document, windows, select: document.getElementById("working-folder"), errors,
    setPicked: path => { picked = path; }, calls: () => calls, opened: () => opened};
}

test("dropdown chooses a native folder from first use and retains it on cancellation", async t => {
  const previous = global.Option;
  global.Option = class { constructor(text, value) { Object.assign(this, {text, value}); } };
  t.after(() => { global.Option = previous; });
  const f = pickerFixture();
  f.picker.render();
  assert.equal(f.select.value, "");
  assert.equal(f.select.children[0].disabled, true);
  const action = f.select.children.find(option => option.text === "Choose a folder…");
  assert.ok(action.value);
  f.select.value = action.value;
  await f.select.onchange();
  assert.equal(f.calls(), 1);
  assert.equal(f.folders.selected.cwd, "/chosen");
  assert.equal(f.select.value, "/chosen");
  assert.equal(f.opened(), 1);
  f.setPicked(null);
  f.select.value = action.value;
  await f.select.onchange();
  assert.equal(f.calls(), 2);
  assert.equal(f.select.value, "/chosen");
  assert.equal(f.opened(), 1);
  f.select.value = rig.root;
  await f.select.onchange();
  assert.equal(f.select.value, rig.root);
  assert.equal(f.calls(), 2);
  assert.equal(f.opened(), 2);
  f.setPicked("/missing");
  f.select.value = action.value;
  await f.select.onchange();
  assert.equal(f.select.value, rig.root);
  assert.equal(f.errors.length, 1);
});


function welcomeFixture(t) {
  const previous = global.Option;
  global.Option = class { constructor(text, value) { Object.assign(this, {text, value}); } };
  t.after(() => { global.Option = previous; });
  const f = pickerFixture();
  f.document.createElement = () => ({
    children: [],
    setAttribute(key, value) { this[key] = value; },
    append(...items) { this.children.push(...items); },
  });
  return f;
}

test("responsive chooser keeps the folder command last and complete paths available before selection", () => {
  const {readFileSync} = require("node:fs");
  const web = "../plugins/agent-coord/scripts/agent_coord/web/";
  const html = readFileSync(require.resolve(web + "index.html"), "utf8");
  const css = readFileSync(require.resolve(web + "folders.css"), "utf8");
  const welcome = html.slice(html.indexOf('id="folder-welcome"'), html.indexOf('id="overview-title"'));
  assert.match(welcome, /id="folder-welcome-description"[^>]*>[^<]*[Cc]onversations[^<]*agents[^<]*folder/);
  assert.match(welcome, /id="folder-welcome-projects"[^>]*aria-labelledby="folder-welcome-title"[\s\S]*<button id="welcome-folder"/);
  assert.doesNotMatch(welcome, /tabindex=/);
  const rules = [...css.matchAll(/([^{}]*\.folder-welcome[^{]*)\{([^{}]*)\}/g)];
  assert.ok(rules.some(([_, selector, body]) => selector.includes(".folder-welcome-projects") &&
    /grid-template-columns:\s*repeat\(2,/.test(body)));
  for (const [, selector, body] of rules) {
    assert.doesNotMatch(body, /\border:|grid-auto-flow:\s*column/);
    if (selector.includes(".folder-welcome-project-path")) {
      assert.doesNotMatch(body, /line-clamp|text-overflow|white-space:\s*nowrap|overflow:\s*hidden/);
    }
  }
});

test("the welcome explains projects only on first use and otherwise offers the host's projects", async t => {
  const f = welcomeFixture(t);
  let hosts = [], threads = false;
  f.picker.hostProjects = () => hosts; f.picker.hasThreads = () => threads;
  const $ = id => f.document.getElementById(id);
  f.picker.render(undefined, true);
  assert.equal($("folder-welcome").hidden, false);
  assert.equal($("folder-welcome-title").textContent, "Open a project to get started");
  assert.equal($("folder-welcome-description").hidden, false);
  assert.equal($("folder-welcome-projects").hidden, true);
  assert.deepEqual([$("welcome-folder").textContent, $("welcome-folder").className], ["Open project…", "primary"]);
  // Conversations without a project: no first-use explanation.
  threads = true; f.picker.render(undefined, true);
  assert.equal($("folder-welcome-title").textContent, "No project is open");
  assert.equal($("folder-welcome-description").hidden, true);
  // Host projects are one press away; a project without a directory cannot be opened.
  hosts = [{id: "p1", name: "Agent Coord", default_cwd: rig.root}, {id: "p2", name: "", default_cwd: "/notes"}, {id: "p3", name: "No directory"}];
  f.picker.render(undefined, true);
  assert.equal($("folder-welcome-title").textContent, "Choose a project");
  assert.equal($("folder-welcome-description").hidden, true);
  const choices = $("folder-welcome-projects").children;
  assert.deepEqual(choices.map(button => button.children.slice(1).map(part => part.textContent)), [["Agent Coord", rig.root], ["notes", "/notes"]]);
  assert.deepEqual([$("welcome-folder").textContent, $("welcome-folder").className], ["Open another folder…", "quiet"]);
  await choices[0].onclick();
  assert.equal(f.folders.selected.cwd, rig.root);
  assert.equal(f.folders.selected.id, "p1");
  assert.equal(f.opened(), 1);
  assert.equal($("folder-welcome").hidden, true);
  assert.deepEqual(f.errors, []);
});

test("the chooser keeps distinct long directories in host order and opens the selected record", async t => {
  const f = welcomeFixture(t);
  const $ = id => f.document.getElementById(id);
  const shared = "/collections/" + "reference/".repeat(12);
  const hosts = ["central", "lakeside", ...Array.from({length: 7}, (_, i) => String(i))]
    .map(id => ({id, name: "Catalog", default_cwd: shared + id + "/archive/data/catalog"}));
  f.picker.hostProjects = () => hosts;
  f.picker.render(undefined, true);
  const rows = $("folder-welcome-projects").children;
  assert.equal(rows.length, 8);
  rows.forEach((row, index) => {
    assert.equal(row.children[0]["aria-hidden"], "true");
    assert.equal(row.children[1].textContent, "Catalog");
    const [qualifier] = row.children[1].children;
    assert.equal(qualifier.textContent, hosts[index].id);
    assert.equal(qualifier["aria-hidden"], "true");
    assert.equal(row.children[2].textContent, hosts[index].default_cwd);
    assert.equal(row.title, hosts[index].default_cwd);
  });
  await rows[1].onclick();
  assert.equal(f.folders.selected.id, "lakeside");
  assert.equal(f.folders.selected.cwd, hosts[1].default_cwd);
  assert.equal(f.opened(), 1);
});

test("directory qualifiers distinguish long stems, preserve literal text and exclude similar labels", t => {
  const f = welcomeFixture(t);
  const stem = "a".repeat(120);
  const hosts = [stem + "east", stem + "west", "<em>&", "north"].map((part, index) => ({
    id: String(index), name: index === 3 ? "Catalogs" : "Catalog", cwd: "/library/" + part + "/data/catalog",
  }));
  f.picker.hostProjects = () => hosts;
  f.picker.render(undefined, true);
  const rows = f.document.getElementById("folder-welcome-projects").children;
  assert.deepEqual(rows.map(row => row.children[1].children[0]?.textContent),
    ["aaaaaaaa…aaaaeast", "aaaaaaaa…aaaawest", "<em>&", undefined]);
  assert.deepEqual(rows.map(row => row.children[2].textContent), hosts.map(host => host.cwd));
});

test("project membership matches launch directory and subdirectories without false prefix collisions", () => {
  const parent = {project_cwd: "/projects", cwd: "/projects/website"};
  const child = {project_cwd: "/projects/website", cwd: "/projects"};
  assert.equal(inDirectory(parent, "/projects"), true);
  assert.equal(inDirectory(child, "/projects"), true);
  assert.equal(inDirectory(parent, "/projects/website"), false);
  assert.equal(inDirectory(child, "/projects/website"), true);
  assert.equal(inDirectory({project_cwd: "/projects-extra"}, "/projects"), false);
  assert.equal(inDirectory(parent, ""), true);
});

test("ProjectTabs switching and closing is not blocked by unrelated background work", async () => {
  const folders = new WorkingFolders({storage: storage(), api});
  await folders.open("/a"); await folders.open("/b"); folders.activate("/a");
  const visits = [];
  const tabs = Object.assign(Object.create(ProjectTabs.prototype), {
    folders,
    canSwitch: () => false,
    doc: {querySelector: () => null, getElementById: () => ({querySelector: () => null})},
    render() {},
    onSwitch: async () => { visits.push(folders.selected?.cwd || null); },
  });
  await tabs.activate("/b");
  assert.equal(folders.selected.cwd, "/b");
  await tabs.close("/b");
  assert.equal(folders.selected.cwd, "/a");
  assert.deepEqual(visits, ["/b", "/a"]);
});

test("project tabs retain exact directories, restore per window, and close without session mutations", async () => {
  const memory = storage();
  const folders = new WorkingFolders({storage: memory, preferences: memory, api});
  await folders.open(rig.root); await folders.open(rig.root + "/src"); await folders.open(rig.root);
  assert.deepEqual(folders.projects.map(p => p.cwd), [rig.root, rig.root + "/src"]);
  const restored = new WorkingFolders({storage: memory, preferences: memory, api});
  await restored.restore();
  assert.equal(restored.selected.cwd, rig.root);
  restored.close(rig.root);
  assert.equal(restored.selected.cwd, rig.root + "/src");
  restored.close(rig.root + "/src");
  assert.equal(restored.selected, null);
  const empty = new WorkingFolders({storage: memory, api});
  await empty.restore();
  assert.deepEqual(empty.projects, []);
  assert.equal(empty.selected, null);
});

test("desktop project changes publish snapshots and remote replacement keeps an available selection", async () => {
  const snapshots = [];
  const desktop = new WorkingFolders({storage: storage(), api, onChange: snapshot => snapshots.push(snapshot)});
  await desktop.open(rig.root); await desktop.open(rig.root + "/src"); desktop.activate(rig.root); desktop.close(rig.root);
  assert.deepEqual(snapshots.at(-1), {projects: [rig.root + "/src"], active: rig.root + "/src"});

  const remote = new WorkingFolders({storage: storage(), api});
  await remote.open("/notes");
  await remote.replace([rig.root, "/notes"], rig.root);
  assert.deepEqual(remote.projects.map(item => item.cwd), [rig.root, "/notes"]);
  assert.equal(remote.selected.cwd, "/notes");
  await remote.replace([rig.root], rig.root);
  assert.equal(remote.selected.cwd, rig.root);
});


test("opening in a new window preserves the current project and requests an independent tab set", async () => {
  const f = pickerFixture();
  const previous = global.Option;
  global.Option = class { constructor(text, value) { Object.assign(this, {text, value}); } };
  try {
    await f.folders.open(rig.root);
    const dialog = f.document.getElementById("project-target-dialog");
    let close;
    dialog.addEventListener = (name, callback) => { close = callback; };
    dialog.showModal = () => { dialog.returnValue = "window"; close(); };
    assert.equal(await f.picker.choose(), false);
    const destination = new URL(f.windows[0], "http://localhost");
    assert.equal(destination.searchParams.get("directory"), "/chosen");
    assert.equal(destination.searchParams.get("new_project"), "1");
    assert.equal(f.folders.selected.cwd, rig.root);
    assert.equal(f.opened(), 0);
  } finally { global.Option = previous; }
});

test("a new project window can discard copied tabs without changing the originating window", async () => {
  const sourceStorage = storage(), copiedStorage = storage();
  const source = new WorkingFolders({storage: sourceStorage, api});
  await source.open(rig.root); await source.open(rig.root + "/src");
  copiedStorage.setItem(source.key, sourceStorage.getItem(source.key));
  const destination = new WorkingFolders({storage: copiedStorage, api});
  destination.reset(); await destination.open("/notes");
  assert.deepEqual(destination.projects.map(p => p.cwd), ["/notes"]);
  assert.deepEqual(source.projects.map(p => p.cwd), [rig.root, rig.root + "/src"]);
});

test("project clicks activate immediately while an earlier project's refresh is pending", async () => {
  const folders = new WorkingFolders({storage: storage(), api});
  await folders.open("/a"); await folders.open("/b"); folders.activate("/a");
  let release, renders = 0, focused = 0;
  const delayed = new Promise(resolve => { release = resolve; }), visits = [];
  const tab = {focus() { focused++; }, scrollIntoView() {}};
  const tabs = Object.assign(Object.create(ProjectTabs.prototype), {folders, canSwitch: () => true,
    doc: {getElementById: () => ({querySelector: () => tab})}, render() { renders++; },
    onSwitch() { visits.push(folders.selected.cwd); return folders.selected.cwd === "/b" ? delayed : Promise.resolve(); }});
  const first = tabs.activate("/b");
  assert.equal(folders.selected.cwd, "/b"); assert.equal(renders, 1); assert.equal(focused, 1);
  await tabs.activate("/a");
  assert.equal(folders.selected.cwd, "/a"); assert.deepEqual(visits, ["/b", "/a"]);
  release(); await first;
  assert.equal(folders.selected.cwd, "/a"); assert.equal(focused, 2, "old refreshes must not steal focus");
});

test("phones switch, open, and close projects from one header picker", async () => {
  global.threadViews = {badges: threads => ({attention: threads.filter(t => t.needs_attention).length, active: 0, completed: 0})};
  const folders = new WorkingFolders({storage: storage(), api});
  await folders.open("/p/a"); await folders.open("/p/b"); folders.activate("/p/a");
  const node = tag => ({tag, children: [], hidden: false, attrs: {}, value: "", textContent: "",
    append(...items) { this.children.push(...items); }, replaceChildren() { this.children = []; },
    setAttribute(name, value) { this.attrs[name] = value; }, removeAttribute(name) { delete this.attrs[name]; }});
  const ids = {"mobile-project": node("select"), "mobile-project-attention": node("span"), "mobile-project-activity": node("span"),
    "mobile-close-project": node("button"), "view-menu": node("details"), "open-project-tab": node("button")};
  let opened = 0, switches = 0; ids["open-project-tab"].click = () => { opened++; };
  const tabs = Object.assign(Object.create(ProjectTabs.prototype), {folders, canSwitch: () => true, onError: error => { throw error; },
    doc: {getElementById: id => ids[id] || null, createElement: node}, onSwitch: async () => { switches++; },
    activate: async cwd => { folders.activate(cwd); await tabs.onSwitch(); tabs.renderMobilePicker([]); },
    render() { this.renderMobilePicker([{workspace_project_id: "/p/b", project_cwd: "/p/b", needs_attention: true}, {workspace_project_id: "/p/a", project_cwd: "/p/a", needs_attention: true}]); }});
  tabs.bindMobilePicker(); tabs.render();
  const picker = ids["mobile-project"];
  assert.deepEqual(picker.children.map(o => [o.value, o.textContent]), [["/p/a", "a"], ["/p/b", "b · 1 need attention"], ["__open__", "Open project…"]]);
  assert.equal(picker.value, "/p/a");
  assert.equal(ids["mobile-project-attention"].textContent, "1"); assert.equal(ids["mobile-project-attention"].hidden, false);
  picker.value = "__open__"; picker.onchange();
  assert.equal(opened, 1); assert.equal(picker.value, "/p/a", "Open project… must not stay selected");
  picker.value = "/p/b"; picker.onchange(); await new Promise(setImmediate);
  assert.equal(folders.selected.cwd, "/p/b");
  ids["view-menu"].attrs.open = ""; ids["mobile-close-project"].onclick(); await new Promise(setImmediate);
  assert.equal(ids["view-menu"].attrs.open, undefined);
  assert.deepEqual(folders.projects.map(p => p.cwd), ["/p/a"]); assert.equal(folders.selected.cwd, "/p/a"); assert.equal(switches, 2);
  delete global.threadViews;
});

test("historical execution directories never create top-level Projects", async () => {
  const folders = new WorkingFolders({storage: storage(), api});
  await folders.restore();
  assert.equal(folders.recoverFromThreads([{cwd: "/work"}, {project_cwd: "/temporary"}]), false);
  assert.deepEqual(folders.projects, []);
});

test("a scoped server default cannot reopen an explicitly closed project", async () => {
  const memory = storage(), folders = new WorkingFolders({storage: memory, api});
  await folders.restore("/work");
  folders.close("/work");
  const reopened = new WorkingFolders({storage: memory, api});
  await reopened.restore("/work");
  assert.equal(reopened.selected, null);
  assert.equal(reopened.recoverFromThreads([{cwd: "/work"}]), false);
});


test("empty or stale history destinations retain a selected open project", async () => {
  const folders = new WorkingFolders({storage: storage(), api});
  await folders.open("/first"); await folders.open("/second");
  folders.activate("");
  assert.equal(folders.selected.cwd, "/second");
  folders.activate("/removed");
  assert.equal(folders.selected.cwd, "/second");
  folders.close("/second");
  assert.equal(folders.selected.cwd, "/first");
  folders.close("/first"); folders.activate("");
  assert.equal(folders.selected, null);
});

 test("top-level membership is exclusive regardless of paths, Groups and lineage", () => {
  const t = {workspace_project_id: "holdco", project_cwd: "/opt/projects", cwd: "/opt/projects/out/campaign", project_id: "group", orchestration_workspaces: ["/opt/projects"], workspace_cwds: ["/opt/projects"]};
  assert.equal(inProject(t, "holdco"), true);
  assert.equal(inProject(t, "projects"), false);
  assert.equal(inProject(t, "/opt/projects"), false);
  assert.equal(inProject({...t, workspace_project_id: null}, "projects"), false);
  assert.deepEqual(newThreadContext(organization, {}, {id: "holdco", cwd: "/opt/projects/holdco"}), {cwd: "/opt/projects/holdco", project_id: null, workspace_project_id: "holdco"});
});

test("empty legacy windows do not adopt Projects opened in other windows", () => {
  const memory = storage(); memory.setItem("agent-coord.folder.browser:", JSON.stringify({projects: [], active: ""}));
  const folders = new WorkingFolders({storage: memory, api});
  assert.equal(folders.needsProjectUpgrade, false);
});

function browserPicker() {
  const {picker, folders, document} = pickerFixture();
  const $ = id => document.getElementById(id);
  const dialog = $("folder-dialog"), input = $("folder-path"), applied = [], requests = [], reports = [];
  const element = () => ({attributes: {}, children: [], append(...nodes) { this.children.push(...nodes); },
    setAttribute(key, value) { this.attributes[key] = value; },
    removeAttribute(key) { delete this.attributes[key]; }, focus() {}});
  document.createElement = element;
  Object.assign(input, element());
  Object.assign($("folder-locations"), element());
  Object.assign(dialog, {dataset: {}, showModal() { this.open = true; },
    addEventListener(name, callback) { this[name + "Listener"] = callback; },
    close() { this.open = false; this.closeListener(); }});
  Object.assign(picker, {desktop: null, render() {}, getDraft: () => input,
    reportError: error => reports.push(error), onWorkingDirectory: cwd => applied.push(cwd),
    api: (route, body) => new Promise((resolve, reject) => requests.push({route, body, resolve, reject}))});
  return {$, picker, folders, dialog, input, requests, applied, reports,
    open: () => picker.choose({workingDirectory: true, initialPath: "/current"}),
    submit: () => $("folder-form").onsubmit({preventDefault() {}}),
    edit(path) { input.value = path; input.oninput?.(); }};
}

for (const failure of [false, true]) test("a canceled lookup cannot " + (failure ? "show an error in" : "accept") + " a later dialog", async () => {
  const f = browserPicker(), first = f.open();
  f.edit("/old");
  const pending = f.submit();
  f.dialog.close();
  assert.equal(await first, false);
  const second = f.open();
  f.edit("/new");
  const enabled = !f.$("folder-submit").disabled;
  if (failure) f.requests[1].reject(Object.assign(Error("Unavailable"), {alertRecorded: true}));
  else f.requests[1].resolve({cwd: "/old"});
  await pending;
  assert.equal(f.dialog.open, true);
  assert.equal(f.$("folder-error").hidden, true);
  assert.deepEqual(f.applied, []);
  assert.ok(enabled);
  assert.equal(f.input.value, "/new");
  f.dialog.close();
  assert.equal(await second, false);
});

test("the current path can be accepted once even when reselected during resolution", async () => {
  const f = browserPicker(), closed = f.open();
  const pending = f.submit();
  f.$("folder-locations").children[0].onclick();
  await f.submit();
  assert.equal(f.requests.length, 2);
  assert.equal(f.requests[1].route, "workspaces/resolve");
  assert.deepEqual(f.requests[1].body, {path: "/current"});
  f.requests[1].resolve({cwd: "/current"});
  await pending;
  assert.equal(await closed, true);
  assert.deepEqual(f.applied, ["/current"]);
});

test("edits supersede pending resolutions and a replacement draft cannot receive the result", async () => {
  const f = browserPicker(), closed = f.open();
  const first = f.submit();
  f.edit("/new folder ");
  const next = f.submit();
  assert.deepEqual(f.requests[2].body, {path: "/new folder "});
  f.requests[1].resolve({cwd: "/old"});
  await first;
  assert.ok(f.dialog.open && f.$("folder-submit").disabled);
  f.picker.getDraft = () => null;
  f.requests[2].resolve({cwd: "/new folder "});
  await next;
  assert.equal(await closed, false);
  assert.deepEqual(f.applied, []);
});

test("late suggestions cannot replace a newer list or manual path", async () => {
  const f = browserPicker(), first = f.open();
  f.dialog.close();
  await first;
  const second = f.open();
  f.edit("/manual");
  f.requests[1].resolve({data: [{cwd: "/new"}, {cwd: "/new"}]});
  await new Promise(setImmediate);
  f.requests[0].resolve({data: [{cwd: "/old"}]});
  await new Promise(setImmediate);
  assert.deepEqual(f.$("folder-locations").children.map(row => row.value), ["/current", "/new"]);
  assert.equal(f.input.value, "/manual");
  f.dialog.close();
  await second;
});

test("inline failures report only safe details and corrections remove the description", async () => {
  const f = browserPicker(), closed = f.open();
  for (const alertRecorded of [true, false]) {
    f.edit("/private");
    const pending = f.submit();
    f.requests.at(-1).reject(Object.assign(Error("secret /private"), {status: 400, alertRecorded}));
    await pending;
    assert.equal(f.input.attributes["aria-describedby"], "folder-error");
    assert.equal(f.input.value, "/private");
    if (alertRecorded) f.edit("/fixed");
    else f.$("folder-locations").children[0].onclick();
    assert.deepEqual(f.input.attributes, {});
    assert.equal(f.$("folder-error").textContent, "");
  }
  assert.deepEqual(f.reports, [{message: "Could not check working folder.", path: "workspaces/resolve", status: 400}]);
  f.dialog.close();
  await closed;
});

test("browser Open project retains its target prompt, endpoint and native datalist", async () => {
  const f = browserPicker();
  f.folders.adopt({cwd: "/original"});
  const target = f.$("project-target-dialog");
  Object.assign(target, {addEventListener(name, callback) { this.finish = callback; },
    showModal() { this.returnValue = "cancel"; this.finish(); }});
  const closed = f.picker.choose();
  assert.equal(f.input.attributes.list, "folder-choices");
  f.edit("/project");
  const pending = f.submit();
  assert.equal(f.requests[1].route, "workspaces/open");
  f.requests[1].resolve({cwd: "/project"});
  await pending;
  assert.equal(await closed, false);
  assert.equal(f.$("project-target-path").textContent, "/project");
  assert.equal(f.folders.selected.cwd, "/original");
});

test("the native working folder chooser resolves without opening a project", async () => {
  const f = pickerFixture(), paths = [];
  f.picker.render = () => {};
  f.picker.onWorkingDirectory = cwd => paths.push(cwd);
  f.picker.api = async (route, {path}) => {
    assert.equal(route, "workspaces/resolve");
    return {cwd: path};
  };
  assert.equal(await f.picker.choose({workingDirectory: true}), true);
  f.setPicked(null);
  assert.equal(await f.picker.choose({workingDirectory: true}), false);
  assert.deepEqual(paths, ["/chosen"]);
  assert.equal(f.folders.selected, null);
});
