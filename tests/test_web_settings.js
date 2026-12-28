"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const root = "../plugins/agent-coord/scripts/agent_coord/web/";
const settingsSource = fs.readFileSync(require.resolve(root + "settings.js"), "utf8");
const appSource = fs.readFileSync(require.resolve(root + "app.js"), "utf8");
const settle = () => new Promise(resolve => setImmediate(resolve));

function fixture({remote = false, desktop, embedded = false, nativePhone = false, ok = true} = {}) {
  const nodes = new Map(), calls = [], notices = [], panels = [], speech = [], messages = [];
  class Element extends EventTarget {
    constructor() { super(); this.hidden = true; this.textContent = ""; this.disabled = false; this.children = []; }
    click() { return this.onclick?.({preventDefault() {}}); }
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children; }
  }
  const $ = id => { if (!nodes.has(id)) nodes.set(id, new Element()); return nodes.get(id); };
  const document = Object.assign(new EventTarget(), {getElementById: $, createElement: () => new Element(),
    querySelector: selector => nativePhone && selector === "#native-notification-style" ? {} : null});
  const keyListeners = [], addListener = document.addEventListener.bind(document);
  document.addEventListener = (type, listener, options) => {
    if (type === "keydown") keyListeners.push({listener, capture: options === true || options?.capture === true});
    addListener(type, listener, options);
  };
  // Model the document capture -> input -> document bubble event path.
  const keyDown = (target, consume = () => {}, properties = {}) => {
    const event = Object.assign(new Event("keydown", {bubbles: true, cancelable: true}), {key: "Escape", ...properties});
    Object.defineProperty(event, "target", {value: target});
    for (const item of keyListeners.filter(item => item.capture)) item.listener(event);
    if (!event.cancelBubble) consume(event);
    if (!event.cancelBubble) for (const item of keyListeners.filter(item => !item.capture)) item.listener(event);
    return event;
  };
  const env = Object.assign(new EventTarget(), {document, location: {origin: "https://ribbon.test", href: "/settings"},
    agentCoordDesktop: desktop, navigator: {clipboard: {}},
    fetch: async (url, options) => {
      calls.push({url, options});
      return {ok, json: async () => url.endsWith("config") ? {remote, token: "secret-token"} : {enabled: true}};
    },
    agentCoordSpeech: {mountSettings: async (...args) => speech.push(args)},
    agentCoordJev: {mountSettings: () => {}},
    RemoteAccessPanel: class {
      constructor(options) { this.options = options; panels.push(this); }
      open() { this.opened = true; }
    },
  });
  for (const name of ["TurnNotifications", "PhoneNotifications"]) {
    env[name] = class {
      constructor(options) { this.options = options; this.name = name; notices.push(this); }
      async start() { this.started = true; }
      ready() { assert.fail("Settings must not consume notification destinations"); }
    };
  }
  env.window = env; env.parent = embedded ? {document, postMessage: (...args) => messages.push(args)} : env;
  vm.runInNewContext(settingsSource, env);
  return {env, $, calls, notices, panels, speech, messages, keyDown};
}

test("local Settings mounts global preferences and uses authenticated mutation requests", async () => {
  const f = fixture(); await settle();
  assert.equal(f.notices[0].name, "TurnNotifications");
  assert.equal(f.speech.length, 1);
  assert.equal(f.speech[0][0], f.$("speech-settings"));
  assert.equal(f.$("remote-settings").hidden, false);
  assert.equal(f.panels[0].opened, true);
  assert.equal(f.panels[0].options.container, f.$("remote-settings"));
  await f.panels[0].options.request("disable", {});
  const request = f.calls.at(-1);
  assert.equal(request.url, "/api/remote/disable");
  assert.equal(request.options.method, "POST");
  assert.equal(request.options.headers["X-Agent-Coord-Token"], "secret-token");
  assert.equal(f.$("file-settings").hidden, true);
});

test("remote Settings exposes device push controls without consuming click routes or exposing Mac administration", async () => {
  const f = fixture({remote: true}); await settle();
  assert.equal(f.notices[0].name, "PhoneNotifications");
  assert.equal(f.notices[0].options.listen, false);
  assert.equal(f.notices[0].started, true);
  assert.equal(f.$("remote-settings").hidden, true);
  assert.equal(f.panels.length, 0);
  await f.notices[0].options.api("push/subscribe", {subscription: {}});
  assert.equal(f.calls.at(-1).options.headers["X-Agent-Coord-Token"], "secret-token");
});

