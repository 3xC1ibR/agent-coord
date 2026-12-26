from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .context import (bind_caller, caller_session, install_cli, caller_directory,
                      caller_environment, read_input)
from .delegate import delegate_work
from .managed_pty import read_delegation_output, supervise_managed_pty
from .navigation import NavigationStore
from .store import (
    ACTIVITIES,
    AmbiguousTargetError,
    ConflictError,
    CoordinationError,
    CoordinationStore,
    InboxTimeoutError,
)
from .ui import serve_ui
from .threads import ATTENTION_STATES, PHASES
from .thread_control import ThreadControl
from .app_control import AppControl
from .zellij_wake import enable_zellij_wake, watch_zellij


def find_repository_root(cwd: str) -> str:
    candidate = str(Path(cwd).resolve())
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=candidate,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode == 0 and result.stdout.strip():
        return str(Path(result.stdout.strip()).resolve())
    return candidate


def validate_claimed_bead(bead_id: str, cwd: str) -> dict[str, Any]:
    if shutil.which("bd") is None:
        raise CoordinationError("bd is required when --bead is supplied.")
    result = subprocess.run(
        ["bd", "show", bead_id, "--json"],
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "unknown bd error"
        raise CoordinationError(f"Cannot read bead {bead_id}: {detail}")
    try:
        payload = json.loads(result.stdout)
        issue = payload[0]
    except (json.JSONDecodeError, IndexError, TypeError) as exc:
        raise CoordinationError(
            f"bd returned invalid data for bead {bead_id}."
        ) from exc
    if issue.get("status") != "in_progress" or not issue.get("assignee"):
        raise CoordinationError(
            f"Bead {bead_id} must be claimed and in_progress before work begins."
        )
    return issue


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-coord",
        description="Coordinate local Claude Code and Codex sessions.",
    )
    parser.add_argument("--db", help="Override the shared SQLite database path.")
    subcommands = parser.add_subparsers(dest="command", required=True)
    from .schedule_cli import add_parser as add_schedule_parser
    add_schedule_parser(subcommands)
    from . import external_work_control
    external_work_control.add_parser(subcommands)
    compact = subcommands.add_parser("transcript-compact", help="Reclaim unreachable transcript records.")
    compact.add_argument("--thread", action="append", required=True, help="Thread to compact (repeatable).")
    compact.add_argument("--include-active", action="store_true", help="Include threads with an active turn.")
    installer = subcommands.add_parser("install-cli", help="Install or refresh the stable agent-coord launcher.")
    installer.add_argument("--bin-dir", help="Executable directory; defaults to ~/.local/bin.")

    activity = subcommands.add_parser("activity", help="Inspect local human activity and saved conversation evidence.")
    activity_commands = activity.add_subparsers(dest="activity_command", required=True)
    activity_query = activity_commands.add_parser("query", help="Read activity totals, groups, and paginated raw events.")
    activity_history = activity_commands.add_parser("history", help="Read saved conversation prose without waking agents.")
    activity_history.add_argument("--thread-id", required=True)
    for target in (activity_query, activity_history):
        target.add_argument("--workspace", help="Limit evidence to this workspace and its linked worktrees.")
        target.add_argument("--start", type=float, help="Inclusive Unix timestamp.")
        target.add_argument("--end", type=float, help="Exclusive Unix timestamp.")
        target.add_argument("--limit", type=int, default=100)
        target.add_argument("--cursor", help="Continuation cursor from the previous page.")
    for field in ("project", "domain", "group", "thread_id"):
        activity_query.add_argument("--" + field.replace("_", "-"))
    activity_query.add_argument("--group-by", choices=["thread", "project", "domain", "group"], default="thread")
    activity_query.add_argument("--include-turns", choices=["true", "false"], help="Include agent turn lifecycle events (default: true).")
    activity_commands.add_parser("settings", help="Show recording status and coverage start.")

    antigravity = subcommands.add_parser("antigravity", help="Manage Google Antigravity and record its credit balance.")
    antigravity.add_argument("antigravity_command", choices=["install", "login", "status", "record-credits"])

    sidecar = subcommands.add_parser("sidecar", help="Attach and manage a dedicated app-agent watcher.")
    sidecar_commands = sidecar.add_subparsers(dest="sidecar_command", required=True)
    attach = sidecar_commands.add_parser("attach", help="Create a sidecar or attach an existing idle app agent.")
    attach.add_argument("--from-session", help="Creator; defaults to the caller.")
    attach.add_argument("--target", required=True, help="App conversation to watch.")
    attach.add_argument("--purpose", required=True, help="What the sidecar should check.")
    attach.add_argument("--mode", choices=["notify", "message"], default="notify")
    attach.add_argument("--context-mode", choices=["delta", "stateless"], default="delta", help="Review context lifecycle (delta or stateless).")
    attach.add_argument("--continuous", action="store_true", help="Continue across future assignments.")
    attach.add_argument("--existing", dest="existing_id", help="Reuse an idle app agent in the same project.")
    attach.add_argument("--client", choices=["codex", "claude", "antigravity", "kimi", "muse"], default="codex")
    attach.add_argument("--model")
    attach.add_argument("--effort")
    attach.add_argument("--yolo", action="store_true", help="Grant autonomous tool execution permissions to a newly created dedicated sidecar.")
    attach.add_argument("--max-reviews", type=int, default=20, help="Maximum reviews (0 for unlimited).")
    attach.add_argument("--max-interventions", type=int, default=2, help="Maximum corrective messages (0 for unlimited).")
    attach.add_argument("--include-silent", action="store_true", help="Also review clean silent turn completions, batched with later turns.")
    attach.add_argument("--quiet-start", help="Local HH:MM when quiet hours begin; requires --quiet-end.")
    attach.add_argument("--quiet-end", help="Local HH:MM when quiet hours end; requires --quiet-start.")
    attach.add_argument("--request-id", help="Stable retry key.")
    attach.add_argument("--wait", type=float, default=0)
    for name in ("list", "show", "pause", "resume", "detach", "evidence", "report"):
        operation = sidecar_commands.add_parser(name)
        operation.add_argument("--session-id", help="Caller; defaults to the current agent.")
        if name == "list":
            operation.add_argument("--target", help="Target; defaults to the caller.")
        else:
            operation.add_argument("watch_id")
        if name in {"evidence", "report"}:
            operation.add_argument("--review", type=int, required=True)
        if name == "report":
            operation.add_argument("--verdict", choices=["watching", "complete", "attention"], required=True)
            operation.add_argument("--finding", required=True)
            operation.add_argument("--message", help="Optional corrective message; requires message authority. "
                                   "The runtime holds it for a fresh review when the target cannot receive it now.")
            operation.add_argument("--resolve-held", action="store_true",
                                   help="Close the review's held corrections because none applies any longer.")

    subscribe = subcommands.add_parser("subscribe", help="Resume this conversation when watched turns or jobs finish.")
    subscribe.add_argument("--session-id", help="Subscriber; defaults to the current caller.")
    subscribe.add_argument("--session", dest="watched_sessions", action="append", default=[], help="Watch this session's current or most recent turn; repeat for several agents.")
    subscribe.add_argument("--terminal-session", action="append", default=[], metavar="SESSION",
                           help="Watch for assignment completion, closure, failure, stall, or a blocking ask.")
    subscribe.add_argument("--turn", action="append", default=[], metavar="SESSION:TURN", help="Watch an exact turn; repeat for several turns.")
    subscribe.add_argument("--job", action="append", default=[], help="Watch an owned managed job; repeat for several jobs.")
    subscribe.add_argument("--mode", choices=["each", "any", "all"], default="all", help="Wake for each target, the first target, or all targets (default all).")
    subscribe.add_argument("--continue", dest="continuation", default="", help="Instructions to include when the event resumes this conversation.")
    subscribe.add_argument("--timeout", type=float, help="Wake with a timeout event after this many seconds.")
    subscribe.add_argument("--subscription-id", help="Stable idempotency key for retries.")

    subscription = subcommands.add_parser("subscription", help="Inspect or cancel durable event subscriptions.")
    subscription_commands = subscription.add_subparsers(dest="subscription_command", required=True)
    for name in ("list", "show", "cancel"):
        operation = subscription_commands.add_parser(name)
        operation.add_argument("--session-id", help="Subscriber; defaults to the current caller.")
        if name != "list":
            operation.add_argument("subscription_id")

    job = subcommands.add_parser("job", help="Run and inspect command jobs independently of an agent turn.")
    job_commands = job.add_subparsers(dest="job_command", required=True)
    job_start = job_commands.add_parser("start")
    job_start.add_argument("--session-id", help="Owner; defaults to the current caller.")
    job_start.add_argument("--cwd", help="Command working directory; defaults to the owner's workspace.")
    job_start.add_argument("--timeout", type=float, help="Terminate the command after this many seconds.")
    job_start.add_argument("--job-id", help="Stable idempotency key for retries.")
    job_start.add_argument("--wake-self", action="store_true", help="Save a completion subscription before starting the command.")
    job_start.add_argument("--continue", dest="continuation", default="", help="Instructions for the completion turn; requires --wake-self.")
    job_start.add_argument("argv", nargs=argparse.REMAINDER, help="Command and arguments after --; passed directly without a shell.")
    for name in ("list", "show", "cancel", "logs"):
        operation = job_commands.add_parser(name)
        operation.add_argument("--session-id", help="Owner; defaults to the current caller.")
        if name != "list":
            operation.add_argument("job_id")
        if name == "logs":
            operation.add_argument("--offset", type=int, default=0)
            operation.add_argument("--limit", type=int, default=8000)

    register = subcommands.add_parser("register", help="Register or refresh a session.")
    register.add_argument("--session-id", help="Caller session; defaults to AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")
    register.add_argument("--client", required=True, choices=["claude", "codex", "antigravity", "kimi", "muse"])
    register.add_argument("--cwd", default=caller_directory())
    register.add_argument("--name")

    status = subcommands.add_parser("status", help="Show one session.")
    status.add_argument("--session-id", help="Caller session; defaults to AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")

    activity = subcommands.add_parser("set-activity", help="Set semantic activity.")
    activity.add_argument("--session-id", help="Caller session; defaults to AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")
    activity.add_argument("--activity", required=True, choices=sorted(ACTIVITIES))

    turn = subcommands.add_parser("turn", help="Control the current agent turn.")
    turn_commands = turn.add_subparsers(dest="turn_command", required=True)
    silent = turn_commands.add_parser("silent", help="Silence clean completion of the current automatic wake.")
    silent.add_argument("--session-id", help="Caller session; defaults to AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")
    silent.add_argument("--turn-key", help="Require this exact active turn, including on retry.")

    checkpoint = subcommands.add_parser("checkpoint", help="Save a factual work-thread checkpoint and optional links.")
    checkpoint.add_argument("--session-id", help="Caller session; defaults to AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")
    checkpoint.add_argument("--json", dest="checkpoint_json", required=True,
                           help="Checkpoint JSON object, or - to read stdin. Phases: " + ", ".join(sorted(PHASES)) + ".")

    thread = subcommands.add_parser("thread", help="Create app agents; find and manage durable work threads.")
    thread_commands = thread.add_subparsers(dest="thread_command", required=True)
    thread_list = thread_commands.add_parser("list")
    thread_list.add_argument("--cwd")
    thread_list.add_argument("--archived", action="store_true")
    thread_search = thread_commands.add_parser("search", help="Search saved messages and context across open and closed threads.")
    thread_search.add_argument("query", help="Up to 10 literal keywords in saved context or a conversation message.")
    thread_search.add_argument("--source", choices=("all", "context", "messages"), default="all",
                               help="Search saved context and messages (default), or either source separately.")
    thread_search.add_argument("--my-messages", action="store_true", help="Match only user messages, excluding saved context and assistant replies.")
    thread_search.add_argument("--cwd")
    thread_search.add_argument("--limit", type=int, default=10)
    thread_search.add_argument("--cursor", help="Continue with the same query and filters using next_cursor.")
    thread_search.add_argument("--app-only", action="store_true", help="Return only app conversations that support automatic inbox wake.")
    for command in (thread_list, thread_search):
        for field in ("repository", "project"):
            options = command.add_mutually_exclusive_group()
            options.add_argument("--" + field, dest=field + "_id", default=argparse.SUPPRESS, metavar="ID")
            options.add_argument("--no-" + field, dest=field + "_id", action="store_const", const=None, default=argparse.SUPPRESS)
    thread_show = thread_commands.add_parser("show")
    thread_show.add_argument("--session-id", help="Caller session; defaults to AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")
    thread_metadata = thread_commands.add_parser("metadata", help="Read metadata for up to 200 threads in one query.")
    thread_metadata.add_argument("--thread-id", dest="thread_ids", action="append", required=True)
    thread_metadata.add_argument("--workspace", help="Limit results to this workspace and its linked worktrees.")
    usage = thread_commands.add_parser("usage", help="Read durable thread token consumption without running a model.")
    usage.add_argument("--session-id", help="Target thread; defaults to the current caller.")
    usage.add_argument("--backfill", action="store_true", help="Recover one bounded native transcript without running a model.")
    usage.add_argument("--transcript-path", help="Explicit native transcript path; requires --backfill and matching native identity.")
    dispatch_history = thread_commands.add_parser("dispatch-history", help="Read saved dispatcher requests and delivery receipts.")
    dispatch_history.add_argument("--session-id", help="Dispatcher; defaults to the current caller.")
    dispatch_history.add_argument("--after", type=int, default=0, help="Event cursor returned by the previous page.")
    dispatch_history.add_argument("--limit", type=int, default=20)
    dispatch_evaluate = thread_commands.add_parser("dispatch-evaluate", help="Export local routing evidence and replay decisions without thread delivery.")
    dispatch_evaluate.add_argument("--session-id", help="Dispatcher; defaults to the current caller.")
    dispatch_evaluate.add_argument("--request-id", help="Inspect one stable request ID.")
    dispatch_evaluate.add_argument("--after", type=int, default=0, help="Request cursor returned by the previous page.")
    dispatch_evaluate.add_argument("--limit", type=int, default=20)
    dispatch_evaluate.add_argument("--live", action="store_true", help="Re-score saved inputs with Jev; never send to app threads.")
    dispatch_evaluate.add_argument("--policy", choices=("baseline", "continuity"), help="Prompt variant; requires --live.")
    dispatch_evaluate.add_argument("--model", help="Jev model; requires --live.")
    dispatch_evaluate.add_argument("--instructions-file", help="Replace classifier instructions with this UTF-8 file; requires --live.")
    for gate in ("confidence", "probability", "margin"):
        dispatch_evaluate.add_argument("--" + gate, type=float, help="Override the saved minimum " + gate + ".")
    dispatch_label = thread_commands.add_parser("dispatch-label", help="Append an evaluation label without rerouting or waking a thread.")
    dispatch_label.add_argument("--session-id", help="Dispatcher; defaults to the current caller.")
    dispatch_label.add_argument("--request-id", required=True)
    dispatch_label.add_argument("--action", choices=("reuse", "new", "dispatcher"), required=True)
    dispatch_label.add_argument("--target-thread", help="Expected destination for reuse.")
    dispatch_label.add_argument("--source", choices=("user", "review"), default="review",
                                help="Use user only for an explicit user-confirmed destination; default review.")
    dispatch_label.add_argument("--note", default="")
    create_agent = thread_commands.add_parser("create", help="Create an independent app agent and route its first request.")
    create_agent.add_argument("--from-session", help="Dispatcher; defaults to the current caller.")
    create_agent.add_argument("--cwd", default=caller_directory())
    create_agent.add_argument("--name", required=True)
    create_agent.add_argument("--client", choices=["codex", "claude", "antigravity", "kimi", "muse"], default="codex")
    create_agent.add_argument("--user-prompt", action="store_true",
                              help="Start a top-level conversation with the literal prompt. Excludes --mode, --reply-required, --interactive and subscription options.")
    create_agent.add_argument("--mode", choices=["orchestration"],
                              help="Record orchestration intent for this creation (default: unspecified).")
    create_agent.add_argument("--workspace-project", dest="workspace_project_id", help="Top-level Project ID, name or root; cwd can be chosen independently.")
    create_agent.add_argument("--model")
    create_agent.add_argument("--effort")
    create_agent.add_argument("--yolo", action="store_true", help="Explicitly authorize full machine access without approval prompts.")
    create_agent.add_argument("--reply-required", action=argparse.BooleanOptionalAction, default=False,
                              help="Require an explicit result reply in addition to any completion subscription (default: no explicit reply).")
    create_agent.add_argument("--interactive", action="store_true", help="Bind public progress to the creating controller before the initial request wakes.")
    create_agent.add_argument("--quiet", action="store_true",
                              help="Create the thread quiet: notify and request attention only for failures, stalls and requests that need the user.")
    creation_subscription = create_agent.add_mutually_exclusive_group()
    creation_subscription.add_argument("--subscribe-terminal", action="store_true",
                                       help="Resume the creator when the assignment finishes or needs attention.")
    creation_subscription.add_argument("--subscribe", action=argparse.BooleanOptionalAction, default=None,
                              help="Resume the creator when the initial request's turn ends (enabled for agent assignments).")
    instructions = create_agent.add_mutually_exclusive_group()
    instructions.add_argument("--system-instructions", metavar="TEXT",
                              help="Fixed system instructions for this thread. Text given here is visible in the "
                                   "process list; use --system-instructions-file for private text.")
    instructions.add_argument("--system-instructions-file", metavar="PATH",
                              help="Read fixed UTF-8 system instructions for this thread from a file.")
    create_agent.add_argument("--primary-agent", metavar="NAME",
                              help="Provider-native primary agent for this thread; see agent-coord thread roles.")
    create_agent.add_argument("prompt", help="Exact initial user request; use - to read stdin.")
    thread_roles = thread_commands.add_parser("roles", help="Show whether a provider supports thread system instructions and primary agents in a folder.")
    thread_roles.add_argument("--client", choices=["codex", "claude", "antigravity", "kimi", "muse"], default="codex")
    thread_roles.add_argument("--cwd", default=caller_directory())
    settings = thread_commands.add_parser("settings", help="Inspect app settings or queue an idle settings change.")
    settings.add_argument("--session-id", required=True, help="Target app conversation.")
    settings.add_argument("--from-session", help="Requester; defaults to the current caller.")
    settings.add_argument("--model")
    settings.add_argument("--effort")
    move = thread_commands.add_parser("move", help="Move an app thread and its working directory together; waits for idle.")
    move.add_argument("--session-id", help="Target conversation; defaults to the current caller.")
    move.add_argument("--from-session", help="Requester; defaults to the current caller.")
    move.add_argument("--cwd", required=True, help="Absolute destination project directory.")
    resume = thread_commands.add_parser("resume", help="Let the current supervisor (the creating orchestrator unless adopted) recover a failed or interrupted app agent for fresh inbox work.")
    resume.add_argument("--session-id", required=True, help="Target app agent.")
    resume.add_argument("--from-session", help="Current supervisor; defaults to the current caller.")
    boundary = resume.add_mutually_exclusive_group(required=True)
    boundary.add_argument("--expected-message-id", type=int, help="Message ID shown for the paused inbox wake.")
    boundary.add_argument("--expected-turn-id", help="Failed or interrupted turn inspected before requesting recovery.")
    resume.add_argument("--reason", help="Why this explicit recovery is safe; saved in the recovery audit.")
    resume.add_argument("--confirm-stopped", action="store_true", help="Attest that native execution stopped after inspecting agent and tool outcomes; requires --reason.")
    interrupt = thread_commands.add_parser("interrupt", help="Current supervisor: interrupt one exact Codex or Claude turn, preserving guarded recovery.")
    interrupt.add_argument("--session-id", required=True, help="Target app agent.")
    interrupt.add_argument("--from-session", help="Current supervisor; defaults to the current caller.")
    interrupt.add_argument("--expected-turn-id", required=True, help="Immutable active turn ID inspected before interruption.")
    interrupt.add_argument("--request-id", required=True, help="Stable idempotency key; reuse exactly when retrying.")
    interrupt.add_argument("--reason", required=True, help="Reason for interruption, retained in the audit.")
    interrupt.add_argument("--wait", type=float, default=5, help="Wait up to 0–30 seconds for confirmation.")
    adopt = thread_commands.add_parser("adopt", help="Adopt selected idle app agents from a supervisor that has ended or been closed; never wakes or stops them.")
    adopt.add_argument("--from-session", help="Successor that adopts the agents; defaults to the current caller.")
    adopt.add_argument("--from-supervisor", required=True, help="Ended or closed supervisor of every selected agent.")
    transfer_supervision = thread_commands.add_parser("transfer-supervision", help="Hand off selected idle app agents you supervise to a successor; never wakes or stops them.")
    transfer_supervision.add_argument("--from-session", help="Current supervisor; defaults to the current caller.")
    transfer_supervision.add_argument("--to-session", required=True, help="Successor that will supervise the agents.")
    for supervision_change in (adopt, transfer_supervision):
        supervision_change.add_argument("--thread", dest="thread_ids", action="append", required=True, help="Direct app agent; repeat for each agent.")
        supervision_change.add_argument("--request-id", required=True, help="Idempotency key; repeating it returns the recorded transfer.")
        supervision_change.add_argument("--reason", required=True, help="Why supervision moves; saved in the transfer audit and notices.")
    supervision_record = thread_commands.add_parser("supervision", help="Show an app agent's creator, current supervisor and supervision transfers.")
    supervision_record.add_argument("--thread", required=True, help="App agent thread.")
    attach_help = "User request: place top-level threads, whether the user or the parent started them, under the parent session; never wakes or stops them."
    attach = thread_commands.add_parser("attach", help=attach_help, description=attach_help)
    attach.add_argument("--parent", required=True, help="Session that becomes the supervising parent; it need not have started the threads.")
    attach.add_argument("--thread", dest="thread_ids", action="append", required=True, help="Thread to place under the parent; repeat for each thread.")
    attach.add_argument("--request-id", required=True, help="Idempotency key; repeating it returns the recorded change.")
    attach.add_argument("--reason", required=True, help="Why the threads move; saved in the supervision audit.")
    permissions = settings.add_mutually_exclusive_group()
    permissions.add_argument("--yolo", dest="yolo", action="store_const", const=True, default=None)
    permissions.add_argument("--default-permissions", dest="yolo", action="store_const", const=False)
    models = thread_commands.add_parser("models", help="Query the running app for supported provider models and effort levels.")
    models.add_argument("--from-session", help="Requester; defaults to the current caller.")
    models.add_argument("--cwd", default=caller_directory())
    models.add_argument("--client", choices=["codex", "claude", "antigravity", "kimi", "muse"], default="codex")
    limits = thread_commands.add_parser("provider-limits", help="Read provider quota windows through the running app.")
    limits.add_argument("--from-session", help="Optional requester; defaults to the current caller when available.")
    limits.add_argument("--cwd", default=caller_directory())
    limits.add_argument("--client", choices=["codex", "claude", "antigravity", "kimi", "muse"], default="codex")
    for control in (create_agent, settings, models, limits, move, resume):
        control.add_argument("--request-id", help="Stable idempotency key; reuse the same key when retrying this request.")
        control.add_argument("--wait", type=float, default=5, help="Wait up to 0–30 seconds for confirmation (default 5).")
    request_status = thread_commands.add_parser("request-status", help="Inspect an app request without repeating it.")
    request_status.add_argument("--request-id", required=True)
    request_status.add_argument("--wait", type=float, default=0)
    cancel_request = thread_commands.add_parser("cancel-request", help="Cancel an app request that has not started.")
    cancel_request.add_argument("--request-id", required=True)
    thread_close = thread_commands.add_parser("close", help="Request lifecycle closure through the Ribbon Field runtime.")
    thread_close.add_argument("--session-id", help="Caller session; defaults to AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")
    thread_close.add_argument("--after-turn", action="store_true", help="Wait for this turn to end; new input cancels a queued close. Use for your own session.")
    for name, help_text in (("close-status", "Inspect a close request without repeating it."),
                            ("cancel-close", "Cancel a queued close before execution starts.")):
        control = thread_commands.add_parser(name, help=help_text)
        control.add_argument("--session-id", help="Caller session; defaults to AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")
    thread_update = thread_commands.add_parser("update")
    thread_update.add_argument("--session-id", help="Caller session; defaults to AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")
    thread_update.add_argument("--title")
    thread_update.add_argument("--if-auto", action="store_true",
                               help="Apply --title only while the title is automatic, recording it as the agent's name.")
    thread_update.add_argument("--workspace-project", dest="workspace_project_id", default=argparse.SUPPRESS, metavar="ID_OR_NAME_OR_ROOT", help="Assign a top-level Project without changing execution cwd.")
    domain_options = thread_update.add_mutually_exclusive_group()
    domain_options.add_argument("--domain", default=argparse.SUPPRESS, help="Set a protected assignment domain.")
    domain_options.add_argument("--no-domain", dest="domain", action="store_const", const=None,
                                default=argparse.SUPPRESS, help="Reset to automatic domain reporting or scope fallback.")
    thread_update.add_argument("--attention", choices=sorted(ATTENTION_STATES))
    quiet_options = thread_update.add_mutually_exclusive_group()
    quiet_options.add_argument("--quiet", dest="quiet", action="store_const", const=True, default=argparse.SUPPRESS,
                               help="Notify and request attention only for failures, stalls and requests that need the user.")
    quiet_options.add_argument("--no-quiet", dest="quiet", action="store_const", const=False, default=argparse.SUPPRESS,
                               help="Restore ordinary notifications and attention.")
    pin_options = thread_update.add_mutually_exclusive_group()
    pin_options.add_argument("--pin", dest="pinned", action="store_const", const=True, default=argparse.SUPPRESS,
                             help="Keep the thread in the Pinned section at the top of the list.")
    pin_options.add_argument("--unpin", dest="pinned", action="store_const", const=False, default=argparse.SUPPRESS,
                             help="Remove the thread from the Pinned section.")
    for field in ("repository", "project"):
        options = thread_update.add_mutually_exclusive_group()
        options.add_argument("--" + field, dest=field + "_id", default=argparse.SUPPRESS, metavar="ID")
        options.add_argument("--no-" + field, dest=field + "_id", action="store_const", const=None, default=argparse.SUPPRESS)

    workspace_project = subcommands.add_parser("workspace-project", help="Manage top-level Projects independently of execution folders and Groups.")
    workspace_commands = workspace_project.add_subparsers(dest="workspace_project_command", required=True)
    workspace_commands.add_parser("list")
    workspace_create = workspace_commands.add_parser("create")
    workspace_create.add_argument("--name", required=True)
    workspace_create.add_argument("--cwd", required=True)
    workspace_create.add_argument("--root", action="append", dest="roots")
    workspace_rename = workspace_commands.add_parser("rename")
    workspace_rename.add_argument("project")
    workspace_rename.add_argument("--name", required=True)

    project = subcommands.add_parser("project", help="Create or list named projects independent of repositories.")
    project_commands = project.add_subparsers(dest="project_command", required=True)
    project_commands.add_parser("list")
    project_create = project_commands.add_parser("create")
    project_create.add_argument("--name", required=True)
    project_create.add_argument("--cwd", default=caller_directory(), help="Project directory that owns this group (default: current directory).")
    role = subcommands.add_parser("role", help="List or create workspace roles and appoint, transfer, or release holders.")
    role_commands = role.add_subparsers(dest="role_command", required=True)
    role_list = role_commands.add_parser("list", help="Show roles in the caller's workspace and their holders.")
    role_create = role_commands.add_parser("create", help="Create a role held by the caller.")
    role_create.add_argument("--name", required=True, help="User-facing role name, for example a lead's position.")
    role_appoint = role_commands.add_parser("appoint", help="Appoint a live conversation to a vacant or held role.")
    role_appoint.add_argument("--role", required=True, help="Workspace role name.")
    role_appoint.add_argument("--cwd", default=caller_directory(), help="Directory from which to resolve the role.")
    role_appoint.add_argument("--holder", help="Live session to appoint; defaults to the caller.")
    role_appoint.add_argument("--reason", required=True, help="Saved in the appointment history and notices.")
    role_appoint.add_argument("--request-id", help="Reuse the same key and arguments after an uncertain response.")
    role_transfer = role_commands.add_parser("transfer", help="Hand the caller's role and its agents to another session.")
    role_transfer.add_argument("--to-session", required=True, help="Live session that becomes the holder.")
    role_release = role_commands.add_parser("release", help="Vacate the caller's role; its agents pass to the user.")
    role_replace = role_commands.add_parser("replace", help="Create a fresh app conversation and transfer a role's duties to it.")
    role_replace.add_argument("--role", required=True, help="Workspace role name.")
    role_replace.add_argument("--cwd", default=caller_directory(), help="Directory from which to resolve the role.")
    role_replace.add_argument("--instructions-file", required=True, help="UTF-8 file to bind verbatim as system instructions.")
    role_replace.add_argument("--reason", required=True, help="Saved in the appointment history.")
    role_replace.add_argument("--request-id", required=True, help="Unique operation ID. Reuse it on retries.")
    for role_change in (role_transfer, role_release):
        role_change.add_argument("--reason", required=True, help="Saved in the appointment history and notices.")
    for role_command in (role_list, role_create, role_appoint, role_transfer, role_release):
        role_command.add_argument("--from-session", help="Caller; defaults to the current caller session.")
    repository = subcommands.add_parser("repository", help="List or register Git repositories without changing a workspace.")
    repository_commands = repository.add_subparsers(dest="repository_command", required=True)
    repository_commands.add_parser("list")
    repository_add = repository_commands.add_parser("add")
    repository_add.add_argument("--path", required=True)

    begin = subcommands.add_parser(
        "begin-work", help="Declare an intended write scope and optional Beads work."
    )
    begin.add_argument("--session-id", help="Caller session; defaults to AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")
    begin.add_argument(
        "--bead",
        help="Optional claimed in-progress Beads issue for durable task identity.",
    )
    begin.add_argument("--scope", action="append", required=True)
    begin.add_argument(
        "--activity",
        choices=["planning", "implementing", "validating"],
        default="implementing",
    )
    begin.add_argument(
        "--lease-mode",
        choices=["write", "validation"],
        default="write",
        help="Reserve the declaration for editing or validation-only stability.",
    )

    end_work = subcommands.add_parser("end-work", help="Release a work declaration.")
    end_work.add_argument("--session-id", help="Caller session; defaults to AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")

    unregister = subcommands.add_parser("unregister", help="Mark a session offline.")
    unregister.add_argument("--session-id", help="Caller session; defaults to AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")

    list_parser = subcommands.add_parser("list", help="List known sessions.")
    list_parser.add_argument("--cwd", default=caller_directory())
    list_parser.add_argument(
        "--relevant", action="store_true",
        help="Show sessions with work or an active turn, excluding the current caller when known.",
    )
    list_parser.add_argument("--include-offline", action="store_true")

    conflicts = subcommands.add_parser(
        "conflicts", help="Check a session's work scope."
    )
    conflicts.add_argument("--session-id", help="Caller session; defaults to AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")

    send = subcommands.add_parser("send", help="Send a durable message.")
    send.add_argument("--from-session", help="Sender; defaults to the current caller session.")
    target = send.add_mutually_exclusive_group(required=True)
    target.add_argument("--session")
    target.add_argument("--bead")
    send.add_argument(
        "--classification",
        choices=["action_required", "deferred", "informational", "closure"],
        default="action_required",
        help=("action_required may wake the agent (default); deferred enters its next context without waking; "
              "informational stays in history; closure withdraws pending instructions."),
    )
    reply_choice = send.add_mutually_exclusive_group(required=True)
    reply_choice.add_argument(
        "--reply-required",
        action="store_true",
        help=(
            "Choose --reply-required or --no-reply-required explicitly. "
            "To answer an existing message, use reply --message-id <id> instead."
        ),
    )
    reply_choice.add_argument(
        "--no-reply-required", dest="reply_required", action="store_false",
        help="Deliver the message without requesting a conversational reply.",
    )
    send.add_argument("--request-id", help="Stable ID for retrying this exact send without duplicates.")
    send.add_argument("--thread-id")
    send.add_argument("message", help="Message body; use - to read stdin.")

    ask = subcommands.add_parser(
        "ask", help="Ask the user for a decision, action, approval, review or resource; the resolution arrives as an inbox message.")
    ask.add_argument("--from-session", help="Asking session; defaults to the current caller session.")
    ask.add_argument("question", nargs="?", help="Title of the ask, shown to the user; use - to read stdin.")
    ask.add_argument("--kind", choices=("decision", "action", "approval", "review", "request"),
                     help="decision (default): choose or answer. action: something only the user can do. "
                          "approval: permission beyond your authorization. review: read, verify or try a result. "
                          "request: a tool, dataset, account, credential, budget or access that would materially improve the result.")
    ask.add_argument("--option", action="append", dest="options", metavar="TEXT",
                     help="Offer an answer choice for a decision; repeat for each option. Free text is always allowed.")
    ask.add_argument("--fields-json", help="JSON field definitions, either an array or a data_schema object containing fields.")
    ask_mode = ask.add_mutually_exclusive_group()
    ask_mode.add_argument("--blocking", action="store_true", default=None,
                          help="You cannot make useful progress without the resolution. End your turn after asking unless you --wait.")
    ask_mode.add_argument("--non-blocking", dest="blocking", action="store_false",
                          help="Keep working on a stated default; the resolution arrives later as a normal message.")
    ask.add_argument("--context", help="Why you ask and, for a non-blocking ask, the default you will proceed with.")
    ask.add_argument("--unblocks", help="What resolving the ask enables. Required for an action or request; "
                                        "for a request, state the expected gain and what you do without it.")
    ask.add_argument("--effort", type=int, dest="effort_minutes", metavar="MINUTES",
                     help="Your estimate of the user's time, in minutes.")
    ask.add_argument("--link", help="Where the user acts: an HTTPS URL, an agentcoord:// link or an absolute file path.")
    ask.add_argument("--due", dest="due_at", metavar="TIME",
                     help="A real external deadline as Unix seconds or ISO 8601; a date alone means the end of that local day.")
    ask.add_argument("--project", help="Grouping label; defaults to the asking thread's project.")
    ask.add_argument("--request-id", help="Stable ID for retrying this exact ask; the same session and ID return the existing ask, "
                          "as does the same ID on an open ask of the role you hold.")
    ask.add_argument("--supersedes", type=int, metavar="ASK_ID", help="Withdraw an open ask you own when creating this one.")
    ask.add_argument("--wait", type=float, nargs="?", const=0.0, metavar="SECONDS",
                     help="Block a blocking ask until it is resolved; omit SECONDS to wait indefinitely.")
    ask.add_argument("--withdraw", type=int, metavar="ASK_ID", help="Withdraw an open ask you own instead of creating one: your own ask, "
                          "or an ask of the role you hold, whichever holder filed it.")
    ask.add_argument("--reopen", type=int, metavar="ASK_ID", help="Reopen a dismissed ask, as the user.")
    ask.add_argument("--show", type=int, metavar="ASK_ID", help="Show one ask with its derived states. Read-only.")
    ask.add_argument("--list", action="store_true", dest="list_asks", help="List the open asks you own instead of creating one, including those of the role you hold.")
    ask.add_argument("--all-sessions", action="store_true",
                     help="With --list: include asks filed by every session, so you can check before filing your own. Read-only.")
    ask.add_argument("--status", choices=("open", "resolved", "withdrawn", "all"),
                     help="With --list: select by status; defaults to open.")
    ask.add_argument("--since", metavar="TIME",
                     help="With --list or --metrics: only asks created at or after this Unix time or ISO 8601 time.")
    ask.add_argument("--metrics", action="store_true",
                     help="Report resolution latency, closure, rewrites, requests, blocked hours and stale asks. Read-only.")

    reply = subcommands.add_parser("reply", help="Answer a message without requesting another reply.")
    reply.add_argument("--from-session", help="Sender; defaults to the current caller session.")
    reply.add_argument("--message-id", type=int, required=True, help="Message being answered; recipient and thread are derived from it.")
    reply.add_argument("--request-id", help="Stable ID for retrying this exact reply without duplicates.")
    reply.add_argument("message", help="Reply body; use - to read stdin.")

    handoff = subcommands.add_parser(
        "handoff", help="Atomically transfer a whole work declaration."
    )
    handoff.add_argument("--from-session", help="Sender; defaults to the current caller session.")
    handoff.add_argument(
        "--session", "--to-session", dest="recipient_session_id", required=True
    )
    handoff.add_argument("--bead", "--target-bead", dest="target_bead_id")
    handoff.add_argument(
        "--scope",
        action="append",
        help="Optional exact repetition of every current scope; subsets are rejected.",
    )
    handoff.add_argument("--patch-label", required=True)
    handoff.add_argument("--validation-boundary", required=True)
    handoff.add_argument("--validation-responsibility", required=True)
    handoff.add_argument("--mode", required=True, choices=["write", "validation"])
    handoff.add_argument("--thread-id")

    inbox = subcommands.add_parser("inbox", help="Read durable messages.")
    inbox.add_argument("--session-id", help="Caller session; defaults to AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")
    inbox_mode = inbox.add_mutually_exclusive_group()
    inbox_mode.add_argument("--all", action="store_true", dest="include_delivered")
    inbox_mode.add_argument(
        "--unread",
        action="store_true",
        help="Show messages still awaiting delivery, including uncertain delivery attempts.",
    )
    inbox.add_argument("--peek", action="store_true")
    inbox.add_argument(
        "--wait",
        action="store_true",
        help=(
            "Block until a message arrives, waiting indefinitely unless "
            "--timeout is given. Incompatible with --all."
        ),
    )
    inbox.add_argument(
        "--timeout",
        type=float,
        metavar="SECONDS",
        help="Only valid with --wait. Positive number of seconds to wait.",
    )
    inbox.add_argument("--full", action="store_true", help="Return full delivery metadata for each message.")

    message = subcommands.add_parser("message", help="Read a bounded message page and its delivery status.")
    message.add_argument("--session-id", help="Sender or recipient; defaults to the current caller.")
    message.add_argument("--message-id", type=int, required=True)
    message.add_argument("--offset", type=int, default=0)
    message.add_argument("--limit", type=int, default=8000)
    message.add_argument("--peek", action="store_true", help="Inspect without consuming recipient delivery.")

    metrics = subcommands.add_parser("message-metrics", help="Inspect bounded, content-free delivery measurements.")
    metrics.add_argument("--session-id", help="Recipient session; defaults to the current caller.")

    diagnostics = subcommands.add_parser("diagnostics", help="Inspect recorded Ribbon Field diagnostics.")
    diagnostic_commands = diagnostics.add_subparsers(dest="diagnostics_command", required=True)
    errors = diagnostic_commands.add_parser(
        "errors", help="List or acknowledge the error alerts the interface showed.",
        description="Each distinct interface error alert is kept once, with a count of its occurrences. "
                    "An acknowledged alert becomes untriaged again when it recurs.")
    errors.add_argument("--untriaged", action="store_true",
                        help="Only alerts never acknowledged, or seen again since their acknowledgement.")
    errors.add_argument("--severity", choices=["defect", "validation", "busy", "all"], default="all")
    errors.add_argument("--limit", type=int, default=50)
    errors.add_argument("--ack", metavar="FINGERPRINT", help="Acknowledge one alert; a unique prefix of 6 or more characters is accepted.")
    errors.add_argument("--note", help="The triage outcome recorded with --ack.")
    errors.add_argument("--reclassify", choices=["defect", "validation", "busy"],
                        help="With --ack, the severity this fingerprint keeps on later occurrences.")

    retention = diagnostic_commands.add_parser(
        "retention", help="Inspect or apply bounded retention of runtime payloads, the update snapshot, "
                          "diagnostic artifacts, Antigravity provider state and transcript size.",
        description="Without --apply this reports what would be removed and changes nothing. Retention reaches "
                    "only superseded runtime payloads, the rollback snapshot of a settled update, the reports and "
                    "analysis directories beside the database, and Antigravity's native sessions and skill "
                    "snapshots, and it compresses transcript record files. A payload named by a runtime record or a "
                    "live process, and any entry modified within seven days or in use by a live process, is always kept. An Antigravity session is "
                    "removed only after its thread stayed archived for 14 days; reopening the thread starts a new "
                    "session. Transcripts are never removed; a record file no save touched for seven days is "
                    "compressed losslessly and read as before. A submission receipt completed over a day ago "
                    "keeps its message and turn identity but not its input images or echoed turn items.")
    retention.add_argument("--apply", action="store_true", help="Remove what the inspection lists as removable.")
    retention.add_argument("--only", action="append", choices=["payloads", "reports", "analysis", "update-backup",
                                                               "antigravity-sessions", "antigravity-skills",
                                                               "submission-receipts", "transcripts"],
                           help="Limit --apply to one class; repeat for several.")
    retention.add_argument("--automatic", choices=["on", "off"],
                           help="Let the runtime enforce the reports and analysis limits daily. "
                                "Payload retention is always automatic.")
    retention.add_argument("--journal", action="store_true", help="Show recorded retention outcomes, newest last.")

    acknowledge = subcommands.add_parser("ack", help="Obsolete compatibility command; receipts are automatic.")
    acknowledge.add_argument("--session-id", help="Caller session; defaults to AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")
    acknowledge_target = acknowledge.add_mutually_exclusive_group(required=True)
    acknowledge_target.add_argument("--message-id", type=int)
    acknowledge_target.add_argument("--all-unread", action="store_true")

    delegate = subcommands.add_parser(
        "delegate", help="Launch scoped work in an Agent Coord-managed terminal worker."
    )
    delegate.add_argument("--from-session", help="Sender; defaults to the current caller session.")
    delegate.add_argument("--cwd", default=caller_directory())
    delegate.add_argument(
        "--bead", help="Optional open, ready, and unclaimed Beads issue."
    )
    delegate.add_argument("--scope", action="append", required=True)
    delegate.add_argument(
        "--client",
        choices=["claude", "codex"],
        default="codex",
        help="Select the child client. Defaults to codex.",
    )
    delegate.add_argument(
        "--runtime",
        choices=["managed-pty", "zellij"],
        help=(
            "Host the persistent child in an Agent Coord-owned PTY (default) "
            "or a compatibility Zellij pane."
        ),
    )
    delegate.add_argument(
        "--zellij-session", help="Zellij compatibility runtime session name."
    )
    delegate.add_argument(
        "--name",
        dest="pane_name",
        metavar="WORKER_NAME",
        help="Durable worker name (and Zellij pane name when applicable).",
    )
    delegate.add_argument(
        "--floating",
        action="store_true",
        help="Use a floating pane with the Zellij compatibility runtime.",
    )
    delegate.add_argument("--width", default="90%")
    delegate.add_argument("--height", default="85%")
    delegate.add_argument(
        "--lease-mode",
        choices=["write", "validation"],
        default="write",
        help="Launch an editing worker or a validation-only worker.",
    )
    delegate.add_argument(
        "--model",
        help="Select the model for the child agent process.",
    )
    delegate.add_argument(
        "--effort",
        "--reasoning-effort",
        dest="reasoning_effort",
        metavar="LEVEL",
        help="Select child effort (model_reasoning_effort for Codex).",
    )
    delegate.add_argument(
        "--yolo",
        action="store_true",
        help="Explicitly bypass the selected client's permission safeguards.",
    )
    delegate.add_argument(
        "--bypass-hook-trust",
        action="store_true",
        help=(
            "Codex only: run enabled hooks without persisted trust after "
            "reviewing every hook in the target repository."
        ),
    )
    delegate.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and print the launch plan without mutation.",
    )
    delegate.add_argument("prompt", help="Specific instructions for the child agent.")

    delegation = subcommands.add_parser(
        "delegation", help="Inspect or finish durable delegation state."
    )
    delegation_commands = delegation.add_subparsers(
        dest="delegation_command", required=True
    )
    delegation_status = delegation_commands.add_parser(
        "status", help="Show one delegation."
    )
    delegation_status.add_argument("--delegation-id", required=True)
    delegation_list = delegation_commands.add_parser("list", help="List delegations.")
    delegation_list.add_argument("--parent-session")
    delegation_list.add_argument("--active", action="store_true")
    delegation_finish = delegation_commands.add_parser(
        "finish", help="Record a child result and notify its parent."
    )
    delegation_finish.add_argument("--delegation-id", required=True)
    delegation_finish.add_argument("--session-id", help="Caller session; defaults to AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")
    delegation_finish.add_argument(
        "--outcome", required=True, choices=["completed", "failed"]
    )
    delegation_finish.add_argument("--message", required=True)
    delegation_cancel = delegation_commands.add_parser(
        "cancel", help="Mark an active delegation as failed from its parent."
    )
    delegation_cancel.add_argument("--delegation-id", required=True)
    delegation_cancel.add_argument("--from-session", help="Sender; defaults to the current caller session.")
    delegation_cancel.add_argument("--message", required=True)
    delegation_supervise = delegation_commands.add_parser(
        "supervise", help="Run a managed PTY delegation supervisor."
    )
    delegation_supervise.add_argument("--delegation-id", required=True)
    delegation_supervise.add_argument("--poll-interval", type=float, default=0.25)
    delegation_logs = delegation_commands.add_parser(
        "logs", help="Read recent persisted delegation output."
    )
    delegation_logs.add_argument("--delegation-id", required=True)
    delegation_logs.add_argument("--tail-bytes", type=int, default=64 * 1024)

    wake_zellij = subcommands.add_parser(
        "wake-zellij", help="Manage opt-in wake-up for a Zellij agent pane."
    )
    wake_commands = wake_zellij.add_subparsers(dest="wake_command", required=True)
    wake_enable = wake_commands.add_parser(
        "enable", help="Register this pane and start its detached wake watcher."
    )
    wake_enable.add_argument("--session-id", help="Caller session; defaults to AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")
    wake_enable.add_argument("--zellij-session")
    wake_enable.add_argument("--pane-id")
    wake_status = wake_commands.add_parser("status", help="Show wake registration.")
    wake_status.add_argument("--session-id", help="Caller session; defaults to AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")
    wake_disable = wake_commands.add_parser(
        "disable", help="Disable wake-up for a session."
    )
    wake_disable.add_argument("--session-id", help="Caller session; defaults to AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")
    wake_watch = wake_commands.add_parser(
        "watch", help="Run the receiver-side watcher in the foreground."
    )
    wake_watch.add_argument("--session-id", help="Caller session; defaults to AGENT_COORD_SESSION_ID or CODEX_THREAD_ID.")
    wake_watch.add_argument("--once", action="store_true")
    wake_watch.add_argument("--poll-interval", type=float, default=0.5)

    ui = subcommands.add_parser(
        "ui", help="Create and manage Codex browser sessions and monitor coordination."
    )
    ui.add_argument("--host", default="127.0.0.1", help="Loopback bind address.")
    ui.add_argument("--port", type=int, default=8765, help="Local HTTP port.")
    ui.add_argument("--tailscale", "--tailscale-serve", action="store_true", help="Enable private Tailscale HTTPS; pair devices from the local UI.")
    ui.add_argument("--tailscale-port", type=int, default=443, help="Tailscale HTTPS port (default: 443).")
    ui.add_argument(
        "--parent-session", help="Only show this parent and its delegations."
    )
    ui.add_argument(
        "--cwd",
        "--repo",
        dest="ui_cwd",
        metavar="PATH",
        help="Show workspaces in this directory and its descendants, including repository worktrees.",
    )
    ui.add_argument(
        "--no-browser", action="store_true", help="Do not open the local URL."
    )
    navigation = ui.add_subparsers(dest="ui_command")
    for name in ("link", "open"):
        target = navigation.add_parser(name, help="Get an app link." if name == "link" else "Launch or focus the macOS app at a view.")
        for key in ("project", "repository"):
            choices = target.add_mutually_exclusive_group()
            choices.add_argument("--" + key, help="Exact name or ID" + (", or repository root path." if key == "repository" else "."))
            choices.add_argument("--no-" + key, dest=key, action="store_const", const="__none__")
        target.add_argument("--view", help="Saved view name or ID (or All work).")
        target.add_argument("--thread", help="Thread/session ID.")
        if name == "open":
            target.add_argument("--from-session", help="Target the window that sent this session's latest message.")
            target.add_argument("--wait", type=float, default=5, metavar="SECONDS", help="Wait up to 0–30 seconds for display acknowledgement (default 5).")
    interactive = subcommands.add_parser("session-control", help="Durable owner-routed interactive controls for an app agent you created.")
    interactive.add_argument("action", choices=("watch", "snapshot", "poll", "submit", "interrupt"))
    interactive.add_argument("--thread", help="Conversation ID; required except for poll.")
    interactive.add_argument("--cursor", action="append", default=[], metavar="THREAD[:AFTER[:STATE]]",
                             help="poll only: a watched conversation, its event cursor and the state marker last "
                                  "received; repeat for each conversation.")
    interactive.add_argument("--from-session")
    interactive.add_argument("--expected-turn-id", help="Exact active turn; omit only when submitting to an idle conversation.")
    interactive.add_argument("--message", help="User input; - reads stdin.")
    interactive.add_argument("--adopt", action="store_true", help="Explicitly authorize this caller to control an existing app conversation; watch only.")
    interactive.add_argument("--request-id")
    interactive.add_argument("--after", type=int, default=0)
    interactive.add_argument("--wait", type=float, default=0)
    for mutation in (register, activity, checkpoint, thread_update, begin, end_work, unregister, send, reply, acknowledge):
        mutation.add_argument("--full", action="store_true", help="Return the complete result instead of a compact receipt.")
    return parser


