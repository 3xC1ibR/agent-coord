"""Small dependency-free stdio MCP surface for thread controls."""
from __future__ import annotations

import json
import math
import sqlite3
import sys
import time
import uuid

from .context import bind_caller, request_session
from .store import CoordinationError, CoordinationStore
from .threads import LINK_KINDS, PHASES
from .context_lifecycle import CHECKPOINT_SCHEMA


ACTIVITY_TOOL = {
    "name": "query_activity",
    "description": "Read Ribbon Field activity totals and paginated interaction and agent turn lifecycle events for retrospective analysis. "
                   "Use when the user asks to review their work or attention. Does not wake workers. "
                   "Counts describe observed human interactions, not mental attention or productivity. "
                   "Project means a directory; group means the user's named thread group. Follow next_cursor with the same filters. "
                   "Human events made from the interface carry device_class (mac_app, mac_browser, ipad, iphone, other) and "
                   "display_mode (native, pwa, browser); clients summarizes them over the whole range, latest first.",
    "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
        "start": {"type": "number", "description": "Inclusive Unix seconds; defaults to 24 hours ago."},
        "end": {"type": "number", "description": "Exclusive Unix seconds; defaults to now. Preserve this cutoff when paging."},
        "project": {"type": "string"}, "domain": {"type": "string"}, "group": {"type": "string"},
        "thread_id": {"type": "string"},
        "include_turns": {"type": "boolean", "description": "Include agent turn lifecycle events; defaults to true. Human totals are unchanged."},
        "workspace": {"type": "string", "description": "Limit evidence to this workspace and its linked worktrees."},
        "group_by": {"type": "string", "enum": ["thread", "project", "domain", "group"]},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200}, "cursor": {"type": "string"},
    }},
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
}

ACTIVITY_HISTORY_TOOL = {
    "name": "read_activity_history",
    "description": "Read saved Ribbon Field conversation prose, checkpoints and artifact links without waking a provider. "
                   "Use to investigate activity findings. Follow next_cursor to retrieve all messages and long-message chunks. "
                   "Provider user roles do not establish human origin; use activity events for counts. Unknown timestamps are included as context.",
    "inputSchema": {"type": "object", "additionalProperties": False, "required": ["thread_id"], "properties": {
        "thread_id": {"type": "string", "minLength": 1},
        "workspace": {"type": "string"},
        "start": {"type": "number"}, "end": {"type": "number"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 200}, "cursor": {"type": "string"},
    }},
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
}

