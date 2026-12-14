"use strict";
/*
 * Background activity in a conversation: turns no person started (Stoic wakes,
 * Agent Coord deliveries and scheduled prompts), compactions, and turns their
 * agent finished silently. Each conversation can fold that activity into quiet
 * rows (the thread's collapse_background_activity setting), so only the user's
 * own messages and the agent's replies to the user stand out.
 *
 * The server marks turns with turnOrigin and silentCompletion. Prompt text is
 * recognized as well, so saved history renders the same way.
 */
(() => {
  const STOIC_PREFIX = "Stoic execution context (immutable occurrence):";
  const STOIC_INSTRUCTIONS = "\n\nInstructions:\n";
  const STOIC_TASK = /^A Stoic task reminder fired for the (.+?) role\.$/;
  const SCHEDULED_LABEL = "[Automatic Agent Coord scheduled prompt — not a human message]";
  const STOIC_SOURCES = {task: "Stoic task reminder", job: "Stoic scheduled job", review: "Stoic review"};
  // Task reminder fields shown as metadata, so the instructions omit them (and the record IDs).
  const STOIC_FIELDS = new Set(["Task ID", "Project ID", "Title", "Status", "Due", "Reminder"]);
  const KIND_NAMES = {stoic: ["Stoic wake", "Stoic wakes"], coordination: ["message", "messages"],
    schedule: ["scheduled prompt", "scheduled prompts"], compaction: ["compaction", "compactions"],
    external: ["external assignment", "external assignments"], silent: ["silent turn", "silent turns"]};

  const promptText = item => (item?.content || []).map(part => part?.text || "").join("\n");
  const firstLine = text => (String(text || "").split("\n").find(line => line.trim()) || "").trim();
  const clip = (text, length = 80) => text.length > length ? text.slice(0, length - 1).trimEnd() + "…" : text;

  function localTime(value) {
    if (typeof value !== "string" || !value) return null;
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return null;
    return date.toLocaleString([], {month: "short", day: "numeric", hour: "numeric", minute: "2-digit"});
  }

  /* Parse a Stoic execution wake: {source, label, title, role, fields, instructions, context}, or null. */
  function stoicWake(text) {
    const raw = String(text || "").trim();
    let context = {}, instructions;
    if (raw.startsWith(STOIC_PREFIX)) {
      const rest = raw.slice(STOIC_PREFIX.length).replace(/^[ \t]*\n/, "");
      const split = rest.indexOf(STOIC_INSTRUCTIONS);
      try {
        const parsed = JSON.parse((split >= 0 ? rest.slice(0, split) : rest).trim());
        if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) context = parsed;
      } catch { /* A malformed context still marks a Stoic wake; the exact prompt stays available. */ }
      instructions = split >= 0 ? rest.slice(split + STOIC_INSTRUCTIONS.length) : "";
    } else if (STOIC_TASK.test(firstLine(raw))) instructions = raw;
    else return null;
    const lines = instructions.split("\n");
    const task = firstLine(instructions).match(STOIC_TASK);
    const fields = {};
    for (const line of lines) {
      const match = line.match(/^([A-Z][A-Za-z ]{1,20}): (.+)$/);
      if (match && STOIC_FIELDS.has(match[1]) && !(match[1] in fields)) fields[match[1]] = match[2].trim();
    }
    const source = typeof context.source === "string" ? context.source : task ? "task" : null;
    const title = task ? fields.Title || "" : firstLine(instructions);
    const body = task ? lines.filter(line => {
      const name = line.match(/^([A-Z][A-Za-z ]{1,20}): /)?.[1];
      return !(name && STOIC_FIELDS.has(name));
    }).join("\n").replace(/\n{3,}/g, "\n\n").trim() : instructions.trim();
    return {source, label: STOIC_SOURCES[source] || "Stoic event", title: clip(title), role: task?.[1] || null,
      fields, scheduledAt: typeof context.scheduled_at === "string" ? context.scheduled_at : null,
      instructions: body, context};
  }

  /* Readable metadata lines for a Stoic wake, in local time and without record IDs. */
  function stoicMeta(wake) {
    const rows = [];
    const scheduled = localTime(wake.scheduledAt) || localTime(wake.fields.Reminder);
    if (scheduled) rows.push(["Scheduled", scheduled]);
    if (wake.role) rows.push(["Role", wake.role]);
    if (wake.fields.Status) rows.push(["Status", wake.fields.Status]);
    if (wake.fields.Due && wake.fields.Due !== "none") rows.push(["Due", localTime(wake.fields.Due) || wake.fields.Due]);
    return rows;
  }

  function isCompaction(turn) {
    if (turn?.trigger?.kind === "contextCompaction") return true;
    const items = (turn?.items || []).filter(item => item.type !== "userMessage");
    return items.length > 0 && items.every(item => item.type === "contextCompaction");
  }

  /*
   * Describe a background turn: {kind, title, detail, silent}, or null for a
   * turn a person started. `automatic` recognizes Agent Coord prompts and
   * `label` names them (AgentMessages.automaticPrompt and rowLabel).
   */
  function describeTurn(turn, {automatic = null, label = null} = {}) {
    if (!turn) return null;
    const silent = turn.silentCompletion === true;
    const trigger = (turn.items || []).find(item => item.type === "userMessage");
    const text = trigger ? promptText(trigger) : "";
    const prompt = trigger && automatic ? automatic(trigger, turn) : null;
    let result = null;
    if (isCompaction(turn)) {
      const compaction = (turn.items || []).find(item => item.type === "contextCompaction");
      result = {kind: "compaction", title: "Conversation compaction", detail: compaction?.detail || ""};
    } else if (prompt?.kind === "stoic" || (trigger && stoicWake(text))) {
      const wake = prompt?.stoic || stoicWake(text);
      result = {kind: "stoic", title: wake.label, detail: wake.title};
    } else if (turn.turnOrigin === "schedule" || text.trim().endsWith(SCHEDULED_LABEL)) {
      const words = text.trim().slice(0, text.trim().endsWith(SCHEDULED_LABEL) ? -SCHEDULED_LABEL.length : undefined);
      result = {kind: "schedule", title: "Scheduled prompt", detail: clip(firstLine(words))};
    } else if (prompt) {
      const named = label ? label(prompt) : {title: prompt.title || "Agent Coord prompt", detail: ""};
      result = {kind: prompt.kind === "external" ? "external" : "coordination", title: named.title, detail: named.detail || ""};
    } else if (turn.turnOrigin === "external_work") {
      result = {kind: "external", title: "External assignment", detail: clip(firstLine(text))};
    } else if (["coordination", "dispatch"].includes(turn.turnOrigin)) {
      result = {kind: "coordination", title: "Agent Coord wake", detail: ""};
    } else if (silent) {
      result = {kind: "silent", title: "Silent turn", detail: ""};
    }
    if (result) result.silent = silent;
    return result;
  }

  /* True when the node a background turn rendered stays in view: the agent's reply to the user. */
  function staysVisible(item, description) {
    return item?.type === "agentMessage" && !description.silent;
  }

  /*
   * Split rendered timeline nodes into runs: consecutive background nodes form
   * one run. Each node's background description is read with `describe(node)`.
   */
  function runs(nodes, describe) {
    const result = [];
    for (const node of nodes) {
      const description = describe(node);
      const last = result.at(-1);
      if (!description) result.push({node});
      else if (last?.members) last.members.push({node, description});
      else result.push({members: [{node, description}]});
    }
    return result;
  }

  /* The summary of one run: a single event names itself; several are counted by kind. */
  function runSummary(members) {
    const events = [], seen = new Set();
    for (const {description} of members) {
      const key = description.key ?? description;
      if (seen.has(key)) continue;
      seen.add(key);
      events.push(description);
    }
    const silent = events.some(event => event.silent);
    if (events.length === 1) {
      const [event] = events;
      const detail = [event.detail, event.silent && event.kind !== "silent" ? "Silent" : null].filter(Boolean).join(" · ");
      return {kind: event.kind, title: event.title, detail, count: 1, silent};
    }
    const counts = new Map();
    for (const event of events) counts.set(event.kind, (counts.get(event.kind) || 0) + 1);
    const detail = [...counts].map(([kind, count]) => {
      const [one, many] = KIND_NAMES[kind] || ["event", "events"];
      return count + " " + (count === 1 ? one : many);
    }).join(" · ");
    const kinds = new Set(counts.keys());
    return {kind: kinds.size === 1 ? events[0].kind : "mixed", title: events.length + " background events",
      detail, count: events.length, silent};
  }

  const BackgroundActivity = {stoicWake, stoicMeta, localTime, describeTurn, staysVisible, runs, runSummary, isCompaction};
  globalThis.BackgroundActivity = BackgroundActivity;
  if (typeof module !== "undefined") module.exports = BackgroundActivity;
})();
