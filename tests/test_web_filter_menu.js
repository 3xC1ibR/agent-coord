"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const createFilterMenu = require("../plugins/agent-coord/scripts/agent_coord/web/filter-menu.js");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");

function setup() {
  const controls = Object.fromEntries(["filter-menu", "filter-toggle", "clear-filters", "view", "phase-filter", "repository", "project",
    "project-dialog", "groups-menu", "groups-menu-toggle", "welcome", "filter-panel", "group-by-domain"]
    .map(id => [id, {value: "", open: false, listeners: {}, focusCount: 0,
      addEventListener(type, handler) { this.listeners[type] = handler; },
      dispatchEvent(event) { this.listeners[event.type]?.(event); },
      focus() { this.focusCount++; },
      contains(target) { return target.insideMenu === true; }}]));
  const document = {listeners: {}, getElementById: id => controls[id],
    addEventListener(type, handler) { this.listeners[type] = handler; }};
  const panel = controls["filter-panel"];
  panel.children = [];
  controls["filter-menu"].closest = () => null;
  controls["filter-menu"].querySelector = () => panel;
  document.defaultView = {
    innerWidth: 1280, innerHeight: 800,
    getComputedStyle: () => ({paddingTop: "8px"}),
    addEventListener() {}, removeEventListener() {},
    ResizeObserver: class {
      constructor(callback) { document.resize = callback; }
      observe() {}
      disconnect() {}
    }
  };
  controls["groups-menu-toggle"].textContent = "Groups";
  createFilterMenu(document);
  return {controls, document};
}

test("clearing filters reloads closed threads and restores the default selections", () => {
  const {controls} = setup();
  controls.view.value = "archived";
  controls["phase-filter"].value = "implementation";
  controls.repository.value = "repo-1";
  controls.project.value = "project-1";
  controls["filter-menu"].open = true;
  let changes = 0;
  controls.view.addEventListener("change", () => changes++);
  controls["clear-filters"].dispatchEvent(new Event("click"));
  assert.equal(controls.view.value, "active");
  assert.equal(controls["phase-filter"].value, "");
  assert.equal(controls.repository.value, "");
  assert.equal(controls.project.value, "");
  assert.equal(changes, 1);
  assert.equal(controls["filter-menu"].open, false);
  assert.equal(controls["filter-toggle"].focusCount, 1);
});

test("clearing open-thread filters updates the current list", () => {
  const {controls} = setup();
  controls.view.value = "active";
  controls.repository.value = "repo-1";
  let changes = 0;
  controls["phase-filter"].addEventListener("change", () => changes++);
  controls["clear-filters"].dispatchEvent(new Event("click"));
  assert.equal(changes, 1);
});

test("outside pointer and Escape close the filter menu", () => {
  const {controls, document} = setup();
  const menu = controls["filter-menu"];
  menu.open = true;
  document.listeners.pointerdown({target: {insideMenu: true}});
  assert.equal(menu.open, true);
  document.listeners.pointerdown({target: {insideMenu: false}});
  assert.equal(menu.open, false);
  menu.open = true;
  let prevented = false;
  document.listeners.keydown({key: "Escape", preventDefault() { prevented = true; }});
  assert.equal(menu.open, false);
  assert.equal(controls["filter-toggle"].focusCount, 1);
  assert.equal(prevented, true);
});

test("New group owns Escape and pointer input until its native dialog closes", () => {
  const {controls, document} = setup();
  const menu = controls["filter-menu"], dialog = controls["project-dialog"];
  const escape = {key: "Escape", preventDefault() { this.defaultPrevented = true; }};
  menu.open = dialog.open = true;
  document.listeners.pointerdown({target: dialog});
  assert.equal(menu.open, true);
  document.listeners.keydown(escape);
  assert.equal(menu.open, true);
  assert.equal(controls["filter-toggle"].focusCount, 0);
  assert.ok(!escape.defaultPrevented);
  dialog.open = false;
  document.listeners.keydown(escape);
  assert.equal(menu.open, false);
  assert.equal(controls["filter-toggle"].focusCount, 1);
  assert.equal(escape.defaultPrevented, true);
});

