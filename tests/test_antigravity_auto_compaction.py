"""Antigravity compacts long contexts automatically between turns without losing queued work."""
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_antigravity import FakeACP, RetainedACP, successor_backend
from test_codex_app_server import FakeCodex
from agent_coord.antigravity import (AUTO_COMPACT_ENVIRONMENT, DEFAULT_ANTIGRAVITY_AUTO_COMPACT_TOKENS,
                                     AntigravityRPC, auto_compact_threshold)
from agent_coord import antigravity_compaction_settings
from agent_coord.codex_app_server import BrowserBusyError, BrowserSessions
from agent_coord.store import CoordinationStore, CoordinationError

THRESHOLD = DEFAULT_ANTIGRAVITY_AUTO_COMPACT_TOKENS


class AutoCompactionCase(unittest.TestCase):
    connection_factory = FakeACP

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop(AUTO_COMPACT_ENVIRONMENT, None)
        self.store = CoordinationStore(self.root / "coordination.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex,
            antigravity_factory=lambda store, callback: AntigravityRPC(
                store, callback, connection_factory=self.connection_factory))
        self.addCleanup(self.sessions.close)
        self.provider = self.sessions.antigravity
        self.thread = self.sessions.create({"client": "antigravity"})["session"]["thread_id"]
        self.seen = []  # A failed turn retires its process; keep every connection's prompts.

    # Helpers -----------------------------------------------------------------

    @property
    def connection(self):
        connection = self.provider.connections[self.thread]
        if connection not in self.seen:
            self.seen.append(connection)
        return connection

    def notify(self, **update):
        self.connection.callback({"method": "session/update", "params": {
            "sessionId": self.provider.native[self.thread], "update": update}})

    def prompts(self):
        if self.thread in self.provider.connections:
            self.connection
        return [params["prompt"] for connection in self.seen for method, params in connection.calls
                if method == "session/prompt"]

    def compactions(self):
        return [prompt for prompt in self.prompts() if prompt == [{"type": "text", "text": "/compact"}]]

    def wait_for(self, condition, message="condition"):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.01)
        self.fail(f"Timed out waiting for {message}")

    def settle(self):
        """Wait for persistence and any automatic compaction thread to finish starting."""
        self.sessions._await_persistence(self.thread)
        self.wait_for(lambda: not any(t.name == "antigravity-auto-compaction" for t in __import__("threading").enumerate()),
                      "the automatic compaction thread")
        self.sessions._await_persistence(self.thread)

    def turn(self, message="Work", *, used, advertise=True):
        self.sessions.submit(self.thread, {"message": message})
        if advertise:
            self.notify(sessionUpdate="available_commands_update", availableCommands=[{"name": "compact"}])
        self.notify(sessionUpdate="usage_update", used=used, size=2_000_000)
        self.notify(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Done"})
        self.connection.future.set_result({"stopReason": "end_turn"})
        self.settle()

    def finish_compaction(self, *, used=None, status="end_turn"):
        self.assertTrue(self.provider.compacting(self.thread))
        if used is not None:
            self.notify(sessionUpdate="usage_update", used=used, size=2_000_000)
        if status == "failed":
            self.connection.future.set_exception(CoordinationError("compaction failed"))
        else:
            self.connection.future.set_result({"stopReason": status})
        self.settle()


class AutoCompactionTests(AutoCompactionCase):
    def test_threshold_configuration(self):
        self.assertEqual(DEFAULT_ANTIGRAVITY_AUTO_COMPACT_TOKENS, 750_000)
        self.assertEqual(auto_compact_threshold(), 750_000)
        self.assertEqual(auto_compact_threshold(self.store), 750_000)
        for raw, expected in (("0", 0), ("250_000", 250_000), ("-5", 0), ("nonsense", 750_000), (" ", 750_000)):
            with patch.dict(os.environ, {AUTO_COMPACT_ENVIRONMENT: raw}):
                self.assertEqual(auto_compact_threshold(), expected, raw)

    def test_saved_setting_applies_live_and_environment_overrides_it(self):
        antigravity_compaction_settings.configure(self.store, {"threshold_tokens": 200_000})
        self.assertEqual(auto_compact_threshold(self.store), 200_000)
        with patch.dict(os.environ, {AUTO_COMPACT_ENVIRONMENT: "300000"}):
            self.assertEqual(auto_compact_threshold(self.store), 300_000)
            self.assertEqual(antigravity_compaction_settings.settings(self.store)["environment_tokens"], 300_000)
        # A saved change reaches the running provider without a restart.
        self.turn(used=250_000)
        self.assertEqual(len(self.compactions()), 1)
        self.finish_compaction(used=60_000)
        antigravity_compaction_settings.configure(self.store, {"threshold_tokens": 0})
        self.turn(used=1_500_000)
        self.assertEqual(len(self.compactions()), 1)
        # Turning compaction off keeps the chosen threshold for when it returns.
        self.assertEqual(antigravity_compaction_settings.configure(self.store, {"enabled": True})["effective_tokens"], 200_000)
        antigravity_compaction_settings.configure(self.store, {"enabled": False})
        self.assertEqual(auto_compact_threshold(self.store), 0)
        self.assertEqual(antigravity_compaction_settings.settings(self.store)["threshold_tokens"], 200_000)
        reset = antigravity_compaction_settings.configure(self.store, {"enabled": True, "threshold_tokens": None})
        self.assertEqual((reset["enabled"], reset["custom"], reset["threshold_tokens"]), (True, False, THRESHOLD))
        self.assertEqual(auto_compact_threshold(self.store), THRESHOLD)

    def test_saved_setting_survives_a_new_store_instance(self):
        antigravity_compaction_settings.configure(self.store, {"threshold_tokens": 1_048_576})
        reopened = CoordinationStore(self.root / "coordination.sqlite3")
        self.assertEqual(antigravity_compaction_settings.settings(reopened)["threshold_tokens"], 1_048_576)
        self.assertTrue(antigravity_compaction_settings.settings(reopened)["custom"])

    def test_invalid_saved_values_are_rejected(self):
        for value in (1, 99_999, 1_048_577, -1, True, "750000", 7.5e5):
            with self.assertRaises(CoordinationError, msg=value):
                antigravity_compaction_settings.configure(self.store, {"threshold_tokens": value})
        for body in ({}, {"enabled": "yes"}, {"enabled": True, "threshold_tokens": 0}, {"threshold": 500_000}):
            with self.assertRaises(CoordinationError, msg=body):
                antigravity_compaction_settings.configure(self.store, body)
        self.assertEqual(auto_compact_threshold(self.store), THRESHOLD)

    def test_unreadable_setting_keeps_the_last_value_read(self):
        antigravity_compaction_settings.configure(self.store, {"threshold_tokens": 0})
        self.assertEqual(auto_compact_threshold(self.store), 0)
        with patch.object(self.store, "reading", side_effect=sqlite3.OperationalError("database is locked")):
            self.assertEqual(auto_compact_threshold(self.store), 0)

    def test_compacts_only_at_or_above_threshold(self):
        self.turn(used=THRESHOLD - 1)
        self.assertEqual(self.compactions(), [])
        self.assertNotIn(self.thread, self.sessions.active)
        self.turn(used=THRESHOLD)
        self.assertEqual(len(self.compactions()), 1)
        self.assertIn(self.thread, self.sessions.active)
        self.finish_compaction(used=60_000)
        self.assertNotIn(self.thread, self.sessions.active)
        # Exactly one compaction for one long turn.
        self.assertEqual(len(self.compactions()), 1)
        saved = self.store.transcripts.read_window(self.thread)["turns"][-1]
        self.assertTrue(any(item["type"] == "contextCompaction" for item in saved["items"]))

    def write_checkpoint(self, brain, content, created_at):
        logs = brain / self.provider.native[self.thread] / ".system_generated" / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        steps = [{"step_index": index, "type": "PLANNER_RESPONSE", "content": "x" * 2048} for index in range(1500)]
        steps.append({"step_index": 1500, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE",
                      "created_at": created_at, "content": content})
        steps.append({"step_index": 1501, "type": "USER_INPUT", "content": "after"})
        (logs / "transcript_full.jsonl").write_text("".join(__import__("json").dumps(step) + "\n" for step in steps))

    def test_compaction_item_carries_the_native_summary_once(self):
        brain = self.root / "brain"
        self.provider.brain_roots = [brain]
        self.turn(used=THRESHOLD)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.write_checkpoint(brain, "# Resuming from a compaction\n\n<summary>\nShipped the release.\n</summary>", stamp)
        self.finish_compaction(used=60_000)
        saved = self.store.transcripts.read_window(self.thread)["turns"][-1]
        item = next(item for item in saved["items"] if item["type"] == "contextCompaction")
        self.assertEqual(item["detail"], "Antigravity reported 60,000 context tokens.")
        self.assertEqual(item["summary"], "# Resuming from a compaction\n\nShipped the release.")
        self.assertEqual(item["summaryCreatedAt"], stamp)
        self.assertEqual(self.provider.compaction_started, {})

    def test_an_earlier_checkpoint_is_not_attributed_to_a_new_compaction(self):
        brain = self.root / "brain"
        self.provider.brain_roots = [brain]
        self.turn(used=THRESHOLD)
        self.write_checkpoint(brain, "# An older summary", "2026-01-01T00:00:00Z")
        self.finish_compaction(used=60_000)
        saved = self.store.transcripts.read_window(self.thread)["turns"][-1]
        item = next(item for item in saved["items"] if item["type"] == "contextCompaction")
        self.assertNotIn("summary", item)
        self.assertEqual(item["detail"], "Antigravity reported 60,000 context tokens.")

    def test_disabled_with_zero(self):
        with patch.dict(os.environ, {AUTO_COMPACT_ENVIRONMENT: "0"}):
            self.turn(used=1_500_000)
        self.assertEqual(self.compactions(), [])

    def test_unsupported_runtime_never_compacts(self):
        self.turn(used=THRESHOLD * 2, advertise=False)
        self.assertEqual(self.compactions(), [])
        self.assertNotIn(self.thread, self.sessions.active)

    def test_composer_message_during_compaction_is_queued_and_runs_afterwards(self):
        self.turn(used=THRESHOLD + 10)
        self.assertTrue(self.provider.compacting(self.thread))
        result = self.sessions.submit(self.thread, {"message": "Next step"})
        self.assertTrue(result.get("queued"))
        self.assertEqual(result.get("queuedReason"), "compaction")
        self.assertEqual(self.sessions.queue.list(self.thread)[0]["state"], "queued")
        steering = [p for p in self.prompts() if any("Next step" in part.get("text", "") for part in p)]
        self.assertEqual(steering, [])
        self.finish_compaction(used=50_000)
        self.wait_for(lambda: any(any("Next step" in part.get("text", "") for part in prompt) for prompt in self.prompts()),
                      "the queued message to start")
        # The queue retires its row after the prompt is sent, not before.
        self.wait_for(lambda: self.sessions.queue.list(self.thread) == [], "the queue to drain")
        self.assertEqual(len(self.compactions()), 1)

    def test_queued_message_waits_for_compaction(self):
        self.turn(used=THRESHOLD + 10)
        self.sessions.submit(self.thread, {"message": "Queued work"}, queued=True)
        self.sessions.queue.wake()
        time.sleep(0.1)
        self.assertEqual(self.sessions.queue.list(self.thread)[0]["state"], "queued")
        self.finish_compaction(used=50_000)
        self.wait_for(lambda: self.sessions.queue.list(self.thread) == [], "queued work dispatch")
        self.assertTrue(any(any("Queued work" in part.get("text", "") for part in prompt) for prompt in self.prompts()))

    def test_automatic_starts_are_deferred_until_compaction_finishes(self):
        # Inbox wakes and queue dispatch start with start_only and require an idle conversation.
        self.turn(used=THRESHOLD + 10)
        self.assertTrue(self.sessions.read(self.thread)["running"])
        with self.assertRaisesRegex(BrowserBusyError, "already running"):
            self.sessions.send(self.thread, {"message": "Peer message"}, start_only=True)
        self.finish_compaction(used=50_000)
        self.assertFalse(self.sessions.read(self.thread)["running"])
        self.sessions.send(self.thread, {"message": "Peer message"}, start_only=True)
        self.assertIn("Peer message", self.prompts()[-1][-1]["text"])

    def test_ineffective_compaction_does_not_loop(self):
        self.turn(used=THRESHOLD + 10)
        self.finish_compaction()
        # The next turn observes the context still above the threshold.
        self.turn(used=THRESHOLD + 20_000)
        self.assertEqual(len(self.compactions()), 1)
        self.turn(used=THRESHOLD + 50_000)
        self.assertEqual(len(self.compactions()), 1)
        # Substantial further growth earns one more attempt.
        self.turn(used=THRESHOLD + 20_000 + THRESHOLD // 4)
        self.assertEqual(len(self.compactions()), 2)
        self.finish_compaction(used=40_000)

    def test_effective_compaction_rearms_for_later_growth(self):
        self.turn(used=THRESHOLD + 10)
        self.finish_compaction()
        self.turn(used=60_000)
        self.turn(used=THRESHOLD + 5)
        self.assertEqual(len(self.compactions()), 2)
        self.finish_compaction()

    def test_rejected_start_backs_off(self):
        original = self.provider.request

        def reject(method, params=None):
            if method == "thread/compact/start":
                raise CoordinationError("rejected")
            return original(method, params)

        with patch.object(self.provider, "request", side_effect=reject) as request, \
                self.assertLogs("agent_coord.codex_app_server", level="WARNING"):
            self.turn(used=THRESHOLD + 10)
            attempts = lambda: sum(call.args[0] == "thread/compact/start" for call in request.call_args_list)
            self.assertEqual(attempts(), 1)
            self.assertNotIn(self.thread, self.sessions.active)
            self.turn(used=THRESHOLD + 30_000)
            self.assertEqual(attempts(), 1)
        self.sessions.submit(self.thread, {"message": "Still works"})
        self.assertIn(self.thread, self.sessions.active)

    def test_failed_compaction_does_not_pause_queue_or_retry(self):
        self.turn(used=THRESHOLD + 10)
        self.sessions.submit(self.thread, {"message": "After failure"}, queued=True)
        self.finish_compaction(status="failed")
        self.wait_for(lambda: self.sessions.queue.list(self.thread) == [], "queued work after a failed compaction")
        self.assertTrue(any(any("After failure" in part.get("text", "") for part in prompt) for prompt in self.prompts()))
        self.assertEqual(len(self.compactions()), 1)

    def test_failed_compaction_survives_a_busy_retry_of_its_completion(self):
        # A busy database retries the whole completion step; the retry must still
        # recognize the failed automatic compaction and leave queued work running.
        self.turn(used=THRESHOLD + 10)
        self.sessions.submit(self.thread, {"message": "After a retry"}, queued=True)
        original, calls = self.sessions._after_completed_turn, []

        def busy_once(thread_id, **options):
            calls.append(options)
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")
            return original(thread_id, **options)

        with patch.object(self.sessions, "_after_completed_turn", side_effect=busy_once), \
                self.assertLogs("agent_coord.browser_persistence", level="WARNING"):
            self.finish_compaction(status="failed")
            self.wait_for(lambda: self.sessions.queue.list(self.thread) == [], "queued work after a retried completion")
        # Other writers can legitimately force additional database retries.
        self.assertGreaterEqual(len(calls), 2)
        self.assertTrue(all(options == {"compacted": True} for options in calls), calls)
        self.assertEqual(sum(any("After a retry" in part.get("text", "") for part in prompt)
                             for prompt in self.prompts()), 1)
        self.assertEqual(len(self.compactions()), 1)

    def test_pending_close_is_not_superseded(self):
        self.sessions.submit(self.thread, {"message": "Work"})
        self.notify(sessionUpdate="available_commands_update", availableCommands=[{"name": "compact"}])
        self.notify(sessionUpdate="usage_update", used=THRESHOLD * 2, size=2_000_000)
        self.notify(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Done"})
        with patch.object(self.sessions, "_close_pending", return_value=True) as pending:
            self.connection.future.set_result({"stopReason": "end_turn"})
            self.settle()
        pending.assert_called_with(self.thread)
        self.assertEqual(self.compactions(), [])
        self.assertNotIn(self.thread, self.sessions.active)

    def test_close_pending_reads_close_requests(self):
        self.assertFalse(self.sessions._close_pending(self.thread))
        self.sessions.submit(self.thread, {"message": "Work"})
        from agent_coord.thread_control import ThreadControl
        ThreadControl(self.store).request_close(self.thread, after_turn=True)
        self.assertTrue(self.sessions._close_pending(self.thread))


if __name__ == "__main__":
    unittest.main()


class RetainedProcessAutoCompactionTests(AutoCompactionCase):
    """A process kept across an uninterrupted backend update still compacts automatically."""
    connection_factory = RetainedACP

    def hand_over(self):
        self.sessions, attached = successor_backend(self.store, self.root, self.thread)
        self.addCleanup(self.sessions.close)
        self.provider = self.sessions.antigravity
        self.assertIs(self.connection, attached)
        return attached

    def test_uncatalogued_cli_process_compacts_above_threshold_without_restart(self):
        self.turn(used=THRESHOLD - 1, advertise=False)
        attached = self.hand_over()
        self.assertEqual(attached.agent_version, "1.5.27")
        self.assertFalse(hasattr(attached, "command_catalog"))
        self.assertIsNone(attached.retained_compaction)
        self.assertFalse(self.provider.auto_compaction_due(self.thread))
        self.notify(sessionUpdate="usage_update", used=THRESHOLD, size=2_000_000)
        self.assertTrue(self.provider.auto_compaction_due(self.thread))
        self.turn(used=THRESHOLD, advertise=False)
        self.assertEqual(len(self.compactions()), 1)
        self.finish_compaction(used=60_000)
        self.assertIs(self.provider.connections[self.thread], attached)
        self.assertFalse(any(method != "session/prompt" for method, _ in attached.calls))

    def test_saved_advertisement_governs_the_retained_process(self):
        self.turn(used=THRESHOLD - 1, advertise=False)
        self.notify(sessionUpdate="available_commands_update", availableCommands=[{"name": "help"}])
        attached = self.hand_over()
        self.assertIs(attached.retained_compaction, False)
        self.turn(used=THRESHOLD * 2, advertise=False)
        self.assertFalse(self.provider.auto_compaction_due(self.thread))
        self.assertEqual(self.compactions(), [])
        self.assertIs(self.provider.connections[self.thread], attached)

