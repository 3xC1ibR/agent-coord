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

test("Settings section jumps land below the sticky header and manual scroll overrides stale focus", async () => {
  const nodes = new Map();
  let scrollY = 0, activeElement = null;
  const headerRect = {top: 0, bottom: 65, height: 65, width: 356};
  const sectionLayout = [
    {id: "new-session-defaults-section", navLabel: "New defaults", top: 80, height: 320},
    {id: "antigravity-compaction-settings", navLabel: "Compaction", top: 420, height: 220},
    {id: "appearance-section", navLabel: "Appearance", top: 660, height: 140},
    {id: "notifications-section", navLabel: "Notifications", top: 820, height: 220},
    {id: "speech-settings", navLabel: "Speech", top: 1060, height: 340},
  ];
  const docHeight = 1600, viewHeight = 760;
  class Element extends EventTarget {
    constructor(id = "") {
      super();
      this.id = id; this.hidden = false; this.textContent = ""; this.value = "";
      this.disabled = false; this.children = []; this.dataset = {}; this.attributes = {};
      this.classes = new Set();
      this.style = {setProperty() {}};
    }
    get classList() {
      const c = this.classes;
      return {add: (...n) => n.forEach(x => c.add(x)), remove: (...n) => n.forEach(x => c.delete(x)), contains: x => c.has(x)};
    }
    setAttribute(k, v) { this.attributes[k] = v; }
    removeAttribute(k) { delete this.attributes[k]; }
    getAttribute(k) { return this.attributes[k] ?? null; }
    append(...items) { this.children.push(...items); }
    before() {}
    replaceChildren(...items) { this.children = items; }
    querySelector(sel) {
      if (sel === "h2") return this._h2 || null;
      if (sel === ".settings-nav-label") return this._label || (this._label = new Element());
      return null;
    }
    querySelectorAll(sel) { return sel === ".settings-nav-item" ? this.children : []; }
    closest(sel) {
      if (sel === ".settings-section") return this._section || null;
      return null;
    }
    getBoundingClientRect() {
      if (this._rect) return this._rect();
      return {top: 0, bottom: 0, height: 0, width: 0};
    }
  }
  const $ = id => { if (!nodes.has(id)) nodes.set(id, new Element(id)); return nodes.get(id); };
  const sections = sectionLayout.map(info => {
    const sec = $(info.id);
    sec.dataset.navLabel = info.navLabel;
    sec._rect = () => ({top: info.top - scrollY, bottom: info.top + info.height - scrollY, height: info.height, width: 324});
    const h2 = new Element();
    h2.textContent = info.navLabel;
    h2._rect = () => ({top: info.top - scrollY, bottom: info.top + 24 - scrollY, height: 24, width: 200});
    sec._h2 = h2;
    return sec;
  });
  const model = $("new-session-model");
  model._section = sections[0];
  model._rect = () => ({top: 160 - scrollY, bottom: 204 - scrollY, height: 44, width: 300});
  const header = new Element("settings-header");
  header._rect = () => headerRect;
  const docEl = {scrollHeight: docHeight, style: {vars: {}, setProperty(k, v) { this.vars[k] = v; }}};
  const document = Object.assign(new EventTarget(), {
    documentElement: docEl, body: new Element("body"),
    get activeElement() { return activeElement; },
    getElementById: $, createElement: () => new Element(),
    querySelector: sel => sel === ".settings-header" ? header : null,
    querySelectorAll: sel => sel === ".settings-section" ? sections : [],
  });
  const env = Object.assign(new EventTarget(), {
    document, innerWidth: 356, innerHeight: viewHeight,
    scrollTo({top}) { scrollY = Math.max(0, Math.min(docHeight - viewHeight, top)); },
    scrollBy(x, y) { scrollY = Math.max(0, Math.min(docHeight - viewHeight, scrollY + y)); },
    location: {origin: "https://ribbon.test", href: "/settings", pathname: "/settings"},
    navigator: {clipboard: {}},
    localStorage: {getItem: () => null, setItem() {}},
    fetch: async url => {
      if (url.endsWith("config")) return {ok: true, json: async () => ({remote: true, token: "t", cwd: "/w", antigravityCompaction: {...compactionDefaults}, notificationPreferences: {distinguish_standing: true}})};
      if (url.includes("/models?client=")) return {ok: true, json: async () => ({data: []})};
      return {ok: true, json: async () => ({})};
    },
    agentCoordSpeech: {mountSettings: async () => {}},
    agentCoordJev: {mountSettings: () => {}},
    RemoteAccessPanel: class { open() {} },
    TurnNotifications: class {},
    PhoneNotifications: class { async start() {} },
  });
  Object.defineProperty(env, "scrollY", {get: () => scrollY});
  env.window = env; env.parent = env;
  vm.runInNewContext(settingsSource, env);
  await settle(); await settle();

  const jump = $("settings-section-jump");
  const rail = $("settings-nav");
  assert.equal(docEl.style.vars["--settings-sticky-top"], "65px");
  assert.deepEqual(jump.children.map(o => o.textContent), ["New defaults", "Compaction", "Appearance", "Notifications", "Speech"]);
  assert.equal(rail.children[0].getAttribute("aria-current"), "location");

  // Jump to Appearance lands heading exactly 12px below 65px header (scrollY = 660 - 65 - 12 = 583).
  jump.value = "appearance-section";
  jump.onchange();
  assert.equal(scrollY, 583);
  assert.equal(jump.value, "appearance-section");
  env.dispatchEvent(new Event("scroll"));
  assert.equal(jump.value, "appearance-section");

  // Clamped jump to last section (Speech) keeps Speech selected.
  jump.value = "speech-settings";
  jump.onchange();
  assert.equal(scrollY, docHeight - viewHeight);
  assert.equal(jump.value, "speech-settings");

  // Focus in New defaults selects New defaults, then wheel + manual scroll to Notifications overrides stale focus.
  scrollY = 0;
  env.dispatchEvent(new Event("scroll"));
  activeElement = model;
  const focusEvent = new Event("focusin");
  Object.defineProperty(focusEvent, "target", {value: model});
  document.dispatchEvent(focusEvent);
  assert.equal(jump.value, "new-session-defaults-section");

  env.dispatchEvent(new Event("wheel"));
  scrollY = 743; // Notifications top (820) sits at 77px (12px below 65px header)
  env.dispatchEvent(new Event("scroll"));
  assert.equal(jump.value, "notifications-section");
});

