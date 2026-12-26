"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {MobileChat} = require("../plugins/agent-coord/scripts/agent_coord/web/mobile-chat.js");

class Element {
  constructor(name) {
    this.name = name; this.children = []; this.events = {}; this.dataset = {}; this.attributes = {};
    this.hidden = false; this.open = false;
    const classes = new Set();
    this.classList = {add: value => classes.add(value), contains: value => classes.has(value),
      toggle: (value, enabled) => enabled ? classes.add(value) : classes.delete(value)};
    const properties = new Map();
    this.style = {setProperty: (key, value) => properties.set(key, value),
      removeProperty: key => properties.delete(key), getPropertyValue: key => properties.get(key)};
  }
  append(element) {
    element.parentElement?.children.splice(element.parentElement.children.indexOf(element), 1);
    this.children.push(element); element.parentElement = this;
  }
  before(marker) {
    const parent = this.parentElement;
    marker.parentElement?.children.splice(marker.parentElement.children.indexOf(marker), 1);
    parent.children.splice(parent.children.indexOf(this), 0, marker); marker.parentElement = parent;
  }
  after(element) {
    element.parentElement?.children.splice(element.parentElement.children.indexOf(element), 1);
    this.parentElement.children.splice(this.parentElement.children.indexOf(this) + 1, 0, element);
    element.parentElement = this.parentElement;
  }
  contains(element) { return this === element || this.children.some(child => child.contains(element)); }
  closest(selector) { return selector === "button" && this.name.startsWith("button") ? this : null; }
  addEventListener(type, callback, options = {}) {
    (this.events[type] ||= []).push({callback, capture: options.capture});
  }
  fire(type, event = {}) { for (const {callback} of this.events[type] || []) callback({target:this, ...event}); }
  setAttribute(name, value) { this.attributes[name] = value; }
  getAttribute(name) { return this.attributes[name] ?? null; }
  showModal() { this.open = true; }
  close() { this.open = false; this.fire("close"); }
  focus() { this.focused = true; }
}

function setup(mobile = true, pane = false) {
  const ids = ["close-when-done", "status", "mobile-sheet-name", "mobile-sheet-state",
    "later-split", "rename-thread", "mobile-sheet-scroll", "snooze-thread-button", "park", "mobile-thread-sheet", "mobile-chat-actions", "context-panel", "mobile-chat-back", "mobile-show-context",
    "mobile-sheet-back", "mobile-sheet-actions", "mobile-sheet-context", "mobile-sheet-info", "mobile-sheet-title",
    "thread-context", "conversation", "mobile-chat-status", "composer-more", "composer-options", "send-work-mobile-chat", "thread-origin", "mobile-sheet-composer", "message", "jump-to-latest", "error", "timeline", "composer"];
  const elements = Object.fromEntries(ids.map(id => [id,new Element(id)]));
  const body = new Element("body"), header = new Element("header"), actions = new Element("actions"), info = new Element("info");
  actions.append(elements["rename-thread"]);
  actions.append(elements["later-split"]);
  elements["mobile-sheet-scroll"].querySelectorAll = () => [];
  body.append(header); header.append(actions); body.append(elements["context-panel"]); body.append(info);
  header.append(elements["mobile-chat-actions"]); body.append(elements.composer); elements.composer.append(elements["jump-to-latest"]);
  body.append(elements.error); body.append(elements.conversation); elements.conversation.append(elements.timeline);
  elements["context-panel"].append(elements["thread-context"]);
  elements["mobile-thread-sheet"].append(elements["mobile-sheet-scroll"]);
  elements["mobile-thread-sheet"].append(elements["mobile-sheet-context"]);
  for (const id of ["mobile-sheet-actions","mobile-show-context","mobile-sheet-info"]) elements["mobile-sheet-scroll"].append(elements[id]);
  for (const id of ["composer-options", "send-work-mobile-chat", "thread-origin"]) body.append(elements[id]);
  const doc = {body, getElementById: id => elements[id], createComment: () => new Element("marker"),
    querySelector: selector => selector === ".session-actions" ? actions : info};
  const media = {matches:mobile, addEventListener: (_, callback) => { media.change = callback; }};
  const viewport = {height:800, offsetTop:0, scale:1, events:{}, addEventListener: (type, callback) => { viewport.events[type]=callback; }};
  let back = 0, layouts = 0, desktopContext = 0, frame;
  const view = {matchMedia: query => {media.query = query; return media;}, visualViewport:viewport,
    frameElement: pane ? {classList: {contains: name => name === "conversation-pane-frame"}} : null,
    parent: {document: {body: {classList: {contains: name => name === "dispatcher-workspace"}}}},
    requestAnimationFrame: callback => {frame=callback; return 1;}, cancelAnimationFrame: () => {frame=null;}};
  const chat = new MobileChat({document:doc, view, onBack: () => {back++;}, onLayout: () => {layouts++;}, onContextLayout: () => {desktopContext++;}});
  return {chat, elements, body, header, actions, info, media, viewport,
    counts: () => ({back,layouts,desktopContext}), flush: () => {const callback=frame; frame=null; callback?.();}};
}

