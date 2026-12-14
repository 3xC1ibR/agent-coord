"use strict";
// Stoic wakes render as system rows, compactions show their summary once, and a
// thread can fold its background activity so the user's own messages and the
// agent's replies stand out.
const {test} = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const WEB = "../plugins/agent-coord/scripts/agent_coord/web/";
const BackgroundActivity = require(WEB + "background-activity.js");
const AgentMessages = require(WEB + "agent-messages.js");
const TurnWork = require(WEB + "turn-work.js");
const {render} = require(WEB + "markdown.js");
const {ResponseActions} = require(WEB + "response-actions.js");
const APP_SOURCE = fs.readFileSync(require.resolve(WEB + "app.js"), "utf8");

const TASK_WAKE = "Stoic execution context (immutable occurrence):\n" +
  JSON.stringify({occurrence_id: "0f8d2c1e-reminder", run_id: "9b1f-run", scheduled_at: "2026-12-14T21:40:00+00:00",
    source: "task", source_id: "4c2e-task"}) + "\n\nInstructions:\n" +
  "A Stoic task reminder fired for the chief-of-staff role.\n\nTask ID: 4c2e-task\nTitle: Renew the passport\n" +
  "Status: open\nDue: 2026-12-20T17:00:00+00:00\nReminder: 2026-12-14T21:40:00+00:00\nProject ID: 77aa-project\n\n" +
  "Description:\nBook the appointment.\n\nInstructions:\nDecide whether to act on it now.";
const JOB_WAKE = "Stoic execution context (immutable occurrence):\n" +
  JSON.stringify({occurrence_id: "o", run_id: "r", scheduled_at: "2026-12-14T15:00:00Z", source: "job", source_id: "j"}) +
  "\n\nInstructions:\nSummarize today's calendar for the user.\nKeep it short.";
const DELIVERY = "[Automatic Agent Coord message delivery — not a human message]\n" +
  "Handle the coordination messages supplied here. If their bodies are missing, retrieve them with agent-coord inbox --unread.\n" +
  JSON.stringify({id: 41, sender_name: "Marshall", classification: "informational", body: "Status?"});
const SCHEDULED = "Check the overnight build.\n\n[Automatic Agent Coord scheduled prompt — not a human message]";
const userItem = (text, id = "u") => ({id, type: "userMessage", content: [{type: "text", text}]});
const automatic = (item, turn) => AgentMessages.automaticPrompt(item, turn);
const label = prompt => AgentMessages.rowLabel(prompt, () => null);

test("a Stoic task reminder parses into a titled wake with local times and no record IDs", () => {
  const wake = BackgroundActivity.stoicWake(TASK_WAKE);
  assert.equal(wake.label, "Stoic task reminder");
  assert.equal(wake.title, "Renew the passport");
  assert.equal(wake.role, "chief-of-staff");
  assert.doesNotMatch(wake.instructions, /4c2e-task|77aa-project|Task ID|Project ID/);
  assert.match(wake.instructions, /Book the appointment/);
  const meta = Object.fromEntries(BackgroundActivity.stoicMeta(wake));
  assert.equal(meta.Scheduled, new Date("2026-12-14T21:40:00Z").toLocaleString([], {month: "short", day: "numeric", hour: "numeric", minute: "2-digit"}));
  assert.equal(meta.Status, "open");
  assert.equal(meta.Role, "chief-of-staff");
  const job = BackgroundActivity.stoicWake(JOB_WAKE);
  assert.equal(job.label, "Stoic scheduled job");
  assert.equal(job.title, "Summarize today's calendar for the user.");
  assert.equal(BackgroundActivity.stoicWake("Please summarize the Stoic execution context"), null);
  assert.equal(BackgroundActivity.stoicWake("Stoic execution context (immutable occurrence):\n{broken").label, "Stoic event",
    "a malformed context still renders as a Stoic wake rather than the user's words");
});

