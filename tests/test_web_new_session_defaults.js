"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/settings.js"), "utf8");
const key = "agent-coord.new-session-defaults";
const plain = value => JSON.parse(JSON.stringify(value));
const defaults = {client: "codex", model: null, effort: null, yolo: false};
function storage(initial = null) {
  let value = initial;
  return {getItem: () => value, setItem: (name, saved) => { assert.equal(name, key); value = saved; }};
}
function fixture({saved, api, store = storage(saved)} = {}) {
  const nodes = new Map(), errors = [];
  class Element {
    constructor() { this.children = []; this.value = ""; this.disabled = false; this.textContent = ""; }
    append(...items) { this.children.push(...items); }
    replaceChildren(...items) { this.children = items; }
  }
  const $ = id => { if (!nodes.has(id)) nodes.set(id, new Element()); return nodes.get(id); };
  const env = {localStorage: store};
  vm.runInNewContext(source, env);
  const catalog = client => [{model: client + "-model", displayName: client + " model", supportedReasoningEfforts:
    client === "antigravity" ? [] : [{reasoningEffort: "low"}, {reasoningEffort: "high"}]}];
  const request = async (path, body) => path === "session-defaults" ? {model: body.client + "-model"}
    : {data: catalog(path.split("=")[1])};
  const mount = () => env.NewSessionDefaults.mount({document: {getElementById: $, createElement: () => new Element()},
    api: api || request, config: {cwd: "/workspace"}, report: error => errors.push(error.message)});
  return {$, env, mount, errors, store, request};
}
const settle = () => new Promise(resolve => setImmediate(resolve));

test("unset, malformed, or unsupported provider preferences retain safe defaults", () => {
  for (const saved of [null, "invalid", "null", "[]", "{}", '{"client":"unknown","yolo":true}']) {
    assert.deepEqual(plain(fixture({saved}).env.NewSessionDefaults.read()), defaults);
  }
  const f = fixture();
  Object.defineProperty(f.env, "localStorage", {get() { throw Error("blocked"); }});
  assert.deepEqual(plain(f.env.NewSessionDefaults.read()), defaults);
});

test("preferences persist only the four creation defaults and require a boolean for full access", () => {
  const f = fixture();
  f.env.NewSessionDefaults.write({client: "claude", model: " sonnet ", effort: " high ", yolo: "true", cwd: "/unexpected"});
  assert.deepEqual(plain(f.env.NewSessionDefaults.read()), {client: "claude", model: "sonnet", effort: "high", yolo: false});
  assert.deepEqual(plain(fixture({store: f.store}).env.NewSessionDefaults.read()), plain(f.env.NewSessionDefaults.read()));
});

test("Settings saves model, compatible reasoning, and permissions and restores them on reopen", async () => {
  const f = fixture(); await f.mount();
  f.$("new-session-model").value = JSON.stringify(["claude", "claude-model"]);
  f.$("new-session-model").onchange(); await settle();
  assert.deepEqual(f.$("new-session-effort").children.map(item => item.value), ["", "low", "high"]);
  f.$("new-session-effort").value = "high"; f.$("new-session-effort").onchange();
  f.$("new-session-permissions").value = "full"; f.$("new-session-permissions").onchange();
  assert.deepEqual(plain(f.env.NewSessionDefaults.read()), {client: "claude", model: "claude-model", effort: "high", yolo: true});
  const reopened = fixture({store: f.store}); await reopened.mount();
  assert.equal(reopened.$("new-session-model").value, JSON.stringify(["claude", "claude-model"]));
  assert.equal(reopened.$("new-session-effort").value, "high");
  assert.equal(reopened.$("new-session-permissions").value, "full");
});

test("changing models resets reasoning and disables it for models without effort support", async () => {
  const f = fixture({saved: JSON.stringify({client: "codex", model: "codex-model", effort: "high", yolo: true})});
  await f.mount();
  f.$("new-session-model").value = JSON.stringify(["antigravity", "antigravity-model"]);
  f.$("new-session-model").onchange(); await settle();
  assert.equal(f.$("new-session-effort").disabled, true);
  assert.equal(f.env.NewSessionDefaults.read().effort, null);
  assert.equal(f.env.NewSessionDefaults.read().yolo, true);
});