INTERRUPT_TOOL = {
    "name": "interrupt_thread",
    "description": "Current supervisor: interrupt one exact active Codex or Claude app-agent turn. "
                   "Requires a stable request ID and audit reason. Reuse identical arguments after a timeout; "
                   "uncertain native interruptions are never replayed. Inspect thread request-status. "
                   "Then inspect native and tool outcomes, send fresh actionable instructions, and use resume_thread. "
                   "A genuine user Stop remains protected.",
    "inputSchema": {"type": "object", "additionalProperties": False,
        "required": ["session_id", "expected_turn_id", "request_id", "reason"], "properties": {
            "session_id": {"type": "string", "minLength": 1, "description": "Target app agent."},
            "from_session": {"type": "string", "description": "Optional assertion of the bound caller identity."},
            "expected_turn_id": {"type": "string", "minLength": 1, "maxLength": 200},
            "request_id": {"type": "string", "minLength": 1, "maxLength": 160},
            "reason": {"type": "string", "minLength": 1, "maxLength": 1000},
            "wait_seconds": {"type": "number", "minimum": 0, "maximum": 30},
        }},
    "annotations": {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
}

RESUME_TOOL = {
    "name": "resume_thread",
    "description": "Current supervisor: authorize fresh inbox work after a failed or interrupted app-agent turn. "
                   "Send a fresh actionable continuation first. For an interrupted turn, inspect native execution "
                   "and tool outcomes, then supply confirm_stopped and an audit reason. Never replay unknown side effects. "
                   "Cannot override a genuine user Stop. Reuse request_id and arguments on retries.",
    "inputSchema": {"type": "object", "additionalProperties": False,
        "required": ["session_id", "expected_turn_id", "request_id"], "properties": {
            **INTERRUPT_TOOL["inputSchema"]["properties"],
            "confirm_stopped": {"type": "boolean", "description": "Attest native execution stopped; requires reason."},
        }},
    "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
}


def _supervisor_control(arguments, operation, schema, store):
    if (not isinstance(arguments, dict) or set(arguments) - schema["properties"].keys()
            or set(schema["required"]) - arguments.keys()):
        raise CoordinationError("Supply the required supervisor-control fields.")
    sender = bind_caller(arguments.get("from_session"), require_context=True)
    for key in ("session_id", "request_id", "expected_turn_id"):
        if not isinstance(arguments[key], str) or not arguments[key].strip():
            raise CoordinationError(f"{key} must be a nonempty string.")
    wait = arguments.get("wait_seconds", 5)
    if isinstance(wait, bool) or not isinstance(wait, (int, float)) or not math.isfinite(wait) or not 0 <= wait <= 30:
        raise CoordinationError("Wait must be between 0 and 30 seconds.")
    payload = {key: arguments[key] for key in ("expected_turn_id", "reason") if key in arguments}
    if "confirm_stopped" in arguments:
        payload["execution_confirmed"] = arguments["confirm_stopped"]
    from .app_control import AppControl
    control = AppControl(store or CoordinationStore())
    result = control.request(operation, sender, payload, thread_id=arguments["session_id"], request_id=arguments["request_id"])
    return control.status(result["request_id"], wait=wait)


def interrupt_thread(arguments, *, store=None):
    return _supervisor_control(arguments, "interrupt", INTERRUPT_TOOL["inputSchema"], store)


def resume_thread(arguments, *, store=None):
    return _supervisor_control(arguments, "resume", RESUME_TOOL["inputSchema"], store)


def query_activity(arguments, *, store=None):
    from .activity import ActivityStore
    from .activity_api import query_arguments
    if not isinstance(arguments, dict):
        raise CoordinationError("Choose activity query fields.")
    fields = dict(arguments)
    workspace = fields.pop("workspace", None)
    return (store or CoordinationStore()).threads.activity.query(**query_arguments(fields), allowed_cwd=workspace)


def read_activity_history(arguments, *, store=None):
    from .activity_api import read_activity_history as read
    if (not isinstance(arguments, dict) or "thread_id" not in arguments or
            set(arguments) - ACTIVITY_HISTORY_TOOL["inputSchema"]["properties"].keys()):
        raise CoordinationError("Choose a thread ID, optional time range, limit, and cursor.")
    fields = dict(arguments)
    workspace = fields.pop("workspace", None)
    return read(store or CoordinationStore(), **fields, allowed_cwd=workspace)


TOOL = {
    "name": "update_checkpoint",
    "description": (
        "Create or update your work-thread checkpoint only for material assignment changes or handoffs, "
        "not routine discussion or each reply. Send only changed fields; omissions preserve saved values. "
        "The first checkpoint requires phase and summary. Set next_step to null to clear it. "
        "Returns only status and checkpoint_id. Caller identity must be bound by the host; "
        "use the agent-coord CLI from your current tool shell if it is unavailable."
    ),
    "inputSchema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "session_id": {"type": "string", "minLength": 1, "description": "Optional assertion of the bound caller ID; a different ID is rejected."},
            "phase": {"type": "string", "enum": sorted(PHASES)},
            "summary": {"type": "string", "minLength": 1, "maxLength": 2000},
            "next_step": {
                "description": "Required next action and its owner, or null when no next step remains.",
                "anyOf": [{"type": "null"}, {
                    "type": "object", "additionalProperties": False, "required": ["actor", "action"],
                    "properties": {"actor": {"type": "string", "enum": ["user", "agent", "external"]},
                                   "action": {"type": "string", "minLength": 1, "maxLength": 1000}},
                }],
            },
            "title": {"type": "string", "minLength": 1, "maxLength": 160},
            "domain": {"type": "string", "minLength": 1, "maxLength": 64},
            "turn_id": {"type": "string", "description": "Optional current turn ID to reject an outdated update."},
            "context_lifecycle": CHECKPOINT_SCHEMA,
            "links": {
                "type": "array", "maxItems": 100, "description": "Add or update links; existing links persist.",
                "items": {
                    "type": "object", "additionalProperties": False, "required": ["kind", "target"],
                    "properties": {"kind": {"type": "string", "enum": sorted(LINK_KINDS)},
                                   "target": {"type": "string", "minLength": 1, "maxLength": 4000},
                                   "label": {"type": "string", "maxLength": 4000},
                                   "workspace_id": {"type": "string"}},
                },
            },
        },
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
}