test("a dispatcher pane keeps mobile back navigation through the 800px breakpoint", () => {
  const s = setup(true, true);
  assert.match(s.media.query, /max-width: 800px/);
  assert.equal(s.elements["mobile-chat-back"].attributes["aria-label"], "Back to dispatcher");
  s.elements["mobile-chat-back"].onclick();
  assert.equal(s.counts().back, 1);
  assert.match(setup().media.query, /max-width: 720px/, "Standalone conversation behavior is unchanged");
});

test("mobile sheets reuse original controls and restore their desktop positions and handlers", () => {
  const s=setup(), original=s.actions;
  original.onclick=() => "original handler";
  assert.equal(s.actions.parentElement,s.elements["mobile-sheet-actions"]);
  assert.equal(s.info.parentElement,s.elements["mobile-sheet-info"]);
  assert.equal(s.elements["context-panel"].hidden,true);
  s.chat.open("actions");
  s.media.matches=false; s.media.change();
  assert.equal(s.elements["mobile-thread-sheet"].open,false);
  assert.equal(s.actions.parentElement,s.header);
  assert.equal(s.elements["context-panel"].parentElement,s.body);
  assert.equal(s.info.parentElement,s.body);
  assert.equal(s.actions.onclick(),"original handler");
  assert.equal(s.counts().desktopContext,1);
  s.media.matches=true; s.media.change();
  assert.equal(s.actions,original);
  assert.equal(s.actions.parentElement,s.elements["mobile-sheet-actions"]);
});

test("thread context appears only on demand and closes without changing desktop preferences", () => {
  const {chat,elements,counts}=setup();
  elements["mobile-chat-actions"].onclick();
  assert.equal(elements["mobile-thread-sheet"].open,true);
  assert.equal(elements["context-panel"].hidden,true);
  assert.equal(elements["mobile-chat-actions"].attributes["aria-expanded"],"true");
  assert.equal(elements["composer-more"].attributes["aria-expanded"],"true");
  elements["mobile-show-context"].onclick();
  assert.equal(elements["context-panel"].hidden,false);
  assert.equal(elements["thread-context"].open,true);
  assert.equal(elements["mobile-sheet-title"].textContent,"Thread context");
  assert.equal(elements["mobile-sheet-actions"].hidden,true);
  assert.equal(elements["mobile-sheet-back"].focused,true);
  elements["mobile-sheet-back"].onclick();
  assert.equal(elements["context-panel"].hidden,true);
  assert.equal(elements["mobile-sheet-actions"].hidden,false);
  chat.close();
  assert.equal(elements["mobile-chat-actions"].attributes["aria-expanded"],"false");
  assert.equal(elements["composer-more"].attributes["aria-expanded"],"false");
  assert.equal(counts().desktopContext,0);
});

