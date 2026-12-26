"""One-time and recurring prompts; never retry an uncertain delivery.

A prompt that has provably not been sent (``scheduled`` or ``waiting``) may
start late, for example after the Mac sleeps, the runtime is replaced, or the
destination conversation stays busy. It still starts once, up to its starting
deadline after ``run_at`` and, for a recurrence with selected days or active
hours, only inside that window. Beyond either limit it becomes ``missed``
without being sent. A delivery that may have started is never sent again; it
becomes ``review``. A recurrence keeps that run for review and continues at its
next time, which is a separate prompt.
"""
from __future__ import annotations

import copy
from datetime import datetime
import hashlib
import json
import logging
import math
from pathlib import Path
import threading
import time
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .message_delivery import SCHEDULED_PROMPT_LABEL
from .store import CoordinationError
from .schedule_recurrence import has_window, next_occurrence, validate_recurrence, within_window
from .thread_mentions import thread_mentions
from .workspaces import matches_workspace

RUNTIME_LEASE_SECONDS = 120
# An idle runtime renews its lease this often. Claiming a prompt also renews it,
# so a slow start still has the whole lease.
RUNTIME_LEASE_RENEWAL_SECONDS = 30
# A known unsent prompt may start this late. Covers an overnight sleep or a long
# busy turn while keeping day-old prompts from arriving unexpectedly.
DEFAULT_STARTING_DEADLINE_SECONDS = 12 * 3600
MINIMUM_STARTING_DEADLINE_SECONDS = 60
MAXIMUM_STARTING_DEADLINE_SECONDS = 7 * 86400
LEGACY_OVERDUE_SECONDS = 3600
LEGACY_OVERDUE_ERROR = ("This prompt was held for more than 1 hour when Ribbon Field was updated, "
                        "so it was not sent automatically. Choose Run now to send it.")
# While a destination is visibly busy, reconcile its full history at most this
# often. A turn ending through its normal event is noticed within one second.
WAITING_RECONCILE_SECONDS = 30
TURN_FAILED = "The scheduled turn failed or was interrupted. Open its thread for details."
WAITING_RUNNING = "A turn is running in this conversation. This prompt is sent after it finishes."
WAITING_QUEUED = "Queued messages in this conversation are sent first."
WAITING_QUEUE_PAUSED = ("A queued message in this conversation is paused for review. "
                        "Resume or cancel it in the conversation to send this prompt.")
WAITING_SCHEDULE = "Another scheduled prompt is running in this conversation."
WAITING_BUSY = "The conversation became busy before delivery. The prompt was not sent."


class DispatchStopped(CoordinationError):
    """The runtime is stopping; nothing has been sent for this occurrence."""


class ScheduleIneligible(CoordinationError):
    """At the submission boundary the occurrence passed its deadline or window."""


class ScheduleClaimLost(CoordinationError):
    """Another runtime settled this occurrence while this worker was delayed."""


def starting_deadline(value):
    """Return the effective starting deadline in seconds for a saved value."""
    return DEFAULT_STARTING_DEADLINE_SECONDS if value is None else value