test("a Stoic wake is a system row whose readable details omit the raw context", () => {
  const prompt = AgentMessages.automaticPrompt(userItem(TASK_WAKE));
  assert.equal(prompt.kind, "stoic");
  assert.deepEqual(AgentMessages.rowLabel(prompt), {title: "Stoic task reminder", detail: "Renew the passport"});
  const nodes = [];
  const element = tag => {
    const self = {tag, children: [], dataset: {}, style: {}, isConnected: true, append(...items) { self.children.push(...items); },
      setAttribute(key, value) { self[key] = value; }, addEventListener() {}};
    nodes.push(self);
    return self;
  };
  const row = AgentMessages.promptRow({createElement: element}, prompt);
  assert.equal(row.dataset.kind, "stoic");
  const icon = nodes.find(node => String(node.className).includes("background-icon"));
  assert.equal(icon.dataset.kind, "stoic");
  const exact = nodes.find(node => node.tag === "pre");
  assert.equal(exact.textContent, TASK_WAKE, "the exact prompt stays in its closed disclosure");
  const readable = nodes.filter(node => node !== exact && typeof node.textContent === "string").map(node => node.textContent).join("\n");
  assert.doesNotMatch(readable, /run_id|9b1f-run|occurrence_id|4c2e-task/);
  assert.match(readable, /Renew the passport/);
});

test("a prompt the server marked as external work is not shown as the user's words", () => {
  const item = userItem("Reconcile the invoices.");
  const turn = {id: "t", turnOrigin: "external_work", items: [item]};
  assert.equal(AgentMessages.automaticPrompt(item, turn).kind, "external");
  assert.equal(AgentMessages.automaticPrompt(item, {id: "t", items: [item]}), null);
  const steer = userItem("Also check December.", "steer");
  assert.equal(AgentMessages.automaticPrompt(steer, {...turn, items: [item, steer]}), null, "a later steer is the user's own");
});

test("a scheduled prompt is a system row with the user's scheduled words, not a live user bubble", () => {
  const prompt = AgentMessages.automaticPrompt(userItem(SCHEDULED));
  assert.equal(prompt.kind, "schedule");
  assert.deepEqual(AgentMessages.rowLabel(prompt), {title: "Scheduled prompt", detail: "Check the overnight build."});
  const nodes = [];
  const element = tag => {
    const self = {tag, children: [], dataset: {}, style: {}, isConnected: true, append(...items) { self.children.push(...items); },
      setAttribute(key, value) { self[key] = value; }, addEventListener() {}};
    nodes.push(self);
    return self;
  };
  AgentMessages.promptRow({createElement: element}, prompt);
  assert.equal(nodes.find(node => String(node.className).includes("background-icon")).dataset.kind, "schedule");
  const body = nodes.find(node => node.className === "agent-coord-body plain");
  assert.equal(body.textContent, "Check the overnight build.", "the readable body omits the delivery label");
  assert.equal(AgentMessages.automaticPrompt(userItem("Check the overnight build.")), null);
});

test("background turns are classified by origin, envelope, compaction and silence; human turns are not", () => {
  const describe = turn => BackgroundActivity.describeTurn(turn, {automatic, label});
  assert.equal(describe({items: [userItem("Fix the login bug"), {type: "agentMessage", text: "Done"}]}), null);
  assert.deepEqual(describe({items: [userItem(TASK_WAKE)], silentCompletion: true}),
    {kind: "stoic", title: "Stoic task reminder", detail: "Renew the passport", silent: true});
  assert.equal(describe({items: [userItem(DELIVERY)]}).kind, "coordination");
  assert.equal(describe({items: [userItem(DELIVERY)]}).title, "Agent Coord message from Marshall");
  assert.deepEqual(describe({items: [userItem(SCHEDULED)]}),
    {kind: "schedule", title: "Scheduled prompt", detail: "Check the overnight build.", silent: false});
  assert.equal(describe({trigger: {kind: "contextCompaction"}, items: [userItem("/compact"), {type: "contextCompaction"}]}).kind, "compaction");
  assert.equal(describe({turnOrigin: "coordination", items: [userItem("Check and handle your unread agent-coord messages.")]}).kind, "coordination");
});