def _artifact_retention(arguments: argparse.Namespace) -> Any:
    """Filesystem maintenance beside the database. Only Antigravity retention opens an existing database."""
    from . import artifact_retention, provider_retention, runtime_update
    from .store import CoordinationStore, default_database_path

    database = Path(arguments.db).expanduser() if arguments.db else default_database_path()
    if arguments.only and not arguments.apply:
        raise CoordinationError("--only applies to --apply.")
    try:
        if arguments.automatic is not None:
            policy = artifact_retention.load_policy(database)
            policy["automatic"] = arguments.automatic == "on"
            artifact_retention.save_policy(database, policy)
        if arguments.journal:
            runtime_directory = artifact_retention.runtime_directory_path(database)
            return {"journal_path": str(artifact_retention.journal_path(runtime_directory)),
                    "entries": artifact_retention.read_journal(runtime_directory)}
        targets = set(arguments.only or ())
        artifact_targets = targets & {"payloads", *artifact_retention.DIRECTORY_DEFAULTS}
        provider_targets = targets & set(provider_retention.TARGETS)
        everything = not targets
        runtime_directory = artifact_retention.runtime_directory_path(database)

        def provider(operation):
            # Antigravity retention reads thread state; it never creates a database.
            if not database.exists():
                return {"status": "absent", "reason": "No database exists.", "reclaimed_bytes": 0,
                        "reclaimable_bytes": 0}
            try:
                return operation(CoordinationStore(database))
            except CoordinationError as error:
                return {"status": "unavailable", "reason": str(error), "reclaimed_bytes": 0, "reclaimable_bytes": 0}

        if arguments.apply:
            report = (artifact_retention.enforce(database, targets=artifact_targets, surface="command")
                      if everything or artifact_targets else {"reclaimed_bytes": 0})
            if everything or "update-backup" in targets:
                outcome = runtime_update.discard_settled_backup(runtime_directory)
                if outcome["status"] != "absent":
                    artifact_retention.record_outcome(
                        runtime_directory, surface="command", operation="update-backup",
                        outcome="completed" if outcome["status"] == "removed" else "skipped",
                        reason=outcome["reason"], removed=outcome["removed"], reclaimed_bytes=outcome["reclaimed_bytes"])
                report["update_backup"] = outcome
                report["reclaimed_bytes"] += outcome["reclaimed_bytes"]
            if everything or provider_targets:
                report["provider"] = provider(lambda store: provider_retention.enforce(
                    store, runtime_directory, targets=provider_targets or None, surface="command"))
                report["reclaimed_bytes"] += report["provider"]["reclaimed_bytes"]
            return report
        report = artifact_retention.inspect(database)
        report["update_backup"] = runtime_update.discard_settled_backup(runtime_directory, dry_run=True)
        report["provider"] = provider(provider_retention.inspect)
        report["reclaimable_bytes"] += (report["update_backup"].get("reclaimable_bytes", 0)
                                        + report["provider"]["reclaimable_bytes"])
        return report
    except artifact_retention.RetentionPolicyError as error:
        raise CoordinationError(str(error)) from error


