from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))
from agent_coord import artifact_retention, provider_retention, submission_receipts
from agent_coord.codex_app_server import BrowserNotSubmittedError
from agent_coord.store import CoordinationError, CoordinationStore
from agent_coord.submission_receipts import SubmissionReceipts, release_aged_content

DAY = 86400.0
IMAGE = {"name": "photograph.png", "url": "data:image/png;base64," + "A" * 60_000}


class ReceiptRetentionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.database = Path(temporary.name).resolve() / "state.sqlite3"
        self.store = CoordinationStore(self.database)
        with self.store._connection() as db:
            db.execute("CREATE TABLE browser_sessions(thread_id TEXT PRIMARY KEY)")
            db.execute("INSERT INTO browser_sessions VALUES ('conversation')")
        self.receipts = SubmissionReceipts(self.store)
        self.runtime = artifact_retention.runtime_directory_path(self.database)
        self.runtime.mkdir(parents=True, exist_ok=True)
        self.later = time.time() + 2 * DAY

    def body(self, key, **fields):
        return {"requestId": key, "message": "Describe this photograph", "images": [IMAGE], **fields}

    def result(self, key):
        return {"turn": {"id": "turn-" + key, "status": "inProgress",
                         "items": [{"type": "userMessage", "content": [IMAGE]}]},
                "acceptedMessage": {"turnId": "turn-" + key, "text": "Describe this photograph"}}

    def submit(self, key, **fields):
        return self.receipts.run("conversation", self.body(key, **fields), lambda: self.result(key))

    def row(self, key):
        with self.store.reading(), self.store._connection() as db:
            return dict(db.execute("SELECT * FROM browser_submission_receipts WHERE request_id=?", (key,)).fetchone())

    def test_the_daily_run_releases_images_and_echoed_items_of_old_completed_receipts(self):
        self.submit("old")
        before = self.row("old")
        accepted = self.receipts.accepted("conversation", {"turns": [{"id": "turn-old"}]})
        clock = patch.object(provider_retention.time, "time", return_value=self.later)
        with clock:
            report = provider_retention.run_automatic(self.store, self.database)
        after = self.row("old")
        self.assertEqual(report["submission-receipts"]["summary"]["receipts"], 1)
        self.assertGreater(len(before["payload_json"]) + len(before["result_json"]), 120_000)
        self.assertLess(len(after["payload_json"]) + len(after["result_json"]), 1_000)
        self.assertEqual(json.loads(after["payload_json"])["body"]["message"], "Describe this photograph")
        for field in ("payload_hash", "state", "created_at", "updated_at", "error"):
            self.assertEqual(after[field], before[field])
        self.assertEqual(self.receipts.accepted("conversation", {"turns": [{"id": "turn-old"}]}), accepted)
        self.assertEqual(accepted[0]["text"], "Describe this photograph")
        entry = artifact_retention.read_journal(self.runtime)[-1]
        self.assertEqual((entry["operation"], entry["outcome"]), ("submission-receipts", "completed"))

    def test_a_retry_after_release_is_recognized_and_not_sent_again(self):
        self.submit("old")
        release_aged_content(self.store, now=self.later)
        retried = self.receipts.run("conversation", self.body("old"), lambda: self.fail("Submitted twice"))
        self.assertEqual(retried["turn"], {"id": "turn-old", "status": "inProgress", "items": []})
        with self.assertRaisesRegex(CoordinationError, "different input"):
            self.receipts.run("conversation", self.body("old", message="Another"), lambda: self.fail("Submitted"))

    def test_recent_and_unfinished_receipts_keep_everything(self):
        self.submit("recent")
        with self.assertRaises(BrowserNotSubmittedError):
            self.receipts.run("conversation", self.body("rejected"),
                              lambda: (_ for _ in ()).throw(BrowserNotSubmittedError("Not sent")))
        with self.assertRaises(CoordinationError):
            self.receipts.run("conversation", self.body("uncertain"),
                              lambda: (_ for _ in ()).throw(RuntimeError("Connection lost")))
        before = {key: self.row(key) for key in ("recent", "rejected", "uncertain")}
        self.assertEqual(before["uncertain"]["state"], "uncertain")
        self.assertEqual(release_aged_content(self.store)["receipts"], 0)
        with self.store._connection() as db:
            db.execute("UPDATE browser_submission_receipts SET updated_at=? WHERE request_id='recent'", (self.later,))
        before["recent"] = self.row("recent")
        self.assertEqual(release_aged_content(self.store, now=self.later)["receipts"], 0)
        self.assertEqual({key: self.row(key) for key in before}, before)

    def test_long_text_is_kept_and_a_second_run_writes_nothing(self):
        text = "Evidence. " * 2_000
        self.receipts.run("conversation", {"requestId": "text", "message": text}, lambda: {"turn": {"id": "turn-text"}})
        self.submit("old")
        self.assertEqual(release_aged_content(self.store, now=self.later)["receipts"], 1)
        self.assertEqual(json.loads(self.row("text")["payload_json"])["body"]["message"], text)
        with patch.object(self.store, "database_operation", side_effect=AssertionError("wrote again")):
            self.assertEqual(release_aged_content(self.store, now=self.later)["candidates"], 0)

    def test_inspection_reports_without_changing_and_a_time_limit_continues_later(self):
        for key in ("one", "two"):
            self.submit(key)
        plan = provider_retention.plan_receipts(self.store, now=self.later)
        self.assertEqual(plan["candidates"], 2)
        self.assertGreater(plan["releasable_bytes"], 240_000)
        self.assertGreater(len(self.row("one")["payload_json"]), 60_000)
        stopped = release_aged_content(self.store, now=self.later, deadline=time.monotonic() - 1)
        self.assertEqual((stopped["complete"], stopped["receipts"]), (False, 0))
        self.assertEqual(release_aged_content(self.store, now=self.later)["receipts"], 2)

    def test_an_unreadable_receipt_is_left_alone_and_does_not_stop_the_others(self):
        self.submit("damaged")
        self.submit("old")
        with self.store._connection() as db:
            db.execute("UPDATE browser_submission_receipts SET payload_json=? WHERE request_id='damaged'", ("{" * 9_000,))
        before = self.row("damaged")
        report = provider_retention.release_receipts(self.store, self.runtime, now=self.later)
        self.assertEqual((report["status"], report["summary"]["unreadable"], report["summary"]["receipts"]), ("failed", 1, 1))
        self.assertEqual(self.row("damaged"), before)

    def test_a_database_without_receipts_is_not_an_error(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CoordinationStore(Path(directory) / "state.sqlite3")
            self.assertEqual(submission_receipts.release_aged_content(store)["receipts"], 0)


if __name__ == "__main__":
    unittest.main()
