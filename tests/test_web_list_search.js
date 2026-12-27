"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");
const threadGrouping = require("../plugins/agent-coord/scripts/agent_coord/web/thread-groups.js");
const threadOrganization = require("../plugins/agent-coord/scripts/agent_coord/web/organization.js");
const {threadViews} = require("../plugins/agent-coord/scripts/agent_coord/web/views.js");

const thread = (id, extra = {}) => ({thread_id: id, title: id, attention: "now", response_state: "working",
  created_at: 1, checkpoint: {phase: "implementation"}, ...extra});
class Element {
  constructor(text = "", className = "") { this.textContent = text; this.className = className; this.dataset = {};
    this.children = []; this.attributes = {}; this.value = ""; this.classList = {toggle() {}}; }
  append(...children) { for (const child of children) { child.parent = this; this.children.push(child); } }
  replaceChildren(...children) { this.children = []; this.append(...children); }
  setAttribute(key, value) { this.attributes[key] = value; }
}
function setup(threads, {layout, search}) {
  const controls = {};
  const $ = id => controls[id] ||= new Element();
  $("view").value = "active"; $("group-by").value = "phase"; $("welcome").hidden = true;
  const rendered = [];
  const c = {state: {sessions: threads, selected: null, pinning: new Set(), updatingThreads: new Set(),
      overviewLayout: {mode: layout}, organization: {projects: []}},
    $, node: (tag, text, cls) => new Element(text, cls), groupHeading: label => new Element(label),
    document: {activeElement: null}, conversationSearch: search, threadGrouping, threadOrganization, threadViews,
    threadsInProject: items => items, agentThreadTree: items => ({roots: items}),
    agentThreadCard: item => new Element(item.title),
    renderClosedToggle() {}, renderStatus() {}, savedViews: {activeId: "all", render() {}, persist() {}}};
  vm.createContext(c);
  vm.runInContext(source.slice(source.indexOf("function renderList()"), source.indexOf("function agentThreadTree(")), c);
  const original = c.renderOverviewLayout;
  c.renderOverviewLayout = (items, ...rest) => { rendered.push(items.map(t => t.thread_id)); return original(items, ...rest); };
  vm.runInContext("renderOverviewLayout = this.renderOverviewLayout;", c);
  return {c, $, rendered};
}

test("a List search keeps the List and filters its rows to title and saved-message matches", () => {
  const search = {update: () => false, matches: () => new Set(["body", "closed-body"])};
  const threads = [thread("Jev rollout"), thread("body", {title: "Unrelated title"}), thread("other"),
    thread("closed-body", {attention: "archived"})];
  const {c, $, rendered} = setup(threads, {layout: "list", search});
  $("search").value = "jev";
  c.renderList();
  assert.deepEqual(rendered.at(-1), ["Jev rollout", "body"], "a closed message match stays outside the active List");
  assert.equal($("thread-list-overview").hidden, false, "the List overview stays visible during a search");
  assert.match($("results-count").textContent, /^2 threads/);
});

test("a List search filters by title before saved-message matches arrive", () => {
  const search = {update: () => false, matches: () => null};
  const {c, $, rendered} = setup([thread("Jev rollout"), thread("body")], {layout: "list", search});
  $("search").value = "jev";
  c.renderList();
  assert.deepEqual(rendered.at(-1), ["Jev rollout"]);
});

test("other layouts still hand an active query to the conversation results", () => {
  const search = {update: () => true, matches: () => new Set(["body"])};
  const {c, $, rendered} = setup([thread("Jev rollout"), thread("body")], {layout: "atlas", search});
  $("search").value = "jev";
  c.renderList();
  assert.deepEqual(rendered, []);
  assert.equal($("thread-list-overview").hidden, true);
});

