"""Durable lifecycle requests shared by the CLI and the owning UI runtime."""
from __future__ import annotations

import logging
import threading
import uuid

from .store import CoordinationError
from .attention import AttentionStore, load_config
from .session_close import is_external_codex_session
from .workspaces import matches_workspace

RUNTIME_LEASE_SECONDS = 60
SUCCESS_CHECK_SECONDS = 60


def cancel_pending(db, thread_id: str, now: float) -> None:
    """Called inside the transaction accepting new user input or a new turn."""
    has_table = getattr(db, "_has_thread_close_requests", False)
    if not has_table:
        has_table = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name = 'thread_close_requests'").fetchone())
        if has_table:
            try:
                db._has_thread_close_requests = True
            except AttributeError:
                pass
    if has_table:
        db.execute("""UPDATE thread_close_requests SET status = 'cancelled', updated_at = ?,
                      error = 'New input superseded the pending close request.'
                      WHERE thread_id = ? AND status = 'queued'""", (now, thread_id))


def finish_close(store, thread_id: str) -> None:
    """Shared final state transition, after the runtime has stopped execution."""
    store.disable_wake(thread_id)
    store.end_work(thread_id)
    store.end_session(thread_id)
    store.threads.update(thread_id, attention="archived")


class ThreadControl:
    def __init__(self, store):
        self.store = store
        # Status is read on every conversation refresh. Checking a current
        # schema must not contend for SQLite's writer lock, and once the
        # schema is current for this store it stays current: lifecycle
        # tables are only ever added. The queued set is reloaded each time so
        # requests queued by another process are honoured.
        with store._connection() as db:
            current = getattr(store, "_thread_control_schema_current", False)
            if not current:
                columns = {row["name"] for row in db.execute("PRAGMA table_info(thread_close_requests)")}
                runtime_table = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'thread_control_runtimes'").fetchone()
                request_index = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'index' AND name = 'one_pending_thread_close'").fetchone()
                current = "success_only" in columns and runtime_table is not None and request_index is not None
            if current:
                store._thread_control_schema_current = True
                queued = {row[0] for row in db.execute("SELECT thread_id FROM thread_close_requests WHERE status = 'queued'")}
                existing = getattr(store, "_pending_close_threads", None)
                if existing is None:
                    store._pending_close_threads = queued
                else:
                    existing.update(queued)
                return
            if db.execute("PRAGMA query_only").fetchone()[0]:
                return
        self._initialize_schema()

    def _initialize_schema(self):
        """Upgrade missing lifecycle tables before servicing status reads."""
        store = self.store
        with store._connection() as db:
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS thread_close_requests (
                    request_id TEXT PRIMARY KEY,
                    thread_id TEXT NOT NULL REFERENCES work_threads(thread_id),
                    turn_key TEXT, after_turn INTEGER NOT NULL,
                    status TEXT NOT NULL, error TEXT, owner TEXT,
                    created_at REAL NOT NULL, updated_at REAL NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_pending_thread_close
                    ON thread_close_requests(thread_id) WHERE status IN ('queued', 'closing');
                CREATE TABLE IF NOT EXISTS thread_control_runtimes (
                    id TEXT PRIMARY KEY, heartbeat REAL NOT NULL
                );
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(thread_close_requests)")}
            if "success_only" not in columns:
                db.execute("ALTER TABLE thread_close_requests ADD COLUMN success_only INTEGER NOT NULL DEFAULT 0")
            queued = {row[0] for row in db.execute("SELECT thread_id FROM thread_close_requests WHERE status = 'queued'")}
        existing = getattr(store, "_pending_close_threads", None)
        if existing is None:
            store._pending_close_threads = queued
        else:
            existing.update(queued)

    def _is_closed(self, thread_id, thread):
        if thread["attention"] != "archived":
            return False
        return thread["ended_at"] is not None or (
            not self.store.threads.is_browser_session(thread_id)
            and is_external_codex_session(self.store.get_session(thread_id)))

    def _reconcile(self, db):
        now = self.store.clock()
        # A new turn also cancels requests from clients predating cancel_pending.
        db.execute("""UPDATE thread_close_requests SET status = 'cancelled', updated_at = ?,
                      error = 'A new turn superseded the pending close request.'
                      WHERE status = 'queued' AND turn_key IS NOT
                      (SELECT turn_key FROM work_threads WHERE thread_id = thread_close_requests.thread_id)""", (now,))
        abandoned = db.execute("""SELECT r.* FROM thread_close_requests r
            LEFT JOIN thread_control_runtimes runtime ON runtime.id = r.owner
            WHERE r.status = 'closing' AND r.updated_at < ?
            AND (runtime.heartbeat IS NULL OR runtime.heartbeat < ?)""",
            (now - RUNTIME_LEASE_SECONDS, now - RUNTIME_LEASE_SECONDS)).fetchall()
        for request in abandoned:
            thread = db.execute("""SELECT t.attention, s.ended_at FROM work_threads t
                JOIN sessions s ON s.session_id = t.thread_id WHERE t.thread_id = ?""", (request["thread_id"],)).fetchone()
            closed = self._is_closed(request["thread_id"], thread)
            db.execute("UPDATE thread_close_requests SET status = ?, error = ?, updated_at = ? WHERE request_id = ?",
                       ("closed" if closed else "failed", None if closed else
                        "The closing runtime stopped. Inspect the thread and retry close.", now, request["request_id"]))

    def _describe(self, db, row):
        result = dict(row)
        result["after_turn"] = bool(result["after_turn"])
        result["success_only"] = bool(result.get("success_only", False))
        result.pop("owner", None)
        result["waiting_for"] = None
        if result["status"] == "queued":
            session = db.execute("SELECT turn_active FROM sessions WHERE session_id = ?", (result["thread_id"],)).fetchone()
            if result["after_turn"] and session["turn_active"]:
                result["waiting_for"] = "turn"
            elif result["success_only"]:
                result["waiting_for"] = "result"
            else:
                result["waiting_for"] = "runtime"
            result["message"] = "Queued for the Ribbon Field runtime. If it is not running, start or restart the updated app."
        return result

    def request_close(self, thread_id: str, *, after_turn=False, success_only=False) -> dict:
        if success_only and not after_turn:
            raise CoordinationError("Close when done must wait for a turn.")
        barrier = getattr(self.store, "conversation_barrier", None)
        if after_turn and barrier is not None and not barrier(thread_id):
            raise CoordinationError("Conversation state is still being saved. Try again shortly.")
        self.store.threads.ensure(thread_id)
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._reconcile(db)
            thread = db.execute("""SELECT t.turn_key, t.attention, s.turn_active, s.ended_at
                FROM work_threads t JOIN sessions s ON s.session_id = t.thread_id
                WHERE t.thread_id = ?""", (thread_id,)).fetchone()
            if self._is_closed(thread_id, thread):
                return {"thread_id": thread_id, "status": "closed", "request_id": None}
            if success_only and (not thread["turn_active"] or thread["ended_at"] is not None):
                raise CoordinationError("Start a task before enabling Close when done.")
            if after_turn and thread["turn_active"] and not thread["turn_key"]:
                raise CoordinationError("The active turn has no recorded identity; cannot safely queue an after-turn close.")
            existing = db.execute("SELECT * FROM thread_close_requests WHERE thread_id = ? AND status IN ('queued', 'closing')", (thread_id,)).fetchone()
            if existing:
                if (bool(existing["after_turn"]), bool(existing["success_only"])) != (bool(after_turn), bool(success_only)):
                    raise CoordinationError("A different close is already pending. Use thread cancel-close before changing its mode.")
                request_id = existing["request_id"]
            else:
                request_id = str(uuid.uuid4())
                now = self.store.clock()
                db.execute("""INSERT INTO thread_close_requests
                    (request_id, thread_id, turn_key, after_turn, success_only, status, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, 'queued', ?, ?)""",
                    (request_id, thread_id, thread["turn_key"], int(after_turn), int(success_only), now, now))
                pending_set = getattr(self.store, "_pending_close_threads", None)
                if pending_set is not None:
                    pending_set.add(thread_id)
        # An already-ended terminal needs no running provider to release its
        # declaration and close its thread. Browser archival belongs to its runtime.
        if thread["ended_at"] is not None and not self.store.threads.is_browser_session(thread_id):
            if self.claim(request_id, "offline"):
                try:
                    finish_close(self.store, thread_id)
                except Exception as exc:
                    self.complete(request_id, error=str(exc))
                else:
                    self.complete(request_id)
        return self.status(thread_id)

    def status(self, thread_id: str, *, db=None) -> dict:
        if db is None:
            with self.store.reading(), self.store._connection() as db:
                # Project recovery on a read snapshot. The worker and explicit
                # lifecycle commands persist it through _reconcile; opening a
                # conversation never needs to acquire the writer lock.
                db.execute("BEGIN")
                return self._status(db, thread_id)
        return self._status(db, thread_id)

    def _status(self, db, thread_id: str) -> dict:
        thread = db.execute("""SELECT t.attention, t.turn_key, s.ended_at FROM work_threads t
            JOIN sessions s ON s.session_id = t.thread_id WHERE t.thread_id = ?""", (thread_id,)).fetchone()
        if thread is None:
            raise CoordinationError("Work thread not found.")
        has_requests = (getattr(self.store, "_thread_control_schema_current", False)
                        or db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'thread_close_requests'").fetchone())
        row = db.execute("SELECT * FROM thread_close_requests WHERE thread_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 1", (thread_id,)).fetchone() if has_requests else None
        if row:
            projected = dict(row)
            if row["status"] == "queued" and row["turn_key"] != thread["turn_key"]:
                projected.update(status="cancelled", error="A new turn superseded the pending close request.")
            elif row["status"] == "closing" and row["updated_at"] < self.store.clock() - RUNTIME_LEASE_SECONDS:
                has_runtimes = db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'thread_control_runtimes'").fetchone()
                runtime = db.execute("SELECT heartbeat FROM thread_control_runtimes WHERE id = ?", (row["owner"],)).fetchone() if has_runtimes else None
                if runtime is None or runtime["heartbeat"] < self.store.clock() - RUNTIME_LEASE_SECONDS:
                    closed = self._is_closed(thread_id, thread)
                    projected.update(status="closed" if closed else "failed", error=None if closed else
                                     "The closing runtime stopped. Inspect the thread and retry close.")
            return self._describe(db, projected)
        closed = self._is_closed(thread_id, thread)
        return {"thread_id": thread_id, "status": "closed" if closed else "none", "request_id": None}

    def cancel(self, thread_id: str) -> dict:
        self.store.threads.ensure(thread_id)
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._reconcile(db)
            if db.execute("SELECT 1 FROM thread_close_requests WHERE thread_id = ? AND status = 'closing'", (thread_id,)).fetchone():
                raise CoordinationError("Close is already executing. Wait for its result before reopening the thread.")
            db.execute("""UPDATE thread_close_requests SET status = 'cancelled', error = 'Cancelled explicitly.',
                          updated_at = ? WHERE thread_id = ? AND status = 'queued'""", (self.store.clock(), thread_id))
        return self.status(thread_id)

    def queued(self) -> list[dict]:
        with self.store.reading(), self.store._connection() as db:
            if not db.execute("""SELECT 1 FROM thread_close_requests
                WHERE status IN ('queued', 'closing') LIMIT 1""").fetchone():
                return []
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._reconcile(db)
            return [dict(row) for row in db.execute("SELECT * FROM thread_close_requests WHERE status = 'queued' ORDER BY created_at, rowid")]

    def _success_state(self, db, row):
        """Require a successful delivery, rather than merely a stopped provider.

        Return None while a configured classifier is still checking the reply;
        an explanation keeps uncertain or incomplete work open.
        """
        completion = db.execute("SELECT * FROM turn_completions WHERE thread_id = ? AND turn_key = ?",
                                (row["thread_id"], row["turn_key"])).fetchone()
        if not completion or completion["status"] != "completed":
            return "The turn did not complete successfully."
        turn = db.execute("SELECT turn_started_at FROM work_threads WHERE thread_id = ?", (row["thread_id"],)).fetchone()
        checkpoint = db.execute("SELECT * FROM thread_checkpoints WHERE thread_id = ? ORDER BY id DESC LIMIT 1",
                                (row["thread_id"],)).fetchone()
        stale = bool(checkpoint and turn["turn_started_at"] and checkpoint["refreshed_at"] < turn["turn_started_at"])
        current = checkpoint if not stale else None
        if current and current["next_actor"] != "nobody":
            return "The task has a required next step."
        classification = AttentionStore.read(db, {"turn_completion": completion,
            "checkpoint": checkpoint, "checkpoint_stale": stale})
        if classification:
            if classification["status"] == "pending":
                return (None if self.store.clock() - completion["completed_at"] < SUCCESS_CHECK_SECONDS
                        else "Successful task completion could not be confirmed.")
            if classification["status"] == "classified" and classification["choice"] == "done":
                return ""
            return "The reply needs attention or successful completion could not be confirmed."
        if load_config(self.store.database_path):
            return (None if self.store.clock() - completion["completed_at"] < SUCCESS_CHECK_SECONDS
                    else "Successful task completion could not be confirmed.")
        if current and current["phase"] == "finished":
            return ""
        return "Successful task completion could not be confirmed."

    def claim(self, request_id: str, owner: str, *, pending_input=False) -> bool:
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self._reconcile(db)
            row = db.execute("""SELECT r.*, s.turn_active, s.ended_at FROM thread_close_requests r
                JOIN sessions s ON s.session_id = r.thread_id WHERE request_id = ?""", (request_id,)).fetchone()
            if not row or row["status"] != "queued":
                return False
            if row["success_only"] and (pending_input or row["turn_active"]):
                return False
            if row["after_turn"] and row["ended_at"] is None:
                if row["turn_active"]:
                    return False
                if row["turn_key"] and not db.execute("SELECT 1 FROM turn_completions WHERE thread_id = ? AND turn_key = ?",
                                                      (row["thread_id"], row["turn_key"])).fetchone():
                    return False
            if row["success_only"]:
                reason = self._success_state(db, row)
                if reason is None:
                    return False
                if reason:
                    db.execute("UPDATE thread_close_requests SET status = 'cancelled', error = ?, updated_at = ? WHERE request_id = ?",
                               (reason, self.store.clock(), request_id))
                    return False
            return bool(db.execute("""UPDATE thread_close_requests SET status = 'closing', owner = ?, updated_at = ?
                WHERE request_id = ? AND status = 'queued'""", (owner, self.store.clock(), request_id)).rowcount)

    def complete(self, request_id: str, *, error=None) -> None:
        with self.store._connection() as db:
            db.execute("""UPDATE thread_close_requests SET status = ?, error = ?, updated_at = ?
                          WHERE request_id = ? AND status = 'closing'""",
                       ("failed" if error is not None else "closed", error, self.store.clock(), request_id))


class ThreadControlWorker:
    """Run close requests outside agent sandboxes and the provider reader thread."""
    def __init__(self, sessions):
        self.sessions = sessions
        self.control = ThreadControl(sessions.store)
        self.owner = str(uuid.uuid4())
        self.stopped = threading.Event()
        self.worker = None
        self.last_heartbeat = None

    def start(self):
        self.worker = threading.Thread(target=self._run, name="thread-control", daemon=True)
        self.worker.start()

    def _heartbeat(self):
        now = self.sessions.store.clock()
        if self.last_heartbeat is not None and 0 <= now - self.last_heartbeat < 10:
            return
        with self.sessions.store._connection() as db:
            db.execute("INSERT OR REPLACE INTO thread_control_runtimes VALUES (?, ?)",
                       (self.owner, now))
        self.last_heartbeat = now

    def process_once(self):
        sessions = self.sessions
        self._heartbeat()
        sessions.store.threads.wake_snoozes()
        for request in self.control.queued():
            if self.stopped.is_set() or sessions.closed:
                return
            thread_id = request["thread_id"]
            session = sessions.store.get_session(thread_id)
            if not matches_workspace(session["cwd"], sessions.cwd):
                continue
            with sessions._thread_lock(thread_id):
                with sessions.lock:
                    loaded = thread_id in sessions.loaded
                    running = thread_id in sessions.active
                browser = sessions.store.threads.is_browser_session(thread_id)
                # The independent runtime owns the entire database, including
                # cold conversations never loaded since restart. Other app
                # servers must keep the old per-session ownership guard.
                from .desktop_runtime import _OWNED_DATABASES
                owns_database = str(sessions.store.database_path.resolve()) in _OWNED_DATABASES
                if browser and not loaded and session["ended_at"] is None and not owns_database:
                    continue
                if browser and not loaded and session["turn_active"]:
                    continue  # Never infer that unobserved native execution stopped.
                if request["after_turn"] and running:
                    continue
                pending_input = bool(sessions.pending_requests(thread_id)) if browser else False
                if not self.control.claim(request["request_id"], self.owner, pending_input=pending_input):
                    continue
                try:
                    # The close request does not name its requester.
                    from .threads import change_origin
                    with change_origin("system", "thread_control"):
                        sessions.close_work_thread(thread_id)
                except Exception as exc:
                    self.control.complete(request["request_id"], error=str(exc))
                else:
                    self.control.complete(request["request_id"])
                    if request["success_only"]:
                        sessions._publish("thread/closedWhenDone", {"threadId": thread_id,
                                          "requestId": request["request_id"]})

    def _run(self):
        while not self.stopped.is_set() and not self.sessions.closed:
            try:
                self.process_once()
            except Exception:
                logging.getLogger(__name__).exception("Thread lifecycle worker failed")
            self.stopped.wait(.25)

    def close(self):
        self.stopped.set()
        if self.worker is not None:
            self.worker.join(timeout=5)
        with self.sessions.store._connection() as db:
            db.execute("DELETE FROM thread_control_runtimes WHERE id = ?", (self.owner,))
        self.last_heartbeat = None