def creation_binding(store, arguments):
    """Stage CLI instructions privately; the queued request carries only their digest."""
    from . import instruction_bindings
    text = arguments.system_instructions
    if arguments.system_instructions_file is not None:
        text = instruction_bindings.read_instruction_file(arguments.system_instructions_file)
    text = instruction_bindings.normalize_text(text)
    if text is None and arguments.system_instructions is not None or (
            text is None and arguments.system_instructions_file is not None):
        raise CoordinationError("System instructions must contain text.")
    binding = instruction_bindings.stage(store, text) if text is not None else {}
    if arguments.primary_agent is not None:
        binding["primary_agent"] = arguments.primary_agent
    return binding


def replace_role(arguments):
    from . import desktop_runtime, instruction_bindings
    from .store import default_database_path

    text = instruction_bindings.read_instruction_file(arguments.instructions_file)
    directory = Path(arguments.cwd).expanduser().resolve()
    database = Path(arguments.db or default_database_path()).expanduser().resolve()
    request = {"role": arguments.role, "cwd": str(directory), "reason": arguments.reason,
               "request_id": arguments.request_id, "instructions": text, "requester": caller_session()}
    try:
        owner = desktop_runtime.discover(database, timeout=5)
        if owner is None:
            raise CoordinationError("Start the Ribbon Field runtime before replacing a role holder.")
        return desktop_runtime.control(owner, "role-replace", timeout=120, request=request)["receipt"]
    except CoordinationError:
        raise
    except (OSError, ValueError, RuntimeError) as error:
        if str(error) == "Unknown runtime control action.":
            raise CoordinationError("The running Ribbon Field backend needs an update to replace role holders.") from error
        if isinstance(error, RuntimeError):
            raise CoordinationError(str(error)) from error
        from .entrypoint import close_http_errors
        close_http_errors(error)
        raise CoordinationError("Role replacement outcome unavailable. Retry with the same request ID and file: "
                                + str(error)) from error


