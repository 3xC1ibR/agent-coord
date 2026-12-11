"use strict";
const {test} = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");
const grouping = require("../plugins/agent-coord/scripts/agent_coord/web/thread-groups.js");
const walk = node => [node, ...node.children.flatMap(walk)];
const withClass = (root, name) => walk(root).filter(n => n.className.split(" ").includes(name));
const thread = (id, creator = null, extra = {}) => ({thread_id: id, title: id, attention: "now", status: "idle",
  work_phase: "investigation", response_state: "available", created_at: 1, links: [],
  creation_mode: creator ? "orchestration" : null,
  created_by_thread_id: creator, created_by: creator && {thread_id: creator, title: creator, available: true}, ...extra});
function harness(threads) {
  const controls = {}, selected = [];
  function element(tag, text = null, className = "") {
    return {tag, textContent: text, className, children: [], dataset: {}, attrs: {}, value: "", hidden: false,
      get isConnected() { return this.root || Boolean(this.parent?.isConnected); },
      get lastChild() { return this.children.at(-1); },
      setAttribute(key, value) { this.attrs[key] = value; },
      append(...nodes) { for (const n of nodes) { n.parent = this; this.children.push(n); } },
      replaceChildren(...nodes) { this.children.forEach(n => n.parent = null); this.children = []; this.append(...nodes); },
      insertBefore(n, before) { n.parent = this; this.children.splice(this.children.indexOf(before), 0, n); },
    };
  }
  const c = {node: element, $: id => controls[id] ||= Object.assign(element("div"), {root: true}),
    document: {activeElement: null, createElementNS: (_, tag) => element(tag), createTextNode: text => element("text", text)},
    state: {sessions: threads, selected: null, closing: new Set(), pinning: new Set(), updatingThreads: new Set(),
      phaseScroll: new Map(), organization: {projects: []}, listSignature: "", overviewMotion: {capture() {}, play() {}}},
    savedViews: {activeId: "all", render() {}}, conversationSearch: null,
    threadGrouping: grouping, threadOrganization: require("../plugins/agent-coord/scripts/agent_coord/web/organization.js"),
    threadViews: require("../plugins/agent-coord/scripts/agent_coord/web/views.js").threadViews,
    WorkingSet: require("../plugins/agent-coord/scripts/agent_coord/web/working-set.js"),
    groupHeading: label => element("h2", label), renderStatus() {}, renderClosedToggle() {},
    associationLabel: () => "", relativeTime: () => "", snoozeLabel: () => "", action: fn => fn(), select: id => selected.push(id)};
  c.threadsInProject = threads => threads; // This fixture supplies one project’s inventory.
  vm.createContext(c);
  const moveHelper = source.indexOf("function threadMoveUnavailable(");
  vm.runInContext(source.slice(moveHelper, source.indexOf("\n}", moveHelper) + 2), c);
  vm.runInContext(source.slice(source.indexOf("function threadCard("), source.indexOf("function groupHeading(")), c);
  vm.runInContext(source.slice(source.indexOf("function renderList("), source.indexOf("function conversationEntry(")), c);
  c.$("view").value = "active"; c.$("group-by").value = "phase";
  c.renderList();
  c.cards = () => walk(c.$("sessions")).filter(n => n.className?.split(" ").includes("session")).map(n => n.dataset.thread);
  c.rows = () => withClass(c.$("sessions"), "agent-row");
  c.selected = selected;
  return c;
}

test("cross-folder descendants render in the parent's project with working-directory labels", async () => {
  const root = thread("parent", null, {workspace_project_id: "main", project_cwd: "/projects/main", cwd: "/projects/main"});
  const child = thread("child", "parent", {workspace_project_id: "main", project_cwd: "/projects/foobar", cwd: "/projects/foobar",
    orchestration_workspaces: ["/projects/main"]});
  const unrelated = thread("unrelated", null, {project_cwd: "/projects/other", cwd: "/projects/other"});
  const c = harness([root, child, unrelated]);
  const {inProject} = require("../plugins/agent-coord/scripts/agent_coord/web/folders.js");
  c.state.projectCwd = "/projects/main";
  c.threadsInProject = records => records.filter(t => inProject(t, c.state.projectCwd === "/projects/main" ? "main" : "other"));
  c.renderList();
  assert.deepEqual(c.cards(), ["parent"]);
  assert.deepEqual(c.rows().map(row => row.dataset.thread), ["child"]);
  const metadata = withClass(c.rows()[0], "agent-row-status")[0];
  assert.match(metadata.textContent, /foobar/);
  assert.equal(metadata.title, "Working folder: /projects/foobar");
  c.rows()[0].onclick(); assert.deepEqual(c.selected, ["child"]);
  // A closed/hidden creator doesn't strand its child or require its folder open.
  c.state.sessions = [child, unrelated]; c.renderList();
  assert.deepEqual(c.cards(), ["child"]);
  assert.ok(withClass(c.$("sessions"), "placement-label").some(label =>
    label.textContent === "foobar" && label.title === "Working folder: /projects/foobar"));
  // The execution folder does not grant membership in another Project.
  c.state.projectCwd = "/projects/foobar"; c.renderList();
  assert.deepEqual(c.cards(), []);
});