MOVE_TOOL = {
    "name": "move_thread",
    "description": (
        "Move a Ribbon Field app thread to a project and change its working directory together. "
        "Use only at the user's request. Defaults to your own thread; release its work scope first. "
        "Returns a queued request that the owning app applies when idle, including after your current turn. "
        "Queued is not confirmation. Inspect with agent-coord thread request-status --request-id <id>. "
        "Codex and Claude app conversations are supported."
    ),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["cwd"],
        "properties": {
            "cwd": {"type": "string", "minLength": 1, "description": "Absolute destination project directory."},
            "session_id": {"type": "string", "minLength": 1, "description": "Target thread; defaults to your caller identity."},
            "from_session": {"type": "string", "minLength": 1, "description": "Optional assertion of the bound caller ID; a different ID is rejected."},
            "request_id": {"type": "string", "minLength": 1, "maxLength": 160,
                           "description": "Stable idempotency key; reuse when retrying."},
        },
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
}


ASK_TOOL = {
    "name": "ask_human",
    "description": (
        "Ask the user for something only they can provide. The ask appears in Ribbon Field's Queue; the user's "
        "resolution arrives later as an ordinary inbox message. Choose a kind: decision (choose between options or "
        "answer a question), action (something only the user can do, usually elsewhere), approval (permission beyond "
        "your authorization), review (read, verify or try a result), or request (a tool, dataset, account, credential, "
        "budget or access that would materially improve the result). File a request whenever such a resource would "
        "materially improve the outcome; do not limit the work to the resources at hand. An action or request must "
        "state unblocks. Choose blocking only when you cannot make useful progress without the resolution, then end "
        "your turn (or set wait_seconds). A non-blocking ask must state in context the default you will proceed "
        "with. When the user must act, file an ask instead of only writing it in a reply. Returns the ask id and status."
    ),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["question", "blocking"],
        "properties": {
            "session_id": {"type": "string", "minLength": 1, "description": "Optional assertion of the bound caller ID; a different ID is rejected."},
            "question": {"type": "string", "minLength": 1, "maxLength": 2000,
                         "description": "The title the user reads: one specific question or instruction."},
            "kind": {"type": "string", "enum": ["decision", "action", "approval", "review", "request"],
                     "description": "Defaults to decision. The user resolves a decision by answering; an action as done or "
                                    "not done; an approval as approved or declined; a review as accepted or changes "
                                    "requested; a request as granted or declined. Any kind may be dismissed."},
            "options": {"type": "array", "maxItems": 8, "description": "Decision only: optional answer choices; free text is always allowed.",
                        "items": {"type": "string", "minLength": 1, "maxLength": 200}},
            "fields": {"description": "Structured form: up to 64 unique id/key fields. Accepts an array or a Stoic data_schema object containing fields. Types: text, textarea, number, rating, bool/boolean, select, time, date. label/name, required, min/max/step, unit, typed default, options, help_text/description are optional. Resolution includes typed values and a readable answer.",
                       "anyOf": [{"type": "array", "maxItems": 64, "items": {"type": "object"}},
                                 {"type": "object", "required": ["fields"], "properties": {"fields": {"type": "array", "maxItems": 64, "items": {"type": "object"}}}}]},
            "blocking": {"type": "boolean", "description": "True only when no useful progress is possible without the resolution."},
            "context": {"type": "string", "maxLength": 4000, "description": "Why you ask and, for non-blocking asks, the default you will use."},
            "unblocks": {"type": "string", "maxLength": 1000,
                         "description": "What resolving the ask enables. Required for an action or request; for a request, "
                                        "the expected gain and what you do without it."},
            "effort_minutes": {"type": "integer", "minimum": 1, "maximum": 10080,
                               "description": "Your estimate of the user's time in minutes."},
            "link": {"type": "string", "maxLength": 2000,
                     "description": "Where the user acts: an HTTPS URL, an agentcoord:// link or an absolute file path."},
            "due_at": {"type": ["string", "number"],
                       "description": "A real external deadline, as ISO 8601 text or Unix seconds. Omit agent-invented targets."},
            "project": {"type": "string", "maxLength": 160, "description": "Grouping label; defaults to the asking thread's project."},
            "request_id": {"type": "string", "maxLength": 200,
                           "description": "Stable ID for retrying this exact ask; the same session and ID return the existing ask."},
            "supersedes": {"type": "integer", "minimum": 1, "description": "Withdraw your earlier open ask with this ID."},
            "wait_seconds": {"type": "number", "minimum": 1, "maximum": 300,
                             "description": "Blocking only: wait up to this long for the resolution before returning."},
        },
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
}

