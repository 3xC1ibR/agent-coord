"use strict";

// Stage, attention reason, and saved placement are independent.
const threadGrouping = (() => {
  const phases = [
    ["new", "New"], ["investigation", "Investigating"],
    ["planning", "Planning"], ["orchestrating", "Orchestrating"], ["implementation", "Implementing"],
    ["validation", "Validating"], ["deployment", "Deploying"], ["finished", "Done"],
  ];
  const reasons = {
    blocked: {rank: 0, label: "Blocked"}, review: {rank: 1, label: "Review requested"},
    update: {rank: 2, label: "Update"}, findings: {rank: 3, label: "Findings ready"},
    reply: {rank: 3, label: "Reply"}, done: {rank: 4, label: "✓ Done"},
    snooze: {rank: 2, label: "Reminder"},
  };
  function phase(thread) {
    const value = thread.work_phase || thread.checkpoint?.phase;
    return value === "discussion" ? "investigation" : phases.some(([key]) => key === value) ? value : "new";
  }
  function phaseLabel(thread) { return phases.find(([key]) => key === phase(thread))[1]; }
  function isRunning(thread) {
    return thread.attention !== "archived" &&
      (thread.response_state === "working" || thread.status === "running" && thread.response_state !== "input");
  }
  function classifiedChoice(thread) {
    const cls = thread.response_classification;
    if (!cls || cls.status && cls.status !== "classified") return null;
    return cls.choice || null;
  }
  function unhandledCheckpoint(thread) {
    const cp = thread.checkpoint;
    return !isRunning(thread) && !acknowledgedRequest(thread) && !thread.checkpoint_stale &&
      cp?.next_actor === "user" && Boolean(cp.next_action) &&
      (cp.id == null || cp.id > (thread.handled_checkpoint_id || 0));
  }
  function reason(thread) {
    if (thread.status === "stalled") return {key: "blocked", rank: 0, label: "Stalled"};
    if (thread.response_state === "failed" || thread.status === "needs input" || (thread.open_ask && !thread.open_ask.snoozed))
      return {key: "blocked", ...reasons.blocked};
    const explicit = thread.attention_reason || classifiedChoice(thread);
    if (explicit === "blocked") return {key: "blocked", ...reasons.blocked};
    if (explicit === "review") return {key: "review", ...reasons.review};
    if (thread.response_state === "input") return {key: "blocked", ...reasons.blocked};
    if (unhandledCheckpoint(thread)) return {key: "review", ...reasons.review};
    if (thread.snooze_due || explicit === "snooze") return {key: "snooze", ...reasons.snooze};
    if (explicit === "update") return {key: "update", ...reasons.update};
    if (explicit === "findings" || explicit === "reply") return {key: explicit, ...reasons[explicit]};
    if (explicit === "done") {
      if (thread.response_state === "update" && !thread.checkpoint_stale &&
          thread.checkpoint?.phase === "finished" && thread.checkpoint.next_actor === "nobody" &&
          thread.work_phase === "finished" && thread.turn_completion?.status === "completed" &&
          !thread.open_ask && !["running", "needs input"].includes(thread.status))
        return {key: "done", rank: reasons.done.rank, label: "✓ Done · No action needed"};
      return {key: "done", ...reasons.done};
    }
    if (thread.response_state === "action") return {key: "review", ...reasons.review};
    if (thread.response_state === "update") return {key: "update", ...reasons.update};
    return {key: explicit && reasons[explicit] ? explicit : "reply", ...(reasons[explicit] || reasons.reply)};
  }
  function awaitsUser(thread) {
    return thread.attention !== "archived" && !thread.snoozed && (typeof thread.needs_attention === "boolean"
      ? thread.needs_attention : thread.attention === "now" && ["input", "action", "reply", "failed", "update"].includes(thread.response_state));
  }
  function acknowledgedRequest(thread) {
    // Dismiss keeps the saved request for context; live provider input is separate.
    return ["input", "action"].includes(thread.response_state) && thread.needs_attention === false &&
      thread.unhandled_response === false && thread.can_handle_response === false &&
      !["running", "needs input"].includes(thread.status);
  }
  const stable = (a, b) => (a.created_at || 0) - (b.created_at || 0) || a.thread_id.localeCompare(b.thread_id);
  const activityAt = thread => thread.updated_at || thread.created_at || 0;
  const stageOrder = (a, b) => Number(status(b).key === "running") - Number(status(a).key === "running") ||
    activityAt(b) - activityAt(a) || stable(a, b);
  const attentionOrder = (a, b) =>
    reason(a).rank - reason(b).rank ||
    Number(Boolean(b.pinned)) - Number(Boolean(a.pinned)) ||
    (b.attention_since || b.turn_completion?.completed_at || b.updated_at || b.created_at || 0) -
      (a.attention_since || a.turn_completion?.completed_at || a.updated_at || a.created_at || 0) ||
    stable(a, b);

  function status(thread) {
    if (thread.attention === "archived") return {key: "idle", label: "Closed"};
    if (thread.status === "stalled") return {key: "waiting", label: "Stalled"};
    if (thread.response_state === "working" || thread.status === "running" && thread.response_state !== "input")
      return {key: "running", label: globalThis.TurnWork?.activity(thread, thread.turn_id, undefined, globalThis.TurnWork.connectionStatus?.()) || "Working"};
    const acknowledged = acknowledgedRequest(thread);
    if (thread.snooze_due && (acknowledged || !["input", "action", "failed"].includes(thread.response_state)))
      return {key: "idle", label: "Reminder"};
    if (!acknowledged && ["input", "action", "reply", "update", "failed"].includes(thread.response_state))
      return {key: thread.response_state === "failed" ? "failed" : ["blocked", "review"].includes(reason(thread).key) ? "waiting" : "idle", label: reason(thread).label};
    return {key: "idle", label: thread.response_state === "interrupted" ? "Stopped" : phaseLabel(thread)};
  }
  function cardAge(thread, now = Date.now() / 1000) {
    // Required actions and deliberately pinned work must not disappear with age.
    if (thread.pinned || thread.snooze_due || status(thread).key === "running" ||
        !acknowledgedRequest(thread) && (["input", "action", "failed"].includes(thread.response_state) ||
        (!thread.checkpoint_stale && thread.checkpoint?.next_actor === "user" && thread.checkpoint.next_action))) return "fresh";
    const activity = activityAt(thread);
    if (!activity) return "fresh";
    const hours = (now - activity) / 3600;
    return hours >= 24 ? "old" : hours >= 6 ? "settled" : "fresh";
  }
  function groupThreads(threads) {
    const visible = new Set(threads.map(thread => thread.thread_id));
    threads = threads.filter(thread => !visible.has(thread.attention_grouped_under));
    const now = threads.filter(thread => thread.attention === "now");
    const priority = threads.filter(awaitsUser).sort(attentionOrder);
    return {
      priority,
      phases: phases.map(([key, label]) => ({key, label,
        threads: now.filter(thread => !awaitsUser(thread) && phase(thread) === key).sort(stageOrder),
        attention: priority.filter(thread => phase(thread) === key).length,
      })),
      later: threads.filter(thread => thread.attention === "later").sort(stageOrder),
      closed: threads.filter(thread => thread.attention === "archived").sort(stable),
    };
  }
  // An app agent can be addressed; a provider's own subagent cannot. They are counted apart.
  function familyLabel(threads) {
    const subagents = threads.filter(thread => thread?.native_subagent).length, agents = threads.length - subagents;
    const count = (number, noun) => number + " " + noun + (number === 1 ? "" : "s");
    return [agents || !subagents ? count(agents, "agent") : "", subagents ? count(subagents, "subagent") : ""].filter(Boolean).join(" · ");
  }
  return {awaitsUser, acknowledgedRequest, groupThreads, status, phase, phaseLabel, reason, attentionOrder, activityAt, cardAge, familyLabel};
})();

if (typeof module !== "undefined") module.exports = threadGrouping;