def run(arguments: argparse.Namespace, *, store=None) -> Any:
    bind_command_caller(arguments)
    command = arguments.command
    if command == "role" and arguments.role_command == "replace":
        return replace_role(arguments)
    if command == "schedule":
        from .schedule_cli import execute as execute_schedule
        return execute_schedule(arguments, store or CoordinationStore(arguments.db))
    if command in {"external-work", "integration"}:
        from .external_work_control import run as run_external_work
        return run_external_work(arguments)
    if command == "install-cli":
        return install_cli(arguments.bin_dir)
    if command == "diagnostics" and arguments.diagnostics_command == "retention":
        return _artifact_retention(arguments)
    if command == "antigravity":
        if arguments.antigravity_command == "record-credits":
            from .provider_limits import record_antigravity_credits
            if sys.stdin.isatty():
                raise CoordinationError("Pipe the JSON output of agy -p /credits --output-format json into this command.")
            return record_antigravity_credits(store or CoordinationStore(arguments.db), sys.stdin.buffer)
        from .antigravity_setup import run_setup
        return run_setup(store or CoordinationStore(arguments.db), arguments.antigravity_command)
    for field in ("session_id", "from_session"):
        if hasattr(arguments, field) and not getattr(arguments, field):
            # ui open's origin is an optional window hint, not a required caller.
            identity = caller_session()
            settings_read = (command == "thread" and arguments.thread_command == "settings"
                             and all(getattr(arguments, key) is None for key in ("model", "effort", "yolo")))
            limits_read = command == "thread" and arguments.thread_command == "provider-limits"
            if not identity and command != "ui" and not (settings_read or limits_read or ask_without_identity(arguments)):
                flag = "--" + field.replace("_", "-")
                raise CoordinationError(f"No caller session. Pass {flag}, or set AGENT_COORD_SESSION_ID (Codex also supports CODEX_THREAD_ID).")
            setattr(arguments, field, identity)
    if command == "thread" and arguments.thread_command in {"dispatch-evaluate", "dispatch-label"}:
        # Evaluation must not initialize/migrate the app store or resume a provider.
        import sqlite3
        from .dispatch_evaluation import evaluate, label_request
        try:
            if arguments.thread_command == "dispatch-label":
                return label_request(arguments.db, arguments.session_id, arguments.request_id, arguments.action,
                                     target_id=arguments.target_thread, source=arguments.source, note=arguments.note)
            overrides = {"min_" + key: getattr(arguments, key) for key in ("confidence", "probability", "margin")
                         if getattr(arguments, key) is not None}
            if arguments.policy:
                overrides["name"] = arguments.policy
            if arguments.model:
                overrides["model"] = arguments.model
            instructions = None
            if arguments.instructions_file:
                with Path(arguments.instructions_file).expanduser().open(encoding="utf-8") as stream:
                    instructions = stream.read(64001)
                if not instructions.strip() or len(instructions) > 64000:
                    raise CoordinationError("Classifier instructions must contain 1–64000 characters.")
            return evaluate(arguments.db, arguments.session_id, after=arguments.after, limit=arguments.limit,
                            request_id=arguments.request_id, overrides=overrides, live=arguments.live, instructions=instructions)
        except (OSError, sqlite3.Error, ValueError) as exc:
            raise CoordinationError("Cannot evaluate routing records: " + str(exc)) from exc
    store = store or CoordinationStore(arguments.db)
    if command == "transcript-compact":
        if len(arguments.thread) > 32:
            raise CoordinationError("At most 32 threads can be compacted in one request.")
        removed = 0
        for tid in dict.fromkeys(arguments.thread):
            removed += store.transcripts.compact_thread(tid, min_dead_bytes=16384, dead_fraction=0.01,
                                                        include_active=arguments.include_active)
        return {"threads_examined": len(set(arguments.thread)), "unlinked_allocated_bytes": removed}
    if command == "activity":
        from .activity import ActivityStore
        from .activity_api import read_activity_history, query_arguments, QUERY_FIELDS
        if arguments.activity_command == "settings":
            return store.threads.activity.settings()
        if arguments.activity_command == "history":
            return read_activity_history(store, arguments.thread_id, start=arguments.start, end=arguments.end,
                                         limit=arguments.limit, cursor=arguments.cursor, allowed_cwd=arguments.workspace)
        values = {key: getattr(arguments, key) for key in QUERY_FIELDS if getattr(arguments, key, None) is not None}
        return store.threads.activity.query(**query_arguments(values), allowed_cwd=arguments.workspace)
    if command == "sidecar":
        from .sidecars import Sidecars
        watches = Sidecars(store)
        operation = arguments.sidecar_command
        if operation == "attach":
            payload = {key: getattr(arguments, key) for key in ("purpose", "mode", "context_mode", "continuous", "existing_id", "client", "model", "effort", "yolo", "max_reviews", "max_interventions", "include_silent", "quiet_start", "quiet_end")}
            payload["target_id"] = arguments.target
            control = AppControl(store)
            receipt = control.request("sidecar", arguments.from_session, payload, request_id=arguments.request_id)
            return control.status(receipt["request_id"], wait=arguments.wait)
        if operation == "list":
            return watches.list(arguments.target or arguments.session_id)
        if operation == "show":
            return watches.get(arguments.watch_id, arguments.session_id)
        if operation == "evidence":
            return watches.evidence(arguments.watch_id, arguments.review, arguments.session_id)
        if operation == "report":
            return watches.report(arguments.watch_id, arguments.review, arguments.session_id,
                                  verdict=arguments.verdict, finding=arguments.finding, message=arguments.message,
                                  resolve_held=arguments.resolve_held)
        return watches.change(arguments.watch_id, operation, caller=arguments.session_id)
    if command in {"subscribe", "subscription"}:
        from .event_subscriptions import EventSubscriptions
        subscriptions = EventSubscriptions(store)
        if command == "subscribe":
            turns = []
            for value in arguments.turn:
                session_id, separator, turn_id = value.partition(":")
                if not separator or not session_id or not turn_id:
                    raise CoordinationError("Use --turn SESSION_ID:TURN_ID.")
                turns.append({"session_id": session_id, "turn_id": turn_id})
            return subscriptions.create(arguments.session_id, sessions=arguments.watched_sessions,
                                        turns=turns, jobs=arguments.job, terminal_sessions=arguments.terminal_session, mode=arguments.mode,
                                        continuation=arguments.continuation, timeout=arguments.timeout,
                                        subscription_id=arguments.subscription_id)
        if arguments.subscription_command == "list":
            return subscriptions.list(arguments.session_id)
        if arguments.subscription_command == "show":
            return subscriptions.get(arguments.session_id, arguments.subscription_id)
        return subscriptions.cancel(arguments.session_id, arguments.subscription_id)
    if command == "job":
        from .jobs import ManagedJobs
        jobs = ManagedJobs(store)
        if arguments.job_command == "start":
            if arguments.continuation and not arguments.wake_self:
                raise CoordinationError("--continue requires --wake-self.")
            argv = arguments.argv[1:] if arguments.argv[:1] == ["--"] else arguments.argv
            record = jobs.create(arguments.session_id, argv, cwd=arguments.cwd,
                                 timeout=arguments.timeout, job_id=arguments.job_id)
            subscription = None
            if arguments.wake_self:
                import uuid
                from .event_subscriptions import EventSubscriptions
                # Save the continuation before a fast command can finish. The
                # deterministic ID keeps retries from scheduling another wake.
                subscription_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "agent-coord:job:" + record["id"]))
                subscription = EventSubscriptions(store).create(arguments.session_id, jobs=[record["id"]],
                                                                 continuation=arguments.continuation,
                                                                 subscription_id=subscription_id)
            result = jobs.launch(arguments.session_id, record["id"])
            return {**result, "subscription": subscription}
        if arguments.job_command == "list":
            return jobs.list(arguments.session_id)
        if arguments.job_command == "show":
            return jobs.get(arguments.session_id, arguments.job_id)
        if arguments.job_command == "cancel":
            return jobs.cancel(arguments.session_id, arguments.job_id)
        return jobs.logs(arguments.session_id, arguments.job_id, offset=arguments.offset, limit=arguments.limit)
    if command == "register":
        return store.register(
            session_id=arguments.session_id,
            client=arguments.client,
            cwd=find_repository_root(arguments.cwd),
            name=arguments.name,
            project_cwd=arguments.cwd,
        )
    if command == "status":
        return store.get_session(arguments.session_id)
    if command == "set-activity":
        return store.touch(arguments.session_id, arguments.activity)
    if command == "turn":
        return store.threads.request_silent_completion(arguments.session_id, turn_key=arguments.turn_key)
    if command == "checkpoint":
        raw = read_input(100001) if arguments.checkpoint_json == "-" else arguments.checkpoint_json
        if len(raw) > 100000:
            raise CoordinationError("Checkpoint JSON is too large.")
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise CoordinationError("Checkpoint must be valid JSON.") from exc
        return store.threads.checkpoint(arguments.session_id, payload)
    if command == "thread":
        if arguments.thread_command == "metadata":
            from .observer_queries import metadata
            return metadata(store, arguments.thread_ids, allowed_cwd=arguments.workspace)
        if arguments.thread_command == "usage":
            if arguments.transcript_path and not arguments.backfill:
                raise CoordinationError("--transcript-path requires --backfill.")
            if arguments.backfill:
                return store.usage.backfill(arguments.session_id, transcript_path=arguments.transcript_path)
            return store.usage.summary(arguments.session_id)
        if arguments.thread_command == "dispatch-history":
            from .dispatch_runtime import routing_history
            return routing_history(store, arguments.session_id, after=arguments.after, limit=arguments.limit)
        if arguments.thread_command == "roles":
            from . import instruction_bindings
            directory = Path(arguments.cwd).expanduser().resolve()
            if not directory.is_dir():
                raise CoordinationError("Choose an existing directory.")
            return instruction_bindings.roles(arguments.client, str(directory), store)
        if arguments.thread_command in {"create", "settings", "models", "provider-limits", "move", "resume", "interrupt", "request-status", "cancel-request"}:
            control = AppControl(store)
            operation = arguments.thread_command
            if operation == "cancel-request":
                return control.cancel(arguments.request_id)
            if not 0 <= arguments.wait <= 30:
                raise CoordinationError("Wait must be between 0 and 30 seconds.")
            if operation == "request-status":
                return control.status(arguments.request_id, wait=arguments.wait)
            if operation == "interrupt":
                payload = {"expected_turn_id": arguments.expected_turn_id, "reason": arguments.reason}
            elif operation == "resume":
                payload = ({"expected_message_id": arguments.expected_message_id} if arguments.expected_message_id is not None
                           else {"expected_turn_id": arguments.expected_turn_id})
                if arguments.reason is not None:
                    payload["reason"] = arguments.reason
                if arguments.confirm_stopped:
                    payload["execution_confirmed"] = True
            elif operation == "move":
                payload = {"cwd": arguments.cwd}
            elif operation == "settings":
                payload = {key: getattr(arguments, key) for key in ("model", "effort", "yolo") if getattr(arguments, key) is not None}
                if not payload:
                    return control.settings(arguments.session_id, include_instructions=True)
            else:
                payload = {"cwd": arguments.cwd, "client": arguments.client}
                if operation == "create":
                    prompt = read_input(100001) if arguments.prompt == "-" else arguments.prompt
                    payload.update(name=arguments.name, prompt=prompt, yolo=arguments.yolo,
                                   reply_required=arguments.reply_required, interactive=arguments.interactive,
                                   quiet=arguments.quiet)
                    if arguments.user_prompt:
                        operation = "create-user-thread"
                    if arguments.subscribe_terminal:
                        payload["subscribe_terminal"] = True
                    if arguments.subscribe is not None:
                        payload["subscribe"] = arguments.subscribe
                    payload.update({key: getattr(arguments, key) for key in ("model", "effort", "mode", "workspace_project_id") if getattr(arguments, key) is not None})
                    binding = creation_binding(store, arguments)
                    if binding:
                        payload["instruction_binding"] = binding
            receipt = control.request(operation, arguments.from_session, payload,
                                      thread_id=getattr(arguments, "session_id", None), request_id=arguments.request_id)
            return control.status(receipt["request_id"], wait=arguments.wait)
        if arguments.thread_command in {"adopt", "transfer-supervision"}:
            from . import supervision
            # The caller is the requester: the successor adopts, or the current supervisor hands off.
            adopting = arguments.thread_command == "adopt"
            return supervision.transfer(
                store, requester=arguments.from_session,
                from_session=arguments.from_supervisor if adopting else arguments.from_session,
                to_session=arguments.from_session if adopting else arguments.to_session,
                thread_ids=arguments.thread_ids, request_id=arguments.request_id, reason=arguments.reason,
                workspace=store.get_session(arguments.from_session)["cwd"])
        if arguments.thread_command == "supervision":
            from . import supervision
            return supervision.history(store, arguments.thread)
        if arguments.thread_command == "attach":
            from . import supervision
            return supervision.attach(store, parent=arguments.parent, thread_ids=arguments.thread_ids,
                                      request_id=arguments.request_id, reason=arguments.reason)
        associations = {key: getattr(arguments, key) for key in ("repository_id", "project_id") if hasattr(arguments, key)}
        if arguments.thread_command == "list":
            return store.threads.list(archived=arguments.archived, cwd=arguments.cwd, **associations)
        if arguments.thread_command == "search":
            from .thread_search import search_threads
            return search_threads(store, arguments.query, limit=arguments.limit, cursor=arguments.cursor,
                                  cwd=arguments.cwd, app_only=arguments.app_only, source=arguments.source,
                                  my_messages=arguments.my_messages, **associations)
        if arguments.thread_command == "show":
            return store.threads.get(arguments.session_id, history=True)
        if arguments.thread_command == "close-status":
            return ThreadControl(store).status(arguments.session_id)
        store.threads.ensure(arguments.session_id)
        if arguments.thread_command in {"close", "close-status", "cancel-close"}:
            control = ThreadControl(store)
            if arguments.thread_command == "close":
                return control.request_close(arguments.session_id, after_turn=arguments.after_turn)
            if arguments.thread_command == "cancel-close":
                return control.cancel(arguments.session_id)
            return control.status(arguments.session_id)
        # An agent session's command is the agent's change; otherwise a person ran it.
        requester = caller_session()
        if arguments.if_auto and arguments.title is None:
            raise CoordinationError("--if-auto requires --title.")
        return store.threads.update(arguments.session_id, title=arguments.title, attention=arguments.attention,
                                    if_auto=arguments.if_auto,
                                    **{key: getattr(arguments, key) for key in ("domain", "quiet", "pinned", "workspace_project_id") if hasattr(arguments, key)},
                                    **associations, origin=("agent" if requester else "human", "cli", requester))
    if command == "session-control":
        from .session_control import SessionControl
        control = AppControl(store)
        if arguments.action == "poll":
            if arguments.thread or not arguments.cursor:
                raise CoordinationError("poll takes one or more --cursor THREAD[:AFTER[:STATE]] values and no --thread.")
            from .session_control import parse_poll_cursors
            cursors, states = parse_poll_cursors(arguments.cursor)
            return SessionControl(store).poll(arguments.from_session, cursors, arguments.wait, states)
        if not arguments.thread:
            raise CoordinationError("--thread is required.")
        if arguments.cursor:
            raise CoordinationError("--cursor is only valid for poll.")
        if arguments.action == "snapshot":
            return SessionControl(store).snapshot(arguments.from_session, arguments.thread, arguments.after)
        payload = {"action": arguments.action}
        if arguments.adopt:
            if arguments.action != "watch":
                raise CoordinationError("--adopt is only valid for watch.")
            payload["adopt"] = True
        if arguments.action != "watch":
            payload["expected_turn_id"] = arguments.expected_turn_id
        if arguments.action == "submit":
            payload["message"] = read_input(100001) if arguments.message == "-" else arguments.message
        receipt = control.request("session", arguments.from_session, payload, thread_id=arguments.thread, request_id=arguments.request_id)
        return control.status(receipt["request_id"], wait=arguments.wait)
    if command == "workspace-project":
        projects = store.threads.workspace_projects
        if arguments.workspace_project_command == "create":
            return projects.create(arguments.name, arguments.cwd, roots=arguments.roots)
        if arguments.workspace_project_command == "rename":
            return projects.rename(arguments.project, arguments.name)
        return projects.list()
    if command == "project":
        if arguments.project_command == "create":
            return store.threads.organization.create_project(arguments.name, arguments.cwd)
        return store.threads.organization.list()["projects"]
    if command == "role":
        from . import workspace_roles
        from .organization import repository_root
        if arguments.role_command == "appoint":
            return workspace_roles.appoint_named(
                store, name=arguments.role, directory=arguments.cwd, requester=arguments.from_session,
                holder=arguments.holder if arguments.holder is not None else arguments.from_session,
                reason=arguments.reason, request_id=arguments.request_id)
        caller = store.get_session(arguments.from_session)
        workspace = repository_root(caller["cwd"]) or caller["cwd"]
        if arguments.role_command == "list":
            return workspace_roles.list_roles(store, workspace)
        if arguments.role_command == "create":
            return workspace_roles.create_role(store, workspace=workspace, name=arguments.name,
                                               requester_kind="session", requester_session=arguments.from_session)
        with store.reading(), store._connection() as db:
            held = workspace_roles.held_role(db, arguments.from_session)
        if held is None:
            raise CoordinationError("The caller holds no role. Use role appoint to appoint a holder.")
        return workspace_roles.appoint(store, role_id=held["role_id"],
                                       holder=arguments.to_session if arguments.role_command == "transfer" else None,
                                       requester_kind="session", requester_session=arguments.from_session,
                                       reason=arguments.reason, workspace=workspace)
    if command == "repository":
        if arguments.repository_command == "add":
            return store.threads.organization.add_repository(arguments.path)
        return store.threads.organization.list()["repositories"]
    if command == "begin-work":
        session = store.get_session(arguments.session_id)
        if arguments.bead is not None:
            validate_claimed_bead(arguments.bead, session["cwd"])
        return store.begin_work(
            session_id=arguments.session_id,
            scopes=arguments.scope,
            bead_id=arguments.bead,
            activity=arguments.activity,
            lease_mode=arguments.lease_mode,
        )
    if command == "end-work":
        return store.end_work(arguments.session_id)
    if command == "unregister":
        return store.end_session(arguments.session_id)
    if command == "list":
        sessions = store.list_sessions(
            cwd=find_repository_root(arguments.cwd),
            relevant_only=arguments.relevant,
            include_offline=arguments.include_offline,
        )
        if arguments.relevant:
            identity = caller_session()
            sessions = [session for session in sessions if session["session_id"] != identity]
        return sessions
    if command == "conflicts":
        return {"conflicts": store.check_conflicts(arguments.session_id)}
    if command == "send":
        return store.send_message(
            sender_session_id=arguments.from_session,
            recipient_session_id=arguments.session,
            recipient_bead_id=arguments.bead,
            body=read_input() if arguments.message == "-" else arguments.message,
            classification=arguments.classification,
            thread_id=arguments.thread_id,
            reply_required=arguments.reply_required,
            request_id=arguments.request_id,
        )
    if command == "ask":
        return run_ask(store, arguments)
    if command == "reply":
        return store.reply_message(
            sender_session_id=arguments.from_session,
            message_id=arguments.message_id,
            body=read_input() if arguments.message == "-" else arguments.message,
            request_id=arguments.request_id,
        )
    if command == "handoff":
        sender = store.get_session(arguments.from_session)
        target_bead_id = (
            sender["bead_id"]
            if arguments.target_bead_id is None
            else arguments.target_bead_id
        )
        if target_bead_id is not None and target_bead_id != sender["bead_id"]:
            validate_claimed_bead(target_bead_id, sender["cwd"])
        return store.handoff_work(
            sender_session_id=arguments.from_session,
            recipient_session_id=arguments.recipient_session_id,
            target_bead_id=target_bead_id,
            scopes=arguments.scope,
            patch_label=arguments.patch_label,
            validation_boundary=arguments.validation_boundary,
            validation_responsibility=arguments.validation_responsibility,
            mode=arguments.mode,
            thread_id=arguments.thread_id,
        )
    if command == "inbox":
        if arguments.timeout is not None and not arguments.wait:
            raise CoordinationError("--timeout requires --wait.")
        if arguments.wait and arguments.unread:
            raise CoordinationError("--wait cannot be combined with --unread.")
        if arguments.wait:
            return store.inbox_wait(
                arguments.session_id,
                timeout_seconds=arguments.timeout,
                include_delivered=arguments.include_delivered,
                mark_delivered=not arguments.peek,
            )
        return store.inbox(
            arguments.session_id,
            include_delivered=arguments.include_delivered,
            mark_delivered=not arguments.peek,
            unread_only=arguments.unread,
        )
    if command == "message-metrics":
        from .message_delivery import MessageDelivery
        return MessageDelivery(store).metrics(arguments.session_id)
    if command == "diagnostics":
        from . import ui_error_alerts
        if arguments.ack is None:
            if arguments.note is not None or arguments.reclassify is not None:
                raise CoordinationError("--note and --reclassify apply to --ack.")
            return ui_error_alerts.list_alerts(store, untriaged=arguments.untriaged, severity=arguments.severity,
                                               limit=arguments.limit)
        if arguments.note is None:
            raise CoordinationError("Supply --note with the triage outcome.")
        return ui_error_alerts.acknowledge(store, arguments.ack, note=arguments.note, triaged_by=caller_session(),
                                           severity=arguments.reclassify)
    if command == "message":
        from .message_delivery import MessageDelivery
        return MessageDelivery(store).read(arguments.session_id, arguments.message_id,
                                           offset=arguments.offset, limit=arguments.limit, consume=not arguments.peek)
    if command == "ack":
        # Compatibility for already-running clients. Never let an old receipt
        # command discard queued work or fabricate delivery confirmation.
        return {"status": "obsolete", "message": "Delivery receipts are automatic; ack is no longer required."}
    if command == "delegate":
        return delegate_work(
            store,
            parent_session_id=arguments.from_session,
            cwd=arguments.cwd,
            bead_id=arguments.bead,
            scopes=arguments.scope,
            instructions=arguments.prompt,
            zellij_session=arguments.zellij_session,
            pane_name=arguments.pane_name,
            floating=arguments.floating,
            width=arguments.width,
            height=arguments.height,
            client=arguments.client,
            yolo=arguments.yolo,
            bypass_hook_trust=arguments.bypass_hook_trust,
            model=arguments.model,
            reasoning_effort=arguments.reasoning_effort,
            lease_mode=arguments.lease_mode,
            runtime=arguments.runtime,
            dry_run=arguments.dry_run,
            environ={**os.environ, **caller_environment()},
        )
    if command == "delegation":
        if arguments.delegation_command == "status":
            return store.get_delegation(arguments.delegation_id)
        if arguments.delegation_command == "list":
            return store.list_delegations(
                parent_session_id=arguments.parent_session,
                include_terminal=not arguments.active,
            )
        if arguments.delegation_command == "finish":
            return store.finish_delegation(
                arguments.delegation_id,
                child_session_id=arguments.session_id,
                outcome=arguments.outcome,
                message=arguments.message,
            )
        if arguments.delegation_command == "cancel":
            return store.cancel_delegation(
                arguments.delegation_id,
                parent_session_id=arguments.from_session,
                reason=arguments.message,
            )
        if arguments.delegation_command == "supervise":
            return supervise_managed_pty(
                store,
                arguments.delegation_id,
                poll_interval_seconds=arguments.poll_interval,
            )
        if arguments.delegation_command == "logs":
            return {
                "delegation_id": arguments.delegation_id,
                "output": read_delegation_output(
                    store,
                    arguments.delegation_id,
                    max_bytes=arguments.tail_bytes,
                ),
            }
        raise AssertionError(
            f"Unhandled delegation command: {arguments.delegation_command}"
        )
    if command == "wake-zellij":
        if arguments.wake_command == "enable":
            return enable_zellij_wake(
                store,
                arguments.session_id,
                zellij_session=arguments.zellij_session,
                pane_id=arguments.pane_id,
            )
        if arguments.wake_command == "status":
            return store.get_zellij_wake(arguments.session_id)
        if arguments.wake_command == "disable":
            disabled = store.disable_zellij_wake(arguments.session_id)
            return disabled or {
                "session_id": arguments.session_id,
                "enabled": False,
            }
        if arguments.wake_command == "watch":
            return watch_zellij(
                store,
                arguments.session_id,
                once=arguments.once,
                poll_interval_seconds=arguments.poll_interval,
            )
        raise AssertionError(f"Unhandled wake command: {arguments.wake_command}")
    if command == "ui":
        if arguments.ui_command:
            navigation = NavigationStore(store)
            target = navigation.link(project=arguments.project, repository=arguments.repository,
                                     view=arguments.view, thread=arguments.thread)
            if arguments.ui_command == "link":
                return {**target, "status": "link"}
            return navigation.open(target, from_session=arguments.from_session, wait=arguments.wait)
        return serve_ui(
            store,
            host=arguments.host,
            port=arguments.port,
            parent_session_id=arguments.parent_session,
            cwd=(str(Path(arguments.ui_cwd).expanduser().resolve()) if arguments.ui_cwd else None),
            open_browser=not arguments.no_browser,
            tailscale=arguments.tailscale,
            tailscale_port=arguments.tailscale_port,
        )
    raise AssertionError(f"Unhandled command: {command}")


