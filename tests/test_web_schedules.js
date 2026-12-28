"use strict";
const {test} = require("node:test");
const assert = require("node:assert/strict");
const {ScheduledPromptsUI, localInput, scheduledTime, upcomingPrompts, repeatLabel, daysLabel, durationLabel} = require("../plugins/agent-coord/scripts/agent_coord/web/schedules.js");

class Element {
  constructor(tag = "input") { this.tag = tag; this.children = []; this.hidden = false; this.disabled = false; this.open = false; this.listeners = {}; this.dataset = {}; this.attributes = {}; }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; this._value = undefined; }
  get options() { return this.children.flatMap(child => child.tag === "optgroup" ? child.children : [child]); }
  get value() { return this._value ?? (this.tag === "select" ? this.options[0]?.value || "" : ""); }
  set value(value) { this._value = value; }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  removeAttribute(name) { delete this.attributes[name]; }
  setAttribute(name, value) { this.attributes[name] = value; }
  showModal() { this.open = true; }
  close() { this.open = false; this.listeners.close?.(); }
}
function setup(t) {
  const elements = new Map(), calls = [], saved = [], opened = [];
  const document = {getElementById(id) {
    if (!elements.has(id)) elements.set(id, new Element(["schedule-model", "schedule-effort"].includes(id) ? "select" : "input"));
    return elements.get(id);
  }, createElement: tag => new Element(tag)};
  const catalogs = {
    codex: [{model: "luna", displayName: "Luna", isDefault: true, defaultReasoningEffort: "medium", supportedReasoningEfforts: [{reasoningEffort: "medium"}, {reasoningEffort: "high"}]}],
    claude: [{model: "sonnet", defaultReasoningEffort: "low", supportedReasoningEfforts: [{reasoningEffort: "low"}]}],
    antigravity: [{model: "gemini-test", displayName: "Gemini Test", supportedReasoningEfforts: []}],
    kimi: [{model: "k3", displayName: "K3", defaultReasoningEffort: "high", supportedReasoningEfforts: [{reasoningEffort: "low"}, {reasoningEffort: "high"}, {reasoningEffort: "max"}]}],
    muse: [{model: "muse-wonder-1.0", displayName: "Muse Wonder", defaultReasoningEffort: "high", supportedReasoningEfforts: [{reasoningEffort: "high"}, {reasoningEffort: "max"}]}],
  };
  let draft = {message: "Run the backfill", settings: {cwd: "/repo", model: "luna", effort: "high", yolo: true}};
  const ui = new ScheduledPromptsUI({document, getDraft: () => draft, onSaved: item => saved.push(item),
    openThread: async id => opened.push(id), onError: error => { throw error; },
    api: async (path, body) => {
      calls.push({path, body});
      if (path.startsWith("models?client=")) return {data: catalogs[path.split("=")[1]]};
      return body ? {...body, version: 1, state: "scheduled"} : {data: []};
    }});
  t.after(() => { clearInterval(ui.timer); });
  return {ui, calls, saved, opened, catalogs, $: ui.$, setDraft: next => { draft = next; }};
}

test("date input handles midnight and rejects past dates and nonexistent DST times", () => {
  const previous = process.env.TZ; process.env.TZ = "America/Chicago";
  try {
    const now = new Date(2026, 9, 8, 23, 0).getTime();
    assert.equal(localInput(new Date(2026, 9, 9, 0, 0)), "2026-10-09T00:00");
    assert.equal(scheduledTime("2026-10-09T00:00", now), new Date(2026, 9, 9, 0, 0).getTime() / 1000);
    for (const value of ["", "invalid", "2026-10-08T22:00", "2027-03-14T02:30"]) assert.throws(() => scheduledTime(value, now), /future/);
  } finally { if (previous === undefined) delete process.env.TZ; else process.env.TZ = previous; }
});

test("editing in a different browser zone retains the schedule's local time and instant", () => {
  const value = "2027-01-15T09:30", instant = Date.parse("2027-01-15T15:30:00Z");
  assert.equal(localInput(new Date(instant), "America/Chicago"), value);
  assert.equal(scheduledTime(value, 0, "America/Chicago"), instant / 1000);
  assert.equal(scheduledTime("2027-07-15T09:30", 0, "America/Chicago"), Date.parse("2027-07-15T14:30:00Z") / 1000);
  assert.throws(() => scheduledTime("2027-03-14T02:30", 0, "America/Chicago"), /future/);
});

test("recurring form saves interval, previews repetition, and restores existing recurrence", async t => {
  const c = setup(t); await c.ui.open();
  c.$("schedule-repeat").value = "interval";
  c.$("schedule-interval").value = "120";
  c.ui.repeatChanged();
  assert.equal(c.$("schedule-interval-field").hidden, false);
  assert.equal(c.$("schedule-interval").required, true);
  assert.match(c.$("schedule-preview").textContent, /Every 120 minutes/);
  await c.ui.save();
  assert.deepEqual(c.calls.find(call => call.path === "schedules" && call.body).body.recurrence, {frequency: "interval", minutes: 120});
  await c.ui.open(scheduled("repeat", {timezone: "Asia/Tokyo", recurrence: {frequency: "monthly"}}));
  assert.equal(c.$("schedule-repeat").value, "monthly");
  assert.equal(c.$("schedule-timezone").textContent, "Asia/Tokyo");
  assert.equal(c.$("schedule-interval-field").hidden, true);
  assert.equal(c.$("schedule-interval").disabled, true);
  assert.match(c.$("schedule-preview").textContent, /Last day in shorter months/);
});

test("invalid interval is shown inline and does not save a job", async t => {
  const c = setup(t); await c.ui.open();
  c.$("schedule-repeat").value = "interval"; c.$("schedule-interval").value = "0.5";
  await c.ui.save();
  assert.match(c.$("schedule-error").textContent, /whole minutes/);
  assert.equal(c.calls.some(call => call.path === "schedules" && call.body), false);
  assert.equal(c.$("schedule-dialog").open, true);
});

test("new interface preserves one-time saves while an older runtime awaits its update", async t => {
  const c = setup(t); c.ui.supportsRecurrence = false;
  await c.ui.open();
  assert.equal(c.$("schedule-repeat").disabled, true);
  assert.match(c.$("schedule-availability").textContent, /runtime update/);
  await c.ui.save();
  assert.equal(Object.hasOwn(c.calls.find(call => call.path === "schedules" && call.body).body, "recurrence"), false);
});

