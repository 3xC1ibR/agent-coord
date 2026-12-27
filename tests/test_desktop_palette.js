"use strict";
const assert = require("node:assert/strict");
const {test} = require("node:test");
const Palette = require("../desktop/macos/command-palette.js");
const settle = () => new Promise(resolve => setImmediate(resolve));

function fixture(loadThreads = async () => [
  {thread_id: "one", title: "Build native app", cwd: "/projects/desktop"},
  {thread_id: "two", title: "Café notes", cwd: "/projects/writing", project_name: "Ideas", repository_name: "journal"},
]) {
  const all = [], runs = [], errors = [];
  const document = {activeElement: null, hasFocus: () => true};
  class Element extends EventTarget {
    constructor(tag) {
      super(); this.tagName = tag; this.children = []; this.attributes = new Map(); this.dataset = {};
      this.value = ""; this.open = false; this._text = ""; all.push(this);
    }
    get isConnected() { return this === document.body || this === document.head || !!this.parent?.isConnected; }
    set textContent(value) { this.replaceChildren(); this._text = String(value); }
    get textContent() { return this._text + this.children.map(child => child.textContent).join(""); }
    setAttribute(name, value) { this.attributes.set(name, String(value)); }
    getAttribute(name) { return this.attributes.get(name) ?? null; }
    removeAttribute(name) { this.attributes.delete(name); }
    append(...nodes) { for (const node of nodes) { node.parent = this; this.children.push(node); } }
    replaceChildren(...nodes) { this._text = ""; for (const child of this.children) child.parent = null; this.children = []; this.append(...nodes); }
    focus() { document.activeElement = this; }
    showModal() { this.open = true; }
    close() { this.open = false; }
    style = {setProperty(name, value) { this[name] = value; }};
    scrollTop = 0;
    getBoundingClientRect() {
      if (this.tagName !== "li") return {left: 20, right: 620, top: 60, bottom: 500};
      const top = 60 + this.parent.children.indexOf(this) * 40 - this.parent.scrollTop;
      return {top, bottom: top + 40};
    }
  }
  document.createElement = tag => new Element(tag);
  document.createElementNS = (_, tag) => new Element(tag);
  document.querySelector = selector => selector === "dialog[open]" ? all.find(node => node.tagName === "dialog" && node.open && node.isConnected) : null;
  document.head = new Element("head"); document.body = new Element("body");
  const draft = new Element("textarea"); draft.value = "Keep this draft"; draft.selectionStart = 4; draft.selectionEnd = 8;
  document.body.append(draft); draft.focus();
  const palette = new Palette({document, loadThreads, onError: error => errors.push(error.message),
    actions: () => [
      {id: "new", label: "New session", shortcut: "⌘N", keywords: "create chat", run: () => runs.push("new")},
      {id: "sidebar", label: "Toggle sidebar", run: () => runs.push("sidebar")},
    ], selectThread: async id => runs.push(id)});
  const search = value => { palette.input.value = value; palette.input.dispatchEvent(new Event("input")); };
  const key = (key, extra = {}) => {
    const event = Object.assign(new Event("keydown", {cancelable: true}), {key, ...extra});
    palette.input.dispatchEvent(event); return event;
  };
  return {palette, document, draft, search, key, runs, errors};
}

test("search finds action keywords, thread titles, workspace paths, and accents", async () => {
  const f = fixture(); f.palette.toggle(); await settle();
  f.search("create chat"); assert.match(f.palette.list.textContent, /New session/);
  f.search("desktop"); assert.match(f.palette.list.textContent, /Build native app/);
  assert(!f.palette.list.textContent.includes("New session"));
  f.search("cafe ideas"); assert.match(f.palette.list.textContent, /Café notes/);
  f.search("journal"); assert.match(f.palette.list.textContent, /Café notes/);
  assert.equal(f.runs.length, 0);
});

test("arrow navigation and Enter select one result while Escape preserves draft and focus", async () => {
  const f = fixture(); f.palette.toggle(); await settle();
  assert.equal(f.document.activeElement, f.palette.input);
  assert.equal(f.palette.input.getAttribute("aria-activedescendant"), "desktop-command-option-0");
  f.key("ArrowDown"); assert.equal(f.palette.input.getAttribute("aria-activedescendant"), "desktop-command-option-1");
  f.key("Enter"); await settle(); assert.deepEqual(f.runs, ["sidebar"]);
  assert.equal(f.palette.dialog.open, false);
  f.draft.focus(); f.palette.toggle(); f.search("native");
  f.key("Escape");
  assert.equal(f.document.activeElement, f.draft);
  assert.equal(f.draft.value, "Keep this draft");
  assert.deepEqual([f.draft.selectionStart, f.draft.selectionEnd], [4, 8]);
  assert.equal(f.palette.input.getAttribute("aria-expanded"), "false");
});

