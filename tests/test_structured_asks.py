"""Structured ask migrations, validation, exact delivery and public contracts."""
import json
import os
from unittest import TestCase
from unittest.mock import patch

import test_asks
from daily_retro_schema import DAILY_RETRO, DAILY_VALUES
from agent_coord.ask_fields import normalize_fields, validate_values
from agent_coord.cli import _parser, run as cli_run
from agent_coord.checkpoint_mcp import ask_human
from agent_coord.store import CoordinationError, CoordinationStore


class StructuredAskTests(TestCase):
    setUp = test_asks.AskStoreTests.setUp

    def test_daily_retro_round_trip_summary_wait_and_exact_wake_json(self):
        ask = self.store.asks.create("asker", "Daily Retro", blocking=True, fields=DAILY_RETRO)
        self.assertEqual(len(ask["fields"]), 10)
        self.assertEqual(ask["fields"][8]["type"], "boolean")
        self.assertTrue(all(field["label"] and field["name"] for field in ask["fields"]))
        self.assertEqual(ask["fields"][5]["default"], 50)
        self.assertIsNone(ask["values"])
        values = {**DAILY_VALUES, "energy": "8", "real_food_with_dose": "false"}
        saved = self.store.asks.resolve(ask["id"], "answered", values=values, note="Saved")
        self.assertEqual(saved["values"], DAILY_VALUES)
        for fragment in ("50 mg", "100%", "8/10", "No"):
            self.assertIn(fragment, saved["answer"])
        body = self.store.inbox("asker", mark_delivered=False)[0]["body"]
        self.assertIn(saved["answer"], body)
        self.assertEqual(json.loads(body.split("\n\nValues: ")[1]), DAILY_VALUES)
        self.assertEqual(self.store.asks.wait(ask["id"], "asker")["values"], DAILY_VALUES)
        reopened = CoordinationStore(self.store.database_path)
        for record in (reopened.asks.get(ask["id"]), reopened.asks.show(ask["id"]), reopened.asks.list(status="resolved")[0]):
            self.assertEqual(record["values"], DAILY_VALUES)

    def test_all_types_required_bounds_options_and_aliases(self):
        fields = normalize_fields([
            dict(key="text", name="Text", type="text", required=True, description="Help"),
            dict(id="textarea", type="textarea"), dict(id="number", type="number", min=0, max=2, step=.5),
            dict(id="rating", type="rating", min=1, max=10), dict(id="boolean", type="boolean"),
            dict(id="select", type="select", options=["a", {"value": "b", "label": "Second"}]),
            dict(id="time", type="time"), dict(id="date", type="date")])
        values = dict(text="Keep", textarea="A\nB", number="1.5", rating="8", boolean=False, select="b", time="08:30", date="2026-12-08")
        self.assertEqual(validate_values(fields, values), {**values, "number": 1.5, "rating": 8})
        self.assertEqual(fields[0]["help_text"], "Help")
        for change in ({"text": None}, {"number": 3}, {"number": True}, {"number": "nan"}, {"rating": 0},
                       {"boolean": 2}, {"select": "c"}, {"time": "yesterday"}, {"date": "2026-02-30"}, {"other": 1}):
            with self.subTest(change=change), self.assertRaises(CoordinationError):
                validate_values(fields, {**values, **change})
        self.assertEqual(validate_values(fields, {"text": "Only", "number": None}), {"text": "Only", "number": None})
        ask = self.store.asks.create("asker", "Required", blocking=True, fields=fields)
        with self.assertRaises(CoordinationError):
            self.store.asks.resolve(ask["id"], "answered", answer="Skip fields")
        self.assertEqual(self.store.asks.resolve(ask["id"], "dismissed")["status"], "resolved")

    def test_invalid_definitions_are_rejected_before_write(self):
        for fields in ({}, "bad", [dict(id="x", type="file")], [dict(id="x")]*2, [dict(id=str(i)) for i in range(65)],
                       [dict(id="x", type="number", min=10, max=1)], [dict(id="x", step=0)],
                       [dict(id="x", required="yes")], [dict(id="x", type="number", default="bad")]):
            with self.subTest(fields=fields), self.assertRaises(CoordinationError):
                self.store.asks.create("asker", "Bad", blocking=True, fields=fields)
        self.assertEqual(self.store.asks.list(), [])

    def test_cli_accepts_array_or_data_schema_and_mcp_wait_returns_values(self):
        with patch.dict(os.environ, {"AGENT_COORD_SESSION_ID": "asker"}):
            for index, fields in enumerate((DAILY_RETRO, DAILY_RETRO["fields"])):
                ask = cli_run(_parser().parse_args(["--db", str(self.store.database_path), "ask", "--blocking", "--fields-json", json.dumps(fields), f"Daily {index}"]))
                self.assertEqual(len(ask["fields"]), 10)
            original_wait = self.store.asks.wait
            def wait(ask_id, session_id, **kwargs):
                self.store.asks.resolve(ask_id, "answered", values=DAILY_VALUES)
                return original_wait(ask_id, session_id, **kwargs)
            with patch.object(self.store.asks, "wait", side_effect=wait):
                result = ask_human(dict(question="MCP Retro", blocking=True, fields=DAILY_RETRO, wait_seconds=1), store=self.store)
            self.assertEqual(result["values"], DAILY_VALUES)
            self.assertIn("50 mg", result["answer"])

    def test_legacy_records_and_migration_remain_nullable(self):
        with self.store._connection() as db:
            db.execute("ALTER TABLE asks DROP COLUMN fields_json")
            db.execute("ALTER TABLE asks DROP COLUMN values_json")
        reopened = CoordinationStore(self.store.database_path)
        for question, extra in (("Free", dict(answer="Proceed")), ("Options", dict(option="A"))):
            ask = reopened.asks.create("asker", question, blocking=True, options=["A", "B"] if "option" in extra else None)
            saved = reopened.asks.resolve(ask["id"], "answered", **extra)
            self.assertIsNone(saved["fields"])
            self.assertIsNone(saved["values"])


class StructuredAskWakeTests(TestCase):
    setUp = test_asks.AskAttentionTests.setUp

    def test_reopened_quiet_thread_receives_one_provider_wake_with_typed_values(self):
        self.sessions.update_work_thread(self.thread, {"attention": "archived", "quiet": True})
        ask = self.store.asks.create(self.thread, "Daily Retro", blocking=True, fields=DAILY_RETRO)
        self.sessions.update_work_thread(self.thread, {"attention": "now", "quiet": False})
        self.store.asks.resolve(ask["id"], "answered", values=DAILY_VALUES)
        self.sessions.inbox_wake.process_once()
        self.sessions.inbox_wake.process_once()
        turns = self.sessions.rpc.threads[self.thread]["turns"]
        self.assertEqual(len(turns), 1)
        prompt = turns[0]["items"][0]["content"][0]["text"]
        self.assertIn("50 mg", prompt)
        body = json.loads(prompt.splitlines()[-1])["body"]
        self.assertEqual(json.loads(body.split("\n\nValues: ")[1]), DAILY_VALUES)
        self.assertFalse(self.sessions.work_thread(self.thread, history=False)["quiet"])
