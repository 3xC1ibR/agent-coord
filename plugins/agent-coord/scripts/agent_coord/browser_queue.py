"""Durable follow-ups dispatched after a browser turn, never as steering.

A runtime command submitted during a turn, such as /compact, waits here too
and runs natively when the turn ends.
"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid

from .store import CoordinationError
from .image_inputs import compact_command, message_images
from .thread_mentions import thread_mentions
from .navigation import window_id
from .thread_control import cancel_pending


BATCH_COMMAND = re.compile(r"^\s*/queue(?=\s|$)\s*", re.IGNORECASE)
MAX_BATCH_CHARACTERS = 96000
MAX_BATCH_ITEMS = 40
BATCH_INSTRUCTIONS = (
    "The user queued these requests for one turn. Review the complete list "
    "and sequence the work in one turn. The JSON array preserves the order in which the requests were queued."
)


class BrowserMessageQueue:
    def __init__(self, sessions):
        self.sessions = sessions
        self.owner = str(uuid.uuid4())
        self.ready = threading.Event()
        self.lock = threading.Lock()
        self.worker = None
        self.stopped = False
        with sessions.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS browser_message_queue (
                id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, message TEXT NOT NULL,
                state TEXT NOT NULL, error TEXT, owner TEXT NOT NULL, created_at REAL NOT NULL
            )""")
            columns = {row[1] for row in db.execute("PRAGMA table_info(browser_message_queue)")}
            if "batch" not in columns:
                db.execute("ALTER TABLE browser_message_queue ADD COLUMN batch INTEGER NOT NULL DEFAULT 0")
            if "images_json" not in columns:
                db.execute("ALTER TABLE browser_message_queue ADD COLUMN images_json TEXT NOT NULL DEFAULT '[]'")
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

    def list(self, thread_id):
        self.sessions._record(thread_id)
        with self.sessions.store.reading(), self.sessions.store._connection() as db:
            rows = db.execute("SELECT * FROM browser_message_queue WHERE thread_id = ? ORDER BY created_at, rowid", (thread_id,)).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["images"] = json.loads(item.pop("images_json"))
            item["mentions"] = json.loads(item.pop("mentions_json"))
            if item.pop("batch"):
                item["batch"] = True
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

    @staticmethod
    def _batch_prompt(items):
        return BATCH_INSTRUCTIONS + "\n\n" + json.dumps([item["message"] for item in items], ensure_ascii=False)

    @staticmethod
    def _check_batch_size(db, thread_id, message, *, replacing=None):
        count, size = db.execute("""SELECT COUNT(*), COALESCE(SUM(length(json_quote(message))), 0)
            FROM browser_message_queue WHERE thread_id=? AND batch=1 AND id IS NOT ?""",
            (thread_id, replacing)).fetchone()
        if count >= MAX_BATCH_ITEMS or size + len(json.dumps(message, ensure_ascii=False)) > MAX_BATCH_CHARACTERS:
            raise CoordinationError("This batch is full. Shorten or remove an item before adding more text.")

    def enqueue(self, thread_id, body, *, dispatch_id=None, batch=False):
        message, images = message_images(body)
        if batch:
            message = BATCH_COMMAND.sub("", message, count=1)
            if images or body.get("mentions"):
                raise CoordinationError("Batch items accept text only. Remove attachments and selected references first.")
            if not message:
                raise CoordinationError("Enter a message after /queue.")
        compact = None if batch else compact_command(message)
        if body.get("mentions") and not compact:
            message = body["message"]  # Selected ranges refer to the untrimmed composer text.
        # Native compaction takes no input beyond its own instructions.
        mentions = [] if compact else thread_mentions(message, body, self.sessions)
        source_window = window_id(body.get("windowId"))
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
            if not batch:
                self.sessions.read(thread_id)
            item_id = str(uuid.uuid4())
            with self.sessions.store._connection() as db:
                db.execute("BEGIN IMMEDIATE")
                if dispatch_id is not None:
                    existing = db.execute("SELECT id FROM browser_message_queue WHERE dispatch_id=?", (dispatch_id,)).fetchone()
                    saved = db.execute("SELECT state FROM dispatch_requests WHERE id=?", (dispatch_id,)).fetchone()
                    if existing or saved[0] in {"accepted", "uncertain", "dismissed", "cancelled"}:
                        return {"queued": bool(existing), "id": existing[0] if existing else None}
                error = None
                if batch:
                    self._check_batch_size(db, thread_id, message)
                    if db.execute("SELECT 1 FROM browser_inbox_wake WHERE thread_id=? AND paused=1", (thread_id,)).fetchone():
                        error = "This conversation is paused. Resume the queue when ready."
                cancel_pending(db, thread_id, self.sessions.store.clock())
                db.execute("""INSERT INTO browser_message_queue
                           (id, thread_id, message, state, error, owner, created_at, images_json, window_id, mentions_json, dispatch_id, batch)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                           (item_id, thread_id, message, "paused" if error else "queued", error, self.owner,
                            time.time(), json.dumps(images), source_window, json.dumps(mentions), dispatch_id, int(batch)))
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
                    row = db.execute("""SELECT dispatch_id, state, owner FROM browser_message_queue
                        WHERE thread_id=? AND id=?""", (thread_id, item_id)).fetchone()
                    if row and row["state"] == "sending" and row["owner"] == self.owner:
                        raise CoordinationError("That queue item is being sent.")
                    if row and row["dispatch_id"] is not None:
                        self.sessions.dispatch.transition(db, row["dispatch_id"], "cancelled")
                    db.execute("DELETE FROM browser_message_queue WHERE thread_id = ? AND id = ?", (thread_id, item_id))
            elif body.get("action") == "edit":
                item_id = self.sessions._text(body.get("id"), "Queued message ID", 200)
                message = self.sessions._text(body.get("message"), "Batch item", MAX_BATCH_CHARACTERS)
                with self.sessions.store._connection() as db:
                    self._check_batch_size(db, thread_id, message, replacing=item_id)
                    updated = db.execute("""UPDATE browser_message_queue SET message=?
                        WHERE thread_id=? AND id=? AND batch=1 AND (state!='sending' OR owner!=?)""",
                        (message, thread_id, item_id, self.owner)).rowcount
                    if not updated:
                        raise CoordinationError("That batch item has already been sent or is being sent.")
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
                raise CoordinationError("Choose edit, cancel, or resume for queued messages.")
            self.sessions._publish("browser/changed", {"threadId": thread_id})
            self.wake()
            return {"queuedMessages": self.list(thread_id)}

    def compaction_next(self, thread_id):
        """Whether this thread's next queued input is a native /compact."""
        with self.sessions.store.reading(), self.sessions.store._connection() as db:
            row = db.execute("""SELECT message, state, owner, batch FROM browser_message_queue WHERE thread_id = ?
                ORDER BY created_at, rowid LIMIT 1""", (thread_id,)).fetchone()
        return bool(row and row["state"] == "queued" and row["owner"] == self.owner and not row["batch"] and compact_command(row["message"]))

    def pause(self, thread_id, reason):
        with self.sessions.store._connection() as db:
            db.execute("UPDATE browser_message_queue SET state = 'paused', error = ? WHERE thread_id = ? AND state = 'queued'",
                       (reason, thread_id))

    def wake(self):
        # RPC must run off the app-server reader thread, which resolves replies.
        with self.lock:
            if self.stopped:
                return
            self.ready.set()
            if self.worker is None:
                self.worker = threading.Thread(target=self._run, name="browser-message-queue", daemon=True)
                self.worker.start()

    def _run(self):
        while True:
            self.ready.wait()
            self.ready.clear()
            if self.stopped or self.sessions.closed:
                return
            with self.sessions.store.reading(), self.sessions.store._connection() as db:
                threads = db.execute("SELECT DISTINCT thread_id FROM browser_message_queue WHERE owner = ? AND state = 'queued'", (self.owner,)).fetchall()
            for row in threads:
                if self.stopped or self.sessions.closed:
                    return
                self._dispatch(row[0])

    def _dispatch(self, thread_id):
        sessions = self.sessions
        with sessions._thread_lock(thread_id):
            if hasattr(sessions, "reviews") and sessions.reviews.active(thread_id):
                return
            items = self.list(thread_id)
            if not items or items[0]["state"] != "queued":
                return
            item = items[0]
            batch = item.get("batch")
            selected = [entry for entry in items if entry.get("batch")] if batch else [item]
            if any(entry["state"] != "queued" for entry in selected):
                return
            identifiers = [(entry["id"],) for entry in selected]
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
                dispatch_id = item.get("dispatch_id")
                if dispatch_id is not None:
                    receipt = sessions.dispatch.get(dispatch_id)
                    if receipt["state"] in {"sending", "uncertain", "dismissed", "cancelled", "accepted"}:
                        raise CoordinationError("The routed request needs review before delivery.")
                    if thread_id != receipt["dispatcher_id"] and not sessions.dispatch.recipient_ready(thread_id,
                            reviewed=bool(item["dispatch_reviewed"]),
                            allow_dispatcher=receipt["body"].get("sendWork", {}).get("kind") == "dispatcher"):
                        raise CoordinationError("The routed destination is paused or closing.")
                with sessions.store.database_operation("browser_queue.claim"), sessions.store._connection() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if db.execute("""SELECT COUNT(*) FROM browser_message_queue
                        WHERE thread_id=? AND owner=? AND state='queued' AND (id=? OR (? AND batch=1))""",
                        (thread_id, self.owner, item["id"], bool(batch))).fetchone()[0] != len(selected):
                        return  # Stop/disconnect may have paused an item during the read.
                    db.executemany("UPDATE browser_message_queue SET state='sending' WHERE id=?", identifiers)
                if dispatch_id is not None:
                    sessions.dispatch.update(dispatch_id, "sending")
                def check_batch_hold():
                    with sessions.store.reading(), sessions.store._connection() as db:
                        if db.execute("SELECT 1 FROM browser_inbox_wake WHERE thread_id=? AND paused=1", (thread_id,)).fetchone():
                            raise CoordinationError("This conversation is paused. Resume the queue when ready.")

                message = self._batch_prompt(selected) if batch else item["message"]
                admission = ({"admission": check_batch_hold}
                             if batch and not all(entry["dispatch_reviewed"] for entry in selected) else {})
                result = sessions.send(thread_id, {"message": message, "images": item["images"],
                                          "windowId": item["window_id"], "mentions": item["mentions"]},
                                       start_only=True, **admission)
            except Exception as exc:
                # Keep the message and images for review after transport failures.
                with sessions.store._connection() as db:
                    db.executemany("UPDATE browser_message_queue SET state='paused', error=? WHERE id=?",
                                   [(str(exc), identifier) for (identifier,) in identifiers])
                    if item.get("dispatch_id") is not None:
                        current = db.execute("SELECT state FROM dispatch_requests WHERE id=?", (item["dispatch_id"],)).fetchone()[0]
                        sessions.dispatch.transition(db, item["dispatch_id"], "uncertain" if current == "sending" else current,
                                                     error="Delivery needs review in the destination conversation.")
                self.pause(thread_id, "An earlier queued message needs review. Resume when ready.")
            else:
                with sessions.store._connection() as db:
                    if item.get("dispatch_id") is not None:
                        sessions.dispatch.transition(db, item["dispatch_id"], "accepted", turn_id=result.get("turn", {}).get("id"), error=None)
                    db.executemany("DELETE FROM browser_message_queue WHERE id=?", identifiers)
                # Handles commands and turns that complete before turn/start replies.
                self.ready.set()
            sessions._publish("browser/changed", {"threadId": thread_id})
            if item.get("dispatch_id") is not None:
                sessions.dispatch.changed(sessions.dispatch.get(item["dispatch_id"])["dispatcher_id"])

    def close(self):
        with self.lock:
            self.stopped = True
            self.ready.set()
            worker = self.worker
        if worker is not None:
            worker.join(timeout=5)
