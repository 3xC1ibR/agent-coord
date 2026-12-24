"""The database rebuild leaves no deleted content and never touches a running runtime."""
from __future__ import annotations

from contextlib import closing
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
specification = importlib.util.spec_from_file_location(
    "compact_coordination_database", ROOT / "scripts/compact_coordination_database.py")
compaction = importlib.util.module_from_spec(specification)
specification.loader.exec_module(compaction)

from agent_coord.desktop_runtime import atomic_json, lock_file, runtime_directory
from agent_coord.store import CoordinationStore


class CompactionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.database = self.root / "state.sqlite3"
        self.credential = "launch-credential-" + os.urandom(16).hex()
        store = CoordinationStore(self.database)
        store.register(session_id="retained", client="codex", cwd=str(self.root), name="Retained")
        self.directory = runtime_directory(self.database)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""CREATE TABLE coordinator_commands (command_id TEXT PRIMARY KEY, channel TEXT NOT NULL,
                operation TEXT NOT NULL, value_json TEXT NOT NULL, outcome TEXT NOT NULL, result_json TEXT)""")
            # A table without any key: only its rowids record its order.
            db.execute("CREATE TABLE keyless (value TEXT)")
            db.executemany("INSERT INTO keyless(rowid,value) VALUES (?,?)", ((n * 7, str(n)) for n in range(1, 50)))
        value = json.dumps({"env": {"PROVIDER_API_KEY": self.credential, "PADDING": "x" * 9000}})
        with closing(sqlite3.connect(self.database)) as db:
            for number in range(20):
                with db:
                    db.execute("INSERT INTO coordinator_commands VALUES (?,'c','open',?,'pending',NULL)",
                               (f"open:{number}", value))
                with db:
                    db.execute("UPDATE coordinator_commands SET outcome='written', value_json='{}'")
        self.assertTrue(self.present())

    def present(self):
        return [path.name for path in self.root.rglob("*") if path.is_file()
                and self.credential.encode() in path.read_bytes()]

    def rows(self):
        with closing(sqlite3.connect(self.database)) as db:
            return {table: db.execute(f"SELECT rowid,* FROM {table}").fetchall()
                    for table in ("sessions", "keyless", "coordinator_commands")}

    def test_rebuild_removes_deleted_content_and_retains_rows_and_order(self):
        before = self.rows()
        # Another process, such as a job supervisor, can keep an idle handle.
        with closing(sqlite3.connect(self.database)) as idle:
            idle.execute("SELECT count(*) FROM sessions").fetchone()
            result = compaction.run(self.database, apply=True)
            self.assertEqual(idle.execute("SELECT count(*) FROM keyless").fetchone()[0], 49)
        self.assertEqual(result["status"], "compacted")
        self.assertEqual(self.present(), [])
        self.assertEqual(self.rows(), before)
        self.assertEqual([path for path in self.root.iterdir() if path.name.startswith(".compaction-")], [])
        store = CoordinationStore(self.database)
        store.register(session_id="later", client="codex", cwd=str(self.root), name="Later")
        with closing(sqlite3.connect(self.database)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_running_runtime_or_transport_refuses_without_change(self):
        transport = self.directory / "provider-transport"
        transport.mkdir()
        content = self.database.read_bytes()
        for path in (self.directory / "owner.lock", transport / "owner.lock"):
            with self.subTest(lock=path.parent.name):
                descriptor = lock_file(path)
                try:
                    with self.assertRaisesRegex(compaction.CompactionRefused, "still running"):
                        compaction.run(self.database, apply=True)
                    self.assertFalse(compaction.run(self.database, apply=False)["runtime_stopped"])
                finally:
                    os.close(descriptor)
        self.assertEqual(self.database.read_bytes(), content)
        self.assertTrue(compaction.run(self.database, apply=False)["runtime_stopped"])

    def test_unsettled_launch_of_an_earlier_version_refuses(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""INSERT INTO coordinator_commands VALUES ('open:raw','c','open','{"env": {}}','pending',NULL)""")
            db.execute("""INSERT INTO coordinator_commands
                VALUES ('open:digest','c','open','{"specification": "sha256:00"}','pending',NULL)""")
        self.assertEqual(compaction.run(self.database, apply=False)["raw_launches"], 1)
        with self.assertRaisesRegex(compaction.CompactionRefused, "unsettled launch"):
            compaction.run(self.database, apply=True)

    def test_only_a_settled_rollback_snapshot_is_removed(self):
        snapshot = self.directory / "update-backup.sqlite3"
        for phase, status in (("prepared", "retained"), ("committed", "removed")):
            with self.subTest(phase=phase):
                snapshot.write_bytes(self.credential.encode())
                atomic_json(self.directory / "update-backup.json", {"id": "update"})
                atomic_json(self.directory / "update.json", {"id": "update", "phase": phase, "updated_at": time.time()})
                self.assertEqual(compaction.run(self.database, apply=True)["rollback_snapshot"], status)
                self.assertEqual(snapshot.exists(), status == "retained")
        self.assertEqual(self.present(), [])


if __name__ == "__main__":
    unittest.main()
