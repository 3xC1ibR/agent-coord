from __future__ import annotations

import copy
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

from agent_coord.codex_app_server import BrowserSessions
from agent_coord.store import CoordinationError, CoordinationStore
from test_codex_app_server import FakeCodex


class BrowserQueueTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "coord.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex)
        self.addCleanup(self.sessions.close)
        self.thread_id = self.sessions.create({"name": "Queued work"})["session"]["thread_id"]
        self.sessions.send(self.thread_id, {"message": "Initial work"})

    def finish(self, status="completed", thread_id=None):
        thread_id = thread_id or self.thread_id
        turn = self.sessions.rpc.threads[thread_id]["turns"][-1]
        turn["status"] = status
        self.sessions._event({"method": "turn/completed", "params": {"threadId": thread_id, "turn": copy.deepcopy(turn)}})

    def wait_for(self, predicate):
        with self.sessions.changed:
            self.assertTrue(self.sessions.changed.wait_for(predicate, timeout=5), "Queue did not reach expected state")

    def pending(self):
        return self.sessions.queue.list(self.thread_id)

    def test_queued_compaction_runs_natively_and_never_escapes_as_literal_text(self):
        message = "  /COMPACT"
        for flags in ({"literal": True}, {"automatic": True}):
            with self.assertRaisesRegex(CoordinationError, "Send /compact directly"):
                self.sessions.send(self.thread_id, {"message": message}, **flags)
        # The queue starts compaction only once the turn has ended.
        with self.assertRaisesRegex(CoordinationError, "Wait for the active turn"):
            self.sessions.send(self.thread_id, {"message": message}, start_only=True)
        entry = self.sessions.queue.enqueue(self.thread_id, {"message": "Pending message"})
        with self.store._connection() as db:
            db.execute("UPDATE browser_message_queue SET message=? WHERE id=?", (message, entry["id"]))
        self.finish()
        self.wait_for(lambda: not self.pending())
        self.assertEqual([m for m, _ in self.sessions.rpc.calls if m in {"turn/start", "turn/steer", "thread/compact/start"}],
                         ["turn/start", "thread/compact/start"])

    def test_enter_steers_but_queued_message_waits_past_tool_completion(self):
        turn_id = self.sessions.active[self.thread_id]
        self.sessions.queue.enqueue(self.thread_id, {"message": "Run the next task"})
        self.sessions.send(self.thread_id, {"message": "Adjust current work", "expectedTurnId": turn_id})
        self.sessions._event({"method": "item/completed", "params": {
            "threadId": self.thread_id, "turnId": turn_id,
            "item": {"id": "tool", "type": "commandExecution", "status": "completed"},
        }})
        self.assertEqual(len(self.sessions.rpc.threads[self.thread_id]["turns"]), 1)
        self.assertEqual(self.pending()[0]["message"], "Run the next task")
        self.assertEqual([m for m, _ in self.sessions.rpc.calls if m.startswith("turn/")], ["turn/start", "turn/steer"])
        self.finish()
        self.wait_for(lambda: not self.pending())
        turns = self.sessions.rpc.threads[self.thread_id]["turns"]
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[1]["items"][0]["content"][0]["text"], "Run the next task")
        self.assertEqual(sum(m == "turn/steer" for m, _ in self.sessions.rpc.calls), 1)

    def test_multiple_queued_messages_start_one_turn_each_in_order(self):
        for message in ("First follow-up", "Second follow-up"):
            self.sessions.queue.enqueue(self.thread_id, {"message": message})
        self.finish()
        self.wait_for(lambda: len(self.pending()) == 1)
        self.assertEqual(len(self.sessions.rpc.threads[self.thread_id]["turns"]), 2)
        self.assertEqual(self.pending()[0]["message"], "Second follow-up")
        self.finish()
        self.wait_for(lambda: not self.pending())
        turns = self.sessions.rpc.threads[self.thread_id]["turns"]
        self.assertEqual([t["items"][0]["content"][0]["text"] for t in turns], ["Initial work", "First follow-up", "Second follow-up"])

    def test_batch_delivers_edited_items_once_in_one_turn(self):
        from agent_coord.browser_queue import BATCH_INSTRUCTIONS
        import json

        first = {"message": "/queue Inspect the change", "requestId": "batch-first"}
        entry = self.sessions.submit(self.thread_id, first)
        self.assertEqual(self.sessions.submit(self.thread_id, first)["id"], entry["id"])
        self.sessions.submit(self.thread_id, {"message": "Verify rollback", "batchUntilIdle": True}, queued=True)
        removed = self.sessions.submit(self.thread_id, {"message": "/queue Obsolete request"})
        self.sessions.queue.change(self.thread_id, {"action": "edit", "id": entry["id"], "message": "Inspect the updated change"})
        self.sessions.queue.change(self.thread_id, {"action": "cancel", "id": removed["id"]})
        self.assertEqual(len(self.pending()), 2)
        self.assertTrue(all(item["batch"] for item in self.pending()))
        self.assertEqual(len(self.sessions.rpc.threads[self.thread_id]["turns"]), 1)

        self.finish()
        self.wait_for(lambda: not self.pending())
        turns = self.sessions.rpc.threads[self.thread_id]["turns"]
        self.assertEqual(len(turns), 2)
        prompt = turns[1]["items"][0]["content"][0]["text"]
        instructions, payload = prompt.split("\n\n", 1)
        self.assertEqual(instructions, BATCH_INSTRUCTIONS)
        self.assertEqual(json.loads(payload), ["Inspect the updated change", "Verify rollback"])

    def test_batch_preserves_streaming_order_and_stopped_queue(self):
        self.sessions.queue.enqueue(self.thread_id, {"message": "Streaming follow-up"})
        self.sessions.submit(self.thread_id, {"message": "/queue First batch item"})
        self.sessions.interrupt(self.thread_id)
        self.sessions.submit(self.thread_id, {"message": "/queue Second batch item"})
        self.assertEqual([item["state"] for item in self.pending()], ["paused"] * 3)
        self.assertEqual(len(self.sessions.rpc.threads[self.thread_id]["turns"]), 1)
        self.sessions.queue.change(self.thread_id, {"action": "resume"})
        self.wait_for(lambda: len(self.pending()) == 2)
        turns = self.sessions.rpc.threads[self.thread_id]["turns"]
        self.assertEqual(turns[-1]["items"][0]["content"][0]["text"], "Streaming follow-up")
        self.finish()
        self.wait_for(lambda: not self.pending())
        self.assertEqual(len(turns), 3)

    def test_inbox_hold_applied_after_capture_requires_explicit_queue_resume(self):
        self.sessions.submit(self.thread_id, {"message": "/queue Follow-up"})
        self.sessions.inbox_wake.pause(self.thread_id, "Supervisor paused the conversation.", kind="supervisor")
        self.finish()
        self.wait_for(lambda: self.pending()[0]["state"] == "paused")
        self.assertEqual(len(self.sessions.rpc.threads[self.thread_id]["turns"]), 1)
        self.sessions.queue.change(self.thread_id, {"action": "resume"})
        self.wait_for(lambda: not self.pending())
        self.assertEqual(len(self.sessions.rpc.threads[self.thread_id]["turns"]), 2)

    def test_stop_pauses_until_explicit_resume(self):
        self.sessions.queue.enqueue(self.thread_id, {"message": "Later"})
        self.sessions.interrupt(self.thread_id)
        self.assertEqual(self.pending()[0]["state"], "paused")
        self.assertEqual(len(self.sessions.rpc.threads[self.thread_id]["turns"]), 1)
        self.sessions.queue.change(self.thread_id, {"action": "resume"})
        self.wait_for(lambda: not self.pending())
        self.assertEqual(len(self.sessions.rpc.threads[self.thread_id]["turns"]), 2)

    def test_failed_turn_pauses_queue(self):
        self.sessions.queue.enqueue(self.thread_id, {"message": "Later"})
        self.finish("failed")
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=self.thread_id))
        self.assertEqual(self.pending()[0]["state"], "paused")
        self.assertEqual(len(self.sessions.rpc.threads[self.thread_id]["turns"]), 1)

    def test_recovered_failure_is_persisted_before_queued_submission_is_claimed(self):
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=self.thread_id))
        read_returned, barrier_entered, release, sent = (threading.Event() for _ in range(4))
        persist = self.sessions._persist_event
        read = self.sessions.read
        barrier = self.sessions._await_persistence
        send = self.sessions.send
        errors = []

        def delayed_failure(method, params, *args):
            if method == "turn/completed" and not release.is_set():
                raise sqlite3.OperationalError("database is locked")
            return persist(method, params, *args)

        def observed_read(identity):
            result = read(identity)
            read_returned.set()
            return result

        def observed_barrier(identity):
            if read_returned.is_set():
                barrier_entered.set()
                if not release.wait(3):
                    raise AssertionError("Test did not release the completion barrier")
            return barrier(identity)

        def observed_send(*args, **kwargs):
            sent.set()
            return send(*args, **kwargs)

        def dispatch():
            try:
                self.sessions.queue._dispatch(self.thread_id)
            except Exception as error:
                errors.append(error)

        with patch.object(self.sessions.queue, "wake"), \
                patch.object(self.sessions, "_persist_event", side_effect=delayed_failure), \
                patch.object(self.sessions, "read", side_effect=observed_read), \
                patch.object(self.sessions, "_await_persistence", side_effect=observed_barrier), \
                patch.object(self.sessions, "send", side_effect=observed_send):
            self.sessions.queue.enqueue(self.thread_id, {"message": "Must wait for failure review"})
            # No completion callback arrived: the dispatch read must recover
            # this failure, then let its durable pause precede the queue claim.
            self.sessions.rpc.threads[self.thread_id]["turns"][-1]["status"] = "failed"
            worker = threading.Thread(target=dispatch)
            worker.start()
            try:
                self.assertTrue(barrier_entered.wait(2))
                self.assertFalse(sent.is_set(), "A queued submission was claimed before its recovered failure was saved")
                self.assertEqual(self.pending()[0]["state"], "queued")
            finally:
                release.set()
                worker.join(4)
            self.assertFalse(worker.is_alive())
        self.assertEqual(errors, [])
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=self.thread_id))
        self.assertEqual(self.pending()[0]["state"], "paused")
        self.assertEqual(len(self.sessions.rpc.threads[self.thread_id]["turns"]), 1)

    def test_failed_delivery_preserves_message_and_blocks_later_items(self):
        self.sessions.queue.enqueue(self.thread_id, {"message": "First"})
        self.sessions.queue.enqueue(self.thread_id, {"message": "Second"})
        self.sessions.rpc.fail_turn = True
        self.finish()
        self.wait_for(lambda: all(item["state"] == "paused" for item in self.pending()))
        self.assertIn("Provider unavailable", self.pending()[0]["error"])
        self.assertEqual(len(self.sessions.rpc.threads[self.thread_id]["turns"]), 1)
        self.sessions.rpc.fail_turn = False
        self.sessions.queue.change(self.thread_id, {"action": "resume"})
        self.wait_for(lambda: len(self.pending()) == 1)
        self.assertEqual(self.pending()[0]["message"], "Second")

    def test_cancel_and_thread_isolation(self):
        first = self.sessions.queue.enqueue(self.thread_id, {"message": "Remove me"})
        other = self.sessions.create({"name": "Another thread"})["session"]["thread_id"]
        self.sessions.queue.change(other, {"action": "cancel", "id": first["id"]})
        self.assertEqual(len(self.pending()), 1)
        self.sessions.queue.change(self.thread_id, {"action": "cancel", "id": first["id"]})
        self.assertEqual(self.pending(), [])
        self.finish()
        self.assertEqual(len(self.sessions.rpc.threads[self.thread_id]["turns"]), 1)

    def test_browser_read_preserves_queue_and_restart_requires_review(self):
        self.sessions.queue.enqueue(self.thread_id, {"message": "Remember this follow-up"})
        self.assertEqual(self.sessions.read(self.thread_id)["queuedMessages"][0]["message"], "Remember this follow-up")
        self.sessions.close()
        reopened = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex)
        self.addCleanup(reopened.close)
        reopened.rpc.threads = self.sessions.rpc.threads
        reopened.rpc.threads[self.thread_id]["turns"][-1]["status"] = "interrupted"
        saved = reopened.read(self.thread_id)["queuedMessages"][0]
        self.assertEqual(saved["state"], "paused")
        self.assertIn("restarted", saved["error"])
        self.assertFalse(any(m == "turn/start" for m, _ in reopened.rpc.calls))
        self.sessions = reopened
        reopened.queue.change(self.thread_id, {"action": "resume"})
        self.wait_for(lambda: not self.pending())

    def test_queue_after_completion_race_starts_a_new_turn(self):
        self.finish()
        self.sessions.queue.enqueue(self.thread_id, {"message": "Just missed completion"})
        self.wait_for(lambda: not self.pending())
        self.assertEqual(len(self.sessions.rpc.threads[self.thread_id]["turns"]), 2)

    def test_fast_queued_turns_drain_without_a_lost_wakeup(self):
        self.sessions.queue.enqueue(self.thread_id, {"message": "First"})
        self.sessions.queue.enqueue(self.thread_id, {"message": "Second"})
        self.sessions.rpc.fast_turn = True
        self.finish()
        self.wait_for(lambda: not self.pending())
        self.assertEqual(len(self.sessions.rpc.threads[self.thread_id]["turns"]), 3)

    def test_closed_threads_keep_queue_paused_and_reject_new_messages(self):
        self.sessions.queue.enqueue(self.thread_id, {"message": "Retained"})
        self.sessions.close_work_thread(self.thread_id)
        self.assertEqual(self.pending()[0]["state"], "paused")
        with self.assertRaisesRegex(CoordinationError, "Reopen"):
            self.sessions.queue.enqueue(self.thread_id, {"message": "Cannot send"})
        with self.assertRaisesRegex(CoordinationError, "Reopen"):
            self.sessions.queue.change(self.thread_id, {"action": "resume"})

    def test_pause_during_dispatch_read_prevents_start(self):
        self.sessions.queue.enqueue(self.thread_id, {"message": "Do not start after Stop"})
        read = self.sessions.read

        def pause_when_idle(thread_id):
            result = read(thread_id)
            if not result["running"]:
                self.sessions.queue.pause(thread_id, "Stop raced with dispatch")
            return result

        self.sessions.read = pause_when_idle
        self.finish()
        # Calling the dispatcher also synchronizes with the background attempt.
        self.sessions.queue._dispatch(self.thread_id)
        self.assertEqual(self.pending()[0]["state"], "paused")
        self.assertEqual(len(self.sessions.rpc.threads[self.thread_id]["turns"]), 1)

    def test_invalid_and_out_of_workspace_queues_are_rejected(self):
        with self.assertRaises(CoordinationError):
            self.sessions.queue.enqueue(self.thread_id, {"message": "  "})
        with self.assertRaises(CoordinationError):
            self.sessions.queue.change(self.thread_id, {"action": "unknown"})
        outside = self.root / "outside"
        outside.mkdir()
        isolated = BrowserSessions(self.store, str(outside), rpc_factory=FakeCodex)
        self.addCleanup(isolated.close)
        for operation in (lambda: isolated.queue.list(self.thread_id),
                          lambda: isolated.queue.enqueue(self.thread_id, {"message": "No"}),
                          lambda: isolated.queue.change(self.thread_id, {"action": "resume"})):
            with self.assertRaises(CoordinationError):
                operation()