test("saving snapshots selected model, effort, workspace, permission, and date without starting a session", async t => {
  const c = setup(t); await c.ui.open();
  assert.equal(c.$("schedule-model").value, JSON.stringify(["codex", "luna"]));
  assert.equal(c.$("schedule-effort").value, "high");
  assert.equal(c.$("schedule-full-access").checked, true);
  c.setDraft({message: "Another thread", settings: {cwd: "/elsewhere"}});
  await c.ui.save();
  const post = c.calls.find(call => call.path === "schedules" && call.body);
  assert.equal(post.body.message, "Run the backfill");
  assert.deepEqual(post.body.settings, {cwd: "/repo", client: "codex", model: "luna", effort: "high", yolo: true});
  assert.equal(post.body.timezone, Intl.DateTimeFormat().resolvedOptions().timeZone);
  assert.ok(post.body.run_at > Date.now() / 1000);
  assert.equal(post.body.target_thread_id, undefined);
  assert.equal(c.$("schedule-dialog").open, false);
  assert.equal(c.$("schedules-dialog").open, true);
  assert.equal(c.calls.some(call => call.path.startsWith("sessions")), false);
});

test("existing-thread schedules save the original destination and exact draft without settings", async t => {
  const c = setup(t);
  c.setDraft({source: "source-thread", message: "  continue\n ", settings: {cwd: "/repo", model: "removed"}});
  await c.ui.open();
  assert.match(c.$("schedule-destination").textContent, /existing thread/);
  assert.equal(c.$("schedule-settings").hidden, true);
  assert.equal(c.$("schedule-model").disabled, true);
  assert.equal(c.$("schedule-save").disabled, false);
  assert.equal(c.calls.length, 0);
  c.setDraft({source: "different-thread", message: "Different", settings: {cwd: "/elsewhere"}});
  await c.ui.save();
  const post = c.calls.find(call => call.path === "schedules" && call.body);
  assert.equal(post.body.target_thread_id, "source-thread");
  assert.equal(post.body.message, "  continue\n ");
  assert.equal(post.body.settings, undefined);
  assert.equal(c.saved[0].source, "source-thread");
});

test("editing an existing-thread schedule preserves destination independently of selected conversation", async t => {
  const c = setup(t);
  await c.ui.open({id: "saved-id", target_thread_id: "original-thread", thread_id: "original-thread", version: 2,
    message: "continue", run_at: Date.now() / 1000 + 86400, settings: {cwd: "/repo"}});
  await c.ui.save();
  const post = c.calls.find(call => call.path === "schedules/saved-id");
  assert.equal(post.body.target_thread_id, "original-thread");
  assert.equal(post.body.settings, undefined);
  c.setDraft({settings: {cwd: "/repo"}});
  await c.ui.open();
  assert.equal(c.$("schedule-settings").hidden, false);
  assert.equal(c.$("schedule-model").disabled, false);
});

test("model selection updates supported reasoning and permissions stay opt-in", async t => {
  const c = setup(t); c.setDraft({settings: {cwd: "/repo"}}); await c.ui.open();
  assert.equal(c.$("schedule-full-access").checked, false);
  c.$("schedule-model").value = JSON.stringify(["claude", "sonnet"]); c.ui.efforts("high");
  assert.deepEqual(c.$("schedule-effort").options.map(option => option.value), ["low"]);
  assert.equal(c.$("schedule-effort").value, "low");
  c.$("schedule-model").value = JSON.stringify(["kimi", "k3"]); c.ui.efforts("max");
  assert.deepEqual(c.$("schedule-effort").options.map(option => option.value), ["low", "high", "max"]);
  await c.ui.save();
  const post = c.calls.find(call => call.path === "schedules" && call.body);
  assert.equal(post.body.settings.client, "kimi");
  assert.equal(post.body.settings.effort, "max");
});

test("Muse schedules retain the chosen native model and reasoning effort", async t => {
  const c = setup(t);
  c.setDraft({message: "Review changes", settings: {cwd: "/repo", client: "muse", model: "muse-wonder-1.0", effort: "max"}});
  await c.ui.open();
  assert.equal(c.$("schedule-model").value, JSON.stringify(["muse", "muse-wonder-1.0"]));
  assert.deepEqual(c.$("schedule-effort").options.map(option => option.value), ["high", "max"]);
  await c.ui.save();
  assert.deepEqual(c.calls.find(call => call.path === "schedules" && call.body).body.settings,
    {cwd: "/repo", client: "muse", model: "muse-wonder-1.0", effort: "max", yolo: false});
});

test("unavailable saved model requires a new explicit selection", async t => {
  const c = setup(t); c.setDraft({settings: {cwd: "/repo", model: "removed"}}); await c.ui.open();
  assert.equal(c.$("schedule-model").value, "");
  assert.equal(c.$("schedule-save").disabled, true);
  assert.match(c.$("schedule-error").textContent, /unavailable/);
});

test("lost save response keeps form and stable request ID for safe retry", async t => {
  const c = setup(t); await c.ui.open(); const api = c.ui.api; let fail = true;
  c.ui.api = async (path, body) => { const result = await api(path, body); if (body && fail) throw new Error("Response lost"); return result; };
  await c.ui.save();
  assert.equal(c.$("schedule-dialog").open, true);
  assert.equal(c.$("schedule-message").value, "Run the backfill");
  assert.equal(c.$("schedule-error").textContent, "Response lost");
  fail = false; await c.ui.save();
  const posts = c.calls.filter(call => call.path === "schedules" && call.body);
  assert.equal(posts.length, 2);
  assert.deepEqual(posts[0].body, posts[1].body);
});

test("editing targets the original schedule and carries its version", async t => {
  const c = setup(t);
  await c.ui.open({id: "saved-id", version: 4, message: "Old prompt", run_at: Date.now() / 1000 + 86400,
    settings: {cwd: "/saved", client: "codex", model: "luna", effort: "high", yolo: false}});
  c.$("schedule-message").value = "Edited prompt"; await c.ui.save();
  const post = c.calls.find(call => call.path === "schedules/saved-id");
  assert.equal(post.body.version, 4); assert.equal(post.body.action, "edit");
  assert.equal(post.body.message, "Edited prompt");
});

