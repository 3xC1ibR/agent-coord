"use strict";
// Presentation rules for a turn's non-message work (reasoning, plans and tool
// calls), shared by the primary conversation timeline and split-pane
// conversations so both group and label the same items identically.
(() => {
  const FINISHED = new Set(["completed", "failed", "interrupted"]);
  const MESSAGES = new Set(["userMessage", "agentMessage"]);
  // Items counted as work but not as tool calls in a drawer summary.
  const NOT_TOOLS = new Set(["userMessage", "agentMessage", "reasoning", "plan", "contextCompaction"]);
  const LABELS = {fileChange: "File changes", reasoning: "Thinking", mcpToolCall: "Tool", plan: "Plan",
    webSearch: "Web search", contextCompaction: "Conversation compaction"};
  const SHELLS = ["Bash", "exec_command", "shell_command"];

  const finished = turn => FINISHED.has(turn?.status);
  const isMessage = item => MESSAGES.has(item?.type);

  function itemText(item) {
    const images = globalThis.ChatImageAttachments;
    if (item.type === "userMessage") return (item.content || []).map(c => c.text ||
      (c.type === "localImage" || (c.type === "image" && !images?.isImageURL(c.url)
        && !images?.isImageReference(c.url)) ? "[Image]" : "")).filter(Boolean).join("\n");
    if (item.type === "agentMessage") return item.text || "";
    if (item.type === "reasoning") return (item.summary || item.content || []).map(x => typeof x === "string" ? x : x.text || "").join("\n");
    if (item.type === "commandExecution") return [item.command, item.aggregatedOutput, item.exitCode != null ? "Exit code: " + item.exitCode : ""].filter(Boolean).join("\n\n");
    if (item.type === "fileChange") return (item.changes || []).map(c => c.path + "\n" + (c.diff || "")).join("\n\n");
    if (item.type === "plan") return item.text || "";
    if (item.type === "contextCompaction") return [item.detail || COMPACTION_NOTE, item.summary || ""].filter(Boolean).join("\n\n");
    return JSON.stringify(item, null, 2);
  }
  const COMPACTION_NOTE = "Earlier context is summarized so the conversation can continue.";
  // The disclosure header carries the token count once; the body carries the summary.
  function compactionPreview(item) {
    const reported = String(item.detail || "").match(/^Antigravity reported ([\d,]+) context tokens\.$/);
    return reported ? reported[1] + " context tokens" : item.detail || COMPACTION_NOTE;
  }
  /* The expanded content of a work item. `render` turns Markdown into sanitized HTML. */
  function workBody(make, item, text = itemText(item), render = null) {
    if (item.type !== "contextCompaction") return [make("pre", text)];
    if (typeof item.summary === "string" && item.summary.trim()) {
      const body = make("div", null, "compaction-summary text markdown");
      if (render) body.innerHTML = render(item.summary); else body.textContent = item.summary;
      return [body];
    }
    return item.detail ? [make("p", COMPACTION_NOTE, "compaction-note")] : [];
  }

  // A finished turn's work collapses into one drawer anchored at its first work
  // item. Work in a running turn and compaction notices stay visible.
  const groupable = (item, turn) => finished(turn) && !isMessage(item) && item.type !== "contextCompaction";

  function counts(turn, deferred = null) {
    if (deferred) return {
      count: Number.isInteger(deferred.toolCallCount) ? deferred.toolCallCount : 0,
      unknown: Number.isInteger(deferred.unknownToolCount) ? deferred.unknownToolCount : 0,
    };
    const items = turn?.items || [];
    return {count: items.filter(i => !NOT_TOOLS.has(i.type)).length, unknown: items.filter(i => i.status === "unknown").length};
  }

  function presentation(item, text = itemText(item)) {
    const terminal = item.type === "commandExecution" || item.type === "mcpToolCall" && SHELLS.includes(item.tool);
    const command = String(item.command || item.arguments?.command || item.arguments?.cmd || "");
    const shell = command.match(/^((?:\/[^\s]+\/)?(?:bash|zsh|sh|fish|pwsh))(?:\s|$)/)?.[1];
    const label = terminal ? "Terminal" + (shell ? " (cmd: " + shell + ")" : "") : item.tool || LABELS[item.type] || item.type;
    if (item.type === "contextCompaction") return {label, preview: compactionPreview(item), terminal};
    const preview = (command || (item.type === "fileChange" ? (item.changes || []).map(c => c.path).join(", ") :
      item.type === "mcpToolCall" ? JSON.stringify(item.arguments || {}) : text)).replace(/\s+/g, " ");
    return {label, preview, terminal};
  }

  // `make(tag, text, className)` creates an element; callers supply their own
  // factory so the primary timeline keeps its node helper.
  function toolSummary(make, item, text = itemText(item)) {
    const {label, preview, terminal} = presentation(item, text);
    const summary = make("summary", null, "tool-summary");
    const icon = make("span", null, "tool-icon" + (terminal ? " terminal" : ""));
    icon.setAttribute("aria-hidden", "true");
    summary.append(icon, make("span", label, "tool-label"), make("span", preview, "tool-preview"));
    const statusLabel = item.status === "unknown" ? "Outcome unknown" : item.status;
    if (item.status === "unknown") summary.append(make("span", statusLabel, "tool-label"));
    summary.setAttribute("aria-label", [label, statusLabel, preview].filter(Boolean).join(" · "));
    summary.title = [label, statusLabel, item.statusReason, preview].filter(Boolean).join(" · ");
    return summary;
  }

  function workSummary(make, turn, {count, unknown}) {
    const summary = make("summary");
    const icon = make("span", null, "tool-icon"); icon.setAttribute("aria-hidden", "true");
    const turnOutcome = turn.status === "failed" ? "Failed" : turn.status === "interrupted" ? "Stopped" : "Completed";
    const outcome = unknown ? "Turn " + turnOutcome.toLowerCase() + " · " + unknown +
      " tool outcome" + (unknown === 1 ? "" : "s") + " unknown" : turnOutcome;
    const completion = make("span", turn.status === "completed" ? (unknown ? "?" : "✓") : turn.status === "failed" ? "!" : "■", "work-state");
    completion.setAttribute("aria-label", outcome); completion.title = outcome;
    summary.append(icon, make("span", count ? "Tool calls · " + count : "Work", "work-label"), completion);
    return summary;
  }

  function workGroup(make, turn, key, workCounts) {
    const group = make("details", null, "turn-work");
    group.dataset.id = "turn-work:" + key;
    group.dataset.status = turn.status;
    group.append(workSummary(make, turn, workCounts));
    return group;
  }

  function activity(thread, turnId = thread?.turn_id, now = Date.now() / 1000, transport = "connected") {
    if (transport === "offline") return "Network offline";
    if (transport === "reconnecting") return "Reconnecting to Ribbon Field…";
    const health = thread?.turn_health;
    if (!turnId || health?.turn_id !== turnId) return "";
    if (health.background_commands > 0) return "Waiting for background command";
    if (health.tool_active) return "Running a tool";
    if (health.job_active) return "Running a job";
    if (Number.isFinite(health.provider_output_at)) {
      const minutes = Math.floor((now - health.provider_output_at) / 60);
      if (minutes >= 3) return `No provider output for ${minutes}m`;
    }
    return "";
  }

  function browserTransport(onChange, online = () => globalThis.navigator?.onLine !== false) {
    let failures = 0, reported = null;
    const status = () => !online() ? "offline" : failures >= 2 ? "reconnecting" : "connected";
    function refresh() {
      const next = status();
      if (next !== reported) { reported = next; onChange(next); }
    }
    return {status, refresh,
      failed() { failures = Math.min(2, failures + 1); refresh(); },
      received() { failures = 0; refresh(); }};
  }

  const TurnWork = {activity, browserTransport, finished, isMessage, groupable, itemText, counts, presentation, toolSummary, workSummary, workGroup, workBody};
  globalThis.TurnWork = TurnWork;
  if (typeof module !== "undefined") module.exports = TurnWork;
})();