def _duration(seconds):
    value, unit = ((seconds // 3600, "hour") if seconds % 3600 == 0 else
                   (seconds // 60, "minute") if seconds % 60 == 0 else (seconds, "second"))
    return f"{value} {unit}" + ("s" if value != 1 else "")


def unattended_scheduled_thread(db, thread_id):
    """Whether a schedule created this thread and no person has sent it a message.

    A schedule that addresses an existing conversation did not create it. Every
    accepted message from a person, including steering, records a ``user`` origin.
    """
    return bool(db.execute("""SELECT 1 WHERE (
            EXISTS (SELECT 1 FROM scheduled_prompts WHERE thread_id = :thread AND target_thread_id IS NULL)
            OR EXISTS (SELECT 1 FROM scheduled_prompt_runs r JOIN scheduled_prompts s ON s.id = r.schedule_id
                WHERE r.thread_id = :thread AND s.target_thread_id IS NULL))
        AND NOT EXISTS (SELECT 1 FROM turn_notification_context WHERE thread_id = :thread AND origin = 'user')""",
        {"thread": thread_id}).fetchone())


class ScheduledPrompts:
    def __init__(self, sessions):
        self.sessions = sessions
        self.store = sessions.store
        self.owner = str(uuid.uuid4())
        # Exchanged as ``schedule_start`` in runtime handover state, which
        # earlier runtimes read. Delivery no longer depends on it: the
        # starting deadline decides whether a passed time may still start.
        self.started_at = self.store.clock()
        self.stopped = threading.Event()
        # Destination thread ID -> monotonic time of its last full read. Keyed
        # by destination so schedules waiting on one thread share one read.
        self.reconciled = {}
        self.worker = None
        self._list_cache_lock = threading.Lock()
        self._list_cache = None
        with self.store._connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS scheduled_prompts (
                    id TEXT PRIMARY KEY, cwd TEXT NOT NULL, settings_json TEXT NOT NULL,
                    message TEXT NOT NULL, run_at REAL NOT NULL, timezone TEXT NOT NULL,
                    state TEXT NOT NULL, error TEXT, thread_id TEXT, turn_id TEXT, owner TEXT,
                    version INTEGER NOT NULL DEFAULT 1, request_json TEXT NOT NULL,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS scheduled_prompts_due ON scheduled_prompts(state, run_at);
                CREATE TABLE IF NOT EXISTS schedule_runtimes (id TEXT PRIMARY KEY, heartbeat REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS scheduled_prompt_runs (
                    id INTEGER PRIMARY KEY, schedule_id TEXT NOT NULL, run_at REAL NOT NULL,
                    state TEXT NOT NULL, error TEXT, thread_id TEXT, turn_id TEXT, finished_at REAL NOT NULL,
                    UNIQUE(schedule_id, run_at)
                );
                CREATE INDEX IF NOT EXISTS scheduled_prompt_runs_latest
                    ON scheduled_prompt_runs(schedule_id, id);
            """)

            columns = {row[1] for row in db.execute("PRAGMA table_info(scheduled_prompts)")}
            if "mentions_json" not in columns:
                db.execute("ALTER TABLE scheduled_prompts ADD COLUMN mentions_json TEXT NOT NULL DEFAULT '[]'")
            if "target_thread_id" not in columns:
                db.execute("ALTER TABLE scheduled_prompts ADD COLUMN target_thread_id TEXT")
            for name, definition in {
                "recurrence_json": "TEXT", "recurrence_status": "TEXT", "anchor_at": "REAL",
                "creator_session_id": "TEXT", "waiting_reason": "TEXT",
            }.items():
                if name not in columns:
                    db.execute(f"ALTER TABLE scheduled_prompts ADD COLUMN {name} {definition}")
            if "starting_deadline_seconds" not in columns:
                # Prompts held under the previous policy for more than an hour
                # when this version first opens the database become missed, so
                # they do not arrive unexpectedly after the upgrade. Recurring
                # rows then record the miss and advance. The column and the
                # policy commit together.
                db.execute("BEGIN IMMEDIATE")
                if "starting_deadline_seconds" not in {row[1] for row in db.execute("PRAGMA table_info(scheduled_prompts)")}:
                    db.execute("ALTER TABLE scheduled_prompts ADD COLUMN starting_deadline_seconds INTEGER")
                    db.execute("""UPDATE scheduled_prompts SET state = 'missed', error = ?, version = version + 1,
                        updated_at = ? WHERE state IN ('scheduled', 'waiting') AND run_at < ?""",
                        (LEGACY_OVERDUE_ERROR, self.store.clock(), self.store.clock() - LEGACY_OVERDUE_SECONDS))
                db.execute("COMMIT")

            # Preserve creator access for schedules saved by pre-management agents.
            db.execute("CREATE INDEX IF NOT EXISTS scheduled_prompts_creator ON scheduled_prompts(creator_session_id)")
            db.execute("CREATE INDEX IF NOT EXISTS scheduled_prompts_target ON scheduled_prompts(target_thread_id)")
            if "creator_session_id" not in columns and db.execute("SELECT 1 FROM sqlite_master WHERE name = 'app_control_requests'").fetchone():
                db.execute("""UPDATE scheduled_prompts SET creator_session_id = r.sender_session_id
                    FROM app_control_requests r WHERE r.operation = 'schedule'
                    AND json_extract(r.result_json, '$.id') = scheduled_prompts.id
                    AND scheduled_prompts.creator_session_id IS NULL""")

    @staticmethod
    def _describe(row):
        item = dict(row)
        item["settings"] = json.loads(item.pop("settings_json"))
        item["mentions"] = json.loads(item.pop("mentions_json"))
        item["recurrence"] = json.loads(item.pop("recurrence_json") or "null")
        item["start_deadline_at"] = item["run_at"] + starting_deadline(item.get("starting_deadline_seconds"))
        if item["state"] != "waiting":
            item["waiting_reason"] = None
        item.pop("request_json")
        item.pop("owner")
        return item

    def _get(self, db, schedule_id):
        row = db.execute("SELECT * FROM scheduled_prompts WHERE id = ?", (schedule_id,)).fetchone()
        if row is None or not matches_workspace(row["cwd"], self.sessions.cwd):
            raise CoordinationError("Scheduled prompt not found in this workspace.")
        return row

    def _database_stamp(self, db):
        schedules_digest = db.execute(
            """SELECT COUNT(*), COALESCE(SUM(version), 0), COALESCE(MAX(updated_at), 0),
                      COALESCE(GROUP_CONCAT(
                          id || ':' || version || ':' || state || ':' || COALESCE(recurrence_status, '') || ':'
                          || COALESCE(waiting_reason, '') || ':' || COALESCE(thread_id, '') || ':'
                          || COALESCE(turn_id, '') || ':' || COALESCE(error, ''),
                          '|'
                      ), '')
               FROM (
                   SELECT id, version, updated_at, state, recurrence_status, waiting_reason, thread_id, turn_id, error
                   FROM scheduled_prompts ORDER BY id
               )"""
        ).fetchone()
        runs_digest = db.execute(
            "SELECT COUNT(*), COALESCE(MAX(id), 0) FROM scheduled_prompt_runs"
        ).fetchone()
        return (self.sessions.cwd, tuple(schedules_digest), tuple(runs_digest))

    @staticmethod
    def _revision_for_stamp(stamp) -> str:
        return hashlib.sha256(repr(stamp).encode("utf-8")).hexdigest()[:24]

    def _project_rows(self, rows, latest_runs) -> list[dict]:
        workspace_matches: dict[str, bool] = {}
        projected = []
        for row in rows:
            cwd = row["cwd"]
            allowed = workspace_matches.get(cwd)
            if allowed is None:
                allowed = matches_workspace(cwd, self.sessions.cwd)
                workspace_matches[cwd] = allowed
            if allowed:
                projected.append({**self._describe(row), "last_run": latest_runs.get(row["id"])})
        return projected

    def list_with_revision(self) -> tuple[str, list[dict]]:
        with self.store.reading(), self.store._connection() as db:
            db.execute("BEGIN")
            stamp = self._database_stamp(db)
            with self._list_cache_lock:
                cached = self._list_cache
                if cached is not None and cached[0] == stamp:
                    return cached[1], copy.deepcopy(cached[2])
            rows = db.execute("SELECT * FROM scheduled_prompts ORDER BY run_at DESC, id").fetchall()
            latest = {
                row["schedule_id"]: dict(row)
                for row in db.execute(
                    """SELECT r.* FROM scheduled_prompt_runs r
                       WHERE r.id = (
                           SELECT MAX(p.id) FROM scheduled_prompt_runs p WHERE p.schedule_id = r.schedule_id
                       )"""
                )
            }
        items = self._project_rows(rows, latest)
        revision = self._revision_for_stamp(stamp)
        with self._list_cache_lock:
            self._list_cache = (stamp, revision, copy.deepcopy(items))
        return revision, items

    def list(self):
        return self.list_with_revision()[1]

    def for_conversation_open(
        self,
        thread_id: str,
        *,
        client_revision: str | None = None,
    ) -> tuple[str, list[dict] | None, list[dict]]:
        """Return ``(revision, full_list_or_none, upcoming_for_thread)`` for composite open."""
        upcoming_states = {"scheduled", "waiting", "starting"}
        if client_revision is None:
            revision, items = self.list_with_revision()
            thread_items = [
                item for item in items
                if item.get("target_thread_id") == thread_id and item.get("state") in upcoming_states
            ]
            return revision, items, thread_items

        with self.store.reading(), self.store._connection() as db:
            db.execute("BEGIN")
            stamp = self._database_stamp(db)
            revision = self._revision_for_stamp(stamp)
            with self._list_cache_lock:
                cached = self._list_cache if self._list_cache is not None and self._list_cache[0] == stamp else None
            if client_revision == revision or client_revision == "defer":
                if cached is not None:
                    thread_items = copy.deepcopy([
                        item for item in cached[2]
                        if item.get("target_thread_id") == thread_id and item.get("state") in upcoming_states
                    ])
                    return revision, None, thread_items
                target_rows = db.execute(
                    """SELECT * FROM scheduled_prompts
                       WHERE target_thread_id = ? AND state IN ('scheduled', 'waiting', 'starting')
                       ORDER BY run_at DESC, id""",
                    (thread_id,),
                ).fetchall()
                target_latest = {}
                if target_rows:
                    packed_ids = json.dumps([row["id"] for row in target_rows])
                    target_latest = {
                        row["schedule_id"]: dict(row)
                        for row in db.execute(
                            """SELECT r.* FROM scheduled_prompt_runs r
                               WHERE r.schedule_id IN (SELECT value FROM json_each(?))
                                 AND r.id = (
                                     SELECT MAX(p.id) FROM scheduled_prompt_runs p WHERE p.schedule_id = r.schedule_id
                                 )""",
                            (packed_ids,),
                        )
                    }
                return revision, None, self._project_rows(target_rows, target_latest)
            if cached is not None:
                items = copy.deepcopy(cached[2])
                thread_items = [
                    item for item in items
                    if item.get("target_thread_id") == thread_id and item.get("state") in upcoming_states
                ]
                return revision, items, thread_items
            rows = db.execute("SELECT * FROM scheduled_prompts ORDER BY run_at DESC, id").fetchall()
            latest = {
                row["schedule_id"]: dict(row)
                for row in db.execute(
                    """SELECT r.* FROM scheduled_prompt_runs r
                       WHERE r.id = (
                           SELECT MAX(p.id) FROM scheduled_prompt_runs p WHERE p.schedule_id = r.schedule_id
                       )"""
                )
            }
        items = self._project_rows(rows, latest)
        with self._list_cache_lock:
            self._list_cache = (stamp, revision, copy.deepcopy(items))
        thread_items = [
            item for item in items
            if item.get("target_thread_id") == thread_id and item.get("state") in upcoming_states
        ]
        return revision, items, thread_items

    def _validate(self, body):
        if set(body) - {"id", "version", "message", "run_at", "timezone", "settings", "mentions", "target_thread_id", "recurrence",
                        "starting_deadline_seconds"}:
            raise CoordinationError("Unknown scheduled prompt setting.")
        message = body.get("message")
        self.sessions._text(message, "Prompt", 100000)
        mentions = thread_mentions(message, body, self.sessions)
        if message.lstrip().startswith("/"):
            raise CoordinationError("Schedule a prompt, not a slash command.")
        run_at = body.get("run_at")
        if (type(run_at) not in (int, float) or not 0 < run_at < 253402300800
                or not math.isfinite(run_at) or run_at <= self.store.clock()):
            raise CoordinationError("Choose a future date and time.")
        timezone = self.sessions._text(body.get("timezone"), "Time zone", 100)
        try:
            ZoneInfo(timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise CoordinationError("Choose a valid time zone.") from exc
        deadline = body.get("starting_deadline_seconds")
        if deadline is not None and (type(deadline) is not int or not
                                     MINIMUM_STARTING_DEADLINE_SECONDS <= deadline <= MAXIMUM_STARTING_DEADLINE_SECONDS):
            raise CoordinationError(f"starting_deadline_seconds must be a whole number from {MINIMUM_STARTING_DEADLINE_SECONDS} "
                                    f"to {MAXIMUM_STARTING_DEADLINE_SECONDS}, or null for the default.")
        recurrence = validate_recurrence(body.get("recurrence"))
        if recurrence:
            try:
                if recurrence["frequency"] == "weekdays" and datetime.fromtimestamp(run_at, ZoneInfo(timezone)).weekday() >= 5:
                    raise CoordinationError("Choose a weekday for the first run.")
                if not within_window(recurrence, timezone, run_at):
                    raise CoordinationError("Choose a first run inside the selected days and active hours.")
                next_occurrence(run_at, run_at, timezone, recurrence)
            except (ValueError, OverflowError) as exc:
                raise CoordinationError("Choose a date with room for the next recurring run.") from exc
        target = body.get("target_thread_id")
        if target is not None:
            target = self.sessions._text(target, "Destination thread", 200)
            record = self.sessions._record(target)
            if self.store.threads.get(target)["attention"] == "archived":
                raise CoordinationError("Reopen this thread before scheduling a message.")
            self._refuse_former_holder(target)
            if "settings" in body:
                raise CoordinationError("Existing-thread schedules use the thread's current settings.")
            settings = {key: record[key] for key in ("cwd", "client", "model", "effort", "yolo")}
            return message, run_at, timezone, settings, mentions, target, recurrence, deadline
        settings = body.get("settings")
        if not isinstance(settings, dict) or set(settings) - {"cwd", "client", "model", "effort", "yolo", "repository_id", "project_id", "workspace_project_id"}:
            raise CoordinationError("Choose workspace, model, reasoning, and permissions.")
        self.sessions._text(settings.get("cwd"), "Workspace", 4096)
        self.sessions._text(settings.get("model"), "Model", 200)
        name = self.sessions._text(message[:80], "Session name", 160)
        record, associations = self.sessions._creation_settings({**settings, "name": name})
        selected = self.sessions._validate_settings(record["model"], record["effort"], record["client"])
        if record["effort"] is None:
            record["effort"] = selected.get("defaultReasoningEffort")
        return message, run_at, timezone, {**record, **associations}, mentions, None, recurrence, deadline

    def create(self, body, *, creator_session_id=None, request_id=None, authorization=None):
        try:
            schedule_id = str(uuid.UUID(body.get("id", "")))
        except (ValueError, TypeError, AttributeError) as exc:
            raise CoordinationError("Provide a unique scheduled prompt ID.") from exc
        request = json.dumps(body, sort_keys=True)
        # A lost HTTP response must not create a second job on retry.
        with self.store._connection() as db:
            row = db.execute("SELECT * FROM scheduled_prompts WHERE id = ?", (schedule_id,)).fetchone()
            if row:
                self._get(db, schedule_id)
                if row["request_json"] != request:
                    raise CoordinationError("This prompt was already saved. Reopen it from Scheduled prompts to edit it.")
                result = self._describe(row)
                self._complete_agent_request(db, request_id, result, authorization)
                return result
        message, run_at, timezone, settings, mentions, target, recurrence, deadline = self._validate(body)
        now = self.store.clock()
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT OR IGNORE INTO scheduled_prompts
                (id, cwd, settings_json, message, run_at, timezone, state, request_json, created_at, updated_at, mentions_json,
                 target_thread_id, thread_id, recurrence_json, recurrence_status, anchor_at, creator_session_id,
                 starting_deadline_seconds)
                VALUES (?, ?, ?, ?, ?, ?, 'scheduled', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (schedule_id, settings["cwd"], json.dumps(settings), message, run_at, timezone, request, now, now, json.dumps(mentions),
                 target, target, json.dumps(recurrence) if recurrence else None, "active" if recurrence else None, run_at, creator_session_id,
                 deadline))
            row = self._get(db, schedule_id)
            if row["request_json"] != request:
                raise CoordinationError("This scheduled prompt ID has already been used.")
            result = self._describe(row)
            self._complete_agent_request(db, request_id, result, authorization)
        self._changed()
        return result

    def change(self, schedule_id, body, *, request_id=None, authorization=None):
        action = body.get("action")
        values = None
        if action == "edit":
            values = self._validate({key: value for key, value in body.items() if key != "action"})
        elif action not in {"cancel", "run_now", "pause", "resume"} or set(body) - {"action", "version"}:
            raise CoordinationError("Choose edit, cancel, run now, pause, or resume.")
        with self.store.database_operation("schedules.change", priority="foreground"), self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._get(db, schedule_id)
            if type(body.get("version")) is not int or row["version"] != body["version"]:
                raise CoordinationError("This schedule changed. Reopen Scheduled prompts and try again.")
            recurring = bool(row["recurrence_json"])
            active = row["state"] in {"starting", "running"}
            if action in {"pause", "resume"} or (action == "cancel" and recurring):
                if not recurring or row["recurrence_status"] == "cancelled":
                    raise CoordinationError("This recurring schedule is no longer active.")
                if action == "resume" and (row["recurrence_status"] != "paused" or row["state"] == "review"):
                    raise CoordinationError("Only a paused schedule with a known delivery outcome can resume.")
                if action == "pause" and row["recurrence_status"] != "active":
                    raise CoordinationError("This schedule is already paused.")
                status = {"pause": "paused", "resume": "active", "cancel": "cancelled"}[action]
                state, run_at = row["state"], row["run_at"]
                if not active:
                    if action == "resume":
                        run_at = next_occurrence(row["anchor_at"], self.store.clock(), row["timezone"], json.loads(row["recurrence_json"]))
                        state = "scheduled"
                    elif state != "review" or action == "cancel":
                        state = status
                db.execute("""UPDATE scheduled_prompts SET recurrence_status = ?, state = ?, run_at = ?,
                    version = version + 1, updated_at = ? WHERE id = ?""", (status, state, run_at, self.store.clock(), schedule_id))
                if action == "resume" and not active:
                    db.execute("UPDATE scheduled_prompts SET turn_id = NULL, owner = NULL, thread_id = target_thread_id, error = NULL WHERE id = ?", (schedule_id,))
                result = self._describe(self._get(db, schedule_id))
            elif row["state"] not in {"scheduled", "missed", "waiting", "paused"}:
                raise CoordinationError("This prompt has already started or was cancelled. Open its thread to review it.")
            elif action == "edit":
                message, run_at, timezone, settings, mentions, target, recurrence, deadline = values
                if target != row["target_thread_id"]:
                    raise CoordinationError("A schedule's destination cannot be changed. Create a new schedule instead.")
                if "starting_deadline_seconds" not in body:
                    # Editors that do not expose the deadline keep the saved value.
                    deadline = row["starting_deadline_seconds"]
                db.execute("""UPDATE scheduled_prompts SET cwd = ?, settings_json = ?, message = ?, run_at = ?,
                    timezone = ?, mentions_json = ?, state = ?, error = NULL, recurrence_json = ?, recurrence_status = ?,
                    anchor_at = ?, owner = NULL, thread_id = ?, turn_id = NULL, starting_deadline_seconds = ?,
                    waiting_reason = NULL, version = version + 1, updated_at = ? WHERE id = ?""",
                    (settings["cwd"], json.dumps(settings), message, run_at, timezone, json.dumps(mentions),
                     "paused" if recurrence and row["recurrence_status"] == "paused" else "scheduled",
                     json.dumps(recurrence) if recurrence else None,
                     ("paused" if row["recurrence_status"] == "paused" else "active") if recurrence else None,
                     run_at, target, deadline, self.store.clock(), schedule_id))
            else:
                if action == "run_now" and row["state"] != "missed":
                    raise CoordinationError("Run now is available for missed prompts.")
                db.execute("""UPDATE scheduled_prompts SET state = ?, run_at = ?, error = NULL, waiting_reason = NULL,
                    version = version + 1, updated_at = ? WHERE id = ?""",
                    ("scheduled" if action == "run_now" else "cancelled", self.store.clock() if action == "run_now" else row["run_at"], self.store.clock(), schedule_id))
            result = self._describe(self._get(db, schedule_id))
            self._complete_agent_request(db, request_id, result, authorization)
        self._changed()
        return result

    def _complete_agent_request(self, db, request_id, result, authorization):
        if request_id is None:
            return
        if authorization is not None:
            result["authorization"] = authorization
        # Creation/change and the durable receipt share the same commit. A
        # crash after commit cannot leave an applied operation unconfirmed.
        changed = db.execute("""UPDATE app_control_requests SET status = 'completed',
            result_json = ?, error = NULL, updated_at = ? WHERE request_id = ?
            AND operation = 'schedule' AND status = 'running'""",
            (json.dumps(result), self.store.clock(), request_id)).rowcount
        if changed != 1:
            raise CoordinationError("The schedule request is no longer running.")

    def _changed(self):
        with self._list_cache_lock:
            self._list_cache = None
        self.sessions._publish("browser/schedules", {})

    def _set_state(self, schedule_id, state, error=None, *, run_at, version=None, owner=None, new_owner=None):
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            # A worker that lost its lease must not overwrite the outcome that
            # the runtime which reclaimed the occurrence recorded.
            changed = db.execute("""UPDATE scheduled_prompts SET state = ?, error = ?, owner = COALESCE(?, owner),
                version = version + 1, updated_at = ? WHERE id = ? AND run_at = ? AND (? IS NULL OR version = ?)
                AND (? IS NULL OR owner = ?) AND state IN ('waiting', 'starting', 'running', 'review')""",
                (state, error, new_owner, self.store.clock(), schedule_id, run_at, version, version, owner, owner)).rowcount
            if changed:
                self._record_run(db, schedule_id)
        self._changed()

    def _record_run(self, db, schedule_id):
        db.execute("""INSERT INTO scheduled_prompt_runs (schedule_id, run_at, state, error, thread_id, turn_id, finished_at)
            SELECT id, run_at, state, error, thread_id, turn_id, updated_at FROM scheduled_prompts
            WHERE id = ? AND recurrence_json IS NOT NULL AND state IN ('completed', 'failed', 'missed', 'review')
            ON CONFLICT(schedule_id, run_at) DO UPDATE SET state = excluded.state, error = excluded.error,
                turn_id = excluded.turn_id, finished_at = excluded.finished_at""", (schedule_id,))

    def _advance_recurring(self):
        """Record settled runs and move each recurrence to its next time.

        An uncertain run is kept for review in the run history. A review older
        than the default starting deadline predates this rule: its recurrence
        stopped long ago and only a person should restart it.
        """
        settled = """FROM scheduled_prompts WHERE recurrence_json IS NOT NULL
            AND (state IN ('completed', 'failed', 'missed') OR (state = 'review' AND updated_at >= ?))"""
        recent = (self.store.clock() - DEFAULT_STARTING_DEADLINE_SECONDS,)
        with self.store.reading(), self.store._connection() as db:
            if not db.execute("SELECT 1 " + settled + " LIMIT 1", recent).fetchone():
                return
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute("SELECT * " + settled, recent).fetchall()
            for row in rows:
                if not matches_workspace(row["cwd"], self.sessions.cwd):
                    continue
                self._record_run(db, row["id"])
                state = row["recurrence_status"]
                run_at = row["run_at"]
                if state == "active":
                    try:
                        run_at = next_occurrence(row["anchor_at"], max(self.store.clock(), row["run_at"]),
                                                 row["timezone"], json.loads(row["recurrence_json"]))
                        state = "scheduled"
                    except (ValueError, OverflowError, CoordinationError):
                        db.execute("""UPDATE scheduled_prompts SET recurrence_status = 'paused', state = 'paused',
                            error = ?, version = version + 1, updated_at = ? WHERE id = ?""",
                            ("No upcoming occurrence could be calculated. Edit this schedule.", self.store.clock(), row["id"]))
                        continue
                db.execute("""UPDATE scheduled_prompts SET state = ?, run_at = ?, owner = NULL,
                    thread_id = target_thread_id, turn_id = NULL, error = NULL, version = version + 1,
                    updated_at = ? WHERE id = ?""", (state, run_at, self.store.clock(), row["id"]))
        if rows:
            self._changed()

    def event(self, method, params):
        if method not in {"turn/started", "turn/completed"}:
            return
        turn, thread_id = params.get("turn", {}), params.get("threadId")
        if not thread_id or not turn.get("id"):
            return
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT * FROM scheduled_prompts WHERE thread_id = ?
                AND state IN ('starting', 'running', 'review')
                AND (turn_id = ? OR (state = 'starting' AND turn_id IS NULL AND ?))""",
                (thread_id, turn["id"], method == "turn/started")).fetchone()
            if not row:
                settled = method == "turn/completed" and self._settle_reviewed_run(db, thread_id, turn)
            elif row["turn_id"] is not None and row["turn_id"] != turn["id"]:
                return
            else:
                settled = self._apply_turn_event(db, row, method, turn)
        if settled:
            self._changed()

    def _apply_turn_event(self, db, row, method, turn):
        state = "running" if method == "turn/started" else "completed" if turn.get("status") == "completed" else "failed"
        error = None if state != "failed" else TURN_FAILED
        if row["state"] == "review" and method == "turn/started":
            state, error = "review", row["error"]
        db.execute("""UPDATE scheduled_prompts SET state = ?, error = ?, turn_id = ?,
            version = version + 1, updated_at = ? WHERE id = ? AND version = ?""",
            (state, error, turn["id"], self.store.clock(), row["id"], row["version"]))
        self._record_run(db, row["id"])
        return True

    def _settle_reviewed_run(self, db, thread_id, turn):
        """Record the outcome of an uncertain run whose recurrence has moved on."""
        completed = turn.get("status") == "completed"
        return bool(db.execute("""UPDATE scheduled_prompt_runs SET state = ?, error = ?, finished_at = ?
            WHERE thread_id = ? AND turn_id = ? AND state = 'review'""",
            ("completed" if completed else "failed", None if completed else TURN_FAILED,
             self.store.clock(), thread_id, turn["id"])).rowcount)

    def _recover(self, row):
        # Read history without resuming or sending. An unknown outcome stays for
        # review, even if no turn is visible yet; providers can persist late.
        state, error = "review", "The runtime stopped before the result was recorded. Review the thread; this prompt will not be sent again."
        if row["thread_id"]:
            try:
                history = self.sessions._read_thread(row["thread_id"])
                turn = next((t for t in history.get("turns", []) if t["id"] == row["turn_id"]), None)
                if turn and turn.get("status") in {"completed", "failed", "interrupted"}:
                    state = "completed" if turn["status"] == "completed" else "failed"
                    error = None if state == "completed" else TURN_FAILED
            except Exception:
                pass  # Unavailable history is not evidence that sending is safe.
        # Taking ownership stops a delayed original worker from sending or
        # recording another outcome for this occurrence.
        self._set_state(row["id"], state, error, run_at=row["run_at"], version=row["version"], new_owner=self.owner)

    def _renew_lease(self, db, now):
        db.execute("INSERT OR REPLACE INTO schedule_runtimes VALUES (?, ?)", (self.owner, now))

    def process_once(self):
        if self.stopped.is_set() or self.sessions.closed:
            return
        now = self.store.clock()
        # This runs every second and usually finds nothing to do, so it reserves
        # the process-wide writer only to renew the lease or change a prompt.
        with self.store.reading(), self.store._connection() as db:
            lease = db.execute("SELECT heartbeat FROM schedule_runtimes WHERE id = ?", (self.owner,)).fetchone()
        # A heartbeat ahead of the clock was saved before the clock was set back.
        if lease is None or not 0 <= now - lease["heartbeat"] < RUNTIME_LEASE_RENEWAL_SECONDS:
            with self.store._connection() as db:
                self._renew_lease(db, now)
        with self.store.reading(), self.store._connection() as db:
            abandoned = db.execute("""SELECT s.* FROM scheduled_prompts s LEFT JOIN schedule_runtimes r ON r.id = s.owner
                WHERE s.state IN ('waiting', 'starting', 'running') AND s.owner != ?
                AND (r.heartbeat IS NULL OR r.heartbeat < ?)""", (self.owner, now - RUNTIME_LEASE_SECONDS)).fetchall()
        for row in abandoned:
            if matches_workspace(row["cwd"], self.sessions.cwd):
                if row["state"] == "waiting":
                    # No send was attempted, so another runtime can safely
                    # reclaim this job after its previous owner's lease ends.
                    with self.store._connection() as db:
                        db.execute("""UPDATE scheduled_prompts SET owner = ? WHERE id = ?
                            AND state = 'waiting' AND owner = ?""", (self.owner, row["id"], row["owner"]))
                else:
                    self._recover(row)
        self._advance_recurring()
        with self.store.reading(), self.store._connection() as db:
            due = db.execute("SELECT * FROM scheduled_prompts WHERE state = 'scheduled' AND run_at <= ? ORDER BY run_at, id", (self.store.clock(),)).fetchall()
        for row in due:
            if not matches_workspace(row["cwd"], self.sessions.cwd):
                continue
            item = self._describe(row)
            if self.stopped.is_set() or self.sessions.closed:
                return
            now = self.store.clock()
            if item["state"] != "scheduled" or item["run_at"] > now:
                continue
            missed = self._expired(item, now)
            with self.store._connection() as db:
                db.execute("BEGIN IMMEDIATE")
                claimed = db.execute("""UPDATE scheduled_prompts SET state = ?, error = ?, owner = ?, waiting_reason = NULL,
                    version = version + 1, updated_at = ? WHERE id = ? AND state = 'scheduled' AND version = ?""",
                    ("missed" if missed else "waiting" if item["target_thread_id"] else "starting", missed,
                     self.owner, now, item["id"], item["version"])).rowcount
                if claimed:
                    self._renew_lease(db, now)
                if claimed and missed:
                    self._record_run(db, item["id"])
            if not claimed:
                continue
            self._changed()
            if not missed and not item["target_thread_id"]:
                self._dispatch(item)
        with self.store.reading(), self.store._connection() as db:
            waiting = db.execute("SELECT * FROM scheduled_prompts WHERE state = 'waiting' AND owner = ? ORDER BY run_at, id", (self.owner,)).fetchall()
        for thread_id in set(self.reconciled) - {row["target_thread_id"] for row in waiting}:
            del self.reconciled[thread_id]
        for row in waiting:
            if matches_workspace(row["cwd"], self.sessions.cwd):
                item = self._describe(row)
                if not self._expire_waiting(item):
                    self._dispatch(item)
        self._advance_recurring()

    def _expired(self, item, now):
        """Return why a known unsent prompt may no longer start, or ``None``."""
        deadline = starting_deadline(item["starting_deadline_seconds"])
        if now - item["run_at"] > deadline:
            return (f"The scheduled time passed more than {_duration(deadline)} before this prompt could start, "
                    "for example while the Mac was asleep, Ribbon Field was unavailable or the conversation was busy. "
                    "The prompt was not sent.")
        recurrence = item["recurrence"]
        # A recurring occurrence always lies inside its window. Run now uses the
        # requested time instead, which the person chose explicitly.
        if (has_window(recurrence) and within_window(recurrence, item["timezone"], item["run_at"])
                and not within_window(recurrence, item["timezone"], now)):
            return "The selected days and active hours ended before this run could start. The prompt was not sent."
        return None

    def _expire_waiting(self, item):
        """Settle a waiting prompt that may no longer start. No send was attempted."""
        reason = self._expired(item, self.store.clock())
        if reason is None:
            return False
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("""UPDATE scheduled_prompts SET state = 'missed', error = ?, version = version + 1,
                updated_at = ? WHERE id = ? AND state = 'waiting' AND owner = ? AND version = ?""",
                (reason, self.store.clock(), item["id"], self.owner, item["version"])).rowcount
            if changed:
                self._record_run(db, item["id"])
        if changed:
            self._changed()
        return True

    def _note_waiting(self, item, reason):
        """Record why a waiting prompt has not started, without changing its version."""
        if item["waiting_reason"] == reason:
            return  # Already recorded; a waiting prompt is checked every second.
        with self.store._connection() as db:
            changed = db.execute("""UPDATE scheduled_prompts SET waiting_reason = ? WHERE id = ? AND state = 'waiting'
                AND owner = ? AND waiting_reason IS NOT ?""", (reason, item["id"], self.owner, reason)).rowcount
        if changed:
            self._changed()

    def _destination_busy(self, item, thread_id):
        """Return a waiting reason from in-memory state and bounded queries, or ``None``.

        No message body or conversation history is loaded. A queued message
        owned by an earlier runtime is shown as paused for review.
        """
        with self.sessions.lock:
            if thread_id in self.sessions.active:
                return WAITING_RUNNING
        with self.store.reading(), self.store._connection() as db:
            if db.execute("""SELECT 1 FROM scheduled_prompts WHERE thread_id = ? AND id != ?
                    AND state IN ('starting', 'running') LIMIT 1""", (thread_id, item["id"])).fetchone():
                return WAITING_SCHEDULE
            # Each probe is an index seek on (thread_id, owner, state), so a
            # long queue costs no more than a short one, matched or not.
            owner = self.sessions.queue.owner
            if db.execute("""SELECT EXISTS (SELECT 1 FROM browser_message_queue WHERE thread_id = ? AND owner < ?)
                    OR EXISTS (SELECT 1 FROM browser_message_queue WHERE thread_id = ? AND owner > ?)
                    OR EXISTS (SELECT 1 FROM browser_message_queue WHERE thread_id = ? AND owner = ? AND state = 'paused')""",
                    (thread_id, owner, thread_id, owner, thread_id, owner)).fetchone()[0]:
                return WAITING_QUEUE_PAUSED
            if db.execute("SELECT 1 FROM browser_message_queue WHERE thread_id = ? LIMIT 1", (thread_id,)).fetchone():
                return WAITING_QUEUED
        return None

    def _expire_claimed(self, item):
        """Settle an occurrence that became ineligible during a slow dispatch.

        Called at the submission boundary, after destination reads, persistence
        waits and thread creation, so a late send cannot cross the deadline or
        the end of the recurrence window. Nothing has been sent.
        """
        reason = self._expired(item, self.store.clock())
        if reason is None:
            return False
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("""UPDATE scheduled_prompts SET state = 'missed', error = ?, version = version + 1,
                updated_at = ? WHERE id = ? AND run_at = ? AND owner = ? AND state IN ('waiting', 'starting')""",
                (reason, self.store.clock(), item["id"], item["run_at"], self.owner)).rowcount
            if changed:
                self._record_run(db, item["id"])
        self._changed()
        return True

    def _dispatch(self, item):
        sending = False
        target = item["target_thread_id"]
        thread_id = None
        try:
            if self.stopped.is_set() or self.sessions.closed:
                raise DispatchStopped("Ribbon Field stopped before this prompt could start.")
            if target:
                thread_id = target
            else:
                if self._expire_claimed(item):
                    return
                settings = item["settings"]
                # Recheck the saved path, model and effort at launch, without fallback.
                if str(Path(settings["cwd"]).resolve()) != settings["cwd"]:
                    raise CoordinationError("The saved workspace path changed. Review this schedule.")
                # Each attempt creates its thread from the saved settings. A
                # thread left by a stopped attempt is not reused: its
                # settings or provider history may have changed since. The
                # row is bound to the thread only after the occupancy check
                # below, so a person's first turn cannot attach to it.
                thread_id = self.sessions.create(settings)["session"]["thread_id"]
            with self.sessions._thread_lock(thread_id):
                if target:
                    from .role_succession import pending_start
                    with self.store.reading(), self.store._connection() as db:
                        # A waiting claim may have moved while this worker waited for the lock.
                        if pending_start(db, thread_id) or not db.execute("""SELECT 1 FROM scheduled_prompts
                                WHERE id=? AND version=? AND target_thread_id=? AND state='waiting' AND owner=?""",
                                (item["id"], item["version"], thread_id, self.owner)).fetchone():
                            return
                    self.sessions._record(thread_id)
                    if self.store.threads.get(thread_id)["attention"] == "archived":
                        raise CoordinationError("The destination thread is closed. Reopen it before sending the message.")
                    self._refuse_former_holder(thread_id)
                    reason = self._destination_busy(item, thread_id)
                    # A visibly busy destination needs no full history read
                    # every second; reconcile periodically to correct state
                    # that a missed provider event left behind.
                    if reason and time.monotonic() - self.reconciled.get(thread_id, -math.inf) < WAITING_RECONCILE_SECONDS:
                        self._note_waiting(item, reason)
                        return
                    detail = self.sessions.read(thread_id)
                    self.reconciled[thread_id] = time.monotonic()
                    if detail["running"] or detail["queuedMessages"]:
                        queued = detail["queuedMessages"]
                        self._note_waiting(item, WAITING_RUNNING if detail["running"] else
                                           WAITING_QUEUE_PAUSED if any(entry["state"] == "paused" for entry in queued)
                                           else WAITING_QUEUED)
                        return
                    # Prior turn events must finish before this schedule can
                    # claim an unbound starting turn. Otherwise an older start
                    # notification could attach itself to the new schedule.
                    self.sessions._await_persistence(thread_id)
                    with self.store._connection() as db:
                        db.execute("BEGIN IMMEDIATE")
                        claimed = db.execute("""UPDATE scheduled_prompts SET state = 'starting', version = version + 1,
                            updated_at = ? WHERE id = ? AND state = 'waiting' AND owner = ? AND version = ?
                            AND NOT EXISTS (SELECT 1 FROM scheduled_prompts WHERE thread_id = ?
                                AND state IN ('starting', 'running'))""",
                            (self.store.clock(), item["id"], self.owner, item["version"], thread_id)).rowcount
                        if claimed:
                            self._renew_lease(db, self.store.clock())
                    if not claimed:
                        with self.store.reading(), self.store._connection() as db:
                            other = db.execute("""SELECT 1 FROM scheduled_prompts WHERE thread_id = ? AND id != ?
                                AND state IN ('starting', 'running')""", (thread_id, item["id"])).fetchone()
                        if other:
                            self._note_waiting(item, WAITING_SCHEDULE)
                        return
                else:
                    # A person may open the newly created thread immediately.
                    with self.sessions.lock:
                        occupied = thread_id in self.sessions.active or bool(self.sessions._history(thread_id).get("turns"))
                    if occupied:
                        raise CoordinationError("The new thread received other input before this prompt could start.")
                with self.store._connection() as db:
                    db.execute("UPDATE scheduled_prompts SET thread_id = ? WHERE id = ? AND run_at = ?", (thread_id, item["id"], item["run_at"]))
                self._changed()
                if self.stopped.is_set() or self.sessions.closed:
                    raise DispatchStopped("Ribbon Field stopped before this prompt could start.")
                sending = True
                result = self.sessions.send(thread_id, {"message": item["message"], "mentions": item["mentions"]}, start_only=True,
                                            preserve_text=True, provenance_label=SCHEDULED_PROMPT_LABEL,
                                            admission=lambda: self._admit(item))
            # Also supports providers that return before emitting turn/started.
            with self.store._connection() as db:
                db.execute("""UPDATE scheduled_prompts SET state = 'running', turn_id = ?, updated_at = ?,
                    version = version + 1 WHERE id = ? AND run_at = ? AND owner = ? AND state = 'starting'""",
                    (result["turn"]["id"], self.store.clock(), item["id"], item["run_at"], self.owner))
            self._changed()
        except Exception as exc:
            from .codex_app_server import BrowserBusyError, BrowserNotSubmittedError
            cause = exc.__cause__ if isinstance(exc, BrowserNotSubmittedError) else exc
            if isinstance(cause, ScheduleClaimLost):
                return  # The runtime that reclaimed this occurrence owns its outcome.
            if isinstance(cause, ScheduleIneligible):
                self._unsubmitted(item, "missed", str(cause))
                return
            if sending and isinstance(exc, (BrowserBusyError, BrowserNotSubmittedError)):
                # Both errors prove that the provider accepted no input. Review
                # is reserved for a delivery that may have started.
                self._unsubmitted(item, "waiting" if target and isinstance(exc, BrowserBusyError) else "failed", str(exc))
                return
            if sending:
                self._uncertain(item, str(exc))
                return
            if isinstance(exc, DispatchStopped) and self._release(item, "waiting" if target else "scheduled"):
                return
            self._set_state(item["id"], "failed", str(exc), run_at=item["run_at"], owner=self.owner)

    def _refuse_former_holder(self, thread_id):
        """A scheduled prompt never wakes a conversation that formerly held a role."""
        from .workspace_roles import former_holder
        with self.store.reading(), self.store._connection() as db:
            former = former_holder(db, thread_id)
        if former:
            holder = former["holder_session_id"]
            current = f"its current holder is {holder}" if holder else "the role is vacant"
            raise CoordinationError(f"This thread no longer holds the {former['name']} role, so a scheduled prompt "
                                    f"will not wake it; {current}. Schedule the message for the role's current holder.")

    def _admit(self, item):
        """Confirm at the provider boundary that this worker may still send."""
        with self.store.reading(), self.store._connection() as db:
            row = db.execute("SELECT state, owner FROM scheduled_prompts WHERE id = ? AND run_at = ?",
                             (item["id"], item["run_at"])).fetchone()
        if row is None or row["owner"] != self.owner or row["state"] not in {"starting", "running", "completed", "failed"}:
            raise ScheduleClaimLost("Another runtime settled this scheduled prompt.")
        reason = self._expired(item, self.store.clock())
        if reason is not None:
            raise ScheduleIneligible(reason)

    def _release(self, item, state):
        """Return an unsent occurrence on shutdown so the next runtime delivers it.

        A waiting row stays waiting and is reclaimed after this runtime's lease;
        a new-thread row returns to scheduled with the thread it showed before
        this attempt, and the next attempt creates a fresh thread from the
        saved settings.
        """
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("""UPDATE scheduled_prompts SET state = ?, owner = CASE WHEN ? = 'scheduled' THEN NULL ELSE owner END,
                thread_id = CASE WHEN ? = 'scheduled' THEN ? ELSE thread_id END, version = version + 1, updated_at = ?
                WHERE id = ? AND run_at = ? AND owner = ? AND state IN ('waiting', 'starting')""",
                (state, state, state, item["thread_id"], self.store.clock(), item["id"], item["run_at"], self.owner)).rowcount
        if changed:
            self._changed()
        return bool(changed)

    def _uncertain(self, item, error):
        """Park an occurrence whose send may have started; it is never sent again.

        An outcome that ``event`` bound to this run while the send was in
        flight may belong to another turn in the conversation, so a completed
        or failed state does not settle an uncertain delivery.
        """
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            # Clearing turn_id keeps a later event for another turn from
            # settling this review as completed or failed.
            changed = db.execute("""UPDATE scheduled_prompts SET state = 'review', error = ?, turn_id = NULL,
                version = version + 1, updated_at = ? WHERE id = ? AND run_at = ? AND owner = ?
                AND state IN ('starting', 'running', 'completed', 'failed', 'review')""",
                (error + " Delivery may have started. Open the thread before retrying; this prompt will not be sent again.",
                 self.store.clock(), item["id"], item["run_at"], self.owner)).rowcount
            if changed:
                self._record_run(db, item["id"])
        self._changed()

    def _unsubmitted(self, item, state, error):
        """Settle a claimed run whose prompt provably never reached the provider.

        A busy existing conversation returns to ``waiting``; any other refusal
        fails the run, so a recurrence continues at its next time. A turn that
        started in the conversation after the claim was bound to this run by
        ``event``; neither that turn nor its outcome belongs to this prompt.
        Only this worker advances its own runs, so ``run_at`` still names the
        claimed run.
        """
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("""UPDATE scheduled_prompts SET state = ?, error = ?, turn_id = NULL,
                version = version + 1, updated_at = ? WHERE id = ? AND run_at = ? AND owner = ?
                AND state IN ('starting', 'running', 'completed', 'failed')""",
                (state, None if state == "waiting" else error if error.endswith("The prompt was not sent.")
                 else error + " The prompt was not sent.",
                 self.store.clock(), item["id"], item["run_at"], self.owner)).rowcount
            if changed and state == "waiting":
                db.execute("UPDATE scheduled_prompts SET waiting_reason = ? WHERE id = ?", (WAITING_BUSY, item["id"]))
            if changed:
                db.execute("DELETE FROM scheduled_prompt_runs WHERE schedule_id = ? AND run_at = ?", (item["id"], item["run_at"]))
                self._record_run(db, item["id"])
        self._changed()

    def start(self):
        if self.worker is None:
            self.started_at = self.store.clock()
            self.worker = threading.Thread(target=self._run, name="scheduled-prompts", daemon=True)
            self.worker.start()

    def _run(self):
        while not self.stopped.is_set() and not self.sessions.closed:
            try:
                self.process_once()
            except Exception:
                logging.getLogger(__name__).exception("Scheduled prompt worker failed")
            self.stopped.wait(1)

    def close(self):
        self.stopped.set()
        if self.worker is not None:
            self.worker.join(timeout=5)
        with self.store._connection() as db:
            db.execute("DELETE FROM schedule_runtimes WHERE id = ?", (self.owner,))
