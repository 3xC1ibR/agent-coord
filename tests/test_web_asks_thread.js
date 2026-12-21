"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {AsksUI} = require("../plugins/agent-coord/scripts/agent_coord/web/asks.js");
const {Element, makeDocument} = require("./web_dom_stub.js");

const NOW = new Date(2026, 10, 22, 10, 0, 0).getTime();
const DAY = 86400000;
const IDS = ["open-asks-view", "asks-entry-label", "asks-count", "open-asks", "asks-dialog", "sidebar-backdrop", "menu-toggle",
  "asks-toggle-count", "thread-asks", "thread-asks-toggle", "thread-asks-count", "thread-asks-position",
  "thread-asks-queue", "thread-asks-content", "thread-asks-previous", "thread-asks-next", "thread-asks-close", "asks-title", "asks-summary", "close-asks", "asks-sections", "asks-filters",
  "asks-filter-project", "asks-filter-kind", "asks-filter-since", "asks-notice", "asks-error", "asks-status", "asks-list"];
const base = {session_id: "thread-1", thread_title: "Checkout", project_label: "Shop", context: null, unblocks: null,
  effort_minutes: null, link: null, due_at: null, options: [], blocking: false, status: "open", age_seconds: 4000,
  idle_seconds: 60, stale: false, stale_reason: null, overdue: false, snoozed: false, snoozed_until: null, thread_closed: false};
const decision = {...base, id: 1, kind: "decision", question: "Which plan leads?", options: ["Monthly", "Annual"],
  blocking: true, resolutions: ["answered", "dismissed"], age_seconds: 3000};
const request = {...base, id: 2, kind: "request", question: "Provide a Stripe test key", unblocks: "A working test purchase.",
  resolutions: ["granted", "declined", "dismissed"], age_seconds: 9000};
const approval = {...base, id: 3, kind: "approval", question: "Approve a $40 budget", overdue: true,
  due_at: "2026-11-20T12:00:00+00:00", resolutions: ["approved", "declined", "dismissed"], age_seconds: 5000};
const snoozed = {...base, id: 4, kind: "action", question: "Upload an ID photo", snoozed: true,
  snoozed_until: "2026-11-23T15:00:00+00:00", unblocks: "Live payments.", resolutions: ["done", "not_done", "dismissed"]};
const elsewhere = {...base, id: 5, kind: "action", question: "Add payout details", session_id: "thread-2", thread_title: "Crawler",
  blocking: true, unblocks: "Pricing.", resolutions: ["done", "not_done", "dismissed"]};
const resolvedAt = days => new Date(NOW - days * DAY).toISOString();
const log = [
  {...base, id: 11, kind: "approval", question: "Approve the launch discount", status: "resolved", resolution: "approved",
    note: "For 30 days only.", answer: null, resolved_at: resolvedAt(1)},
  {...base, id: 12, kind: "decision", question: "Which currency first?", status: "resolved", resolution: "answered",
    note: null, answer: "USD", resolved_at: resolvedAt(3)},
  {...base, id: 13, kind: "review", question: "Read the old memo", status: "resolved", resolution: "accepted",
    note: null, answer: null, resolved_at: resolvedAt(45)},
  {...base, id: 14, kind: "action", question: "Confirm the speaker test", status: "resolved", resolution: "done",
    note: null, answer: null, resolved_at: resolvedAt(2), session_id: "thread-2", thread_title: "Crawler"},
];

