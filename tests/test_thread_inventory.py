from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

from agent_coord.attention import MODEL, POLICY_VERSION
from agent_coord.codex_app_server import BrowserSessions
from agent_coord.dispatch_runtime import DispatchRuntime
from agent_coord.store import CoordinationStore
from agent_coord.thread_inventory import ThreadInventory


class ThreadInventoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        environment = patch.dict("os.environ", {"KIMI_CODE_HOME": str(self.root / "kimi")})
        environment.start()
        self.addCleanup(environment.stop)
        self.now = 1000.0
        self.store = CoordinationStore(self.root / "state.sqlite3", clock=lambda: self.now)
        # Exercise the real inventory/status methods without starting providers
        # or background workers, which are unrelated to an inventory read.
        self.runtime = BrowserSessions.__new__(BrowserSessions)
        self.runtime.store = self.store
        self.runtime.cwd = None
        self.runtime.lock = threading.RLock()
        self.runtime.requests = {}
        self.runtime.active = {}
        self.runtime.loaded = set()
        self.runtime.inventory_lock = threading.Lock()
        self.runtime.inventory_generation = 0
        self.runtime.inventory_builds = {}
        self.runtime.creators_cache = None
        self.runtime.dispatch = DispatchRuntime.__new__(DispatchRuntime)
        self.runtime.dispatch.store = self.store
        with self.store._connection() as db:
            db.execute("CREATE TABLE browser_sessions (thread_id TEXT PRIMARY KEY)")
            db.execute("""CREATE TABLE dispatch_settings (thread_id TEXT PRIMARY KEY,
                enabled INTEGER NOT NULL DEFAULT 0, defaults_json TEXT NOT NULL DEFAULT '{}')""")

    def test_inventory_takes_one_provider_snapshot_for_all_cards(self):
        from agent_coord.turn_watchdog import TurnWatchdog
        for n in range(20):
            self.register(f"thread-{n}")
        original = self.runtime.lock
        from unittest.mock import MagicMock
        self.runtime.lock = MagicMock(wraps=original)
        self.runtime.lock.__enter__.side_effect = original.__enter__
        self.runtime.lock.__exit__.side_effect = original.__exit__
        self.runtime.watchdog = TurnWatchdog.__new__(TurnWatchdog)
        self.runtime.watchdog.sessions = self.runtime
        self.runtime.watchdog.clock = lambda: 25
        self.runtime.watchdog.observed = {"thread-0": {"turn_id": "active", "state": "stalled",
            "progress": 10, "detail": "waiting", "classification": "stalled"}}
        self.runtime.loaded.add("thread-1")
        self.runtime.active["thread-2"] = "busy"
        self.runtime.requests["approval"] = {"params": {"threadId": "thread-3"}, "received_at": 5}
        rows = {r["thread_id"]: r for r in self.runtime.list_work_threads()}
        self.assertEqual(rows["thread-0"]["turn_health"]["quiet_seconds"], 15)
        self.assertEqual([rows[f"thread-{n}"]["status"] for n in range(4)], ["stalled", "idle", "running", "needs input"])
        self.assertLessEqual(self.runtime.lock.__enter__.call_count, 2)

    def register(self, thread_id, *, browser=False, cwd=None):
        self.store.register(session_id=thread_id, client="codex", cwd=str(cwd or self.root))
        if browser:
            with self.store._connection() as db:
                db.execute("INSERT INTO browser_sessions VALUES (?)", (thread_id,))

    @contextmanager
    def trace(self):
        queries = []
        connections = []
        connect = self.store._connect

        def traced():
            connection = connect()
            connection.set_trace_callback(queries.append)
            connections.append(connection)
            return connection

        with patch.object(self.store, "_connect", side_effect=traced):
            yield queries, connections

    def test_inventory_query_count_does_not_grow_with_thread_count(self):
        # The first list after a write validates the shared family snapshot;
        # the steady state is compared.
        for i in range(2):
            self.register(str(i), browser=True)
        self.runtime.list_work_threads()
        with self.trace() as (small, small_connections):
            self.assertEqual(len(self.runtime.list_work_threads()), 2)
        for i in range(2, 102):
            self.register(str(i), browser=True)
        self.runtime.list_work_threads()
        with self.trace() as (large, large_connections):
            self.assertEqual(len(self.runtime.list_work_threads()), 102)
        self.assertEqual(len(large), len(small))
        self.assertLess(len(large), 30)
        self.assertEqual((len(small_connections), len(large_connections)), (1, 1))
        self.assertFalse(any(query.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for query in large))

    def test_current_turn_and_session_metadata_share_one_status_read(self):
        for identity in ("first", "second"):
            self.register(identity, browser=True)
            self.store.threads.start_turn(identity, prompt="Request", turn_id=identity)
            self.store.threads.finish_turn(identity)
        with self.trace() as (queries, _):
            with self.store.reading(), self.store._connection() as db:
                inventory = ThreadInventory(self.store.threads, db, cards_only=True, thread_ids=["second"])
                inventory.load_runtime(db)
        self.assertEqual(set(inventory.sessions), {"second"})
        self.assertEqual(set(inventory.executions), {"second"})
        self.assertEqual(inventory.completion("second"), self.store.threads.get("second")["turn_completion"])
        status_reads = [sql for sql in queries if "last_tool_json" in sql or "execution_snapshots" in sql
                        or "c.completed_at" in sql]
        self.assertEqual(len(status_reads), 1, status_reads)

    def test_batch_matches_individual_reads_for_status_attention_and_lineage(self):
        for thread_id in ("parent", "running", "question", "result", "stale", "fork", "archived-fork"):
            self.register(thread_id, browser=True)
        group = self.store.threads.organization.create_project("Launch", str(self.root))
        self.store.threads.update("result", project_id=group["id"], pinned=True)
        self.store.threads.start_turn("result", prompt="Implement the change", turn_id="result-turn")
        self.store.threads.checkpoint("result", {"phase": "implementation", "summary": "Implemented."})
        checkpoint = self.store.threads.checkpoint("result", {"phase": "finished", "summary": "Delivered."})["checkpoint"]
        self.store.threads.finish_turn("result")
        completion = self.store.threads.get("result")["turn_completion"]
        self.store.threads.add_link("result", {"kind": "document", "target": "plan.md"})
        with self.store._connection() as db:
            db.execute("""INSERT INTO response_classification_cache
                (completion_id, checkpoint_id, model, policy_version, status, choice, confidence,
                 probabilities_json, attempts, updated_at)
                VALUES (?, ?, ?, ?, 'classified', 'done', 0.9, ?, 1, ?)""",
                (completion["id"], checkpoint["id"], MODEL, POLICY_VERSION, json.dumps({"done": 0.9}), self.now))
            db.execute("UPDATE sessions SET ended_at = ? WHERE session_id = 'parent'", (self.now,))
            db.execute("UPDATE sessions SET turn_active = 1 WHERE session_id = 'running'")
            db.execute("INSERT INTO dispatch_settings(thread_id, enabled) VALUES ('parent', 1)")
        self.store.threads.start_turn("stale", prompt="First", turn_id="old")
        self.store.threads.checkpoint("stale", {"phase": "planning", "summary": "Old plan."})
        self.now += 1
        self.store.threads.start_turn("stale", prompt="Second", turn_id="new")
        for thread_id in ("fork", "archived-fork"):
            self.store.threads.record_fork(thread_id, self.store.threads.get("parent"), turn_id="fork-point")
        self.store.threads.update("archived-fork", attention="archived", title="Renamed archived fork")
        self.runtime.loaded.add("parent")
        self.runtime.requests["approval"] = {"params": {"threadId": "question"}, "received_at": self.now}
        self.runtime.active["running"] = "live"
        for archived in (False, True):
            expected = [self.runtime.work_thread(thread["thread_id"], history=False)
                        for thread in self.store.threads.list(archived=archived)]
            self.assertEqual(self.runtime.list_work_threads(archived=archived), expected)

    def test_store_list_uses_the_same_batch_projection(self):
        self.register("a")
        self.register("b", cwd=self.root / "other")
        with self.store._connection() as db:
            batch = ThreadInventory(self.store.threads, db)
            actual = [batch.read(db, row) for row in batch.rows]
        self.assertEqual(actual, self.store.threads.list())
        with self.trace() as (queries, connections):
            self.assertEqual([thread["thread_id"] for thread in self.store.threads.list(cwd=str(self.root))], ["a"])
        self.assertEqual(len(connections), 1)
        # Execution evidence adds one indexed batch, independent of thread count.
        self.assertLessEqual(len(queries), 15)

    def test_inventory_does_not_resume_or_read_provider_conversations(self):
        self.register("saved", browser=True)
        with patch.object(self.runtime, "read", side_effect=AssertionError("provider read")), \
             patch.object(self.store, "get_session", side_effect=AssertionError("per-thread lookup")):
            self.assertEqual(self.runtime.list_work_threads()[0]["thread_id"], "saved")

    def test_invalidations_share_pending_inventory_and_refresh_after_completion(self):
        condition = threading.Condition()
        release = threading.Event()
        builds = 0
        waiters = 0

        def build_inventory(*, archived=False, cards_only=False):
            nonlocal builds
            self.assertTrue(cards_only)
            with condition:
                builds += 1
                generation = self.runtime.inventory_generation
                condition.notify_all()
            if not release.wait(5):
                raise TimeoutError("Inventory test did not release the pending build.")
            return [{"thread_id": "example", "title": f"Generation {generation}"}]

        with patch.object(self.runtime, "list_work_threads", side_effect=build_inventory), \
             ThreadPoolExecutor(max_workers=6) as readers:
            pending = [readers.submit(self.runtime.work_thread_inventory_response)]
            try:
                with condition:
                    self.assertTrue(condition.wait_for(lambda: builds == 1, timeout=5))
                first = self.runtime.inventory_builds[False]
                result = first.result

                def wait_for_inventory(*args, **kwargs):
                    nonlocal waiters
                    with condition:
                        waiters += 1
                        condition.notify_all()
                    return result(*args, **kwargs)

                with patch.object(first, "result", side_effect=wait_for_inventory):
                    for expected_waiters in range(1, 6):
                        self.runtime.inventory_changed()
                        pending.append(readers.submit(self.runtime.work_thread_inventory_response))
                        with condition:
                            self.assertTrue(condition.wait_for(
                                lambda: waiters >= expected_waiters or builds > 1, timeout=5))
                            self.assertEqual(builds, 1, "Invalidation started a duplicate pending inventory build.")
                    release.set()
                    results = [reader.result(timeout=5) for reader in pending]
            finally:
                release.set()

            self.assertTrue(all(value == results[0] for value in results))
            self.assertEqual(json.loads(results[0][0])["data"][0]["title"], "Generation 0")
            refreshed = self.runtime.work_thread_inventory_response()
            self.assertEqual(json.loads(refreshed[0])["data"][0]["title"], "Generation 5")
            self.assertNotEqual(refreshed[1], results[0][1])
            self.assertEqual(self.runtime.work_thread_inventory_response(), refreshed)
            self.assertEqual(builds, 2)

    def test_failed_inventory_build_is_retried_before_cache_reuse(self):
        with patch.object(self.runtime, "list_work_threads", side_effect=[
                RuntimeError("Inventory unavailable"), [{"thread_id": "example", "title": "Recovered"}]]) as build:
            with self.assertRaisesRegex(RuntimeError, "Inventory unavailable"):
                self.runtime.work_thread_inventory_response()
            recovered = self.runtime.work_thread_inventory_response()
            self.assertEqual(json.loads(recovered[0])["data"][0]["title"], "Recovered")
            self.assertEqual(self.runtime.work_thread_inventory_response(), recovered)
            self.assertEqual(build.call_count, 2)

    def test_concurrent_archive_cannot_split_the_inventory_snapshot(self):
        self.register("moving", browser=True)
        load = ThreadInventory.load_runtime

        def archive_then_load(inventory, db):
            def archive():
                with self.store._connection() as writer:
                    writer.execute("UPDATE work_threads SET attention = 'archived', title = 'Changed' WHERE thread_id = 'moving'")
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(archive).result(timeout=2)
            load(inventory, db)

        with patch.object(ThreadInventory, "load_runtime", archive_then_load):
            listed = self.runtime.list_work_threads()
        self.assertEqual(listed[0]["thread_id"], "moving")
        self.assertEqual(listed[0]["attention"], "now")
        self.assertNotEqual(listed[0]["title"], "Changed")
        self.assertEqual(self.runtime.list_work_threads(), [])
        self.assertEqual(self.runtime.list_work_threads(archived=True)[0]["title"], "Changed")

    def test_legacy_projection_preserves_the_read_snapshot_without_writing(self):
        self.register("legacy")
        with self.store._connection() as db:
            db.execute("DELETE FROM thread_organization WHERE thread_id = 'legacy'")
        base = ThreadInventory._base
        changed = False

        def write_after_snapshot(inventory, db):
            nonlocal changed
            data = base(inventory, db)
            if not changed:
                changed = True
                def rename():
                    with self.store._connection() as writer:
                        writer.execute("UPDATE work_threads SET title = 'New title' WHERE thread_id = 'legacy'")
                with ThreadPoolExecutor(max_workers=1) as executor:
                    executor.submit(rename).result(timeout=2)
            return data

        with patch.object(ThreadInventory, "_base", write_after_snapshot), \
             patch.object(self.store.threads.organization, "backfill", side_effect=AssertionError("global repair")):
            listed = self.runtime.list_work_threads()
        self.assertNotEqual(listed[0]["title"], "New title")
        self.assertEqual(self.runtime.list_work_threads()[0]["title"], "New title")
        with self.store._connection() as db:
            self.assertIsNone(db.execute("SELECT 1 FROM thread_organization WHERE thread_id = 'legacy'").fetchone())

    def test_open_inventory_uses_partial_index_and_reopened_result_keeps_receipts(self):
        self.register("history", browser=True)
        threads = self.store.threads
        threads.start_turn("history", prompt="Old request", turn_id="old")
        threads.checkpoint("history", {"phase": "finished", "summary": "Old result"})
        threads.finish_turn("history")
        threads.update("history", attention="archived")
        self.assertEqual(self.runtime.list_work_threads(), [])
        archived, = self.runtime.list_work_threads(archived=True)
        self.now += 86400
        threads.update("history", attention="now")
        with self.store.reading(), self.store._connection() as db:
            inventory = ThreadInventory(threads, db, cards_only=True)
            plan = db.execute("EXPLAIN QUERY PLAN " + inventory.selected, inventory.params).fetchall()
            self.assertTrue(any("threads_open_turns" in row[3] for row in plan), [row[3] for row in plan])
        reopened, = self.runtime.list_work_threads(cards_only=True)
        for key in ("thread_id", "checkpoint", "turn_completion", "unread", "unread_result"):
            self.assertEqual(reopened[key], archived[key])
        self.assertEqual(reopened["attention"], "now")
        self.assertEqual(self.runtime.list_work_threads(archived=True), [])

    def test_due_snoozes_still_wake_before_filtering_the_inventory(self):
        self.register("later")
        self.store.threads.update("later", snoozed_until=self.now + 10)
        self.now += 11
        listed = self.runtime.list_work_threads()
        self.assertEqual(listed[0]["attention"], "now")
        self.assertTrue(listed[0]["snooze_due"])
        self.assertTrue(listed[0]["needs_attention"])


if __name__ == "__main__":
    unittest.main()