test("configured models expose the reasoning levels of the effective model", async () => {
  const f = fixture(); await f.mount();
  assert.equal(f.$("new-session-effort").disabled, false);
  assert.deepEqual(f.$("new-session-effort").children.map(item => item.value), ["", "low", "high"]);
  f.$("new-session-effort").value = "low"; f.$("new-session-effort").onchange();
  assert.deepEqual(plain(f.env.NewSessionDefaults.read()), {...defaults, effort: "low"});
});

test("unavailable catalogs preserve saved choices and can be refreshed", async () => {
  let failing = true;
  const initial = {client: "codex", model: "codex-model", effort: "high", yolo: false};
  const f = fixture({saved: JSON.stringify(initial), api: (...args) => {
    if (failing) return Promise.reject(Error("offline"));
    return f.request(...args);
  }});
  await f.mount();
  assert.deepEqual(plain(f.env.NewSessionDefaults.read()), initial);
  assert.match(f.$("new-session-defaults-status").textContent, /could not load/);
  assert.equal(f.$("new-session-effort").value, "high");
  failing = false; await f.$("refresh-new-session-models").onclick();
  assert.equal(f.$("new-session-effort").disabled, false);
  assert.deepEqual(f.$("new-session-effort").children.map(item => item.value), ["", "low", "high"]);
});

test("late configured-model responses cannot replace a newly selected model's reasoning", async () => {
  let release;
  const f = fixture({api: (path, body) => path === "session-defaults"
    ? new Promise(resolve => { release = resolve; }) : f.request(path, body)});
  const mounting = f.mount(); await settle();
  f.$("new-session-model").value = JSON.stringify(["antigravity", "antigravity-model"]);
  f.$("new-session-model").onchange();
  release({model: "codex-model"}); await mounting;
  assert.equal(f.$("new-session-effort").disabled, true);
  assert.equal(f.$("new-session-effort").children.length, 1);
});

test("failed persistence restores the permission control and reports failure", async () => {
  const f = fixture({store: {getItem: () => null, setItem() { throw Error("storage full"); }}});
  await f.mount();
  f.$("new-session-permissions").value = "full"; f.$("new-session-permissions").onchange();
  assert.equal(f.$("new-session-permissions").value, "default");
  assert.match(f.errors[0], /Could not save/);
  assert.deepEqual(plain(f.env.NewSessionDefaults.read()), defaults);
});

test("configured model resolution failures remain visible after catalogs finish loading", async () => {
  const f = fixture({api: (path, body) => path === "session-defaults"
    ? Promise.reject(Error("configuration unavailable")) : f.request(path, body)});
  await f.mount();
  assert.match(f.$("new-session-defaults-status").textContent, /Could not load reasoning levels/);
  assert.equal(f.$("new-session-effort").disabled, true);
});