test("attachments are not silently discarded", async t => {
  const c = setup(t); c.setDraft({settings: {cwd: "/repo"}, images: [{name: "image.png"}]});
  await assert.rejects(c.ui.open(), /Remove the attachments/);
  assert.equal(c.calls.length, 0);
});

test("history offers run now only for missed prompts and preserves review-only outcomes", async t => {
  const c = setup(t), api = c.ui.api;
  const rows = ["missed", "review", "completed"].map((state, i) => ({id: "job-" + i, version: 7, message: state,
    state, run_at: Date.now() / 1000, timezone: "UTC", cwd: "/repo", settings: {model: "luna"}, thread_id: i ? "thread-" + i : null}));
  c.ui.api = async (path, body) => {
    if (path === "schedules" && !body) return {data: rows};
    await api(path, body);
    return {...rows.find(item => path === "schedules/" + item.id), state: "scheduled"};
  };
  await c.ui.showList();
  const cards = c.$("schedule-list").children;
  const buttons = card => card.children.at(-1).children;
  assert.deepEqual(buttons(cards[0]).map(button => button.textContent), ["Edit", "Cancel", "Run now"]);
  assert.deepEqual(buttons(cards[1]).map(button => button.textContent), ["Open thread"]);
  await buttons(cards[0])[2].onclick();
  assert.deepEqual(c.calls.at(-1).body, {action: "run_now", version: 7});
  await buttons(cards[1])[0].onclick(); assert.deepEqual(c.opened, ["thread-1"]);
});

const scheduled = (id, extra = {}) => ({id, version: 1, message: "Continue " + id, state: "scheduled",
  run_at: 1800000000, timezone: "America/Chicago", cwd: "/repo", settings: {model: "luna"}, ...extra});
const textContent = element => [element.textContent || "", ...element.children.map(textContent)].join(" ");
const buttons = card => card.children.at(-1).children;

test("recurring cards expose pause, resume, cancellation and the latest result thread", async t => {
  const c = setup(t), item = scheduled("repeat", {recurrence: {frequency: "daily"}, recurrence_status: "active",
    last_run: {state: "completed", run_at: 1700000000, thread_id: "result-thread"}});
  const active = c.ui.card(item);
  assert.match(textContent(active), /Daily/);
  assert.match(textContent(active), /Last run: Completed/);
  assert.deepEqual(buttons(active).map(button => button.textContent), ["Edit", "Pause", "Cancel", "Open thread"]);
  await buttons(active).find(button => button.textContent === "Pause").onclick();
  assert.deepEqual(c.calls.find(call => call.body).body, {action: "pause", version: 1});
  const paused = c.ui.card({...item, state: "paused", recurrence_status: "paused"});
  assert.deepEqual(buttons(paused).map(button => button.textContent), ["Edit", "Resume", "Cancel", "Open thread"]);
  await buttons(paused).find(button => button.textContent === "Open thread").onclick();
  assert.deepEqual(c.opened, ["result-thread"]);
  assert.match(textContent(c.ui.card({...item, state: "running", recurrence_status: "paused"})), /Pauses after this run/);
  assert.deepEqual(buttons(c.ui.card({...item, state: "review", recurrence_status: "paused"})).map(button => button.textContent), ["Cancel", "Open thread"]);
  assert.equal(repeatLabel({frequency: "interval", minutes: 1}), "Every 1 minute");
});

test("upcoming includes new and existing threads in run order, including waiting and starting prompts", () => {
  const rows = [scheduled("later", {run_at: 1900000000}), scheduled("target", {target_thread_id: "thread-a"}),
    scheduled("waiting", {state: "waiting", run_at: 1700000000, target_thread_id: "thread-a"}),
    scheduled("starting", {state: "starting", run_at: 1750000000}),
    ...["running", "completed", "cancelled", "failed", "missed", "review"].map(state => scheduled(state, {state}))];
  const original = rows.slice();
  assert.deepEqual(upcomingPrompts(rows).map(item => item.id), ["waiting", "starting", "target", "later"]);
  assert.deepEqual(upcomingPrompts(rows, {threadId: "thread-a"}).map(item => item.id), ["waiting", "target"]);
  assert.deepEqual(upcomingPrompts(rows, {matches: item => item.run_at > 1800000000}).map(item => item.id), ["later"]);
  assert.deepEqual(rows, original, "selection never reorders the shared history");
});

test("chat clock opens only its thread's upcoming prompts and clears on thread switch or delivery", async t => {
  const c = setup(t), area = new Element("button"), icon = new Element("svg");
  area.append(icon);
  c.ui.update([scheduled("one", {target_thread_id: "a"}), scheduled("two", {state: "waiting", target_thread_id: "a"}),
    scheduled("elsewhere", {target_thread_id: "b"}), scheduled("new")]);
  const api = c.ui.api;
  c.ui.api = (path, body) => path === "schedules" && !body ? {data: c.ui.items} : api(path, body);
  c.ui.renderThread(area, "a");
  assert.equal(area.hidden, false);
  assert.equal(area.attributes["aria-label"], "2 scheduled prompts");
  assert.match(area.title, /America\/Chicago/);
  assert.deepEqual(area.children, [icon], "the indicator keeps only its icon");
  const retained = area.onclick; c.ui.renderThread(area, "a");
  assert.equal(area.onclick, retained, "polling leaves the indicator unchanged");
  await area.onclick();
  assert.equal(c.$("schedules-dialog").open, true);
  const list = c.$("schedule-list");
  assert.equal(list.children.length, 2);
  assert.match(textContent(list), /Continue one/);
  assert.match(textContent(list), /Waiting for thread/);
  assert.match(textContent(list), /America\/Chicago/);
  assert.doesNotMatch(textContent(list), /elsewhere|Continue new/);
  assert.deepEqual(buttons(list.children[0]).map(button => button.textContent), ["Edit", "Cancel"]);
  assert.equal(c.saved.length, 0, "viewing schedules leaves the composer draft alone");
  c.$("schedules-dialog").close();
  c.ui.renderThread(area, "b");
  assert.equal(area.attributes["aria-label"], "1 scheduled prompt");
  await area.onclick();
  assert.match(textContent(list), /Continue elsewhere/);
  assert.doesNotMatch(textContent(list), /Continue one/);
  await c.$("scheduled-prompts").onclick();
  assert.equal(list.children.length, 4, "the sidebar still opens all schedules");
  c.ui.update(c.ui.items.map(item => ({...item, state: "running"})));
  c.ui.renderThread(area, "b"); assert.equal(area.hidden, true);
  assert.equal(area.onclick, null);
  c.ui.renderThread(area, null); assert.equal(area.hidden, true);
  assert.deepEqual(area.children, [icon]);
});

