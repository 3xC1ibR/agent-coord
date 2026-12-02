"""Exercise automatic wakes through the same provider, CLI and receipt paths as the app."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import uuid
from unittest.mock import patch

from test_antigravity import FakeACP
from test_browser_providers import claude_factory
from test_codex_app_server import BrowserSessions, CoordinationStore, FakeCodex
from agent_coord import stall_notifications
from agent_coord.antigravity import AntigravityRPC


CLI = Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts/agent-coord"


class SilentCompletionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.now = 1800000000.0
        self.store = CoordinationStore(self.root / "state.sqlite3", clock=lambda: self.now)
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex,
            claude_factory=claude_factory, antigravity_factory=lambda store, callback:
                AntigravityRPC(store, callback, connection_factory=FakeACP))
        self.addCleanup(self.sessions.close)

    def create(self, provider="codex"):
        return self.sessions.create({"client": provider, "cwd": str(self.root)})["session"]["thread_id"]

    def schedule(self, thread):
        item = self.sessions.schedules.create({"id": str(uuid.uuid4()), "target_thread_id": thread,
            "message": "Check for changes.", "run_at": self.now + 60, "timezone": "America/Chicago"})
        self.now = item["run_at"]
        self.sessions.schedules.process_once()
        self.flush(thread)

    def wake(self, thread):
        sender = self.create()
        self.store.send_message(sender_session_id=sender, recipient_session_id=thread, body="Check for changes.")
        self.sessions.inbox_wake.process_once()
        self.flush(thread)

    def flush(self, thread):
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=thread))

    def finish(self, thread, provider="codex", status="completed"):
        self.now += 1
        if provider == "codex":
            turn = self.sessions.rpc.threads[thread]["turns"][-1]
            turn["status"] = status
            self.sessions._event({"method": "turn/completed", "params": {"threadId": thread, "turn": turn}})
        elif provider == "claude":
            self.sessions.claude.connections[thread].callback({"type": "result", "subtype": "success"})
        else:
            connection = self.sessions.antigravity.connections[thread]
            connection.callback({"method": "session/update", "params": {"sessionId": self.sessions.antigravity.native[thread],
                "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Checked."}}}})
            connection.future.set_result({"stopReason": "end_turn"})
        self.flush(thread)
        return self.sessions.work_thread(thread)["turn_completion"]["id"]

    def cli(self, thread, *options, identity="AGENT_COORD_SESSION_ID", success=True):
        env = {k: v for k, v in os.environ.items() if k not in {"AGENT_COORD_SESSION_ID", "CODEX_THREAD_ID"}}
        if identity:
            env[identity] = thread
        run = subprocess.run([str(CLI), "--db", str(self.store.database_path), "turn", "silent", *options],
                             env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(run.returncode == 0, success, (run.stdout, run.stderr))
        return json.loads(run.stdout if success else run.stderr)

    def assert_receipts(self, thread, *, unread, unhandled, attention, sessions=None):
        sessions = sessions or self.sessions
        for row in (sessions.work_thread(thread), next(t for t in sessions.list_work_threads() if t["thread_id"] == thread)):
            self.assertEqual((row["unread"], row["unread_result"], row["unhandled_response"], row["needs_attention"]),
                             (unread, unread, unhandled, attention), row)

    def test_scheduled_and_message_wakes_across_hosted_providers(self):
        with patch.object(Path, "home", return_value=self.root):
            for provider in ("codex", "claude", "antigravity"):
                for wake in (self.schedule, self.wake):
                    with self.subTest(provider=provider, wake=wake.__name__):
                        thread = self.create(provider)
                        wake(thread)
                        key = self.store.threads.get(thread)["turn_key"]
                        receipt = self.cli(thread, identity="CODEX_THREAD_ID" if provider == "codex" else "AGENT_COORD_SESSION_ID")
                        self.assertEqual(receipt, {"thread_id": thread, "turn_key": key, "silent_requested": True})
                        self.assertEqual(self.cli(thread, "--turn-key", key), receipt)
                        self.store.threads.checkpoint(thread, {"phase": "investigation", "summary": "Routine check."})
                        silent = self.finish(thread, provider)
                        self.assertFalse(self.sessions.claim_notification(silent))
                        self.assertFalse(self.store.threads.claim_notification(silent))
                        self.assertEqual(self.sessions.completions_after(silent - 1), {"seq": silent, "events": []})
                        self.assert_receipts(thread, unread=False, unhandled=False, attention=False)
                        self.sessions.send(thread, {"message": "What changed?"})
                        self.flush(thread)
                        self.cli(thread, "--turn-key", key, success=False)
                        loud = self.finish(thread, provider)
                        self.assertTrue(self.sessions.claim_notification(loud))
                        self.assertFalse(self.sessions.claim_notification(loud))
                        self.assertFalse(self.sessions.completion_notification_allowed(silent))
                        self.assert_receipts(thread, unread=True, unhandled=True, attention=True)

    def test_prior_receipts_and_attention_identity_survive_repeated_silent_wakes(self):
        for seen in (False, True):
            with self.subTest(seen=seen):
                thread = self.create()
                self.sessions.send(thread, {"message": "Report the result."})
                self.flush(thread)
                self.store.threads.checkpoint(thread, {"phase": "investigation", "summary": "Earlier finding."})
                loud = self.finish(thread)
                if seen:
                    self.sessions.update_work_thread(thread, {"seen": True})
                before = self.sessions.work_thread(thread)
                for wake in (self.schedule, self.wake, self.schedule):
                    wake(thread)
                    self.store.threads.request_silent_completion(thread)
                    self.store.threads.checkpoint(thread, {"phase": "discussion", "summary": "Nothing new."})
                    self.finish(thread)
                    self.assert_receipts(thread, unread=not seen, unhandled=True, attention=True)
                    current = self.sessions.work_thread(thread)
                    for field in ("seen_completion_id", "handled_completion_id", "seen_checkpoint_id",
                                  "handled_checkpoint_id", "attention_key", "attention_since"):
                        self.assertEqual(current[field], before[field], field)
                self.assertTrue(self.sessions.completion_notification_allowed(loud))
                self.sessions.update_work_thread(thread, {"seen": True, "handled": True,
                    "seen_completion_id": loud, "handled_completion_id": loud,
                    "seen_checkpoint_id": before["checkpoint"]["id"], "handled_checkpoint_id": before["checkpoint"]["id"]})
                self.assert_receipts(thread, unread=False, unhandled=False, attention=False)

    def test_acknowledgment_during_wake_is_preserved(self):
        thread = self.create()
        self.sessions.send(thread, {"message": "Report the result."})
        loud = self.finish(thread)
        self.schedule(thread)
        self.assertTrue(self.sessions.work_thread(thread)["unread_result"])
        self.store.threads.request_silent_completion(thread)
        self.sessions.update_work_thread(thread, {"seen": True, "seen_checkpoint_id": 0, "seen_completion_id": loud})
        self.finish(thread)
        self.assert_receipts(thread, unread=False, unhandled=True, attention=True)

    def test_prior_blocker_keeps_its_auto_handle_protection(self):
        thread = self.create()
        self.sessions.send(thread, {"message": "Start the check."})
        self.flush(thread)
        self.store.threads.checkpoint(thread, {"phase": "validation", "summary": "Decision needed.",
            "next_step": {"actor": "user", "action": "Choose a version."}})
        self.finish(thread)
        self.schedule(thread)
        self.store.threads.request_silent_completion(thread)
        silent = self.finish(thread)
        self.assertFalse(self.sessions.claim_notification(silent))
        self.sessions.update_work_thread(thread, {"seen": True, "auto_handle": True, "seen_completion_id": silent,
            "seen_checkpoint_id": self.sessions.work_thread(thread)["checkpoint"]["id"]})
        self.assert_receipts(thread, unread=False, unhandled=True, attention=True)

    def test_checkpoint_after_silent_completion_can_create_a_new_request(self):
        thread = self.create()
        self.schedule(thread)
        self.store.threads.request_silent_completion(thread)
        silent = self.finish(thread)
        checkpoint = self.store.threads.checkpoint(thread, {"phase": "validation", "summary": "New decision.",
            "next_step": {"actor": "user", "action": "Select the target."}})["checkpoint"]
        row = self.sessions.work_thread(thread)
        self.assertTrue(row["needs_attention"])
        self.assertEqual(row["attention_key"], f"checkpoint:{checkpoint['id']}")
        self.assertTrue(row["unhandled_response"])
        self.assertFalse(self.sessions.claim_notification(silent))

    def test_origin_committed_after_provider_start_preserves_receipt_boundary(self):
        for origin in ("user", "schedule", "coordination"):
            with self.subTest(origin=origin):
                thread = self.create()
                self.sessions.send(thread, {"message": "Report the result."})
                loud = self.finish(thread)
                self.store.threads.start_turn(thread, turn_id="late-origin", hosted=True)
                self.store.touch(thread, turn_active=True)
                self.store.threads.remember_notification_context(thread, "late-origin", {"origin": origin})
                if origin == "user":
                    self.assertEqual(self.store.threads.get(thread)["handled_completion_id"], loud)
                else:
                    self.store.threads.request_silent_completion(thread)
                    self.store.threads.finish_turn(thread, turn_id="late-origin")
                    self.store.touch(thread, turn_active=False)
                    self.assert_receipts(thread, unread=True, unhandled=True, attention=True)

    def test_restart_exact_identity_and_human_steer(self):
        thread = self.create()
        self.schedule(thread)
        receipt = self.cli(thread, "--session-id", thread, identity=None)
        self.cli(thread, "--session-id", self.create(), success=False)
        self.cli(thread, "--turn-key", "stale", success=False)
        self.cli(thread, identity=None, success=False)
        reopened = BrowserSessions(CoordinationStore(self.store.database_path), str(self.root), rpc_factory=FakeCodex)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.store.threads.request_silent_completion(thread, turn_key=receipt["turn_key"]), receipt)
        silent = self.finish(thread)
        self.cli(thread, success=False)
        self.assertFalse(reopened.claim_notification(silent))
        self.assert_receipts(thread, unread=False, unhandled=False, attention=False, sessions=reopened)
        self.schedule(thread)
        self.cli(thread, "--turn-key", receipt["turn_key"], success=False)
        self.cli(thread)
        self.sessions.send(thread, {"message": "Reply to me."})
        self.flush(thread)
        self.cli(thread, success=False)
        self.assertTrue(self.sessions.claim_notification(self.finish(thread)))

    def test_failures_blocking_asks_and_user_checkpoints_override_silence(self):
        for reason in ("failed", "blocking ask", "user checkpoint"):
            with self.subTest(reason=reason):
                thread = self.create()
                self.wake(thread)
                self.store.threads.request_silent_completion(thread)
                if reason == "blocking ask":
                    ask = self.store.asks.create(thread, "Which version?", blocking=True)
                    self.assertTrue(self.sessions.claim_approval_notification("ask:" + str(ask["id"])))
                if reason == "user checkpoint":
                    self.store.threads.checkpoint(thread, {"phase": "validation", "summary": "Review needed.",
                        "next_step": {"actor": "user", "action": "Choose a version."}})
                completion = self.finish(thread, status="failed" if reason == "failed" else "completed")
                self.assertTrue(self.sessions.claim_notification(completion))
                self.assert_receipts(thread, unread=True, unhandled=True, attention=True)

    def test_live_provider_wait_and_stall_keep_their_own_notifications(self):
        thread = self.create()
        self.schedule(thread)
        turn = self.store.threads.request_silent_completion(thread)["turn_key"]
        self.now += 610
        incident = stall_notifications.record_stall(self.store, thread, turn, progress_at=self.now-610,
                                                    detail="No provider progress", classification="stalled")
        self.assertTrue(incident["user_escalated"])
        self.assertTrue(self.sessions.work_thread(thread)["needs_attention"])
        key = next(e["request_key"] for e in self.sessions.approval_notifications() if e["status"] == "stalled")
        self.assertTrue(self.sessions.claim_approval_notification(key))
        self.sessions._event({"id": 43, "method": "item/tool/requestUserInput", "params": {"threadId": thread}})
        self.assertTrue(self.sessions.work_thread(thread)["needs_attention"])
        key = next(e["request_key"] for e in self.sessions.approval_notifications() if e["status"] == "question")
        self.assertTrue(self.sessions.claim_approval_notification(key))
