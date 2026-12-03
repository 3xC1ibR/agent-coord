"""Turn wait accounting: the Working timer excludes time spent waiting for the user.

The runtime records, per thread and exact turn, the union of intervals during
which a native user request was pending. These tests cover the accounting
rules, durability across runtime restarts and projection handover, and the
fields every metadata read path supplies to the interface.
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

from agent_coord.browser_persistence import BrowserPersistence
from agent_coord.execution_state import RuntimeExecution, read_many
from agent_coord.store import CoordinationStore

DAY = 24 * 3600


class TurnWaitAccountingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.now = 1000.0
        self.store = CoordinationStore(Path(temporary.name) / "state.sqlite3", clock=lambda: self.now)
        self.store.register(session_id="s", client="codex", cwd=temporary.name)
        self.store.threads.start_turn("s", turn_id="t")
        self.published = []
        self.sessions = SimpleNamespace(store=self.store, lock=threading.RLock(), active={"s": "t"}, requests={},
                                        persistence=BrowserPersistence(),
                                        _publish=lambda method, params, **_: self.published.append((method, params)))
        self.addCleanup(self.sessions.persistence.close)
        self.runtime = self.start_runtime()
        self.runtime.capture("s")

    def start_runtime(self):
        runtime = RuntimeExecution(self.sessions)
        self.addCleanup(runtime.close)
        return runtime

    def read(self):
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key="s"))
        with self.store._connection() as db:
            return read_many(self.store, db, ["s"])["s"]

    def wait(self):
        value = self.read()
        return value["turn_wait_turn_id"], value["turn_wait_seconds"], value["turn_waiting_since"]

    def ask(self, key, method="item/tool/requestUserInput", runtime=None):
        self.sessions.requests[key] = {"id": key, "method": method, "key": key, "received_at": self.now,
                                       "params": {"threadId": "s", "turnId": self.sessions.active.get("s")}}
        (runtime or self.runtime).capture("s")

    def resolve(self, key, runtime=None):
        self.sessions.requests.pop(key)
        (runtime or self.runtime).capture("s")

    def active_seconds(self, started=1000.0):
        _, waited, since = self.wait()
        return (since if since is not None else self.now) - started - waited

    def test_overnight_question_is_excluded_from_active_time(self):
        self.now += 14
        self.ask("postal_day3")
        self.assertEqual(self.wait(), ("t", 0.0, 1014.0))
        self.now += DAY
        self.assertEqual(self.active_seconds(), 14)  # Frozen while waiting.
        self.resolve("postal_day3")
        self.now += 17
        self.assertEqual(self.wait(), ("t", float(DAY), None))
        self.assertEqual(self.active_seconds(), 31)

    def test_approval_kinds_and_unsupported_requests_all_count_as_waiting(self):
        for method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                       "item/permissions/requestApproval", "mcpServer/elicitation/request", "future/method"):
            with self.subTest(method=method):
                before = self.wait()[1]
                self.ask("request", method)
                self.now += 10
                self.resolve("request")
                self.assertEqual(self.wait()[1], before + 10)

    def test_overlapping_requests_form_one_union_interval(self):
        self.now = 1010
        self.ask("a")
        self.now = 1020
        self.ask("b")
        self.now = 1030
        self.resolve("a")
        self.assertEqual(self.wait(), ("t", 0.0, 1010.0))  # Still waiting on b.
        self.now = 1050
        self.resolve("b")
        self.assertEqual(self.wait(), ("t", 40.0, None))  # Not 20 + 30.
        self.now = 1100
        self.ask("c")
        self.now = 1110
        self.resolve("c")
        self.assertEqual(self.wait(), ("t", 50.0, None))

    def test_request_for_another_turn_is_not_a_wait_on_this_turn(self):
        self.sessions.requests["late"] = {"method": "item/tool/requestUserInput", "received_at": self.now,
                                          "params": {"threadId": "s", "turnId": "older"}}
        self.runtime.capture("s")
        self.assertEqual(self.wait(), ("t", 0.0, None))

    def test_new_turn_resets_and_completion_closes_the_interval(self):
        self.ask("question")
        self.now += 30
        self.sessions.requests.clear()  # turn/completed removes the turn's requests.
        self.sessions.active.pop("s")
        self.runtime.capture("s", state="interrupted", turn_id="t")
        self.assertEqual(self.wait(), ("t", 30.0, None))
        self.now += 5
        self.store.threads.start_turn("s", turn_id="next")
        self.sessions.active["s"] = "next"
        self.runtime.capture("s")
        self.assertEqual(self.wait(), ("next", 0.0, None))

    def test_metadata_read_never_applies_another_turns_accounting(self):
        self.ask("question")
        self.now += 30
        self.resolve("question")
        self.store.threads.start_turn("s", turn_id="hook-turn")  # No runtime capture for this turn yet.
        self.assertEqual(self.wait(), (None, 0.0, None))

    def test_restart_mid_wait_preserves_the_original_interval_start(self):
        self.now += 14
        self.ask("question")
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key="s"))
        self.runtime.close()
        self.now += 3600
        replacement = self.start_runtime()
        # An adapter restores the request with a new receipt time and no capture.
        self.sessions.requests["question"]["received_at"] = self.now
        self.now += DAY - 3600
        self.resolve("question", runtime=replacement)
        self.now += 17
        self.assertEqual(self.wait(), ("t", float(DAY), None))
        self.assertEqual(self.active_seconds(), 31)

    def test_restart_after_wait_keeps_accumulated_wait(self):
        self.ask("question")
        self.now += DAY
        self.resolve("question")
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key="s"))
        self.runtime.close()
        replacement = self.start_runtime()
        self.assertEqual(replacement.turn_waits["s"], {"turn_id": "t", "wait_seconds": float(DAY), "waiting_since": None})
        self.now += 10
        self.ask("second", runtime=replacement)
        self.now += 5
        self.resolve("second", runtime=replacement)
        self.assertEqual(self.wait(), ("t", DAY + 5.0, None))

    def test_heartbeat_settles_a_restored_wait_whose_request_was_lost(self):
        self.ask("question")
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key="s"))
        self.runtime.close()
        self.sessions.requests.clear()
        self.now += 120
        replacement = self.start_runtime()
        self.assertEqual(replacement.turn_waits["s"]["waiting_since"], 1000.0)
        replacement.heartbeat()
        self.assertEqual(self.wait(), ("t", 120.0, None))
        # A turn this runtime does not own keeps its recorded open interval.
        self.ask("other", runtime=replacement)
        self.sessions.requests.clear()
        self.sessions.active.pop("s")
        replacement.heartbeat()
        self.assertIsNotNone(self.wait()[2])

    def test_coalesced_write_without_a_turn_keeps_the_latest_accounting(self):
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key="s"))
        writer = sqlite3.connect(self.store.database_path)
        try:
            writer.execute("BEGIN IMMEDIATE")
            with self.assertLogs("agent_coord.browser_persistence", "WARNING"):
                self.ask("question")
                self.now += 60
                self.resolve("question")
                self.sessions.active.pop("s")
                self.runtime.capture("s")  # No turn; replaces the queued snapshot write.
                self.assertFalse(self.sessions.persistence.flush(timeout=.2, key="s"))
        finally:
            writer.rollback()
            writer.close()
        self.assertEqual(self.wait(), ("t", 60.0, None))

    def test_late_write_from_an_older_observation_cannot_regress_the_row(self):
        self.ask("question")
        self.now += 60
        self.resolve("question")
        self.read()
        with self.store._connection() as db:
            db.execute("""INSERT INTO turn_wait_accounting VALUES ('s', 't', 0, 1000, 999)
                ON CONFLICT(thread_id) DO UPDATE SET wait_seconds=excluded.wait_seconds,
                waiting_since=excluded.waiting_since, updated_at=excluded.updated_at
                WHERE turn_wait_accounting.updated_at <= excluded.updated_at""")
        self.assertEqual(self.wait(), ("t", 60.0, None))

    def test_late_observation_for_a_previous_turn_cannot_replace_the_active_record(self):
        self.ask("question")
        self.now += 45
        self.resolve("question")
        self.runtime.capture("s", turn_id="older", source="settings_observation")
        self.assertEqual(self.wait(), ("t", 45.0, None))

    def test_restored_request_without_accounting_opens_at_its_receipt_time(self):
        # An adapter or older projection restores the request map directly.
        # Contention keeps an earlier snapshot write queued, so the reopened
        # wait and its answer must stay in order behind it (equal clock reads).
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key="s"))
        writer = sqlite3.connect(self.store.database_path)
        try:
            writer.execute("BEGIN IMMEDIATE")
            with self.assertLogs("agent_coord.browser_persistence", "WARNING"):
                self.runtime.capture("s")
                self.sessions.requests["question"] = {"method": "item/tool/requestUserInput", "received_at": 1014.0,
                                                      "params": {"threadId": "s", "turnId": "t"}}
                self.runtime.turn_waits.clear()
                self.now = 1014.0 + DAY
                self.runtime.open_restored_waits("s")
                self.resolve("question")
                self.assertFalse(self.sessions.persistence.flush(timeout=.2, key="s"))
        finally:
            writer.rollback()
            writer.close()
        self.assertEqual(self.wait(), ("t", float(DAY), None))

    def test_wait_known_only_from_a_snapshot_is_seeded_and_survives_adapter_reattachment(self):
        # A runtime that predates this accounting recorded the request only in
        # its execution snapshot.
        self.now += 14
        self.ask("question")
        self.read()
        with self.store._connection() as db:
            db.execute("DELETE FROM turn_wait_accounting")
        self.runtime.close()
        self.runtime.turn_waits.clear()
        self.now += DAY
        replacement = self.start_runtime()
        self.assertEqual(replacement.turn_waits["s"], {"turn_id": "t", "wait_seconds": 0.0, "waiting_since": 1014.0})
        self.assertEqual(self.wait(), ("t", 0.0, 1014.0))  # Seed saved at startup.
        # The adapter restores the request stamped with the reattachment time.
        self.sessions.requests["question"]["received_at"] = self.now
        replacement.open_restored_waits("s")
        self.now += 3
        self.resolve("question", runtime=replacement)
        self.assertEqual(self.wait(), ("t", DAY + 3.0, None))

    def test_resolution_recorded_by_a_rolled_back_runtime_closes_the_wait_at_startup(self):
        self.ask("question")
        self.read()
        self.runtime.close()
        # The older runtime (no wait accounting) answers a day later and records
        # an empty pending snapshot for the same turn.
        self.now += DAY
        self.sessions.requests.clear()
        with self.store._connection() as db:
            db.execute("UPDATE execution_snapshots SET pending_json='[]', state='running', observed_at=? WHERE thread_id='s'",
                       (self.now,))
        self.now += 3600  # Re-upgrade an hour later while the turn keeps working.
        replacement = self.start_runtime()
        self.assertEqual(replacement.turn_waits["s"], {"turn_id": "t", "wait_seconds": float(DAY), "waiting_since": None})
        self.assertEqual(self.wait(), ("t", float(DAY), None))
        # An older empty snapshot cannot close a wait recorded after it.
        self.ask("second", runtime=replacement)
        self.read()
        with self.store._connection() as db:
            db.execute("UPDATE execution_snapshots SET pending_json='[]', observed_at=? WHERE thread_id='s'", (self.now - 10,))
        replacement.close()
        self.assertIsNotNone(self.start_runtime().turn_waits["s"]["waiting_since"])

    def test_reconstructed_wait_is_published_and_saved(self):
        self.sessions.requests["question"] = {"method": "item/tool/requestUserInput", "received_at": 1010.0,
                                              "params": {"threadId": "s", "turnId": "t"}}
        self.runtime.turn_waits.clear()
        self.published.clear()
        self.now = 1020.0
        self.runtime.open_restored_waits()
        self.assertEqual(self.wait(), ("t", 0.0, 1010.0))
        self.assertEqual(self.published, [("turn/wait/updated", {"threadId": "s", "turnId": "t",
                                                                  "turnWaitSeconds": 0.0, "turnWaitingSince": 1010.0})])
        self.runtime.open_restored_waits()  # Already open: no repeated write or event.
        self.assertEqual(len(self.published), 1)

    def test_wait_transitions_are_required_writes_drained_at_shutdown(self):
        persistence = self.sessions.persistence
        self.assertTrue(persistence.flush(timeout=3, key="s"))
        submitted = []
        original = persistence.submit
        def submit(callback, **options):
            self.assertTrue(self.sessions.lock._is_owned())  # Queue order equals transition order.
            submitted.append(options["required"])
            return original(callback, **options)
        persistence.submit = submit
        writer = sqlite3.connect(self.store.database_path)
        try:
            writer.execute("BEGIN IMMEDIATE")
            with self.assertLogs("agent_coord.browser_persistence", "WARNING"):
                self.ask("question")
                self.now += DAY
                self.resolve("question")
                self.runtime.capture("s")  # No change: optional.
                self.assertFalse(persistence.flush(timeout=.2, key="s"))
        finally:
            writer.rollback()
            writer.close()
        self.assertEqual(submitted, [True, True, False])
        report = persistence.close(timeout=5)
        self.assertTrue(report["clean"])
        with self.store._connection() as db:
            row = db.execute("SELECT wait_seconds, waiting_since FROM turn_wait_accounting WHERE thread_id='s'").fetchone()
        self.assertEqual(tuple(row), (float(DAY), None))

    def test_transitions_publish_live_updates_once(self):
        self.published.clear()
        self.ask("a")
        self.ask("b")
        self.runtime.capture("s")
        self.now += 9
        self.resolve("a")
        self.resolve("b")
        events = [params for method, params in self.published if method == "turn/wait/updated"]
        self.assertEqual(events, [
            {"threadId": "s", "turnId": "t", "turnWaitSeconds": 0.0, "turnWaitingSince": 1000.0},
            {"threadId": "s", "turnId": "t", "turnWaitSeconds": 9.0, "turnWaitingSince": None},
        ])


class BrowserTurnWaitTests(unittest.TestCase):
    def setUp(self):
        from test_codex_app_server import FakeCodex
        from agent_coord.codex_app_server import BrowserSessions
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.now = 1_800_000_000.0
        self.store = CoordinationStore(Path(temporary.name) / "state.sqlite3", clock=lambda: self.now)
        self.sessions = BrowserSessions(self.store, temporary.name, rpc_factory=FakeCodex)
        self.addCleanup(self.sessions.close)
        self.thread = self.sessions.create({})["session"]["thread_id"]
        self.sessions.send(self.thread, {"message": "Run the fixture"})
        self.turn = self.sessions.active[self.thread]

    def request(self, native_id=7, method="item/tool/requestUserInput", **params):
        self.sessions._event({"id": native_id, "method": method,
                              "params": {"threadId": self.thread, "turnId": self.turn, **params}})
        return next(key for key, value in self.sessions.requests.items() if value["id"] == native_id)

    def execution(self):
        return self.sessions.work_thread(self.thread)["execution"]

    def test_answered_question_is_supplied_to_a_new_client_immediately_and_durably(self):
        self.now += 14
        key = self.request(questions=[{"id": "q", "question": "Which route?"}])
        self.now += DAY
        self.sessions.answer(self.thread, key, {"answers": {"q": {"answers": ["North"]}}})
        # A reload before the asynchronous write lands still sees this runtime's accounting.
        live = self.execution()
        self.assertEqual((live["turn_wait_turn_id"], live["turn_wait_seconds"], live["turn_waiting_since"]),
                         (self.turn, float(DAY), None))
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=self.thread))
        for execution in (self.store.threads.get(self.thread)["execution"], self.store.get_session(self.thread)["execution"],
                          self.store.list_sessions()[0]["execution"]):
            self.assertEqual(execution["turn_wait_seconds"], float(DAY))
        events = [e["params"] for e in self.sessions.events if e["method"] == "turn/wait/updated"]
        self.assertEqual(events[-2:], [
            {"threadId": self.thread, "turnId": self.turn, "turnWaitSeconds": 0.0, "turnWaitingSince": self.now - DAY},
            {"threadId": self.thread, "turnId": self.turn, "turnWaitSeconds": float(DAY), "turnWaitingSince": None},
        ])

    def test_provider_resolution_and_approval_decisions_close_the_wait(self):
        key = self.request(native_id=8, method="item/commandExecution/requestApproval")
        self.now += 5
        self.sessions.answer(self.thread, key, {"decision": "decline"})
        self.request(native_id=9, method="item/fileChange/requestApproval")
        self.now += 7
        self.sessions._event({"method": "serverRequest/resolved", "params": {"requestId": 9, "threadId": self.thread}})
        self.assertEqual(self.execution()["turn_wait_seconds"], 12.0)


class ProjectionTurnWaitTests(unittest.TestCase):
    request = BrowserTurnWaitTests.request
    execution = BrowserTurnWaitTests.execution

    def setUp(self):
        from test_coordinator_projection import ProjectionCodex
        from agent_coord.codex_app_server import BrowserSessions
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.now = 1_800_000_000.0
        self.store = CoordinationStore(Path(temporary.name) / "state.sqlite3", clock=lambda: self.now)
        self.sessions = BrowserSessions(self.store, temporary.name, rpc_factory=ProjectionCodex)
        self.addCleanup(self.sessions.close)
        self.thread = self.sessions.create({})["session"]["thread_id"]
        self.sessions.send(self.thread, {"message": "Run the fixture"})
        self.turn = self.sessions.active[self.thread]

    def test_projection_handover_carries_accounting_with_the_request_map(self):
        from test_coordinator_projection import TransportClient
        from agent_coord.coordinator_projection import CoordinatorProjection
        self.request()
        self.now += 30
        projection = CoordinatorProjection(self.sessions, TransportClient())
        state = projection.state()
        recorded = state["turn_waits"][self.thread]
        self.assertEqual((recorded["turn_id"], recorded["waiting_since"]), (self.turn, self.now - 30))
        self.assertEqual(len(state["browser"]["requests"]), 1)
        self.sessions.execution.turn_waits = {}
        projection.restore(state)
        self.assertEqual(self.sessions.execution.turn_waits[self.thread], recorded)
        # A projection written by an older runtime carries the request but no
        # accounting. Database-loaded totals are kept, the restored request
        # opens the wait at its receipt time, and answering it a day later
        # records the whole wait.
        legacy = {key: value for key, value in state.items() if key != "turn_waits"}
        self.sessions.execution.turn_waits = {self.thread: {"turn_id": self.turn, "wait_seconds": 4.0, "waiting_since": None}}
        projection.restore(legacy)
        self.sessions.execution.open_restored_waits()  # load() runs this after restoring saved events.
        self.assertEqual(self.sessions.execution.turn_waits[self.thread],
                         {"turn_id": self.turn, "wait_seconds": 4.0, "waiting_since": recorded["waiting_since"]})
        self.now += DAY
        self.sessions.answer(self.thread, next(iter(self.sessions.requests)), {"answers": {}})
        self.assertEqual(self.execution()["turn_wait_seconds"], DAY + 34.0)

if __name__ == "__main__":
    unittest.main()
