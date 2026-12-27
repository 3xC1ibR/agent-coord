"use strict";
const test = require("node:test"), assert = require("node:assert/strict");
const {Search, parameters, highlight} = require("../plugins/agent-coord/scripts/agent_coord/web/conversation-search.js");
class Element {
  constructor(tag = "div") { this.tag = tag; this.children = []; this.hidden = false; this.value = ""; this.textContent = ""; }
  get textContent() { return this.children.length ? this.children.map(child => child.textContent ?? child).join("") : this.text; }
  set textContent(value) { this.children = []; this.text = String(value); }
  focus() { this.ownerDocument.activeElement = this; }
  scrollIntoView(options) { this.scrolled = options; }
  querySelector(tag) {
    for (const child of this.children) {
      const result = child.tag === tag ? child : child.querySelector?.(tag);
      if (result) return result;
    }
    return null;
  }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
}
function setup(api = async () => ({items: [], coverage: {saved_histories: 0, threads: 0}})) {
  const elements = new Map();
  const document = {getElementById: id => { if (!elements.has(id)) elements.set(id, Object.assign(new Element(), {ownerDocument: document})); return elements.get(id); },
    createElement: tag => Object.assign(new Element(tag), {ownerDocument: document}), createTextNode: text => Object.assign(new Element("#text"), {textContent: text})};
  const $ = document.getElementById;
  $("search-scope").value = "all";
  const search = new Search({document, api, filters: () => ({show: "active", repository: "repo"})});
  return {search, $, document};
}
test("all scope ignores current view, current scope includes its filters", () => {
  const f = {show: "archived", repository: "repo", project: "group", phase: "planning", project_cwd: "/work/current"};
  const all = new URLSearchParams(parameters(" Jev ", "all", true, f));
  assert.equal(all.get("q"), "Jev"); assert.equal(all.get("my_messages"), "true");
  assert.equal(all.has("repository"), false);
  assert.equal(all.get("project_cwd"), "/work/current");
  const global = new URLSearchParams(parameters("Jev", "all_projects", true, f));
  assert.equal(global.get("my_messages"), "true");
  for (const key of ["project_cwd", "project", "repository", "phase", "show"]) assert.equal(global.has(key), false);
  const current = new URLSearchParams(parameters("Jev", "current", false, f));
  assert.equal(current.get("show"), "archived"); assert.equal(current.get("phase"), "planning");
});
test("project scopes forward the Project identity the app supplies", () => {
  const f = {show: "active", workspace_project_id: "project-7"};
  assert.equal(new URLSearchParams(parameters("Jev", "all", false, f)).get("workspace_project_id"), "project-7");
  assert.equal(new URLSearchParams(parameters("Jev", "current", false, f)).get("workspace_project_id"), "project-7");
  assert.equal(new URLSearchParams(parameters("Jev", "all_projects", false, f)).has("workspace_project_id"), false);
});
test("highlight treats HTML and regex punctuation as text", () => {
  const {document} = setup(), el = new Element();
  highlight(document, el, "<img onerror=oops> use Jev and a+b", "jev a+b");
  assert.equal(el.children.map(x => x.textContent).join(""), "<img onerror=oops> use Jev and a+b");
  assert.deepEqual(el.children.filter(x => x.tag === "mark").map(x => x.textContent), ["Jev", "a+b"]);
  assert.equal(el.children.some(x => x.tag === "img"), false);
});
test("late responses cannot overwrite newer search or a cleared query", async () => {
  const pending = [];
  const {search, $} = setup(() => new Promise(resolve => pending.push(resolve)));
  $("search").value = "old"; search.update(); clearTimeout(search.timer);
  const old = search.fetch(search.signature, search.serial);
  $("search").value = "new"; search.update(); clearTimeout(search.timer);
  pending[0]({items: [{thread_id: "wrong"}], coverage: {}}); await old;
  assert.deepEqual(search.items, []);
  const next = search.fetch(search.signature, search.serial);
  $("search").value = ""; assert.equal(search.update(), false);
  pending[1]({items: [{thread_id: "wrong-again"}], coverage: {}}); await next;
  assert.equal($("conversation-results").hidden, true); assert.equal($("overview").hidden, false);
  assert.deepEqual(search.items, []);
});
test("results expose coverage, message links, escaped excerpts and pagination", async () => {
  const match = {role: "user", timestamp: 1234, excerpt: "can we use Jev?", url: "agentcoord://thread/t?turn=a&item=b"};
  const item = {thread_id: "t", title: "Thread", attention: "archived", client: "codex", matches: [match], message_count: 5};
  const {search, $} = setup(async () => ({items: [item], next_cursor: "next", coverage: {threads: 3, saved_histories: 1, missing_histories: 1, partial_histories: 1}}));
  $("search").value = "jev"; search.update(); clearTimeout(search.timer);
  await search.fetch(search.signature, search.serial);
  assert.match($("search-status").textContent, /including closed/);
  assert.equal($("search-limitations").textContent, "1 partial history · 1 without searchable messages");
  assert.equal($("search-more").hidden, false);
  const card = $("search-hits").children[0];
  const messages = card.children.at(-1);
  assert.equal(messages.children.find(c => c.className === "search-excerpt").href, match.url);
  assert.equal($("search-total").textContent, "1+ matching conversations");
  await search.fetch(search.signature, search.serial, "next");
  assert.equal($("search-hits").children[0], card);
  assert.equal(search.items.length, 1);
  assert.match(messages.children.at(-1).textContent, /showing the best 1/);
});
test("empty project results offer an all-project search with the same query", async () => {
  const {search, $, document} = setup();
  $("search").value = "remember this"; search.update(); clearTimeout(search.timer);
  await search.fetch(search.signature, search.serial);
  const expand = $("search-hits").children.find(child => child.tag === "button");
  assert.equal(expand.textContent, "Search all projects");
  expand.onclick(); clearTimeout(search.timer);
  assert.equal(document.activeElement, $("search-scope"));
  assert.equal($("search").value, "remember this");
  assert.equal($("search-scope").value, "all_projects");
  await search.fetch(search.signature, search.serial);
  assert.match($("search-status").textContent, /All projects, including closed/);
  assert.equal($("search-hits").children.some(child => child.tag === "button"), false);
});
test("the List presentation keeps the overview and collects matching thread IDs across pages", async () => {
  const calls = [];
  const pages = {"": {items: [{thread_id: "a"}, {thread_id: "b"}], next_cursor: "p2"}, p2: {items: [{thread_id: "c"}], next_cursor: null}};
  const elements = new Map();
  const document = {getElementById: id => { if (!elements.has(id)) elements.set(id, new Element()); return elements.get(id); },
    createElement: tag => new Element(tag), createTextNode: text => Object.assign(new Element("#text"), {textContent: text})};
  const $ = document.getElementById;
  $("search-scope").value = "all_projects";
  let notified = 0;
  const search = new Search({document, filters: () => ({show: "active", project_cwd: "/work"}), presentation: () => "list",
    onMatches: () => notified++,
    api: async path => { calls.push(path); return pages[new URLSearchParams(path.split("?")[1]).get("cursor") || ""]; }});
  $("search").value = "jev";
  assert.equal(search.update(), false, "the List renders its own rows");
  assert.equal($("conversation-results").hidden, true);
  assert.equal($("search-options").hidden, true);
  assert.equal($("overview").hidden, false);
  assert.equal(search.matches(), null);
  assert.equal(search.update(), false); clearTimeout(search.timer);
  await search.collect(search.signature.slice(5), search.serial);
  assert.deepEqual([...search.matches()].sort(), ["a", "b", "c"]);
  assert.equal(notified, 1);
  const first = new URLSearchParams(calls[0].split("?")[1]);
  assert.equal(first.get("scope"), "current", "matches stay within the visible view, not the card scope selector");
  assert.equal(first.get("show"), "active");
  $("search").value = ""; search.update();
  assert.equal(search.matches(), null);
});
test("a stale List search cannot publish matches for a newer query", async () => {
  const pending = [];
  const {document} = setup();
  const $ = document.getElementById;
  let notified = 0;
  const search = new Search({document, filters: () => ({show: "active"}), presentation: () => "list",
    onMatches: () => notified++, api: () => new Promise(resolve => pending.push(resolve))});
  $("search").value = "old"; search.update(); clearTimeout(search.timer);
  const old = search.collect(search.signature.slice(5), search.serial);
  $("search").value = "new"; search.update(); clearTimeout(search.timer);
  pending[0]({items: [{thread_id: "wrong"}], next_cursor: null}); await old;
  assert.equal(search.matches(), null);
  assert.equal(notified, 0);
});
test("leaving the List restores result cards for the same query", () => {
  let layout = "list";
  const {document} = setup();
  const $ = document.getElementById;
  const search = new Search({document, api: async () => ({items: [], coverage: {}}), filters: () => ({show: "active"}), presentation: () => layout});
  $("search").value = "jev";
  assert.equal(search.update(), false); clearTimeout(search.timer);
  layout = "atlas";
  assert.equal(search.update(), true); clearTimeout(search.timer);
  assert.equal($("conversation-results").hidden, false);
  assert.equal($("overview").hidden, true);
});