SCHEDULE_TOOL = {
    "name": "schedule_prompt",
    "description": (
        "Create, list, read, edit, pause, resume, cancel or run_now scheduled prompts through Ribbon Field. "
        "Create or change schedules only with user authorization. "
        "action defaults to create (mode, message, run_at, timezone required). Mutations require schedule_id and current version. "
        "Creators manage schedules; targets may read. Other access requires explicit user authorization naming authorized_schedule_id. "
        "Edit fields are partial; recurrence null removes repetition. run_now applies to missed prompts only. "
        "Creating a new yolo agent, editing a yolo schedule, or resuming/running another creator's yolo schedule requires yolo_authorized=true with explicit user consent. "
        "Choose self for your own app conversation, or new for a new agent with explicit provider settings. "
        "Self uses the conversation's settings at delivery. A queued receipt is not a saved schedule; inspect "
        "agent-coord thread request-status --request-id <id>. Reuse request_id on retry. "
        "Ribbon Field must be running. A delayed prompt starts once, up to its starting deadline (default 12 hours) and within its days/active hours; "
        "later one-time prompts become missed and need run_now, and later recurring runs are skipped. Uncertain deliveries are never resent. "
        "Terminal sessions cannot schedule a prompt to themselves. Only set yolo with explicit authorization."
    ),
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "properties": {
            "session_id": {"type": "string", "minLength": 1, "description": "Optional assertion of the bound caller ID; a different ID is rejected."},
            "action": {"type": "string", "enum": ["create", "list", "read", "edit", "pause", "resume", "cancel", "run_now"]},
            "schedule_id": {"type": "string", "description": "Saved schedule ID; required except for create/list."},
            "version": {"type": "integer", "minimum": 1, "description": "Current version from read/list; required for mutations."},
            "authorized_schedule_id": {"type": "string", "description": "Only with explicit user instruction naming this exact schedule ID; permits access to another creator's or UI-created schedule."},
            "yolo_authorized": {"type": "boolean", "description": "Confirms explicit user authorization for full machine access on creation or the changed execution when editing a yolo schedule."},
            "mode": {"type": "string", "enum": ["self", "new"]},
            "message": {"type": "string", "minLength": 1, "maxLength": 100000},
            "run_at": {"type": "number", "description": "Future execution time as Unix epoch seconds (UTC)."},
            "timezone": {"type": "string", "minLength": 1, "description": "IANA time zone, e.g. America/Chicago."},
            "recurrence": {"type": ["object", "null"], "additionalProperties": False, "required": ["frequency"],
                           "description": ("Omit for one-time. Calendar schedules keep local time; interval requires minutes. Runs never overlap. "
                                           "days_of_week (daily, interval) and active_hours (interval; half-open local window, "
                                           "overnight when end precedes start) restrict runs to the schedule time zone."),
                           "properties": {"frequency": {"type": "string", "enum": ["interval", "daily", "weekdays", "weekly", "monthly"]},
                                          "minutes": {"type": "integer", "minimum": 1, "maximum": 525600},
                                          "days_of_week": {"type": "array", "minItems": 1, "uniqueItems": True, "items": {
                                              "type": "string", "enum": ["monday", "tuesday", "wednesday", "thursday", "friday",
                                                                         "saturday", "sunday"]}},
                                          "active_hours": {"type": "object", "additionalProperties": False, "required": ["start", "end"],
                                                           "properties": {"start": {"type": "string", "pattern": "^([01][0-9]|2[0-3]):[0-5][0-9]$"},
                                                                          "end": {"type": "string", "pattern": "^([01][0-9]|2[0-3]):[0-5][0-9]$"}}}}},
            "starting_deadline_seconds": {"type": ["integer", "null"], "minimum": 60, "maximum": 604800,
                                          "description": "Latest start after run_at for a prompt delayed by sleep, restart or a busy conversation; null or omitted uses 12 hours. Later prompts become missed and are never sent automatically."},
            "settings": {"type": "object", "additionalProperties": False,
                         "description": "Create new requires cwd/client/model. Edit accepts partial settings; forbidden for existing-thread schedules.",
                         "properties": {"cwd": {"type": "string", "minLength": 1},
                                        "client": {"type": "string", "enum": ["codex", "claude", "antigravity", "kimi", "muse"]},
                                        "model": {"type": "string", "minLength": 1},
                                        "effort": {"type": "string"}, "yolo": {"type": "boolean"},
                                        "project_id": {"type": "string"}, "repository_id": {"type": "string"}}},
            "request_id": {"type": "string", "minLength": 1, "maxLength": 160, "description": "Stable idempotency key; reuse on retry."},
            "wait_seconds": {"type": "number", "minimum": 0, "maximum": 30, "description": "Wait for the app to save the schedule; defaults to 5."},
        },
    },
    "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
}