test("saved-but-unavailable choices keep clean option names, avoid duplicate field warnings, and distinguish catalog failures from permissions", async () => {
  const classes = new WeakMap();
  const makeClassList = node => ({
    add: name => { if (!classes.has(node)) classes.set(node, new Set()); classes.get(node).add(name); },
    remove: name => { classes.get(node)?.delete(name); },
    has: name => Boolean(classes.get(node)?.has(name)),
  });
  let failClaude = true;
  const saved = JSON.stringify({client: "claude", model: "claude-opus-5-5", effort: "high", yolo: true});
  const f = fixture({saved, api: (path, body) => {
    if (failClaude && path === "models?client=claude") return Promise.reject(Error("offline"));
    return f.request(path, body);
  }});
  for (const id of ["new-session-defaults-status", "new-session-permissions-description", "new-session-model-note", "new-session-effort-note"]) {
    f.$(id).classList = makeClassList(f.$(id));
  }
  await f.mount();
  const claudeGroup = f.$("new-session-model").children.find(group => group.label === "Claude Code");
  const savedModelOption = claudeGroup.children.find(item => item.value === JSON.stringify(["claude", "claude-opus-5-5"]));
  assert.equal(savedModelOption.textContent, "claude-opus-5-5");
  assert.equal(f.$("new-session-model-note").hidden, true, "catalog failure is not duplicated under Model");
  assert.equal(f.$("new-session-effort-note").hidden, true, "catalog failure is not duplicated under Reasoning level");
  assert.equal(f.$("new-session-defaults-status").classList.has("is-warning"), true);
  assert.match(f.$("new-session-defaults-status").textContent, /Claude Code models could not load\. Keeping saved model and reasoning level\./);
  assert.equal(f.$("new-session-permissions-description").classList.has("is-danger"), true);
  assert.match(f.$("new-session-permissions-description").textContent, /Full access active/i);

  // Changing permissions while a provider failed retains both save feedback and the partial failure warning.
  f.$("new-session-permissions").value = "default";
  f.$("new-session-permissions").onchange();
  assert.equal(f.$("new-session-permissions-description").classList.has("is-danger"), false);
  assert.match(f.$("new-session-defaults-status").textContent, /Saved on this device\..*Claude Code models could not load/);

  // Refreshing recovers the catalog; retired model not in loaded catalog is flagged distinctly on Model only.
  failClaude = false;
  await f.$("refresh-new-session-models").onclick();
  assert.equal(f.$("new-session-defaults-status").classList.has("is-warning"), true, "retired model not in catalog stays flagged");
  assert.equal(f.$("new-session-model-note").hidden, false);
  assert.match(f.$("new-session-model-note").textContent, /not in current catalog/i);
  assert.equal(f.$("new-session-effort-note").hidden, true);
  f.$("new-session-model").value = JSON.stringify(["claude", "claude-model"]);
  f.$("new-session-model").onchange(); await settle();
  assert.equal(f.$("new-session-model-note").hidden, true);
  assert.equal(f.$("new-session-defaults-status").classList.has("is-warning"), false);
  assert.equal(f.$("new-session-defaults-status").classList.has("settings-field-saved"), true);
});

test("New conversation defaults distinguish stale cached catalogs after refresh failure, unrelated failures, and missing reasoning levels", async () => {
  let failClients = new Set();
  const saved = JSON.stringify({client: "codex", model: "codex-model", effort: "xhigh", yolo: false});
  const f = fixture({saved, api: (path, body) => {
    const client = path.startsWith("models?client=") ? path.split("=")[1] : null;
    if (client && failClients.has(client)) return Promise.reject(Error("offline"));
    return f.request(path, body);
  }});
  await f.mount();
  // Missing reasoning level on a loaded model is surfaced immediately on initial load.
  assert.equal(f.$("new-session-model-note").hidden, true);
  assert.equal(f.$("new-session-effort-note").hidden, false);
  assert.match(f.$("new-session-effort-note").textContent, /not listed for this model/i);
  assert.match(f.$("new-session-defaults-status").textContent, /Saved reasoning level is not listed/i);

  // Switch to valid reasoning level -> clean healthy refresh confirmation.
  f.$("new-session-effort").value = "high";
  f.$("new-session-effort").onchange();
  await f.$("refresh-new-session-models").onclick();
  assert.equal(f.$("new-session-defaults-status").textContent, "Models refreshed.");

  // Failing refresh after a prior successful load explicitly reports stale cached list.
  failClients = new Set(["codex", "kimi"]);
  await f.$("refresh-new-session-models").onclick();
  assert.match(f.$("new-session-defaults-status").textContent, /Could not refresh Codex and Kimi Code models\. Showing previously loaded list\./);
  assert.equal(f.$("new-session-model-note").hidden, true);
  assert.equal(f.$("new-session-effort-note").hidden, true);
});