function setup(open, {resolved = log, kinds, respond, composer = true, sheet = false} = {}) {
  const calls = [], errors = [], navigated = [], reported = [];
  const state = {open, resolved, now: NOW, sent: [], opened: [], requests: 0};
  const draft = Object.assign(new Element("textarea"), {setSelectionRange(start, end) { this.selection = [start, end]; }});
  const document = makeDocument(IDS);
  const $ = id => document.getElementById(id);
  $("thread-asks").show = function () { this.open = true; };
  $("thread-asks").showModal = function () { this.open = true; this.modal = true; };
  $("thread-asks").append(...IDS.filter(id => id.startsWith("thread-asks-") && id !== "thread-asks-toggle").map($));
  $("asks-filter-project").append(Object.assign(new Element("option"), {textContent: "All projects"}));
  $("sidebar-backdrop").hidden = true;
  const api = async (path, body) => {
    calls.push({path, body});
    if (path === "config") return {askKinds: kinds !== false, askReopen: true};
    if (body !== undefined) {
      if (respond) return respond(path, body);
      if (/^asks\/\d+$/.test(path)) {
        const id = Number(path.split("/")[1]);
        const saving = state.open.find(ask => ask.id === id);
        const saved = {...saving, id, status: "resolved", resolved_at: new Date(state.now).toISOString(), ...body};
        state.open = state.open.filter(ask => ask.id !== id);
        state.resolved = [saved, ...state.resolved];
        return saved;
      }
      return {};
    }
    return {data: path.includes("status=resolved") ? state.resolved : state.open};
  };
  const media = {matches: sheet, addEventListener(type, callback) { this.change = callback; }};
  const view = {setInterval() {}, clearInterval() {}, matchMedia: () => media};
  const ui = new AsksUI({document, api, view, navigate: url => navigated.push(url),
    onError: error => errors.push(error), reportError: error => reported.push(error), copyText: async () => {},
    clock: () => state.now, kinds, reopenEnabled: true,
    messageSent: thread => state.sent.push(thread), requestId: () => "request-" + (state.requests += 1),
    openComposer: async thread => { state.opened.push(thread); return composer ? draft : null; }});
  const dialog = $("thread-asks"), toggle = $("thread-asks-toggle"), queue = $("thread-asks-queue");
  const row = () => $("thread-asks-content").children[0];
  const control = (node, text) => node.byTag("button").find(button => button.textContent === text);
  const reads = path => calls.filter(call => call.body === undefined && call.path === path).length;
  const posts = () => calls.filter(call => call.body !== undefined);
  const select = id => queue.children.find(button => button.dataset.ask === String(id)).onclick();
  return {ui, $, state, dialog, toggle, queue, draft, row, control, calls, reads, posts, select, media, errors, reported, navigated};
}
const submit = row => row.byTag("form")[0].onsubmit({preventDefault() {}});

test("the Inspector starts closed and lists only this thread's asks in attention order", async () => {
  const {ui, $, dialog, toggle, queue, row} = setup([request, snoozed, elsewhere, approval, decision]);
  await ui.refresh();
  assert.equal(toggle.hidden, true);
  await ui.showThread("thread-1");
  assert.equal(toggle.hidden, false);
  assert.equal(Boolean(dialog.open), false);
  assert.equal(toggle.getAttribute("aria-description"), "3 asks waiting for you · 1 blocking");
  assert.equal($("thread-asks-count").classList.contains("asks-count-blocking"), true);
  toggle.onclick();
  assert.equal(dialog.open, true);
  assert.equal(toggle.getAttribute("aria-expanded"), "true");
  assert.deepEqual(queue.children.map(item => item.dataset.ask), ["1", "3", "2", "4", "11", "12", "13"]);
  assert.equal(queue.children[0].getAttribute("aria-current"), "true");
  assert.match(row().text, /Which plan leads\? Blocking Decision/);
  assert.equal(row().byClass("ask-thread").length, 0);
  await ui.showThread("thread-9");
  assert.equal(dialog.open, false);
  assert.equal(toggle.hidden, true);
});

test("picking a recommended option is reversible and submits the exact option string with its note", async () => {
  const ask = {...decision, options: ["Monthly", "Annual (recommended)"],
    context: "Recommended: Annual. The full rationale is retained."};
  const {ui, toggle, row, posts, select} = setup([ask, request]);
  await ui.refresh();
  await ui.showThread("thread-1");
  toggle.onclick();
  const first = row(), choices = first.byClass("ask-option");
  const answer = first.byClass("ask-send")[0];
  assert.equal(answer.disabled, true);
  assert.match(choices[1].text, /^Annual Recommended$/);
  await choices[1].onclick();
  assert.equal(choices[1].getAttribute("aria-pressed"), "true");
  assert.equal(answer.disabled, false);
  assert.equal(posts().length, 0);
  await choices[1].onclick();
  assert.equal(answer.disabled, true);
  await choices[1].onclick();
  first.byClass("ask-note")[0].value = "For existing accounts too";
  await select(2);
  await select(1);
  assert.equal(row(), first);
  assert.equal(choices[1].getAttribute("aria-pressed"), "true");
  await submit(first);
  assert.deepEqual(posts(), [{path: "asks/1", body: {resolution: "answered", option: "Annual (recommended)", note: "For existing accounts too"}}]);
  assert.equal(row().dataset.id, "2", "the next waiting ask is shown");
  await select(1);
  assert.match(row().text, /Answered/);
});