test("sidebar families retain their global count without introducing rows from another Project", () => {
  const parent = thread("parent", null, {workspace_project_id: "root"});
  const outside = thread("outside", "parent", {workspace_project_id: "other"});
  const c = harness([parent, outside]), opened = [];
  c.state.agentTreeController = {childCount: id => id === "parent" ? 1 : 0, open: id => opened.push(id)};
  c.threadsInProject = records => records.filter(t => t.workspace_project_id === "root");
  c.state.inventoryRevision = 1; c.renderList();
  assert.deepEqual(c.cards(), ["parent"]);
  assert.deepEqual(c.rows(), []);
  const control = withClass(c.$("sessions"), "agent-children-toggle")[0];
  assert.equal(control.textContent, "1 agent");
  control.onclick(); assert.deepEqual(opened, ["parent"]);
});
test("an orchestration escalation has one card with a link to the child and survives filtering", () => {
  const parent = thread("parent", null, {needs_attention: true, attention_reason: "blocked",
    attention_items: [{thread_id: "child", title: "child", action: "Approve the command"}],
    attention_target_thread_id: "child"});
  const child = thread("child", "parent", {needs_attention: true, response_state: "input",
    attention_reason: "blocked", attention_grouped_under: "parent"});
  const c = harness([parent, child]);
  assert.deepEqual(c.cards(), ["parent"]);
  const link = c.rows().find(row => row.textContent === "child · Approve the command");
  assert.ok(link);
  link.onclick();
  assert.deepEqual(c.selected, ["child"]);
  c.$("search").value = "child";
  c.renderList();
  assert.deepEqual(c.cards(), ["child"]);
});

test("only explicit orchestration creations nest across phases without changing counts or records", () => {
  const records = [thread("parent", null, {work_phase: "orchestrating"}), thread("dispatch", "parent", {creation_mode: null}),
    thread("orchestrated", "parent", {work_phase: "deployment", status: "running"}), thread("user")];
  const before = JSON.stringify(records), c = harness(records);
  assert.deepEqual(c.cards(), ["dispatch", "user", "parent"]);
  assert.deepEqual(c.rows().map(n => n.dataset.thread), ["orchestrated"]);
  assert.match(c.$("results-count").textContent, /^4 threads/);
  assert.equal(JSON.stringify(records), before);
  assert.equal(withClass(c.rows()[0], "agent-row-status")[0].textContent, "Unknown provider · Deploying");
  assert.equal(withClass(c.rows()[0], "sr-only")[0].textContent, "Working");
  assert.ok(c.rows()[0].className.split(" ").includes("working"));
  c.rows()[0].onclick(); assert.deepEqual(c.selected, ["orchestrated"]);
  assert.equal(withClass(c.$("sessions"), "agent-row").length, 1);
  assert.equal(withClass(c.threadCard(records[1]), "card-app-agent")[0].attrs["aria-label"], "App agent · Created by parent");
});