test("thread schedule details show the empty state when the last prompt is cancelled", async t => {
  const c = setup(t);
  c.ui.api = async () => ({data: [scheduled("one", {target_thread_id: "a"})]});
  await c.ui.showList("a");
  c.ui.accept(scheduled("one", {target_thread_id: "a", state: "cancelled"}));
  assert.match(textContent(c.$("schedule-list")), /No upcoming prompts for this thread/);
  assert.doesNotMatch(textContent(c.$("schedule-list")), /Continue one/);
});

test("Later cards display destination, time, actions, and can open an existing thread", async t => {
  const c = setup(t), area = new Element("section");
  c.ui.update([scheduled("new"), scheduled("existing", {target_thread_id: "a", thread_id: "a", run_at: 1700000000})]);
  c.ui.renderUpcoming(area, c.ui.upcoming());
  const cards = area.children[0].children[1].children;
  assert.match(textContent(cards[0]), /Existing thread/);
  assert.match(textContent(cards[1]), /New thread/);
  assert.match(textContent(cards[1]), /America\/Chicago/);
  await buttons(cards[0]).find(button => button.textContent === "Open thread").onclick();
  assert.deepEqual(c.opened, ["a"]);
  const empty = new Element(); c.ui.renderUpcoming(empty, []); assert.equal(empty.children.length, 0);
});

test("cancellation updates chat and Later immediately and rejects an older in-flight snapshot", async t => {
  const c = setup(t), area = new Element(), item = scheduled("cancel", {target_thread_id: "a"});
  let staleResolve, freshResolve, changes = 0;
  c.ui.onChange = () => { changes++; c.ui.renderThread(area, "a"); };
  c.ui.update([item]);
  c.ui.listThreadId = "a";
  c.$("schedules-dialog").showModal(); c.ui.renderList();
  c.ui.api = (path, body) => body ? Promise.resolve({...item, state: "cancelled", version: 2}) :
    new Promise(resolve => { if (!staleResolve) staleResolve = resolve; else freshResolve = resolve; });
  const stale = c.ui.refresh({background: true});
  const cancelled = buttons(c.$("schedule-list").children[0]).find(button => button.textContent === "Cancel").onclick();
  await Promise.resolve(); await Promise.resolve();
  assert.equal(area.hidden, true);
  assert.deepEqual(c.ui.upcoming(), []);
  staleResolve({data: [item]}); await stale;
  assert.deepEqual(c.ui.upcoming(), [], "old response cannot resurrect the cancelled prompt");
  freshResolve({data: [{...item, state: "cancelled", version: 2}]}); await cancelled;
  assert.equal(changes, 2);
});

test("conversation activity reuses a successful schedule read until its freshness interval expires", async t => {
  const c = setup(t);
  let now = 100000, reads = 0, fail = false;
  t.mock.method(Date, "now", () => now);
  c.ui.api = async () => {
    reads++;
    if (fail) throw new Error("unavailable");
    return {data: []};
  };
  for (let event = 0; event < 100; event++) await c.ui.refresh({background: true});
  assert.equal(reads, 1);
  now += 15000;
  fail = true;
  await assert.rejects(c.ui.refresh({background: true}), /unavailable/);
  fail = false;
  await c.ui.refresh({background: true});
  assert.equal(reads, 3);
  await c.ui.refresh();
  assert.equal(reads, 4, "an explicit schedule change is visible immediately");
  c.$("schedules-dialog").showModal();
  await c.ui.refresh({background: true});
  assert.equal(reads, 5, "the open manager keeps its own polling cadence");
});

test("background reads coalesce, and explicit refreshes supersede old reads", async t => {
  const c = setup(t), reads = [];
  c.ui.api = () => new Promise(resolve => reads.push(resolve));
  const old = c.ui.refresh({background: true}), polling = c.ui.refresh({background: true});
  assert.equal(reads.length, 1);
  const latest = c.ui.refresh();
  reads[1]({data: [scheduled("latest")]}); await latest;
  reads[0]({data: [scheduled("stale")]}); await Promise.all([old, polling]);
  assert.deepEqual(c.ui.upcoming().map(item => item.id), ["latest"]);
});

test("inline action errors are visible through the app error handler", async t => {
  const c = setup(t), errors = [];
  c.ui.onError = error => errors.push(error.message);
  c.ui.api = async () => { throw new Error("Schedule changed; refresh and try again."); };
  const card = c.ui.card(scheduled("conflict"));
  await buttons(card).find(button => button.textContent === "Cancel").onclick();
  assert.deepEqual(errors, ["Schedule changed; refresh and try again."]);
});

test("opening a thread does not suppress its newly visible cancel action while navigation finishes", async t => {
  const c = setup(t), item = scheduled("navigate", {target_thread_id: "a", thread_id: "a"});
  let finish;
  c.ui.openThread = () => new Promise(resolve => { finish = resolve; });
  c.ui.api = async (path, body) => body ? {...item, state: "cancelled"} : {data: [{...item, state: "cancelled"}]};
  c.ui.update([item]);
  const opening = buttons(c.ui.card(item)).find(button => button.textContent === "Open thread").onclick();
  await buttons(c.ui.card(item, {compact: true})).find(button => button.textContent === "Cancel").onclick();
  assert.deepEqual(c.ui.upcoming(), []);
  finish(); await opening;
});