test("Browse groups names only the disclosure embedded in Filters, including after rotation", () => {
  const {controls} = setup();
  const menu = controls["filter-menu"], panel = controls["filter-panel"];
  const groups = controls["groups-menu"], summary = controls["groups-menu-toggle"];
  const actions = [];
  Object.assign(panel, {
    dataset: {}, offsetWidth: 304, style: {setProperty() {}}, classList: {toggle() {}},
    querySelector(selector) {
      if (selector === ".filter-group-actions") return {prepend(group) { actions.push(group); }};
      if (selector === ".filter-arrangement") return {append() {}};
    }
  });
  menu.getBoundingClientRect = () => ({top: 518, bottom: 562, right: 264});
  menu.open = groups.insideMenu = true;
  menu.dispatchEvent(new Event("toggle"));
  assert.deepEqual(actions, [groups]);
  assert.equal(summary.textContent, "Browse groups");
  // The toolbar can reclaim Groups before the native close event arrives.
  groups.insideMenu = menu.open = false;
  menu.dispatchEvent(new Event("toggle"));
  assert.equal(summary.textContent, "Groups");
  menu.open = true;
  menu.dispatchEvent(new Event("toggle"));
  assert.equal(summary.textContent, "Groups");
  assert.equal(actions.length, 1);
});

test("Escape leaves a nested Groups disclosure to its own dismissal handler", () => {
  const {controls, document} = setup();
  const menu = controls["filter-menu"], groups = controls["groups-menu"];
  menu.open = groups.open = groups.insideMenu = true;
  document.listeners.keydown({key: "Escape"});
  assert.equal(menu.open, true);
  groups.open = false;
  document.listeners.keydown({key: "Escape", defaultPrevented: true});
  assert.equal(menu.open, true);
  assert.equal(controls["filter-toggle"].focusCount, 0);
});

test("a short window reveals keyboard focus within the panel and leaves wheel scrolling alone", () => {
  const {controls, document} = setup();
  const menu = controls["filter-menu"], panel = controls["filter-panel"];
  const properties = {};
  menu.open = true;
  menu.getBoundingClientRect = () => ({top: 92, bottom: 124, right: 1143});
  Object.assign(panel, {
    scrollTop: 0, clientTop: 1, offsetWidth: 360, matches: () => false,
    style: {setProperty(key, value) { properties[key] = value; }},
    classList: {toggle(key, value) { properties[key] = value; }},
    getBoundingClientRect: () => ({top: 132, bottom: document.defaultView.innerHeight - 8})
  });
  document.activeElement = {insideMenu: true, matches: selector => selector === ":focus-visible",
    getBoundingClientRect: () => ({top: 479 - panel.scrollTop, bottom: 515 - panel.scrollTop})};
  document.resize();
  assert.equal(panel.scrollTop, 0);
  document.defaultView.innerHeight = 340;
  document.resize();
  assert.equal(panel.scrollTop, 184);
  assert.equal(properties["--filter-height"], "216px");
  panel.scrollTop = 0;
  panel.dispatchEvent(new Event("scroll"));
  assert.equal(panel.scrollTop, 0);
  // Scrolling the last field below the panel should survive a resize too.
  document.defaultView.innerHeight += 6;
  document.resize();
  assert.equal(panel.scrollTop, 0);
  panel.dispatchEvent(new Event("focusin"));
  assert.equal(panel.scrollTop, 178);
  panel.scrollTop = 0;
  document.activeElement.matches = () => false;
  document.resize();
  assert.equal(panel.scrollTop, 0);
});

