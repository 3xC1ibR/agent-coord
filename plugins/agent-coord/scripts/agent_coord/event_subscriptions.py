"""Durable one-shot turn, assignment and job events delivered through the ordinary inbox.

Matching and message receipts are atomic. Provider execution is deliberately left
to the inbox wake transport (including its Stop and uncertain-send protections).
"""
from __future__ import annotations

import json
import logging
import math
import threading
import uuid

from .store import CoordinationError
from .workspaces import matches_workspace

JOB_TERMINAL = {"completed", "failed", "cancelled", "timed_out", "unknown"}
# An assignment whose conversation runs no turn for this long, without a finished
# checkpoint, is reported as idle so its creator never waits on that convention alone.
# In six weeks of assignments, three in four follow-on turns began within 15 minutes.
ASSIGNMENT_IDLE_SECONDS = 900
# The conversation's own pending subscription is a deliberate wait and extends the allowance to this bound.
ASSIGNMENT_WAIT_SECONDS = 4 * 3600


def result_snapshot(db, session_id, turn_id, assignment_message_id):
    """Read the checkpoint frozen at completion and the matching lifecycle report."""
    from .context_lifecycle import snapshot_for_assignment
    row = db.execute("""SELECT c.* FROM turn_notification_context n
        JOIN thread_checkpoints c ON c.id = n.checkpoint_id
        WHERE n.thread_id = ? AND n.turn_key = ? AND c.thread_id = n.thread_id""",
        (session_id, turn_id)).fetchone()
    checkpoint = None if row is None else {key: row[key] for key in (
        "id", "phase", "summary", "next_action", "next_actor", "turn_id", "created_at")}
    lifecycle = snapshot_for_assignment(db, session_id, assignment_message_id, turn_id,
                                       checkpoint_id=checkpoint["id"]) if checkpoint is not None else None
    return {"checkpoint": checkpoint, "context_lifecycle": lifecycle}


