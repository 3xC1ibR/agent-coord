"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const ThreadInstructions = require("../plugins/agent-coord/scripts/agent_coord/web/thread-instructions.js");

const roles = (overrides = {}) => ({client: "claude", supports_system_instructions: true, supports_primary_agent: true,
  supports_verbatim_instructions: true, maximum_bytes: 32768, primary_agents: [{name: "reviewer"}], rule_files: [], summary: "", primary_agent_note: "", ...overrides});

test("selections are normalized and blank values mean a standard thread", () => {
  assert.deepEqual(ThreadInstructions.normalized({system_instructions: "  Review.  ", primary_agent: " "}), {system_instructions: "Review."});
  assert.deepEqual(ThreadInstructions.normalized(null), {});
  assert.equal(ThreadInstructions.label({}), "Instructions…");
  assert.equal(ThreadInstructions.label({system_instructions: "Review."}), "Custom instructions");
  assert.equal(ThreadInstructions.label({primary_agent: "reviewer"}), "Agent: reviewer");
  assert.equal(ThreadInstructions.label({primary_agent: "reviewer", system_instructions: "x"}), "reviewer + instructions");
  assert.equal(ThreadInstructions.label({system_instructions: "x"}, "Not supported"), "Instructions unavailable");
});

test("switching to an incompatible provider or folder is reported, never dropped", () => {
  const binding = {system_instructions: "Review.", primary_agent: "reviewer"};
  assert.equal(ThreadInstructions.problem(binding, roles()), null);
  assert.match(ThreadInstructions.problem(binding, roles({client: "kimi", supports_system_instructions: false, supports_primary_agent: false})),
    /^Kimi Code can't use thread instructions/);
  assert.match(ThreadInstructions.problem({primary_agent: "reviewer"}, roles({client: "codex", supports_primary_agent: false})),
    /^Codex can't use a primary agent/);
  assert.match(ThreadInstructions.problem({primary_agent: "reviewer"}, roles({primary_agents: []})), /No agent named reviewer/);
  assert.match(ThreadInstructions.problem({system_instructions: "é".repeat(20000)}, roles()), /too long/);
});

test("a pinned thread's label never includes its instruction text", () => {
  assert.equal(ThreadInstructions.pinnedLabel({has_system_instructions: true, primary_agent: null}), "Custom instructions");
  assert.equal(ThreadInstructions.pinnedLabel({has_system_instructions: false, primary_agent: "auditor"}), "Agent: auditor");
  assert.equal(ThreadInstructions.pinnedLabel(null), "");
});

test("roles are cached per provider and folder and require a current backend", async () => {
  const requests = [];
  const view = new ThreadInstructions({document: {}, api: async path => { requests.push(path); return roles(); }});
  await view.roles("claude", "/work"); await view.roles("claude", "/work");
  assert.deepEqual(requests, ["roles?client=claude&cwd=%2Fwork"]);
  const older = new ThreadInstructions({document: {}, api: async () => ({data: []})});
  await assert.rejects(older.roles("codex", "/work"), /Update Ribbon Field/);
  const draft = {session: {client: "claude", cwd: "/work"}, binding: {primary_agent: "missing"}};
  assert.match(await view.check(draft), /No agent named missing/);
  assert.equal(await view.check({session: {client: "claude"}, binding: {}}), null);
});

function editorFixture() {
  const nodes = [], saved = [], reports = [];
  const document = {body: {append() {}}, createElement(tag) {
    const element = Object.assign(new EventTarget(), {
      tag, classList: {toggle() {}, add() {}, remove() {}}, style: {setProperty() {}},
      children: [], append(...children) { this.children.push(...children); }, remove() {}, focus() {}, scrollIntoView() {},
      getAttribute(key) { return this[key]; },
      setAttribute(key, value) { this[key] = value; }, removeAttribute(key) { delete this[key]; },
      showModal() { this.open = true; },
      close() { this.open = false; this.dispatchEvent(new Event("close")); },
    });
    nodes.push(element);
    return element;
  }};
  const view = new ThreadInstructions({document, reportError: error => reports.push(error),
    api: async () => roles({client: "codex", supports_primary_agent: false})});
  const draft = {session: {client: "codex", cwd: "/work"}, binding: {system_instructions: "Review."}};
  const edit = () => view.edit(draft, {onSave: binding => saved.push(binding)});
  const find = name => nodes.findLast(node => node.id === name || node.tag === name || node.textContent === name);
  return {view, draft, edit, find, saved, reports};
}

test("a pending catalog cannot open an obsolete editor or replace a later lookup", async () => {
  for (const change of [{client: "claude"}, {cwd: "/other"}]) {
    const {view, draft, edit} = editorFixture();
    view.dialog = () => assert.fail("obsolete editor opened");
    const pending = edit();
    Object.assign(draft.session, change);
    assert.equal(await pending, null);
  }
  const {view, edit, find} = editorFixture();
  let release;
  const lookup = view.api;
  view.api = () => new Promise(resolve => { release = resolve; });
  const earlier = edit();
  view.api = lookup;
  const later = edit();
  await new Promise(setImmediate);
  release(roles({supports_primary_agent: false}));
  assert.equal(await earlier, null);
  assert.equal((await view.roles("codex", "/work")).client, "codex");
  find("Cancel").onclick();
  assert.equal(await later, null);
});

test("an incompatible agent requires explicit removal and validation never reports draft data", async () => {
  const {draft, edit, find, reports, saved} = editorFixture();
  draft.binding.primary_agent = "private-agent";
  const pending = edit();
  await new Promise(setImmediate);
  const submit = () => find("form").onsubmit(new Event("submit"));
  submit();
  assert.deepEqual(saved, []);
  assert.equal(find("Save").disabled, true);
  assert.equal(reports.length, 1);
  assert.doesNotMatch(JSON.stringify(reports), /private-agent|Review\.|work/);
  find("Remove agent").onclick();
  assert.equal(find("Save").disabled, false);
  const text = find("textarea");
  text.value = "é".repeat(16385);
  text.dispatchEvent(new Event("input"));
  assert.equal(text["aria-invalid"], "true");
  text.value = "  " + "é".repeat(16384);
  text.dispatchEvent(new Event("input"));
  assert.equal(text["aria-invalid"], undefined);
  submit();
  assert.deepEqual(await pending, {system_instructions: text.value.trim()});
});

test("neither Clear nor Save can commit changes to a different folder", async () => {
  for (const action of ["Clear", "Save"]) {
    const {draft, edit, find, saved} = editorFixture();
    const pending = edit();
    await new Promise(setImmediate);
    draft.session.cwd = "/other";
    if (action === "Clear") find(action).onclick();
    else find("form").onsubmit(new Event("submit"));
    assert.deepEqual(saved, []);
    assert.equal(await pending, null);
  }
});

test("a replaced draft cannot open or accept an edit and a failed catalog can be retried", async () => {
  const {view, draft, find, saved} = editorFixture();
  let active = draft;
  const edit = () => view.edit(draft, {isCurrent: () => active === draft, onSave: value => saved.push(value)});
  const obsolete = edit();
  active = {...draft};
  assert.equal(await obsolete, null);
  assert.equal(find("dialog"), undefined);
  active = draft;
  const lookup = view.api;
  view.api = async () => { throw new Error("Catalog unavailable"); };
  await assert.rejects(edit(), /Catalog unavailable/);
  view.api = lookup;
  const retry = edit();
  await new Promise(setImmediate);
  active = {...draft};
  find("Clear").onclick();
  assert.equal(await retry, null);
  assert.deepEqual(saved, []);
});

test("Clear describes the entire binding even after removing an incompatible agent locally", async () => {
  const {draft, edit, find, saved} = editorFixture();
  draft.binding.primary_agent = "reviewer";
  const pending = edit();
  await new Promise(setImmediate);
  const clear = find("Clear"), note = find("instruction-commitment");
  assert.match(note.textContent, /draft.*instructions.*thread starts/i);
  assert.doesNotMatch(note.textContent, /agent/i);
  const commitment = note.textContent;
  find("Remove agent").onclick();
  const text = find("textarea");
  assert.equal(text.value, "Review.");
  for (const value of ["", "Changed locally"]) {
    text.value = value;
    text.dispatchEvent(new Event("input"));
    assert.equal(clear.disabled, false);
    assert.match(clear.title, /agent and instructions/);
    assert.equal(find(clear["aria-describedby"]).textContent, clear.title);
    assert.equal(note.textContent, commitment);
  }
  find("Cancel").onclick();
  assert.equal(await pending, null);
  assert.deepEqual(saved, []);
  assert.deepEqual(draft.binding, {primary_agent: "reviewer", system_instructions: "Review."});
});

test("Clear identifies agent-only and text-only drafts without exposing names or text", async () => {
  for (const binding of [{primary_agent: "reviewer"}, {system_instructions: "Review."}]) {
    const {draft, edit, find, saved} = editorFixture();
    draft.binding = binding;
    const pending = edit();
    await new Promise(setImmediate);
    const clear = find("Clear");
    assert.equal(clear.disabled, false);
    assert.match(clear.title, binding.primary_agent ? /agent/ : /instructions/);
    assert.doesNotMatch(clear.title, binding.primary_agent ? /instructions|reviewer/ : /agent|Review/);
    assert.equal(find(clear["aria-describedby"]).textContent, clear.title);
    clear.onclick();
    assert.deepEqual(await pending, {});
    assert.deepEqual(saved, [{}]);
  }
});

test("Save describes the draft and only current blockers as either field is corrected", async () => {
  for (const agentFirst of [true, false]) {
    const {draft, edit, find, saved, reports} = editorFixture();
    draft.binding = {primary_agent: "reviewer", system_instructions: "é".repeat(16385)};
    const pending = edit();
    await new Promise(setImmediate);
    const save = find("Save"), text = find("textarea");
    const note = find("instruction-commitment");
    const agentError = find("instruction-agent-error"), textError = find("instruction-text-error");
    const check = (...errors) => {
      assert.equal(save.disabled, Boolean(errors.length));
      assert.deepEqual(save["aria-describedby"].split(" "), [...errors, note].map(node => node.id));
      assert.equal([agentError, textError].filter(node => node.role === "alert").length, 1);
      assert.equal(text["aria-describedby"], errors.includes(textError) ? textError.id : "instruction-provider");
      if (errors.length) {
        find("form").onsubmit(new Event("submit"));
        assert.deepEqual(saved, []);
      }
    };
    const correctText = () => {
      text.value = "é".repeat(16384);
      text.dispatchEvent(new Event("input"));
    };
    const removeAgent = () => find("Remove agent").onclick();
    check(agentError, textError);
    if (agentFirst) removeAgent(); else correctText();
    check(agentFirst ? textError : agentError);
    if (agentFirst) correctText(); else removeAgent();
    check();
    assert.equal(reports.length, 2);
    find("Cancel").onclick();
    assert.equal(await pending, null);
  }
});

test("None is a selectable project agent distinct from the empty value across repeated changes", async t => {
  globalThis.Option = class {
    constructor(text, value) { Object.assign(this, {text, value}); }
  };
  t.after(() => { delete globalThis.Option; });
  const {view, draft, edit, find, saved} = editorFixture();
  draft.session.client = "claude";
  draft.binding.primary_agent = "missing";
  view.api = async () => roles({primary_agents: [
    {name: "None", scope: "project", description: "<review>"},
    {name: "none", scope: "personal", description: ""},
  ]});
  const pending = edit();
  await new Promise(setImmediate);
  const agent = find("select");
  assert.deepEqual(agent.children.map(option => option.value), ["", "None", "none", "missing"]);
  assert.notEqual(agent.children[0].text, agent.children[1].text);
  assert.match(agent.children[1].text, /^None.*Project/);
  assert.match(agent.children[2].text, /^none.*Personal/);
  assert.match(agent.children[3].text, /missing.*not found/);
  const detail = find("instruction-agent-detail");
  for (const value of ["None", "none", "missing", "", "None"]) {
    agent.value = value;
    agent.dispatchEvent(new Event("change"));
    assert.equal(find("Save").disabled, value === "missing");
    assert.equal(detail.textContent, value === "None" ? "<review>" : "");
    assert.equal(detail.hidden, value !== "None");
    assert.equal(find("textarea").value, "Review.");
    assert.equal(draft.binding.primary_agent, "missing");
  }
  find("form").onsubmit(new Event("submit"));
  assert.deepEqual(await pending, {system_instructions: "Review.", primary_agent: "None"});
  assert.deepEqual(saved, [await pending]);
});

test("missing agent recovery offers only available choices and No agent preserves instructions", async t => {
  globalThis.Option = class {};
  t.after(() => { delete globalThis.Option; });
  for (const alternatives of [[], [{name: "reviewer"}]]) {
    const {view, draft, edit, find, saved, reports} = editorFixture();
    view.api = async () => roles({primary_agents: alternatives});
    draft.session.client = "claude";
    draft.binding.primary_agent = "private-agent";
    const pending = edit();
    await new Promise(setImmediate);
    const agent = find("select"), error = find("instruction-agent-error");
    assert.match(error.textContent, /folder.*to save.*No agent.*keep.*instructions/i);
    assert.equal(error.textContent.includes("another agent"), alternatives.length > 0);
    assert.equal(agent["aria-describedby"], error.id);
    assert.equal(find("Save").disabled, true);
    const submit = () => find("form").onsubmit(new Event("submit"));
    submit();
    assert.deepEqual(saved, []);
    assert.equal(reports.length, 1);
    assert.doesNotMatch(JSON.stringify(reports), /private-agent|Review\.|work/);
    agent.value = "";
    agent.dispatchEvent(new Event("change"));
    assert.equal(agent["aria-describedby"], alternatives.length ? undefined : "instruction-agent-detail");
    assert.equal(find("Save").disabled, false);
    submit();
    assert.deepEqual(await pending, {system_instructions: "Review."});
  }
});

test("Clear releases touch feedback without committing on pointer events", async () => {
  const {edit, find, saved} = editorFixture();
  const pending = edit();
  await new Promise(setImmediate);
  const clear = find("Clear"), classes = new Set();
  clear.classList = {add: name => classes.add(name), remove: name => classes.delete(name)};
  for (const end of ["pointerup", "pointercancel", "lostpointercapture"]) {
    clear.dispatchEvent(Object.assign(new Event("pointerdown"), {pointerType: "touch", isPrimary: true}));
    assert.ok(classes.has("touch-pressed"));
    clear.dispatchEvent(new Event(end));
    assert.equal(classes.size, 0);
    assert.deepEqual(saved, []);
  }
  find("Cancel").onclick();
  assert.equal(await pending, null);
});

test("file imports use a bounded snapshot and preserve the chosen text when edited", async () => {
  const {view, edit, find, saved} = editorFixture();
  const pending = edit();
  await new Promise(setImmediate);
  const path = find("instruction-file-path"), save = find("Save");
  path.value = "/work/.shared/review notes.md";
  path.oninput();
  assert.equal(save.disabled, false);
  const source = "é".repeat(16383) + "\r\n";
  let finish;
  view.api = (route, body) => {
    assert.equal(route, "files/preview");
    assert.deepEqual(body, {root: "/work/.shared", path: "review notes.md"});
    return new Promise(resolve => { finish = resolve; });
  };
  const loading = find("Load").onclick();
  assert.equal(find("textarea").readOnly, true);
  assert.equal(find("Clear").disabled, true);
  assert.equal(save.disabled, true);
  find("form").onsubmit(new Event("submit"));
  assert.deepEqual(saved, []);
  finish({text: source, size: 32768, binary: false, truncated: false});
  await loading;
  assert.equal(save.disabled, false);
  assert.equal(find("textarea").value, source);
  assert.equal(path.value, "");
  const text = find("textarea");
  text.value = "  Edited.\n";
  text.dispatchEvent(new Event("input"));
  find("form").onsubmit(new Event("submit"));
  const selection = await pending;
  assert.deepEqual(selection, {system_instructions: {verbatim: text.value}});
  assert.deepEqual(ThreadInstructions.normalized(selection), selection);
  assert.match(ThreadInstructions.problem(selection, roles({supports_verbatim_instructions: false})), /backend update/);
});

test("oversized, truncated and binary files cannot supply partial instructions", async () => {
  const {view} = editorFixture();
  await assert.rejects(view.readFile({size: 32769}, 32768), /too large/);
  for (const preview of [{truncated: true}, {text: "é".repeat(16385)}, {size: 32769, text: "partial"}]) {
    view.api = async () => preview;
    await assert.rejects(view.readFile("/work/rules", 32768), /too large/);
  }
  view.api = async () => ({binary: true, text: "fallback"});
  await assert.rejects(view.readFile("/work/rules", 32768), /UTF-8/);
  await assert.rejects(view.readFile("relative.md", 32768), /full Mac file path/);
});

test("cancel discards a file still loading and its eventual result", async () => {
  const {view, edit, find, saved} = editorFixture();
  const pending = edit();
  await new Promise(setImmediate);
  let finish;
  view.api = () => new Promise(resolve => { finish = resolve; });
  find("instruction-file-path").value = "/work/file.md";
  const loading = find("Load").onclick();
  find("Cancel").onclick();
  finish({text: "Discarded."});
  await loading;
  assert.equal(await pending, null);
  assert.equal(find("textarea").value, "Review.");
  assert.deepEqual(saved, []);
});

test("a pasted path follows a link only when the backend accepts it", async () => {
  for (const supported of [true, undefined]) {
    const {view, edit, find} = editorFixture();
    const requests = [], catalog = view.api;
    view.api = async (route, body) => {
      if (route !== "files/preview") return {...await catalog(route), supports_verbatim_instructions: true,
        supports_linked_instruction_files: supported};
      requests.push(body);
      return {text: "Shared rules", size: 12, truncated: false, binary: false};
    };
    const pending = edit();
    await new Promise(setImmediate);
    find("instruction-file-path").value = "/Users/me/.claude/CLAUDE.md";
    await find("Load").onclick();
    assert.equal(find("instruction-content").value, "Shared rules");
    assert.deepEqual(requests, [{root: "/Users/me/.claude", path: "CLAUDE.md", ...(supported && {follow_link: true})}]);
    find("Cancel").onclick();
    await pending;
  }
});