test("partial and full clipping of the first control survive incremental resizes", () => {
  const {controls, document} = setup();
  const menu = controls["filter-menu"], panel = controls["filter-panel"];
  menu.open = true;
  menu.getBoundingClientRect = () => ({top: 92, bottom: 124, right: 1143});
  Object.assign(panel, {
    scrollTop: 0, clientTop: 1, offsetWidth: 360, matches: () => false,
    style: {setProperty() {}}, classList: {toggle() {}},
    getBoundingClientRect: () => ({top: 132, bottom: document.defaultView.innerHeight - 8})
  });
  document.activeElement = {insideMenu: true, matches: selector => selector === ":focus-visible",
    getBoundingClientRect: () => ({top: 141 - panel.scrollTop, bottom: 177 - panel.scrollTop})};
  document.defaultView.innerHeight = 395;
  panel.dispatchEvent(new Event("focusin"));
  for (const offset of [23, 84]) {
    panel.scrollTop = offset;
    for (const height of [389, 388, 395]) {
      document.defaultView.innerHeight = height;
      document.resize();
      assert.equal(panel.scrollTop, offset);
    }
  }
  panel.matches = selector => selector === ":active";
  panel.dispatchEvent(new Event("focusin"));
  assert.equal(panel.scrollTop, 84);
  panel.matches = () => false;
  panel.dispatchEvent(new Event("focusin"));
  assert.equal(panel.scrollTop, 8);
});

test("the lower toolbar opens upward inside the narrow overview", () => {
  const {controls, document} = setup();
  const menu = controls["filter-menu"], panel = controls["filter-panel"];
  menu.open = menu.insideMenu = true;
  menu.getBoundingClientRect = () => ({top: 518, bottom: 562, right: 264});
  controls.welcome.getBoundingClientRect = () => ({top: 100, bottom: 568, left: 0, right: 320});
  const properties = {};
  panel.offsetWidth = 304;
  panel.style = {setProperty(key, value) { properties[key] = value; }};
  panel.classList = {toggle(key, value) { properties[key] = value; }};
  document.activeElement = controls["filter-toggle"];
  document.resize();
  assert.equal(properties.above, true);
  assert.equal(properties["--filter-height"], "418px");
  assert.equal(properties["--filter-right"], "-48px");
});

function closedToggle() {
  const {controls} = setup();
  for (const id of ["show-now", "show-later", "show-closed"])
    controls[id] = {attributes: {}, setAttribute(key, value) { this.attributes[key] = value; }};
  const calls = [];
  const context = {$: id => controls[id], action: fn => fn(),
    savedViews: {persist: async () => calls.push(["persist", controls.view.value])},
    refreshList: async () => calls.push(["refresh", controls.view.value])};
  vm.createContext(context);
  vm.runInContext(source.slice(source.indexOf("function renderClosedToggle("), source.indexOf("function renderList(")), context);
  vm.runInContext(source.slice(source.indexOf('$("view").onchange ='), source.indexOf('$("repository").onchange =')), context);
  return {controls, calls, context};
}

test("visible Closed toggle reloads history and returns to open threads while retaining other filters", async () => {
  const {controls, calls} = closedToggle();
  controls.view.value = "attention";
  controls.repository.value = "repo-1";
  controls.project.value = "project-1";
  controls["phase-filter"].value = "finished";
  await controls["show-closed"].onclick();
  assert.equal(controls.view.value, "archived");
  assert.equal(controls["show-closed"].attributes["aria-pressed"], "true");
  assert.equal(controls["show-closed"].title, "Return to open threads");
  assert.deepEqual(calls, [["persist", "archived"], ["refresh", "archived"]]);
  await controls["show-closed"].onclick();
  assert.equal(controls.view.value, "active");
  assert.equal(controls["show-closed"].attributes["aria-pressed"], "false");
  assert.equal(controls.repository.value, "repo-1");
  assert.equal(controls.project.value, "project-1");
  assert.equal(controls["phase-filter"].value, "finished");
  assert.deepEqual(calls.slice(2), [["persist", "active"], ["refresh", "active"]]);
});

test("Closed toggle reflects history selected through filters or a saved view", () => {
  const {controls, context} = closedToggle();
  controls.view.value = "archived";
  context.renderClosedToggle();
  assert.equal(controls["show-closed"].attributes["aria-pressed"], "true");
  controls.view.value = "completed";
  context.renderClosedToggle();
  assert.equal(controls["show-closed"].attributes["aria-pressed"], "false");
  assert.equal(controls["show-closed"].title, "Show closed threads");
});