def schedule_prompt(arguments, *, store=None):
    if not isinstance(arguments, dict) or set(arguments) - SCHEDULE_TOOL["inputSchema"]["properties"].keys():
        raise CoordinationError("Use the schedule_prompt input fields.")
    sender = bind_caller(arguments.get("session_id"))
    if not isinstance(sender, str) or not sender.strip():
        raise CoordinationError("No caller session. Pass session_id from your hook context.")
    wait = arguments.get("wait_seconds", 5)
    if type(wait) not in (int, float) or not 0 <= wait <= 30 or not math.isfinite(wait):
        raise CoordinationError("wait_seconds must be between 0 and 30.")
    if "request_id" in arguments and (not isinstance(arguments["request_id"], str)
                                      or not arguments["request_id"].strip() or len(arguments["request_id"]) > 160):
        raise CoordinationError("request_id must contain 1–160 characters.")
    from .app_control import AppControl
    control = AppControl(store or CoordinationStore())
    payload = {key: value for key, value in arguments.items() if key not in {"session_id", "wait_seconds", "request_id"}}
    receipt = control.request("schedule", sender, payload, request_id=arguments.get("request_id"))
    result = control.status(receipt["request_id"], wait=wait)
    result["schedule_id"] = (str(uuid.uuid5(uuid.NAMESPACE_URL, "agent-coord:schedule:" + receipt["request_id"]))
                             if payload.get("action", "create") == "create" else payload.get("schedule_id"))
    return result