test("paging advances to the first new conversation only while More conversations owns focus", async () => {
  const item = id => ({thread_id: id, title: id, url: "agentcoord://thread/" + id, matches: [], summary: "text"});
  const coverage = {threads: 1, saved_histories: 1};
  for (const moved of [true, false]) {
    const requests = [];
    const {search, $, document} = setup(() => new Promise(resolve => requests.push(resolve)));
    $("search").value = "text"; search.update(); clearTimeout(search.timer);
    const first = search.fetch(search.signature, search.serial);
    requests[0]({items: [item("a")], next_cursor: "more", coverage});
    await first;
    const more = $("search-more");
    more.focus();
    const page = more.onclick();
    more.onclick();
    assert.equal(requests.length, 2);
    const original = $("search-hits").querySelector("a");
    if (moved) original.focus();
    requests[1]({items: [item("a"), item("b"), item("b")], coverage});
    await page;
    const cards = $("search-hits").children;
    assert.equal(cards.length, 2);
    const added = cards[1].querySelector("a");
    assert.equal(added.href, item("b").url);
    assert.equal(document.activeElement, moved ? original : added);
    assert.equal(Boolean(added.scrolled), !moved);
    assert.equal(more.hidden, true);
  }
});

test("retry remains reachable and respects focus moved during the request", async () => {
  let attempts = 0;
  const {search, $, document} = setup(async () => {
    if (!attempts++) throw Error("Unavailable");
    return {items: [{thread_id: "a", title: "A", matches: [], summary: "result"}], coverage: {threads: 1, saved_histories: 1}};
  });
  $("search").value = "result"; search.update(); clearTimeout(search.timer);
  await search.fetch(search.signature, search.serial);
  const retry = $("search-retry");
  retry.focus(); retry.onclick(); clearTimeout(search.timer);
  assert.equal(retry.hidden, false);
  const response = search.fetch(search.signature, search.serial);
  $("search").focus();
  await response;
  assert.equal(document.activeElement, $("search"));
  assert.equal($("search-total").textContent, "1 matching conversation");
  assert.equal($("results-count").textContent, "1 matching conversation");
  assert.equal($("search-scope-count").textContent, "1 conversation in scope");
  assert.equal($("search-saved-count").textContent, " · 1 with saved history");
});

