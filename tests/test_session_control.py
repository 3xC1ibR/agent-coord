"""Owner-routed commands against a fake native provider, without model turns."""
import copy
import json
import threading
import time
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch
from test_codex_app_server import BrowserSessions, CoordinationStore, FakeCodex
from agent_coord import supervision
from agent_coord.app_control import AppControl, AppControlWorker
from agent_coord.message_delivery import AGENT_MESSAGE_LABEL, label_automatic_prompt
from agent_coord.session_control import SessionControl
from agent_coord.store import CoordinationError


class InteractiveControlFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.store.register(session_id="ramble", client="codex", cwd=str(self.root))
        self.sessions = BrowserSessions(
            self.store, str(self.root), rpc_factory=FakeCodex
        )
        self.addCleanup(self.sessions.close)
        self.worker = AppControlWorker(self.sessions)
        self.addCleanup(self.worker.close)
        self.control = self.worker.control
        self.interactive = SessionControl(self.store)
        create = self.control.request(
            "create",
            "ramble",
            {
                "cwd": str(self.root),
                "client": "codex",
                "name": "Work",
                "prompt": "Investigate",
                "subscribe": False,
            },
        )
        self.worker.process_once()
        self.tid = self.control.status(create["request_id"])["thread_id"]
        self.command("watch", "watch")

    def command(self, action, key, expected=None, message=None):
        payload = {"action": action}
        if action != "watch":
            payload["expected_turn_id"] = expected
        if action == "submit":
            payload["message"] = message or "Continue"
        self.control.request(
            "session", "ramble", payload, thread_id=self.tid, request_id=key
        )
        self.worker.process_once()
        return self.control.status(key)


class AntigravityInteractiveControlTests(InteractiveControlFixture):
    """The same controller uses the existing ACP owner, never another session."""

    def setUp(self):
        from test_antigravity import AntigravityRPC, RetainedACP, prepare_skills

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        skills = patch("agent_coord.antigravity.prepare_skills",
                       side_effect=lambda store, cwd: prepare_skills(store, cwd, home=self.root))
        skills.start()
        self.addCleanup(skills.stop)
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.store.register(session_id="ramble", client="codex", cwd=str(self.root))
        self.sessions = BrowserSessions(
            self.store, str(self.root), rpc_factory=FakeCodex,
            antigravity_factory=lambda store, callback: AntigravityRPC(
                store, callback, connection_factory=RetainedACP),
        )
        self.addCleanup(self.sessions.close)
        self.worker = AppControlWorker(self.sessions)
        self.addCleanup(self.worker.close)
        self.control = self.worker.control
        self.interactive = SessionControl(self.store)
        create = self.control.request("create", "ramble", {
            "cwd": str(self.root), "client": "antigravity", "name": "Neon work",
            "prompt": "Investigate", "subscribe": False, "interactive": True,
        })
        self.worker.process_once()
        self.tid = self.control.status(create["request_id"])["thread_id"]
        self.connection = self.sessions.antigravity.connections[self.tid]

    def test_watch_and_poll_reuse_native_owner(self):
        native = self.sessions.antigravity.native[self.tid]
        self.assertEqual(self.command("watch", "watch")["status"], "completed")
        self.assertEqual(self.command("watch", "watch")["status"], "completed")
        snapshot = self.interactive.poll("ramble", {self.tid: 0})["snapshots"][0]
        self.assertTrue(snapshot["connected"], snapshot)
        self.assertIsNone(snapshot["active_turn_id"])
        self.assertIs(self.sessions.antigravity.connections[self.tid], self.connection)
        self.assertEqual(self.sessions.antigravity.native[self.tid], native)
        self.assertEqual(sum(method == "session/new" for method, _ in self.connection.calls), 1)

    def test_start_steer_and_replay_use_one_native_turn(self):
        self.assertEqual(self.command("submit", "start")["status"], "completed")
        turn = self.sessions.active[self.tid]
        self.assertEqual(self.command("submit", "steer", turn, "Use yesterday")["status"], "completed")
        prompts = [params for method, params in self.connection.calls if method == "session/prompt"]
        self.assertEqual(len(prompts), 2)
        self.assertTrue(prompts[-1]["prompt"][-1]["text"].endswith(AGENT_MESSAGE_LABEL))
        self.command("submit", "steer", turn, "Use yesterday")
        self.assertEqual(sum(method == "session/prompt" for method, _ in self.connection.calls), 2)
        self.assertEqual(self.sessions.active[self.tid], turn)
        self.assertEqual(len(self.sessions.antigravity._history(self.tid)["turns"]), 1)

    def test_completed_public_reply_is_journaled_once(self):
        self.command("watch", "watch")
        self.command("submit", "start")
        for kind, text in (("agent_thought_chunk", "private reasoning"),
                           ("agent_message_chunk", "[say]Ready to discuss it.[/say]")):
            self.connection.callback({"method": "session/update", "params": {
                "sessionId": self.sessions.antigravity.native[self.tid],
                "update": {"sessionUpdate": kind, "content": {"type": "text", "text": text}},
            }})
        self.connection.future.set_result({"stopReason": "end_turn"})
        self.assertTrue(self.sessions.persistence.flush())
        result = self.interactive.poll("ramble", {self.tid: 0})["snapshots"][0]
        messages = [event for event in result["events"] if event["kind"] == "message"]
        self.assertEqual([event["text"] for event in messages], ["[say]Ready to discuss it.[/say]"])
        self.assertEqual(self.interactive.snapshot("ramble", self.tid, result["cursor"])["events"], [])

    def test_stale_commands_and_other_callers_cannot_retarget(self):
        self.command("submit", "start")
        turn = self.sessions.active[self.tid]
        self.assertEqual(self.command("submit", "stale", "older")["status"], "failed")
        self.assertEqual(self.command("interrupt", "stale-stop", "older")["status"], "failed")
        self.assertEqual(self.sessions.active[self.tid], turn)
        self.assertEqual(sum(method == "session/prompt" for method, _ in self.connection.calls), 1)
        self.assertEqual(self.connection.writes, [])
        self.store.register(session_id="other", client="codex", cwd=str(self.root))
        with self.assertRaises(CoordinationError):
            self.control.request("session", "other", {"action": "watch"}, thread_id=self.tid)
        with self.assertRaises(CoordinationError):
            self.interactive.snapshot("other", self.tid)

    def test_stop_interrupts_exact_turn_once_and_retains_receipt(self):
        self.command("submit", "start")
        turn = self.sessions.active[self.tid]
        receipt = self.command("interrupt", "stop", turn)
        self.assertEqual(receipt["status"], "completed", receipt)
        self.assertNotIn(self.tid, self.sessions.active)
        self.assertEqual(self.command("interrupt", "stop", turn), receipt)
        self.assertEqual([item["method"] for item in self.connection.writes], ["session/cancel"])
        from agent_coord.session_control import supervisor_interrupted
        self.assertTrue(supervisor_interrupted(self.store, self.tid, turn))


