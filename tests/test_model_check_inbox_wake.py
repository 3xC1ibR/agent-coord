"""Counterexamples from specs/tla/InboxWake.tla reproduced in the implementation.

BrowserInboxWake._claim commits dispatching=1 and the claimed attempts before
the provider request. A dispatch that never reaches its own release leaves
that claim behind with no pause: every later wake skips the conversation, the
paused list omits it and both recovery operations refuse it.

A failure between the claim and the provider request now releases the claim.
The tests marked as expected failures reproduce the routes that remain open
(specs/tla/InboxWake.open.cfg): the runtime exits inside _dispatch, or the
dispatch's own release does not commit. Settling those needs a durable record
of which runtime owns a claim and proof that it exited, which is a schema
change and a new recovery path rather than a small correction.
"""
from __future__ import annotations

import copy
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))
from test_codex_app_server import BrowserSessions, CoordinationStore, FakeCodex
from test_browser_providers import claude_factory
from agent_coord.browser_wake import BrowserInboxWake
from agent_coord.message_delivery import MessageDelivery
from agent_coord.thread_inventory import WAKE_PAUSES


class RuntimeKilled(BaseException):
    """The runtime process died; no later statement of the dispatch runs."""


class InboxWakeCrashTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.sessions = self.make_sessions()
        self.store.register(session_id="sender", client="claude", cwd=str(self.root))

    def make_sessions(self):
        sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex,
                                   claude_factory=claude_factory)
        self.addCleanup(sessions.close)
        return sessions

    def create(self):
        thread_id = self.sessions.create({"client": "codex"})["session"]["thread_id"]
        self.assertTrue(self.sessions.persistence.flush(key=thread_id))
        return thread_id

    def message(self, recipient):
        return self.store.send_message(sender_session_id="sender", recipient_session_id=recipient,
                                       body="Please report your findings", classification="action_required")

    def attempts(self):
        with self.store._connection() as db:
            return {row["message_id"]: row["outcome"] for row in db.execute("SELECT * FROM message_wake_attempts")}

    def wake_row(self, thread_id):
        with self.store.reading(), self.store._connection() as db:
            return dict(db.execute("SELECT * FROM browser_inbox_wake WHERE thread_id=?", (thread_id,)).fetchone())

    def kill_during_dispatch(self, target, name, *, when=lambda *args, **kwargs: True):
        """Run one wake tick and kill the worker's process on entry to ``target.name``.

        Statements committed before that point stay committed. The dying
        thread commits nothing afterwards, including its finally clause.
        """
        dead = threading.local()
        original = getattr(target, name)
        connect = self.store._connection

        def die(*args, **kwargs):
            if not when(*args, **kwargs):
                return original(*args, **kwargs)
            dead.killed = True
            raise RuntimeKilled()

        def connection(*args, **kwargs):
            if getattr(dead, "killed", False):
                raise RuntimeKilled()
            return connect(*args, **kwargs)

        with patch.object(target, name, die), patch.object(self.store, "_connection", connection):
            with self.assertRaises(RuntimeKilled):
                self.sessions.inbox_wake.process_once()

    def finish(self, thread_id):
        turn = self.sessions.rpc.threads[thread_id]["turns"][-1]
        turn["status"] = "completed"
        self.sessions._event({"method": "turn/completed", "params": {"threadId": thread_id, "turn": copy.deepcopy(turn)}})
        self.assertTrue(self.sessions.persistence.flush(key=thread_id))

    def restart(self):
        """Replace the runtime; the provider and its history survive."""
        provider = self.sessions.rpc.threads
        self.sessions.close()
        self.sessions = self.make_sessions()
        self.sessions.rpc.threads = provider
        return self.sessions

    @unittest.expectedFailure
    def test_crash_after_confirmed_delivery_does_not_block_later_wakes(self):
        # Model trace (NoLostWake): WClaim, WReserve, WRpcAccepted, Crash.
        thread = self.create()
        first = self.message(thread)
        self.kill_during_dispatch(self.store, "complete_wake_attempts")
        self.assertTrue(self.sessions.persistence.flush(key=thread))
        with self.store.reading(), self.store._connection() as db:
            receipt = db.execute("SELECT submitted_at FROM message_delivery_attempts WHERE message_id=?",
                                 (first["id"],)).fetchone()
        self.assertIsNotNone(receipt["submitted_at"])  # The provider confirmed this batch.
        self.finish(thread)

        sessions = self.restart()
        later = self.message(thread)
        for _ in range(3):
            sessions.inbox_wake.process_once()
        self.assertTrue(sessions.persistence.flush(key=thread))

        # The later message is delivered by its own wake turn.
        self.assertEqual(self.attempts(), {first["id"]: "sent", later["id"]: "sent"})
        self.assertFalse(self.wake_row(thread)["dispatching"])
        turns = sessions.rpc.threads[thread]["turns"]
        self.assertEqual(len(turns), 2)
        text = turns[1]["items"][0]["content"][0]["text"]
        self.assertIn(f'"id": {later["id"]},', text)
        self.assertNotIn(f'"id": {first["id"]},', text)  # Never replayed.

    @unittest.expectedFailure
    def test_crash_before_provider_request_becomes_a_visible_recoverable_pause(self):
        # Model trace (NoSilentBlock): WClaim, Crash.
        thread = self.create()
        first = self.message(thread)

        self.kill_during_dispatch(self.sessions.rpc, "request", when=lambda method, params=None: method == "turn/start")
        with self.sessions.lock:
            self.sessions.active.pop(thread, None)

        sessions = self.restart()
        later = self.message(thread)
        sessions.inbox_wake.process_once()
        self.assertTrue(sessions.persistence.flush(key=thread))

        # The uncertain submission is not replayed, and the block is visible.
        self.assertEqual(sessions.rpc.threads[thread]["turns"], [])
        wake = self.wake_row(thread)
        self.assertEqual((wake["dispatching"], wake["paused"], wake["pause_kind"], wake["wake_message_id"]),
                         (0, 1, "uncertain", first["id"]))
        with self.store.reading(), self.store._connection() as db:
            self.assertIsNotNone(db.execute(WAKE_PAUSES + " AND w.thread_id = ?", (thread,)).fetchone())

        # The existing recovery operation releases later work only.
        self.assertEqual(sessions.inbox_wake.recover_wake(thread, first["id"], None)["state"], "ready")
        sessions.inbox_wake.process_once()
        self.assertEqual(self.attempts(), {first["id"]: "failed", later["id"]: "sent"})
        turns = sessions.rpc.threads[thread]["turns"]
        self.assertEqual(len(turns), 1)
        text = turns[0]["items"][0]["content"][0]["text"]
        self.assertIn(f'"id": {later["id"]},', text)
        self.assertNotIn(f'"id": {first["id"]},', text)

    @unittest.expectedFailure
    def test_claim_orphaned_by_a_crash_is_settled_after_user_input_lifted_the_block(self):
        # Model trace (AbandonedIsTransient): WClaim, WReserve, Crash, UserSend.
        thread = self.create()
        first = self.message(thread)
        self.kill_during_dispatch(self.sessions.rpc, "request", when=lambda method, params=None: method == "turn/start")
        with self.sessions.lock:
            self.sessions.active.pop(thread, None)

        sessions = self.restart()
        sessions.send(thread, {"message": "Continue"})  # Before the wake worker's first tick.
        self.assertTrue(sessions.persistence.flush(key=thread))
        self.assertFalse(self.wake_row(thread)["dispatching"])
        self.finish(thread)
        sessions.inbox_wake.process_once()

        # The claim is recorded as an uncertain attempt; the user already lifted the block.
        self.assertEqual(self.attempts(), {first["id"]: "failed"})
        wake = self.wake_row(thread)
        self.assertEqual((wake["dispatching"], wake["paused"]), (0, 0))
        self.assertEqual(len(sessions.rpc.threads[thread]["turns"]), 1)  # The user's turn only.

    def test_live_dispatch_of_another_worker_is_not_treated_as_stranded(self):
        # A claim whose owner is still running must keep its exclusive hold.
        thread = self.create()
        first = self.message(thread)
        self.assertEqual(self.sessions.inbox_wake._claim(thread), [first["id"]])
        self.message(thread)
        BrowserInboxWake(self.sessions).process_once()
        wake = self.wake_row(thread)
        self.assertEqual((wake["dispatching"], wake["paused"]), (1, 0))
        self.assertEqual(self.attempts(), {first["id"]: "claimed"})
        self.assertEqual(self.sessions.rpc.threads[thread]["turns"], [])

    def test_database_lock_between_claim_and_submission_releases_the_claim(self):
        # Model trace (NoSilentBlock): WClaim, WPrepareFails. No crash is involved.
        thread = self.create()
        first = self.message(thread)
        self.wall = 2000000000.0
        self.store.clock = lambda: self.wall
        with patch.object(MessageDelivery, "prepare", side_effect=sqlite3.OperationalError("database is locked")):
            self.sessions.inbox_wake.process_once()
        # A failure proven to precede submission releases the claim for a retry.
        self.assertEqual(self.attempts(), {})
        wake = self.wake_row(thread)
        self.assertEqual((wake["dispatching"], wake["paused"], wake["retry_at"]), (0, 0, self.wall + 5))
        self.wall += 5
        self.sessions.inbox_wake.process_once()
        self.assertEqual(self.attempts(), {first["id"]: "sent"})
        self.assertEqual(len(self.sessions.rpc.threads[thread]["turns"]), 1)

    @unittest.expectedFailure
    def test_unreleased_dispatch_of_a_running_worker_is_published(self):
        # Model trace (StrandedIsTransient): WRpcAccepted, WComplete, WFinallyFails.
        thread = self.create()
        first = self.message(thread)
        connect = self.store._connection
        sent = threading.Event()
        complete = self.store.complete_wake_attempts

        def completed(*args, **kwargs):
            complete(*args, **kwargs)
            sent.set()

        def locked_after_sent(*args, **kwargs):
            if sent.is_set() and threading.current_thread() is threading.main_thread():
                raise sqlite3.OperationalError("database is locked")
            return connect(*args, **kwargs)

        wake = self.sessions.inbox_wake
        with patch.object(self.store, "complete_wake_attempts", completed), \
                patch.object(self.store, "_connection", locked_after_sent), self.assertLogs("agent_coord.browser_wake", "ERROR"):
            wake.process_once()
        self.assertEqual(self.attempts(), {first["id"]: "sent"})
        self.assertTrue(self.wake_row(thread)["dispatching"])
        self.finish(thread)

        later = self.message(thread)
        with patch("time.monotonic", return_value=time.monotonic() + 3600):  # Past the periodic check.
            wake.process_once()
        self.assertEqual(self.attempts(), {first["id"]: "sent", later["id"]: "sent"})
        wake_row = self.wake_row(thread)
        self.assertEqual((wake_row["dispatching"], wake_row["paused"]), (0, 0))


if __name__ == "__main__":
    unittest.main()