test("Later schedule selection follows workspace and view filters without moving the destination thread", () => {
  const fs = require("node:fs"), vm = require("node:vm");
  const source = fs.readFileSync(require.resolve("../plugins/agent-coord/scripts/agent_coord/web/app.js"), "utf8");
  const thread = {thread_id: "a", workspace_project_id: "repo", cwd: "/repo", title: "Checkout", attention: "now", project_id: "shop", work_phase: "implementation"};
  const rows = [scheduled("existing", {target_thread_id: "a"}), scheduled("new", {settings: {workspace_project_id: "repo"}}), scheduled("elsewhere", {cwd: "/other", settings: {workspace_project_id: "other"}})];
  const controls = {view: {value: "later"}, "phase-filter": {value: ""}, project: {value: ""}, repository: {value: ""}};
  const context = {state: {sessions: [thread], folders: {selected: {id: "repo", cwd: "/repo"}},
    schedules: {upcoming: options => upcomingPrompts(rows, options)}}, $: id => controls[id],
    threadViews: require("../plugins/agent-coord/scripts/agent_coord/web/views.js").threadViews,
    inProject: require("../plugins/agent-coord/scripts/agent_coord/web/folders.js").inProject};
  vm.createContext(context);
  vm.runInContext(source.slice(source.indexOf("function upcomingSchedules("), source.indexOf("function agentThreadTree(")), context);
  const ids = query => Array.from(context.upcomingSchedules(query), item => item.id);
  assert.deepEqual(ids(""), ["existing", "new"]);
  assert.equal(thread.attention, "now", "displaying a prompt never parks its thread");
  assert.deepEqual(ids("checkout"), ["existing"]);
  controls.project.value = "shop"; assert.deepEqual(ids(""), ["existing"]);
  controls.project.value = ""; controls["phase-filter"].value = "implementation";
  assert.deepEqual(ids(""), ["existing"]);
  controls["phase-filter"].value = ""; controls.view.value = "active";
  assert.deepEqual(ids(""), []);
  controls.view.value = "later"; context.state.folders.selected = {id: "other", cwd: "/other"};
  assert.deepEqual(ids(""), ["elsewhere"]);
});

test("hydrate seeds schedules without HTTP reads and live SSE suppresses background polling", async t => {
  const c = setup(t);
  let now = 200000, reads = 0, changes = 0;
  t.mock.method(Date, "now", () => now);
  c.ui.onChange = () => { changes++; };
  c.ui.api = async () => { reads++; return {data: [scheduled("polled")]}; };

  try {
    c.ui.hydrate([scheduled("hydrated", {target_thread_id: "a"})]);
    assert.equal(reads, 0);
    assert.equal(changes, 1);
    assert.deepEqual(c.ui.upcoming({threadId: "a"}).map(item => item.id), ["hydrated"]);

    globalThis.agentCoordEventsConnected = true;
    now += 60000;
    c.$("schedules-dialog").showModal();
    await c.ui.refresh({background: true});
    assert.equal(reads, 0, "SSE-connected windows skip background schedule polling");

    // Explicit refresh (after user mutation or opening manager) still reads immediately.
    await c.ui.refresh();
    assert.equal(reads, 1);
    assert.deepEqual(c.ui.upcoming().map(item => item.id), ["polled"]);
  } finally {
    delete globalThis.agentCoordEventsConnected;
  }
});

const WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday"];
const ALL_DAYS = [...WEEKDAYS, "saturday", "sunday"];

test("interval schedules save selected weekdays and active hours, and restore them for editing", async t => {
  const c = setup(t); await c.ui.open();
  c.$("schedule-repeat").value = "interval";
  c.$("schedule-interval").value = "15";
  c.ui.repeatChanged();
  assert.equal(c.$("schedule-days").hidden, false);
  assert.equal(c.$("schedule-hours").hidden, false);
  assert.equal(c.$("schedule-hours-start").disabled, false);
  for (const day of ["saturday", "sunday"]) c.$("schedule-day-" + day).checked = false;
  c.$("schedule-hours-start").value = "08:00";
  c.$("schedule-hours-end").value = "18:00";
  c.ui.previewTime("en-GB");
  assert.match(c.$("schedule-preview").textContent, /Every 15 minutes · Mon–Fri · 08:00–18:00/);
  await c.ui.save();
  assert.deepEqual(c.calls.find(call => call.path === "schedules" && call.body).body.recurrence,
    {frequency: "interval", minutes: 15, days_of_week: WEEKDAYS, active_hours: {start: "08:00", end: "18:00"}});
  await c.ui.open(scheduled("window", {recurrence: {frequency: "interval", minutes: 30, days_of_week: ["friday"],
    active_hours: {start: "22:00", end: "06:00"}}}));
  assert.deepEqual(ALL_DAYS.filter(day => c.$("schedule-day-" + day).checked), ["friday"]);
  assert.equal(c.$("schedule-hours-start").value, "22:00");
  assert.equal(c.$("schedule-hours-end").value, "06:00");
  await c.ui.open(scheduled("plain", {recurrence: {frequency: "interval", minutes: 30}}));
  assert.deepEqual(ALL_DAYS.filter(day => c.$("schedule-day-" + day).checked), ALL_DAYS);
  assert.equal(c.$("schedule-hours-start").value, "");
});

test("daily schedules offer days without hours; other frequencies offer neither", async t => {
  const c = setup(t); await c.ui.open();
  c.$("schedule-repeat").value = "daily"; c.ui.repeatChanged();
  assert.equal(c.$("schedule-days").hidden, false);
  assert.equal(c.$("schedule-hours").hidden, true);
  c.$("schedule-day-tuesday").checked = false; c.$("schedule-day-thursday").checked = false;
  c.$("schedule-hours-start").value = "08:00"; c.$("schedule-hours-end").value = "09:00";
  assert.deepEqual(c.ui.recurrence(), {frequency: "daily", days_of_week: ["monday", "wednesday", "friday", "saturday", "sunday"]});
  for (const frequency of ["weekdays", "weekly", "monthly", "none"]) {
    c.$("schedule-repeat").value = frequency; c.ui.repeatChanged();
    assert.equal(c.$("schedule-days").hidden, true, frequency);
    assert.equal(c.$("schedule-hours").hidden, true, frequency);
  }
  assert.deepEqual(c.ui.recurrence(), null);
  c.$("schedule-repeat").value = "weekly"; assert.deepEqual(c.ui.recurrence(), {frequency: "weekly"});
});

test("invalid days and active hours are reported inline without saving", async t => {
  const c = setup(t); await c.ui.open();
  c.$("schedule-repeat").value = "interval"; c.ui.repeatChanged();
  for (const day of ALL_DAYS) c.$("schedule-day-" + day).checked = false;
  await c.ui.save();
  assert.match(c.$("schedule-error").textContent, /at least one day/);
  c.$("schedule-day-monday").checked = true;
  c.$("schedule-hours-start").value = "08:00";
  await c.ui.save();
  assert.match(c.$("schedule-error").textContent, /both active-hours times/);
  c.$("schedule-hours-end").value = "08:00";
  await c.ui.save();
  assert.match(c.$("schedule-error").textContent, /different active-hours/);
  assert.equal(c.calls.some(call => call.path === "schedules" && call.body), false);
});