test("an action closes the sheet before opening its own dialog; disabled actions do nothing", () => {
  const {chat,elements,actions}=setup();
  const button=new Element("button-snooze"); actions.append(button);
  chat.open("actions"); button.disabled=true;
  elements["mobile-thread-sheet"].fire("click",{target:button});
  assert.equal(elements["mobile-thread-sheet"].open,true);
  button.disabled=false;
  elements["mobile-thread-sheet"].fire("click",{target:button});
  assert.equal(elements["mobile-thread-sheet"].open,false);
});

test("speech toggles keep the context sheet open while context dialog actions close it", () => {
  const {chat,elements}=setup();
  const toggle=new Element("button-speech"); toggle.id="speech-toggle";
  const edit=new Element("button-edit-checkpoint");
  elements["context-panel"].append(toggle);
  elements["context-panel"].append(edit);
  chat.open("context");
  elements["mobile-thread-sheet"].fire("click",{target:toggle});
  assert.equal(elements["mobile-thread-sheet"].open,true);
  assert.equal(elements["context-panel"].hidden,false);
  assert.equal(elements["mobile-chat-actions"].attributes["aria-expanded"],"true");
  assert.equal(elements["composer-more"].attributes["aria-expanded"],"true");
  elements["mobile-thread-sheet"].fire("click",{target:edit});
  assert.equal(elements["mobile-thread-sheet"].open,false);
});

test("keyboard viewport changes resize the frame, preserve pinch zoom, and clear on desktop", () => {
  const s=setup();
  assert.equal(s.body.style.getPropertyValue("--mobile-viewport-height"),"800px");
  s.viewport.height=420; s.viewport.offsetTop=15; s.viewport.events.resize(); s.flush();
  assert.equal(s.body.style.getPropertyValue("--mobile-viewport-height"),"420px");
  assert.equal(s.body.style.getPropertyValue("--mobile-viewport-top"),"15px");
  assert.equal(s.counts().layouts,1);
  s.viewport.scale=2; s.viewport.height=200; s.viewport.events.resize();
  assert.equal(s.body.style.getPropertyValue("--mobile-viewport-height"),"420px");
  s.media.matches=false; s.media.change();
  assert.equal(s.body.style.getPropertyValue("--mobile-viewport-height"),undefined);
  assert.equal(s.body.style.getPropertyValue("--mobile-viewport-top"),undefined);
});

test("header back navigation and accessible live status remain available", () => {
  const s=setup(); s.elements["mobile-chat-back"].onclick();
  assert.equal(s.counts().back,1);
  s.chat.status("Needs input","input");
  assert.equal(s.elements["mobile-chat-status"].attributes["aria-label"],"Needs input");
  assert.equal(s.elements["mobile-chat-status"].dataset.status,"input");
});

test("a phone states a running turn once: the elapsed time replaces the plain Working status", () => {
  const s = setup(), status = s.elements["mobile-chat-status"];
  s.chat.status("Working", "running");
  assert.equal(status.attributes["aria-label"], "Working");
  s.chat.elapsed("Working · 1m 15s");
  assert.equal(status.attributes["aria-label"], "Working · 1m 15s");
  s.chat.status("Working", "running"); // A later status render keeps the timer.
  assert.equal(status.attributes["aria-label"], "Working · 1m 15s");
  s.chat.status("Needs input", "input"); // Waiting is not work; the timer never labels it.
  assert.equal(status.attributes["aria-label"], "Needs input");
  s.chat.elapsed("");
  s.chat.status("Ready", "idle");
  assert.equal(status.attributes["aria-label"], "Ready");
  assert.equal(status.dataset.status, "idle");
});