def ask_human(arguments, *, store=None):
    if not isinstance(arguments, dict) or set(arguments) - ASK_TOOL["inputSchema"]["properties"].keys():
        raise CoordinationError("Use the ask_human input fields: question, blocking, kind, options, fields, context, unblocks, "
                                "effort_minutes, link, due_at, project, request_id, supersedes, wait_seconds.")
    session_id = bind_caller(arguments.get("session_id"))
    if not isinstance(session_id, str) or not session_id.strip():
        raise CoordinationError("No caller session. Pass session_id from your hook context, or set AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")
    wait = arguments.get("wait_seconds")
    if wait is not None and (isinstance(wait, bool) or not isinstance(wait, (int, float)) or not 1 <= wait <= 300):
        raise CoordinationError("wait_seconds must be a number from 1 to 300.")
    if wait is not None and arguments.get("blocking") is not True:
        raise CoordinationError("wait_seconds applies to blocking asks only.")
    asks = (store or CoordinationStore()).asks
    ask = asks.create(session_id, arguments.get("question"), options=arguments.get("options"),
                      blocking=arguments.get("blocking"), context=arguments.get("context"),
                      supersedes=arguments.get("supersedes"), kind=arguments.get("kind"),
                      unblocks=arguments.get("unblocks"), effort_minutes=arguments.get("effort_minutes"),
                      link=arguments.get("link"), due_at=arguments.get("due_at"), project=arguments.get("project"),
                      request_id=arguments.get("request_id"), fields=arguments.get("fields"))
    existing = ask.get("existing", False)
    if wait is not None and ask["status"] == "open":
        ask = asks.wait(ask["id"], session_id, timeout_seconds=float(wait))
    result = {"status": "ok", "ask_id": ask["id"], "state": ask["status"]}
    if existing:
        result["existing"] = True
    if ask["status"] == "resolved":
        result["resolution"] = ask["resolution"]
        if ask.get("values") is not None:
            result["values"] = ask["values"]
        if ask["answer"] is not None:
            result["answer"] = ask["answer"]
        if ask["note"]:
            result["note"] = ask["note"]
    elif wait is not None:
        result["note"] = "Not resolved yet. End your turn; the resolution will arrive as an inbox message."
    return result


def move_thread(arguments, *, store=None):
    if not isinstance(arguments, dict) or set(arguments) - MOVE_TOOL["inputSchema"]["properties"].keys():
        raise CoordinationError("Use the move_thread input fields.")
    sender = bind_caller(arguments.get("from_session")) or arguments.get("session_id")
    target = arguments.get("session_id") or sender
    if not isinstance(sender, str) or not sender.strip() or not isinstance(target, str) or not target.strip():
        raise CoordinationError("No caller session. Pass from_session or session_id from your hook context.")
    from .app_control import AppControl
    return AppControl(store or CoordinationStore()).request(
        "move", sender, {"cwd": arguments.get("cwd")}, thread_id=target, request_id=arguments.get("request_id"))


def update_checkpoint(arguments, *, store=None):
    if not isinstance(arguments, dict) or set(arguments) - TOOL["inputSchema"]["properties"].keys():
        raise CoordinationError("Use the update_checkpoint input fields; send only fields that changed.")
    session_id = bind_caller(arguments.get("session_id"))
    if not isinstance(session_id, str) or not session_id.strip():
        raise CoordinationError("No caller session. Pass session_id from your hook context, or set AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")
    payload = {key: value for key, value in arguments.items() if key != "session_id"}
    result = (store or CoordinationStore()).threads.checkpoint(session_id, payload)
    return {"status": "ok", "checkpoint_id": result["checkpoint"]["id"]}


def call_tool(name, arguments, *, store=None, remote=False):
    handlers = {TOOL["name"]: update_checkpoint, MOVE_TOOL["name"]: move_thread,
                INTERRUPT_TOOL["name"]: interrupt_thread, RESUME_TOOL["name"]: resume_thread,
                ASK_TOOL["name"]: ask_human, SCHEDULE_TOOL["name"]: schedule_prompt,
                ACTIVITY_TOOL["name"]: query_activity, ACTIVITY_HISTORY_TOOL["name"]: read_activity_history}
    handler = handlers.get(name)
    if handler is None:
        raise CoordinationError("Unknown tool.")
    if not isinstance(arguments, dict):
        raise CoordinationError("Tool arguments must be an object.")
    if handler in {update_checkpoint, ask_human, schedule_prompt, move_thread, interrupt_thread, resume_thread}:
        field = "from_session" if handler in {move_thread, interrupt_thread, resume_thread} else "session_id"
        arguments = {**arguments, field: bind_caller(arguments.get(field), require_context=True)}
    if remote and store is None:
        from .runtime_requests import run_local_or_forward
        if handler in {interrupt_thread, resume_thread}:
            # Waiting belongs to the caller. The owner must be free to execute
            # the queued request between finite status reads.
            wait = arguments.get("wait_seconds", 5)
            if type(wait) not in (int, float) or not math.isfinite(wait) or not 0 <= wait <= 30:
                raise CoordinationError("Wait must be between 0 and 30 seconds.")
            finite = {**arguments, "wait_seconds": 0}
            result = run_local_or_forward("mcp", {"name": name, "arguments": finite},
                lambda: call_tool(name, finite, store=CoordinationStore()))
            deadline = time.monotonic() + wait
            while result["status"] not in {"completed", "failed", "uncertain", "cancelled"}:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(.1, remaining))
                from .runtime_requests import _finite_operation
                result = _finite_operation("app.wait-poll", {"request_id": result["request_id"]}, None)
            return result
        read_only = name in {ACTIVITY_TOOL["name"], ACTIVITY_HISTORY_TOOL["name"]}
        return run_local_or_forward("mcp", {"name": name, "arguments": arguments},
            lambda: call_tool(name, arguments, store=CoordinationStore(read_only=read_only)),
            read_only=read_only)
    if store is None:
        return handler(arguments)
    if name in {ACTIVITY_TOOL["name"], ACTIVITY_HISTORY_TOOL["name"]}:
        with store.reading():
            return handler(arguments, store=store)
    return handler(arguments, store=store)