test("Now and Later controls retain view scope and reload the selected placement", async () => {
  const {controls, calls} = closedToggle();
  controls.project.value = "project-1";
  await controls["show-later"].onclick();
  assert.equal(controls.view.value, "later");
  assert.equal(controls["show-later"].attributes["aria-pressed"], "true");
  assert.equal(controls["show-now"].attributes["aria-pressed"], "false");
  await controls["show-now"].onclick();
  assert.equal(controls.view.value, "active");
  assert.equal(controls["show-now"].attributes["aria-pressed"], "true");
  assert.equal(controls.project.value, "project-1");
  assert.deepEqual(calls, [["persist", "later"], ["refresh", "later"], ["persist", "active"], ["refresh", "active"]]);
});

test("Group by domain keeps its native button and indicates pressed state by position and text", () => {
  const web = "../plugins/agent-coord/scripts/agent_coord/web/";
  const html = fs.readFileSync(require.resolve(web + "index.html"), "utf8");
  const css = fs.readFileSync(require.resolve(web + "filter-menu.css"), "utf8");
  assert.match(html, /<button id="group-by-domain" type="button"[^>]*aria-pressed="false">Group by domain<\/button>/);
  const control = "#filter-menu #group-by-domain";
  function rule(selector) {
    const start = css.indexOf(selector + " {");
    assert.notEqual(start, -1, selector);
    return css.slice(start, css.indexOf("}", start));
  }
  const pressed = control + '[aria-pressed="true"]';
  assert.match(rule(control + "::before"), /background:[^;]*\bleft\b/);
  assert.match(rule(pressed + "::before"), /background-position:\s*right\b/);
  assert.match(rule(control + "::after"), /content: "Off"/);
  assert.match(rule(pressed + "::after"), /content: "On"/);
  assert.match(css, /@media \(forced-colors: active\)\s*\{\s*#filter-menu #group-by-domain::before\s*\{[^}]*ButtonText[^}]*ButtonFace/);
});

test("Clear filters emphasizes counted restrictions and every placement it returns to Now", () => {
  const css = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/filter-menu.css"), "utf8");
  assert.match(css, /#filter-menu #clear-filters\s*\{[^}]*font-weight: 400/);
  const reset = css.match(/#filter-menu:has\(([^{}]+)\) #clear-filters\s*\{([^}]+)/);
  assert.ok(reset);
  assert.deepEqual(reset[1].split(/,\s*/), ['#filter-count:not([hidden])', '#view option:checked:not([value="active"])']);
  assert.match(reset[2], /font-weight: 600/);
  assert.match(reset[2], /forced-colors: active[^}]*underline/);

  // Later and Closed have no count of their own, but Clear still changes placement.
  for (const placement of ["active", "later", "archived", "attention", "completed"]) {
    const {controls} = setup();
    controls.view.value = placement;
    const changes = [];
    for (const id of ["view", "phase-filter"]) controls[id].addEventListener("change", () => changes.push(id));
    controls["clear-filters"].dispatchEvent(new Event("click"));
    assert.equal(controls.view.value, "active");
    assert.deepEqual(changes, [placement === "active" ? "phase-filter" : "view"]);
    assert.equal(controls["filter-toggle"].focusCount, 1);
  }
});

test("expanded mobile List search stops before the Filters track during editing and after blur", () => {
  const web = "../plugins/agent-coord/scripts/agent_coord/web/";
  const css = fs.readFileSync(require.resolve(web + "filter-menu.css"), "utf8");
  const toolbar = fs.readFileSync(require.resolve(web + "working-set.css"), "utf8");
  const track = toolbar.match(/\.welcome \.filter-menu \{[^}]*grid-column: (\d+);/);
  assert.ok(track);
  const mobile = css.match(/@media \(max-width: 720px\) \{([\s\S]*?)\n\}/);
  assert.ok(mobile);
  const search = mobile[1].match(/#welcome:not\(\[hidden\]\):has\(> #thread-list-overview:not\(\[hidden\]\)\) > \.workspace-tools > \.search-field.*:is\(:focus-within, :has\(input:not\(:placeholder-shown\)\)\) \{\s*grid-column-end: (\d+);/);
  assert.ok(search);
  assert.equal(search[1], track[1]);
});

test("compact List Filters keeps its open fill independent of the inset keyboard outline", () => {
  const css = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/filter-menu.css"), "utf8");
  const mobile = css.match(/@media \(max-width: 720px\) \{([\s\S]*?)\n\}/)[1];
  const scope = "#welcome:has(> #thread-list-overview:not([hidden])) .workspace-tools {";
  assert.ok(mobile.includes(scope));
  const trigger = mobile.split(scope)[1];
  assert.match(trigger, /#filter-menu > #filter-toggle:focus-visible \{\s*outline-offset: calc\(-1 \* var\(--ring-offset\)\)/);
  assert.match(trigger, /#filter-menu\[open\] > #filter-toggle \{\s*background: var\(--ink\);\s*color: var\(--paper\);/);
  assert.match(trigger, /#filter-count \{ color: inherit; \}/);
  assert.match(trigger, /&:focus-visible \{\s*outline-color: currentColor;\s*outline-offset: calc\(-1 \* var\(--space-1\)\)/);
  assert.match(trigger, /#filter-toggle::before \{[^}]*background: CanvasText/);
  assert.match(trigger, /forced-colors: active[^}]*background: CanvasText;\s*color: Canvas;/);
});

test("bottom toolbar uses the top layer above its full height and tracks remaining scroll", () => {
  const {controls, document} = setup();
  const menu = controls["filter-menu"], panel = controls["filter-panel"];
  const toolbar = {getBoundingClientRect: () => ({top: 319})};
  const properties = {}, observed = [], placeholder = {value: ""};
  let shown = false;
  Object.assign(document.defaultView, {
    innerWidth: 667, innerHeight: 375,
    getComputedStyle: el => el === toolbar ? {position: "sticky"} : {paddingTop: "8px"}
  });
  menu.open = menu.insideMenu = true;
  menu.closest = () => toolbar;
  menu.getBoundingClientRect = () => ({top: 325, bottom: 369, right: 590});
  controls.welcome.getBoundingClientRect = () => ({top: 100, bottom: 375, left: 0, right: 667});
  document.activeElement = controls["filter-toggle"];
  Object.assign(panel, {
    offsetWidth: 420, clientHeight: 301, scrollHeight: 510, dataset: {},
    querySelector(selector) {
      if (selector === ".filter-arrangement") return {append() {}};
      if (selector === '#saved-filter option[value=""]') return placeholder;
    },
    matches: selector => selector === ":popover-open" && shown,
    showPopover() { assert.equal(this.popover, "manual"); shown = true; },
    removeAttribute(name) { assert.equal(name, "popover"); shown = false; },
    style: {setProperty(key, value) { properties[key] = value; }},
    classList: {toggle(key, value) { properties[key] = value; }}
  });
  menu.dispatchEvent(new Event("toggle"));
  document.resize();
  assert.ok(shown);
  assert.equal(placeholder.label, "Choose…");
  assert.equal(properties["--filter-height"], "319px");
  assert.equal(properties["--filter-bottom"], "56px");
  assert.equal(properties["--filter-right"], "77px");
  for (const offset of [0, 100, 209, 20]) {
    panel.scrollTop = offset;
    panel.dispatchEvent(new Event("scroll"));
    observed.push(properties["has-more"]);
  }
  assert.deepEqual(observed, [true, true, false, true]);
  panel.scrollTop = 0;
  panel.scrollHeight = panel.clientHeight;
  document.resize();
  assert.equal(properties["has-more"], false);
  menu.open = false;
  menu.dispatchEvent(new Event("toggle"));
  assert.equal(shown, false);
});

test("Saved filters keeps a visible native label beside the selector", () => {
  const html = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/index.html"), "utf8");
  assert.match(html, /<label for="saved-filter">Saved filters<select id="saved-filter">/);
});

test("bundled overflow cue remains visible in forced colors without intercepting input", () => {
  const css = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/dist/app.css"), "utf8");
  const cue = "#filter-menu #filter-panel.has-more::after";
  const rules = css.split(cue);
  assert.match(rules[1], /^\s*\{[^}]*position: sticky;[^}]*pointer-events: none;/);
  // Nested media rules on pseudo-elements can lose their selector during bundling.
  assert.match(rules[1], /@media \(forced-colors: active\)\s*\{\s*$/);
  assert.match(rules[2], /^\s*\{[^}]*forced-color-adjust: none;[^}]*background: CanvasText;/);
});
