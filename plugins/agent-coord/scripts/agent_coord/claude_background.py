"""Background tasks that run inside a Claude Code process, and their loss.

An agent can end its turn while a background command or subagent still runs in
its Claude Code process, and expects that process to wake it. When the process
ends first, nothing else would wake the agent.

Claude Code reports the complete set of live background tasks whenever it
changes. The adapter keeps one saved row per process that has any. A row whose
process has ended is work that was lost, whatever ended the process: a release,
a changed setting, a crash or a restart. One transaction removes the row and
sends the conversation one message naming the tasks, so a loss is reported
exactly once. Nothing is restarted: the agent knows whether the work is still
wanted and which part of it already took effect.
"""
from __future__ import annotations

import json

# Claude Code reports its tasks as stopped while it exits on a signal. A stop
# this close to the end of the process belongs to that exit.
EXIT_STOP_SECONDS = 30
TASK_FIELDS = ("task_id", "task_type", "subagent_type", "description", "start_time")
STOPPED = {"stopped", "killed"}
CONTINUATION = (
    "The Claude Code process that ran these background tasks ended before it reported that they finished, "
    "so no completion will arrive for them. Ribbon Field restarted nothing. Inspect what each task already did, "
    "including external effects, and then decide whether to resume it. A subagent keeps its transcript and can be "
    "resumed by its task ID. A command that must outlive this process belongs in agent-coord job start --wake-self. "
    "Delivery receipts are automatic; no reply is required.")


def initialize(db):
    db.execute("""CREATE TABLE IF NOT EXISTS claude_background_work (
        channel TEXT PRIMARY KEY, thread_id TEXT NOT NULL, tasks_json TEXT NOT NULL, updated_at REAL NOT NULL)""")


def live_tasks(message):
    """Return the tasks of one background_tasks_changed frame, by task ID."""
    tasks = {}
    for task in message.get("tasks") or []:
        # An ambient task is Claude Code's own housekeeping; no agent waits for it.
        if not isinstance(task, dict) or not task.get("task_id") or task.get("ambient"):
            continue
        saved = {name: task[name] for name in TASK_FIELDS if task.get(name) is not None}
        if "description" in saved:
            saved["description"] = " ".join(str(saved["description"]).split())[:300]
        tasks[str(task["task_id"])] = saved
    return tasks


def save(store, thread_id, channel, tasks):
    """Replace the saved live tasks of one process."""
    with store._connection() as db:
        if tasks:
            db.execute("""INSERT INTO claude_background_work VALUES (?, ?, ?, ?)
                ON CONFLICT(channel) DO UPDATE SET tasks_json = excluded.tasks_json, updated_at = excluded.updated_at""",
                       (channel, thread_id, json.dumps(list(tasks.values())), store.clock()))
        else:
            db.execute("DELETE FROM claude_background_work WHERE channel = ?", (channel,))


def forget(store, thread_id=None):
    """Drop saved tasks whose end the user chose: a closed conversation or Stop Work and Quit."""
    with store._connection() as db:
        if thread_id is None:
            db.execute("DELETE FROM claude_background_work")
        else:
            db.execute("DELETE FROM claude_background_work WHERE thread_id = ?", (thread_id,))


def report_lost(store, attached):
    """Send one message for each process that ended with live background tasks.

    ``attached`` maps each channel this coordinator holds to whether its process
    runs. Any other channel still open in the provider transport belongs to a
    coordinator that has not finished attaching, and is not evidence of loss.
    """
    with store.reading(), store._connection() as db:
        rows = db.execute("SELECT channel, thread_id FROM claude_background_work").fetchall()
        if not rows:
            return []
        transported = set()
        if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'coordinator_channels'").fetchone():
            transported = {row[0] for row in db.execute("SELECT channel FROM coordinator_channels WHERE closed = 0")}
    ended = [row["channel"] for row in rows
             if not attached.get(row["channel"], row["channel"] in transported)]
    messages = []
    for channel in ended:
        with store.database_operation("claude_background.report", priority="background"), store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM claude_background_work WHERE channel = ?", (channel,)).fetchone()
            if row is None:
                continue
            db.execute("DELETE FROM claude_background_work WHERE channel = ?", (channel,))
            thread_id, exchange = row["thread_id"], "event:background-work:" + channel
            # A process ends once. A save that was still queued when its loss was
            # reported can restore the row, but must not report it again.
            if (db.execute("SELECT 1 FROM message_threads WHERE thread_id = ?", (exchange,)).fetchone()
                    or not db.execute("SELECT 1 FROM sessions WHERE session_id = ?", (thread_id,)).fetchone()):
                continue
            body = json.dumps({"event": "background_work_lost", "session_id": thread_id,
                               "tasks": json.loads(row["tasks_json"]), "continuation": CONTINUATION}, ensure_ascii=True)
            message, _ = store._insert_message(
                db, sender_session_id=thread_id, recipient_session_id=thread_id, body=body,
                classification="action_required", thread_id=exchange,
                reply_required=False, now=store.clock())
            messages.append(message["id"])
    return messages
