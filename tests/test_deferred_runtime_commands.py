"""Runtime commands submitted during a turn wait for it, never steering the model as text."""
from __future__ import annotations

import copy
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

from agent_coord.codex_app_server import BrowserNotSubmittedError, BrowserSessions, turn_bound_command
from agent_coord.store import CoordinationError, CoordinationStore
from test_codex_app_server import FakeCodex


class CompactingCodex(FakeCodex):
    """Codex whose native compaction is its own turn, as in the app server."""

    def request(self, method, params=None):
        if method != "thread/compact/start":
            return super().request(method, params)
        params = params or {}
        self.calls.append((method, params))
        thread_id = params["threadId"]
        turns = self.threads[thread_id]["turns"]
        turn = {"id": "turn-" + str(len(turns)), "status": "inProgress",
                "items": [{"id": "compaction-" + str(len(turns)), "type": "contextCompaction"}]}
        turns.append(turn)
        self.callback({"method": "turn/started", "params": {"threadId": thread_id, "turn": copy.deepcopy(turn)}})
        return {}


class DeferredRuntimeCommandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "coord.sqlite3")
        self.store.register(session_id="sender", client="claude", cwd=str(self.root))
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=CompactingCodex)
        self.addCleanup(self.sessions.close)
        self.thread = self.sessions.create({"name": "Deferred commands"})["session"]["thread_id"]
        self.sessions.submit(self.thread, {"message": "Initial work"})
        self.first_turn = self.sessions.active[self.thread]

    def finish(self):
        turn = self.sessions.rpc.threads[self.thread]["turns"][-1]
        turn["status"] = "completed"
        self.sessions._event({"method": "turn/completed", "params": {"threadId": self.thread, "turn": copy.deepcopy(turn)}})

    def wait_until(self, predicate, description):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail("Timed out waiting for " + description)

    def calls(self, *methods):
        return [(method, params) for method, params in self.sessions.rpc.calls if method in methods]

    def queued(self):
        return [item["message"] for item in self.sessions.queue.list(self.thread)]

    def assert_never_sent_as_text(self, text):
        for method, params in self.calls("turn/start", "turn/steer"):
            for part in params.get("input", []):
                self.assertNotIn(text, part.get("text", ""), method)

    def test_classification_defers_changes_and_runs_reports_at_once(self):
        for message in ("/compact", "  /COMPACT keep decisions", "/model other-model", "/effort high",
                        "/permissions yolo", "/yolo", "/cd sub", "/fast", "/fast on", "/ultrafast off", "/utrafast"):
            self.assertTrue(turn_bound_command(message), message)
        for message in ("/help", "/model", "/effort", "/permissions", "/cd", "/fast status", "/compaction",
                        "/review this", "Use /compact later", "", None):
            self.assertFalse(turn_bound_command(message), message)

    def test_compact_during_a_turn_waits_and_runs_natively_when_the_turn_ends(self):
        result = self.sessions.submit(self.thread, {"message": "/compact", "expectedTurnId": self.first_turn,
                                                    "requestId": "compact-during-turn"})
        self.assertTrue(result["queued"])
        self.assertEqual(result["queuedReason"], "turn")
        self.assertEqual(self.queued(), ["/compact"])
        self.assertEqual(self.calls("thread/compact/start", "turn/steer"), [])
        self.finish()
        self.wait_until(lambda: self.calls("thread/compact/start"), "the queued compaction to start")
        self.assertEqual(self.calls("thread/compact/start"), [("thread/compact/start", {"threadId": self.thread})])
        self.wait_until(lambda: self.queued() == [], "the queue to drain")
        self.assertEqual(self.calls("turn/steer"), [])
        self.assert_never_sent_as_text("/compact")
        # A retried request finds its receipt; it neither repeats nor conflicts.
        self.assertEqual(self.sessions.submit(self.thread, {"message": "/compact", "requestId": "compact-during-turn"}),
                         result)
        self.assertEqual(len(self.calls("thread/compact/start")), 1)

    def test_compaction_runs_before_later_queued_input_and_holds_it_until_it_ends(self):
        self.sessions.submit(self.thread, {"message": "/compact"})
        self.sessions.submit(self.thread, {"message": "Next task"}, queued=True)
        self.assertEqual(self.queued(), ["/compact", "Next task"])
        self.finish()
        self.wait_until(lambda: self.queued() == ["Next task"], "the compaction to leave the queue")
        self.assertIn(self.thread, self.sessions.active)
        self.assertEqual(len(self.calls("turn/start")), 1)  # Only the initial turn.
        self.finish()  # The compaction turn completes.
        self.wait_until(lambda: self.queued() == [], "the next task to start")
        starts = self.calls("turn/start")
        self.assertEqual(len(starts), 2)
        self.assertEqual(starts[-1][1]["input"][-1]["text"], "Next task")
        methods = [method for method, _ in self.sessions.rpc.calls if method in {"turn/start", "thread/compact/start"}]
        self.assertEqual(methods, ["turn/start", "thread/compact/start", "turn/start"])

    def test_inbox_wake_waits_for_a_queued_compaction(self):
        self.store.send_message(sender_session_id="sender", recipient_session_id=self.thread,
                                body="Please report your findings", classification="action_required")
        self.sessions.submit(self.thread, {"message": "/compact"})
        self.finish()
        self.wait_until(lambda: self.calls("thread/compact/start") and self.queued() == [], "the compaction to start")
        self.sessions.persistence.flush(key=self.thread)
        self.sessions.inbox_wake.process_once()
        self.assertEqual(len(self.calls("turn/start")), 1)  # The wake waits for the compaction turn.
        self.finish()
        self.sessions.persistence.flush(key=self.thread)
        self.wait_until(lambda: self.thread not in self.sessions.active, "the compaction to end")
        self.sessions.inbox_wake.process_once()
        self.wait_until(lambda: len(self.calls("turn/start")) == 2, "the inbox wake to start")
        methods = [method for method, _ in self.sessions.rpc.calls if method in {"turn/start", "thread/compact/start"}]
        self.assertEqual(methods, ["turn/start", "thread/compact/start", "turn/start"])

    def test_queued_compaction_can_be_cancelled_before_the_turn_ends(self):
        self.sessions.submit(self.thread, {"message": "/compact"})
        item = self.sessions.queue.list(self.thread)[0]
        self.sessions.queue.change(self.thread, {"action": "cancel", "id": item["id"]})
        self.finish()
        self.sessions.queue.wake()
        self.sessions.persistence.flush(key=self.thread)
        time.sleep(0.1)
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.calls("thread/compact/start", "turn/steer"), [])

    def test_compaction_that_cannot_run_is_rejected_before_queueing(self):
        for queued in (False, True):
            with self.assertRaisesRegex(BrowserNotSubmittedError, "without instructions"):
                self.sessions.submit(self.thread, {"message": "/compact keep decisions"}, queued=queued)
            with self.assertRaisesRegex(CoordinationError, "Remove attached images"):
                self.sessions.submit(self.thread, {"message": "/compact", "images": [{}]}, queued=queued)
        self.assertEqual(self.queued(), [])
        unsupported = self.sessions._record
        self.sessions._record = lambda thread_id: {**unsupported(thread_id), "supports_compaction": False}
        with self.assertRaisesRegex(BrowserNotSubmittedError, "does not offer /compact"):
            self.sessions.submit(self.thread, {"message": "/compact"})
        self.sessions._record = unsupported
        self.assertEqual(self.queued(), [])
        self.assertEqual(self.calls("thread/compact/start", "turn/steer"), [])

    def test_compact_never_runs_from_deliveries_wakes_or_literal_text(self):
        message = "  /COMPACT keep decisions"
        for flags in ({"literal": True}, {"automatic": True}, {"completed_turn_id": self.first_turn}):
            with self.assertRaisesRegex(CoordinationError, "Send /compact directly"):
                self.sessions.send(self.thread, {"message": message}, **flags)
        self.assertEqual(self.calls("thread/compact/start", "turn/steer"), [])

    def test_settings_commands_during_a_turn_apply_when_it_ends(self):
        result = self.sessions.submit(self.thread, {"message": "/model other-model", "expectedTurnId": self.first_turn})
        self.assertEqual(result["queuedReason"], "turn")
        self.assertEqual(self.sessions._record(self.thread)["model"], "available-model")
        with self.assertRaisesRegex(CoordinationError, "Choose an available model"):
            self.sessions.submit(self.thread, {"message": "/model missing-model"})
        with self.assertRaisesRegex(CoordinationError, "Reasoning effort is not supported"):
            self.sessions.submit(self.thread, {"message": "/effort extreme"})
        with self.assertRaisesRegex(CoordinationError, "Choose an existing directory"):
            self.sessions.submit(self.thread, {"message": "/cd missing-directory"})
        self.assertEqual(self.queued(), ["/model other-model"])
        report = self.sessions.submit(self.thread, {"message": "/help"})
        self.assertIn("Commands:", report["command"]["message"])
        self.finish()
        self.wait_until(lambda: self.queued() == [], "the queued setting to apply")
        self.assertEqual(self.sessions._record(self.thread)["model"], "other-model")
        self.assertEqual(self.calls("turn/steer"), [])
        self.assert_never_sent_as_text("/model")


if __name__ == "__main__":
    unittest.main()