test("an older runtime without window support hides the controls and saves plain recurrences", async t => {
  const c = setup(t); c.ui.supportsWindows = false; await c.ui.open();
  c.$("schedule-repeat").value = "interval"; c.$("schedule-interval").value = "15"; c.ui.repeatChanged();
  assert.equal(c.$("schedule-days").hidden, true);
  assert.equal(c.$("schedule-hours").hidden, true);
  c.$("schedule-day-sunday").checked = false;
  await c.ui.save();
  assert.deepEqual(c.calls.find(call => call.path === "schedules" && call.body).body.recurrence, {frequency: "interval", minutes: 15});
});

test("repeat labels name selected days and hours", () => {
  assert.equal(repeatLabel({frequency: "interval", minutes: 15, days_of_week: WEEKDAYS, active_hours: {start: "08:00", end: "18:00"}}),
    "Every 15 minutes · Mon–Fri · 08:00–18:00");
  assert.equal(repeatLabel({frequency: "daily", days_of_week: ["monday", "wednesday", "friday"]}), "Daily · Mon, Wed, Fri");
  assert.equal(repeatLabel({frequency: "daily", days_of_week: ["saturday", "sunday"]}), "Daily · Sat, Sun");
  assert.equal(daysLabel(["friday", "monday", "tuesday", "wednesday", "thursday"]), "Mon–Fri");
  assert.equal(repeatLabel({frequency: "interval", minutes: 60, active_hours: {start: "22:00", end: "06:00"}}), "Every 60 minutes · 22:00–06:00");
});

test("waiting cards explain what holds the prompt; other states do not show a stale reason", t => {
  const c = setup(t);
  const reason = "A queued message in this conversation is paused for review. Resume or cancel it in the conversation to send this prompt.";
  assert.match(textContent(c.ui.card(scheduled("held", {state: "waiting", target_thread_id: "thread", waiting_reason: reason}))), /paused for review/);
  assert.doesNotMatch(textContent(c.ui.card(scheduled("done", {state: "completed", waiting_reason: reason}))), /paused for review/);
});

test("availability text describes the starting deadline instead of a one-minute allowance", async t => {
  const c = setup(t); await c.ui.open();
  c.$("schedule-repeat").value = "none"; c.ui.repeatChanged();
  assert.match(c.$("schedule-availability").textContent, /up to 12 hours late/);
  c.$("schedule-repeat").value = "interval"; c.ui.repeatChanged();
  assert.match(c.$("schedule-availability").textContent, /within its days and hours/);
});

test("delay instructions separate the runtime requirement and follow recurrence changes on an edit", async t => {
  const {ui, $} = setup(t);
  await ui.open(scheduled("overnight", {target_thread_id: "target", starting_deadline_seconds: 90,
    recurrence: {frequency: "interval", minutes: 45, active_hours: {start: "19:00", end: "07:00"}}}));
  const note = () => $("schedule-availability").textContent;
  for (const frequency of ["interval", "none", "daily", "weekly", "none"]) {
    $("schedule-repeat").value = frequency;
    $("schedule-repeat").onchange();
    const lines = note().split("\n");
    assert.match(lines[0], /up to 90 seconds late/);
    assert.ok(lines.includes("Ribbon Field must be running."));
    assert.equal(note().includes("Run now"), frequency === "none");
    assert.equal(note().includes("skipped"), frequency !== "none");
    assert.equal(note().includes("previous run"), frequency !== "none");
    assert.equal(note().includes("within its days and hours"), frequency === "interval");
    assert.equal(note().includes("on a selected day"), frequency === "daily");
    if (frequency !== "none") assert.match(lines[0], /^One run/);
  }
});

test("a runtime with recurrence but no windows makes no late start promise", async t => {
  const {ui, $} = setup(t);
  ui.supportsWindows = false;
  await ui.open();
  $("schedule-repeat").value = "daily";
  $("schedule-repeat").onchange();
  const note = $("schedule-availability").textContent;
  assert.match(note, /Keep your Mac awake and Ribbon Field running/);
  assert.match(note, /Missed runs are skipped/);
  assert.match(note, /previous run/);
  assert.doesNotMatch(note, /Run now|late|runtime update|days and hours/);
});

test("availability text uses the saved starting deadline and the older backend's policy", async t => {
  const c = setup(t);
  await c.ui.open(scheduled("short", {starting_deadline_seconds: 900}));
  c.$("schedule-repeat").value = "none"; c.ui.repeatChanged();
  assert.match(c.$("schedule-availability").textContent, /up to 15 minutes late/);
  await c.ui.open(scheduled("default", {starting_deadline_seconds: null}));
  assert.match(c.$("schedule-availability").textContent, /up to 12 hours late/);
  c.ui.supportsWindows = false; c.ui.repeatChanged();
  assert.match(c.$("schedule-availability").textContent, /Missed prompts wait for you to choose Run now/);
  assert.equal(durationLabel(3600), "1 hour");
  assert.equal(durationLabel(90), "90 seconds");
  assert.equal(durationLabel(120), "2 minutes");
});

test("schedule editor resolves only the saved target and displays literal titles or the original ID", async t => {
  const {ui, $} = setup(t);
  const title = "Reports <b>Q4</b> & **status**";
  const lookups = [];
  ui.getThread = id => {
    lookups.push(id);
    return id === "saved" ? {title} : null;
  };
  for (const id of ["saved", "missing"]) {
    await ui.open(scheduled("edit", {target_thread_id: id}));
    assert.ok($("schedule-destination").textContent.endsWith(id === "saved" ? title : id));
    assert.equal($("schedule-workspace").disabled, true);
    $("schedule-dialog").close();
  }
  await ui.open();
  assert.deepEqual(lookups, ["saved", "missing"]);
  assert.match($("schedule-destination").textContent, /new thread/);
  assert.equal($("schedule-workspace").disabled, false);
});

