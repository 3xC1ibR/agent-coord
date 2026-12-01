from __future__ import annotations

import json
import os
import signal
import threading
import unittest
from unittest.mock import patch

import test_codex_app_server
import test_ui
from agent_coord.codex_app_server import BrowserSessions, BrowserBusyError
from agent_coord.store import CoordinationError


class WorkThreadCloseTests(unittest.TestCase):
    setUp = test_codex_app_server.BrowserSessionTests.setUp
    create = test_codex_app_server.BrowserSessionTests.create

    def test_close_stops_turn_releases_scope_and_preserves_history_and_checkpoint(self):
        thread_id = self.create()
        other = self.create()
        self.sessions.send(thread_id, {"message": "Keep this conversation."})
        self.sessions.send(other, {"message": "Leave this running."})
        self.store.begin_work(session_id=thread_id, scopes=["src/**"])
        self.sessions.checkpoint_work_thread(thread_id, {"phase": "discussion", "summary": "A useful result."})
        self.sessions.link_work_thread(thread_id, {"kind": "document", "target": "README.md"})
        closed = self.sessions.close_work_thread(thread_id)
        self.assertEqual(closed["attention"], "archived")
        self.assertEqual(closed["checkpoint"]["phase"], "discussion")
        self.assertEqual(closed["links"][0]["target"], str(self.root / "README.md"))
        self.assertEqual(closed["original_request"], "Keep this conversation.")
        self.assertEqual(self.store.get_session(thread_id)["presence"], "offline")
        self.assertEqual(self.store.get_session(thread_id)["write_scope"], [])
        self.assertNotIn(thread_id, self.sessions.loaded)
        self.assertNotIn(thread_id, self.sessions.active)
        self.assertIn(other, self.sessions.active)
        methods = [m for m, p in self.sessions.rpc.calls if p.get("threadId") == thread_id]
        self.assertLess(methods.index("turn/interrupt"), methods.index("thread/archive"))
        detail = self.sessions.read(thread_id)
        self.assertEqual(detail["thread"]["turns"][0]["status"], "interrupted")
        self.assertNotIn(thread_id, self.sessions.loaded)
        self.assertFalse(closed["needs_attention"])
        self.assertEqual([t["thread_id"] for t in self.sessions.list_work_threads()], [other])

    def test_close_and_reopen_are_idempotent_and_survive_restart(self):
        thread_id = self.create()
        self.sessions.rpc.fast_turn = True
        self.sessions.send(thread_id, {"message": "History stays."})
        self.sessions.close_work_thread(thread_id)
        self.sessions.close_work_thread(thread_id)
        self.assertEqual(sum(m == "thread/archive" for m, _ in self.sessions.rpc.calls), 1)
        self.sessions.close()
        reopened = BrowserSessions(self.store, str(self.root), rpc_factory=test_codex_app_server.FakeCodex)
        self.addCleanup(reopened.close)
        reopened.rpc.threads = self.sessions.rpc.threads
        self.assertEqual(reopened.list_work_threads(), [])
        self.assertEqual(reopened.list_work_threads(archived=True)[0]["thread_id"], thread_id)
        reopened.reopen_work_thread(thread_id)
        reopened.reopen_work_thread(thread_id)
        self.assertEqual(sum(m == "thread/unarchive" for m, _ in reopened.rpc.calls), 1)
        reopened.send(thread_id, {"message": "Continue."})
        self.assertEqual(len(reopened.read(thread_id)["thread"]["turns"]), 2)

    def test_shutdown_failure_keeps_thread_open_and_scope_owned(self):
        thread_id = self.create()
        self.store.begin_work(session_id=thread_id, scopes=["src/**"])
        original = self.sessions.rpc.request
        def request(method, params=None):
            if method == "thread/archive":
                raise CoordinationError("Shutdown failed")
            return original(method, params)
        with patch.object(self.sessions.rpc, "request", side_effect=request):
            with self.assertRaisesRegex(CoordinationError, "Shutdown failed"):
                self.sessions.close_work_thread(thread_id)
        self.assertEqual(self.sessions.work_thread(thread_id)["attention"], "now")
        self.assertEqual(self.store.get_session(thread_id)["write_scope"], ["src/**"])

    def test_close_waits_for_asynchronous_interruption_and_clears_pending_requests(self):
        thread_id = self.create()
        self.sessions.send(thread_id, {"message": "Working"})
        self.sessions._event({"id": 123, "method": "item/commandExecution/requestApproval", "params": {"threadId": thread_id}})
        original = self.sessions.rpc.request
        timers = []
        def request(method, params=None):
            if method == "turn/interrupt":
                timer = threading.Timer(.02, original, args=(method, params))
                timers.append(timer)
                timer.start()
                return {}
            if method == "thread/archive":
                self.assertNotIn(thread_id, self.sessions.active)
            return original(method, params)
        try:
            with patch.object(self.sessions.rpc, "request", side_effect=request):
                self.sessions.close_work_thread(thread_id)
        finally:
            for timer in timers:
                timer.join(1)
        self.assertEqual(self.sessions.pending_requests(thread_id), [])

    def test_terminal_close_does_not_hide_a_process_shutdown_failure(self):
        self.store.register(session_id="terminal", client="codex", cwd=str(self.root))
        with patch("agent_coord.codex_app_server.stop_terminal_session", side_effect=CoordinationError("Exit in terminal")):
            with self.assertRaisesRegex(CoordinationError, "Exit in terminal"):
                self.sessions.close_work_thread("terminal")
        self.assertEqual(self.sessions.work_thread("terminal")["attention"], "now")
        self.store.end_session("terminal")
        self.sessions.close_work_thread("terminal")
        self.assertEqual(self.sessions.work_thread("terminal")["attention"], "archived")
        self.assertEqual(self.sessions.rpc.calls, [])

    def test_orphaned_terminal_claude_with_active_turn_closes_and_live_one_stays_guarded(self):
        thread_id = "798eb173-1e70-4910-bf2d-a7900f0cf9c6"
        config = self.root / "claude-config"
        (config / "sessions").mkdir(parents=True)
        transcript = config / "projects/-opt-projects-example" / (thread_id + ".jsonl")
        transcript.parent.mkdir(parents=True)
        transcript.write_text('{"type": "user"}\n')
        os.utime(transcript, (1, 1))
        registration = config / "sessions/43210.json"
        registration.write_text(json.dumps({"pid": 43210, "sessionId": thread_id, "procStart": "Sun Nov 22 05:00:15 2026"}))
        self.store.register(session_id=thread_id, client="claude", cwd=str(self.root))
        self.store.threads.start_turn(thread_id, turn_id="abandoned-turn", prompt="close this")
        self.store.begin_work(session_id=thread_id, scopes=["build/**"])
        self.store.touch(thread_id, turn_active=True)
        with self.store._connection() as db:
            db.execute("UPDATE sessions SET last_seen_at = ? WHERE session_id = ?",
                       (self.store.clock() - 9 * 86400, thread_id))
        with patch.dict("os.environ", {"CLAUDE_CONFIG_DIR": str(config)}), \
                patch("agent_coord.session_close._process_arguments", return_value={}), \
                patch("agent_coord.session_close._process_start", return_value="Sun Nov 22 05:00:15 2026"), \
                patch("agent_coord.session_close.os.kill") as kill:
            with self.assertRaisesRegex(CoordinationError, "Exit it in its terminal"):
                self.sessions.close_work_thread(thread_id)
            self.assertEqual(self.sessions.work_thread(thread_id)["attention"], "now")
            self.assertTrue(self.store.get_session(thread_id)["turn_active"])
            self.assertEqual(self.store.get_session(thread_id)["write_scope"], ["build/**"])
            kill.side_effect = ProcessLookupError()  # The terminal Claude has exited.
            closed = self.sessions.close_work_thread(thread_id)
            self.sessions.close_work_thread(thread_id)
        self.assertNotIn(signal.SIGTERM, [call.args[1] for call in kill.call_args_list])
        self.assertEqual(closed["attention"], "archived")
        session = self.store.get_session(thread_id)
        self.assertFalse(session["turn_active"])
        self.assertIsNotNone(session["ended_at"])
        self.assertEqual(session["write_scope"], [])
        self.assertEqual(self.sessions.rpc.calls, [])
        self.assertEqual(transcript.read_text(), '{"type": "user"}\n')

    def test_external_codex_close_preserves_history_and_never_stops_shared_server(self):
        thread_id = "01a13b96-fe3e-7d40-bc68-9242bc3c4c99"
        transcript = self.root / "sessions" / ("rollout-" + thread_id + ".jsonl")
        transcript.parent.mkdir()
        transcript.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": thread_id, "source": "vscode"}}) + "\n")
        self.store.register(session_id=thread_id, client="codex", cwd=str(self.root))
        self.store.threads.start_turn(thread_id, turn_id="external-turn", prompt="Keep my history.")
        self.store.threads.finish_turn(thread_id, turn_id="external-turn")
        self.store.touch(thread_id, activity="idle", turn_active=False)
        self.store.threads.checkpoint(thread_id, {"phase": "finished", "summary": "A saved result."})
        before = self.store.threads.get(thread_id)
        with patch.dict("os.environ", {"CODEX_HOME": str(self.root)}), \
                patch("agent_coord.session_close.os.kill") as kill, \
                patch("agent_coord.codex_app_server.stop_terminal_session") as stop:
            closed = self.sessions.close_work_thread(thread_id)
            self.sessions.close_work_thread(thread_id)
        self.assertEqual(closed["attention"], "archived")
        self.assertEqual(closed["original_request"], before["original_request"])
        self.assertEqual(closed["checkpoint"], before["checkpoint"])
        self.assertEqual(closed["turn_completion"], before["turn_completion"])
        self.assertIn("Work may continue in Codex", closed["close_notice"])
        self.assertEqual(transcript.read_text().count("\n"), 1)
        self.assertEqual(self.sessions.rpc.calls, [])
        kill.assert_not_called()
        stop.assert_not_called()
        self.assertEqual(self.sessions.list_work_threads(), [])
        self.sessions.reopen_work_thread(thread_id)
        self.assertEqual(self.sessions.work_thread(thread_id)["attention"], "now")

    def test_close_archived_subagent_with_stale_registration_preserves_saved_result(self):
        thread_id = "01a1853d-7bf5-76b2-ab09-0dbc28adaac9"
        transcript = self.root / "archived_sessions" / ("rollout-" + thread_id + ".jsonl")
        transcript.parent.mkdir()
        transcript.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": thread_id, "source": {"subagent": {"thread_spawn": {"depth": 1}}},
            "originator": "agent_coord_ui"}}) + "\n")
        os.utime(transcript, (1, 1))
        self.store.register(session_id=thread_id, client="codex", cwd=str(self.root))
        self.store.threads.checkpoint(thread_id, {"phase": "finished", "summary": "Saved provider fixes."})
        with self.store._connection() as db:
            db.execute("UPDATE sessions SET last_seen_at = ? WHERE session_id = ?",
                       (self.store.clock() - 31 * 86400, thread_id))
        before = self.store.threads.get(thread_id)
        with patch.dict("os.environ", {"CODEX_HOME": str(self.root)}), \
                patch("agent_coord.session_close._owners", return_value=set()), \
                patch("agent_coord.session_close.os.kill") as kill:
            closed = self.sessions.close_work_thread(thread_id)
            self.sessions.close_work_thread(thread_id)
        self.assertEqual(closed["attention"], "archived")
        self.assertEqual(closed["checkpoint"], before["checkpoint"])
        self.assertEqual(self.store.get_session(thread_id)["presence"], "offline")
        self.assertEqual(transcript.read_text().count("\n"), 1)
        self.assertEqual(self.sessions.rpc.calls, [])
        kill.assert_not_called()
        self.sessions.reopen_work_thread(thread_id)
        self.assertEqual(self.sessions.work_thread(thread_id)["attention"], "now")

    def test_running_external_close_retains_activity_and_scope_without_false_interruption(self):
        self.store.register(session_id="external", client="codex", cwd=str(self.root))
        self.store.threads.start_turn("external", turn_id="still-running")
        self.store.begin_work(session_id="external", scopes=["src/**"])
        self.store.touch("external", turn_active=True)
        with patch("agent_coord.codex_app_server.is_external_codex_session", return_value=True), \
                patch("agent_coord.codex_app_server.stop_terminal_session") as stop:
            closed = self.sessions.close_work_thread("external")
        self.assertEqual(closed["attention"], "archived")
        self.assertIsNone(closed["turn_completion"])
        self.assertIn("Work may continue", closed["close_notice"])
        session = self.store.get_session("external")
        self.assertTrue(session["turn_active"])
        self.assertIsNone(session["ended_at"])
        self.assertEqual(session["write_scope"], ["src/**"])
        stop.assert_not_called()

    def test_interrupt_timeout_keeps_thread_open_and_does_not_archive(self):
        thread_id = self.create()
        self.sessions.send(thread_id, {"message": "Still working"})
        original = self.sessions.rpc.request
        def request(method, params=None):
            return {} if method == "turn/interrupt" else original(method, params)
        with patch.object(self.sessions.rpc, "request", side_effect=request):
            with self.assertRaisesRegex(BrowserBusyError, "still stopping"):
                self.sessions.close_work_thread(thread_id, stop_timeout=.01)
        self.assertEqual(self.sessions.work_thread(thread_id)["attention"], "now")
        self.assertIn(thread_id, self.sessions.active)
        self.assertFalse(any(m == "thread/archive" for m, _ in self.sessions.rpc.calls))

    def test_workspace_boundary_applies_to_close_and_reopen(self):
        thread_id = self.create()
        other = self.root / "other"
        other.mkdir()
        isolated = BrowserSessions(self.store, str(other), rpc_factory=test_codex_app_server.FakeCodex)
        self.addCleanup(isolated.close)
        for operation in (isolated.close_work_thread, isolated.reopen_work_thread):
            with self.assertRaises(CoordinationError):
                operation(thread_id)
        self.assertEqual(isolated.rpc.calls, [])


class CloseHTTPTests(unittest.TestCase):
    setUp = test_ui.BrowserHTTPTests.setUp
    stop_server = test_ui.BrowserHTTPTests.stop_server
    request = test_ui.BrowserHTTPTests.request

    def test_close_reopen_routes_and_csrf(self):
        _, created = self.request("/api/browser/sessions", {})
        thread_id = created["session"]["thread_id"]
        path = "/api/browser/threads/" + thread_id
        self.assertEqual(self.request(path + "/close", {}, {"X-Agent-Coord-Token": "wrong"})[0], 403)
        self.assertEqual(self.request(path + "/close", {"surprise": True})[0], 400)
        self.assertEqual(self.request(path + "/close", {})[0], 200)
        self.assertEqual(self.request("/api/browser/threads")[1]["data"], [])
        self.assertEqual(len(self.request("/api/browser/threads?archived=true")[1]["data"]), 1)
        self.assertEqual(self.request(path + "/reopen", {})[0], 200)
        self.assertEqual(len(self.request("/api/browser/threads")[1]["data"]), 1)