test("an urgent arrival leaves the selected ask, its full rationale, and its draft in place", async () => {
  const rationale = "A long rationale with the last sentence visible in the Inspector. ".repeat(10);
  const {ui, state, toggle, row, control, select} = setup([decision, {...request, context: rationale}]);
  await ui.refresh();
  await ui.showThread("thread-1");
  toggle.onclick();
  await select(2);
  const original = row(), input = row().byClass("ask-note")[0];
  input.value = "I am still reading";
  state.open = [{...decision, id: 21, age_seconds: 99999}, ...state.open];
  await ui.refresh();
  assert.equal(row(), original);
  assert.equal(input.value, "I am still reading");
  assert.equal(control(row(), "More"), undefined);
  assert.equal(row().byClass("ask-context")[0].textContent, rationale);
});

test("Shift+Enter sends a non-resolving reply and Discuss puts a reference in the composer", async () => {
  const {ui, state, toggle, dialog, row, control, draft, posts} = setup([request], {resolved: []});
  await ui.refresh();
  await ui.showThread("thread-1");
  toggle.onclick();
  const field = row().byClass("ask-note")[0];
  field.value = "Which scope?";
  await field.onkeydown({key: "Enter", shiftKey: true, preventDefault() {}});
  assert.deepEqual(posts(), [{path: "sessions/thread-1/messages", body: {message: 'Re ask #2 "Provide a Stripe test key" (still open): Which scope?', requestId: "request-1"}}]);
  assert.deepEqual(state.sent, ["thread-1"]);
  assert.match(row().text, /You replied just now Which scope\?/);
  assert.equal(field.value, "");
  draft.value = "Half a thought";
  await control(row(), "Discuss in thread").onclick();
  assert.equal(dialog.open, false);
  assert.equal(draft.value, 'Half a thought\n\nRe ask #2 "Provide a Stripe test key" (still open): ');
  assert.equal(draft.focused, true);
});

test("open Inspector options track edits and clearing without replacing the actions", async () => {
  const {ui, toggle, row, control, posts} = setup([approval]);
  ui.thread.document.defaultView = {addEventListener() {}, requestAnimationFrame() {}};
  await ui.refresh();
  await ui.showThread("thread-1");
  toggle.onclick();
  const field = row().byClass("ask-note")[0], options = row().byClass("ask-later")[0];
  options.querySelector = () => null;
  options.dispatch("beforetoggle", {newState: "open"});
  const reply = control(options, "Quote in thread"), dismiss = control(options, "Dismiss");
  assert.match(reply.title, /without sending/);
  for (const value of ["C", "Check", "", "Paste", "   ", "  Check first.  "]) {
    field.value = value;
    field.oninput();
    const hasNote = Boolean(value.trim());
    for (const [button, name] of [[reply, hasNote ? "Send comment" : "Quote in thread"],
      [dismiss, "Dismiss"]]) {
      assert.equal(control(options, name), button);
      assert.equal(button.getAttribute("aria-label"), name);
      assert.equal(button.getAttribute("aria-description"), button.title);
      assert.equal(button.hidden, false);
    }
    assert.match(reply.title, hasNote ? /keep the ask open/ : /without sending/);
    assert.match(dismiss.title, /Close the ask and notify/);
    assert.equal(dismiss.title.includes("your note"), hasNote);
  }
  assert.deepEqual(posts(), []);
  await dismiss.onclick();
  assert.deepEqual(posts(), [{path: "asks/3", body: {resolution: "dismissed", note: "Check first."}}]);
});

for (const sheet of [false, true]) {
  test(`Snooze describes unsent ${sheet ? "sheet" : "dock"} text through edits and a failed write`, async () => {
    const {ui, toggle, row, control, posts} = setup([decision], {
      sheet, respond: () => { throw new Error("Snooze unavailable"); },
    });
    await ui.refresh();
    await ui.showThread("thread-1");
    toggle.onclick();
    const [field] = row().byClass("ask-note");
    const [back] = row().byClass("ask-snooze-toggle");
    const [group] = row().byClass("ask-snooze-choices");
    const check = expected => {
      for (const element of [back, group]) assert.equal(element.getAttribute("aria-description"), expected);
    };
    await back.onclick();
    check(null);
    for (const value of ["T", "Typed answer", "", "  ", " Pasted answer "]) {
      field.value = value;
      field.oninput();
      check(value.trim() ? "Answer stays unsent" : null);
    }
    await back.onclick();
    check(null);
    assert.equal(back.getAttribute("aria-label"), "Snooze: " + decision.question);
    await control(row(), "Annual").onclick();
    await back.onclick();
    check("Note stays unsent");
    assert.equal(back.getAttribute("aria-label"), "Snooze, back to more options");
    assert.deepEqual(posts(), []);
    await control(row(), "In 1 hour").onclick();
    assert.equal(posts().length, 1);
    assert.deepEqual(Object.keys(posts()[0].body), ["until"]);
    assert.equal(row().byClass("ask-note")[0].value, " Pasted answer ");
    assert.equal(control(row(), "Annual").getAttribute("aria-pressed"), "true");
    assert.match(row().text, /Snooze unavailable/);
  });
}

