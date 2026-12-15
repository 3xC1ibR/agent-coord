"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");

function harness() {
  const element = (tag, textContent = "", className = "") => ({tag, textContent, className});
  const c = vm.createContext({state: {selected: "thread/1"}, node: element, base: "/api/browser/",
    sessionPath: id => "sessions/" + encodeURIComponent(id)});
  vm.runInContext(source.slice(source.indexOf("const OUTPUT_HEAD_CHARACTERS"), source.indexOf("function completeOutputControl(")), c);
  return c;
}

test("streamed command output keeps a bounded head and tail with exact counts", () => {
  const c = harness(), item = {id: "exec", type: "commandExecution", aggregatedOutput: null};
  const line = "rg: 日本語のテキスト ✓ 🙂 voice-dispatch\n";
  const delta = Array.from(line.repeat(Math.ceil(4096 / line.length))).slice(0, 4096).join("");
  let total = 0, longest = 0, first = "", baseline = 0;
  const started = Date.now();
  for (let i = 0; i < 5000; i++) {
    if (i === 500) baseline = Date.now() - started;
    c.appendCommandOutput(item, delta);
    total += c.codePointLength(delta);
    if (!first) first = item.aggregatedOutput.slice(0, 64);
    longest = Math.max(longest, c.codePointLength(item.aggregatedOutput));
  }
  const elapsed = Date.now() - started;
  const record = item.outputRetention;
  assert.equal(record.characters, total);
  assert.equal(record.headCharacters, 16384);
  assert.equal(record.omittedCharacters, total - record.headCharacters - record.tailCharacters);
  assert.ok(longest < 16384 + 49152 + 16384 + 64, "display stays bounded: " + longest);
  assert.ok(item.aggregatedOutput.startsWith(first));
  assert.ok(item.aggregatedOutput.endsWith(delta.slice(-1000)));
  assert.ok(item.aggregatedOutput.includes("[" + record.omittedCharacters.toLocaleString("en-US") + " characters omitted]"));
  // Linear work grows about tenfold from 500 to 5000 appends; quadratic re-slicing grows a hundredfold.
  // Comparing against the same host keeps a slow shared runner from failing a correct implementation.
  assert.ok(elapsed < 30 * Math.max(baseline, 10) + 500, "20M characters stream in linear time: " + elapsed + " ms after " + baseline + " ms for the first tenth");
});

test("short output is kept exactly and a server display continues", () => {
  const c = harness(), item = {id: "exec", aggregatedOutput: "one "};
  c.appendCommandOutput(item, "two");
  assert.equal(item.aggregatedOutput, "one two");
  assert.equal(item.outputRetention, undefined);
  const server = {id: "exec", aggregatedOutput: "H".repeat(16384) + c.outputOmissionNotice(1000) + "T".repeat(49152),
    outputRetention: {characters: 16384 + 1000 + 49152, headCharacters: 16384, tailCharacters: 49152, omittedCharacters: 1000}};
  c.appendCommandOutput(server, "new");
  assert.ok(server.aggregatedOutput.startsWith("H".repeat(16384) + "\n\n[1,000 characters omitted]"));
  assert.ok(server.aggregatedOutput.endsWith("Tnew"));
  assert.equal(server.outputRetention.characters, 16384 + 1000 + 49152 + 3);
  assert.equal(server.outputRetention.omittedCharacters, 1000);
});