test("schedule preview retains the first run zone and identifies an overnight window", async t => {
  const {ui, $} = setup(t);
  await ui.open(scheduled("night", {target_thread_id: "target", timezone: "America/New_York",
    run_at: Date.parse("2035-01-10T02:30Z") / 1000,
    recurrence: {frequency: "interval", minutes: 45, active_hours: {start: "19:00", end: "07:00"}}}));
  ui.previewTime("en-GB");
  assert.match($("schedule-preview").textContent, /21:30.*America\/New_York\s+Every 45 minutes · 19:00–07:00 overnight/);
  $("schedule-hours-end").value = "";
  ui.previewTime();
  assert.match($("schedule-preview").textContent, /both active-hours/);
  $("schedule-repeat").value = "none";
  ui.repeatChanged();
  assert.doesNotMatch($("schedule-preview").textContent, /overnight|invalid/i);
  assert.match($("schedule-preview").textContent, /Once.*America\/New_York/);
});

test("interval confirmation localizes the first instant and keeps wall minutes across New York clock changes", async t => {
  const {ui, $} = setup(t);
  const zone = "America/New_York";
  for (const [instant, start, end, us, gb] of [
    ["2035-03-11T06:59Z", "00:00", "12:00",
      ["Mar 11, 2035, 1:59 AM", "12:00 AM–12:00 PM"], ["11 Mar 2035, 01:59", "00:00–12:00"]],
    ["2035-03-11T07:05Z", "02:15", "17:09",
      ["Mar 11, 2035, 3:05 AM", "2:15 AM–5:09 PM"], ["11 Mar 2035, 03:05", "02:15–17:09"]],
    ["2035-03-11T16:00Z", "12:00", "00:00",
      ["Mar 11, 2035, 12:00 PM", "12:00 PM–12:00 AM overnight"], ["11 Mar 2035, 12:00", "12:00–00:00 overnight"]],
    ["2035-11-04T04:00Z", "19:17", "01:35",
      ["Nov 4, 2035, 12:00 AM", "7:17 PM–1:35 AM overnight"], ["4 Nov 2035, 00:00", "19:17–01:35 overnight"]],
    ["2035-11-04T07:01Z", "01:35", "02:17",
      ["Nov 4, 2035, 2:01 AM", "1:35 AM–2:17 AM"], ["4 Nov 2035, 02:01", "01:35–02:17"]],
  ]) {
    const recurrence = {frequency: "interval", minutes: 45, active_hours: {start, end}};
    const run_at = Date.parse(instant) / 1000;
    await ui.open(scheduled("clock", {target_thread_id: "target", timezone: zone, run_at, recurrence}));
    for (const [locale, [first, hours]] of [["en-US", us], ["en-GB", gb]]) {
      ui.previewTime(locale);
      // ICU versions differ in the space preceding AM and PM.
      assert.equal($("schedule-preview").textContent.replace(/[\u00a0\u202f]/g, " "),
        `First run · ${first} · ${zone}\nEvery 45 minutes · ${hours}`);
    }
    assert.equal(scheduledTime($("schedule-time").value, 0, zone), run_at);
    assert.deepEqual(ui.recurrence().active_hours, {start, end});
    assert.equal(repeatLabel(recurrence), `Every 45 minutes · ${start}–${end}`);
    $("schedule-dialog").close();
  }
});

let webkit;
try { ({webkit} = require("../demo/node_modules/playwright")); } catch { /* Optional browser dependency. */ }

async function scheduleEditorPage(t) {
  const {readFileSync} = require("node:fs");
  const {resolve} = require("node:path");
  const web = resolve(__dirname, "../plugins/agent-coord/scripts/agent_coord/web");
  const browser = await webkit.launch();
  t.after(() => browser.close());
  const page = await browser.newPage({viewport: {width: 1120, height: 800}});
  const markup = readFileSync(resolve(web, "index.html"), "utf8");
  await page.setContent(markup.slice(markup.indexOf('<dialog id="schedule-dialog"'), markup.indexOf('<dialog id="schedules-dialog"')));
  await page.addStyleTag({path: resolve(web, "dist/app.css")});
  return page;
}

test("desktop interval prompt uses spare height without moving the footer", {skip: !webkit}, async t => {
  const page = await scheduleEditorPage(t);
  await page.evaluate(() => {
    const field = id => document.getElementById("schedule-" + id);
    for (const id of ["workspace-field", "settings", "permissions"]) field(id).hidden = true;
    for (const id of ["days", "hours", "interval-field"]) field(id).hidden = false;
    field("repeat").value = "interval";
    field("destination").textContent = "Existing thread";
    field("delivery").textContent = "Send to this thread";
    field("message").value = "A line of text\n".repeat(40);
    field("dialog").showModal();
  });
  const measure = height => page.evaluate(height => {
    const prompt = document.getElementById("schedule-message");
    prompt.style.height = height;
    prompt.style.alignSelf = height === "auto" ? "start" : "";
    const body = document.querySelector(".schedule-form-body");
    return {
      height: prompt.getBoundingClientRect().height,
      footer: document.getElementById("schedule-save").getBoundingClientRect().top,
      overflow: body.scrollHeight - body.clientHeight,
      lines: Math.floor((prompt.clientHeight - 2 * parseFloat(getComputedStyle(prompt).paddingTop)) /
        parseFloat(getComputedStyle(prompt).lineHeight)),
    };
  }, height);
  const compact = await measure("auto");
  const expanded = await measure("");
  assert.ok(expanded.height >= 200 && expanded.height <= 220);
  assert.ok(expanded.lines >= compact.lines + 3);
  assert.equal(expanded.footer, compact.footer);
  assert.equal(expanded.overflow, 0);
  assert.equal((await measure("156px")).height, 156);
  await page.setViewportSize({width: 1120, height: 510});
  assert.equal((await measure("")).height, compact.height);
  await page.setViewportSize({width: 1120, height: 800});
  await page.locator("#schedule-hours").evaluate(node => { node.hidden = true; });
  assert.equal((await measure("")).height, compact.height);
});

test("desktop new thread gives the prompt more room while reserving a full weekday row", {skip: !webkit}, async t => {
  const page = await scheduleEditorPage(t);
  const measure = (existing, days) => page.evaluate(({existing, days}) => {
    const field = id => document.getElementById("schedule-" + id);
    const width = node => node.getBoundingClientRect().width;
    for (const id of ["workspace-field", "settings", "permissions"]) field(id).hidden = existing;
    field("days").hidden = !days;
    if (!field("dialog").open) field("dialog").showModal();
    return {
      prompt: width(field("message")), timing: width(field("time")), dialog: width(field("dialog")),
      targets: Array.from(field("days").querySelectorAll("label"), label => {
        const {width, height, top} = label.getBoundingClientRect();
        return {width, height, top};
      }),
    };
  }, {existing, days});
  const existing = await measure(true, false);
  const once = await measure(false, false);
  assert.ok(once.prompt > existing.prompt && once.prompt > once.timing);
  assert.equal(once.dialog, existing.dialog);
  for (const width of [1120, 800]) {
    await page.setViewportSize({width, height: 800});
    const initial = await measure(false, false);
    const recurring = await measure(false, true);
    assert.equal(recurring.targets.length, 7);
    assert.ok(recurring.targets.every(day => day.width >= 44 && day.height >= 44 && day.top === recurring.targets[0].top));
    assert.equal((await measure(false, false)).prompt, initial.prompt);
  }
  await page.setViewportSize({width: 390, height: 844});
  const phone = await measure(false, false);
  assert.equal(phone.prompt, phone.timing);
});

