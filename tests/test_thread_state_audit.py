"""Changes to a thread's attention, pinned and quiet state remain attributable."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_codex_app_server import BrowserSessions, CoordinationStore, FakeCodex
from agent_coord.app_control import AppControlWorker
from agent_coord.cli import _parser, run
from agent_coord.store import CoordinationError
from agent_coord.threads import CHANGE_ORIGIN, STATE_CHANGE_KIND, change_origin


class ThreadStateAuditTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.now = 1_700_000_000.0
        self.store = CoordinationStore(self.root / "state.sqlite3", clock=lambda: self.now)
        self.store.register(session_id="one", client="codex", cwd=str(self.root), name="Thread one")
        self.now += 10

    def changes(self, thread_id="one"):
        self.now += 1  # Queries cover [start, end) and end at the current clock.
        events = self.store.threads.activity.query(start=self.now - 10_000, end=self.now + 10_000,
                                                   thread_id=thread_id)["events"]
        return [event for event in events if event["kind"] == STATE_CHANGE_KIND]

    def test_update_records_each_changed_field_with_the_bound_origin(self):
        with change_origin("human", "app"):
            self.store.threads.update("one", quiet=True, pinned=True, attention="later")
            # Repeating the same values changes nothing and records nothing.
            self.store.threads.update("one", quiet=True, pinned=True, attention="later")
            self.store.threads.update("one", title="Renamed")
        events = self.changes()
        self.assertEqual(len(events), 1)
        self.assertEqual((events[0]["actor"], events[0]["source"]), ("human", "app"))
        self.assertEqual(events[0]["details"], {"changes": {
            "attention": {"before": "now", "after": "later"},
            "pinned": {"before": False, "after": True},
            "quiet": {"before": False, "after": True}}})
        self.assertEqual(events[0]["snapshot"]["title"], "Thread one")

    def test_unbound_changes_are_the_system_and_explicit_origins_take_precedence(self):
        self.assertEqual(CHANGE_ORIGIN.get(), ("system", "runtime", None))
        self.store.threads.update("one", quiet=True)
        with change_origin("human", "app"):
            self.store.threads.update("one", quiet=False, origin=("agent", "external_work", None),
                                      reason="external_work_quiet")
        first, second = self.changes()
        self.assertEqual((first["actor"], first["source"]), ("system", "runtime"))
        self.assertEqual((second["actor"], second["source"], second["details"]["reason"]),
                         ("agent", "external_work", "external_work_quiet"))
        self.assertEqual(CHANGE_ORIGIN.get(), ("system", "runtime", None))

    def test_cli_update_names_the_agent_caller_or_the_person(self):
        def run_cli(*args):
            return run(_parser().parse_args(["--db", str(self.store.database_path), *args]))
        self.store.register(session_id="agent-7", client="codex", cwd=str(self.root), name="Agent")
        agent_environment = {key: value for key, value in os.environ.items()
                             if key not in {"AGENT_COORD_SESSION_ID", "CODEX_THREAD_ID"}}
        with patch.dict(os.environ, {**agent_environment, "AGENT_COORD_SESSION_ID": "agent-7"}, clear=True):
            self.assertTrue(run_cli("thread", "update", "--session-id", "one", "--quiet")["quiet"])
        with patch.dict(os.environ, agent_environment, clear=True):
            self.assertFalse(run_cli("thread", "update", "--session-id", "one", "--no-quiet")["quiet"])
        # The command opens its own store, which uses the real clock.
        import json
        with self.store.reading(), self.store._connection() as db:
            by_agent, by_person = ({**dict(row), "details": json.loads(row["details_json"])} for row in db.execute(
                "SELECT actor, source, details_json FROM activity_events WHERE kind=? ORDER BY sequence",
                (STATE_CHANGE_KIND,)))
        self.assertEqual((by_agent["actor"], by_agent["source"], by_agent["details"]["requester_session_id"]),
                         ("agent", "cli", "agent-7"))
        self.assertEqual((by_person["actor"], by_person["source"]), ("human", "cli"))
        self.assertNotIn("requester_session_id", by_person["details"])

    def test_snooze_return_and_returning_messages_record_their_reason(self):
        with change_origin("human", "app"):
            self.store.threads.update("one", snoozed_until=self.now + 60)
        self.now += 120
        self.store.threads.wake_snoozes()
        self.store.threads.update("one", attention="later")
        self.store.threads.user_message("one", source="terminal")
        snoozed, returned, deferred, resumed = self.changes()
        self.assertEqual((snoozed["actor"], snoozed["details"]["changes"]["attention"]),
                         ("human", {"before": "now", "after": "later"}))
        self.assertEqual((returned["actor"], returned["source"], returned["details"]["reason"]),
                         ("system", "runtime", "snooze_due"))
        self.assertEqual(deferred["actor"], "system")
        self.assertEqual((resumed["actor"], resumed["source"], resumed["details"]["reason"]),
                         ("human", "terminal", "message_accepted"))
        # A message to a thread already in Now changes nothing.
        self.store.threads.user_message("one")
        self.assertEqual(len(self.changes()), 4)

    def test_an_audit_failure_rolls_back_the_change(self):
        with patch.object(self.store.threads.activity, "record", side_effect=CoordinationError("unavailable")):
            with self.assertRaisesRegex(CoordinationError, "unavailable"):
                self.store.threads.update("one", quiet=True)
        self.assertFalse(self.store.threads.get("one")["quiet"])

    def test_paused_activity_recording_records_no_change(self):
        self.store.threads.activity.configure(False)
        self.store.threads.update("one", pinned=True)
        self.assertTrue(self.store.threads.get("one")["pinned"])
        self.store.threads.activity.configure(True)
        self.assertEqual(self.changes(), [])


class AttributedRequesterTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex)
        self.addCleanup(self.sessions.close)

    def changes(self, thread_id):
        events = self.store.threads.activity.query(start=0, end=self.store.clock() + 60, thread_id=thread_id)["events"]
        return [event for event in events if event["kind"] == STATE_CHANGE_KIND]

    def test_quiet_creation_and_quiet_send_name_the_bound_requester(self):
        with change_origin("human", "app"):
            created = self.sessions.create({"name": "Quiet", "quiet": True})["session"]["thread_id"]
            ordinary = self.sessions.create({"name": "Ordinary"})["session"]["thread_id"]
            self.sessions.rpc.fast_turn = True
            self.sessions.submit(ordinary, {"message": "Run in background", "quiet": True})
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=ordinary))
        (creation,) = self.changes(created)
        self.assertEqual((creation["actor"], creation["source"], creation["details"]["reason"]),
                         ("human", "app", "created_quiet"))
        (send,) = self.changes(ordinary)
        self.assertEqual((send["actor"], send["details"]["reason"]), ("human", "quiet_message"))
        self.assertEqual(send["details"]["changes"], {"quiet": {"before": False, "after": True}})

    def test_routing_action_required_work_audits_an_automatic_reopen_once(self):
        sender = self.sessions.create({"name": "Coordinator"})["session"]["thread_id"]
        target = self.sessions.create({"name": "Assigned work"})["session"]["thread_id"]
        self.store.threads.update(target, attention="archived", quiet=True, pinned=True)
        for _ in range(2):
            self.store.send_message(sender_session_id=sender, recipient_session_id=target, body="Review the pending work.")
        archived, reopened = self.changes(target)
        self.assertEqual(archived["details"]["changes"]["attention"]["after"], "archived")
        self.assertEqual(reopened["source"], "runtime")
        self.assertEqual(reopened["details"], {"changes": {"attention": {"before": "archived", "after": "now"}},
            "reason": "action_required_message", "requester_session_id": sender})

    def test_app_agent_requests_are_attributed_to_their_sender(self):
        worker = object.__new__(AppControlWorker)
        observed = []
        worker._execute_request = lambda request: observed.append(CHANGE_ORIGIN.get())
        worker._execute({"sender_session_id": "lead"})
        self.assertEqual(observed, [("agent", "app_control", "lead")])
        self.assertEqual(CHANGE_ORIGIN.get(), ("system", "runtime", None))


if __name__ == "__main__":
    unittest.main()
