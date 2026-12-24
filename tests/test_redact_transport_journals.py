import fcntl
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))
from agent_coord import provider_transport

SPECIFICATION = importlib.util.spec_from_file_location(
    "redact_transport_journals", Path(__file__).resolve().parents[1] / "scripts/redact_transport_journals.py")
redaction = importlib.util.module_from_spec(SPECIFICATION)
SPECIFICATION.loader.exec_module(redaction)


class RedactTransportJournalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.credential = "journal-credential-" + os.urandom(16).hex()

    def generation(self, *, retired=True):
        """Write a journal as an owner without the fix did, then end that owner."""
        identity = str(uuid.uuid4())
        journal = provider_transport.Journal(self.directory / "generations" / identity)
        value = {"args": ["provider"], "env": {"PROVIDER_API_KEY": self.credential, "PADDING": "x" * 6000}, "cwd": "/"}
        with journal.db:
            for index in range(40):
                journal.db.execute("INSERT INTO channels VALUES (?,?,?,'running')",
                                   (f"claude:{index}", provider_transport.encode(value), index))
                journal.db.execute("INSERT INTO commands VALUES (?,?,'write','sha256:0','written',NULL)",
                                   (f"command:{index}", f"claude:{index}"))
            journal.db.execute("DELETE FROM commands WHERE command_id IN ('command:3','command:4')")
            # Closed channels blank the column, which leaves the value in free pages.
            journal.db.execute("UPDATE channels SET state='closed',specification='' WHERE pid<30")
        for index in range(20):
            journal.append("claude:35", "stdout", f"output {index}\n")
        journal.close()
        if retired:
            record = self.directory / "retired" / identity
            record.mkdir(parents=True)
            (record / "owner.json").write_text("{}")
        return self.directory / "generations" / identity / "transport.sqlite3", value

    def contents(self, journal):
        return b"".join(path.read_bytes() for path in journal.parent.rglob("*") if path.is_file())

    def retained(self, journal):
        with redaction.closing(sqlite3.connect(journal)) as db:
            return redaction.fingerprint(db)

    def test_report_changes_nothing(self):
        journal, _ = self.generation()
        before = journal.read_bytes()
        self.assertEqual(redaction.run(self.directory, apply=False)[0]["raw_specifications"], 10)
        self.assertEqual(journal.read_bytes(), before)

    def test_values_leave_every_page_and_recovery_data_is_identical(self):
        journal, value = self.generation()
        self.assertIn(self.credential.encode(), self.contents(journal))
        before = self.retained(journal)
        result = redaction.run(self.directory, apply=True)[0]
        self.assertEqual((result["status"], result["variables_in_retained_events"]), ("redacted", []))
        self.assertNotIn(self.credential.encode(), self.contents(journal))
        self.assertEqual([path.name for path in journal.parent.iterdir()], ["transport.sqlite3"])
        self.assertEqual(self.retained(journal), before)
        self.assertEqual(journal.stat().st_mode & 0o777, 0o600)
        with redaction.closing(sqlite3.connect(journal)) as db:
            self.assertEqual(db.execute("SELECT DISTINCT specification FROM channels WHERE state='running'").fetchall(),
                             [(provider_transport.content_digest(value),)])
        self.assertEqual(redaction.run(self.directory, apply=True)[0]["raw_specifications"], 0)

    def test_current_owner_and_unrecorded_generations_are_never_opened(self):
        current, _ = self.generation()
        unrecorded, _ = self.generation(retired=False)
        (self.directory / "owner.json").write_text(json.dumps({"instance": uuid.UUID(current.parent.name).hex}))
        before = current.read_bytes(), unrecorded.read_bytes()
        with (self.directory / "owner.lock").open("a") as guard:
            fcntl.flock(guard, fcntl.LOCK_EX)
            statuses = {result["status"] for result in redaction.run(self.directory, apply=True)}
        self.assertEqual(statuses, {"skipped: current owner", "skipped: no retirement record"})
        self.assertEqual((current.read_bytes(), unrecorded.read_bytes()), before)

    def test_mismatched_recovery_data_leaves_the_original(self):
        journal, _ = self.generation()
        original, calls = redaction.fingerprint, []

        def altered(db):
            calls.append(None)
            return {**original(db), **({"commands": "altered"} if len(calls) == 2 else {})}

        before = journal.read_bytes()
        redaction.fingerprint = altered
        self.addCleanup(setattr, redaction, "fingerprint", original)
        self.assertEqual(redaction.run(self.directory, apply=True)[0]["status"], "refused")
        self.assertEqual(journal.read_bytes(), before)
        self.assertFalse([path for path in journal.parent.iterdir() if path.name.startswith(".redaction-")])


if __name__ == "__main__":
    unittest.main()