def dispatch(message, *, remote=False):
    """Handle the MCP methods needed for a fixed tool catalog, without SDK dependencies."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid JSON-RPC request."}}
    if "id" not in message:
        return None
    response = {"jsonrpc": "2.0", "id": message["id"]}
    method, params = message["method"], message.get("params", {})
    if not isinstance(params, dict):
        return {**response, "error": {"code": -32602, "message": "Parameters must be an object."}}
    if method == "initialize":
        versions = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}
        version = params.get("protocolVersion")
        result = {"protocolVersion": version if isinstance(version, str) and version in versions else "2025-06-18",
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "agent-coord", "version": "0.1.0"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": [TOOL, MOVE_TOOL, ASK_TOOL, SCHEDULE_TOOL, ACTIVITY_TOOL, ACTIVITY_HISTORY_TOOL, INTERRUPT_TOOL, RESUME_TOOL]}
    elif method == "tools/call":
        handler = {TOOL["name"]: update_checkpoint, MOVE_TOOL["name"]: move_thread,
                   INTERRUPT_TOOL["name"]: interrupt_thread, RESUME_TOOL["name"]: resume_thread,
                   ASK_TOOL["name"]: ask_human, SCHEDULE_TOOL["name"]: schedule_prompt,
                   ACTIVITY_TOOL["name"]: query_activity,
                   ACTIVITY_HISTORY_TOOL["name"]: read_activity_history}.get(params.get("name"))
        if handler is None:
            return {**response, "error": {"code": -32602, "message": "Unknown tool."}}
        try:
            metadata = params.get("_meta", {})
            session_id = metadata.get("threadId") if isinstance(metadata, dict) else None
            if session_id is not None and (not isinstance(session_id, str) or not session_id.strip()):
                raise CoordinationError("MCP threadId must be a nonempty session ID.")
            token = request_session.set(session_id)
            try:
                arguments = params.get("arguments", {})
                if handler in {update_checkpoint, ask_human, schedule_prompt, move_thread, interrupt_thread, resume_thread}:
                    if not isinstance(arguments, dict):
                        raise CoordinationError("Tool arguments must be an object.")
                    # move_thread's session_id is a target; from_session is the
                    # actor. Other mutations own the caller's session directly.
                    field = "from_session" if handler in {move_thread, interrupt_thread, resume_thread} else "session_id"
                    identity = bind_caller(arguments.get(field), require_context=True)
                    arguments = {**arguments, field: identity}
                receipt = call_tool(params.get("name"), arguments, remote=remote)
            finally:
                request_session.reset(token)
            result = {"content": [{"type": "text", "text": json.dumps(receipt, separators=(",", ":"))}]}
        except (CoordinationError, OSError, sqlite3.Error) as exc:
            result = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
    else:
        return {**response, "error": {"code": -32601, "message": "Method not found."}}
    return {**response, "result": result}


def main():
    for line in sys.stdin:
        try:
            response = dispatch(json.loads(line), remote=True)
        except json.JSONDecodeError:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON."}}
        if response is not None:
            print(json.dumps(response, separators=(",", ":")), flush=True)