test("Inspector Snooze previews local destinations again after Back and midnight without writing", async () => {
  const {ui, toggle, state, row, posts} = setup([request]);
  await ui.refresh();
  await ui.showThread("thread-1");
  toggle.onclick();
  const [picker] = row().byClass("ask-snooze-toggle");
  const [choices] = row().byClass("ask-snooze-choices");
  for (const now of [new Date(2026, 2, 7, 23, 59), new Date(2026, 2, 8, 0, 0), new Date(2026, 10, 1, 0, 30)]) {
    state.now = now.getTime();
    await picker.onclick();
    assert.equal(choices.hidden, false);
    const expected = [1, 3].map(hours => new Date(now.getFullYear(), now.getMonth(), now.getDate(),
      now.getHours() + hours, now.getMinutes()));
    for (const days of [1, 7]) expected.push(new Date(now.getFullYear(), now.getMonth(), now.getDate() + days, 9));
    assert.deepEqual(choices.byClass("ask-snooze-time").map(node => node.text), expected.map(date => {
      const day = date.toDateString() === now.toDateString() ? "" :
        date.toLocaleDateString(undefined, {weekday: "short", month: "short", day: "numeric"}) + " ";
      return day + date.toLocaleTimeString(undefined, {hour: "numeric", minute: "2-digit"});
    }));
    await picker.onclick();
    assert.equal(choices.hidden, true);
    assert.equal(picker.textContent, "Snooze…");
  }
  assert.deepEqual(posts(), []);
});

test("Snooze changes the attention count and Show now restores it", async () => {
  const {ui, $, toggle, row, control, posts} = setup([request], {resolved: [],
    respond: (path, body) => ({id: 2, snoozed_until: body.until == null ? null : "2026-11-23T15:00:00+00:00"})});
  await ui.refresh();
  await ui.showThread("thread-1");
  toggle.onclick();
  await control(row(), "Snooze…").onclick();
  await control(row(), "Tomorrow").onclick();
  assert.equal(posts()[0].path, "asks/2/snooze");
  assert.equal($("asks-count").hidden, true);
  assert.equal($("thread-asks-count").hidden, true);
  assert.equal(toggle.hidden, false, "a snoozed ask remains accessible");
  assert.match(row().text, /Snoozed until/);
  await control(row(), "Show now").onclick();
  assert.deepEqual(posts()[1].body, {until: null});
  assert.equal($("thread-asks-count").textContent, "1");
});

for (const sheet of [false, true]) {
  test(`Snooze and Show now retain only the live ${sheet ? "sheet" : "dock"} response`, async () => {
    const fields = [{id: "count", label: "Count", type: "number"}];
    const {ui, toggle, row, control, select, posts} = setup([{...decision, fields}, request], {
      sheet, resolved: [], respond: (path, body) => ({id: 1, snoozed_until: body.until == null ? null : snoozed.snoozed_until}),
    });
    await ui.refresh();
    await ui.showThread("thread-1");
    toggle.onclick();
    const note = () => row().byClass("ask-note")[0];
    const count = () => row().byClass("ask-fields")[0].byTag("input")[0];
    const annual = () => row().byClass("ask-option")[1];
    note().value = " First year ";
    note().oninput();
    count().value = "0";
    count().oninput();
    await annual().onclick();
    await control(row(), "Snooze…").onclick();
    await control(row(), "Tomorrow").onclick();
    assert.equal(ui.thread.selected, request.id);
    assert.equal(note().value, "");
    await select(decision.id);
    assert.equal(note().value, " First year ");
    assert.equal(annual().getAttribute("aria-pressed"), "true");
    assert.equal(count().value, "0");
    note().value = "Second year";
    note().oninput();
    await control(row(), "Show now").onclick();
    assert.equal(note().value, "Second year");
    assert.equal(annual().getAttribute("aria-pressed"), "true");
    assert.equal(count().value, "0");
    assert.equal(posts().length, 2);
    await submit(row());
    assert.deepEqual(posts()[2].body, {resolution: "answered", option: "Annual", note: "Second year", values: {count: 0}});
  });
}