test("mobile options preserve secondary controls and restore their desktop locations", () => {
  const s = setup();
  const ids = ["composer-options", "send-work-mobile-chat", "thread-origin"];
  const homes = new Map(ids.map(id => [id, s.chat.homes.find(home => home.element === s.elements[id]).marker]));
  assert.equal(s.elements["composer-options"].parentElement, s.elements["mobile-sheet-composer"]);
  assert.equal(s.elements["send-work-mobile-chat"].parentElement, s.elements["mobile-sheet-composer"]);
  assert.equal(s.elements["thread-origin"].parentElement, s.elements["mobile-sheet-info"]);
  s.chat.open("context");
  assert.equal(s.elements["mobile-sheet-composer"].hidden, true);
  s.chat.open("actions");
  assert.equal(s.elements["mobile-sheet-composer"].hidden, false);
  s.media.matches = false; s.media.change();
  for (const id of ids) {
    assert.equal(s.elements[id].parentElement, homes.get(id).parentElement);
    const siblings = homes.get(id).parentElement.children;
    assert.equal(siblings.indexOf(s.elements[id]), siblings.indexOf(homes.get(id)) + 1);
  }
});

test("composer options close the sheet before opening another dialog", () => {
  const s = setup(), button = new Element("button-schedule");
  s.elements["composer-options"].append(button);
  s.chat.open("actions");
  s.elements["mobile-thread-sheet"].fire("click", {target: button});
  assert.equal(s.elements["mobile-thread-sheet"].open, false);
  s.chat.open("actions");
  const sendWork = s.elements["send-work-mobile-chat"];
  sendWork.name = "button-send-work";
  s.elements["mobile-thread-sheet"].fire("click", {target: sendWork});
  assert.equal(s.elements["mobile-thread-sheet"].open, false);
});

test("touch prompts follow viewport changes without replacing the draft", () => {
  const s = setup();
  s.elements.message.value = "Keep this draft";
  s.chat.placeholder("Enter to send · Shift + Enter for a new line", "Message…");
  assert.equal(s.elements.message.placeholder, "Message…");
  s.media.matches = false; s.media.change();
  assert.equal(s.elements.message.placeholder, "Enter to send · Shift + Enter for a new line");
  s.media.matches = true; s.media.change();
  assert.equal(s.elements.message.placeholder, "Message…");
  s.chat.placeholder("Enter to steer · Tab to queue", "Add a follow-up…");
  assert.equal(s.elements.message.placeholder, "Add a follow-up…");
  assert.equal(s.elements.message.value, "Keep this draft");
});

test("the mobile dispatcher dock retains its own composer options", () => {
  const s = setup(), options = s.elements["composer-options"];
  const marker = s.chat.homes.find(home => home.element === options).marker;
  s.chat.layoutComposer(true);
  assert.equal(options.parentElement, marker.parentElement);
  s.chat.sync();
  assert.equal(options.parentElement, marker.parentElement, "Viewport changes preserve dock controls");
  s.chat.layoutComposer(false);
  assert.equal(options.parentElement, s.elements["mobile-sheet-composer"]);
});

test("latest navigation stays at the composer across mobile layout changes", () => {
  const s = setup(false), button = s.elements["jump-to-latest"];
  button.onclick = () => "latest"; button.hidden = true;
  s.media.matches = true; s.media.change();
  assert.equal(button.parentElement, s.elements.composer);
  assert.equal(button.hidden, true);
  button.hidden = false;
  s.chat.open("actions");
  assert.equal(button.parentElement, s.elements.composer);
  s.media.matches = false; s.media.change();
  assert.equal(button.parentElement, s.elements.composer);
  assert.equal(button.hidden, false);
  assert.equal(button.onclick(), "latest");
  assert.equal(s.header.children.includes(button), false);
});

test("mobile notices stay available in the overview and restore their original desktop position", () => {
  const s = setup(), notice = s.elements.error;
  notice.onclick = () => "dismiss";
  assert.equal(notice.parentElement, s.elements.timeline.parentElement);
  s.elements.conversation.hidden = true; s.chat.layoutNotice();
  assert.equal(notice.parentElement, s.body);
  s.elements.conversation.hidden = false; s.chat.layoutNotice();
  assert.equal(notice.parentElement, s.elements.timeline.parentElement);
  s.media.matches = false; s.media.change();
  assert.equal(notice.parentElement, s.body);
  assert.equal(notice.onclick(), "dismiss");
});