class EventSubscriptions:
    def __init__(self, store, cwd=None):
        self.store = store
        self.cwd = cwd
        self.worker = None
        self.stopped = threading.Event()
        self._managed_jobs = None
        with store._connection() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS event_subscriptions (
                    id TEXT PRIMARY KEY, owner_session_id TEXT NOT NULL REFERENCES sessions(session_id),
                    cwd TEXT NOT NULL, mode TEXT NOT NULL, continuation TEXT NOT NULL,
                    state TEXT NOT NULL, deadline REAL, message_id INTEGER REFERENCES messages(id),
                    request_json TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS event_subscription_items (
                    subscription_id TEXT NOT NULL REFERENCES event_subscriptions(id),
                    id TEXT NOT NULL, kind TEXT NOT NULL, session_id TEXT, turn_id TEXT, job_id TEXT,
                    state TEXT NOT NULL DEFAULT 'pending', outcome_json TEXT,
                    message_id INTEGER REFERENCES messages(id), PRIMARY KEY(subscription_id, id)
                );
                CREATE INDEX IF NOT EXISTS event_subscriptions_pending ON event_subscriptions(state);
            """)
            db.execute("BEGIN IMMEDIATE")
            columns = {row[1] for row in db.execute("PRAGMA table_info(event_subscription_items)")}
            if "assignment_message_id" not in columns:
                db.execute("ALTER TABLE event_subscription_items ADD COLUMN assignment_message_id INTEGER REFERENCES messages(id)")

    def create_for_message(self, db, message, *, terminal=False):
        """Subscribe atomically with an app agent's initial inbox message.

        The first provider turn does not exist yet. Delivery evidence defines
        the first turn to watch, even when the subscription outlives that turn.
        The caller owns the transaction and has already initialized this schema.
        """
        owner = self._owner(db, message["sender_session_id"])
        identifier = f"app-agent:{message['id']}"
        now = self.store.clock()
        db.execute("""INSERT INTO event_subscriptions
            (id, owner_session_id, cwd, mode, continuation, state, request_json, created_at, updated_at)
            VALUES (?, ?, ?, 'all', ?, 'pending', ?, ?, ?)""",
            (identifier, message["sender_session_id"], owner["cwd"],
             ("Review the assignment outcome and checkpoint before resuming the original task. "
              "Delivery receipts are automatic; no reply is required." if terminal else
              "Read the app agent's result and checkpoint, evaluate any context_lifecycle advice, "
              "and continue the original task. A turn ending does not establish assignment success. "
              "Delivery receipts are automatic; no reply is required."),
             json.dumps({"assignment_message_id": message["id"]}), now, now))
        db.execute("""INSERT INTO event_subscription_items
            (subscription_id, id, kind, session_id, assignment_message_id)
            VALUES (?, '1', ?, ?, ?)""", (identifier, "assignment" if terminal else "message",
                                     message["recipient_session_id"], message["id"]))
        return identifier

    def _jobs(self):
        if self._managed_jobs is None:
            from .jobs import ManagedJobs
            self._managed_jobs = ManagedJobs(self.store)
        return self._managed_jobs

    @staticmethod
    def _text(value, label):
        if not isinstance(value, str) or not value.strip() or len(value) > 200 or "\0" in value:
            raise CoordinationError(f"{label} must be nonempty text of at most 200 characters.")
        return value

    def _owner(self, db, session_id):
        row = db.execute("SELECT cwd FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        if row is None or not matches_workspace(row["cwd"], self.cwd):
            raise CoordinationError("Subscription owner not found in this workspace.")
        return row

    def _get(self, db, session_id, subscription_id):
        self._owner(db, session_id)
        row = db.execute("SELECT * FROM event_subscriptions WHERE id = ? AND owner_session_id = ?",
                         (subscription_id, session_id)).fetchone()
        if row is None or not matches_workspace(row["cwd"], self.cwd):
            raise CoordinationError("Event subscription not found.")
        return row

    @staticmethod
    def _describe(db, row):
        result = dict(row)
        result.pop("request_json")
        result["subscription_id"] = result["id"]
        result["items"] = []
        for item in db.execute("SELECT * FROM event_subscription_items WHERE subscription_id = ? ORDER BY id", (row["id"],)):
            target = dict(item)
            outcome = target.pop("outcome_json")
            target["outcome"] = json.loads(outcome) if outcome else None
            result["items"].append(target)
        result["message_ids"] = sorted({item["message_id"] for item in result["items"] if item["message_id"] is not None}
                                       | ({row["message_id"]} if row["message_id"] is not None else set()))
        return result

    def create(self, session_id, *, sessions=None, turns=None, jobs=None, terminal_sessions=None, mode="all",
               continuation="", timeout=None, subscription_id=None):
        self._text(session_id, "Owner session")
        if not isinstance(mode, str) or mode not in {"each", "any", "all"}:
            raise CoordinationError("Event mode must be each, any, or all.")
        if not isinstance(continuation, str) or len(continuation) > 16000:
            raise CoordinationError("Continuation must be text of at most 16000 characters.")
        if timeout is not None:
            try:
                valid_timeout = type(timeout) in (float, int) and math.isfinite(timeout) and timeout > 0
            except OverflowError:
                valid_timeout = False
            if not valid_timeout:
                raise CoordinationError("Timeout must be a finite positive number of seconds.")
        targets = [([] if value is None else value) for value in (sessions, turns, jobs, terminal_sessions)]
        if any(not isinstance(value, list) for value in targets) or not 0 < sum(map(len, targets)) <= 100:
            raise CoordinationError("Choose between 1 and 100 explicit event targets in lists.")
        sessions, turns, jobs, terminal_sessions = targets
        for target in sessions + terminal_sessions:
            self._text(target, "Watched session")
            if target == session_id:
                raise CoordinationError("Cannot watch your own session or turn.")
        for target in turns:
            if not isinstance(target, dict) or set(target) != {"session_id", "turn_id"}:
                raise CoordinationError("Each turn requires session_id and turn_id.")
            self._text(target["session_id"], "Watched session")
            self._text(target["turn_id"], "Watched turn")
            if target["session_id"] == session_id:
                raise CoordinationError("Cannot watch your own session or turn.")
        for job in jobs:
            self._text(job, "Job ID")
        subscription_id = self._text(str(uuid.uuid4()) if subscription_id is None else subscription_id, "Subscription ID")
        request_fields = dict(sessions=sessions, turns=turns, jobs=jobs, mode=mode,
                              continuation=continuation, timeout=timeout)
        if terminal_sessions:
            request_fields["terminal_sessions"] = terminal_sessions
        request = json.dumps(request_fields, sort_keys=True)
        if jobs:
            self._jobs()  # Initialize schema before taking the subscription write lock.
            for job in jobs:
                self._jobs().get(session_id, job)  # May recover stale jobs; never nest its writer.
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            owner = self._owner(db, session_id)
            existing = db.execute("SELECT * FROM event_subscriptions WHERE id = ?", (subscription_id,)).fetchone()
            if existing:
                existing = self._get(db, session_id, subscription_id)
                if existing["request_json"] != request:
                    raise CoordinationError("Subscription ID already has a different request.")
                return self._describe(db, existing)
            items = set()
            for watched in sessions:
                row = db.execute("SELECT turn_key FROM work_threads WHERE thread_id = ?", (watched,)).fetchone()
                if row is None or not row["turn_key"]:
                    raise CoordinationError("Watched session has no retained turn.")
                items.add(("turn", watched, row["turn_key"], None))
            for watched in terminal_sessions:
                row = db.execute("SELECT turn_key FROM work_threads WHERE thread_id = ?", (watched,)).fetchone()
                if row is None:
                    raise CoordinationError("Watched session not found.")
                items.add(("assignment", watched, row["turn_key"], None))
            for target in turns:
                if not db.execute("SELECT 1 FROM sessions WHERE session_id = ?", (target["session_id"],)).fetchone():
                    raise CoordinationError("Watched session not found.")
                items.add(("turn", target["session_id"], target["turn_id"], None))
            for job in jobs:
                if not db.execute("SELECT 1 FROM jobs WHERE id = ? AND owner_session_id = ?", (job, session_id)).fetchone():
                    raise CoordinationError("Command job not found for this owner.")
                items.add(("job", None, None, job))
            now = self.store.clock()
            deadline = now + timeout if timeout is not None else None
            if deadline is not None and not math.isfinite(deadline):
                raise CoordinationError("Timeout deadline is out of range.")
            db.execute("""INSERT INTO event_subscriptions
                (id, owner_session_id, cwd, mode, continuation, state, deadline, request_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)""",
                       (subscription_id, session_id, owner["cwd"], mode, continuation, deadline, request, now, now))
            for index, (kind, watched, turn, job) in enumerate(sorted(items, key=repr)):
                db.execute("""INSERT INTO event_subscription_items
                    (subscription_id, id, kind, session_id, turn_id, job_id) VALUES (?, ?, ?, ?, ?, ?)""",
                           (subscription_id, str(index + 1), kind, watched, turn, job))
            return self._describe(db, self._get(db, session_id, subscription_id))

    def list(self, session_id):
        with self.store._connection() as db:
            self._owner(db, session_id)
            return [self._describe(db, row) for row in db.execute(
                "SELECT * FROM event_subscriptions WHERE owner_session_id = ? ORDER BY created_at, id", (session_id,))
                    if matches_workspace(row["cwd"], self.cwd)]

    def get(self, session_id, subscription_id):
        with self.store._connection() as db:
            return self._describe(db, self._get(db, session_id, subscription_id))

    def cancel(self, session_id, subscription_id):
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._get(db, session_id, subscription_id)
            now = self.store.clock()
            # Pending inbox delivery can still be cancelled after matching. An
            # already delivered/provider-accepted event cannot be recalled.
            record = self._describe(db, row)
            for message_id in record["message_ids"]:
                db.execute("""UPDATE messages SET delivered_at = ?, suppressed_at = ?
                              WHERE id = ? AND delivered_at IS NULL AND thread_id LIKE 'event:%'""", (now, now, message_id))
            db.execute("UPDATE event_subscriptions SET state = 'cancelled', updated_at = ? WHERE id = ?", (now, row["id"]))
            db.execute("UPDATE event_subscription_items SET state = 'cancelled' WHERE subscription_id = ? AND message_id IS NULL", (row["id"],))
            return self._describe(db, self._get(db, session_id, subscription_id))

    def _assignment_outcome(self, db, item, created_at, deadline, now):
        """First terminal signal at or after the subscription was created.

        The creation time is the floor for both forms, so nothing a previous
        assignment left in the conversation can resolve this one.
        """
        thread_id = item["session_id"]
        thread = db.execute("""SELECT t.*, s.ended_at, s.turn_active FROM work_threads t
            JOIN sessions s ON s.session_id=t.thread_id WHERE t.thread_id=?""", (thread_id,)).fetchone()
        if thread is None:
            return None

        def outcome(state, at, turn_id=None, **details):
            if deadline is not None and at > deadline:
                return None
            return {"kind": "assignment", "session_id": thread_id, "state": state,
                    "completed_at": at, "turn_id": turn_id,
                    "result_ref": {"session_id": thread_id, "turn_id": turn_id}, **details}

        signals = []
        if thread["attention"] == "archived":
            signals.append(outcome("archived", thread["updated_at"], thread["turn_id"]))
        elif thread["ended_at"] is not None:
            # App conversations remain open when the runtime releases an idle
            # provider handle. Only archive closes an app conversation.
            browser_table = db.execute("SELECT 1 FROM sqlite_master WHERE name='browser_sessions'").fetchone()
            browser_session = browser_table and db.execute(
                "SELECT 1 FROM browser_sessions WHERE thread_id=?", (thread_id,)).fetchone()
            if not browser_session:
                signals.append(outcome("closed", thread["ended_at"], thread["turn_id"]))

        message_id = item["assignment_message_id"]
        turn_key = item["turn_id"]
        started = True
        if message_id is not None:
            # A transferred assignment can have started on a previous holder.
            # Its initial turn is evidence of delivery, never a turn on the successor.
            message = db.execute("""SELECT recipient_session_id, COALESCE(recipient_turn_id, wake_turn_id) AS turn_id
                FROM messages WHERE id=?""", (message_id,)).fetchone()
            turn_key = message["turn_id"] if message and message["recipient_session_id"] == thread_id else None
            # Until delivery, only archive, closure or the idle allowance can resolve the assignment.
            started = bool(message and message["turn_id"])

        checkpoint_columns = "id, phase, summary, next_action, next_actor, turn_id, refreshed_at"
        if started:
            # A later checkpoint or a later turn must not hide the one that declared the work finished.
            finished = db.execute(f"""SELECT {checkpoint_columns}, created_at FROM thread_checkpoints
                WHERE thread_id=? AND phase='finished' AND refreshed_at>=? ORDER BY id LIMIT 1""",
                (thread_id, created_at)).fetchone()
            if finished:
                checkpoint = {key: finished[key] for key in checkpoint_columns.split(", ")}
                saved_at = finished["created_at"] if finished["created_at"] >= created_at else finished["refreshed_at"]
                signals.append(outcome("finished", saved_at, finished["turn_id"], checkpoint=checkpoint))

            # The assignment's own first turn cannot predate it; any other turn must end at or after the floor.
            ended = db.execute("""SELECT c.id, c.turn_key, c.status, c.completed_at FROM turn_completions c
                WHERE c.thread_id=? AND c.status IN ('failed', 'interrupted')
                    AND (c.completed_at>=? OR (? AND c.turn_key=?))
                ORDER BY c.id LIMIT 1""", (thread_id, created_at, message_id is not None, turn_key)).fetchone()
            if ended:
                details = result_snapshot(db, thread_id, ended["turn_key"], message_id) if message_id else {}
                state = ended["status"]
                if db.execute("SELECT 1 FROM turn_stop_requests WHERE thread_id=? AND turn_id=?",
                              (thread_id, ended["turn_key"])).fetchone():
                    state = "interrupted"
                    details["termination"] = {"origin": "user", "reason": "stopped", "execution": "unknown"}
                signals.append(outcome(state, ended["completed_at"], ended["turn_key"],
                                       completion_id=ended["id"], **details))

            ask = db.execute("""SELECT id, created_at FROM asks
                WHERE session_id=? AND status='open' AND blocking=1 AND created_at>=?
                ORDER BY id LIMIT 1""", (thread_id, created_at if message_id else 0)).fetchone()
            if ask:
                signals.append(outcome("blocked", ask["created_at"], thread["turn_id"], ask_id=ask["id"]))

            # Use the emitted watchdog alert, since an incident can exist before its
            # inactivity allowance has elapsed.
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='app_agent_stall_alerts'").fetchone():
                stall = db.execute("""SELECT i.turn_id, a.id AS alert_id, a.created_at AS alerted_at FROM app_agent_stall_incidents i
                    JOIN app_agent_stall_alerts a ON a.incident_id=i.id
                    WHERE i.thread_id=? AND i.classification!='failed_turn'
                        AND (a.created_at>=? OR (i.resolved_at IS NULL AND i.turn_id=?))
                    ORDER BY alerted_at, a.id LIMIT 1""", (thread_id, created_at, turn_key)).fetchone()
                if stall:
                    signals.append(outcome("stalled", stall["alerted_at"], stall["turn_id"], alert_id=stall["alert_id"]))

        signals = [signal for signal in signals if signal is not None]
        if not signals and not thread["turn_active"]:
            # Backstop: the conversation stopped running and declared nothing.
            last_completion = db.execute("SELECT MAX(completed_at) FROM turn_completions WHERE thread_id=?",
                                         (thread_id,)).fetchone()[0]
            idle_since = max(created_at, last_completion or 0, thread["turn_started_at"] or 0)
            waiting = db.execute("SELECT 1 FROM event_subscriptions WHERE owner_session_id=? AND state='pending' LIMIT 1",
                                 (thread_id,)).fetchone()
            allowance = ASSIGNMENT_WAIT_SECONDS if waiting else ASSIGNMENT_IDLE_SECONDS
            if now >= idle_since + allowance:
                latest = db.execute(f"""SELECT {checkpoint_columns} FROM thread_checkpoints
                    WHERE thread_id=? AND refreshed_at>=? ORDER BY id DESC LIMIT 1""", (thread_id, created_at)).fetchone()
                idle = outcome("idle", idle_since + allowance, thread["turn_id"] if started else None,
                               started=started, idle_since=idle_since, idle_seconds=allowance,
                               checkpoint=dict(latest) if latest else None,
                               detail=("No turn has run for the idle allowance and no finished checkpoint was saved. "
                                       "Inspect the conversation; subscribe again if its work continues."
                                       if started else
                                       "The assignment was not delivered within the idle allowance. "
                                       "Inspect the conversation's inbox before assigning the work again."))
                if idle is not None:
                    signals.append(idle)

        result = min(signals, key=lambda signal: signal["completed_at"], default=None)
        if result is not None and message_id is not None:
            result["assignment_message_id"] = message_id
        return result

    @staticmethod
    def _delivery_turn(db, item):
        """The turn that received a watched message, while the item has not saved it."""
        if item["kind"] != "message" or item["turn_id"]:
            return None
        message = db.execute("""SELECT COALESCE(recipient_turn_id, wake_turn_id) AS turn_id
            FROM messages WHERE id = ? AND recipient_session_id = ?""",
            (item["assignment_message_id"], item["session_id"])).fetchone()
        return message["turn_id"] if message and message["turn_id"] else None

    def _outcome(self, db, owner, item, deadline, created_at, now):
        if item["kind"] == "assignment":
            return self._assignment_outcome(db, item, created_at, deadline, now)
        if item["kind"] in {"turn", "message"}:
            turn_id = item["turn_id"] or self._delivery_turn(db, item)
            if not turn_id:
                return None
            row = db.execute("""SELECT id, status, completed_at FROM turn_completions
                              WHERE thread_id = ? AND turn_key = ?""", (item["session_id"], turn_id)).fetchone()
            if row is None or (deadline is not None and row["completed_at"] > deadline):
                return None
            result = {"kind": "turn", "session_id": item["session_id"], "turn_id": turn_id,
                    "state": row["status"], "completion_id": row["id"], "completed_at": row["completed_at"],
                    "result_ref": {"session_id": item["session_id"], "turn_id": turn_id}}
            if row["status"] != "completed" and db.execute(
                    "SELECT 1 FROM turn_stop_requests WHERE thread_id = ? AND turn_id = ?",
                    (item["session_id"], turn_id)).fetchone():
                result["state"] = "interrupted"
                result["termination"] = {"origin": "user", "reason": "stopped", "execution": "unknown"}
            if item["kind"] == "message":
                result["assignment_message_id"] = item["assignment_message_id"]
                result.update(result_snapshot(db, item["session_id"], turn_id, item["assignment_message_id"]))
            return result
        row = db.execute("SELECT * FROM jobs WHERE id = ? AND owner_session_id = ?", (item["job_id"], owner)).fetchone()
        if row is None or row["state"] not in JOB_TERMINAL:
            return None
        row = dict(row)
        # Job records may expose a completion timestamp; use it when available.
        finished = row.get("finished_at")
        if isinstance(finished, (int, float)) and deadline is not None and finished > deadline:
            return None
        return {"kind": "job", "job_id": item["job_id"], "state": row["state"],
                "finished_at": finished,
                "completed_at": finished if isinstance(finished, (float, int)) else self.store.clock(),
                "exit_code": row.get("exit_code"), "output_path": str(row.get("output_path") or "")[:4096],
                "error": str(row.get("error") or "")[:2000],
                "result_ref": {"job_id": item["job_id"]}}

    def _deliver(self, db, subscription, target, outcomes, now, *, timeout=False):
        user_stops = [o for o in outcomes if (o.get("termination") or {}).get("origin") == "user"]
        if not user_stops and not timeout and len(outcomes) == 1 and outcomes[0].get("assignment_message_id") and outcomes[0]["state"] in {"failed", "interrupted"}:
            from .app_agent_failures import turn_failure_message
            outcome = outcomes[0]
            existing = turn_failure_message(db, subscription["owner_session_id"], outcome["session_id"], outcome["turn_id"])
            if existing is not None:
                return existing  # The automatic failure report already wakes the creator.
        if not timeout and len(outcomes) == 1 and outcomes[0].get("assignment_message_id") and outcomes[0]["state"] == "stalled":
            existing = db.execute("""SELECT message_id FROM app_agent_stall_alerts
                WHERE id=? AND supervisor_id=? AND message_id IS NOT NULL""",
                (outcomes[0]["alert_id"], subscription["owner_session_id"])).fetchone()
            if existing:
                return existing["message_id"]  # The watchdog already notified this supervisor.
        continuation = subscription["continuation"]
        if user_stops:
            continuation = ("The turns marked termination.origin=user were stopped by the user. "
                            "This is not an agent failure. Do not retry, resume, or replace their work "
                            "without a new user instruction. Native tools may still be running; "
                            "inspect their state before any recovery. Delivery receipts are automatic; no reply is required.")
            if len(user_stops) < len(outcomes):
                continuation += " For the other outcomes only: " + subscription["continuation"]
        body = json.dumps({"event": "subscription_timeout" if timeout else "subscription_matched",
                           "subscription_id": subscription["id"], "mode": subscription["mode"],
                           "target": target, "outcomes": outcomes, "continuation": continuation,
                           "meaning": ("Assignment outcomes identify completion or a condition that needs attention."
                                       if any(o["kind"] == "assignment" for o in outcomes) else
                                       "Turn completion is not assignment completion.")}, ensure_ascii=True)
        message, _ = self.store._insert_message(
            db, sender_session_id=subscription["owner_session_id"], recipient_session_id=subscription["owner_session_id"],
            body=body, classification="action_required", thread_id=f"event:{subscription['id']}:{target}",
            reply_required=False, now=now)
        return message["id"]

    def _pending(self, db):
        return [row for row in db.execute("""SELECT s.*, t.attention FROM event_subscriptions s
            JOIN work_threads t ON t.thread_id = s.owner_session_id WHERE s.state = 'pending'
            ORDER BY s.created_at, s.id""") if matches_workspace(row["cwd"], self.cwd)]

    @staticmethod
    def _items(db, subscription_id):
        return db.execute("SELECT * FROM event_subscription_items WHERE subscription_id = ? ORDER BY id",
                          (subscription_id,)).fetchall()

    def _is_due(self, db, sub, now):
        """Whether processing this subscription would record or deliver anything."""
        items = self._items(db, sub["id"])
        for item in items:
            if item["state"] == "pending" and (self._delivery_turn(db, item) or self._outcome(
                    db, sub["owner_session_id"], item, sub["deadline"], sub["created_at"], now) is not None):
                return True
        if sub["attention"] == "archived":
            return False
        if sub["deadline"] is not None and now >= sub["deadline"]:
            return True
        # Matches saved while the owner was archived are delivered once it reopens.
        matched = [item for item in items if item["outcome_json"] is not None]
        if len(matched) == len(items):
            return True
        return (sub["mode"] == "any" and bool(matched)
                or sub["mode"] == "each" and any(item["message_id"] is None for item in matched))

    def process_once(self):
        # This runs every second and usually finds nothing to record, so it must
        # not reserve the process-wide writer until a subscription is due.
        with self.store.reading(), self.store._connection() as db:
            watched = db.execute("""SELECT DISTINCT s.cwd, s.owner_session_id, i.job_id
                FROM event_subscription_items i JOIN event_subscriptions s ON s.id = i.subscription_id
                WHERE s.state = 'pending' AND i.state = 'pending' AND i.kind = 'job'""").fetchall()
        watched = [(job["owner_session_id"], job["job_id"]) for job in watched if matches_workspace(job["cwd"], self.cwd)]
        if watched:
            # Recover stale jobs before matching, outside the transaction below.
            # A removed job must not prevent other events or timeouts from progressing.
            for job_id in self._jobs().reconcile(watched):
                logging.getLogger(__name__).warning("Watched command job is unavailable: %s", job_id)
        with self.store.reading(), self.store._connection() as db:
            db.execute("BEGIN")  # One snapshot for all of the checks below.
            now = self.store.clock()
            due = {sub["id"] for sub in self._pending(db) if self._is_due(db, sub, now)}
        if not due:
            return []
        emitted = []
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            now = self.store.clock()
            # Match again under the writer: another process may have delivered or
            # cancelled a subscription since the snapshot.
            for sub in self._pending(db):
                if sub["id"] not in due:
                    continue
                items = self._items(db, sub["id"])
                for item in items:
                    if item["state"] != "pending":
                        continue
                    if turn_id := self._delivery_turn(db, item):
                        db.execute("UPDATE event_subscription_items SET turn_id = ? WHERE subscription_id = ? AND id = ?",
                                   (turn_id, sub["id"], item["id"]))
                    outcome = self._outcome(db, sub["owner_session_id"], item, sub["deadline"], sub["created_at"], now)
                    if outcome is not None:
                        db.execute("""UPDATE event_subscription_items SET state = 'matched', outcome_json = ?
                            WHERE subscription_id = ? AND id = ?""", (json.dumps(outcome), sub["id"], item["id"]))
                record = self._describe(db, sub)
                matched = [item for item in record["items"] if item["outcome"] is not None]
                expired = sub["deadline"] is not None and now >= sub["deadline"]
                ready = bool(matched) if sub["mode"] in {"any", "each"} else len(matched) == len(items)
                if sub["attention"] == "archived":
                    continue  # Persist matches but never reopen a closed owner.
                if sub["mode"] == "each":
                    for item in matched:
                        if item["message_id"] is None:
                            receipt = self._deliver(db, sub, item["id"], [item["outcome"]], now)
                            emitted.append(receipt)
                            db.execute("""UPDATE event_subscription_items SET state = 'fired', message_id = ?
                                WHERE subscription_id = ? AND id = ?""", (receipt, sub["id"], item["id"]))
                    ready = len(matched) == len(items)
                elif ready:
                    # any reports the first durable match, all reports every terminal outcome.
                    outcomes = [min(matched, key=lambda item: (item["outcome"]["completed_at"], item["id"]))] if sub["mode"] == "any" else matched
                    receipt = self._deliver(db, sub, "group", [item["outcome"] for item in outcomes], now)
                    emitted.append(receipt)
                    db.execute("UPDATE event_subscriptions SET message_id = ? WHERE id = ?", (receipt, sub["id"]))
                if ready:
                    db.execute("UPDATE event_subscriptions SET state = 'fired', updated_at = ? WHERE id = ?", (now, sub["id"]))
                elif expired:
                    receipt = self._deliver(db, sub, "timeout", [item["outcome"] for item in matched], now, timeout=True)
                    emitted.append(receipt)
                    db.execute("UPDATE event_subscriptions SET state = 'timed_out', message_id = ?, updated_at = ? WHERE id = ?", (receipt, now, sub["id"]))
                    db.execute("UPDATE event_subscription_items SET state = 'timed_out' WHERE subscription_id = ? AND state = 'pending'", (sub["id"],))
        return emitted

    def start(self):
        if self.worker is None or not self.worker.is_alive():
            self.stopped.clear()
            self.worker = threading.Thread(target=self._run, name="event-subscriptions", daemon=True)
            self.worker.start()

    def _run(self):
        while not self.stopped.is_set():
            try:
                self.process_once()
            except Exception:
                logging.getLogger(__name__).exception("Event subscription worker failed")
            self.stopped.wait(1)

    def close(self):
        self.stopped.set()
        if self.worker is not None:
            self.worker.join(timeout=5)