test("previews count code points like the server", () => {
  const c = harness(), emoji = "🙂";
  const server = {id: "exec", aggregatedOutput: emoji.repeat(16384) + c.outputOmissionNotice(7) + emoji.repeat(49152),
    outputRetention: {characters: 65543, headCharacters: 16384, tailCharacters: 49152, omittedCharacters: 7}};
  c.appendCommandOutput(server, "x");
  const [head, tail] = server.aggregatedOutput.split(c.outputOmissionNotice(7));
  assert.equal(c.codePointLength(head), 16384);
  assert.equal(c.codePointLength(tail), 49153);
  assert.equal(server.outputRetention.characters, 65544);
  const streamed = {id: "exec", aggregatedOutput: ""};
  c.appendCommandOutput(streamed, emoji.repeat(65537));
  assert.equal(streamed.outputRetention.characters, 65537);
  assert.equal(streamed.outputRetention.omittedCharacters, 1);
  assert.ok(streamed.aggregatedOutput.startsWith(emoji.repeat(16384) + "\n\n[1 characters omitted]"));
  const ascii = {id: "exec", aggregatedOutput: ""};
  c.appendCommandOutput(ascii, "a".repeat(70000));
  assert.equal(ascii.outputRetention.omittedCharacters, 70000 - 65536, "shortening starts where the server's does");
});

test("output that prints an omission notice keeps its whole head", () => {
  const c = harness();
  const item = {id: "exec", aggregatedOutput: ""};
  c.appendCommandOutput(item, "abcd" + c.outputOmissionNotice(5) + "x".repeat(70000));
  for (let i = 0; i < 40; i++) c.appendCommandOutput(item, "y".repeat(1000));
  const record = item.outputRetention;
  assert.ok(item.aggregatedOutput.startsWith("abcd" + c.outputOmissionNotice(5)));
  assert.ok(item.aggregatedOutput.includes(c.outputOmissionNotice(record.omittedCharacters)));
  assert.equal(record.characters, 4 + c.outputOmissionNotice(5).length + 70000 + 40000);
});

test("single-character Unicode deltas cost time in proportion to their size", () => {
  const c = harness(), item = {id: "exec", aggregatedOutput: ""};
  const started = Date.now();
  // Below the display limit no delta recounts what came before it.
  for (let i = 0; i < 65536; i++) c.appendCommandOutput(item, "🙂");
  const elapsed = Date.now() - started;
  assert.equal(item.outputRetention, undefined);
  assert.equal(c.codePointLength(item.aggregatedOutput), 65536);
  assert.ok(elapsed < 1000, "65,536 one-character deltas took " + elapsed + " ms");
});

test("an abridged display stays bounded while deltas arrive", () => {
  const c = harness();
  const item = {id: "exec", aggregatedOutput: "a".repeat(512),
    outputRetention: {characters: 100000, headCharacters: 16384, tailCharacters: 49152, omittedCharacters: 34464}};
  for (let i = 0; i < 200; i++) c.appendCommandOutput(item, "b".repeat(4096));
  assert.ok(c.codePointLength(item.aggregatedOutput) <= 65536 + 16384 + 4096);
  const record = item.outputRetention;
  assert.equal(record.characters, 100000 + 200 * 4096);
  assert.ok(item.aggregatedOutput.endsWith("b".repeat(4096)));
  assert.equal(record.headCharacters, 0, "the abridged display is described as a notice and a tail");
  assert.equal(record.omittedCharacters, record.characters - record.tailCharacters);
  const notice = c.outputOmissionNotice(record.omittedCharacters);
  assert.ok(item.aggregatedOutput.startsWith(notice));
  assert.equal(c.codePointLength(item.aggregatedOutput.slice(notice.length)), record.tailCharacters);
});

test("a stored complete output is offered as a download", () => {
  const c = harness();
  assert.equal(c.storedOutputControl({id: "exec", outputRetention: {omittedCharacters: 5}}, {id: "turn"}), null);
  const link = c.storedOutputControl({id: "exec 1", outputRetention: {omittedCharacters: 5, storedBytes: 74805402 * 3,
    storedSha256: "0".repeat(64)}}, {id: "turn/2"});
  assert.equal(link.href, "/api/browser/sessions/thread%2F1/turns/turn%2F2/items/exec%201/output");
  assert.equal(link.textContent, "Download complete output (214.0 MB)");
  assert.equal(link.download, "command-output.txt");
});