test("leaving the conversation discards the Inspector draft", async () => {
  const {ui, toggle, row} = setup([decision, elsewhere]);
  await ui.refresh();
  await ui.showThread("thread-1");
  toggle.onclick();
  row().byClass("ask-note")[0].value = "First conversation";
  await row().byClass("ask-option")[0].onclick();
  await ui.showThread("thread-2");
  toggle.onclick();
  assert.equal(row().byClass("ask-note")[0].value, "");
  await ui.showThread("thread-1");
  toggle.onclick();
  assert.equal(row().byClass("ask-note")[0].value, "");
  assert.equal(row().byClass("ask-option")[0].getAttribute("aria-pressed"), "false");
});

test("Dismiss shows an outcome with Undo, and Reopen restores the same ask to attention", async () => {
  const {ui, state, toggle, row, control, posts, queue} = setup([request, decision], {resolved: [],
    respond(path, body) {
      if (path === "asks/2/reopen") {
        state.open = [...state.open, request];
        state.resolved = [];
        return request;
      }
      const saved = {...request, ...body, status: "resolved", resolved_at: resolvedAt(0)};
      state.open = [decision];
      state.resolved = [saved];
      return saved;
    }});
  await ui.refresh();
  await ui.showThread("thread-1");
  toggle.onclick();
  await queue.children[1].onclick();
  row().byClass("ask-note")[0].value = "Deferred";
  await control(row(), "Dismiss").onclick();
  assert.match(row().text, /Dismissed/);
  await control(row(), "Undo dismissal").onclick();
  assert.deepEqual(posts(), [{path: "asks/2", body: {resolution: "dismissed", note: "Deferred"}}, {path: "asks/2/reopen", body: {}}]);
  assert.equal(row().byClass("ask-note")[0].value, "");
  assert.ok(control(row(), "Snooze…"));
});

test("a failed resolution keeps the selected option and note and reports the inline error", async () => {
  const failure = new Error("Connection lost");
  const {ui, toggle, row, posts, reported} = setup([decision], {respond: () => { throw failure; }});
  await ui.refresh();
  await ui.showThread("thread-1");
  toggle.onclick();
  const original = row(), option = original.byClass("ask-option")[0], input = original.byClass("ask-note")[0];
  input.value = "Before May";
  await option.onclick();
  await submit(original);
  assert.equal(row(), original);
  assert.equal(input.value, "Before May");
  assert.equal(option.getAttribute("aria-pressed"), "true");
  assert.match(original.byClass("ask-row-error")[0].text, /Connection lost\. Your input is kept\./);
  assert.deepEqual(reported, [failure]);
  assert.equal(posts().length, 1);
});

test("a phone steps through the same queue and resizing keeps the answer and selection", async () => {
  const {ui, $, dialog, toggle, row, media} = setup([request, decision], {sheet: true});
  await ui.refresh();
  await ui.showThread("thread-1");
  toggle.onclick();
  assert.equal(dialog.modal, true);
  assert.equal($("thread-asks-previous").disabled, true);
  assert.equal($("thread-asks-position").text, "1 of 5 · 2 open");
  $("thread-asks-next").onclick();
  assert.equal(row().dataset.id, "2");
  const original = row();
  original.byClass("ask-note")[0].value = "Half a reply";
  media.matches = false;
  media.change();
  assert.equal(dialog.open, true);
  assert.equal(dialog.dataset.sheet, undefined);
  assert.equal(row(), original);
  assert.equal(row().byClass("ask-note")[0].value, "Half a reply");
  $("thread-asks-close").onclick();
  assert.equal(dialog.open, false);
});

test("a historical-only thread can open its latest resolutions and keeps the limit", async () => {
  const many = Array.from({length: 13}, (_, index) => ({...log[0], id: 30 + index, question: "Previous ask " + index}));
  const {ui, toggle, queue, row, reads} = setup([], {resolved: many});
  await ui.refresh();
  assert.equal(reads("asks?status=resolved"), 0);
  await ui.showThread("thread-1");
  assert.equal(reads("asks?status=resolved"), 1);
  assert.equal(toggle.hidden, false);
  toggle.onclick();
  assert.equal(queue.children.length, 11);
  assert.equal(queue.children[10].textContent, "3 earlier in the Queue.");
  assert.match(row().text, /Approved.*For 30 days only/);
});

