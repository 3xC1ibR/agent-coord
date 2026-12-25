from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"
sys.path.insert(0, str(SCRIPTS))

from agent_coord.store import CoordinationStore

# A daemon thread stops in the middle of a read while the main thread exits.
# atexit runs in reverse order, so `report` runs after the connection cleanup.
EXIT_DURING_READ = """
import atexit, sys, threading
connections = []
def report():
    try:
        connections[0].execute("SELECT 1").fetchone()
        print("open")
    except Exception as error:
        print(type(error).__name__)
atexit.register(report)
sys.path.insert(0, sys.argv[1])
from agent_coord.store import CoordinationStore
store = CoordinationStore(sys.argv[2])
reading, hold = threading.Event(), threading.Event()
def read():
    connect = store.search_store._readonly_connection if sys.argv[3] == "search" else store._connection
    with connect():
        pass
    with connect() as db:
        connections.append(db)
        if sys.argv[4] == "idle":
            pass
        else:
            reading.set()
            hold.wait()
    reading.set()
    hold.wait()
threading.Thread(target=read, daemon=True).start()
reading.wait(20)
"""


class ConnectionExitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name).resolve() / "state.sqlite3"

    def exit_during(self, kind, state):
        environment = {name: value for name, value in os.environ.items() if not name.startswith("AGENT_COORD_")}
        result = subprocess.run(
            [sys.executable, "-c", EXIT_DURING_READ, str(SCRIPTS), str(self.path), kind, state],
            capture_output=True, text=True, timeout=60, env=environment)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_exit_leaves_a_connection_in_use_open(self):
        for kind in ("store", "search"):
            with self.subTest(kind):
                self.assertEqual(self.exit_during(kind, "active"), "open")

    def test_exit_closes_an_idle_connection(self):
        for kind in ("store", "search"):
            with self.subTest(kind):
                self.assertEqual(self.exit_during(kind, "idle"), "ProgrammingError")


class SearchConnectionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = CoordinationStore(Path(temporary.name).resolve() / "state.sqlite3")
        self.addCleanup(self.store.close_idle_connections)
        self.search = self.store.search_store

    def on_thread(self, target):
        failures = []

        def run():
            try:
                target()
            except BaseException as error:
                failures.append(error)
        thread = threading.Thread(target=run)
        thread.start()
        self.addCleanup(thread.join, 20)
        return thread, failures

    def test_closing_the_store_lets_a_running_search_finish(self):
        reading, closed = threading.Event(), threading.Event()
        holders = []

        def read():
            with self.search._readonly_connection() as db:
                holders.append(self.search._read_local.holder)
                rows = db.execute("WITH RECURSIVE n(v) AS (SELECT 1 UNION ALL SELECT v+1 FROM n WHERE v<50) SELECT v FROM n")
                next(rows)
                reading.set()
                self.assertTrue(closed.wait(20))
                self.assertEqual(len(rows.fetchall()), 49)
            self.assertIsNone(holders[0].connection)
            with self.search._readonly_connection() as db:
                self.assertEqual(db.execute("SELECT 1").fetchone()[0], 1)

        thread, failures = self.on_thread(read)
        self.assertTrue(reading.wait(20))
        self.search.close()
        closed.set()
        thread.join(20)
        self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])

    def test_a_search_connection_closes_with_its_thread(self):
        closers = []

        def read():
            with self.search._readonly_connection():
                closers.append(self.search._read_local.holder.closer)

        for _ in range(3):
            thread, failures = self.on_thread(read)
            thread.join(20)
            self.assertEqual(failures, [])
        self.assertEqual([closer.alive for closer in closers], [False] * 3)
        self.assertEqual(len(self.search._reader_holders), 0)


if __name__ == "__main__":
    unittest.main()