test("Enter navigates to a matching thread and empty results cannot execute a stale selection", async () => {
  const f = fixture(); f.palette.toggle(); await settle();
  f.search("native"); f.key("Enter"); await settle(); assert.deepEqual(f.runs, ["one"]);
  f.palette.toggle(); await settle(); f.search("nothing matches this");
  assert.match(f.palette.status.textContent, /No matching/);
  assert.equal(f.palette.input.getAttribute("aria-activedescendant"), null);
  f.key("Enter"); f.key("ArrowDown"); await settle(); assert.deepEqual(f.runs, ["one"]);
});

test("composition Enter and normal editing keys keep the palette open", async () => {
  const f = fixture(); f.palette.toggle(); await settle();
  assert.equal(f.key("Enter", {isComposing: true}).defaultPrevented, false);
  assert.equal(f.key("ArrowLeft").defaultPrevented, false);
  assert.equal(f.key("Home").defaultPrevented, false);
  await settle(); assert.deepEqual(f.runs, []); assert(f.palette.dialog.open);
});

test("closing aborts a request and stale results cannot replace a reopened palette", async () => {
  const requests = [];
  const f = fixture(signal => new Promise(resolve => requests.push({signal, resolve})));
  f.palette.toggle(); await settle(); f.palette.close();
  assert(requests[0].signal.aborted);
  f.palette.toggle(); await settle();
  requests[1].resolve([{thread_id: "new", title: "New result"}]); await settle();
  requests[0].resolve([{thread_id: "old", title: "Old result"}]); await settle();
  assert(f.palette.list.textContent.includes("New result")); assert(!f.palette.list.textContent.includes("Old result"));
});

test("another dialog blocks the palette, and thread-load failure leaves commands usable", async () => {
  const f = fixture(async () => { throw new Error("offline"); });
  const dialog = f.document.createElement("dialog"); f.document.body.append(dialog); dialog.showModal();
  assert.equal(f.palette.toggle(), false); assert(!f.palette.dialog.open);
  dialog.close(); f.palette.toggle(); await settle();
  assert.match(f.palette.status.textContent, /Threads could not load/);
  f.search("new session"); f.key("Enter"); await settle(); assert.deepEqual(f.runs, ["new"]);
});

test("duplicate thread IDs are removed and untrusted titles remain literal text", async () => {
  const f = fixture(async () => [{thread_id: "a", title: "<img src=x onerror=alert(1)>"},
    {thread_id: "a", title: "duplicate"}, {title: "missing ID"}]);
  f.palette.toggle(); await settle(); f.search("img");
  assert.equal(f.palette.list.children.length, 1);
  assert.match(f.palette.list.textContent, /<img src=x onerror=alert\(1\)>/);
  assert.equal(f.palette.list.children[0].children[1].children[0].tagName, "span");
});

test("message search carries the original query and remains available without title matches", async () => {
  const f = fixture(), queries = [];
  f.palette.searchConversations = query => queries.push(query);
  f.palette.toggle(); await settle();
  f.search("  Café & <radio> alarm  ");
  assert.equal(f.palette.results.length, 1);
  assert.match(f.palette.list.textContent, /Café & <radio> alarm/);
  f.key("Enter"); await settle();
  assert.deepEqual(queries, ["Café & <radio> alarm"]);
  assert.equal(f.palette.dialog.open, false);
  assert.deepEqual(f.runs, []);
});

test("message search preserves quick thread selection and follows title matches", async () => {
  const f = fixture(), queries = [];
  f.palette.searchConversations = query => queries.push(query);
  f.palette.toggle(); await settle();
  assert.equal(f.palette.results.some(r => r.id === "search-conversations"), false);
  f.search("native"); f.key("Enter"); await settle();
  assert.deepEqual(f.runs, ["one"]);
  f.palette.toggle(); await settle();
  f.search("native"); f.key("ArrowDown"); f.key("Enter"); await settle();
  assert.deepEqual(queries, ["native"]);
});