test("old backends still receive the original decision payload", async () => {
  const {ui, toggle, row, control, posts, reads} = setup([{...decision, kind: undefined}], {kinds: false});
  await ui.refresh();
  await ui.showThread("thread-1");
  toggle.onclick();
  assert.equal(control(row(), "Dismiss"), undefined);
  await control(row(), "Monthly").onclick();
  await submit(row());
  assert.deepEqual(posts(), [{path: "asks/1", body: {option: "Monthly"}}]);
  assert.equal(reads("asks?status=resolved"), 0);
});

test("scoped hydration keeps global counts deduplicated and shows resolved and waiting asks without a read", async () => {
  const {ui, $, calls, toggle, queue} = setup([]);
  ui.hydrate([decision, request, elsewhere]);
  await ui.hydrate({open: [decision, request, elsewhere], resolved: log}, {threadId: "thread-1"});
  assert.equal(calls.length, 0);
  assert.equal($("asks-count").textContent, "3");
  assert.equal($("asks-toggle-count").textContent, "3");
  assert.equal($("menu-toggle").getAttribute("aria-description"), "3 asks waiting for you · 2 blocking");
  toggle.onclick();
  assert.deepEqual(queue.children.map(item => item.dataset.ask), ["1", "2", "11", "12", "13"]);
  await ui.hydrate([elsewhere], {threadId: "thread-2"});
  assert.equal($("asks-count").textContent, "3");
});

test("an expired saved snooze is counted before reopening the workspace Queue", async () => {
  const waiting = {...decision, snoozed_until: new Date(NOW + DAY).toISOString()};
  const {ui, $, state, toggle} = setup([waiting], {resolved: []});
  await ui.refresh();
  await ui.showThread("thread-1");
  assert.equal($("thread-asks-count").hidden, true);
  assert.equal(toggle.hidden, false);
  state.now = NOW + DAY;
  ui.viewer.render();
  assert.equal($("thread-asks-count").textContent, "1");
  assert.equal($("thread-asks-count").classList.contains("asks-count-blocking"), true);
});

test("a structured decision has one visible Answer and validates all fields before resolving", async () => {
  const {schema, fillStructuredDecision} = require("./structured_decision_controls.js");
  const ask = {...decision, id: 21, question: schema.question, context: schema.context, fields: schema.fields, options: []};
  const {ui, toggle, row, posts} = setup([ask], {resolved: []});
  await ui.refresh();
  await ui.showThread("thread-1");
  toggle.onclick();
  const editor = row();
  const answers = editor.byClass("ask-send");
  assert.equal(editor.byClass("ask-field").length, 17);
  assert.equal(answers.length, 1);
  assert.equal(answers[0].disabled, false);
  await submit(editor);
  assert.deepEqual(posts(), []);
  assert.equal(editor.byClass("ask-field-error").filter(error => !error.hidden).length, 3);
  fillStructuredDecision(editor, "thread-ask-21");
  await submit(editor);
  assert.deepEqual(posts(), [{path: "asks/21", body: {resolution: "answered", values: schema.values}}]);
});

test("approval notes require an explicit outcome across dock and sheet transitions", async () => {
  const {ui, toggle, row, posts, control} = setup([approval], {resolved: []});
  await ui.refresh();
  await ui.showThread("thread-1");
  toggle.onclick();
  const editor = row(), note = editor.byClass("ask-note")[0];
  note.value = "Only after review";
  note.oninput();
  assert.equal(editor.byClass("ask-send")[0].hidden, true);
  await submit(editor);
  assert.deepEqual(posts(), []);
  assert.equal(control(editor, "Approve").focused, true);
  ui.thread.setSheet(true);
  assert.equal(editor.byClass("ask-send")[0].hidden, true);
  await submit(editor);
  assert.deepEqual(posts(), []);
  assert.equal(note.value, "Only after review");
  ui.thread.setSheet(false);
  assert.equal(row(), editor);
  await control(editor, "Decline").onclick();
  assert.deepEqual(posts(), [{path: "asks/3", body: {resolution: "declined", note: note.value}}]);
});

