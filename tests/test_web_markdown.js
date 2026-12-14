"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {render} = require("../plugins/agent-coord/scripts/agent_coord/web/markdown.js");
const fs = require("node:fs");
const vm = require("node:vm");
const TURN_WORK_SOURCE = require("node:fs").readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/turn-work.js"), "utf8");

test("agent prose formats headings, emphasis, paragraphs, and code", () => {
  const html = render("## Result\n\n**Done** with *care*, ~~old~~ and `a < b`.\nNext line.");
  assert.match(html, /<h2>Result<\/h2>/);
  assert.match(html, /<strong>Done<\/strong>/);
  assert.match(html, /<em>care<\/em>/);
  assert.match(html, /<del>old<\/del>/);
  assert.match(html, /<code>a &lt; b<\/code>/);
  assert.match(html, /<br>\nNext line/);
  assert.equal(render("some_file_name and \\*literal\\*"), "<p>some_file_name and *literal*</p>");
});

test("fenced code is literal and unfinished streamed fences remain readable", () => {
  const text = '```html\n<script>alert("x")</script>\n**literal**';
  const expected = '<pre><code>&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;\n**literal**</code></pre>';
  assert.equal(render(text), expected);
  assert.equal(render(text + "\n```"), expected);
  assert.equal(render("~~~~\n```\n~~~~"), "<pre><code>```</code></pre>");
});

test("only closed OpenUI fences opt into a preview and their source remains escaped", () => {
  for (const language of ["openui", "openui-lang", "OPENUI"]) {
    const html = render('Before\n\n```' + language + '\nroot = Card(["</code><script>bad()</script>"])\n```\n\nAfter');
    assert.match(html, /class="openui-block"/);
    assert.match(html, /OpenUI source/);
    assert.match(html, /&lt;script&gt;bad\(\)&lt;\/script&gt;/);
    assert.doesNotMatch(html, /<script/);
    assert.ok(html.endsWith("<p>After</p>"));
  }
  assert.doesNotMatch(render("```openui\nroot = Card([])"), /openui-block/);
  assert.doesNotMatch(render("```openui extra\nroot = Card([])\n```"), /openui-block/);
  assert.equal((render("```openui\nroot = Card([])\n```\n\n~~~openui-lang\nroot = Card([])\n~~~").match(/openui-block/g) || []).length, 2);
});

test("lists retain ordering, nested items, and task state", () => {
  const html = render("3. First\n   - Nested\n   - More\n4. Second\n\n- [x] Checked\n- [ ] Pending");
  assert.match(html, /<ol start="3"><li><p>First<\/p><ul>/);
  assert.match(html, /<\/ul><\/li><li><p>Second<\/p><\/li><\/ol>/);
  assert.match(html, /disabled aria-label="Task" checked/);
  assert.match(html, /disabled aria-label="Task"> <p>Pending/);
});

test("quotes and tables use semantic elements and escape their content", () => {
  const html = render("> **Quote**\n\n| Name | Value |\n| --- | ---: |\n| `<x>` | **2** |\n\n---");
  assert.match(html, /<blockquote><p><strong>Quote<\/strong><\/p><\/blockquote>/);
  assert.match(html, /<thead><tr><th style="text-align:left">Name/);
  assert.match(html, /<td style="text-align:right"><strong>2<\/strong>/);
  assert.match(html, /<code>&lt;x&gt;<\/code>/);
  assert.ok(html.endsWith("<hr>"));
});