test("hidden Enter reveals, then only a fresh focused press executes", async () => {
  const f = fixture();
  f.palette.toggle(); await settle();
  f.palette.list.scrollTop = 80;
  f.key("Enter");
  assert.equal(f.palette.list.scrollTop, 0);
  f.key("Enter", {repeat: true});
  f.key("Enter", {keyCode: 229});
  f.document.hasFocus = () => false;
  f.key("Enter");
  f.document.hasFocus = () => true;
  f.draft.focus(); f.key("Enter");
  await settle(); assert.deepEqual(f.runs, []);
  f.palette.input.focus(); f.key("Enter"); await settle();
  assert.deepEqual(f.runs, ["new"]);
});

test("pinned search obscuring a row requires confirmation and stale clicks are ignored", async () => {
  const f = fixture();
  f.palette.searchConversations = query => f.runs.push(query);
  f.palette.toggle(); await settle();
  const stale = f.palette.list.children[0];
  f.search("sidebar");
  stale.dispatchEvent(new Event("click"));
  const [action, search] = f.palette.list.children;
  action.getBoundingClientRect = () => ({top: 440, bottom: 480});
  search.getBoundingClientRect = () => ({top: 450, bottom: 500});
  f.key("Enter"); await settle();
  assert.deepEqual(f.runs, []);
  assert.equal(f.palette.list.scrollTop, 30);
  action.dispatchEvent(new Event("click")); await settle();
  assert.deepEqual(f.runs, ["sidebar"]);
});

test("duplicate titles lead with distinct directory suffixes without changing bindings", async () => {
  const common = "/work".repeat(80);
  const f = fixture(async () => ["east", "west"].map(branch => ({
    title: "Notes", thread_id: branch, cwd: common + "/" + branch + "/src",
  })));
  f.palette.toggle(); await settle(); f.search("notes");
  assert.match(f.palette.list.children[0].textContent, /^east\/srcNotes/);
  assert.match(f.palette.list.children[1].textContent, /^west\/srcNotes/);
  f.key("ArrowDown"); f.key("Enter"); await settle();
  assert.deepEqual(f.runs, ["west"]);
});

test("Retry is explicit, single-flight and preserves pending edits and selection across failures", async () => {
  const requests = [];
  const f = fixture(signal => new Promise((resolve, reject) => requests.push({signal, resolve, reject})));
  const {palette, document} = f;
  const retry = () => palette.retry.dispatchEvent(new Event("click"));
  palette.toggle(); retry(); await settle();
  assert.equal(requests.length, 1);
  requests[0].reject(new Error("offline")); await settle();
  f.search("new");
  assert.equal(palette.status.textContent, "Threads could not load. Commands still work.");
  assert(!palette.retry.hidden && !palette.retry.disabled);
  palette.retry.focus(); retry(); retry(); await settle();
  assert.equal(requests.length, 2);
  assert.equal(document.activeElement, palette.input);
  assert.equal(palette.input.value, "new");
  assert.equal(palette.status.textContent, "Loading threads…");
  assert(palette.retry.hidden && palette.retry.disabled);
  f.key("Enter", {repeat: true});
  f.search(""); f.key("ArrowDown");
  requests[1].reject(new Error("still offline")); await settle();
  assert(!palette.retry.hidden);
  assert.equal(palette.results[palette.active].id, "sidebar");
  retry(); await settle();
  assert.equal(requests.length, 3);
  f.search("session");
  const close = palette.dialog.children[0].children[2];
  close.focus();
  requests[2].resolve([{thread_id: "a", title: "Session planning"}]); await settle();
  assert.equal(document.activeElement, close);
  assert.equal(palette.results[palette.active].id, "new");
  assert.equal(palette.input.value, "session");
  assert.equal(palette.results.length, 2);
  retry(); await settle();
  assert.equal(requests.length, 3);
  assert.deepEqual(f.runs, []);
});

test("Escape cancels a retry and its late success cannot populate a new palette", async () => {
  const requests = [];
  const f = fixture(signal => new Promise((resolve, reject) => requests.push({signal, resolve, reject})));
  f.palette.toggle(); await settle();
  requests[0].reject(new Error("offline")); await settle();
  f.search("unsaved");
  f.palette.retry.dispatchEvent(new Event("click")); await settle();
  f.key("Escape");
  assert(requests[1].signal.aborted);
  assert.equal(f.document.activeElement, f.draft);
  f.palette.toggle(); await settle();
  assert.equal(f.palette.input.value, "");
  assert.equal(requests.length, 3);
  requests[2].resolve([{thread_id: "current", title: "Current"}]); await settle();
  requests[1].resolve([{thread_id: "stale", title: "Stale"}]); await settle();
  assert.deepEqual(f.palette.results.map(entry => entry.id), ["new", "sidebar", "thread:current"]);
});