test("Settings stylesheet scopes scroll-margin-top to scrollable content controls rather than root scroll-padding-top", () => {
  const css = fs.readFileSync(require.resolve(root + "settings.css"), "utf8");
  assert.equal(/scroll-padding-top\s*:/.test(css), false,
    "root scroll-padding-top causes Chromium to scroll when focusing visible sticky header/rail controls");
  assert.match(css, /\.settings-content\s+:is\([^)]*button[^)]*select[^)]*\)\s*\{[^}]*scroll-margin-top\s*:\s*calc\(var\(--settings-sticky-top\)/,
    "scrollable content controls retain scroll-margin-top clear of the sticky header");
  assert.match(css, /\.settings-section\s*\{[^}]*scroll-margin-top\s*:\s*0\s*;/,
    "sections keep scroll-margin-top: 0 to avoid double-counting jump offsets");
});

test("Settings phone notifications distinguish missing availability, explicit server error, loading, busy, and desktop guidance", async () => {
  const pushSource = fs.readFileSync(require.resolve(root + "push-notifications.js"), "utf8");
  const desktopSource = fs.readFileSync(require.resolve(root + "notifications.js"), "utf8");
  function mountNotifications({remote = true, pushResponse, permission = "default", supported = true} = {}) {
    const nodes = new Map(), alerts = [];
    class Element extends EventTarget {
      constructor(id = "") {
        super();
        this.id = id; this.hidden = false; this.textContent = ""; this.value = "";
        this.disabled = false; this.title = ""; this.children = []; this.attributes = {};
        this.classes = new Set(); this.className = "";
      }
      setAttribute(k, v) { this.attributes[k] = v; }
      removeAttribute(k) { delete this.attributes[k]; }
      getAttribute(k) { return this.attributes[k] ?? null; }
      get classList() {
        const c = this.classes;
        return {add: (...n) => n.forEach(x => c.add(x)), remove: (...n) => n.forEach(x => c.delete(x)), contains: x => c.has(x)};
      }
      after() {}
      before() {}
      append(...items) { this.children.push(...items); }
      replaceChildren(...items) { this.children = items; }
    }
    const $ = id => { if (!nodes.has(id)) nodes.set(id, new Element(id)); return nodes.get(id); };
    $("notification-availability").hidden = true;
    $("settings-error").hidden = true;
    const reg = {pushManager: {getSubscription: async () => null, subscribe: async () => ({toJSON: () => ({endpoint: "https://push.test/1"})})}};
    const document = Object.assign(new EventTarget(), {
      getElementById: $, createElement: () => new Element(),
      querySelector: () => null, querySelectorAll: () => [], hidden: false, visibilityState: "visible", hasFocus: () => false,
    });
    const env = Object.assign(new EventTarget(), {
      document, isSecureContext: true, PushManager: supported ? {} : undefined, atob,
      Notification: supported ? Object.assign(function Notification() {}, {permission, requestPermission: async () => permission}) : undefined,
      navigator: {clipboard: {}, serviceWorker: supported ? {register: async () => reg, ready: Promise.resolve(reg), addEventListener() {}, removeEventListener() {}} : undefined},
      localStorage: {getItem: () => null, setItem() {}},
      location: {origin: "https://ribbon.test", href: "/settings", pathname: "/settings"},
      setInterval: () => 1, clearInterval() {},
      createErrorAlertReporter: () => ({toast: err => alerts.push(err.message || String(err))}),
      fetch: async url => {
        if (url.endsWith("config")) return {ok: true, json: async () => ({remote, token: "t", cwd: "/w"})};
        if (url.includes("/models?client=")) return {ok: true, json: async () => ({data: []})};
        if (url.endsWith("launch-metrics")) return {ok: true, json: async () => ({available: false, enabled: false})};
        if (url.endsWith("push/status")) return pushResponse();
        return {ok: true, json: async () => ({})};
      },
      agentCoordSpeech: {mountSettings: async () => {}},
      agentCoordJev: {mountSettings: () => {}},
      RemoteAccessPanel: class { open() {} },
    });
    env.window = env; env.parent = env;
    let instance = null;
    const BasePhone = vm.runInNewContext(pushSource + "\nPhoneNotifications;", {});
    const BaseDesktop = vm.runInNewContext(desktopSource + "\nTurnNotifications;", {});
    env.PhoneNotifications = class extends BasePhone {
      constructor(opts) { super(opts, env); instance = this; }
    };
    env.TurnNotifications = class extends BaseDesktop {
      constructor(opts) { super(opts, env); }
    };
    vm.runInNewContext(settingsSource, env);
    return {$, env, alerts, instance: () => instance};
  }

  // 1. Missing availability ({enabled: false}) -> hides inert button, shows concise known-state status without guessing cause/denial/device.
  const missing = mountNotifications({pushResponse: async () => ({ok: true, json: async () => ({enabled: false})})});
  await settle(); await settle(); await settle();
  assert.equal(missing.$("notifications").hidden, true);
  assert.equal(missing.$("notification-availability").hidden, false);
  assert.equal(missing.$("notification-availability").textContent, "Phone notifications are currently unavailable.");
  assert.doesNotMatch(missing.$("notification-availability").textContent, /denied|blocked|Home Screen|server|package|Mac/i);

  // 2. Explicit unavailable with real server error -> hides inert button, preserves exact server guidance once without duplicating in #notification-availability.
  let serverPayload = {available: false, enabled: false, error: "This server needs the Web Push package."};
  const explicit = mountNotifications({pushResponse: async () => ({ok: true, json: async () => serverPayload})});
  await settle(); await settle(); await settle();
  assert.equal(explicit.$("notifications").hidden, true);
  assert.equal(explicit.$("notification-availability").hidden, true);
  assert.equal(explicit.instance().message.textContent, "This server needs the Web Push package.");
  assert.match(explicit.$("notifications").getAttribute("aria-describedby"), /notification-client-status/);

  // 2b. Transitioning from server-unavailable back to actionable restores the real button and clears unavailable status.
  serverPayload = {available: true, enabled: false, publicKey: "BAAA"};
  await explicit.instance().start();
  await settle(); await settle();
  assert.equal(explicit.$("notifications").hidden, false);
  assert.equal(explicit.$("notifications").disabled, false);
  assert.equal(explicit.$("notifications").textContent, "Enable phone notifications");
  assert.equal(explicit.$("notification-availability").hidden, true);
  assert.equal(explicit.instance().message.textContent, "");

  // 3. Delayed loading distinguishes checking from unavailable, then settles to enabled without false unavailable text.
  let resolvePush;
  const delayed = mountNotifications({pushResponse: () => new Promise(r => { resolvePush = () => r({ok: true, json: async () => ({available: true, enabled: false, publicKey: "BAAA"})}); })});
  await settle(); await settle();
  assert.equal(delayed.$("notifications").hidden, false);
  assert.equal(delayed.$("notifications").disabled, true);
  assert.match(delayed.$("notification-availability").textContent, /Checking phone notifications/);
  resolvePush();
  await settle(); await settle(); await settle();
  assert.equal(delayed.$("notifications").hidden, false);
  assert.equal(delayed.$("notifications").disabled, false);
  assert.equal(delayed.$("notifications").textContent, "Enable phone notifications");
  assert.equal(delayed.$("notification-availability").hidden, true);

  // 4. Desktop denied surfaces browser recovery guidance visibly.
  const desk = mountNotifications({remote: false, permission: "denied"});
  await settle(); await settle();
  assert.equal(desk.$("notifications").hidden, false);
  assert.equal(desk.$("notifications").disabled, true);
  assert.equal(desk.$("notifications").textContent, "Notifications blocked");
  assert.equal(desk.$("notification-availability").hidden, false);
  assert.match(desk.$("notification-availability").textContent, /browser settings/);
});