test("replacing an unlisted reasoning level clears stale notes and descriptions, and mixed cached/uncached refresh failures distinguish both", async () => {
  const attrs = new WeakMap(), classes = new WeakMap();
  const attach = node => {
    node.setAttribute = (k, v) => { if (!attrs.has(node)) attrs.set(node, {}); attrs.get(node)[k] = v; };
    node.removeAttribute = k => { if (attrs.has(node)) delete attrs.get(node)[k]; };
    node.getAttribute = k => attrs.get(node)?.[k] ?? null;
    node.classList = {
      add: name => { if (!classes.has(node)) classes.set(node, new Set()); classes.get(node).add(name); },
      remove: name => { classes.get(node)?.delete(name); },
      has: name => Boolean(classes.get(node)?.has(name)),
    };
  };
  let failClients = new Set(["muse"]);
  let failStorage = false;
  let storedValue = JSON.stringify({client: "codex", model: "codex-model", effort: "xhigh", yolo: true});
  const store = {
    getItem: () => storedValue,
    setItem: (name, value) => { if (failStorage) throw Error("blocked"); assert.equal(name, key); storedValue = value; },
  };
  const f = fixture({store, api: (path, body) => {
    const client = path.startsWith("models?client=") ? path.split("=")[1] : null;
    if (client && failClients.has(client)) return Promise.reject(Error("offline"));
    return f.request(path, body);
  }});
  for (const id of ["new-session-model", "new-session-effort", "new-session-defaults-status", "new-session-effort-note", "new-session-model-note", "new-session-permissions-description"]) {
    attach(f.$(id));
  }
  await f.mount();
  // Initially: unlisted xhigh flagged on effort + unrelated Muse failure retained.
  assert.equal(f.$("new-session-effort-note").hidden, false);
  assert.equal(f.$("new-session-effort").getAttribute("aria-describedby"), "new-session-effort-note");
  assert.match(f.$("new-session-defaults-status").textContent, /Muse Code models could not load.*Saved reasoning level is not listed/);

  // Failed persistence rolls back and preserves the unlisted warning cleanly.
  failStorage = true;
  f.$("new-session-effort").value = "high";
  f.$("new-session-effort").onchange(); await settle();
  assert.equal(f.$("new-session-effort").value, "xhigh");
  assert.equal(f.$("new-session-effort-note").hidden, false);
  assert.equal(f.$("new-session-effort").getAttribute("aria-describedby"), "new-session-effort-note");

  // Replacing xhigh with valid high clears effort note + aria-describedby while retaining genuine Muse failure.
  failStorage = false;
  f.$("new-session-effort").value = "high";
  f.$("new-session-effort").onchange();
  assert.equal(f.$("new-session-effort-note").hidden, true);
  assert.equal(f.$("new-session-effort").getAttribute("aria-describedby"), null);
  assert.doesNotMatch(f.$("new-session-defaults-status").textContent, /not listed/i);
  assert.match(f.$("new-session-defaults-status").textContent, /Saved on this device\..*Muse Code models could not load/);

  // Mixed cached (Codex) + uncached (Muse) refresh failure distinguishes both in one notice.
  failClients = new Set(["codex", "muse"]);
  await f.$("refresh-new-session-models").onclick();
  assert.match(f.$("new-session-defaults-status").textContent, /Could not refresh Codex models; showing previously loaded list\. Muse Code models could not load\./);

  // Selected uncached (Muse) + cached (Codex) failure keeps saved choices and names both buckets.
  f.$("new-session-model").value = JSON.stringify(["muse", ""]);
  f.$("new-session-model").onchange(); await settle();
  assert.match(f.$("new-session-defaults-status").textContent, /Muse Code models could not load\..*Could not refresh Codex; showing previously loaded list\./);

  // Full recovery clears all warnings cleanly.
  failClients = new Set();
  await f.$("refresh-new-session-models").onclick();
  assert.equal(f.$("new-session-defaults-status").classList.has("is-warning"), false);
  assert.equal(f.$("new-session-defaults-status").textContent, "Models refreshed.");
});