test("card menu exposes fork and group actions for the card rather than the selected conversation", async () => {
  const card = thread("card", null, {client: "codex", can_fork: true}), c = harness([card]);
  c.state.selected = "another";
  let items, forked, organized;
  c.state.threadActions = {showMenu: (_trigger, _title, choices) => { items = choices; }};
  c.forkThread = async (_onSuccess, id) => { forked = id; };
  c.organizeThread = async target => { organized = target; };
  const menu = () => {
    const element = c.threadCard(card);
    withClass(element, "card-more")[0].onclick({stopPropagation() {}});
    return items;
  };
  menu();
  assert.equal(Boolean(items.find(item => item.label === "Fork").disabled), false);
  await items.find(item => item.label === "Fork").run();
  await items.find(item => item.label === "Add to group").run();
  assert.equal(forked, "card");
  assert.equal(organized.thread_id, card.thread_id);
  assert.notEqual(organized, card);
  c.state.selected = "later-selection";
  forked = null;
  await items.find(item => item.label === "Fork").run();
  assert.equal(forked, null);
  c.state.selected = "another";
  assert.equal(c.state.selected, "another");
  assert.deepEqual(c.selected, []);
  card.project_id = "existing";
  assert.ok(menu().some(item => item.label === "Change group"));
  for (const client of ["codex", "claude"]) {
    card.client = client; card.can_fork = false;
    assert.equal(menu().find(item => item.label === "Fork").disabled, true);
  }
  card.can_fork = true; c.state.forking = true;
  assert.equal(menu().find(item => item.label === "Fork").disabled, true);
  const existingMenu = withClass(c.threadCard(card), "card-more")[0];
  c.state.forking = false;
  existingMenu.onclick({stopPropagation() {}});
  assert.equal(items.find(item => item.label === "Fork").disabled, false);
  card.client = "kimi";
  assert.equal(menu().some(item => item.label === "Fork"), false);
});

test("untagged and unknown creation modes stay separate regardless of reply or parent phase", () => {
  for (const creation_mode of [undefined, null, "dispatch", "unknown"]) {
    const c = harness([thread("parent", null, {work_phase: "orchestrating"}),
      thread("child", "parent", {creation_mode, reply_required: true, response_state: "reply"})]);
    assert.deepEqual(c.cards(), ["child", "parent"]);
    assert.equal(c.rows().length, 0);
  }
});

test("a standalone dispatched agent can create its own grouped orchestration", () => {
  const c = harness([thread("parent"), thread("dispatched", "parent", {creation_mode: null}), thread("nested", "dispatched")]);
  assert.deepEqual(c.cards(), ["dispatched", "parent"]);
  assert.deepEqual(c.rows().map(n => n.dataset.thread), ["nested"]);
});

test("collapse persists with count-free disclosure and styled unread child rows", () => {
  const c = harness([thread("parent"), thread("child", "parent", {status: "running", unread_result: true})]);
  let details = withClass(c.$("sessions"), "agent-children")[0];
  assert.equal(details.open, true);
  assert.equal(withClass(details, "agent-counts").length, 0);
  assert.equal(withClass(details, "agent-children-toggle")[0].attrs["aria-label"], "Agents created by parent · 1 agent · 1 working");
  assert.doesNotMatch(c.rows()[0].className, /response-unread/);
  assert.ok(walk(details).every(n => !/\d+ agents?|unread|read response/i.test(n.textContent || "")));
  details.open = false; details.ontoggle();
  c.state.sessions[1].status = "idle"; c.renderList();
  details = withClass(c.$("sessions"), "agent-children")[0];
  assert.equal(details.open, false);
  assert.match(c.rows()[0].className, /response-unread/);
  assert.equal(withClass(details, "agent-counts").length, 0);
  c.state.sessions[1].unread_result = false; c.renderList();
  assert.doesNotMatch(c.rows()[0].className, /response-unread/);
});

test("required input stays in Attention while routine agent replies remain nested", () => {
  const c = harness([thread("parent"), thread("answer", "parent", {response_state: "reply", unread_result: true, needs_attention: false}),
    thread("approval", "parent", {response_state: "input", attention_reason: "blocked"})]);
  assert.deepEqual(c.cards(), ["approval", "parent"]);
  assert.deepEqual(c.rows().map(n => n.dataset.thread), ["answer", "approval"]);
  const focusCard = c.threadCard(c.state.sessions[2], false, true);
  const origin = withClass(focusCard, "card-app-agent")[0];
  assert.equal(origin.attrs["aria-label"], "App agent · Created by parent"); origin.onclick(); assert.deepEqual(c.selected, ["parent"]);
  assert.ok(origin.parent.className.split(" ").includes("thread-card"), "creator belongs inside its Focus card");
  assert.ok(walk(c.$("sessions")).filter(n => n.tag === "button").every(n => !walk(n).slice(1).some(x => x.tag === "button")), "sidebar controls must not nest buttons");
});