test("native Settings routes editor choice and Done through the native window", async () => {
  const operations = []; let closed = false;
  const desktop = {closeSettings: async () => { closed = true; }, fileEditor: async action => {
    operations.push(action);
    return action === "choose" ? {name: "Editor", path: "/Applications/Editor.app"} : {name: "System default", path: ""};
  }};
  const f = fixture({desktop}); await settle();
  assert.equal(f.$("file-settings").hidden, false);
  assert.equal(f.$("reset-file-editor").disabled, true);
  await f.$("choose-file-editor").click();
  assert.equal(f.$("file-editor-name").textContent, "Editor");
  assert.equal(f.$("reset-file-editor").disabled, false);
  await f.$("reset-file-editor").click();
  assert.equal(f.$("file-editor-name").textContent, "System default");
  assert.deepEqual(operations, ["get", "choose", "reset"]);
  f.$("close-settings").click(); await settle();
  assert.equal(closed, true);
});

test("iPhone app keeps its existing native push controls", async () => {
  const f = fixture({remote: true, embedded: true, nativePhone: true}); await settle();
  assert.equal(f.notices.length, 0);
  assert.equal(f.$("notifications").hidden, true);
  assert.match(f.$("notification-description").textContent, /Connection settings/);
  assert.equal(f.speech.length, 1);
});

test("embedded Settings closes on Escape and reports configuration errors", async () => {
  const f = fixture({embedded: true, ok: false}); await settle();
  assert.equal(f.$("settings-error").hidden, false);
  assert.match(f.$("settings-error").textContent, /Could not load Settings/);
  const event = Object.assign(new Event("keydown", {cancelable: true}), {key: "Escape"});
  f.env.document.dispatchEvent(event);
  assert.equal(event.defaultPrevented, true);
  assert.equal(f.messages[0][0].type, "ribbon-field-close-settings");
  assert.equal(f.messages[0][1], "https://ribbon.test");
});

test("Escape from a text input closes Settings before the field can consume the key", async () => {
  const f = fixture({embedded: true}); await settle();
  const input = {tagName: "INPUT", type: "url", value: "http://localhost/unsaved", closest: () => null};
  const event = f.keyDown(input, event => { event.preventDefault(); event.stopPropagation(); });
  assert.equal(event.defaultPrevented, true);
  assert.equal(f.messages.length, 1);
  assert.equal(f.messages[0][0].type, "ribbon-field-close-settings");
  assert.equal(input.value, "http://localhost/unsaved");
});

test("Escape retains composition and nested control cancellation", async () => {
  const f = fixture({embedded: true}); await settle();
  const input = {tagName: "INPUT", closest: () => null};
  assert.equal(f.keyDown(input, undefined, {isComposing: true}).defaultPrevented, false);
  for (const target of [{tagName: "SELECT"}, {role: "combobox", expanded: true}]) {
    target.closest = () => target;
    let reachedControl = false;
    f.keyDown(target, event => { reachedControl = true; event.preventDefault(); event.stopPropagation(); });
    assert.equal(reachedControl, true);
  }
  f.env.document.querySelector = selector => selector === "dialog[open]" ? {} : null;
  assert.equal(f.keyDown(input).defaultPrevented, false);
  assert.equal(f.messages.length, 0);
  f.env.document.querySelector = () => null;
  f.keyDown(input);
  assert.equal(f.messages.length, 1);
});