test("links allow web and relative targets without enabling executable schemes", () => {
  const html = render('[Docs](https://example.com/a_(b)?x=1&y=2) [File](/src/app.py:12)');
  assert.match(html, /href="https:\/\/example.com\/a_\(b\)\?x=1&amp;y=2"/);
  assert.match(html, /href="\/src\/app.py:12"/);
  assert.match(html, /rel="noopener noreferrer"/);
  for (const url of ["javascript:alert", "JaVaScRiPt:alert", "data:text/html,evil", "vbscript:evil", "//evil.test", "\\evil.test", "java&#x73;cript:evil"]) {
    const result = render("[click](" + url + ")");
    assert.doesNotMatch(result, /href="(?:javascript:|data:|vbscript:|\/\/|\\)/i);
    assert.doesNotMatch(result, /href="java&#x73;/);
  }
});

test("bare app links recognize validated destinations and leave prose punctuation outside", () => {
  const thread = "agentcoord://thread/01a18856-1b45-7a51-b3d9-06cc54c5e0da";
  for (const [prefix, suffix] of [["", ""], ["Open (", ")."], ["See [", "];"], ['Open "', '".'], ["Next:\n", "!"]]) {
    const html = render(prefix + thread + suffix);
    assert.ok(html.includes('href="' + thread + '"'), html);
    assert.ok(html.includes('>' + thread + '</a>' + suffix.replace(/"/g, "&quot;")), html);
  }
  for (const url of ["agentcoord://overview?project=billing", "agentcoord://view/review",
    "agentcoord://thread/t?turn=turn%2Fid&item=item%3A1%29", "AGENTCOORD://thread/t"]) {
    const href = url.replace(/^agentcoord:/i, "agentcoord:").replace(/&/g, "&amp;");
    assert.ok(render(url).includes('href="' + href + '"'), url);
    assert.ok(render('<' + url + '>').includes('href="' + href + '"'), url);
    assert.ok(render('[Open](' + url + ')').includes('href="' + href + '"'), url);
  }
  assert.equal((render(thread + " and " + thread).match(/<a /g) || []).length, 2);
  assert.match(render('**' + thread + '**'), /<strong><a /);
});

test("automatic app links preserve code, explicit labels, and invalid routes", () => {
  const url = "agentcoord://thread/t";
  assert.equal(render('`' + url + '`'), '<p><code>' + url + '</code></p>');
  assert.equal(render('```\n' + url + '\n```'), '<pre><code>' + url + '</code></pre>');
  const labeled = render('[' + url + '](https://example.com)');
  assert.equal((labeled.match(/<a /g) || []).length, 1);
  assert.match(labeled, /href="https:\/\/example.com"/);
  assert.match(render('[Open **thread**](' + url + ')'), /<a [^>]+>Open <strong>thread<\/strong><\/a>/);
  for (const invalid of ["agentcoord://send?message=oops", "agentcoord://thread/", "agentcoord://thread/a%2Fb",
    "agentcoord://thread/t?turn=t", "agentcoord://thread/t?project=x", "agentcoord://overview?project=x&project=y",
    "agentcoord://user@overview", "agentcoord://thread/t\\unsafe", "agentcoord://thread/t#fragment",
    "javascript:" + url, "https://example.com/" + url, "prefix" + url]) {
    assert.doesNotMatch(render(invalid), /<a /, invalid);
    assert.doesNotMatch(render('<' + invalid + '>'), /<a href="agentcoord:/, invalid);
  }
});

test("HTML, entities, image syntax, and attribute injection cannot execute", () => {
  const html = render('<img src=x onerror=alert(1)> <script>bad()</script> &lt;svg&gt;\n\n[x](https://example.com/"onclick="bad)');
  assert.doesNotMatch(html, /<(?:img|script|svg)\b/);
  assert.match(html, /&lt;img/);
  assert.match(html, /&amp;lt;svg&amp;gt;/);
  assert.match(html, /&quot;onclick=&quot;/);
  assert.doesNotMatch(render("![alt](https://example.com/image.png)"), /<img/);
});

test("empty and incomplete streamed syntax is stable and deeply nested content is bounded", () => {
  assert.equal(render(null), "");
  assert.equal(render("**working"), "<p>**working</p>");
  assert.equal(render("[link](https://"), "<p>[link](https://</p>");
  assert.ok(render("> ".repeat(100) + "text").includes("text"));
});

test("conversation renders and refreshes agent Markdown while user text stays literal", () => {
  const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");
  const element = (tag, text, className) => ({tag, textContent: text, className, dataset: {}, childNodes: [],
    append(...children) { this.childNodes.push(...children); },
    replaceChildren(fragment) { this.childNodes = fragment.childNodes; },
    setAttribute(name, value) { this[name] = value; },
    querySelector() { return this.innerHTML?.includes('class="openui-block"') ? {} : null; },
    querySelectorAll() { return []; }, scrollHeight: 100, scrollTop: 0, clientHeight: 100});
  const timeline = element("div"), user = {type: "userMessage", timelineAt: 1793030400, content: [{text: "**literal**"}]};
  const agent = {type: "agentMessage", timelineAt: 1793030460, text: "**Result**\n\n```js\nconst x = 1;"};
  const context = {state: {selected: "test-thread", detail: {thread: {turns: [{items: [user, agent]}]}}},
    $: () => timeline, node: element, document: {createDocumentFragment: () => element("fragment")}, messageMarkdown: {render}};
  const disclosureEntry = {};
  context.conversationEntry = () => disclosureEntry;
  vm.createContext(context);
  vm.runInContext(TURN_WORK_SOURCE, context);
  vm.runInContext(source.slice(source.indexOf("function itemText("), source.indexOf("function requestButton(")), context);
  vm.runInContext("renderTimeline()", context);
  assert.equal(timeline.childNodes[0].childNodes[0].textContent, "**literal**");
  assert.equal(timeline.childNodes[0].childNodes[0].innerHTML, undefined);
  assert.match(timeline.childNodes[1].childNodes[0].innerHTML, /<strong>Result<\/strong>/);
  assert.equal(timeline.childNodes[0].childNodes[1].className, "message-footer", "the time sits in the message footer");
  assert.equal(timeline.childNodes[0].childNodes[1].childNodes[0].dateTime, "2026-10-26T16:00:00.000Z");
  assert.equal(timeline.childNodes[1].childNodes[1].childNodes[0].dateTime, "2026-10-26T16:01:00.000Z");
  agent.text += "\n```\n\nFinished.";
  vm.runInContext("renderTimeline()", context);
  assert.match(timeline.childNodes[1].childNodes[0].innerHTML, /<\/pre><p>Finished\.<\/p>/);
  assert.equal(timeline.scrollTop, 100);
  agent.text = "> ```openui\n> root = Card([])\n> ```";
  vm.runInContext("renderTimeline()", context);
  assert.ok(timeline.childNodes[1].dataset.openuiKey, "nested OpenUI blocks receive a renderer identity");
});