test("history limits distinguish partial and missing counts without assuming complete coverage", () => {
  const {search, $} = setup();
  for (const [saved, partial, missing, expected] of [
    [2, 1, 0, "1 partial history"],
    [0, 0, 1, "1 without searchable messages"],
    [0, 2, 3, "2 partial histories · 3 without searchable messages"],
    [79, 2, 3, "2 partial histories · 3 without searchable messages"],
    [123456, 7890, 1234, "7890 partial histories · 1234 without searchable messages"],
    [4, 0, 0, ""],
    [0, 0, 0, ""],
  ]) {
    const threads = saved + partial + missing;
    search.renderCoverage({threads, saved_histories: saved, partial_histories: partial, missing_histories: missing});
    assert.equal($("search-limitations").textContent, expected);
    const noun = threads === 1 ? "conversation" : "conversations";
    assert.equal($("search-scope-count").textContent, `${threads} ${noun} in scope`);
    assert.equal($("search-saved-count").textContent, ` · ${saved} with saved history`);
    assert.equal($("search-status").textContent, "This project, including closed. Sessions outside Ribbon Field are not included.");
  }
  for (const coverage of [null, {}, {threads: 3, saved_histories: 2, partial_histories: 0, missing_histories: 0}]) {
    search.renderCoverage(coverage);
    assert.match($("search-limitations").textContent, /uncertain/);
    assert.doesNotMatch($("search-status").textContent, /undefined|null/);
    assert.equal($("search-scope-count").textContent, coverage?.threads ? "3 conversations in scope" : "");
  }
});