class InteractiveControlTests(InteractiveControlFixture):
    def test_start_then_steer_exact_turn_and_replay_same_command(self):
        first = self.command("submit", "start")
        self.assertEqual(first["status"], "completed", first)
        turn = self.sessions.active[self.tid]
        second = self.command("submit", "steer", turn, "Use yesterday")
        self.assertEqual(second["status"], "completed", second)
        calls = len([m for m, p in self.sessions.rpc.calls if m == "turn/steer"])
        self.command("submit", "steer", turn, "Use yesterday")
        self.assertEqual(
            len([m for m, p in self.sessions.rpc.calls if m == "turn/steer"]), calls
        )
        self.assertEqual(len(self.sessions.rpc.threads[self.tid]["turns"]), 1)

    def test_supervisor_submissions_are_labeled_as_agent_messages(self):
        self.assertEqual(self.command("submit", "label", message="Check progress")["status"], "completed")
        start = [p for m, p in self.sessions.rpc.calls if m == "turn/start"][-1]
        text = start["input"][-1]["text"]
        self.assertTrue(text.startswith("Check progress"))
        self.assertTrue(text.endswith("\n\n" + AGENT_MESSAGE_LABEL))
        self.assertEqual(label_automatic_prompt(text, AGENT_MESSAGE_LABEL), text)

    def test_stale_command_never_targets_newer_turn(self):
        self.command("submit", "start")
        turn = self.sessions.active[self.tid]
        result = self.command("submit", "stale", "older")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(self.sessions.active[self.tid], turn)
        self.assertFalse(any(m == "turn/steer" for m, p in self.sessions.rpc.calls))
        self.assertEqual(
            self.command("interrupt", "bad-stop", "older")["status"], "failed"
        )

    def test_stop_idle_pauses_initial_wake_and_active_stop_targets_exact_turn(self):
        self.assertEqual(self.command("interrupt", "idle-stop")["status"], "completed")
        self.command("submit", "resume")
        turn = self.sessions.active[self.tid]
        self.assertEqual(self.command("interrupt", "stop", turn)["status"], "completed")
        self.assertNotIn(self.tid, self.sessions.active)
        call = [p for m, p in self.sessions.rpc.calls if m == "turn/interrupt"][-1]
        self.assertEqual(call["turnId"], turn)

    def test_only_completed_public_output_is_journaled_and_replayed(self):
        self.command("submit", "start")
        turn = self.sessions.active[self.tid]
        base = {"threadId": self.tid, "turnId": turn}
        for method, item in [
            ("item/started", {"id": "a", "type": "agentMessage", "text": "partial"}),
            (
                "item/completed",
                {"id": "secret", "type": "reasoning", "text": "private"},
            ),
            (
                "item/completed",
                {
                    "id": "tool",
                    "type": "commandExecution",
                    "aggregatedOutput": "secret log",
                },
            ),
            (
                "item/completed",
                {
                    "id": "a",
                    "type": "agentMessage",
                    "phase": "commentary",
                    "text": "[say]A finding[/say]",
                },
            ),
        ]:
            self.sessions._event({"method": method, "params": {**base, "item": item}})
        self.assertTrue(self.sessions.persistence.flush())
        result = self.interactive.snapshot("ramble", self.tid)
        messages = [e for e in result["events"] if e["kind"] == "message"]
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["text"], "[say]A finding[/say]")
        after = result["cursor"]
        self.assertEqual(
            SessionControl(self.store).snapshot("ramble", self.tid, after)["events"], []
        )
        self.assertEqual(len(self.sessions.rpc.threads[self.tid]["turns"]), 1)

    def test_unrelated_caller_cannot_control_or_observe(self):
        self.store.register(session_id="other", client="codex", cwd=str(self.root))
        with self.assertRaises(CoordinationError):
            self.interactive.snapshot("other", self.tid)
        with self.assertRaises(CoordinationError):
            self.control.request(
                "session", "other", {"action": "watch"}, thread_id=self.tid
            )

    def test_recent_failed_refresh_is_disconnected(self):
        with self.store._connection() as conn:
            conn.execute(
                "UPDATE interactive_bindings SET snapshot_json=?,refreshed_at=? WHERE thread_id=?",
                ('{"status":"disconnected"}', self.store.clock(), self.tid),
            )
        self.assertFalse(self.interactive.snapshot("ramble", self.tid)["connected"])

    def test_failed_provider_submission_is_uncertain_and_never_retried(self):
        self.sessions.rpc.fail_turn = True
        result = self.command("submit", "failed")
        self.assertEqual(result["status"], "uncertain")
        count = len([m for m, p in self.sessions.rpc.calls if m == "turn/start"])
        self.command("submit", "failed")
        self.assertEqual(
            len([m for m, p in self.sessions.rpc.calls if m == "turn/start"]), count
        )

    def test_session_queue_is_invisible_to_old_runtime(self):
        request = self.control.request(
            "session",
            "ramble",
            {"action": "submit", "expected_turn_id": None, "message": "hello"},
            thread_id=self.tid,
            request_id="pending",
        )
        self.assertEqual(request["status"], "queued")
        with self.store._connection() as conn:
            self.assertFalse(
                conn.execute(
                    "SELECT 1 FROM app_control_requests WHERE request_id='pending' AND status='queued'"
                ).fetchone()
            )
        self.assertEqual(self.control.cancel("pending")["status"], "cancelled")

    def test_explicit_adoption_is_required_and_cannot_steal_bound_owner(self):
        self.store.register(session_id="other", client="codex", cwd=str(self.root))
        payload = {"action": "watch", "adopt": True}
        self.control.request(
            "session", "other", payload, thread_id=self.tid, request_id="steal"
        )
        self.worker.process_once()
        self.assertEqual(self.control.status("steal")["status"], "failed")
        created = self.sessions.create(
            {"cwd": str(self.root), "client": "codex", "name": "Existing"}
        )
        target = created["session"]["thread_id"]
        self.control.request(
            "session", "ramble", payload, thread_id=target, request_id="adopt"
        )
        self.worker.process_once()
        self.assertEqual(self.control.status("adopt")["status"], "completed")
        self.assertEqual(
            self.interactive.snapshot("ramble", target)["thread_id"], target
        )

    def test_supervision_transfer_moves_interactive_control_to_successor(self):
        self.store.register(session_id="successor", client="codex", cwd=str(self.root))
        with self.store._connection() as db:
            db.execute("UPDATE messages SET delivered_at = 1 WHERE recipient_session_id = ?", (self.tid,))
        self.store.touch(self.tid, turn_active=False)
        with self.assertRaisesRegex(CoordinationError, "Another interactive controller"):
            self.interactive.authorize("successor", self.tid)
        supervision.transfer(self.store, requester="ramble", from_session="ramble", to_session="successor",
                             thread_ids=[self.tid], request_id="adopt-work", reason="Replace lead",
                             workspace=str(self.root))
        with self.assertRaisesRegex(CoordinationError, "current supervisor"):
            self.interactive.authorize("ramble", self.tid)
        self.interactive.bind("successor", self.tid)
        self.assertEqual(self.interactive.snapshot("successor", self.tid)["thread_id"], self.tid)
        with self.assertRaisesRegex(CoordinationError, "Another interactive controller"):
            self.interactive.authorize("ramble", self.tid)

    def test_interactive_creation_binds_before_initial_wake(self):
        receipt = self.control.request(
            "create",
            "ramble",
            {
                "cwd": str(self.root),
                "client": "codex",
                "name": "Interactive",
                "prompt": "Start",
                "subscribe": False,
                "interactive": True,
            },
        )
        self.worker.process_once()
        tid = self.control.status(receipt["request_id"])["thread_id"]
        snapshot = self.interactive.snapshot("ramble", tid)
        self.assertEqual(snapshot["thread_id"], tid)
        self.interactive.observe(
            "item/completed",
            {
                "threadId": tid,
                "turnId": "first",
                "item": {
                    "id": "first",
                    "type": "agentMessage",
                    "text": "[say]Starting[/say]",
                },
            },
        )
        self.assertEqual(len(self.interactive.snapshot("ramble", tid)["events"]), 1)

    def test_refresh_uses_snapshot_for_loaded_codex_thread_without_polling_thread_read(self):
        self.sessions.read(self.tid)
        self.interactive.refresh(self.sessions)
        initial_reads = len([m for m, _ in self.sessions.rpc.calls if m == "thread/read"])
        observe_calls = []
        original_observe = self.interactive.observe

        def counted_observe(*args, **kwargs):
            observe_calls.append((args, kwargs))
            return original_observe(*args, **kwargs)

        self.interactive.observe = counted_observe
        for _ in range(5):
            self.interactive.refresh(self.sessions)
        after_reads = len([m for m, _ in self.sessions.rpc.calls if m == "thread/read"])
        self.assertEqual(after_reads, initial_reads)
        self.assertEqual(observe_calls, [])

        # Ended/unloaded watched threads must also avoid repeated live thread/read RPCs.
        with self.sessions.lock:
            self.sessions.loaded.discard(self.tid)
            self.sessions.histories.pop(self.tid, None)
        with self.store._connection() as db:
            db.execute("UPDATE sessions SET ended_at=? WHERE session_id=?", (self.store.clock() - 60, self.tid))
            db.execute("UPDATE interactive_bindings SET refreshed_at=? WHERE thread_id=?", (self.store.clock() - 5, self.tid))
        for _ in range(5):
            with self.store._connection() as db:
                db.execute("UPDATE interactive_bindings SET refreshed_at=? WHERE thread_id=?", (self.store.clock() - 5, self.tid))
            self.interactive.refresh(self.sessions)
        ended_reads = len([m for m, _ in self.sessions.rpc.calls if m == "thread/read"])
        self.assertEqual(ended_reads, initial_reads)