test("only failure adds local Tab navigation between query, Retry and Close", async () => {
  const f = fixture(async () => { throw new Error("offline"); });
  const {palette, document} = f;
  palette.toggle();
  assert(!f.key("Tab").defaultPrevented);
  await settle();
  const close = palette.dialog.children[0].children[2];
  const tab = (target, shiftKey = false) => {
    const key = Object.assign(new Event("keydown", {cancelable: true}), {key: "Tab", shiftKey});
    document.activeElement.dispatchEvent(key);
    assert(key.defaultPrevented);
    assert.equal(document.activeElement, target);
  };
  for (const modifier of ["altKey", "ctrlKey", "metaKey", "isComposing"]) {
    assert(!f.key("Tab", {[modifier]: true}).defaultPrevented);
  }
  assert(!f.key("Tab", {keyCode: 229}).defaultPrevented);
  f.search("session");
  assert.equal(palette.status.textContent, "Threads could not load. Commands still work.");
  assert.equal(palette.status.children[0].textContent, "Threads could not load.");
  tab(palette.retry); tab(close); tab(palette.input);
  tab(close, true); tab(palette.retry, true); tab(palette.input, true);
  assert.equal(palette.input.value, "session");
  assert.deepEqual(f.runs, []);
});

test("button focus suppresses query guidance without removing its layout space", async () => {
  const {palette, document, key} = fixture(async () => { throw new Error("offline"); });
  palette.toggle(); await settle();
  const styles = document.head.children.find(node => node.id === "desktop-command-style").textContent;
  assert.match(styles, /#desktop-command-dialog:has\(button:focus\) \.palette-help\s*\{\s*visibility: hidden;/);
  const help = palette.help;
  const close = palette.dialog.children[0].children.find(node => node.className === "palette-close");
  for (const target of [palette.retry, close, palette.input]) {
    document.activeElement.dispatchEvent(Object.assign(new Event("keydown"), {key: "Tab"}));
    assert.equal(document.activeElement, target);
    assert.equal(help.hidden, false);
    assert(help.isConnected);
  }
  key("ArrowDown");
  assert.match(help.textContent, /Navigate.*Run command/);
});

test("navigation follows selectable count across filtering and delayed thread arrival", async () => {
  let resolve;
  const f = fixture(() => new Promise(done => { resolve = done; }));
  const {palette} = f;
  palette.toggle(); await settle();
  f.search("sidebar");
  assert(palette.navigate.hidden && palette.arrows.hidden);
  assert(!palette.help.hidden);
  assert.equal(palette.operation.textContent, "Run command");
  palette.searchConversations = () => {};
  f.search("notes");
  assert(palette.navigate.hidden && palette.arrows.hidden);
  assert.equal(palette.operation.textContent, "Search messages");
  resolve([{thread_id: "one", title: "Notes"}]); await settle();
  assert(!palette.navigate.hidden && !palette.arrows.hidden);
  assert.equal(palette.results[palette.active].kind, "Search");
  f.key("ArrowUp");
  assert.equal(palette.operation.textContent, "Open thread");
  f.search("missing");
  assert(palette.navigate.hidden && palette.arrows.hidden);
});

test("duplicate qualifiers share bounded width and retain full destination identity", async () => {
  const names = ["East", "West".repeat(40)];
  const f = fixture(async () => names.map(name => ({thread_id: name, cwd: "/projects/" + name, title: "Notes"})));
  f.palette.toggle(); await settle(); f.search("notes");
  assert.equal(f.palette.list.style["--qualifier-width"], "20ch");
  const row = f.palette.list.children[1];
  assert(row.title.includes("/projects/" + names[1]));
  assert(row.getAttribute("aria-label").includes(names[1]));
  row.dispatchEvent(new Event("click")); await settle();
  assert.deepEqual(f.runs, [names[1]]);
});

test("the narrowing prompt appears only when the ranked list exceeds the limit", async () => {
  const f = fixture(async () => Array.from({length: 60}, (_, index) => ({
    thread_id: String(index), title: "Record " + index,
  })));
  f.palette.toggle(); await settle();
  assert.equal(f.palette.results.length, 60);
  assert.match(f.palette.status.textContent, /60 matches · Type to narrow/);
  f.search("record");
  assert.equal(f.palette.results.length, 60);
  assert.equal(f.palette.status.textContent, "60 matches");
});