test("browser Settings preserves the workspace and unloads previews when its dialog closes", () => {
  const nodes = new Map(), env = new EventTarget(), navigation = [];
  const $ = id => {
    if (!nodes.has(id)) nodes.set(id, Object.assign(new EventTarget(), {
      attributes: {}, visible: true, getClientRects() { return this.visible ? [1] : []; },
      getAttribute(key) { return this.attributes[key] || null; },
      removeAttribute(key) { delete this.attributes[key]; },
      focus() { env.focused = id; },
    }));
    return nodes.get(id);
  };
  const frame = $("settings-frame"), dialog = $("settings-dialog");
  frame.contentWindow = {};
  Object.defineProperty(frame, "src", {set(value) { this.attributes.src = value; }});
  dialog.showModal = () => { dialog.open = true; };
  dialog.close = () => { dialog.open = false; dialog.dispatchEvent(new Event("close")); };
  const context = {window: env, $, location: {origin: "https://ribbon.test"},
    setNavigation: open => navigation.push(open), showError: assert.fail};
  vm.runInNewContext(appSource.slice(appSource.indexOf('$("open-settings").onclick'), appSource.indexOf('const mobileNavigation')), context);
  const open = () => $("open-settings").onclick({preventDefault() {}});
  open();
  assert.equal(dialog.open, true);
  assert.equal(frame.getAttribute("src"), "/settings?embedded=1");
  assert.deepEqual(navigation, [false]);
  const message = (origin, source) => env.dispatchEvent(Object.assign(new Event("message"),
    {origin, source, data: {type: "ribbon-field-close-settings"}}));
  message("https://evil.test", frame.contentWindow);
  message("https://ribbon.test", {});
  assert.equal(dialog.open, true);
  $("open-settings").visible = false;
  message("https://ribbon.test", frame.contentWindow);
  assert.equal(dialog.open, false);
  assert.equal(frame.getAttribute("src"), null);
  assert.equal(env.focused, "menu-toggle");
  open();
  assert.equal(frame.getAttribute("src"), "/settings?embedded=1", "reopening loads fresh preference state");
  dialog.close();
  let nativeOpened = false;
  env.agentCoordDesktop = {openSettings: async () => { nativeOpened = true; }};
  open();
  assert.equal(nativeOpened, true);
  assert.equal(dialog.open, false);
});

function compactionServer(settings) {
  let current = {...settings};
  return async (path, body) => {
    if ("threshold_tokens" in body) current = {...current, threshold_tokens: body.threshold_tokens ?? current.default_tokens, custom: body.threshold_tokens !== null};
    if ("enabled" in body) current = {...current, enabled: body.enabled};
    return {...current};
  };
}
function compactionFixture(settings, respond = compactionServer(settings)) {
  const env = {};
  vm.runInNewContext(settingsSource, env);
  const nodes = new Map(), calls = [], reports = [];
  class Element extends EventTarget {
    constructor() { super(); this.hidden = true; this.value = ""; this.checked = false; this.disabled = false; this.textContent = ""; this.attributes = {}; this.classes = new Set(); }
    setAttribute(key, value) { this.attributes[key] = value; }
    removeAttribute(key) { delete this.attributes[key]; }
    get classList() { const classes = this.classes; return {add: name => classes.add(name), remove: name => classes.delete(name)}; }
  }
  const $ = id => { if (!nodes.has(id)) nodes.set(id, new Element()); return nodes.get(id); };
  const api = async (path, body) => { calls.push(JSON.parse(JSON.stringify({path, body}))); return respond(path, body); };
  env.AntigravityCompactionSettings.mount({document: {getElementById: $}, api, settings, report: error => reports.push(error)});
  return {$, calls, reports, Settings: env.AntigravityCompactionSettings};
}
const compactionDefaults = {enabled: true, threshold_tokens: 750000, custom: false, default_tokens: 750000, minimum_tokens: 100000, maximum_tokens: 1048576, environment_tokens: null};

test("Antigravity compaction shows the 750,000-token default and saves a custom value", async () => {
  const f = compactionFixture(compactionDefaults);
  assert.equal(f.$("antigravity-compaction-settings").hidden, false);
  assert.equal(f.$("antigravity-compaction-enabled").checked, true);
  assert.equal(f.$("antigravity-compaction-tokens").value, "750,000");
  assert.equal(f.$("antigravity-compaction-default").disabled, true);
  assert.match(f.$("antigravity-compaction-status").textContent, /default/);
  f.$("antigravity-compaction-tokens").value = "500 000";
  f.$("antigravity-compaction-tokens").dispatchEvent(new Event("change")); await settle();
  assert.deepEqual(f.calls, [{path: "antigravity/compaction", body: {threshold_tokens: 500000}}]);
  assert.equal(f.$("antigravity-compaction-tokens").value, "500,000");
  assert.equal(f.$("antigravity-compaction-default").disabled, false);
  assert.match(f.$("antigravity-compaction-status").textContent, /Saved\. Compacts at 500,000 tokens/);
  f.$("antigravity-compaction-default").onclick(); await settle();
  assert.deepEqual(f.calls.at(-1).body, {enabled: true, threshold_tokens: null});
  assert.equal(f.$("antigravity-compaction-tokens").value, "750,000");
  assert.equal(f.$("antigravity-compaction-default").disabled, true);
});