ASK_CREATION_FLAGS = {
    "fields_json": "--fields-json", "kind": "--kind", "options": "--option", "blocking": "--blocking or --non-blocking", "context": "--context",
    "unblocks": "--unblocks", "effort_minutes": "--effort", "link": "--link", "due_at": "--due",
    "project": "--project", "request_id": "--request-id", "supersedes": "--supersedes", "wait": "--wait",
}


def ask_without_identity(arguments):
    """True for ask operations that do not act on behalf of a calling session."""
    return arguments.command == "ask" and (
        arguments.reopen is not None or arguments.metrics or arguments.show is not None
        or (arguments.list_asks and arguments.all_sessions))


def run_ask(store, arguments):
    """File, wait on, reopen, withdraw, show, list, or measure asks to the user."""
    from .asks import timestamp
    session_id = arguments.from_session
    modes = [name for name, chosen in (("--withdraw", arguments.withdraw is not None), ("--list", arguments.list_asks),
                                       ("--reopen", arguments.reopen is not None),
                                       ("--show", arguments.show is not None), ("--metrics", arguments.metrics),
                                       ("a question", arguments.question is not None)) if chosen]
    if len(modes) != 1:
        raise CoordinationError("Use exactly one of a question, --withdraw, --reopen, --show, --list, or --metrics.")
    if arguments.question is None:
        stray = [flag for name, flag in ASK_CREATION_FLAGS.items() if getattr(arguments, name) is not None]
        if stray:
            raise CoordinationError(f"{modes[0]} does not accept {stray[0]}; that flag files a new ask.")
    if arguments.all_sessions and not arguments.list_asks:
        raise CoordinationError("--all-sessions applies to --list.")
    if arguments.status is not None and not arguments.list_asks:
        raise CoordinationError("--status applies to --list.")
    if arguments.since is not None and not (arguments.list_asks or arguments.metrics):
        raise CoordinationError("--since applies to --list and --metrics.")
    since = timestamp(arguments.since, "Since")
    if arguments.metrics:
        return store.asks.metrics(since=since)
    if arguments.show is not None:
        return store.asks.show(arguments.show)
    if arguments.list_asks:
        return store.asks.overview(status=arguments.status or "open", since=since,
                                   session_id=None if arguments.all_sessions else session_id)
    if arguments.reopen is not None:
        return store.asks.reopen(arguments.reopen)
    if arguments.withdraw is not None:
        return store.asks.withdraw(arguments.withdraw, session_id)
    if arguments.blocking is None:
        raise CoordinationError("Choose --blocking or --non-blocking explicitly.")
    if arguments.wait is not None and not arguments.blocking:
        raise CoordinationError("--wait applies to blocking asks; a non-blocking ask continues on its stated default.")
    if arguments.wait is not None and (not math.isfinite(arguments.wait) or arguments.wait < 0):
        raise CoordinationError("--wait must be a finite, non-negative number of seconds.")
    question = read_input() if arguments.question == "-" else arguments.question
    try:
        fields = json.loads(arguments.fields_json) if arguments.fields_json is not None else None
    except ValueError as error:
        raise CoordinationError("--fields-json must contain valid JSON.") from error
    ask = store.asks.create(session_id, question, options=arguments.options, blocking=arguments.blocking, fields=fields,
                            context=arguments.context, supersedes=arguments.supersedes, kind=arguments.kind,
                            unblocks=arguments.unblocks, effort_minutes=arguments.effort_minutes,
                            link=arguments.link, due_at=arguments.due_at, project=arguments.project,
                            request_id=arguments.request_id)
    if arguments.wait is None or ask["status"] != "open":
        return ask
    return store.asks.wait(ask["id"], session_id, timeout_seconds=arguments.wait or None)


