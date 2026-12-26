"""Durable agent requests executed by the app that owns provider connections."""
from __future__ import annotations

import json
import logging
from pathlib import Path
import threading
import time
import uuid

from .navigation import NavigationStore
from .app_agent_failures import notify_creation_failure
from .context import caller_directory
from .store import CoordinationError
from .organization import CREATION_MODE_SQL
from .workspaces import matches_workspace

LEASE_SECONDS = 60
QUEUED_STATES = {"queued_create-user-thread", "queued_resume", "queued_interrupt", "queued_wake_resume", "queued_sidecar",
                 "queued_session", "queued_schedule", "queued_bound_create", "queued_bound_create-user-thread"}
TERMINAL = {"completed", "failed", "uncertain", "cancelled"}
SETTINGS = ("cwd", "model", "effort", "yolo")

# The partial index app_control_catalog_requests serves this statement. Its
# operation list must match the index, or SQLite reads every finished request.
EXPIRED_CATALOG_REQUESTS_SQL = """DELETE FROM app_control_requests
    WHERE operation IN ('models', 'provider-limits')
      AND status IN ('completed', 'failed', 'cancelled')
      AND updated_at < ? AND request_id != ?"""


class AppControl:
    def __init__(self, store):
        self.store = store
        with store.reading(), store._connection() as db:
            if db.execute("""SELECT COUNT(*) FROM sqlite_master WHERE name IN
                ('app_control_requests','app_control_runtimes','app_control_pending','app_control_creator_metadata',
                 'app_control_sender_requests','app_control_thread_requests',
                 'app_control_sidecar_requests','app_control_catalog_requests')""").fetchone()[0] == 8:
                return
        with store._connection() as db:
            db.executescript(f"""
                CREATE TABLE IF NOT EXISTS app_control_requests (
                    request_id TEXT PRIMARY KEY, operation TEXT NOT NULL,
                    sender_session_id TEXT NOT NULL, cwd TEXT NOT NULL,
                    thread_id TEXT, payload_json TEXT NOT NULL,
                    status TEXT NOT NULL, owner TEXT, result_json TEXT,
                    error TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS app_control_runtimes (
                    id TEXT PRIMARY KEY, heartbeat REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS app_control_pending ON app_control_requests(status, updated_at);
                CREATE INDEX IF NOT EXISTS app_control_catalog_requests ON app_control_requests(status, updated_at)
                    WHERE operation IN ('models', 'provider-limits');
                CREATE INDEX IF NOT EXISTS app_control_sidecar_requests ON app_control_requests(
                    json_extract(payload_json, '$.target_id'), request_id)
                    WHERE operation = 'sidecar' AND status NOT IN ('completed', 'cancelled');
                CREATE INDEX IF NOT EXISTS app_control_sender_requests ON app_control_requests(
                    sender_session_id, operation, status, created_at, request_id);
                CREATE INDEX IF NOT EXISTS app_control_thread_requests ON app_control_requests(
                    thread_id, operation, status, created_at, request_id, sender_session_id);
                CREATE INDEX IF NOT EXISTS app_control_creator_metadata ON app_control_requests(
                    created_at, request_id, thread_id, sender_session_id, {CREATION_MODE_SQL})
                    WHERE operation = 'create' AND thread_id IS NOT NULL
                    AND status IN ('running', 'completed', 'uncertain');
            """)

    def sidecar_request_ids(self, thread_id):
        """Read only the selected conversation's unresolved sidecar requests.

        This five-second UI poll must neither scan unrelated request payloads
        nor reserve writer admission while discovering request identifiers.
        """
        with self.store.reading(), self.store._connection() as db:
            return [row[0] for row in db.execute("""SELECT request_id
                FROM app_control_requests INDEXED BY app_control_sidecar_requests
                WHERE operation = 'sidecar' AND status NOT IN ('completed', 'cancelled')
                AND json_extract(payload_json, '$.target_id') = ?""", (thread_id,))]

    def settings(self, thread_id, *, include_instructions=False):
        session = self.store.get_session(thread_id)
        with self.store.reading(), self.store._connection() as db:
            row = None
            if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'browser_sessions'").fetchone():
                row = db.execute("SELECT * FROM browser_sessions WHERE thread_id = ?", (thread_id,)).fetchone()
        if not row:
            raise CoordinationError("This is a terminal session. Settings controls require an app conversation.")
        result = dict(row)
        result["yolo"] = bool(result["yolo"])
        result["archived"] = bool(result["archived"])
        result["session_id"] = thread_id
        from .execution_state import permission_settings
        with self.store.reading(), self.store._connection() as db:
            result["permissions"] = permission_settings(db, result, session["execution"])
        result["url"] = NavigationStore(self.store).link(thread=thread_id)["url"]
        from . import instruction_bindings
        # Request receipts persist this result; only the explicit settings read includes the text.
        result["instruction_binding"] = (instruction_bindings.detail(self.store, thread_id) if include_instructions
                                         else instruction_bindings.summary(instruction_bindings.load(self.store, thread_id))
                                         if result.get("instruction_revision") else None)
        return result

    def request(self, operation, sender_session_id, payload, *, thread_id=None, request_id=None):
        if operation == "provider-limits" and sender_session_id is None:
            # Quota belongs to the runtime, not a thread. Keep anonymous receipts
            # compatible with the existing NOT NULL sender column.
            sender_session_id = ""
            default_cwd = caller_directory()
        else:
            default_cwd = self.store.get_session(sender_session_id)["cwd"]
        if operation not in {"create", "create-user-thread", "settings", "models", "provider-limits", "schedule", "move", "resume", "interrupt", "sidecar", "session"}:
            raise CoordinationError("Unknown app control operation.")
        payload = dict(payload)
        if operation == "session" and payload.get("action") == "interrupt" and payload.get("expected_turn_id"):
            from .supervision import authorizes
            with self.store.reading(), self.store._connection() as db:
                supervised = authorizes(db, sender_session_id, thread_id)
                prior = db.execute("SELECT * FROM app_control_requests WHERE request_id=? AND sender_session_id=?",
                                   (request_id, sender_session_id)).fetchone()
            if (prior and prior["operation"] == "session" and prior["thread_id"] == thread_id
                    and json.loads(prior["payload_json"]) == payload):
                return self.status(request_id)  # Preserve pre-upgrade receipts, including uncertain outcomes.
            if supervised or (prior and prior["operation"] == "interrupt"):
                if set(payload) != {"action", "expected_turn_id"}:
                    raise CoordinationError("Invalid interactive command fields.")
                operation = "interrupt"
                payload = {"expected_turn_id": payload["expected_turn_id"],
                           "reason": "Current supervisor requested interruption through session-control."}
        if operation == "interrupt":
            # Exact retries report the immutable result even after ownership or
            # execution changes. They never queue a second provider operation.
            with self.store.reading(), self.store._connection() as db:
                prior = db.execute("SELECT * FROM app_control_requests WHERE request_id=?", (request_id,)).fetchone()
            if prior:
                if (prior["operation"] != operation or prior["sender_session_id"] != sender_session_id
                        or prior["thread_id"] != thread_id or json.loads(prior["payload_json"]) != payload):
                    raise CoordinationError("Request ID already belongs to a different app request.")
                return self.status(request_id)
            from .session_control import validate_interrupt
            cwd = validate_interrupt(self, sender_session_id, thread_id, payload, request_id)
        elif operation == "session":
            from .session_control import validate
            cwd = validate(self, sender_session_id, thread_id, payload)
        elif operation == "sidecar":
            from .sidecars import Sidecars, _quiet_bound
            # Exact retries remain readable after the selected agent becomes busy,
            # the watch completes, or either conversation closes.
            with self.store.reading(), self.store._connection() as db:
                prior = db.execute("SELECT * FROM app_control_requests WHERE request_id=?", (request_id,)).fetchone()
            if prior:
                saved = json.loads(prior["payload_json"])
                candidate = dict(payload)
                defaults = {
                    "mode": "notify",
                    "context_mode": "delta",
                    "continuous": False,
                    "yolo": False,
                    "max_reviews": 20,
                    "max_interventions": 2,
                    "include_silent": False,
                    "quiet_start": None,
                    "quiet_end": None,
                }
                for key, value in defaults.items():
                    candidate.setdefault(key, value)
                    saved.setdefault(key, value)
                for key in ("quiet_start", "quiet_end"):
                    candidate[key] = _quiet_bound(candidate[key]) or candidate[key]
                candidate["purpose"] = Sidecars.text(candidate.get("purpose"), "Responsibility")
                candidate["target_id"] = Sidecars.text(candidate.get("target_id"), "Target", 200)
                candidate["cwd"] = saved.get("cwd")
                if prior["operation"] != operation or prior["sender_session_id"] != sender_session_id or candidate != saved:
                    raise CoordinationError("Request ID already belongs to a different app request.")
                return self.status(request_id)
            payload = Sidecars(self.store).validate(sender_session_id, payload)
            cwd = payload["cwd"]
        elif operation == "schedule":
            from .schedule_control import validate_request
            payload, cwd = validate_request(self, sender_session_id, payload)
        elif operation in {"settings", "move", "resume"}:
            record = self.settings(thread_id)
            cwd = record["cwd"]
            if operation == "resume":
                expected = payload.get("expected_turn_id")
                if "expected_message_id" in payload:
                    if set(payload) != {"expected_message_id"} or type(payload["expected_message_id"]) is not int or payload["expected_message_id"] <= 0:
                        raise CoordinationError("Wake recovery accepts one positive expected message ID.")
                elif set(payload) - {"expected_turn_id", "reason", "execution_confirmed"} or not isinstance(expected, str) or not expected.strip() or len(expected) > 200:
                    raise CoordinationError("Recovery requires the expected failed or interrupted turn ID.")
                if "reason" in payload:
                    reason = payload["reason"]
                    if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000:
                        raise CoordinationError("Recovery reason must contain 1–1000 characters.")
                    payload["reason"] = reason.strip()
                if "execution_confirmed" in payload and type(payload["execution_confirmed"]) is not bool:
                    raise CoordinationError("Execution confirmation must be a boolean.")
                if payload.get("execution_confirmed") and not payload.get("reason"):
                    raise CoordinationError("Execution confirmation requires a reason describing the native-state evidence.")
                from .supervision import authorizes
                with self.store.reading(), self.store._connection() as db:
                    # The creating orchestrator, unless supervision was explicitly transferred.
                    if not authorizes(db, sender_session_id, thread_id):
                        raise CoordinationError("Only this app agent's current supervisor can recover it.")
            elif operation == "move":
                from .thread_move import destination_directory
                if set(payload) != {"cwd"}:
                    raise CoordinationError("Moving a thread accepts its destination cwd only.")
                payload["cwd"] = destination_directory(payload["cwd"])
                if record["client"] not in {"codex", "claude"}:
                    raise CoordinationError("This provider keeps its original workspace. Start a new conversation in the destination project.")
            elif not payload or set(payload) - {"model", "effort", "yolo"}:
                raise CoordinationError("Choose model, effort, or permissions to change.")
        else:
            cwd = str(Path(payload.get("cwd") or default_cwd).expanduser().resolve())
            if not Path(cwd).is_dir():
                raise CoordinationError("Choose an existing workspace directory.")
            payload["cwd"] = cwd
            if payload.get("client", "codex") not in {"codex", "claude", "antigravity", "kimi", "muse"}:
                raise CoordinationError("Choose Codex, Claude Code, Google Antigravity, or Kimi Code as the session provider.")
        if operation in {"create", "create-user-thread"}:
            if operation == "create-user-thread":
                if any(payload.get(key) for key in ("mode", "interactive", "reply_required", "subscribe", "subscribe_terminal")):
                    raise CoordinationError("--user-prompt excludes --mode, --interactive, --reply-required and subscription options.")
                from .image_inputs import compact_command
                if compact_command(payload.get("prompt")):
                    raise CoordinationError("Use /compact in an existing idle conversation.")
            if not isinstance(payload.get("interactive", False), bool):
                raise CoordinationError("Interactive creation must be a boolean.")
            if payload.get("interactive"):
                from .session_control import SessionControl
                SessionControl(self.store)
            else:
                payload.pop("interactive", None)
            if payload.get("mode") not in (None, "orchestration"):
                raise CoordinationError("Creation mode must be orchestration or omitted.")
            if payload.get("mode") is None:
                payload.pop("mode", None)
            prompt = payload.get("prompt")
            if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 100000:
                raise CoordinationError("The initial request must contain 1–100000 characters.")
            if not isinstance(payload.get("reply_required", False), bool):
                raise CoordinationError("Initial request reply_required must be a boolean.")
            # Keep the legacy payload shape so opt-out and pre-upgrade retries match.
            if not payload.get("reply_required", False):
                payload.pop("reply_required", None)
            if not isinstance(payload.get("subscribe", True), bool):
                raise CoordinationError("Initial request subscribe must be a boolean.")
            terminal = payload.get("subscribe_terminal", False)
            if not isinstance(terminal, bool) or terminal and "subscribe" in payload:
                raise CoordinationError("Choose either a turn subscription or a terminal assignment subscription.")
            if not terminal:
                payload.pop("subscribe_terminal", None)
            # Omitted and explicitly enabled subscriptions share a retry key.
            if payload.get("subscribe", True) or operation == "create-user-thread":
                payload.pop("subscribe", None)
            if not isinstance(payload.get("quiet", False), bool):
                raise CoordinationError("Initial request quiet must be a boolean.")
            # Omitted and explicitly disabled quiet share a retry key. The
            # provider creation marks the thread quiet before the request exists.
            if not payload.get("quiet", False):
                payload.pop("quiet", None)
            if "instruction_binding" in payload:
                payload["instruction_binding"] = self._validate_binding(payload)
        identifier = request_id or str(uuid.uuid4())
        if not isinstance(identifier, str) or not identifier.strip() or len(identifier) > 160:
            raise CoordinationError("Request ID must contain 1–160 characters.")
        conflict = False
        with self.store.database_operation("app_control.request"), self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT * FROM app_control_requests WHERE request_id = ?", (identifier,)).fetchone()
            if previous:
                old_payload = json.loads(previous["payload_json"])
                old_payload.pop("expected_settings", None)
                if operation == "create" and old_payload.get("reply_required") is False:
                    old_payload.pop("reply_required")
                if operation == "create" and old_payload.get("subscribe") is True:
                    old_payload.pop("subscribe")
                if operation == "create" and old_payload.get("quiet") is False:
                    old_payload.pop("quiet")
                # thread_id on create is filled in as soon as the provider replies.
                if (previous["operation"] != operation or previous["sender_session_id"] != sender_session_id
                        or old_payload != payload or (operation != "move" and previous["cwd"] != cwd)
                        or (operation in {"settings", "move", "resume", "interrupt", "session"} and previous["thread_id"] != thread_id)):
                    conflict = True
            else:
                if operation in {"settings", "move"}:
                    payload["expected_settings"] = {key: record[key] for key in SETTINGS}
                now = self.store.clock()
                # Pre-recovery app workers treat unknown queued operations as
                # creation. Keep recovery invisible to their queued-only scan.
                queued = "queued_" + operation if operation in {"create-user-thread", "resume", "interrupt", "sidecar", "session", "schedule"} else "queued"
                if operation in {"create", "create-user-thread"} and "instruction_binding" in payload:
                    # Workers without instruction support would create an unbound thread.
                    queued = "queued_bound_" + operation
                if operation == "resume" and "expected_message_id" in payload:
                    queued = "queued_wake_resume"  # Earlier workers only understand failed-turn recovery.
                db.execute("""INSERT INTO app_control_requests
                    (request_id, operation, sender_session_id, cwd, thread_id, payload_json,
                     status, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (identifier, operation, sender_session_id, cwd, thread_id, json.dumps(payload, sort_keys=True), queued, now, now))
        if conflict:
            raise CoordinationError("Request ID already belongs to a different app request.")
        return self.status(identifier)

    def _validate_binding(self, payload):
        """Check a queued binding summary against the provider before queuing."""
        from . import instruction_bindings
        binding = payload["instruction_binding"]
        allowed = {"system_instructions_digest", "system_instructions_characters", "system_instructions_bytes", "primary_agent"}
        if not isinstance(binding, dict) or not binding or set(binding) - allowed:
            raise CoordinationError("Invalid thread instruction fields.")
        text = (instruction_bindings.staged_text(self.store, binding["system_instructions_digest"])
                if "system_instructions_digest" in binding else None)
        instruction_bindings.prepare(payload.get("client", "codex"), payload["cwd"], system_instructions=text,
                                     primary_agent=binding.get("primary_agent"), store=self.store)
        return binding

    def _reconcile(self):
        cutoff = self.store.clock() - LEASE_SECONDS
        # Never replay provider creation or a possibly applied settings change.
        condition = """
            WHERE status = 'running' AND updated_at < ? AND NOT EXISTS
            (SELECT 1 FROM app_control_runtimes r WHERE r.id = app_control_requests.owner AND r.heartbeat >= ?)"""
        with self.store.reading(), self.store._connection() as db:
            stale = db.execute("SELECT request_id FROM app_control_requests " + condition,
                               (cutoff, cutoff)).fetchall()
        for row in stale:
            # Discovery does not reserve the writer. Recheck each candidate
            # atomically: a heartbeat or completed request may have won since.
            with self.store.database_operation("app_control.reconcile", priority="background"), self.store._connection() as db:
                changed = db.execute("""UPDATE app_control_requests SET status = 'uncertain',
                    error = 'The app runtime stopped before confirming the result. Inspect the conversation before retrying.',
                    updated_at = ? """ + condition + " AND request_id = ?",
                    (self.store.clock(), cutoff, cutoff, row["request_id"])).rowcount
                if changed:
                    notify_creation_failure(self.store, db, db.execute(
                        "SELECT * FROM app_control_requests WHERE request_id = ?", (row["request_id"],)).fetchone())

    def status(self, request_id, *, wait=0):
        if not isinstance(wait, (int, float)) or not 0 <= wait <= 30:
            raise CoordinationError("Wait must be between 0 and 30 seconds.")
        deadline = time.monotonic() + wait
        while True:
            self._reconcile()
            with self.store.reading(), self.store._connection() as db:
                row = db.execute("SELECT * FROM app_control_requests WHERE request_id = ?", (request_id,)).fetchone()
            if not row:
                raise CoordinationError("App request not found.")
            result = {key: row[key] for key in ("request_id", "operation", "status", "thread_id", "error")}
            if result["status"] in QUEUED_STATES:
                result["status"] = "queued"
            result["result"] = json.loads(row["result_json"]) if row["result_json"] else None
            if result["status"] == "queued":
                result["message"] = "Queued for Ribbon Field. The app must be running in this workspace; settings and project moves wait for idle."
                if row["operation"] == "resume":
                    result["message"] = "Recovery queued for an updated Ribbon Field runtime in this workspace. No failed prompt has been replayed."
            if row["status"] in TERMINAL or time.monotonic() >= deadline:
                return result
            time.sleep(min(.1, max(0, deadline - time.monotonic())))

    def cancel(self, request_id):
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status FROM app_control_requests WHERE request_id = ?", (request_id,)).fetchone()
            if not row:
                raise CoordinationError("App request not found.")
            if row[0] == "running":
                raise CoordinationError("The app request is already executing. Inspect request-status before acting again.")
            db.execute("UPDATE app_control_requests SET status = 'cancelled', updated_at = ? WHERE request_id = ? AND status IN ('queued', 'queued_create-user-thread', 'queued_resume', 'queued_interrupt', 'queued_wake_resume', 'queued_sidecar', 'queued_session', 'queued_schedule', 'queued_bound_create', 'queued_bound_create-user-thread')",
                       (self.store.clock(), request_id))
        return self.status(request_id)

    def pending(self):
        self._reconcile()
        with self.store.reading(), self.store._connection() as db:
            return [dict(row) for row in db.execute("""SELECT * FROM app_control_requests
                WHERE status = 'queued' OR (operation = 'resume' AND status IN ('queued_resume', 'queued_wake_resume'))
                OR (operation = 'interrupt' AND status = 'queued_interrupt')
                OR (operation = 'session' AND status = 'queued_session') OR (operation = 'sidecar' AND status = 'queued_sidecar')
                OR (operation = 'create-user-thread' AND status = 'queued_create-user-thread')
                OR (operation = 'schedule' AND status = 'queued_schedule')
                OR (operation = 'create' AND status = 'queued_bound_create')
                OR (operation = 'create-user-thread' AND status = 'queued_bound_create-user-thread')
                ORDER BY created_at, rowid""")]

    def claim(self, request_id, owner):
        with self.store._connection() as db:
            return bool(db.execute("""UPDATE app_control_requests SET status = 'running', owner = ?, updated_at = ?
                WHERE request_id = ? AND (status = 'queued' OR (operation = 'resume' AND status IN ('queued_resume', 'queued_wake_resume'))
                OR (operation = 'interrupt' AND status = 'queued_interrupt')
                OR (operation = 'session' AND status = 'queued_session') OR (operation = 'sidecar' AND status = 'queued_sidecar')
                OR (operation = 'create-user-thread' AND status = 'queued_create-user-thread')
                OR (operation = 'schedule' AND status = 'queued_schedule')
                OR (operation = 'create' AND status = 'queued_bound_create')
                OR (operation = 'create-user-thread' AND status = 'queued_bound_create-user-thread'))""",
                                   (owner, self.store.clock(), request_id)).rowcount)

    def identified(self, request_id, thread_id):
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT thread_id FROM app_control_requests WHERE request_id = ?", (request_id,)).fetchone()
            db.execute("UPDATE app_control_requests SET thread_id = ?, updated_at = ? WHERE request_id = ? AND status = 'running'",
                       (thread_id, self.store.clock(), request_id))
            # Normally identified before registration; ensure_thread inherits then.
            # Also cover an already registered child without resetting later edits.
            if previous and previous["thread_id"] is None:
                from .organization import app_agent_creators
                creator = app_agent_creators(db).get(thread_id)
                if creator and creator["mode"] == "orchestration":
                    self.store.threads.organization.inherit_group(db, thread_id, creator["thread_id"])

    def complete(self, request_id, *, result=None, error=None, uncertain=False):
        status = "uncertain" if uncertain else "failed" if error is not None else "completed"
        now = self.store.clock()
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute("UPDATE app_control_requests SET status = ?, result_json = ?, error = ?, updated_at = ? WHERE request_id = ? AND status = 'running'",
                       (status, json.dumps(result) if result is not None else None, error, now, request_id))
            row = (
                db.execute("SELECT * FROM app_control_requests WHERE request_id = ?", (request_id,)).fetchone()
                if changed.rowcount
                else None
            )
            if row and status in {"failed", "uncertain"}:
                notify_creation_failure(self.store, db, row)
            if row and row["operation"] in {"models", "provider-limits"}:
                db.execute(EXPIRED_CATALOG_REQUESTS_SQL, (now - 3600.0, request_id))
            if row and status == 'completed':
                if row['operation'] == 'create' and json.loads(row['payload_json']).get('interactive'):
                    # Commit binding and creation together. The inbox wake cannot
                    # produce its first public message before the journal exists.
                    db.execute('INSERT OR IGNORE INTO interactive_bindings(thread_id,sender_id,touched_at) VALUES (?,?,?)',
                               (row['thread_id'],row['sender_session_id'],now))
                    bound = getattr(self.store, '_interactive_bound_threads', None)
                    if bound is not None and row['thread_id']:
                        bound.add(row['thread_id'])
            # The message can refresh the timeline before creation is confirmed.
            if changed.rowcount and status == "completed" and isinstance(result, dict) and type(result.get("message_id")) is int:
                db.execute("""INSERT INTO message_changes(sender_session_id, recipient_session_id)
                    SELECT m.sender_session_id, m.recipient_session_id FROM messages m
                    JOIN app_control_requests r ON r.sender_session_id = m.sender_session_id
                        AND r.thread_id = m.recipient_session_id
                    WHERE r.request_id = ? AND r.operation = 'create' AND m.id = ?""",
                    (request_id, result["message_id"]))


class AppControlWorker:
    def __init__(self, sessions, provider_limits=None):
        self.sessions = sessions
        if provider_limits is None:
            from .provider_limits import ProviderLimits
            provider_limits = ProviderLimits(sessions)
        self.provider_limits = provider_limits
        self.control = AppControl(sessions.store)
        from .session_control import SessionControl
        self.interactive = SessionControl(sessions.store)
        from .event_subscriptions import EventSubscriptions
        self.subscriptions = EventSubscriptions(sessions.store)
        self.owner = str(uuid.uuid4())
        self.stopped = threading.Event()
        self.worker = None
        self.heartbeat = None

    def _heartbeat(self):
        with self.control.store._connection() as db:
            db.execute("INSERT OR REPLACE INTO app_control_runtimes VALUES (?, ?)", (self.owner, self.control.store.clock()))

    def process_once(self):
        if self.heartbeat is None or not self.heartbeat.is_alive():
            self._heartbeat()
        for request in self.control.pending():
            if self.stopped.is_set() or self.sessions.closed:
                return
            if not matches_workspace(request["cwd"], self.sessions.cwd):
                continue
            thread_id = request["thread_id"]
            if request["operation"] in {"settings", "move", "resume", "interrupt", "session"}:
                with self.sessions._thread_lock(thread_id):
                    self.control.settings(thread_id)
                    closed = self.control.store.threads.get(thread_id)["attention"] == "archived"
                    with self.sessions.lock:
                        loaded = thread_id in self.sessions.loaded
                        busy = thread_id in self.sessions.active
                    session = self.control.store.get_session(thread_id)
                    # Do not resume a thread owned by another running app-server.
                    if not closed and not loaded and session["ended_at"] is None:
                        continue
                    if request["operation"] not in {"session", "interrupt"} and not closed and (busy or session["turn_active"] or
                            (request["operation"] != "resume" and self.sessions.queue.list(thread_id))):
                        continue
                    self._execute(request)
            else:
                self._execute(request)

        self.interactive.refresh(self.sessions)

    def _submit_user_prompt(self, request, thread_id, prompt):
        from .codex_app_server import BrowserBusyError

        body = {"message": prompt, "requestId": request["request_id"]}
        with self.sessions._thread_lock(thread_id):
            with self.control.store.reading(), self.control.store._connection() as db:
                prior = db.execute("SELECT turn_id FROM work_threads WHERE thread_id=?", (thread_id,)).fetchone()
                if prior["turn_id"] or not self.sessions.inbox_wake._eligible(db, thread_id, cleanup=False):
                    raise BrowserBusyError("The new conversation is no longer available for its initial prompt.")
            receipt = self.sessions.submissions.run(thread_id, body, lambda: self.sessions.send(
                thread_id, body, start_only=True, literal=True, agent_user_prompt=True))
        turn_id = (receipt.get("turn") or {}).get("id")
        if not turn_id:
            raise CoordinationError("The provider did not confirm the initial turn ID.")
        return {**self.control.settings(thread_id), "turn_id": turn_id}

    def _execute(self, request):
        # Agents submit these requests; thread state changes belong to the sender.
        from .threads import change_origin
        with change_origin("agent", "app_control", request.get("sender_session_id")):
            self._execute_request(request)

    def _execute_request(self, request):
        if not self.control.claim(request["request_id"], self.owner):
            return
        payload = json.loads(request["payload_json"])
        provider_started = False
        try:
            if request["operation"] == "interrupt":
                from .session_control import execute_interrupt
                result = execute_interrupt(self, request, payload)
            elif request["operation"] == "session":
                from .session_control import execute
                result = execute(self, request, payload)
            elif request["operation"] == "models":
                result = {"client": payload.get("client", "codex"), "models": self.sessions.models(payload.get("client", "codex"))}
            elif request["operation"] == "provider-limits":
                client = payload.get("client", "codex")
                snapshot = self.provider_limits.refresh(client)
                row = next(row for row in snapshot["providers"] if row["provider"] == client)
                # Request receipts are durable; do not persist account identity.
                row.pop("account", None)
                result = {"provider": row, "refresh_seconds": snapshot["refresh_seconds"]}
            elif request["operation"] == "schedule":
                from .schedule_control import execute
                result = execute(self, request, payload)
            elif request["operation"] == "sidecar":
                payload = self.sessions.sidecars.watches.validate(request["sender_session_id"], payload)
                if not payload.get("existing_id"):
                    self.sessions._creation_settings({key: payload[key] for key in ("cwd", "client", "model", "effort", "yolo") if key in payload})
                    provider_started = True
                result = self.sessions.sidecars.watches.attach(self.sessions, request,
                    on_created=lambda tid: self.control.identified(request["request_id"], tid))
            elif request["operation"] == "resume":
                if "expected_message_id" in payload:
                    result = self.sessions.inbox_wake.recover_wake(request["thread_id"], payload["expected_message_id"],
                                                                   request["sender_session_id"])
                else:
                    result = self.sessions.inbox_wake.recover(request["thread_id"], payload["expected_turn_id"],
                        request["sender_session_id"], reason=payload.get("reason"),
                        execution_confirmed=payload.get("execution_confirmed", False))
            elif request["operation"] == "move":
                from .thread_move import move_work_thread
                thread_id = request["thread_id"]
                move_work_thread(self.sessions, thread_id, payload["cwd"], expected_settings=payload["expected_settings"])
                result = {**self.control.settings(thread_id), "project_cwd": payload["cwd"]}
            elif request["operation"] == "settings":
                thread_id = request["thread_id"]
                expected = payload.pop("expected_settings")
                current = self.control.settings(thread_id)
                if any(current[key] != expected[key] for key in SETTINGS):
                    raise CoordinationError("Conversation settings changed after this request was queued. Inspect settings before retrying.")
                with self.control.store._connection() as db:
                    if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'thread_close_requests'").fetchone() and db.execute(
                            "SELECT 1 FROM thread_close_requests WHERE thread_id = ? AND status IN ('queued', 'closing')", (thread_id,)).fetchone():
                        raise CoordinationError("The conversation has a pending close request.")
                self.sessions.read(thread_id)  # Refresh native activity before permissions change.
                self.sessions.update(thread_id, payload)
                result = self.control.settings(thread_id)
            elif request["operation"] not in {"create", "create-user-thread"}:
                raise CoordinationError("Unknown app control operation.")
            else:
                reply_required = payload.pop("reply_required", False)
                subscribe = payload.pop("subscribe", True)
                terminal = payload.pop("subscribe_terminal", False)
                mode = payload.pop("mode", None)
                payload.pop("interactive", None)
                binding = payload.pop("instruction_binding", None)
                if binding is not None:
                    from . import instruction_bindings
                    if "system_instructions_digest" in binding:
                        payload["system_instructions"] = instruction_bindings.staged_text(
                            self.control.store, binding["system_instructions_digest"])
                    if binding.get("primary_agent") is not None:
                        payload["primary_agent"] = binding["primary_agent"]
                # Fail invalid settings before entering the uncertain provider boundary.
                self.sessions._creation_settings(payload)
                provider_started = True
                created = self.sessions.create(payload, on_created=lambda tid: self.control.identified(request["request_id"], tid))
                thread_id = created["session"]["thread_id"]
                if mode == "orchestration":
                    with self.control.store._connection() as db:
                        self.control.store.threads.workspace_projects.inherit(db, thread_id, request["sender_session_id"])
                if request["operation"] == "create-user-thread":
                    from .codex_app_server import BrowserBusyError, BrowserNotSubmittedError
                    try:
                        result = self._submit_user_prompt(request, thread_id, payload["prompt"])
                    except (BrowserBusyError, BrowserNotSubmittedError):
                        provider_started = False  # The thread exists, but this input did not start.
                        raise
                    self.control.complete(request["request_id"], result=result)
                    return
                self.control.store.threads.capture_request(thread_id, payload["prompt"])
                reporting = (
                    "Return the requested result to the creating agent using agent-coord reply --message-id "
                    "with this message's ID from the delivered header. Include useful artifacts, validation, "
                    "and unresolved limitations. A final answer in this conversation alone does not deliver that reply. "
                    if reply_required else
                    "Answer the user directly in this conversation and accept their follow-ups here. "
                    "This initial request does not require a reply to its sender. "
                )
                if subscribe:
                    reporting += (
                        "Save a finished checkpoint when the assignment is complete. The runtime will notify the "
                        "creating agent when the assignment finishes or needs attention. " if terminal else
                        "The runtime will notify the creating agent when this request's turn ends. "
                    )
                    if not reply_required:
                        reporting += "No separate completion message is needed. "
                body = (reporting +
                          "You are an independent app agent; specialist describes your role. "
                          "Follow repository work rules, release scopes after assignments, and keep this conversation "
                          "available for direct user follow-ups and later assignments. "
                          "Use Agent Coord messaging when coordination is needed.\n\n"
                          "User request:\n" + payload["prompt"])
                # The message cannot wake a fast worker until its subscription
                # is durable. Roll back both if registration fails.
                with self.control.store._connection() as db:
                    db.execute("BEGIN IMMEDIATE")
                    message, _ = self.control.store._insert_message(
                        db, sender_session_id=request["sender_session_id"], recipient_session_id=thread_id,
                        classification="action_required", reply_required=reply_required,
                        thread_id=f"app-agent-request:{request['request_id']}", body=body,
                        now=self.control.store.clock())
                    subscription_id = None
                    if terminal:
                        subscription_id = self.subscriptions.create_for_message(db, message, terminal=True)
                    elif subscribe:
                        subscription_id = self.subscriptions.create_for_message(db, message)
                result = {**self.control.settings(thread_id), "message_id": message["id"],
                          "reply_required": bool(message["reply_required"]), "mode": mode,
                          "subscribe": subscribe, "subscription_id": subscription_id}
                if terminal:
                    result["subscribe_terminal"] = True
            self.control.complete(request["request_id"], result=result)
        except Exception as exc:
            self.control.complete(request["request_id"], error=str(exc), uncertain=provider_started)

    def start(self):
        self.worker = threading.Thread(target=self._run, name="app-control", daemon=True)
        self.heartbeat = threading.Thread(target=self._pulse, name="app-control-heartbeat", daemon=True)
        self.heartbeat.start()
        self.worker.start()

    def _pulse(self):
        while not self.stopped.is_set():
            try:
                self._heartbeat()
            except Exception:
                logging.getLogger(__name__).exception("App control heartbeat failed")
            self.stopped.wait(10)

    def _run(self):
        while not self.stopped.is_set() and not self.sessions.closed:
            try:
                self.process_once()
            except Exception:
                logging.getLogger(__name__).exception("App control request failed")
            self.stopped.wait(.25)

    def close(self):
        self.stopped.set()
        for worker in (self.worker, self.heartbeat):
            if worker is not None:
                worker.join(timeout=5)
        with self.control.store._connection() as db:
            db.execute("DELETE FROM app_control_runtimes WHERE id = ?", (self.owner,))