test("page failure, delayed retry and a new query keep feedback and coverage separate", async () => {
  const requests = [];
  const {search, $, document} = setup(path => new Promise((resolve, reject) => requests.push({path, resolve, reject})));
  const coverage = {threads: 3, saved_histories: 1, partial_histories: 0, missing_histories: 2};
  const item = {thread_id: "a", title: "A", matches: [], summary: "result"};
  $("search").value = "result"; search.update(); clearTimeout(search.timer);
  const first = search.fetch(search.signature, search.serial);
  requests[0].resolve({items: [item], coverage, next_cursor: "next page"});
  await first;
  const detail = $("search-status").textContent;
  const more = $("search-more");
  more.focus();
  assert.equal(more.textContent, "More conversations");
  const page = more.onclick();
  assert.equal(more.textContent, "Loading more conversations…");
  requests[1].reject(Error("Page unavailable"));
  await page;
  assert.equal(document.activeElement, more);
  assert.equal($("search-page-status").textContent, "Page unavailable");
  assert.equal(more.textContent, "Retry loading conversations");
  assert.equal($("search-status").textContent, detail);
  const retry = more.onclick();
  assert.equal(requests[1].path, requests[2].path);
  assert.equal($("search-page-status").textContent, "");
  assert.equal(more.textContent, "Loading more conversations…");
  assert.equal($("search-scope-count").textContent, "3 conversations in scope");
  assert.equal($("search-limitations").textContent, "2 without searchable messages");
  $("search").focus();
  requests[2].resolve({items: [{...item, thread_id: "b"}], coverage: {...coverage, partial_histories: 2, missing_histories: 0}});
  await retry;
  assert.equal(document.activeElement, $("search"));
  assert.equal($("search-limitations").textContent, "2 partial histories");
  assert.equal($("search-hits").children.length, 2);
  $("search").value = "different"; search.update(); clearTimeout(search.timer);
  assert.equal($("search-limitations").textContent, "");
  assert.equal($("search-scope-count").textContent, "");
  assert.equal($("search-saved-count").textContent, "");
  assert.match($("search-status").textContent, /Searching/);
  const failed = search.fetch(search.signature, search.serial);
  requests[3].reject(Error("Search failed"));
  await failed;
  assert.equal($("search-status").textContent, "Search failed");
  assert.equal($("search-limitations").textContent, "");
});

test("scope size is independent of matches, even without any saved messages", async () => {
  const coverage = {threads: 84, saved_histories: 0, partial_histories: 0, missing_histories: 84};
  const item = {thread_id: "example", title: "Library", url: "agentcoord://thread/example",
    context_match: true, matches: [], summary: "Library hours"};
  for (const items of [[], [item]]) {
    const {search, $} = setup(async () => ({items, coverage}));
    $("search").value = "Library"; search.update(); clearTimeout(search.timer);
    await search.fetch(search.signature, search.serial);
    assert.equal($("search-total").textContent, items.length ? "1 matching conversation" : "No matching conversations");
    assert.equal($("search-scope-count").textContent, "84 conversations in scope");
    assert.equal($("search-limitations").textContent, "84 without searchable messages");
    if (items.length) assert.equal($("search-hits").querySelector("a").href, item.url);
  }
});

test("invalid history counts never display impossible totals as known coverage", () => {
  const {search, $} = setup();
  search.renderCoverage({threads: 2, saved_histories: 3, partial_histories: 1, missing_histories: -2});
  assert.equal($("search-scope-count").textContent, "2 conversations in scope");
  assert.equal($("search-limitations").textContent, "1 partial history · History coverage uncertain");
  assert.equal($("search-saved-count").textContent, "");
  search.renderCoverage({threads: -1, partial_histories: 2, missing_histories: 3});
  assert.equal($("search-scope-count").textContent, "");
  assert.equal($("search-limitations").textContent, "2 partial histories · 3 without searchable messages · History coverage uncertain");
});