class ObservationCostTests(InteractiveControlFixture):
    """Watched conversations must not cost a read per second once nothing can change."""

    def _end_and_unload(self, ended_ago=60):
        # History is saved asynchronously. An observation made before the save completes
        # correctly reports the history as unavailable and is repeated, so these tests
        # unload the thread only after its history has been saved.
        self.assertTrue(self.sessions.persistence.flush())
        with self.sessions.lock:
            self.sessions.loaded.discard(self.tid)
            self.sessions.histories.pop(self.tid, None)
        with self.store._connection() as db:
            db.execute("UPDATE sessions SET ended_at=? WHERE session_id=?", (self.store.clock() - ended_ago, self.tid))

    def _counted_reads(self):
        reads = []
        original = self.sessions.read

        def counted(*args, **kwargs):
            reads.append((args, kwargs))
            return original(*args, **kwargs)

        self.sessions.read = counted
        return reads

    def _age_binding(self, seconds):
        with self.store._connection() as db:
            db.execute("UPDATE interactive_bindings SET refreshed_at=refreshed_at-?, touched_at=? WHERE thread_id=?",
                       (seconds, self.store.clock(), self.tid))

    def test_settled_ended_thread_is_read_once_and_stays_connected(self):
        self._end_and_unload()
        reads = self._counted_reads()
        with self.store._connection() as db:
            db.execute("UPDATE interactive_bindings SET refreshed_at=?, touched_at=? WHERE thread_id=?",
                       (self.store.clock() - 120, self.store.clock(), self.tid))
        self.interactive.refresh(self.sessions)
        self.assertEqual(len(reads), 1)
        for _ in range(10):
            # Older than the refresh interval, and long after the thread ended.
            with self.store._connection() as db:
                db.execute("UPDATE interactive_bindings SET refreshed_at=?, touched_at=? WHERE thread_id=?",
                           (self.store.clock() - 50, self.store.clock(), self.tid))
            self.interactive.refresh(self.sessions)
        self.assertEqual(len(reads), 1, "A settled ended thread must not be re-read")
        snapshot = self.interactive.snapshot("ramble", self.tid)
        self.assertTrue(snapshot["ended"])
        self.assertTrue(snapshot["connected"])

    def test_observation_never_resumes_an_ended_thread(self):
        self._end_and_unload()
        with self.store._connection() as db:
            db.execute("UPDATE interactive_bindings SET refreshed_at=NULL, snapshot_json=NULL, touched_at=? WHERE thread_id=?",
                       (self.store.clock(), self.tid))
        resumes = len([m for m, _ in self.sessions.rpc.calls if m == "thread/resume"])
        self.interactive.refresh(self.sessions)
        self.assertEqual(len([m for m, _ in self.sessions.rpc.calls if m == "thread/resume"]), resumes)
        with self.sessions.lock:
            self.assertNotIn(self.tid, self.sessions.loaded)

    def test_disconnected_observation_retries_at_bounded_cadence(self):
        reads = self._counted_reads()
        with self.store._connection() as db:
            db.execute("UPDATE interactive_bindings SET snapshot_json=?, refreshed_at=?, touched_at=? WHERE thread_id=?",
                       ('{"status":"disconnected"}', self.store.clock() - 2, self.store.clock(), self.tid))
        for _ in range(5):
            self.interactive.refresh(self.sessions)
        self.assertEqual(reads, [])
        self._age_binding(30)
        self.interactive.refresh(self.sessions)
        self.assertEqual(len(reads), 1)

    def test_snapshots_renew_the_observation_lease_without_writing_each_call(self):
        def touched():
            with self.store._connection() as db:
                return db.execute("SELECT touched_at FROM interactive_bindings WHERE thread_id=?", (self.tid,)).fetchone()[0]

        with self.store._connection() as db:
            db.execute("UPDATE interactive_bindings SET touched_at=? WHERE thread_id=?", (self.store.clock() - 5, self.tid))
        before = touched()
        for _ in range(5):
            self.interactive.snapshot("ramble", self.tid)
        self.assertEqual(touched(), before)
        with self.store._connection() as db:
            db.execute("UPDATE interactive_bindings SET touched_at=? WHERE thread_id=?", (self.store.clock() - 60, self.tid))
        self.interactive.snapshot("ramble", self.tid)
        self.assertGreater(touched(), self.store.clock() - 5)

    def test_ended_thread_with_running_snapshot_is_not_settled(self):
        self._end_and_unload()
        reads = self._counted_reads()
        for status, extra in (("running", ', "active_turn_id": "t9"'), ("idle", ', "pending_questions": 1')):
            with self.subTest(status=status):
                with self.store._connection() as db:
                    db.execute("UPDATE interactive_bindings SET snapshot_json=?, refreshed_at=?, touched_at=? WHERE thread_id=?",
                               ('{"status": "%s"%s}' % (status, extra), self.store.clock() - 50, self.store.clock(), self.tid))
                before = len(reads)
                self.interactive.refresh(self.sessions)
                self.assertEqual(len(reads), before + 1, "A non-terminal snapshot must keep being observed")

    def test_lease_admits_touches_up_to_the_persistence_interval(self):
        from agent_coord.session_control import OBSERVATION_LEASE_SECONDS, TOUCH_INTERVAL_SECONDS
        reads = self._counted_reads()
        for age, observed in ((OBSERVATION_LEASE_SECONDS + TOUCH_INTERVAL_SECONDS - 5, True),
                              (OBSERVATION_LEASE_SECONDS + TOUCH_INTERVAL_SECONDS + 5, False)):
            with self.subTest(age=age):
                with self.store._connection() as db:
                    db.execute("UPDATE interactive_bindings SET refreshed_at=?, touched_at=? WHERE thread_id=?",
                               (self.store.clock() - 30, self.store.clock() - age, self.tid))
                before = len(reads)
                self.interactive.refresh(self.sessions)
                self.assertEqual(len(reads) - before, 1 if observed else 0)

    def test_ended_thread_without_saved_history_is_retried_until_history_is_read(self):
        self._end_and_unload()
        with self.store._connection() as db:
            db.execute("UPDATE interactive_bindings SET refreshed_at=NULL, snapshot_json=NULL, touched_at=? WHERE thread_id=?",
                       (self.store.clock(), self.tid))
        answers = iter([
            {"thread": {"id": self.tid, "turns": [], "historyUnavailable": True}},
            {"thread": {"id": self.tid, "turns": [{"id": "saved", "status": "completed", "items": [
                {"id": "answer", "type": "agentMessage", "text": "Done", "phase": "final_answer"}]}]}},
        ])
        reads = []

        def read(thread, **kwargs):
            reads.append(kwargs)
            return next(answers)

        self.sessions.read = read
        resumes = len([m for m, _ in self.sessions.rpc.calls if m == "thread/resume"])
        self.interactive.refresh(self.sessions)
        first = self.interactive.snapshot("ramble", self.tid)
        self.assertIs(first["history_available"], False)
        self.assertIsNone(first["active_turn_id"])
        self.assertIsNone(first["last_turn_id"], "No turn is invented without saved history")
        self._age_binding(20)  # Past the retry interval and the settling delay.
        self.interactive.refresh(self.sessions)
        self.assertEqual(len(reads), 2, "An observation without history must not settle")
        second = self.interactive.snapshot("ramble", self.tid, first["cursor"])
        self.assertEqual(second["last_turn_id"], "saved")
        self.assertEqual(second["status"], "completed")
        self.assertIs(second["history_available"], True)
        self.assertEqual([e["turn_id"] for e in second["events"] if e["kind"] == "turn_completed"], ["saved"])
        self.assertNotEqual(second["state"], first["state"])
        self.assertEqual(len([m for m, _ in self.sessions.rpc.calls if m == "thread/resume"]), resumes)

    def test_resumed_thread_is_observed_at_once_despite_unavailable_history(self):
        self._end_and_unload()
        with self.store._connection() as db:
            db.execute("UPDATE interactive_bindings SET snapshot_json=?, refreshed_at=?, touched_at=? WHERE thread_id=?",
                       ('{"status": "idle", "active_turn_id": null, "last_turn_id": null, "history_available": false}',
                        self.store.clock() - 3, self.store.clock(), self.tid))
        reads = self._counted_reads()
        self.interactive.refresh(self.sessions)
        self.assertEqual(reads, [], "A still ended thread keeps the retry interval")
        with self.store._connection() as db:
            db.execute("UPDATE sessions SET ended_at=NULL WHERE session_id=?", (self.tid,))
        with self.sessions.lock:
            self.sessions.loaded.add(self.tid)
        self.interactive.refresh(self.sessions)
        self.assertEqual(len(reads), 1, "A resumed thread's active turn must be read now")

    def test_observation_saved_before_availability_was_recorded_is_verified_once(self):
        # A row written by the earlier refresh: idle, no turn, no availability field.
        self._end_and_unload()
        with self.store._connection() as db:
            db.execute("UPDATE interactive_bindings SET snapshot_json=?, refreshed_at=?, touched_at=? WHERE thread_id=?",
                       ('{"active_turn_id": null, "status": "idle", "pending_questions": 0, "last_turn_id": null, "error": null}',
                        self.store.clock() - 30, self.store.clock(), self.tid))
        reads = self._counted_reads()
        self.interactive.refresh(self.sessions)
        self.assertEqual(len(reads), 1, "An unversioned observation must be read again")
        self.assertIs(self.interactive.snapshot("ramble", self.tid)["history_available"], True)
        self._age_binding(30)
        self.interactive.refresh(self.sessions)
        self.assertEqual(len(reads), 1, "A verified terminal observation then settles")

    def test_unreadable_saved_state_is_replaced_not_fatal(self):
        with self.store._connection() as db:
            db.execute("UPDATE interactive_bindings SET snapshot_json='{not json', refreshed_at=?, touched_at=? WHERE thread_id=?",
                       (self.store.clock() - 30, self.store.clock(), self.tid))
        self.assertEqual(self.interactive.snapshot("ramble", self.tid)["status"], "connecting")
        poll = self.interactive.poll("ramble", {self.tid: 0})
        self.assertNotIn("failed", poll["snapshots"][0])
        self.interactive.refresh(self.sessions)
        with self.store._connection() as db:
            saved = db.execute("SELECT snapshot_json FROM interactive_bindings WHERE thread_id=?", (self.tid,)).fetchone()[0]
        self.assertIsInstance(json.loads(saved), dict)

    def test_resumed_thread_is_observed_again(self):
        self._end_and_unload()
        with self.store._connection() as db:
            db.execute("UPDATE interactive_bindings SET refreshed_at=?, touched_at=? WHERE thread_id=?",
                       (self.store.clock() - 1.5, self.store.clock(), self.tid))
            db.execute("UPDATE sessions SET ended_at=NULL WHERE session_id=?", (self.tid,))
        self.sessions.read(self.tid)
        reads = self._counted_reads()
        self.interactive.refresh(self.sessions)
        self.assertEqual(len(reads), 1)
        self.assertFalse(self.interactive.snapshot("ramble", self.tid)["ended"])