test("Settings notification scope cues allow natural wrapping at enlarged text sizes without clipping", () => {
  const css = fs.readFileSync(require.resolve(root + "settings.css"), "utf8");
  const match = css.match(/\.settings-row-scope\s*\{([^}]*)\}/);
  assert.ok(match, "settings.css defines .settings-row-scope");
  const block = match[1];
  assert.doesNotMatch(block, /white-space\s*:\s*nowrap/i,
    "scope cues must not disable wrapping on narrow enlarged-text viewports");
  assert.match(block, /white-space\s*:\s*normal\s*;/,
    "scope cues explicitly allow multi-line wrapping");
  assert.match(block, /overflow-wrap\s*:\s*(?:break-word|anywhere)\s*;/,
    "scope cues break safely inside narrow containers");
  assert.match(block, /min-width\s*:\s*0\s*;/,
    "scope cues shrink inside flex layouts without overflowing");
});

test("Settings stylesheet distinguishes enabled quiet actions from disabled buttons without altering navigation controls", () => {
  const css = fs.readFileSync(require.resolve(root + "settings.css"), "utf8");
  assert.match(css, /#close-settings\s*\{[^}]*background\s*:\s*transparent\s*;[^}]*color\s*:\s*var\(--ink\)\s*;[^}]*border-color\s*:\s*var\(--line-strong\)\s*;/,
    "Done keeps quiet transparent treatment with --ink label and visible control boundary");
  assert.match(css, /#close-settings:hover:not\(:disabled\)\s*\{[^}]*background\s*:\s*var\(--hover-bg\)\s*;/,
    "Done retains hover feedback despite ID specificity");
  assert.match(css, /\.settings-section\s+\.settings-row-status\s+button\s*\{[^}]*background\s*:\s*transparent\s*;[^}]*color\s*:\s*var\(--ink\)\s*;[^}]*border-color\s*:\s*var\(--line-strong\)\s*;/,
    "healthy Refresh models uses quiet transparent background with --ink and visible boundary");
  assert.match(css, /\.settings-section\s+\.settings-row-status\.is-warning\s+button:not\(:disabled\)\s*\{[^}]*background\s*:\s*var\(--surface\)\s*;[^}]*color\s*:\s*var\(--ink\)\s*;/,
    "catalog-failure Refresh models elevates above healthy quiet action");
  assert.match(css, /\.settings-section\s+button:disabled,\s*#close-settings:disabled\s*\{[^}]*border-color\s*:\s*var\(--line\)\s*;/,
    "disabled Settings buttons retain distinct muted border");
  assert.match(css, /@media\s*\(forced-colors:\s*active\)[\s\S]*\.settings-section\s+button:disabled,\s*#close-settings:disabled\s*\{[^}]*color\s*:\s*GrayText\s*;/,
    "forced colors distinguishes disabled buttons via GrayText");
});