test("overlapping history counts are reported as supplied, without deriving missing histories", () => {
  const {search, $} = setup();
  search.renderCoverage({threads: 3, saved_histories: 2, partial_histories: 1, missing_histories: 1});
  assert.equal($("search-scope-count").textContent, "3 conversations in scope");
  assert.equal($("search-limitations").textContent, "1 partial history · 1 without searchable messages");
  search.renderCoverage({threads: 3, saved_histories: 2, partial_histories: 1});
  assert.equal($("search-limitations").textContent, "1 partial history · History coverage uncertain");
});

test("message jumps belong to their conversation and preserve the supplied best matches", async () => {
  const url = "agentcoord://thread/example?database=db";
  const matches = ["user", "assistant"].map((role, index) => ({
    role, timestamp: null, excerpt: "<b>catalog</b> a+b", url: url + "&turn=turn-3&item=" + index,
  }));
  const item = {thread_id: "example", title: "Catalog", url, matches, context_match: true, message_count: 9};
  const {search, $} = setup(async () => ({items: [item, {...item, thread_id: "context", url: url + "2",
    matches: [], message_count: 0, summary: "Catalog details", context_match: true}]}));
  $("search").value = "catalog a+b"; search.update(); clearTimeout(search.timer);
  await search.fetch(search.signature, search.serial);
  const [matched, context] = $("search-hits").children;
  assert.equal(matched.querySelector("a").href, url);
  const messages = matched.children[1];
  const links = messages.children.filter(n => n.tag === "a");
  assert.deepEqual(links.map(a => a.href), matches.map(m => m.url));
  for (const link of links) {
    assert.match(link.textContent, /Date unavailable.*Go to message/);
    assert.equal(link.children.at(-1).textContent, matches[0].excerpt);
    assert.equal(link.querySelector("b"), null);
    assert.equal(link.querySelector("a"), null);
  }
  assert.match(messages.textContent, /Also matches conversation details/);
  assert.match(context.children[1].textContent, /^Conversation detailsCatalog details/);
  assert.match(messages.textContent, /9 matching messages · showing the best 2/);
  assert.equal(context.children[1].querySelector("a"), null);
  assert.doesNotMatch(context.textContent, /Go to message/);
});

test("empty results suggest a change that can broaden the current search", async () => {
  for (const scope of ["current", "all", "all_projects"]) {
    for (const mine of [false, true]) {
      for (const [query, advice] of [
        ["  microfilm  ", "Try a different word."],
        ["   catalog  CATALOG ", "Try a different word."],
        ["  catalog   index  ", "Try fewer words."],
      ]) {
        const {search, $} = setup();
        $("search").value = query;
        $("search-mine").checked = mine;
        $("search-scope").value = scope;
        search.update(); clearTimeout(search.timer);
        await search.fetch(search.signature, search.serial);
        const children = $("search-hits").children;
        assert.equal(children.at(-1).textContent, mine ? "Turn off My messages to include replies." : advice);
        assert.equal(children[0].tag === "button", scope !== "all_projects");
        assert.equal($("search").value, query);
        assert.equal($("search-scope").value, scope);
        assert.equal($("search-mine").checked, mine);
      }
    }
  }
});

test("only reported history exception counts receive emphasis", () => {
  const {search, $} = setup();
  const notices = $("search-limitations");
  search.renderCoverage({threads: 12, saved_histories: 4, partial_histories: 1, missing_histories: 7});
  const [partial, separator, missing] = notices.children;
  assert.equal(partial.querySelector("strong").textContent, "1");
  assert.equal(partial.textContent, "1 partial history");
  assert.equal(separator.className, "search-separator");
  assert.equal(missing.querySelector("strong").textContent, "7");
  assert.equal(missing.textContent, "7 without searchable messages");
  search.renderCoverage({threads: 12, saved_histories: 10, partial_histories: 2});
  assert.equal(notices.textContent, "2 partial histories · History coverage uncertain");
  assert.equal(notices.children.at(-1).querySelector("strong"), null);
  search.renderCoverage(null);
  assert.equal(notices.querySelector("strong"), null);
});