test("consecutive background nodes form one run that names a single event or counts several", () => {
  const stoic = {key: "a", kind: "stoic", title: "Stoic task reminder", detail: "Renew", silent: true};
  const message = {key: "b", kind: "coordination", title: "Message from Rook", detail: "", silent: false};
  const runs = BackgroundActivity.runs(["s1", "s2", "reply", "m1"], node => ({s1: stoic, s2: stoic, m1: message})[node]);
  assert.deepEqual(runs.map(run => run.node || run.members.map(member => member.node)), [["s1", "s2"], "reply", ["m1"]]);
  assert.deepEqual(BackgroundActivity.runSummary(runs[0].members),
    {kind: "stoic", title: "Stoic task reminder", detail: "Renew · Silent", count: 1, silent: true});
  const several = BackgroundActivity.runSummary([{description: stoic}, {description: message}, {description: {...message, key: "c"}}]);
  assert.equal(several.title, "3 background events");
  assert.equal(several.detail, "1 Stoic wake · 2 messages");
  assert.equal(several.kind, "mixed");
});

test("a compaction shows its token count once and its summary only when expanded", () => {
  const make = (tag, text, className) => ({tag, textContent: text, className});
  const item = {type: "contextCompaction", detail: "Antigravity reported 812,345 context tokens.",
    summary: "# Resuming from a compaction\n\n- Shipped the release"};
  assert.equal(TurnWork.presentation(item).preview, "812,345 context tokens");
  const [body] = TurnWork.workBody(make, item, TurnWork.itemText(item), render);
  assert.equal(body.className, "compaction-summary text markdown");
  assert.match(body.innerHTML, /<h1[^>]*>Resuming from a compaction<\/h1>/);
  assert.doesNotMatch(body.innerHTML, /context tokens/, "the count is not repeated in the body");
  const bare = TurnWork.workBody(make, {type: "contextCompaction", detail: "Antigravity reported 9 context tokens."});
  assert.deepEqual(bare.map(node => node.textContent), ["Earlier context is summarized so the conversation can continue."]);
  assert.deepEqual(TurnWork.workBody(make, {type: "contextCompaction"}), []);
});

// The timeline renderer with a small element model, as in test_web_message_copy.js.
function element(tag, text, className = "") {
  const classes = () => String(self.className || "").split(" ").filter(Boolean);
  const self = {tag, textContent: text, className, dataset: {}, childNodes: [], attributes: {}, parent: null, style: {},
    classList: {contains: name => classes().includes(name)},
    append(...children) { for (const child of children) { if (typeof child === "object") child.parent = self; self.childNodes.push(child); } },
    replaceChildren(...children) {
      self.childNodes = [];
      for (const child of children.length === 1 && children[0]?.tag === "fragment" ? children[0].childNodes : children) self.append(child);
    },
    setAttribute(name, value) { self.attributes[name] = String(value); },
    getAttribute(name) { return self.attributes[name] ?? null; },
    addEventListener() {},
    querySelector() { return null; },
    querySelectorAll() { return []; },
    get outerHTML() { return JSON.stringify([tag, self.textContent, self.className, self.dateTime]); },
    scrollHeight: 100, scrollTop: 0, clientHeight: 100};
  return self;
}
const fakeDocument = {createElement: tag => element(tag), createElementNS: (_, tag) => element(tag),
  createDocumentFragment: () => element("fragment")};
const describeNode = node => node.tag === "details" && node.className === "background-activity"
  ? "background:" + node.childNodes[0].childNodes.filter(child => child.className === "background-activity-title")[0].textContent
  : node.tag === "article" ? node.className + ":" + String(node.childNodes[0]?.textContent || node.childNodes[0]?.innerHTML || "").trim() : node.className || node.tag;