test("choice changes relabel a draft in both Inspector layouts", async () => {
  const {ui, toggle, row, posts} = setup([decision], {resolved: []});
  await ui.refresh();
  await ui.showThread("thread-1");
  toggle.onclick();
  const input = row().byClass("ask-note")[0], label = row().byClass("ask-response-label")[0];
  const choice = row().byClass("ask-option")[0];
  input.value = "Start next month";
  input.oninput();
  assert.equal(label.textContent, "Custom answer");
  assert.equal(label.htmlFor, input.id);
  await choice.onclick();
  assert.equal(label.textContent, "Optional note");
  assert.equal(input.value, "Start next month");
  ui.thread.setSheet(true);
  assert.equal(label.hidden, false);
  assert.equal(label.textContent, "Optional note for this choice");
  assert.equal(input.getAttribute("aria-label"), label.textContent + ": " + decision.question);
  await choice.onclick();
  assert.equal(label.textContent, "Or write your own answer");
  assert.equal(input.getAttribute("aria-label"), label.textContent + ": " + decision.question);
  ui.thread.setSheet(false);
  assert.equal(label.hidden, false);
  assert.equal(label.textContent, "Custom answer");
  assert.equal(input.value, "Start next month");
  assert.deepEqual(posts(), []);
});

test("a sheet note cannot authorize an approval or grant a request", async () => {
  for (const ask of [approval, request]) {
    const {ui, toggle, row, posts, control} = setup([ask], {sheet: true, resolved: []});
    await ui.refresh();
    await ui.showThread("thread-1");
    toggle.onclick();
    const editor = row(), note = editor.byClass("ask-note")[0];
    note.value = "Wait for review";
    note.oninput();
    await submit(editor);
    assert.deepEqual(posts(), []);
    assert.equal(editor.byClass("ask-send")[0].hidden, true);
    assert.equal(editor.byClass("ask-response-label")[0].textContent, "Optional note");
    await control(editor, "Decline").onclick();
    assert.deepEqual(posts(), [{path: "asks/" + ask.id, body: {resolution: "declined", note: note.value}}]);
  }
});

test("the sheet list jumps to a request and releases the list on resize", async () => {
  const {ui, $, dialog, toggle, row, select, posts} = setup([request, decision], {sheet: true});
  await ui.refresh();
  await ui.showThread("thread-1");
  toggle.onclick();
  const button = $("thread-asks-position").children[0];
  await button.onclick();
  assert.equal(button.getAttribute("aria-expanded"), "true");
  await select(12);
  assert.equal(row().dataset.id, "12");
  assert.equal(button.getAttribute("aria-expanded"), "false");
  await button.onclick();
  ui.thread.setSheet(false);
  assert.equal(dialog.dataset.listOpen, undefined);
  assert.deepEqual(posts(), []);
});

test("sheet required labels follow resize without replacing field help, values or errors", async () => {
  const fields = [{id: "count", label: "Count", type: "number", required: true, help_text: "Whole units"},
    {id: "include", label: "Include", type: "boolean"}];
  const {ui, toggle, row, posts} = setup([{...decision, fields, options: []}], {sheet: true, resolved: []});
  await ui.refresh();
  await ui.showThread("thread-1");
  toggle.onclick();
  const form = row().byClass("ask-fields")[0], input = form.byTag("input")[0];
  const labels = () => form.byTag("label").map(label => label.textContent);
  assert.deepEqual(labels(), ["Count (required)", "Include"]);
  assert.equal(input.getAttribute("aria-label"), "Count");
  await submit(row());
  ui.thread.setSheet(false);
  assert.deepEqual(labels(), ["Count *", "Include"]);
  assert.equal(form.byClass("ask-field-error")[0].hidden, false);
  input.value = "0";
  input.oninput();
  ui.thread.setSheet(true);
  assert.deepEqual(labels(), ["Count (required)", "Include"]);
  assert.equal(row().byClass("ask-fields")[0], form);
  assert.equal(form.byClass("ask-field-help")[0].textContent, "Whole units");
  assert.equal(input.value, "0");
  assert.deepEqual(posts(), []);
});