test("changing either search control retains the other restriction across query edits", () => {
  const {search, $} = setup();
  const scope = $("search-scope"), author = $("search-mine"), query = $("search");
  query.value = "catalog";
  try {
    for (const value of ["all_projects", "current", "all"]) {
      scope.value = value;
      scope.onchange();
      for (const checked of [true, false]) {
        author.checked = checked;
        author.onchange();
        const filters = new URLSearchParams(search.signature);
        assert.equal(filters.get("scope"), value);
        assert.equal(filters.get("my_messages"), String(checked));
        query.value += "s";
        search.update();
        filters.set("q", query.value);
        assert.equal(search.signature, filters.toString());
        assert.equal(scope.value, value);
        assert.equal(author.checked, checked);
      }
    }
  } finally {
    clearTimeout(search.timer);
  }
});

test("search controls label the native selector and explain the author restriction", () => {
  const html = require("node:fs").readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/index.html"), "utf8");
  const options = html.match(/<div id="search-options"[^>]*>([\s\S]*?)<\/div>/)[1];
  assert.doesNotMatch(options, /aria-(?:label|labelledby|description|describedby)=/);
  assert.match(options, /<label [^>]*for="search-scope"[^>]*>Search in<\/label>/);
  assert.match(options, /<select id="search-scope">/);
  assert.match(options, /<label for="search-mine">\s*<input [^>]*type="checkbox"[^>]*>\s*My messages only\s*<\/label>/);
  assert.deepEqual(Array.from(options.matchAll(/<option value="([^"]+)">([^<]+)<\/option>/g), match => match.slice(1)), [
    ["all", "This project, including closed"],
    ["all_projects", "All projects, including closed"],
    ["current", "Current view"],
  ]);
});

test("the native scope selector fills the filter cell vertically and includes the arrow inset", () => {
  const css = require("node:fs").readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/conversation-search.css"), "utf8");
  const rules = Array.from(css.matchAll(/\.search-filters select\s*\{([^}]*)\}/g), match => match[1]).join("\n");
  // WebKit ignores min-height alone on the native popup control.
  assert.match(rules, /align-self:\s*stretch/);
  assert.match(rules, /\bwidth:\s*100%/);
  // Margins leave the visible end of the field targeting the wrapper.
  assert.doesNotMatch(rules, /\bmargin(?:-[\w-]+)?\s*:/);
  assert.match(rules, /border-inline-end:\s*var\(--space-2\) solid transparent/);
  assert.match(rules, /border-inline-end-width:\s*var\(--space-1\)/);
});

test("the phone scope caption repeats the native name without intercepting selector taps", () => {
  const {readFileSync} = require("node:fs");
  const html = readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/index.html"), "utf8");
  const css = readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/conversation-search.css"), "utf8");
  const name = html.match(/<label for="search-scope"[^>]*>([^<]+)<\/label>/)[1];
  assert.equal(html.match(/<span class="search-scope-inset" aria-hidden="true">([^<]+)<\/span>/)[1], name);
  assert.match(css, /\.search-scope-inset\s*\{[^}]*pointer-events:\s*none/);
  assert.match(css, /@container search-scope \(min-width: [\d.]+em\)\s*\{\s*\.search-filters select\s*\{[^}]*border-inline-start:/);
});

test("only stacked phone filters reclaim space above results and keep Refresh clear", () => {
  const {readFileSync} = require("node:fs");
  const css = readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/conversation-search.css"), "utf8");
  const tokens = readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/tokens.css"), "utf8");
  const pixels = token => Number(tokens.match(new RegExp(token + ":\\s*(\\d+)px"))[1]);
  const margin = rule => pixels(css.match(rule)[1]);
  const compact = margin(/@container \(max-width: 639px\)\s*\{\s*\.search-options\s*\{[^}]*margin-bottom: var\((--space-\d+)\)/);
  const stacked = margin(/@container \(width < 360px\)\s*\{\s*\.search-options\s*\{[^}]*margin-bottom: var\((--space-\d+)\)/);
  const overlap = margin(/@container \(max-width: 639px\)\s*\{\s*\.conversation-results\s*\{[^}]*margin-top: calc\(-1 \* var\((--space-\d+)\)/);
  assert.equal(compact - stacked, 8);
  assert.ok(stacked - overlap >= 4);
});