def mutation_receipt(arguments, result):
    """Keep reads and rich workflow results intact; summarize routine writes."""
    if not hasattr(arguments, "full") or arguments.full or arguments.command == "ask":
        return result
    if arguments.command == "ack":
        return result
    if arguments.command == "checkpoint":
        return {"status": "ok", "checkpoint_id": result["checkpoint"]["id"]}
    if arguments.command == "send" and isinstance(result, dict):
        return send_receipt(result)
    receipt = {"status": "ok", "command": arguments.command}
    if isinstance(result, dict):
        fields = ("session_id", "thread_id", "id", "activity", "bead_id", "write_scope", "lease_mode",
                  "title", "attention", "pinned", "quiet", "project_id", "repository_id", "recipient_session_id",
                  "classification", "reply_required", "in_reply_to", "acknowledged_at", "acknowledged", "message_ids", "sender_session_id",
                  "recipient_wake", "request_id", "idempotent")
        receipt.update({key: result[key] for key in fields if key in result})
    elif isinstance(result, list):
        receipt["count"] = len(result)
    return receipt


INBOX_MESSAGE_FIELDS = ("id", "sender_session_id", "classification", "thread_id", "reply_required", "body")
INBOX_MESSAGE_OPTIONAL_FIELDS = ("in_reply_to", "context_lifecycle")
COMPACT_OUTPUT_COMMANDS = frozenset({"send", "inbox"})