test("Antigravity compaction invalid-threshold message includes the actual last applied threshold", async () => {
  const server = compactionServer(compactionDefaults);
  let fail = false;
  const f = compactionFixture(compactionDefaults, async (path, body) => {
    if (fail) throw Error("Could not update Settings.");
    return server(path, body);
  });
  const tokens = f.$("antigravity-compaction-tokens");
  tokens.value = "500";
  tokens.dispatchEvent(new Event("change"));
  assert.equal(f.calls.length, 0);
  assert.equal(tokens.attributes["aria-invalid"], "true");
  assert.match(f.$("antigravity-compaction-status").textContent, /100,000 to 1,048,576.*Still using 750,000 tokens\./);

  // Save custom 500,000, fail saving 600,000, then enter invalid 50 -> cites 500,000 (not 750,000 or failed 600,000).
  tokens.value = "500000";
  tokens.dispatchEvent(new Event("input"));
  tokens.dispatchEvent(new Event("change")); await settle();
  fail = true;
  tokens.value = "600000";
  tokens.dispatchEvent(new Event("input"));
  tokens.dispatchEvent(new Event("change")); await settle();
  tokens.value = "50";
  tokens.dispatchEvent(new Event("input"));
  tokens.dispatchEvent(new Event("change"));
  assert.match(f.$("antigravity-compaction-status").textContent, /100,000 to 1,048,576.*Still using 500,000 tokens\./);
});