class PollTests(InteractiveControlFixture):
    def test_poll_returns_snapshots_in_cursor_order_and_isolates_errors(self):
        result = self.interactive.poll("ramble", {"missing-thread": 0, self.tid: 0})
        first, second = result["snapshots"]
        self.assertEqual(first["thread_id"], "missing-thread")
        self.assertTrue(first["failed"])
        self.assertIn("error", first)
        self.assertEqual(second["thread_id"], self.tid)
        self.assertNotIn("failed", second)

    def test_poll_rejects_invalid_requests(self):
        for cursors, wait in (({}, 0), ({self.tid: 0}, 31), ({self.tid: 0}, -1), ({self.tid: -1}, 0)):
            with self.subTest(cursors=cursors, wait=wait):
                with self.assertRaises(CoordinationError):
                    self.interactive.poll("ramble", cursors, wait)

    def test_poll_waits_until_timeout_without_change(self):
        cursor = self.interactive.snapshot("ramble", self.tid)["cursor"]
        started = time.monotonic()
        result = self.interactive.poll("ramble", {self.tid: cursor}, 0.6)
        self.assertGreaterEqual(time.monotonic() - started, 0.55)
        self.assertEqual(result["snapshots"][0]["events"], [])

    def test_poll_returns_early_on_new_event(self):
        cursor = self.interactive.snapshot("ramble", self.tid)["cursor"]
        appender = threading.Timer(0.3, lambda: SessionControl(self.store).append(
            self.tid, "late:completed", {"kind": "turn_completed", "turn_id": "late", "status": "completed"}))
        appender.start()
        self.addCleanup(appender.cancel)
        started = time.monotonic()
        result = self.interactive.poll("ramble", {self.tid: cursor}, 10)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual([e["turn_id"] for e in result["snapshots"][0]["events"]], ["late"])

    def test_poll_returns_early_on_state_change(self):
        cursor = self.interactive.snapshot("ramble", self.tid)["cursor"]

        def change():
            with self.store._connection() as db:
                db.execute("UPDATE interactive_bindings SET snapshot_json=? WHERE thread_id=?",
                           ('{"status":"running","active_turn_id":"t2"}', self.tid))

        changer = threading.Timer(0.3, change)
        changer.start()
        self.addCleanup(changer.cancel)
        started = time.monotonic()
        result = self.interactive.poll("ramble", {self.tid: cursor}, 10)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(result["snapshots"][0]["active_turn_id"], "t2")


    def test_poll_reports_current_freshness_when_snapshot_expires_during_wait(self):
        from agent_coord.session_control import FRESH_SNAPSHOT_SECONDS
        with self.store._connection() as db:
            db.execute("UPDATE interactive_bindings SET snapshot_json=?, refreshed_at=?, touched_at=? WHERE thread_id=?",
                       ('{"status":"idle"}', self.store.clock() - FRESH_SNAPSHOT_SECONDS + 0.4,
                        self.store.clock(), self.tid))
        cursor = self.interactive.snapshot("ramble", self.tid)["cursor"]
        self.assertTrue(self.interactive.snapshot("ramble", self.tid)["connected"])
        result = self.interactive.poll("ramble", {self.tid: cursor}, 1.5)
        self.assertFalse(result["snapshots"][0]["connected"], "The returned snapshot must not be stale")

    def test_poll_detects_event_written_before_the_wait_begins(self):
        cursor = self.interactive.snapshot("ramble", self.tid)["cursor"]
        original = self.interactive.snapshot
        appended = []

        def snapshot_then_append(*args, **kwargs):
            result = original(*args, **kwargs)
            if not appended:
                appended.append(True)
                SessionControl(self.store).append(
                    self.tid, "race:completed", {"kind": "turn_completed", "turn_id": "race", "status": "completed"})
            return result

        self.interactive.snapshot = snapshot_then_append
        started = time.monotonic()
        result = self.interactive.poll("ramble", {self.tid: cursor}, 10)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual([e["turn_id"] for e in result["snapshots"][0]["events"]], ["race"])


    def test_poll_returns_at_once_when_state_changed_since_the_callers_marker(self):
        first = self.interactive.poll("ramble", {self.tid: 0})["snapshots"][0]
        with self.store._connection() as db:
            db.execute("UPDATE interactive_bindings SET snapshot_json=?, refreshed_at=? WHERE thread_id=?",
                       ('{"status":"waiting_user","pending_questions":1}', self.store.clock(), self.tid))
        started = time.monotonic()
        result = self.interactive.poll("ramble", {self.tid: first["cursor"]}, 10, {self.tid: first["state"]})
        self.assertLess(time.monotonic() - started, 2, "A change between polls must not wait")
        self.assertEqual(result["snapshots"][0]["status"], "waiting_user")
        current = result["snapshots"][0]
        started = time.monotonic()
        self.interactive.poll("ramble", {self.tid: current["cursor"]}, 0.6, {self.tid: current["state"]})
        self.assertGreaterEqual(time.monotonic() - started, 0.55, "An unchanged state still waits")
        with self.assertRaises(CoordinationError):
            self.interactive.poll("ramble", {self.tid: 0}, 0, {"other": current["state"]})


