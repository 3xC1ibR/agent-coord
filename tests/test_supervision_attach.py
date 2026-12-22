from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

from agent_coord import supervision
from agent_coord.cli import _parser
from agent_coord.organization import app_agent_creators
from agent_coord.cli import run as cli_run
from agent_coord.store import CoordinationError, CoordinationStore
from test_subagent_close import attach as create


class SupervisionAttachTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.database = str(self.root / "coord.sqlite3")
        self.store = CoordinationStore(self.database)
        for session in ("lead", "other", "independent", "orchestrated", "orphan", "app-orphan", "foreign"):
            self.store.register(session_id=session, client="codex", cwd=str(self.root))
        create(self.store, "lead", "independent", mode=None)
        create(self.store, "lead", "orchestrated")
        create(self.store, "other", "foreign")
        with self.store._connection() as db:
            db.execute("CREATE TABLE browser_sessions (thread_id TEXT PRIMARY KEY)")
            db.executemany("INSERT INTO browser_sessions VALUES (?)", [("lead",), ("app-orphan",)])
        self.requests = 0

    def attach(self, threads, *, parent="lead", request_id=None):
        self.requests += 1
        return supervision.attach(self.store, parent=parent, thread_ids=threads,
                                  request_id=request_id or f"attach-{self.requests}", reason="Show lineage.")

    def displayed_parent(self, thread):
        with self.store._connection() as db:
            created_by = app_agent_creators(db, thread).get(thread)
            return supervision.display_fields(thread, created_by, supervision.relations(db))["supervisor_thread_id"]

    def notices(self, recipient):
        return [json.loads(m["body"]) for m in self.store.inbox(recipient, mark_delivered=False)
                if json.loads(m["body"]).get("event") == "supervision_attached"]

    def test_independent_and_unsupervised_threads_nest_under_the_parent(self):
        self.assertEqual([self.displayed_parent(t) for t in ("independent", "orphan")], [None, None])
        with self.store._connection() as db:
            db.execute("UPDATE sessions SET turn_active = 1 WHERE session_id = 'independent'")
        result = self.attach(["independent", "orphan", "orchestrated"])
        self.assertEqual(result["attached_thread_ids"], ["independent", "orphan", "orchestrated"])
        self.assertEqual(result["transfer"]["mode"], "attachment")
        self.assertEqual(result["transfer"]["from_kind"], "user")
        self.assertEqual([self.displayed_parent(t) for t in ("independent", "orphan", "orchestrated")], ["lead"] * 3)
        with self.store._connection() as db:
            self.assertEqual(supervision.creator(db, "independent"), "lead")
            self.assertIsNone(supervision.creator(db, "orphan"))
            self.assertTrue(supervision.authorizes(db, "lead", "orphan"))
            self.assertFalse(supervision.retired_supervisor(db, "lead", "independent"))
        self.assertEqual(self.notices("lead"), [])  # No app conversation gained a supervisor.
        record = supervision.history(self.store, "orphan")
        self.assertEqual((record["created_by"], record["supervisor"]), (None, "lead"))
        self.assertEqual([t["mode"] for t in record["transfers"]], ["attachment"])

    def test_only_a_thread_gaining_a_supervisor_must_be_idle_and_app_conversations_are_told(self):
        with self.store._connection() as db:
            db.execute("UPDATE sessions SET turn_active = 1 WHERE session_id = 'orphan'")
        with self.assertRaisesRegex(CoordinationError, "orphan: a turn is active"):
            self.attach(["independent", "orphan"])
        self.assertIsNone(self.displayed_parent("independent"))  # Nothing was changed.
        self.attach(["app-orphan"])
        [notice] = self.notices("lead")
        self.assertEqual(notice["thread_ids"], ["app-orphan"])

    def test_other_sessions_agents_closed_threads_and_cycles_are_refused(self):
        with self.assertRaisesRegex(CoordinationError, "started by other"):
            self.attach(["foreign"])
        with self.assertRaisesRegex(CoordinationError, "cannot be one of"):
            self.attach(["lead"])
        with self.assertRaisesRegex(CoordinationError, "create a cycle"):
            self.attach(["lead"], parent="orchestrated")
        self.attach(["orphan"])
        with self.assertRaisesRegex(CoordinationError, "supervised by lead"):
            self.attach(["orphan"], parent="other")
        self.store.threads.update("app-orphan", attention="archived")
        with self.assertRaisesRegex(CoordinationError, "is closed"):
            self.attach(["app-orphan"])
        self.store.threads.update("other", attention="archived")
        self.store.end_session("other")
        with self.assertRaisesRegex(CoordinationError, "cannot be a parent"):
            self.attach(["independent"], parent="other")

    def test_repeats_are_idempotent(self):
        first = self.attach(["orphan"], request_id="same")
        replay = self.attach(["orphan"], request_id="same")
        self.assertTrue(replay["transfer"]["replayed"])
        self.assertEqual(replay["transfer"]["transfer_id"], first["transfer"]["transfer_id"])
        with self.assertRaisesRegex(CoordinationError, "different change"):
            self.attach(["independent"], request_id="same")
        again = self.attach(["orphan", "independent"])
        self.assertEqual((again["attached_thread_ids"], again["already_attached_thread_ids"]), (["independent"], ["orphan"]))
        self.assertIsNone(self.attach(["orphan"])["transfer"])

    def test_cli_attach_needs_no_caller_identity(self):
        arguments = ["--db", self.database, "thread", "attach", "--parent", "lead", "--thread", "independent",
                     "--thread", "orphan", "--request-id", "cli-1", "--reason", "User requested lineage."]
        with patch("agent_coord.cli.caller_session", return_value=None):
            result = cli_run(_parser().parse_args(arguments))
        self.assertEqual(result["attached_thread_ids"], ["independent", "orphan"])
        self.assertEqual(self.displayed_parent("orphan"), "lead")


if __name__ == "__main__":
    unittest.main()