test("Settings markup and stylesheet place Permissions control directly beneath its label on narrow screens and mark remote Speech read-only", () => {
  const html = fs.readFileSync(require.resolve(root + "settings.html"), "utf8");
  const css = fs.readFileSync(require.resolve(root + "settings.css"), "utf8");
  const labelPos = html.indexOf('for="new-session-permissions"');
  const selectPos = html.indexOf('id="new-session-permissions"');
  const descPos = html.indexOf('id="new-session-permissions-description"');
  assert.ok(labelPos > 0 && labelPos < selectPos && selectPos < descPos,
    "Permissions DOM places label -> select -> description for consistent narrow-screen flow");
  assert.match(css, /#speech-settings\[data-remote-readonly="true"\]\s+:is\(input,\s*select\):disabled\s*\{[^}]*appearance\s*:\s*none\s*;/,
    "remote read-only Speech removes interactive dropdown chevron on disabled Voice select");
  assert.match(css, /\.settings-disclosure\s+summary\s*\{/,
    "Settings styles the accessible Mac setup disclosure");
});

test("remote Speech locks all fields and hides Save immediately while settings load, on 503 failure, and on success without altering local Mac editing", async () => {
  const speechSource = fs.readFileSync(require.resolve(root + "speech.js"), "utf8");

  class MiniNode extends EventTarget {
    constructor(tag = "DIV") {
      super();
      this.tagName = tag.toUpperCase();
      this.id = "";
      this.className = "";
      this.dataset = {};
      this.attributes = {};
      this.children = [];
      this.parentElement = null;
      this.hidden = false;
      this.disabled = false;
      this.value = "";
      this.type = "";
      this.name = "";
      this.textContent = "";
      this.isConnected = true;
      this.classList = {
        contains: cls => this.className.split(/\s+/).includes(cls),
        add: (...cls) => { const s = new Set(this.className.split(/\s+/).filter(Boolean)); cls.forEach(c => s.add(c)); this.className = [...s].join(" "); },
        remove: (...cls) => { const s = new Set(this.className.split(/\s+/).filter(Boolean)); cls.forEach(c => s.delete(c)); this.className = [...s].join(" "); },
      };
    }
    setAttribute(k, v) { this.attributes[k] = String(v); }
    getAttribute(k) { return this.attributes[k] ?? null; }
    append(...items) {
      for (const item of items) {
        if (typeof item === "string") { this.textContent += item; continue; }
        if (item.parentElement) item.parentElement.children = item.parentElement.children.filter(c => c !== item);
        item.parentElement = this;
        this.children.push(item);
      }
    }
    replaceChildren(...items) { this.children = []; this.append(...items); }
    before(node) {
      const idx = this.parentElement.children.indexOf(this);
      node.parentElement = this.parentElement;
      this.parentElement.children.splice(idx, 0, node);
    }
    replaceWith(node) {
      const idx = this.parentElement.children.indexOf(this);
      node.parentElement = this.parentElement;
      this.parentElement.children.splice(idx, 1, node);
    }
    remove() {
      if (this.parentElement) this.parentElement.children = this.parentElement.children.filter(c => c !== this);
      this.parentElement = null;
    }
    _matches(sel) {
      sel = sel.trim().replace(/^:scope\s*>\s*/, "");
      if (sel.includes(">")) {
        const parts = sel.split(">").map(p => p.trim());
        let cur = this;
        for (let i = parts.length - 1; i >= 0; i--) {
          if (!cur || !cur._matches(parts[i])) return false;
          cur = cur.parentElement;
        }
        return true;
      }
      if (sel === "h2" || sel === "form" || sel === "a" || sel === "audio") return this.tagName === sel.toUpperCase();
      if (sel === "details.settings-disclosure") return this.tagName === "DETAILS" && this.classList.contains("settings-disclosure");
      if (sel === ".settings-panel-body") return this.classList.contains("settings-panel-body");
      if (sel === ".settings-scope") return this.classList.contains("settings-scope");
      if (sel === ".settings-section-head") return this.classList.contains("settings-section-head");
      if (sel === ".remote-access-heading") return this.classList.contains("remote-access-heading");
      if (sel === ".speech-settings-status") return this.classList.contains("speech-settings-status");
      if (sel === ".speech-refresh") return this.classList.contains("speech-refresh");
      if (sel === ".speech-test") return this.classList.contains("speech-test");
      if (sel === 'button[type="submit"]' || sel === "button[type=submit]") return this.tagName === "BUTTON" && this.type === "submit";
      const m = sel.match(/^\[name="([^"]+)"\]$/);
      if (m) return this.name === m[1];
      return false;
    }
    querySelector(selector) {
      for (const part of selector.split(",")) {
        const directOnly = part.trim().startsWith(":scope >");
        const stack = [...this.children];
        while (stack.length) {
          const cur = stack.shift();
          if (cur._matches(part)) return cur;
          if (!directOnly) stack.unshift(...cur.children);
        }
      }
      return null;
    }
  }

  function mountSpeechScenario({remote, speechSettingsResponse, voicesResponse}) {
    const nodes = new Map(), requests = [];
    const $ = id => {
      if (!nodes.has(id)) {
        const el = new MiniNode("SECTION");
        el.id = id;
        nodes.set(id, el);
      }
      return nodes.get(id);
    };
    const speechSection = $("speech-settings");
    // Build the exact speech.js form DOM when speech.js sets innerHTML.
    Object.defineProperty(speechSection, "innerHTML", {
      set() {
        const h2 = new MiniNode("H2"); h2.id = "speech-heading"; h2.textContent = "Speech";
        const p1 = new MiniNode("P"); p1.textContent = "Read replies aloud with Kokoro running on your Mac.";
        const p2 = new MiniNode("P");
        const link = new MiniNode("A"); link.textContent = "Kokoro-FastAPI"; link.attributes.href = "https://github.com/remsky/Kokoro-FastAPI#readme";
        p2.append("For a fresh setup, install and start ", link, ", then enter its address here.");
        const form = new MiniNode("FORM");
        const baseUrl = new MiniNode("INPUT"); baseUrl.name = "base_url"; baseUrl.type = "url";
        const voice = new MiniNode("SELECT"); voice.name = "voice";
        const speed = new MiniNode("INPUT"); speed.name = "speed"; speed.type = "number";
        form.elements = {base_url: baseUrl, voice, speed};
        const status = new MiniNode("P"); status.className = "speech-settings-status";
        const footer = new MiniNode("FOOTER");
        const submit = new MiniNode("BUTTON"); submit.type = "submit"; submit.className = "primary"; submit.textContent = "Save";
        const refresh = new MiniNode("BUTTON"); refresh.type = "button"; refresh.className = "speech-refresh"; refresh.textContent = "Refresh voices";
        const testBtn = new MiniNode("BUTTON"); testBtn.type = "button"; testBtn.className = "speech-test"; testBtn.textContent = "Test voice";
        footer.append(submit, refresh, testBtn);
        form.append(baseUrl, voice, speed, status, footer);
        speechSection.replaceChildren(h2, p1, p2, form);
      },
    });
    const document = Object.assign(new EventTarget(), {
      getElementById: $,
      createElement: tag => new MiniNode(tag),
      querySelector: () => null,
      querySelectorAll: () => [],
    });
    const env = Object.assign(new EventTarget(), {
      document,
      location: {origin: "https://ribbon.test", href: "/settings"},
      navigator: {clipboard: {}},
      Audio: class { constructor() { this.preload = ""; } pause() {} load() {} removeAttribute() {} },
      URL: {createObjectURL: () => "blob:mock", revokeObjectURL: () => {}},
      fetch: async (url, options = {}) => {
        requests.push({url, method: options.method || "GET", body: options.body ? JSON.parse(options.body) : null});
        if (url === "/api/browser/config") return {ok: true, json: async () => ({remote, token: "tok"})};
        if (url === "/api/browser/launch-metrics") return {ok: true, json: async () => ({available: false, enabled: false})};
        if (url === "/api/browser/speech/settings") return speechSettingsResponse(options);
        if (url === "/api/browser/speech/voices") return voicesResponse ? voicesResponse() : {ok: true, json: async () => ({voices: [{id: "af_heart", name: "Heart"}]})};
        return {ok: true, json: async () => ({ok: true})};
      },
      agentCoordJev: {mountSettings: () => {}},
      RemoteAccessPanel: class { open() {} },
      TurnNotifications: class { render() {} },
      PhoneNotifications: class { async start() {} render() {} },
    });
    env.window = env;
    env.parent = env;
    vm.runInNewContext(speechSource, env);
    vm.runInNewContext(settingsSource, env);
    return {env, $, speechSection, requests};
  }

  // 1. Remote pending -> rejected 503: fields immediately locked and Save hidden throughout loading and failure.
  let rejectSpeech;
  const failing = mountSpeechScenario({
    remote: true,
    speechSettingsResponse: () => new Promise(resolve => {
      rejectSpeech = () => resolve({ok: false, json: async () => ({error: "Speech settings unavailable."})});
    }),
  });
  await settle(); await settle();
  const formF = failing.speechSection.querySelector("form");
  const saveF = formF.querySelector('button[type="submit"]');
  assert.equal(failing.speechSection.dataset.remoteReadonly, "true");
  assert.equal(formF.elements.base_url.disabled, true, "remote address disabled while loading");
  assert.equal(formF.elements.voice.disabled, true, "remote voice disabled while loading");
  assert.equal(formF.elements.speed.disabled, true, "remote speed disabled while loading");
  assert.equal(saveF.hidden, true, "remote Save hidden while loading");
  assert.equal(saveF.disabled, true, "remote Save disabled while loading");
  assert.ok(failing.speechSection.querySelector("details.settings-disclosure"), "setup disclosure present while loading");
  assert.equal(failing.speechSection.querySelector(".speech-settings-status").textContent, "Loading speech settings…");

  // Synthetic submit attempt on remote must never fire a POST write.
  const blockedSubmit = new Event("submit", {cancelable: true});
  formF.dispatchEvent(blockedSubmit);
  assert.equal(blockedSubmit.defaultPrevented, true);
  assert.equal(failing.requests.filter(r => r.url.includes("speech") && r.method === "POST").length, 0);

  // Now fail with 503.
  rejectSpeech();
  await settle(); await settle();
  assert.equal(failing.speechSection.dataset.remoteReadonly, "true");
  assert.equal(formF.elements.base_url.disabled, true, "remote address stays disabled on 503");
  assert.equal(formF.elements.voice.disabled, true, "remote voice stays disabled on 503");
  assert.equal(formF.elements.speed.disabled, true, "remote speed stays disabled on 503");
  assert.equal(saveF.hidden, true, "remote Save stays hidden on 503");
  assert.equal(saveF.disabled, true, "remote Save stays disabled on 503");
  assert.equal(failing.speechSection.querySelector(".speech-settings-status").textContent, "Speech settings unavailable.");
  assert.equal(failing.requests.filter(r => r.url.includes("speech") && r.method === "POST").length, 0);

  // 2. Remote success: values populate, fields stay read-only, Refresh voices & Test voice remain enabled.
  const okRemote = mountSpeechScenario({
    remote: true,
    speechSettingsResponse: async () => ({ok: true, json: async () => ({base_url: "http://127.0.0.1:8880/v1", voice: "af_heart", speed: 1})}),
  });
  await settle(); await settle(); await settle();
  const formR = okRemote.speechSection.querySelector("form");
  const saveR = formR.querySelector('button[type="submit"]');
  assert.equal(okRemote.speechSection.dataset.remoteReadonly, "true");
  assert.equal(formR.elements.base_url.value, "http://127.0.0.1:8880/v1");
  assert.equal(formR.elements.base_url.disabled, true);
  assert.equal(formR.elements.voice.disabled, true);
  assert.equal(formR.elements.speed.disabled, true);
  assert.equal(saveR.hidden, true);
  assert.equal(okRemote.speechSection.querySelector(".speech-refresh").disabled, false);
  assert.equal(okRemote.speechSection.querySelector(".speech-test").disabled, false);
  assert.match(okRemote.speechSection.querySelector(".speech-settings-status").textContent, /Configure Kokoro on your Mac/);

  // 3. Local Mac: editable fields, visible Save, and saving posts to speech/settings cleanly.
  const local = mountSpeechScenario({
    remote: false,
    speechSettingsResponse: async options => ({
      ok: true,
      json: async () => options.method === "POST"
        ? JSON.parse(options.body)
        : {base_url: "http://127.0.0.1:8880/v1", voice: "af_heart", speed: 1},
    }),
  });
  await settle(); await settle(); await settle();
  const formL = local.speechSection.querySelector("form");
  const saveL = formL.querySelector('button[type="submit"]');
  assert.equal(local.speechSection.dataset.remoteReadonly, undefined);
  assert.equal(formL.elements.base_url.disabled, false);
  assert.equal(formL.elements.voice.disabled, false);
  assert.equal(formL.elements.speed.disabled, false);
  assert.equal(saveL.hidden, false);
  assert.equal(saveL.disabled, false);
  assert.equal(local.speechSection.querySelector("details.settings-disclosure"), null);
  formL.elements.speed.value = "1.2";
  await formL.onsubmit({preventDefault() {}});
  const posts = local.requests.filter(r => r.url === "/api/browser/speech/settings" && r.method === "POST");
  assert.equal(posts.length, 1);
  assert.equal(posts[0].body.speed, 1.2);
});
