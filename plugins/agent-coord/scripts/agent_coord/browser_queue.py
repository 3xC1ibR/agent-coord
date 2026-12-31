"""Durable follow-ups dispatched after a browser turn, never as steering.

A runtime command submitted during a turn, such as /compact, waits here too
and runs natively when the turn ends.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
import uuid
from logging.handlers import RotatingFileHandler

from .browser_persistence import database_busy, storage_full
from .store import CoordinationError
from .image_inputs import compact_command, message_images
from . import application_context
from .thread_mentions import thread_mentions
from .navigation import window_id
from .thread_control import cancel_pending


RETRY_INTERVAL = 0.5
FAILURE_LOG_INTERVAL = 60


class BrowserMessageQueue:
    def __init__(self, sessions):
        self.sessions = sessions
        self.owner = str(uuid.uuid4())
        self.ready = threading.Event()
        self.lock = threading.Lock()
        self.worker = None
        self.stopped = threading.Event()
        with sessions.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS browser_message_queue (
                id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, message TEXT NOT NULL,
                state TEXT NOT NULL, error TEXT, owner TEXT NOT NULL, created_at REAL NOT NULL
            )""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(browser_message_queue)")}
            if "images_json" not in columns:
                db.execute("ALTER TABLE browser_message_queue ADD COLUMN images_json TEXT NOT NULL DEFAULT '[]'")
            if "application_context" not in columns:
                db.execute("ALTER TABLE browser_message_queue ADD COLUMN application_context TEXT")
            if "mentions_json" not in columns:
                db.execute("ALTER TABLE browser_message_queue ADD COLUMN mentions_json TEXT NOT NULL DEFAULT '[]'")
            if "window_id" not in columns:
                db.execute("ALTER TABLE browser_message_queue ADD COLUMN window_id TEXT")
            if "dispatch_id" not in columns:
                db.execute("ALTER TABLE browser_message_queue ADD COLUMN dispatch_id INTEGER")
            if "dispatch_reviewed" not in columns:
                db.execute("ALTER TABLE browser_message_queue ADD COLUMN dispatch_reviewed INTEGER NOT NULL DEFAULT 0")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS browser_queue_dispatch ON browser_message_queue(dispatch_id)")
            # Per-conversation reads, including the scheduler's waiting check.
            # Serves per-thread reads and the scheduler's bounded busy probes,
            # which find a paused or other-runtime entry without visiting
            # the thread's whole queue.
            db.execute("""CREATE INDEX IF NOT EXISTS browser_queue_thread_owner_state
                ON browser_message_queue(thread_id, owner, state)""")
        # This ledger remains writable when SQLite cannot accept diagnostics.
        self.failure_log = RotatingFileHandler(
            sessions.store.database_path.with_suffix(".browser-queue-failures.log"),
            maxBytes=256 * 1024, backupCount=1, encoding="utf-8", delay=True,
        )
        self.failure_log.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        self.failure_logger = logging.Logger(__name__)
        self.failure_logger.addHandler(self.failure_log)
        self.last_failures = {}

    def list(self, thread_id, *, for_delivery=False):
        self.sessions._record(thread_id)
        with self.sessions.store._connection() as db:
            rows = db.execute("SELECT * FROM browser_message_queue WHERE thread_id = ? ORDER BY created_at, rowid", (thread_id,)).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            observation = item.pop("application_context")
            if for_delivery and observation:
                item["applicationContext"] = json.loads(observation)
            item["images"] = json.loads(item.pop("images_json"))
            item["mentions"] = json.loads(item.pop("mentions_json"))
            if item.pop("owner") != self.owner:
                item.update(state="paused", error="The server restarted. Review this message before resuming the queue.")
            result.append(item)
        return result

    def _open(self, thread_id):
        self.sessions._record(thread_id)
        if self.sessions.store.threads.get(thread_id)["attention"] == "archived":
            raise CoordinationError("Reopen this thread before changing its queued messages.")
        if self.sessions.closed:
            raise CoordinationError("Browser sessions are closed.")

    def enqueue(self, thread_id, body, *, dispatch_id=None):
        message, images = message_images(body)
        compact = compact_command(message)
        if body.get("mentions") and not compact:
            message = body["message"]  # Selected ranges refer to the untrimmed composer text.
        # Native compaction takes no input beyond its own instructions.
        mentions = [] if compact else thread_mentions(message, body, self.sessions)
        source_window = window_id(body.get("windowId"))
        observation = application_context.encoded(body)
        if hasattr(self.sessions, "reviews") and self.sessions.reviews.active(thread_id):
            raise CoordinationError("Send an update or stop the current review before queueing another request.")
        with self.sessions._thread_lock(thread_id):
            if dispatch_id is not None:
                receipt = self.sessions.dispatch.get(dispatch_id)
                if thread_id != receipt["dispatcher_id"]:
                    if not self.sessions.dispatch.recipient_ready(thread_id,
                            allow_dispatcher=receipt["body"].get("sendWork", {}).get("kind") == "dispatcher"):
                        raise CoordinationError("The routed destination is paused or closing.")
                    if self.sessions.store.threads.get(thread_id)["attention"] == "archived":
                        self.sessions.store.threads.update(thread_id, attention="now")
            self._open(thread_id)
            self.sessions.read(thread_id)
            item_id = str(uuid.uuid4())
            with self.sessions.store._connection() as db:
                db.execute("BEGIN IMMEDIATE")
                if dispatch_id is not None:
                    existing = db.execute("SELECT id FROM browser_message_queue WHERE dispatch_id=?", (dispatch_id,)).fetchone()
                    saved = db.execute("SELECT state FROM dispatch_requests WHERE id=?", (dispatch_id,)).fetchone()
                    if existing or saved[0] in {"accepted", "uncertain", "dismissed", "cancelled"}:
                        return {"queued": bool(existing), "id": existing[0] if existing else None}
                cancel_pending(db, thread_id, self.sessions.store.clock())
                db.execute("""INSERT INTO browser_message_queue
                           (id, thread_id, message, state, error, owner, created_at, images_json, window_id, mentions_json, dispatch_id, application_context)
                           VALUES (?, ?, ?, 'queued', NULL, ?, ?, ?, ?, ?, ?, ?)""",
                           (item_id, thread_id, message, self.owner, time.time(), json.dumps(images), source_window, json.dumps(mentions), dispatch_id, observation))
                if dispatch_id is not None:
                    self.sessions.dispatch.transition(db, dispatch_id, "queued", target_id=thread_id, error=None)
            self.sessions._publish("browser/changed", {"threadId": thread_id})
            self.wake()
            return {"queued": True, "id": item_id}

    def change(self, thread_id, body):
        with self.sessions._thread_lock(thread_id):
            self._open(thread_id)
            if body.get("action") == "cancel":
                item_id = self.sessions._text(body.get("id"), "Queued message ID", 200)
                with self.sessions.store._connection() as db:
                    row = db.execute("SELECT dispatch_id FROM browser_message_queue WHERE thread_id=? AND id=?", (thread_id, item_id)).fetchone()
                    if row and row[0] is not None:
                        self.sessions.dispatch.transition(db, row[0], "cancelled")
                    db.execute("DELETE FROM browser_message_queue WHERE thread_id = ? AND id = ?", (thread_id, item_id))
            elif body.get("action") == "resume":
                # Explicit resume supersedes the prior terminal turn's pause.
                # Reconcile and save that turn before clearing its queue gate.
                self.sessions._await_persistence(thread_id)
                self.sessions.read(thread_id)
                self.sessions._await_persistence(thread_id)
                with self.sessions.store._connection() as db:
                    if db.execute("""SELECT 1 FROM browser_message_queue q JOIN dispatch_requests d ON d.id=q.dispatch_id
                        WHERE q.thread_id=? AND d.state IN ('sending','uncertain','dismissed')""", (thread_id,)).fetchone():
                        raise CoordinationError("A routed send has an uncertain outcome. Inspect the conversation and cancel that queue item before sending again.")
                    db.execute("UPDATE browser_message_queue SET state = 'queued', error = NULL, owner = ?, dispatch_reviewed = 1 WHERE thread_id = ?",
                               (self.owner, thread_id))
            else:
                raise CoordinationError("Choose cancel or resume for queued messages.")
            self.sessions._publish("browser/changed", {"threadId": thread_id})
            self.wake()
            return {"queuedMessages": self.list(thread_id)}

    def compaction_next(self, thread_id):
        """Whether this thread's next queued input is a native /compact."""
        with self.sessions.store.reading(), self.sessions.store._connection() as db:
            row = db.execute("""SELECT message, state, owner FROM browser_message_queue WHERE thread_id = ?
                ORDER BY created_at, rowid LIMIT 1""", (thread_id,)).fetchone()
        return bool(row and row["state"] == "queued" and row["owner"] == self.owner and compact_command(row["message"]))

    def pause(self, thread_id, reason):
        with self.sessions.store._connection() as db:
            db.execute("UPDATE browser_message_queue SET state = 'paused', error = ? WHERE thread_id = ? AND state = 'queued'",
                       (reason, thread_id))

    def wake(self):
        # RPC must run off the app-server reader thread, which resolves replies.
        with self.lock:
            if self.stopped.is_set() or self.sessions.closed:
                return
            self.ready.set()
            if self.worker is None or not self.worker.is_alive():
                self.worker = threading.Thread(target=self._run, name="browser-message-queue", daemon=True)
                self.worker.start()

    def _record_failure(self, operation, error):
        # Neither exception text nor the queue payload belongs in the log.
        signature = (type(error).__name__, getattr(error, "sqlite_errorcode", None))
        now = time.monotonic()
        previous, recorded_at = self.last_failures.get(operation, (None, 0))
        if signature == previous and now - recorded_at < FAILURE_LOG_INTERVAL:
            return
        self.last_failures[operation] = (signature, now)
        self.failure_logger.error("Browser message queue %s failed (%s, SQLite code %s)", operation, *signature)

    def _run(self):
        store = self.sessions.store
        while True:
            self.ready.wait()
            self.ready.clear()
            if self.stopped.is_set() or self.sessions.closed:
                return
            retry = False
            try:
                with store.database_operation("browser_queue.scan", priority="background"), \
                        store.reading(), store._connection() as db:
                    threads = db.execute("""SELECT DISTINCT thread_id FROM browser_message_queue
                        WHERE owner = ? AND state = 'queued'""", (self.owner,)).fetchall()
            except Exception as error:
                self._record_failure("scan", error)
                retry = True
            else:
                for (thread_id,) in threads:
                    if self.stopped.is_set() or self.sessions.closed:
                        return
                    try:
                        self._dispatch(thread_id)
                    except Exception as error:
                        self._record_failure("dispatch", error)
                        retry = True
            if retry and not self.stopped.wait(RETRY_INTERVAL):
                self.ready.set()

    def _dispatch(self, thread_id):
        sessions = self.sessions
        with sessions._thread_lock(thread_id):
            if hasattr(sessions, "reviews") and sessions.reviews.active(thread_id):
                return
            items = self.list(thread_id, for_delivery=True)
            if not items or items[0]["state"] != "queued":
                return
            item = items[0]
            item_id = item["id"]
            dispatch_id = item["dispatch_id"]
            claimed = False
            try:
                sessions._await_persistence(thread_id)
                self._open(thread_id)
                # Re-read before delivery: another browser may have started work.
                snapshot = sessions.read(thread_id)
                if snapshot["running"] or snapshot.get("requests"):
                    return
                # Reading native state can discover a missed failure. Its pause
                # must commit while this item is still queued, before claiming
                # delivery and before send's later persistence barrier.
                sessions._await_persistence(thread_id)
                self._open(thread_id)
                if dispatch_id is not None:
                    receipt = sessions.dispatch.get(dispatch_id)
                    if receipt["state"] in {"sending", "uncertain", "dismissed", "cancelled", "accepted"}:
                        raise CoordinationError("The routed request needs review before delivery.")
                    if thread_id != receipt["dispatcher_id"] and not sessions.dispatch.recipient_ready(thread_id,
                            reviewed=bool(item["dispatch_reviewed"]),
                            allow_dispatcher=receipt["body"].get("sendWork", {}).get("kind") == "dispatcher"):
                        raise CoordinationError("The routed destination is paused or closing.")
                with sessions.store.database_operation("browser_queue.claim", priority="background"), \
                        sessions.store._connection() as db:
                    updated = db.execute("UPDATE browser_message_queue SET state = 'sending' WHERE id = ? AND state = 'queued' AND owner = ?",
                                         (item_id, self.owner)).rowcount
                    if updated and dispatch_id is not None:
                        sessions.dispatch.transition(db, dispatch_id, "sending")
                claimed = bool(updated)
                if not claimed:
                    return  # Stop/disconnect may have paused it during the read.
                if dispatch_id is not None:
                    sessions.dispatch.changed(receipt["dispatcher_id"])
                body = {"message": item["message"], "images": item["images"],
                        "windowId": item["window_id"], "mentions": item["mentions"]}
                if "applicationContext" in item:
                    body["applicationContext"] = item["applicationContext"]
                result = sessions.send(thread_id, body, start_only=True)
            except Exception as exc:
                if not claimed and isinstance(exc, sqlite3.OperationalError) and database_busy(exc):
                    raise  # No provider submission could have started.
                # Keep the message and images for review after transport failures.
                turn_id, failure = None, str(exc)
            else:
                turn_id = result.get("turn", {}).get("id") if dispatch_id is not None else None
                failure = None
            try:
                self._record_delivery(thread_id, item_id, dispatch_id, turn_id, failure)
            except (sqlite3.OperationalError, OSError) as error:
                if not (isinstance(error, sqlite3.OperationalError) and database_busy(error) or storage_full(error)):
                    raise
                self._record_failure("record delivery", error)
                # Retry only the local outcome record. The provider may have
                # accepted the message, so the queued submission cannot repeat.
                sessions.persistence.submit(
                    lambda: self._record_delivery(thread_id, item_id, dispatch_id, turn_id, failure),
                    key=thread_id,
                )

    def _record_delivery(self, thread_id, item_id, dispatch_id, turn_id, failure):
        sessions = self.sessions
        dispatcher_id = None
        with sessions.store.database_operation("browser_queue.record_delivery", priority="background"), \
                sessions.store._connection() as db:
            if failure is None:
                changed = db.execute("DELETE FROM browser_message_queue WHERE id = ?", (item_id,)).rowcount
            else:
                changed = db.execute("UPDATE browser_message_queue SET state = 'paused', error = ? WHERE id = ?",
                                     (failure, item_id)).rowcount
            if not changed:
                return  # A cancelled item or an already committed outcome.
            if dispatch_id is not None:
                receipt = db.execute("SELECT state, dispatcher_id FROM dispatch_requests WHERE id=?",
                                     (dispatch_id,)).fetchone()
                if receipt is not None:
                    dispatcher_id = receipt["dispatcher_id"]
                    if failure is None:
                        sessions.dispatch.transition(db, dispatch_id, "accepted", turn_id=turn_id, error=None)
                    else:
                        state = "uncertain" if receipt["state"] == "sending" else receipt["state"]
                        sessions.dispatch.transition(db, dispatch_id, state,
                                                     error="Delivery needs review in the destination conversation.")
            if failure is not None:
                db.execute("""UPDATE browser_message_queue SET state = 'paused', error = ?
                    WHERE thread_id = ? AND state = 'queued'""",
                           ("An earlier queued message needs review. Resume when ready.", thread_id))
        if failure is None:
            # Handles commands and turns that complete before turn/start replies.
            self.ready.set()
        sessions._publish("browser/changed", {"threadId": thread_id})
        if dispatcher_id is not None:
            sessions.dispatch.changed(dispatcher_id)

    def close(self):
        with self.lock:
            self.stopped.set()
            self.ready.set()
            worker = self.worker
        if worker is not None:
            worker.join(timeout=5)
        self.failure_log.close()