def command_output(arguments, result):
    """Return what the caller acts on; --full returns the complete result."""
    if arguments.command == "inbox":
        if arguments.full or not isinstance(result, list):
            return result
        return [inbox_message(message) for message in result]
    return mutation_receipt(arguments, result)


def output_format(arguments):
    """Print compact output on one line; indentation costs every reader tokens.

    A complete result, and every other command, keeps indented JSON.
    """
    if arguments.command in COMPACT_OUTPUT_COMMANDS and not arguments.full:
        return {"separators": (",", ":")}
    return {"indent": 2}


def inbox_message(message):
    """Keep what a recipient needs to act on one message, with its whole body.

    Omitted: the recipient (the caller), delivery and acknowledgement times,
    the creation time, the sender's client and bead, the closure flag
    (classification carries it) and every absent optional field. inbox --full
    returns them.
    """
    compact = {key: message[key] for key in INBOX_MESSAGE_FIELDS if key in message}
    name = message.get("sender_name")
    if name and name != message.get("sender_session_id"):
        compact["sender_name"] = name
    compact.update({key: message[key] for key in INBOX_MESSAGE_OPTIONAL_FIELDS if message.get(key) is not None})
    return compact


def send_receipt(result):
    """State what a sender acts on: the outcome, the message ID, its retry key and any problem.

    The sender already chose the recipient, thread, classification and reply
    requirement. A retry that matched an earlier request reports idempotent;
    a recipient whose automatic wake is paused reports recipient_wake.
    """
    receipt = {"status": "ok", "id": result["id"]}
    if result.get("request_id") is not None:
        receipt["request_id"] = result["request_id"]
    if result.get("idempotent"):
        receipt["idempotent"] = True
    if result.get("recipient_wake"):
        receipt["recipient_wake"] = result["recipient_wake"]
    return receipt


