"""Explain Claude's retained confirmations without changing permission policy."""
from __future__ import annotations

import copy
import json
import sqlite3
import tempfile
import unittest
import unittest.mock
import uuid
from pathlib import Path

from test_browser_providers import claude_factory
from test_codex_app_server import BrowserSessions, CoordinationStore, FakeCodex
from agent_coord.app_control import AppControl  # After the fixtures add the source path.


# Wire shape captured from Claude Code 2.1.312 with bypassPermissions enabled.
# The native probe targeted only an absent leaf in its private scratch directory.
RM_REQUEST = {
    "subtype": "can_use_tool", "tool_name": "Bash", "display_name": "Bash",
    "input": {"command": "rm -rf $(printf '%s' '/private/scratch/absent')",
              "description": "Delete the absent scratch leaf path"},
    "description": "Delete the absent scratch leaf path", "permission_suggestions": [],
    "decision_reason": "Dangerous rm operation on statically-unresolvable target: command substitution output",
    "decision_reason_type": "safetyCheck", "classifier_approvable": False,
    "tool_use_id": "tool-rm", "suppress_always_allow_rule": True,
}
# Captured from 2.1.345 and 2.1.358: the target was the session's own directory.
WORKING_DIRECTORY_REQUEST = {
    **RM_REQUEST,
    "input": {"command": "cd /private && ls -d web; rm -rf /private/scratch/work /private/scratch/absent.sh",
              "description": "Remove the scratch directory"},
    "description": "Remove the scratch directory",
    "decision_reason": "Dangerous rm operation on working directory or its ancestor: /private/scratch/work",
    "decision_reason_type": "subcommandResults",
}


class ClaudePermissionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.sessions = self.make_sessions()

    def make_sessions(self):
        sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex,
                                   claude_factory=claude_factory)
        self.addCleanup(sessions.close)
        return sessions

    def start(self, *, yolo=False):
        thread = self.sessions.create({"client": "claude", "yolo": yolo})["session"]["thread_id"]
        self.sessions.send(thread, {"message": "Start"})
        self.emit(thread, {"type": "system", "subtype": "init"})
        return thread

    def emit(self, thread, frame):
        self.sessions.claude.connections[thread].callback(frame)

    def request(self, thread, **overrides):
        request = {**copy.deepcopy(RM_REQUEST), **overrides}
        self.emit(thread, {"type": "control_request", "request_id": "permission-rm", "request": request})
        return request

    def assert_pending(self, thread, request):
        pending = self.sessions.pending_requests(thread)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["params"]["reason"], request["decision_reason"])
        self.assertEqual(json.loads(pending[0]["params"]["command"]), request["input"])
        self.assertNotEqual(self.sessions.claude.connections[thread].writes[-1].get("type"), "control_response")
        self.assertTrue(self.sessions.read(thread)["running"])
        return pending[0]

    def test_yolo_explains_native_rm_callback_without_automatically_accepting_it(self):
        thread = self.start(yolo=True)
        request = self.request(thread)
        pending = self.assert_pending(thread, request)
        self.sessions.answer(thread, pending["key"], {"decision": "decline"})
        response = self.sessions.claude.connections[thread].writes[-1]["response"]["response"]
        self.assertEqual(response["behavior"], "deny")
        self.assertEqual(self.sessions.pending_requests(thread), [])
        self.assertEqual(len(self.sessions.claude.connections[thread].writes), 2)  # Prompt and reply only.

    def delegate(self, thread, status="completed"):
        """Record that another agent created this conversation."""
        AppControl(self.store)
        with self.store._connection() as db:
            db.execute("""INSERT INTO app_control_requests
                (request_id, operation, sender_session_id, cwd, thread_id, payload_json, status, created_at, updated_at)
                VALUES (?, 'create', 'supervisor', ?, ?, '{}', ?, 1, 1)""",
                ("create-" + thread, str(self.root), thread, status))

    def test_delegated_yolo_agent_is_refused_instead_of_waiting_for_nobody(self):
        # 2026-12-24: two delegated agents each waited ten minutes on these frames.
        for status in ("completed", "running"):
            thread = self.start(yolo=True)
            self.delegate(thread, status)
            for native in (RM_REQUEST, WORKING_DIRECTORY_REQUEST):
                with self.subTest(status=status, reason=native["decision_reason"]):
                    writes = self.sessions.claude.connections[thread].writes
                    before = len(writes)
                    with self.assertLogs("agent_coord.claude_code", "WARNING") as logged:
                        self.request(thread, **native)
                    self.assertEqual(self.sessions.pending_requests(thread), [])
                    self.assertEqual(self.sessions.claude.requests, {})
                    self.assertEqual(len(writes), before + 1)
                    answer = writes[-1]["response"]
                    self.assertEqual((writes[-1]["type"], answer["request_id"]), ("control_response", "permission-rm"))
                    self.assertEqual(answer["response"]["behavior"], "deny")
                    self.assertFalse(answer["response"]["interrupt"])
                    self.assertIn(native["decision_reason"], answer["response"]["message"])
                    self.assertIn(native["decision_reason"], logged.output[0])
                    self.assertTrue(self.sessions.read(thread)["running"])

    def test_delegated_agent_keeps_requests_that_a_person_configured_or_must_answer(self):
        thread = self.start(yolo=True)
        self.delegate(thread)
        for overrides in (
            {"decision_reason_type": "rule"},
            {"decision_reason_type": "hook"},
            {"decision_reason_type": None},
            {"decision_reason": None},
            {"decision_reason_type": "subcommandResults", "decision_reason": "Permission rule Bash(git push:*) asks"},
            {"tool_name": "Write"},
            {"tool_name": "mcp__external__delete"},
            {"tool_name": "AskUserQuestion", "input": {"questions": [{"question": "Which account?"}]}},
        ):
            with self.subTest(overrides=overrides):
                self.request(thread, **overrides)
                self.assertEqual(len(self.sessions.pending_requests(thread)), 1)
                self.emit(thread, {"type": "control_cancel_request", "request_id": "permission-rm"})

    def test_delegated_agent_without_full_access_still_asks(self):
        thread = self.start()
        self.delegate(thread)
        self.assert_pending(thread, self.request(thread))

    def test_unreadable_creator_keeps_the_approval_pending(self):
        thread = self.start(yolo=True)
        self.delegate(thread)
        with (unittest.mock.patch("agent_coord.claude_code.app_agent_creators",
                                  side_effect=sqlite3.OperationalError("database is locked")),
              self.assertLogs("agent_coord.claude_code", "ERROR")):
            request = self.request(thread)
        self.assert_pending(thread, request)

    def start_scheduled(self, *, target=None, recurrence=None):
        """Run a due schedule and return the conversation its turn started in."""
        schedules, now = self.sessions.schedules, self.store.clock()
        body = {"id": str(uuid.uuid4()), "message": "Run the hourly review", "run_at": now + 60, "timezone": "UTC",
                **({"recurrence": recurrence} if recurrence else {}),
                **({"target_thread_id": target} if target else
                   {"settings": {"client": "claude", "cwd": str(self.root), "model": "sonnet", "effort": "high", "yolo": True}})}
        item = schedules.create(body)
        with unittest.mock.patch.object(self.store, "clock", lambda: now + 60):
            schedules.process_once()
        self.assertTrue(self.sessions.persistence.flush())
        row = next(entry for entry in schedules.list() if entry["id"] == item["id"])
        self.assertEqual(row["state"], "running", row["error"])
        self.emit(row["thread_id"], {"type": "system", "subtype": "init"})
        return row["thread_id"]

    def assert_refused(self, thread):
        with self.assertLogs("agent_coord.claude_code", "WARNING"):
            self.request(thread)
        self.assertEqual(self.sessions.pending_requests(thread), [])
        answer = self.sessions.claude.connections[thread].writes[-1]["response"]["response"]
        self.assertEqual(answer["behavior"], "deny")

    def start_external(self):
        row = self.sessions.external_work.submit("scheduler", str(uuid.uuid4()),
            {"client": "claude", "permission_mode": "bypassPermissions"}, "Run a review")
        self.assertEqual(row["state"], "running", row)
        thread = row["thread_id"]
        self.emit(thread, {"type": "system", "subtype": "init"})
        self.assertTrue(self.sessions.persistence.flush())
        return thread

    def test_external_assignment_refuses_retained_confirmation_and_can_finish(self):
        thread = self.start_external()
        with self.assertLogs("agent_coord.claude_code", "WARNING"):
            self.request(thread, **WORKING_DIRECTORY_REQUEST)
        self.assertEqual(self.sessions.pending_requests(thread), [])
        answer = self.sessions.claude.connections[thread].writes[-1]["response"]["response"]
        self.assertEqual(answer["behavior"], "deny")
        self.assertFalse(answer["interrupt"])
        self.assertIn(WORKING_DIRECTORY_REQUEST["decision_reason"], answer["message"])
        self.assertTrue(self.sessions.read(thread)["running"])
        self.emit(thread, {"type": "result", "subtype": "success", "is_error": False, "result": "Done"})
        self.assertTrue(self.sessions.persistence.flush())
        self.assertFalse(self.sessions.read(thread)["running"])

    def test_external_assignment_keeps_configured_ask_rules(self):
        thread = self.start_external()
        self.assert_pending(thread, self.request(thread, decision_reason_type="rule"))

    def test_external_assignment_keeps_approvals_after_human_steering(self):
        thread = self.start_external()
        self.sessions.send(thread, {"message": "Let me review this"})
        self.assert_pending(thread, self.request(thread))

    def test_external_assignment_cannot_change_approvals_on_other_turns_or_routes(self):
        for field, value in (("turn_id", "different"), ("route_json", '{"role":"reviewer"}')):
            with self.subTest(field=field):
                thread = self.start_external()
                with self.store._connection() as db:
                    db.execute(f"UPDATE external_work SET {field}=? WHERE thread_id=?", (value, thread))
                self.assert_pending(thread, self.request(thread))

    def test_scheduled_yolo_thread_is_refused_instead_of_waiting_for_nobody(self):
        # 2026-12-24 04:06: an hourly run waited on this request until an update ended it.
        for recurrence in (None, {"frequency": "interval", "minutes": 60}):
            with self.subTest(recurrence=recurrence):
                self.assert_refused(self.start_scheduled(recurrence=recurrence))

    def test_scheduled_thread_stays_unattended_after_its_recurrence_moves_on(self):
        thread = self.start_scheduled(recurrence={"frequency": "interval", "minutes": 60})
        with self.store._connection() as db:
            db.execute("UPDATE scheduled_prompts SET state = 'completed' WHERE thread_id = ?", (thread,))
        self.sessions.schedules._advance_recurring()
        with self.store.reading(), self.store._connection() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM scheduled_prompts WHERE thread_id = ?", (thread,)).fetchone())
        self.assert_refused(thread)

    def test_person_who_messages_a_scheduled_thread_keeps_its_approvals(self):
        thread = self.start_scheduled()
        self.sessions.send(thread, {"message": "Wait, I am looking at this"})  # Steers the scheduled turn.
        self.assert_pending(thread, self.request(thread))

    def test_schedule_in_a_persons_conversation_keeps_its_approvals(self):
        thread = self.start(yolo=True)
        self.emit(thread, {"type": "result", "subtype": "success", "is_error": False, "result": "Done"})
        self.assertTrue(self.sessions.persistence.flush())
        self.assertEqual(self.start_scheduled(target=thread), thread)
        self.assert_pending(thread, self.request(thread))

    def test_default_keeps_native_rm_approval_and_explains_why(self):
        thread = self.start()
        request = self.request(thread)
        pending = self.sessions.pending_requests(thread)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["params"]["reason"], request["decision_reason"])
        self.sessions.answer(thread, pending[0]["key"], {"decision": "decline"})
        self.assertEqual(self.sessions.claude.connections[thread].writes[-1]["response"]["response"]["behavior"], "deny")

    def test_yolo_preserves_explicit_rules_unknown_checks_and_incomplete_metadata(self):
        thread = self.start(yolo=True)
        for overrides in (
            {"decision_reason_type": "rule"},
            {"decision_reason": "Your organization requires approval for this tool"},
            {"decision_reason": "A different safety check"},
            {"decision_reason": None},
            {"decision_reason_type": None},
            {"tool_name": "Write"},
            {"tool_name": "mcp__external__delete"},
        ):
            with self.subTest(overrides=overrides):
                self.request(thread, **overrides)
                self.assertEqual(len(self.sessions.pending_requests(thread)), 1)
                self.emit(thread, {"type": "control_cancel_request", "request_id": "permission-rm"})

    def test_older_providers_fall_back_to_description_then_tool_name(self):
        thread = self.start()
        for description, expected in (("Run the focused tests", "Run the focused tests"), (None, "Bash")):
            with self.subTest(description=description):
                self.request(thread, decision_reason=None, description=description)
                self.assertEqual(self.sessions.pending_requests(thread)[0]["params"]["reason"], expected)
                self.emit(thread, {"type": "control_cancel_request", "request_id": "permission-rm"})

    def test_yolo_still_waits_for_answers_to_product_questions(self):
        thread = self.start(yolo=True)
        self.request(thread, tool_name="AskUserQuestion", input={
            "questions": [{"question": "Which account?", "options": [{"label": "Personal"}]}]})
        pending = self.sessions.pending_requests(thread)
        self.assertEqual(pending[0]["method"], "item/tool/requestUserInput")
        self.sessions.answer(thread, pending[0]["key"], {"answers": {"0": {"answers": ["Personal"]}}})
        response = self.sessions.claude.connections[thread].writes[-1]["response"]["response"]
        self.assertEqual(response["updatedInput"]["answers"], {"Which account?": "Personal"})

    def test_stop_enable_yolo_resume_then_restore_default(self):
        thread = self.start()
        original = self.sessions.claude.connections[thread]
        self.sessions.interrupt(thread)
        self.sessions.update(thread, {"yolo": True})
        self.sessions.send(thread, {"message": "Continue"})
        self.assertTrue(original.closed)
        resumed = self.sessions.claude.connections[thread]
        self.assertTrue(resumed.options["resume"])
        self.assert_pending(thread, self.request(thread))
        self.emit(thread, {"type": "control_cancel_request", "request_id": "permission-rm"})
        self.emit(thread, {"type": "result", "subtype": "success"})
        self.sessions.update(thread, {"yolo": False})
        self.sessions.send(thread, {"message": "Review"})
        self.assertTrue(resumed.closed)
        self.assertFalse(self.sessions.claude.connections[thread].options["yolo"])
        self.assert_pending(thread, self.request(thread))

    def test_runtime_recreation_uses_saved_yolo(self):
        thread = self.start(yolo=True)
        self.emit(thread, {"type": "system", "subtype": "init"})
        self.emit(thread, {"type": "result", "subtype": "success"})
        self.sessions.close()
        self.sessions = self.make_sessions()
        self.sessions.send(thread, {"message": "Continue after restart"})
        self.assertTrue(self.sessions.claude.connections[thread].options["resume"])
        self.assertTrue(self.sessions.claude.connections[thread].options["yolo"])
        self.assert_pending(thread, self.request(thread))

    def test_idle_release_and_prewarm_keep_effective_permissions(self):
        thread = self.start(yolo=True)
        self.emit(thread, {"type": "result", "subtype": "success"})
        self.assertTrue(self.sessions.claude.release(thread))
        self.assertTrue(self.sessions.claude.prewarm(thread))
        warm = self.sessions.claude.connections[thread]
        self.sessions.send(thread, {"message": "Continue after idle release"})
        self.assertIs(self.sessions.claude.connections[thread], warm)
        self.assertTrue(warm.options["yolo"])
        self.assert_pending(thread, self.request(thread))

    def test_permission_choice_is_isolated_per_thread(self):
        yolo = self.start(yolo=True)
        default = self.start()
        pending = self.assert_pending(yolo, self.request(yolo))
        self.assert_pending(default, self.request(default))
        self.sessions.answer(yolo, pending["key"], {"decision": "accept"})
        self.assertEqual(len(self.sessions.pending_requests(default)), 1)
        self.assertFalse(self.sessions.pending_requests(yolo))