test("desktop interval prompt keeps the active selection edge visible through resize", {skip: !webkit}, async t => {
  const page = await scheduleEditorPage(t);
  await page.addScriptTag({path: require.resolve("../plugins/agent-coord/scripts/agent_coord/web/schedules.js")});
  await page.evaluate(() => {
    const field = id => document.getElementById("schedule-" + id);
    for (const id of ["workspace-field", "settings", "permissions"]) field(id).hidden = true;
    for (const id of ["days", "hours", "interval-field"]) field(id).hidden = false;
    field("repeat").value = "interval";
    ScheduledPromptsUI.prototype.trackEditorFocus.call({
      document, targetThread: "existing", $: id => document.getElementById(id),
    });
    field("dialog").showModal();
    field("message").value = "Line of text\n".repeat(35);
    field("message").focus();
  });
  const prompt = page.locator("#schedule-message");
  const measure = () => prompt.evaluate(async input => {
    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    const style = getComputedStyle(input);
    const row = parseFloat(style.lineHeight);
    const top = parseFloat(style.paddingTop) + 6 * row - input.scrollTop;
    return {
      visible: top >= -1 && top + row <= input.clientHeight + 1,
      selection: [input.selectionStart, input.selectionEnd, input.selectionDirection],
      focus: document.activeElement === input, scroll: input.scrollTop,
    };
  });
  for (const direction of ["forward", "backward"]) {
    await prompt.evaluate((input, direction) => {
      const edge = input.value.indexOf("Line", 6 * "Line of text\n".length) + 1;
      if (direction === "backward") input.setSelectionRange(edge, edge + 150, direction);
      else input.setSelectionRange(0, edge, direction);
      input.scrollTop = 0;
    }, direction);
    const before = await measure();
    assert.ok(before.visible);
    for (const height of [535, 800]) {
      await page.setViewportSize({width: 1120, height});
      const after = await measure();
      assert.ok(after.focus && after.visible);
      assert.deepEqual(after.selection, before.selection);
    }
  }
  await prompt.evaluate(input => { input.scrollTop = 300; });
  const away = await measure();
  assert.equal(away.visible, false);
  await page.setViewportSize({width: 1120, height: 535});
  assert.equal((await measure()).scroll, away.scroll);
});

test("active hours identify only the fields that need correction and clear on recovery", async t => {
  const {ui, $, calls} = setup(t);
  await ui.open();
  const repeat = $("schedule-repeat"), hint = $("schedule-hours-guidance");
  const fields = [$("schedule-hours-start"), $("schedule-hours-end")];
  const expectInvalid = (...invalid) => {
    assert.equal(hint.hidden, !invalid.length);
    fields.forEach((field, i) => {
      assert.equal(field.attributes["aria-invalid"], invalid.includes(i) ? "true" : undefined);
      assert.equal(field.attributes["aria-describedby"], invalid.includes(i) ? "schedule-hours-guidance" : undefined);
    });
  };
  repeat.value = "interval";
  repeat.onchange();
  fields[0].value = "18:00";
  fields[0].oninput();
  expectInvalid(1);
  assert.match(hint.textContent, /end time/);
  await ui.save();
  assert.match($("schedule-error").textContent, /both/);
  assert.equal($("schedule-preview").textContent, "Invalid schedule");
  fields[1].value = "18:00";
  fields[1].oninput();
  expectInvalid(0, 1);
  assert.ok($("schedule-error").hidden);
  fields[0].value = "";
  fields[0].oninput();
  expectInvalid(0);
  assert.match(hint.textContent, /start time/);
  repeat.value = "daily";
  repeat.onchange();
  expectInvalid();
  repeat.value = "interval";
  repeat.onchange();
  expectInvalid(0);
  fields[0].value = "23:00";
  fields[0].oninput();
  expectInvalid();
  assert.match($("schedule-preview").textContent, /overnight/);
  assert.equal(calls.some(call => call.path === "schedules" && call.body), false);
  for (const frequency of ["daily", "interval", "weekly"]) {
    repeat.value = frequency;
    repeat.onchange();
    assert.match($("schedule-availability").textContent, /^One run can start up to .*late\.[\s\S]*Other missed runs are skipped\./);
  }
});

test("desktop interval prompt and phone run settings maintain reading order on rotation", {skip: !webkit}, async t => {
  const page = await scheduleEditorPage(t);
  await page.addScriptTag({path: require.resolve("../plugins/agent-coord/scripts/agent_coord/web/schedules.js")});
  await page.evaluate(() => {
    const field = id => document.getElementById("schedule-" + id);
    ScheduledPromptsUI.prototype.trackEditorFocus.call({document, $: id => document.getElementById(id)});
    field("dialog").showModal();
    field("model").add(new Option("Model", "model"));
    field("effort").add(new Option("High", "high"));
    field("full-access").checked = true;
    field("effort").focus();
  });
  for (const width of [320, 820, 390]) {
    await page.setViewportSize({width, height: 568});
    await page.waitForFunction(compact => {
      const model = document.querySelector("#schedule-model"), time = document.querySelector("#schedule-time");
      return Boolean(time.compareDocumentPosition(model) & Node.DOCUMENT_POSITION_FOLLOWING) === compact;
    }, width < 800);
    assert.equal(await page.evaluate(() => document.activeElement.id), "schedule-effort");
    assert.equal(await page.locator("#schedule-model").inputValue(), "model");
    assert.equal(await page.locator("#schedule-effort").inputValue(), "high");
    assert.ok(await page.locator("#schedule-full-access").isChecked());
    assert.ok(await page.locator("#schedule-permissions").isVisible());
  }
});