def bind_command_caller(arguments):
    """Enforce actor identity at the CLI boundary, before any state changes.

    Session IDs on inspection and thread-management commands are targets.
    Runtime-owned orchestration uses the store APIs rather than this client.
    """
    if hasattr(arguments, "from_session") and arguments.command != "ui":
        arguments.from_session = bind_caller(arguments.from_session)
    owns_session = arguments.command in {
        "register", "set-activity", "checkpoint", "begin-work", "end-work",
        "unregister", "ack", "subscribe", "turn",
    }
    owns_session |= arguments.command in {"inbox", "message"} and not arguments.peek
    owns_session |= arguments.command == "job" and arguments.job_command in {"start", "cancel"}
    owns_session |= arguments.command == "subscription" and arguments.subscription_command == "cancel"
    owns_session |= arguments.command == "delegation" and arguments.delegation_command == "finish"
    owns_session |= arguments.command == "sidecar" and arguments.sidecar_command in {"pause", "resume", "detach", "report"}
    owns_session |= arguments.command == "wake-zellij" and arguments.wake_command in {"enable", "disable", "watch"}
    if owns_session:
        arguments.session_id = bind_caller(arguments.session_id)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    actual_argv = list(sys.argv[1:] if argv is None else argv)
    arguments = parser.parse_args(actual_argv)
    try:
        from .runtime_requests import forward_cli
        forwarded, result = (False, None) if (arguments.command == "role" and arguments.role_command == "replace") else (
            forward_cli(arguments, actual_argv))
        if not forwarded:
            result = run(arguments)
    except ConflictError as exc:
        print(
            json.dumps({"error": str(exc), "conflicts": exc.conflicts}), file=sys.stderr
        )
        return 3
    except AmbiguousTargetError as exc:
        print(
            json.dumps(
                {"error": str(exc), "bead_id": exc.bead_id, "sessions": exc.sessions}
            ),
            file=sys.stderr,
        )
        return 4
    except InboxTimeoutError as exc:
        print(
            json.dumps(
                {
                    "error": str(exc),
                    "session_id": exc.session_id,
                    "timeout_seconds": exc.timeout_seconds,
                }
            ),
            file=sys.stderr,
        )
        return 5
    except CoordinationError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    print(json.dumps(command_output(arguments, result), sort_keys=True, **output_format(arguments)))
    if isinstance(result, dict) and isinstance(result.get("recipient_wake"), dict):
        # Also on stderr, so a receipt filtered through tail or grep cannot hide it.
        print("warning: recipient wake paused: " + result["recipient_wake"]["guidance"], file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