test("Antigravity compaction rejects out-of-range input without saving", async () => {
  const f = compactionFixture(compactionDefaults);
  for (const value of ["99,999", "1048577", "lots", "", "-5", "1.5e6"]) {
    f.$("antigravity-compaction-tokens").value = value;
    f.$("antigravity-compaction-tokens").dispatchEvent(new Event("change")); await settle();
    assert.equal(f.$("antigravity-compaction-tokens").attributes["aria-invalid"], "true", value);
    assert.match(f.$("antigravity-compaction-status").textContent, /from 100,000 to 1,048,576/);
  }
  assert.equal(f.calls.length, 0);
  assert.equal(f.Settings.parse("1_048_576"), 1048576);
});

test("Antigravity compaction turns off and back on with the previous threshold", async () => {
  const f = compactionFixture({...compactionDefaults, threshold_tokens: 400000, custom: true});
  f.$("antigravity-compaction-enabled").checked = false;
  await f.$("antigravity-compaction-enabled").onchange();
  assert.deepEqual(f.calls.at(-1).body, {enabled: false});
  assert.equal(f.$("antigravity-compaction-tokens").disabled, true);
  assert.equal(f.$("antigravity-compaction-tokens").value, "400,000");
  assert.equal(f.$("antigravity-compaction-default").disabled, false);
  assert.match(f.$("antigravity-compaction-status").textContent, /^Off\./);
  f.$("antigravity-compaction-enabled").checked = true;
  await f.$("antigravity-compaction-enabled").onchange();
  assert.deepEqual(f.calls.at(-1).body, {enabled: true});
  assert.equal(f.$("antigravity-compaction-tokens").value, "400,000");
  assert.match(f.$("antigravity-compaction-status").textContent, /On\. Compacts at 400,000 tokens/);
  assert.equal(f.$("antigravity-compaction-tokens").disabled, false);
});

test("Antigravity compaction keeps the saved value and reports a failed save", async () => {
  const f = compactionFixture(compactionDefaults, async () => { throw Error("Could not update Settings."); });
  f.$("antigravity-compaction-tokens").value = "600000";
  f.$("antigravity-compaction-tokens").dispatchEvent(new Event("change")); await settle();
  assert.equal(f.reports.length, 1);
  assert.equal(f.$("antigravity-compaction-tokens").value, "750,000");
  assert.equal(f.$("antigravity-compaction-tokens").disabled, false);
  assert.match(f.$("antigravity-compaction-status").textContent, /Not saved/);
  assert.equal(f.$("antigravity-compaction-status").classes.has("settings-field-error"), true);
});

test("Antigravity compaction is read-only while an environment variable overrides it", () => {
  const f = compactionFixture({...compactionDefaults, environment_tokens: 0});
  assert.equal(f.$("antigravity-compaction-enabled").checked, false);
  assert.equal(f.$("antigravity-compaction-enabled").disabled, true);
  assert.equal(f.$("antigravity-compaction-tokens").disabled, true);
  assert.match(f.$("antigravity-compaction-status").textContent, /AGENT_COORD_ANTIGRAVITY_AUTO_COMPACT_TOKENS/);
});

test("Settings mounts the Antigravity control only when the backend provides it, and records failures", async () => {
  const absent = fixture(); await settle();
  assert.equal(absent.$("antigravity-compaction-settings").hidden, true);
  const failing = fixture({ok: false}); await settle();
  assert.equal(failing.$("settings-error").hidden, false);
});

test("Antigravity compaction keeps the user's pending choice on screen while saving", async () => {
  let finish;
  const f = compactionFixture(compactionDefaults, (path, body) => new Promise(resolve => { finish = () => resolve({...compactionDefaults, enabled: body.enabled}); }));
  f.$("antigravity-compaction-enabled").checked = false;
  const saving = f.$("antigravity-compaction-enabled").onchange();
  assert.equal(f.$("antigravity-compaction-enabled").checked, false);
  assert.equal(f.$("antigravity-compaction-enabled").disabled, true);
  assert.equal(f.$("antigravity-compaction-status").textContent, "Saving…");
  finish(); await saving;
  assert.equal(f.$("antigravity-compaction-enabled").checked, false);
  assert.equal(f.$("antigravity-compaction-enabled").disabled, false);
});