test("sheet navigation reveals focus and requires visible activation at both ends of Space", () => {
  const {chat, elements, actions} = setup();
  const dialog = elements["mobile-thread-sheet"], region = elements["mobile-sheet-scroll"];
  const close = new Element("button-close");
  actions.append(close);
  region.getBoundingClientRect = () => ({top: 50, bottom: 300});
  let top = 320;
  close.getBoundingClientRect = () => ({top, bottom: top + 44});
  close.scrollIntoView = () => { top = 200; };
  chat.open("actions");
  dialog.fire("focusin", {target: close});
  assert.equal(top, 200);
  function prevented(type, key) {
    let blocked = false;
    dialog.fire(type, {key, target: close, preventDefault() { blocked = true; }});
    return blocked;
  }
  assert.equal(prevented("keydown", " "), false);
  top = 320;
  assert.ok(prevented("keyup", " "));
  top = 320;
  assert.ok(prevented("keydown", " "));
  top = 200;
  assert.ok(prevented("keyup", " "));
  assert.equal(prevented("keydown", " "), false);
  assert.equal(prevented("keyup", " "), false);
  top = 320;
  assert.ok(prevented("keydown", "Enter"));
});

test("return timing is named on mobile and the desktop caret is restored", () => {
  const {chat, elements, media} = setup();
  const timing = elements["snooze-thread-button"];
  timing.dataset.menuLabel = "Move to Later…";
  chat.open("actions");
  assert.equal(timing.textContent, "Set return time…");
  assert.equal(timing.attributes["aria-label"], timing.textContent);
  elements.park.hidden = true;
  timing.dataset.menuLabel = "Change return time…";
  chat.refreshSheet();
  assert.equal(timing.textContent, "Change return time…");
  media.matches = false;
  media.change();
  assert.equal(timing.textContent, "▾");
  assert.equal(timing.attributes["aria-label"], "Change return time…");
});

test("Space requires the same command and uninterrupted focus until release", () => {
  const {chat, elements, actions} = setup();
  const dialog = elements["mobile-thread-sheet"], button = new Element("button-close");
  actions.append(button);
  elements["mobile-sheet-scroll"].getBoundingClientRect = () => ({top: 0, bottom: 300});
  button.getBoundingClientRect = () => ({top: 50, bottom: 100});
  button.textContent = "Close thread";
  chat.open("actions");
  function press(change, blocked) {
    let prevented = false;
    const event = {target: button, key: " ", preventDefault() { prevented = true; }};
    dialog.fire("keydown", event);
    assert.equal(prevented, false);
    change();
    dialog.fire("keyup", event);
    assert.equal(prevented, blocked);
  }
  press(() => { button.textContent = "Stop and close"; }, true);
  press(() => chat.refreshSheet(), false);
  press(() => {
    button.textContent = "Close thread";
    chat.refreshSheet();
    button.textContent = "Stop and close";
  }, true);
  press(() => {
    dialog.fire("focusout", {target: button});
    button.focus();
  }, true);
  press(() => button.setAttribute("aria-pressed", "true"), true);
  press(() => {}, false);
});

test("armed closure names cancellation and restores the current desktop action", () => {
  const {chat, elements, media} = setup();
  const button = elements["close-when-done"];
  button.textContent = "Close when done ✓";
  button.setAttribute("aria-pressed", "true");
  chat.open("actions");
  assert.equal(button.textContent, "Cancel automatic close");
  chat.close();
  assert.equal(button.textContent, "Close when done ✓");
  chat.open("actions");
  chat.refreshSheet();
  media.matches = false;
  media.change();
  assert.equal(button.textContent, "Close when done ✓");
  media.matches = true;
  media.change();
  chat.open("actions");
  button.disabled = true;
  button.textContent = "Closing…";
  chat.refreshSheet();
  assert.equal(button.textContent, "Closing…");
});