const {Search} = require("../plugins/agent-coord/scripts/agent_coord/web/conversation-search.js");
function listLookup(api) {
  const controls = {};
  const document = {getElementById: id => controls[id] ||= new Element()};
  const search = new Search({document, api, filters: () => ({}), presentation: () => "list"});
  document.getElementById("search").value = "pending";
  search.update();
  clearTimeout(search.timer);
  return search;
}
const coverage = {threads: 2, saved_histories: 2, partial_histories: 0, missing_histories: 0};

test("a List retry retains the first passage, cursor and five-page budget", async () => {
  const calls = [];
  const search = listLookup(async path => {
    calls.push(new URLSearchParams(path.split("?")[1]).get("cursor"));
    if (calls.length === 2) throw new Error("offline");
    return {items: [{thread_id: "a", matches: [{excerpt: "passage " + calls.length}]}],
      next_cursor: "next /+" + calls.length, coverage};
  });
  await search.collect(search.signature.slice(5), search.serial);
  assert.equal(search.listResult.status, "failed");
  assert.deepEqual([...search.matches()], ["a"]);
  const retry = search.retryList();
  assert.equal(search.listResult.status, "pending");
  assert.equal(search.listResult.items.size, 1);
  assert.equal(search.retryList(), undefined);
  await retry;
  assert.deepEqual(calls, [null, "next /+1", "next /+1", "next /+3", "next /+4", "next /+5"]);
  assert.equal(search.listResult.status, "truncated");
  assert.equal(search.listResult.items.get("a").matches[0].excerpt, "passage 1");
});

test("a List lookup distinguishes unknown and partial history from a complete empty search", async () => {
  for (const [value, status] of [[undefined, "limited"], [{...coverage, partial_histories: 1}, "limited"],
    [{...coverage, missing_histories: 1, saved_histories: 1}, "limited"], [coverage, "ready"]]) {
    const search = listLookup(async () => ({items: [], coverage: value}));
    await search.collect(search.signature.slice(5), search.serial);
    assert.equal(search.listResult.status, status);
    assert.equal(search.matches().size, 0);
    search.$("search").value = "";
    search.update();
    assert.equal(search.listResult, null);
  }
});

test("List coverage names the backend scope independently of local match counts", async () => {
  const cases = [
    [{...coverage, threads: 1, saved_histories: 1}, "1 thread in scope · Saved messages included"],
    [{...coverage, threads: 0, saved_histories: 0}, "0 threads in scope"],
    [{...coverage, partial_histories: 1}, "2 threads in scope · Saved messages included · 1 partial history"],
    [{...coverage, saved_histories: 0, missing_histories: 2}, "2 threads in scope · 2 without searchable messages"],
    [{threads: 4}, "4 threads in scope · History coverage uncertain"],
    [null, "History coverage uncertain"],
    [{...coverage, missing_histories: -1}, "2 threads in scope · History coverage uncertain"],
    [{...coverage, saved_histories: 1}, "2 threads in scope · History coverage uncertain"],
    [{...coverage, saved_histories: 3}, "2 threads in scope · History coverage uncertain"],
  ];
  for (const [value, text] of cases) {
    const search = listLookup(async () => ({items: [], coverage: value}));
    await search.collect(search.signature.slice(5), search.serial);
    assert.equal(search.listResult.coverage, text);
    assert.equal(search.listResult.includesSaved, text.includes("Saved messages included"));
    assert.equal(search.listResult.compactCoverage, value?.threads === 1 ? "Searched 1 thread & saved messages" : "");
  }
});

test("earlier List coverage remains qualified after a failed page and a changed retry", async () => {
  let calls = 0;
  const search = listLookup(async () => {
    if (++calls === 1) return {items: [], coverage: {...coverage, partial_histories: 1}, next_cursor: "second"};
    if (calls === 2) throw new Error("offline");
    return {items: [], coverage};
  });
  await search.collect(search.signature.slice(5), search.serial);
  assert.match(search.listResult.coverage, /1 partial history/);
  assert.equal(search.listResult.status, "failed");
  await search.retryList();
  assert.equal(search.listResult.status, "limited");
  assert.equal(search.listResult.coverageChanged, true);
});