test("every counted child response stays visible in Attention beside its idle parent", () => {
  for (const [response_state, attention_reason] of [["update", "findings"], ["update", "done"],
    ["update", "update"], ["reply", "reply"], ["action", "review"], ["failed", "blocked"]]) {
    const records = [thread("parent", null, {needs_attention: false}),
      thread("child", "parent", {response_state, attention_reason, needs_attention: true, unread_result: true})];
    const before = JSON.stringify(records), c = harness(records);
    assert.equal(c.threadViews.badges(records, {}).attention, 1);
    assert.deepEqual(c.cards(), ["child", "parent"], attention_reason);
    const attentionGroup = c.$("sessions").children.find(n => n.dataset.group === "priority");
    assert.ok(attentionGroup, attention_reason);
    assert.equal(JSON.stringify(records), before);
    c.$("view").value = "attention"; c.renderList();
    assert.deepEqual(c.cards(), ["child"]);
    c.$("view").value = "active";
    records[1].needs_attention = false; c.renderList();
    assert.equal(c.threadViews.badges(records, {}).attention, 0);
    assert.deepEqual(c.cards(), ["parent"]);
  }
});

test("findings stay in Attention through nested orchestration and return to nesting when snoozed", () => {
  const child = thread("findings", "middle", {needs_attention: true, response_state: "update", attention_reason: "findings"});
  const c = harness([thread("root"), thread("middle", "root"), child]);
  assert.deepEqual(c.cards(), ["findings", "root"]);
  child.snoozed = true; c.renderList();
  assert.deepEqual(c.cards(), ["root"]);
  assert.equal(c.threadViews.badges(c.state.sessions, {}).attention, 0);
});

test("missing, closed, differently placed and filtered creators never hide a child", () => {
  for (const parent of [null, thread("parent", null, {attention: "archived"}), thread("parent", null, {attention: "later"})]) {
    const c = harness([...(parent ? [parent] : []), thread("child", "parent")]);
    assert.deepEqual(c.cards(), ["child"]);
  }
  const c = harness([thread("parent", null, {work_phase: "planning", project_id: "a"}), thread("child", "parent", {project_id: "b"})]);
  for (const [control, value] of [["search", "child"], ["phase-filter", "investigation"], ["project", "b"]]) {
    c.$(control).value = value; c.renderList(); assert.deepEqual(c.cards(), ["child"]);
    c.$(control).value = "";
  }
});

test("nested spawns are navigable, malformed cycles stay visible, and unavailable origins cannot open", () => {
  const c = harness([thread("parent"), thread("child", "parent"), thread("grandchild", "child")]);
  assert.deepEqual(c.cards(), ["parent"]);
  assert.deepEqual(c.rows().map(n => n.dataset.thread), ["child", "grandchild"]);
  for (const items of [[thread("a", "b"), thread("b", "a")], [thread("a", "a")]]) {
    assert.equal(harness(items).cards().length, items.length);
  }
  const outside = harness([thread("child", "parent", {created_by: {title: "Outside workspace", available: false}})]);
  const origin = withClass(outside.threadCard(outside.state.sessions[0]), "card-app-agent")[0];
  assert.equal(origin.attrs["aria-disabled"], "true");
  origin.onclick(); assert.deepEqual(outside.selected, []);
});

test("app-agent identity and creator navigation use the shared card renderer in every state", () => {
  const c = harness([thread("parent")]);
  for (const creation_mode of ["orchestration", "dispatch", null]) {
    for (const attention of ["now", "later", "archived"]) {
      const child = thread("child", "parent", {creation_mode, attention});
      const before = JSON.stringify(child);
      for (const inAttention of [true, false]) {
        const card = c.threadCard(child, false, inAttention);
        const icon = withClass(card, "card-app-agent")[0];
        assert.ok(icon, creation_mode + " / " + attention);
        assert.equal(icon.children[0].tag, "svg");
        assert.equal(icon.attrs["aria-label"], "App agent · Created by parent");
        assert.equal(withClass(card, "agent-origin").length, 0);
        let stopped = false;
        icon.onclick({stopPropagation() { stopped = true; }});
        assert.equal(stopped, true);
        assert.equal(c.selected.at(-1), "parent");
        assert.ok(walk(card).filter(n => n.tag === "button").every(n => !walk(n).slice(1).some(x => x.tag === "button")));
      }
      assert.equal(JSON.stringify(child), before);
    }
  }
  assert.equal(withClass(c.threadCard(thread("direct")), "card-app-agent").length, 0);
});