test("Antigravity compaction avoids duplicate writes or clearing status on blur after Enter", async () => {
  let fail = false;
  const server = compactionServer(compactionDefaults);
  const f = compactionFixture(compactionDefaults, async (path, body) => {
    if (fail) throw Error("Could not update Settings.");
    return server(path, body);
  });
  const tokens = f.$("antigravity-compaction-tokens");
  tokens.value = "500000";
  tokens.dispatchEvent(new Event("input"));
  tokens.dispatchEvent(Object.assign(new Event("keydown", {cancelable: true}), {key: "Enter"}));
  await settle();
  assert.equal(f.calls.length, 1);
  assert.match(f.$("antigravity-compaction-status").textContent, /Saved\. Compacts at 500,000/);
  // Subsequent change event on blur does not wipe the Saved confirmation or repeat the POST.
  tokens.dispatchEvent(new Event("change")); await settle();
  assert.equal(f.calls.length, 1);
  assert.match(f.$("antigravity-compaction-status").textContent, /Saved\. Compacts at 500,000/);

  // Failed write restores value and keeps the error visible even if change fires on blur.
  fail = true;
  tokens.value = "600000";
  tokens.dispatchEvent(new Event("input"));
  tokens.dispatchEvent(Object.assign(new Event("keydown", {cancelable: true}), {key: "Enter"}));
  await settle();
  assert.equal(f.calls.length, 2);
  assert.equal(tokens.value, "500,000");
  assert.match(f.$("antigravity-compaction-status").textContent, /Not saved/);
  tokens.dispatchEvent(new Event("change")); await settle();
  assert.equal(f.calls.length, 2);
  assert.match(f.$("antigravity-compaction-status").textContent, /Not saved/);

  // Retrying after recovery succeeds once.
  fail = false;
  tokens.value = "600000";
  tokens.dispatchEvent(new Event("input"));
  tokens.dispatchEvent(new Event("change")); await settle();
  assert.equal(f.calls.length, 3);
  assert.equal(tokens.value, "600,000");
  assert.match(f.$("antigravity-compaction-status").textContent, /Saved\. Compacts at 600,000/);
});

test("Antigravity compaction updates its scope badge for environment overrides", () => {
  const normal = compactionFixture(compactionDefaults);
  assert.equal(normal.$("antigravity-compaction-scope").textContent, "Every device");
  assert.equal(normal.$("antigravity-compaction-scope").classes.has("is-override"), false);
  const overridden = compactionFixture({...compactionDefaults, environment_tokens: 600000});
  assert.equal(overridden.$("antigravity-compaction-scope").textContent, "Mac environment override");
  assert.equal(overridden.$("antigravity-compaction-scope").classes.has("is-override"), true);
});

function errorBannerFixture(handler) {
  const nodes = new Map(), alerts = [];
  class Element extends EventTarget {
    constructor() {
      super();
      this.hidden = true; this.textContent = ""; this.value = ""; this.checked = false;
      this.disabled = false; this.children = []; this.attributes = {}; this.classes = new Set();
    }
    setAttribute(key, value) { this.attributes[key] = value; }
    removeAttribute(key) { delete this.attributes[key]; }
    get classList() {
      const classes = this.classes;
      return {add: (...names) => names.forEach(n => classes.add(n)), remove: (...names) => names.forEach(n => classes.delete(n))};
    }
    click() { return this.onclick?.({preventDefault() {}}); }
    append(...children) { this.children.push(...children); }
    replaceChildren(...children) { this.children = children; }
  }
  const $ = id => { if (!nodes.has(id)) nodes.set(id, new Element()); return nodes.get(id); };
  const document = Object.assign(new EventTarget(), {
    getElementById: $, createElement: () => new Element(), querySelector: () => null,
  });
  const env = Object.assign(new EventTarget(), {
    document, location: {origin: "https://ribbon.test", href: "/settings", pathname: "/settings"},
    navigator: {clipboard: {}},
    localStorage: {getItem: () => null, setItem() {}},
    createErrorAlertReporter: () => ({toast: error => alerts.push(error.message || String(error))}),
    fetch: async (url, options) => {
      if (url.endsWith("config")) {
        return {ok: true, json: async () => ({
          remote: false, token: "secret-token", cwd: "/workspace",
          antigravityCompaction: {...compactionDefaults},
          notificationPreferences: {distinguish_standing: true},
        })};
      }
      if (url.includes("/models?client=")) return {ok: true, json: async () => ({data: []})};
      if (url.endsWith("launch-metrics")) return {ok: true, json: async () => ({available: false, enabled: false})};
      return handler(url, options ? JSON.parse(options.body || "null") : null);
    },
    agentCoordSpeech: {mountSettings: async () => {}},
    agentCoordJev: {mountSettings: () => {}},
    RemoteAccessPanel: class { open() {} },
    TurnNotifications: class {},
    PhoneNotifications: class { async start() {} },
  });
  env.window = env; env.parent = env;
  vm.runInNewContext(settingsSource, env);
  return {$, alerts};
}