// Extend only the timeline fixture with moving insertions and sibling navigation.
async function markerTimeline(asks, dates = []) {
  const {ui} = setup(asks);
  await ui.refresh();
  await ui.showThread("thread-1");
  const thread = ui.thread, counts = {moves: 0, scans: 0, reads: 0};
  class TimelineElement extends Element {
    get nextElementSibling() { return this.parent.children[this.parent.children.indexOf(this) + 1] || null; }
    get firstElementChild() { return this.children[0] || null; }
    get lastElementChild() { return this.children.at(-1); }
    remove() {
      if (this.parent) this.parent.children.splice(this.parent.children.indexOf(this), 1);
      this.parent = null;
    }
    insertBefore(child, reference) {
      counts.moves++;
      child.remove();
      child.parent = this;
      this.children.splice(reference ? this.children.indexOf(reference) : this.children.length, 0, child);
    }
    append(...children) { for (const child of children) this.insertBefore(child, null); }
  }
  thread.document.createElement = tag => new TimelineElement(tag);
  const timeline = new TimelineElement("div");
  const createMessage = date => {
    const message = new TimelineElement("article"), footer = new TimelineElement("div");
    message.className = "message";
    footer.className = "message-footer";
    footer.parentElement = message;
    message.date = date;
    message.time = {parentElement: footer, get dateTime() { counts.reads++; return message.date; }};
    return message;
  };
  const messages = dates.map(createMessage);
  timeline.append(...messages);
  timeline.querySelectorAll = selector => {
    counts.scans++;
    return selector === ":scope > .message > .message-footer > time[datetime]" ? messages.map(m => m.time) : [];
  };
  thread.setTimeline(timeline, "thread-1");
  return {thread, timeline, messages, counts, createMessage};
}

test("markers use direct message footers and parsed offsets, after equal times", async () => {
  const {timeline, thread, messages} = await markerTimeline([
    {...request, created_at: "2026-11-22T05:01:00-05:00"},
    {...decision, created_at: "2026-11-22T10:00:00Z"}, elsewhere,
  ], ["2026-11-22T10:00:00Z", "invalid", "2026-11-22T10:02:00Z"]);
  assert.equal(timeline.children[1], thread.markers.get(1));
  assert.equal(timeline.children[2], thread.markers.get(2));
  assert.equal(timeline.children[3], messages[1]);
  assert.equal(thread.markers.size, 2);
});

test("refresh inserts earlier requests before retained fallback buttons and reorders corrected times", async () => {
  const {thread, counts} = await markerTimeline([{...request, created_at: resolvedAt(1)}]);
  const original = thread.markers.get(2);
  thread.source.open.push({...decision, created_at: resolvedAt(2)});
  thread.render();
  const order = () => thread.markerGroup.children.map(button => button === original ? 2 : 1);
  assert.deepEqual(order(), [1, 2]);
  thread.source.open[0].created_at = resolvedAt(3);
  thread.render();
  assert.deepEqual(order(), [2, 1]);
  const moves = counts.moves;
  thread.render();
  assert.equal(counts.moves, moves);
  assert.equal(thread.markers.get(2), original);
});

test("history and corrected timestamps rehome the same buttons, with unknown times last", async () => {
  const {thread, timeline, messages, createMessage} = await markerTimeline([
    {...approval, created_at: "invalid"}, {...request, created_at: resolvedAt(2)},
    {...decision, created_at: resolvedAt(2), overdue: true}, {...snoozed, blocking: true},
  ], [resolvedAt(1), resolvedAt(0)]);
  const buttons = [1, 2, 3, 4].map(id => thread.markers.get(id));
  assert.deepEqual(thread.markerGroup.children, buttons);
  assert.match(buttons[0].text, /Blocking · Overdue/);
  assert.match(buttons[3].text, /Snoozed/);
  assert.doesNotMatch(buttons[3].getAttribute("aria-label"), /Blocking/);
  const earlier = createMessage(resolvedAt(3));
  timeline.insertBefore(earlier, messages[0]);
  messages.unshift(earlier);
  thread.renderMarkers();
  assert.deepEqual(timeline.children.slice(1, 3), buttons.slice(0, 2));
  assert.deepEqual(thread.markerGroup.children, buttons.slice(2));
  earlier.date = "invalid";
  thread.renderMarkers();
  assert.deepEqual(thread.markerGroup.children, buttons);
  thread.openItems = [];
  thread.renderMarkers();
  assert.equal(thread.markers.size, 0);
  assert.deepEqual(timeline.children, messages);
});

test("a large timeline refresh reads each footer once and moves no stable markers", async () => {
  const dates = Array.from({length: 2000}, (_, index) => new Date(NOW + index * 1000).toISOString());
  const asks = Array.from({length: 200}, (_, index) => ({...request, id: index + 100, created_at: dates[index * 10]}));
  const {thread, counts} = await markerTimeline(asks, dates);
  assert.equal(thread.markers.size, asks.length);
  Object.assign(counts, {moves: 0, scans: 0, reads: 0});
  thread.renderMarkers();
  assert.deepEqual(counts, {moves: 0, scans: 1, reads: dates.length});
});