class PollCommandLineTests(InteractiveControlFixture):
    def cli(self, *args, expected=0):
        import json
        import os
        import subprocess
        import sys
        scripts = Path(__file__).resolve().parents[1] / "plugins" / "agent-coord" / "scripts"
        result = subprocess.run(
            [sys.executable, str(scripts / "agent-coord"), "--db", str(self.store.database_path), *args],
            env=dict(os.environ, AGENT_COORD_SESSION_ID="ramble"), cwd=self.root,
            capture_output=True, text=True, timeout=30)
        if expected:
            self.assertNotEqual(result.returncode, 0, result.stdout)
        else:
            self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout if expected == 0 else result.stderr)

    def test_poll_command_reads_several_cursors_in_one_process(self):
        result = self.cli("session-control", "poll", "--cursor", self.tid + ":0", "--cursor", "absent")
        self.assertEqual([s["thread_id"] for s in result["snapshots"]], [self.tid, "absent"])
        self.assertTrue(result["snapshots"][1]["failed"])

    def test_poll_command_accepts_a_state_marker(self):
        first = self.cli("session-control", "poll", "--cursor", self.tid + ":0")["snapshots"][0]
        again = self.cli("session-control", "poll", "--cursor", f"{self.tid}:{first['cursor']}:{first['state']}")
        self.assertEqual(again["snapshots"][0]["state"], first["state"])

    def test_poll_command_waits_and_wakes_on_a_state_change(self):
        first = self.cli("session-control", "poll", "--cursor", self.tid + ":0")["snapshots"][0]
        cursor = f"{self.tid}:{first['cursor']}:{first['state']}"
        started = time.monotonic()
        self.cli("session-control", "poll", "--wait", "1", "--cursor", cursor)
        self.assertGreaterEqual(time.monotonic() - started, 0.95, "An unchanged conversation holds the wait")

        def change():
            with self.store._connection() as db:
                db.execute("UPDATE interactive_bindings SET snapshot_json=?, refreshed_at=? WHERE thread_id=?",
                           ('{"status":"waiting_user","pending_questions":1,"history_available":true}',
                            self.store.clock(), self.tid))

        changer = threading.Timer(1.0, change)
        changer.start()
        self.addCleanup(changer.cancel)
        started = time.monotonic()
        result = self.cli("session-control", "poll", "--wait", "20", "--cursor", cursor)
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual(result["snapshots"][0]["status"], "waiting_user")

    def test_poll_markers_reveal_nothing_for_another_controller(self):
        from agent_coord.session_control import UNAVAILABLE_MARKER, poll_markers
        own = poll_markers(self.store, "ramble", [self.tid])
        self.assertNotEqual(own[self.tid], UNAVAILABLE_MARKER)
        self.assertEqual(poll_markers(self.store, "stranger", [self.tid]), {self.tid: UNAVAILABLE_MARKER})
        with self.store._connection() as db:
            db.execute("UPDATE interactive_bindings SET snapshot_json='{\"status\":\"running\"}' WHERE thread_id=?", (self.tid,))
        self.assertNotEqual(poll_markers(self.store, "ramble", [self.tid]), own)
        self.assertEqual(poll_markers(self.store, "stranger", [self.tid]), {self.tid: UNAVAILABLE_MARKER})
        with self.assertRaises(CoordinationError):
            poll_markers(self.store, None, [self.tid])

    def test_poll_markers_follow_the_snapshot_rule_after_a_supervision_transfer(self):
        from agent_coord.session_control import UNAVAILABLE_MARKER, poll_markers
        self.store.register(session_id="successor", client="codex", cwd=str(self.root))
        with self.store._connection() as db:
            db.execute("UPDATE messages SET delivered_at = 1 WHERE recipient_session_id = ?", (self.tid,))
        self.store.touch(self.tid, turn_active=False)
        supervision.transfer(self.store, requester="ramble", from_session="ramble", to_session="successor",
                             thread_ids=[self.tid], request_id="adopt-work", reason="Replace lead",
                             workspace=str(self.root))
        # The retired controller still matches the stored binding until the successor binds.
        with self.assertRaises(CoordinationError):
            self.interactive.snapshot("ramble", self.tid)
        self.assertEqual(poll_markers(self.store, "ramble", [self.tid]), {self.tid: UNAVAILABLE_MARKER})

    def test_poll_markers_read_authorization_and_activity_from_one_state(self):
        import sqlite3
        from unittest.mock import patch
        from agent_coord import session_control
        from agent_coord.session_control import poll_markers
        before = poll_markers(self.store, "ramble", [self.tid])
        original = supervision.retired_supervisor

        def concurrent_activity(db, sender, thread):
            retired = original(db, sender, thread)
            # Another connection commits new activity after the authorization check.
            writer = sqlite3.connect(self.store.database_path, timeout=5)
            with writer:
                writer.execute("UPDATE interactive_bindings SET snapshot_json='{\"status\":\"running\"}' WHERE thread_id=?",
                               (self.tid,))
            writer.close()
            return retired

        with patch.object(session_control.supervision, "retired_supervisor", side_effect=concurrent_activity):
            during = poll_markers(self.store, "ramble", [self.tid])
        self.assertEqual(during, before, "The digest reflects the state that was authorized")
        self.assertNotEqual(poll_markers(self.store, "ramble", [self.tid]), before)

    def test_poll_markers_are_a_query_on_a_read_only_database(self):
        from agent_coord.session_control import UNAVAILABLE_MARKER, poll_markers
        reader = CoordinationStore(self.store.database_path, read_only=True)
        markers = [poll_markers(reader, "ramble", [self.tid]) for _ in range(5)]
        self.assertEqual(len({json.dumps(m) for m in markers}), 1)
        fresh = CoordinationStore(self.root / "fresh.sqlite3")
        fresh_reader = CoordinationStore(self.root / "fresh.sqlite3", read_only=True)
        self.assertEqual(poll_markers(fresh_reader, "ramble", ["absent"]), {"absent": UNAVAILABLE_MARKER})
        self.assertIsNotNone(fresh)

    def test_poll_command_rejects_malformed_cursors(self):
        for args in (("--cursor", self.tid + ":x"), ("--cursor", self.tid, "--cursor", self.tid),
                     ("--cursor", self.tid + "::0123456789abcdef"), ("--cursor", self.tid + ":0:short"),
                     ("--thread", self.tid, "--cursor", self.tid), ()):
            with self.subTest(args=args):
                self.assertIn("error", self.cli("session-control", "poll", *args, expected=1))
        self.assertIn("error", self.cli("session-control", "snapshot", "--cursor", self.tid, expected=1))