function renderTimeline(turns, collapse) {
  const timeline = element("div"), entry = {};
  const context = {state: {selected: "thread", detail: {thread: {turns}, work_thread: {collapse_background_activity: collapse}}},
    $: () => timeline, node: element, document: fakeDocument, messageMarkdown: {render}, conversationEntry: () => entry,
    ResponseActions: {messageCopy: ResponseActions.messageCopy, enhance: ResponseActions.enhance, buffer: ResponseActions.buffer,
      commit: (container, buffer) => container.replaceChildren(...buffer.childNodes)},
    ThreadMentions: {displayMessage: text => ({text, refs: []})}, Intl, Date, sessionStorage: {setItem() {}}};
  context.globalThis = context;
  vm.createContext(context);
  for (const name of ["turn-work.js", "background-activity.js", "agent-messages.js"])
    vm.runInContext(fs.readFileSync(require.resolve(WEB + name), "utf8"), context);
  vm.runInContext(APP_SOURCE.slice(APP_SOURCE.indexOf("function itemText("), APP_SOURCE.indexOf("function requestButton(")), context);
  vm.runInContext("renderTimeline()", context);
  return timeline.childNodes;
}

const done = (id, items, extra = {}) => ({id, status: "completed", items, ...extra});
const turns = () => [
  done("human", [userItem("Fix the login bug", "h-u"), {id: "h-a", type: "agentMessage", text: "Fixed and tested."}]),
  done("stoic", [userItem(TASK_WAKE, "s-u"), {id: "s-t", type: "commandExecution", command: "tasks.py touch", status: "completed"},
    {id: "s-a", type: "agentMessage", text: "Held the reminder."}], {turnOrigin: "external_work", silentCompletion: true}),
  done("delivery", [userItem(DELIVERY, "d-u"), {id: "d-a", type: "agentMessage", text: "The release shipped; your review is needed."}],
    {turnOrigin: "coordination"}),
  done("compact", [userItem("/compact", "c-u"), {id: "c-c", type: "contextCompaction", detail: "Antigravity reported 5,000 context tokens.",
    summary: "Summary body"}], {trigger: {kind: "contextCompaction"}}),
];

test("with background activity collapsed, only the user's messages and the agent's replies to the user stand out", () => {
  const shown = renderTimeline(turns(), true).map(describeNode);
  assert.deepEqual(shown, [
    "message user:Fix the login bug",
    "message agent:<p>Fixed and tested.</p>",
    "background:2 background events",
    "message agent:<p>The release shipped; your review is needed.</p>",
    "background:Conversation compaction",
  ]);
  const [stack] = renderTimeline(turns(), true).filter(node => node.className === "background-activity");
  assert.equal(stack.dataset.kind, "mixed");
  const inside = stack.childNodes.slice(1);
  assert.ok(inside.some(node => node.className === "agent-coord-row" && node.dataset.kind === "stoic"), "the Stoic row folds in");
  assert.ok(inside.some(node => describeNode(node) === "message agent:<p>Held the reminder.</p>"), "a silent reply folds in");
  assert.ok(inside.some(node => node.className === "agent-coord-row" && node.dataset.kind === "delivery"), "the delivery's prompt folds in");
});

test("with background activity shown, turns render in full and the Stoic wake is still a system row", () => {
  const shown = renderTimeline(turns(), false);
  assert.equal(shown.filter(node => node.className === "background-activity").length, 0);
  assert.ok(shown.some(node => node.className === "agent-coord-row" && node.dataset.kind === "stoic"));
  assert.ok(!shown.some(node => node.tag === "article" && String(node.childNodes[0]?.textContent).includes("immutable occurrence")),
    "the wake is never a user bubble");
  assert.ok(shown.some(node => describeNode(node) === "message agent:<p>Held the reminder.</p>"));
});