test("pinned agents remain directly accessible in List Pinned and Later and Closed support grouping", () => {
  const c = harness([thread("parent"), thread("child", "parent", {pinned: true})]);
  const list = c.WorkingSet.listSections(c.state.sessions, {now: 100, workspace: "/work"});
  assert.deepEqual(list.sections.pinned.map(t => t.thread_id), ["child"]);
  for (const [placement, view] of [["later", "later"], ["archived", "archived"]]) {
    c.state.sessions.forEach(t => t.attention = placement); c.$("view").value = view; c.renderList();
    assert.deepEqual(c.cards(), ["parent"]); assert.equal(c.rows().length, 1);
    assert.ok(walk(c.$("sessions")).filter(n => n.tag === "button").every(n => !walk(n).slice(1).some(x => x.tag === "button" || x.tag === "details")));
  }
});

test("agents group under their current supervisor, and the user's agents stand alone", () => {
  const moved = thread("moved", "lead", {supervisor_thread_id: "next"});
  const orphan = thread("orphan", "lead", {supervisor_thread_id: null, supervised_by_user: true});
  const kept = thread("kept", "lead", {supervisor_thread_id: "lead"});
  const c = harness([thread("lead"), thread("next"), moved, orphan, kept]);
  assert.deepEqual(c.cards().sort(), ["lead", "next", "orphan"]);
  const groups = walk(c.$("sessions")).filter(n => n.className.split(" ").includes("agent-thread-group"));
  const membership = Object.fromEntries(groups.map(group => [walk(group).find(n => n.className?.split(" ").includes("session"))?.dataset.thread,
    withClass(group, "agent-row").map(row => row.dataset.thread).sort()]));
  assert.deepEqual(membership.next, ["moved"]);
  assert.deepEqual(membership.lead, ["kept"]);
});

test("sidebar agent rows share the needs-you rule: a dismissed request clears, and only escalations count for the parent", () => {
  const request = {response_state: "input", attention_reason: "review", needs_attention: true, unhandled_response: true,
    can_handle_response: true, checkpoint: {id: 4, phase: "planning", next_actor: "user", next_action: "Choose"}};
  const c = harness([thread("parent"), thread("child", "parent", request)]);
  const row = () => c.rows().find(r => r.dataset.thread === "child");
  const label = () => walk(row()).map(n => n.textContent || "").join(" ");
  const counts = () => walk(withClass(c.$("sessions"), "agent-children")[0]).filter(n => n.className === "agent-counts").map(n => n.textContent);
  assert.match(row().className, /needs-attention/, "the child's own open request marks its row, as in the tree");
  assert.deepEqual(counts(), [], "a child's saved request does not count toward its parent");
  // Dismissed in the thread: the backend records the handled checkpoint and clears needs_attention.
  Object.assign(c.state.sessions[1], {handled_checkpoint_id: 4, needs_attention: false, can_handle_response: false});
  c.renderList();
  assert.doesNotMatch(row().className, /needs-attention/);
  assert.doesNotMatch(label(), /Blocked|Review requested/, "a dismissed request reads as the agent's phase");
  Object.assign(c.state.sessions[1], {status: "needs input", needs_attention: true});
  c.renderList();
  assert.match(row().className, /needs-attention/);
  assert.deepEqual(counts(), ["1 needs you"], "a live approval escalates to the parent");
});

test("orchestrated and standalone attention items follow stakes-first priority order regardless of timestamps", () => {
  const c = harness([
    thread("parent", null, {needs_attention: false}),
    thread("child-done", "parent", {response_state: "update", attention_reason: "done", needs_attention: true, attention_since: 900}),
    thread("child-findings", "parent", {response_state: "update", attention_reason: "findings", needs_attention: true, attention_since: 800}),
    thread("child-review", "parent", {response_state: "action", attention_reason: "review", needs_attention: true, attention_since: 200}),
    thread("child-stalled", "parent", {status: "stalled", needs_attention: true, attention_since: 100}),
  ]);
  assert.deepEqual(c.cards(), ["child-stalled", "child-review", "child-findings", "child-done", "parent"]);
});