test("Settings error banner clears only its own recovered failure and preserves durable reporting and unrelated identical-text errors", async () => {
  let failCompaction = true, failNotif = false, releaseCompaction = null;
  let currentCompaction = {...compactionDefaults}, currentStanding = true;
  const f = errorBannerFixture(async (url, body) => {
    if (url.endsWith("antigravity/compaction")) {
      if (releaseCompaction) await new Promise(resolve => { releaseCompaction.wait = resolve; });
      if (failCompaction) return {ok: false, status: 503, json: async () => ({error: "Could not save preferences."})};
      if ("threshold_tokens" in body) currentCompaction = {...currentCompaction, threshold_tokens: body.threshold_tokens ?? currentCompaction.default_tokens, custom: body.threshold_tokens !== null};
      return {ok: true, json: async () => ({...currentCompaction})};
    }
    if (url.endsWith("notifications/preferences")) {
      if (failNotif) return {ok: false, status: 503, json: async () => ({error: "Could not save preferences."})};
      currentStanding = body.distinguish_standing;
      return {ok: true, json: async () => ({distinguish_standing: currentStanding})};
    }
    return {ok: true, json: async () => ({})};
  });
  await settle(); await settle();

  const tokens = f.$("antigravity-compaction-tokens");
  const standing = f.$("standing-notifications");
  const banner = f.$("settings-error");

  // 1. Compaction fails -> banner shows and durable alert fires.
  tokens.value = "510000";
  tokens.dispatchEvent(new Event("input"));
  tokens.dispatchEvent(Object.assign(new Event("keydown", {cancelable: true}), {key: "Enter"}));
  await settle(); await settle();
  assert.equal(banner.hidden, false);
  assert.equal(banner.textContent, "Could not save preferences.");
  assert.deepEqual(f.alerts, ["Could not save preferences."]);

  // 2. Unrelated setting succeeds (standing notifications) -> compaction's unresolved banner error stays visible.
  standing.checked = false;
  await standing.onchange();
  assert.equal(banner.hidden, false);
  assert.equal(banner.textContent, "Could not save preferences.");

  // 3. Delayed compaction retry starts; while in flight, standing notifications fails with IDENTICAL text.
  failCompaction = false;
  releaseCompaction = {};
  tokens.value = "510000";
  tokens.dispatchEvent(new Event("input"));
  tokens.dispatchEvent(Object.assign(new Event("keydown", {cancelable: true}), {key: "Enter"}));
  await settle();
  failNotif = true;
  standing.checked = true;
  await standing.onchange();
  assert.deepEqual(f.alerts, ["Could not save preferences.", "Could not save preferences."]);

  // Compaction retry now completes -> clears compaction's own error, but keeps standing notifications' identical-text failure.
  const finish = releaseCompaction.wait;
  releaseCompaction = null;
  finish();
  await settle(); await settle();
  assert.equal(tokens.value, "510,000");
  assert.equal(banner.hidden, false);
  assert.equal(banner.textContent, "Could not save preferences.");

  // 4. Standing notifications retries and succeeds -> banner finally clears cleanly.
  failNotif = false;
  standing.checked = true;
  await standing.onchange();
  assert.equal(banner.hidden, true);
  assert.equal(banner.textContent, "");
});
