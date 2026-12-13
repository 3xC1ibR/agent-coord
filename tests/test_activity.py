"""Activity evidence remains local, scoped, reproducible, and human-attributed."""
import json
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

from agent_coord.activity import (ActivityStore, CLIENT_DEVICE, DEVICE_CLASSES, DISPLAY_MODES, METRICS,
                                  client_device_fields)
from agent_coord.app_control import AppControl
from agent_coord.store import CoordinationError, CoordinationStore


class ActivityTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.base = 1_700_000_000.0
        self.now = self.base
        self.store = CoordinationStore(self.root / "state.sqlite3", clock=lambda: self.now)
        self.activity = ActivityStore(self.store)
        self.register("one")
        self.now += 1000

    def register(self, thread_id, *, cwd=None, project_cwd=None):
        self.store.register(session_id=thread_id, client="codex", cwd=str(cwd or self.root),
                            project_cwd=project_cwd, name="Thread " + thread_id)

    def event(self, kind, second, thread_id="one", **kwargs):
        return self.activity.record(kind, thread_id, occurred_at=self.base + second, **kwargs)

    def query(self, **kwargs):
        return self.activity.query(**{"start": self.base, "end": self.now, **kwargs})

    def test_turn_lifecycle_is_atomic_idempotent_and_metadata_only(self):
        self.store.threads.update("one", title="Worker", domain="backend")
        group = self.store.threads.organization.create_project("Campaign")
        self.store.threads.update("one", project_id=group["id"])
        started = self.now
        self.store.threads.start_turn("one", turn_id="turn-1", prompt="private prompt",
                                      notification_context={"origin": "user"})
        self.now += 2
        self.store.threads.start_turn("one", turn_id="turn-1")
        self.store.threads.update("one", title="Renamed")
        ended = self.now
        self.store.threads.finish_turn("one", turn_id="turn-1")
        self.now += 1
        self.store.threads.finish_turn("one", turn_id="turn-1", status="failed")
        self.store.threads.start_turn("one", turn_id="turn-1")
        events = self.query()["events"]
        self.assertEqual([e["kind"] for e in events], ["turn_started", "turn_ended"])
        self.assertEqual([e["occurred_at"] for e in events], [started, ended])
        self.assertEqual({e["turn_id"] for e in events}, {"turn-1"})
        self.assertTrue(all(e["actor"] == "agent" and e["source"] == "turn_lifecycle" for e in events))
        self.assertEqual(events[1]["details"], {"started_at": started, "native_turn_id": "turn-1",
                                                "trigger": "human", "origin": "user", "status": "completed"})
        self.assertEqual(events[0]["snapshot"]["title"], "Worker")
        self.assertEqual(events[1]["snapshot"]["title"], "Renamed")
        self.assertEqual(events[0]["snapshot"]["group_id"], group["id"])
        self.assertEqual(events[0]["snapshot"]["client"], "codex")
        self.assertEqual(events[0]["snapshot"]["project"], str(self.root))
        self.assertIn("forked_from_thread_id", events[0]["snapshot"])
        self.assertIn("created_by_thread_id", events[0]["snapshot"])
        self.assertNotIn("private prompt", json.dumps(events))
        self.assertEqual(self.query()["totals"], dict.fromkeys(METRICS, 0))
        self.assertEqual(self.query()["groups"], [])

    def test_turn_statuses_unknown_and_terminal_identity(self):
        for status in ("completed", "failed", "interrupted"):
            self.store.threads.start_turn("one")
            self.now += 1
            self.store.threads.finish_turn("one", status="inProgress")
            self.store.threads.finish_turn("one", status=status)
            self.store.threads.finish_turn("one", status=status)
        self.now += 1
        events = self.query()["events"]
        starts = [e for e in events if e["kind"] == "turn_started"]
        ends = [e for e in events if e["kind"] == "turn_ended"]
        self.assertEqual(len(starts), 3)
        self.assertEqual(len({e["turn_id"] for e in starts}), 3)
        self.assertEqual([e["turn_id"] for e in starts], [e["turn_id"] for e in ends])
        self.assertEqual([e["details"]["status"] for e in ends], ["completed", "failed", "interrupted"])
        self.assertTrue(all(e["details"]["trigger"] == "unknown" and e["details"]["native_turn_id"] is None for e in events))

    def test_turn_trigger_context_is_not_changed_by_human_steering(self):
        for origin, trigger in (("user", "human"), ("coordination", "inbox"),
                                ("dispatch", "inbox"), ("schedule", "schedule"), ("agent", "agent")):
            self.store.threads.remember_notification_context("one", origin, {"origin": origin})
            self.store.threads.start_turn("one", turn_id=origin)
            self.store.threads.user_turn_context("one", origin)
            self.store.threads.finish_turn("one", turn_id=origin)
            self.now += 1
            pair = [e for e in self.query()["events"] if e["turn_id"] == origin]
            self.assertEqual([e["details"]["trigger"] for e in pair], [trigger, trigger])

    def test_overlapping_turns_reconstruct_running_threads(self):
        self.register("two")
        self.store.threads.start_turn("one", turn_id="first")
        self.now += 1
        self.store.threads.start_turn("two", turn_id="second")
        self.now += 1
        self.store.threads.finish_turn("one", turn_id="first")
        self.now += 1
        self.store.threads.finish_turn("two", turn_id="second")
        self.now += 1
        active, counts = set(), []
        for event in self.query()["events"]:
            key = event["thread_id"], event["turn_id"]
            if event["kind"] == "turn_started":
                active.add(key)
            else:
                active.discard(key)
            counts.append(len({thread for thread, _ in active}))
        self.assertEqual(counts, [1, 2, 1, 0])

    def test_turn_occurrence_times_survive_delayed_persistence(self):
        start = self.now - 100
        end = self.now - 10
        self.store.threads.start_turn("one", turn_id="delayed", occurred_at=start)
        self.store.threads.finish_turn("one", turn_id="delayed", occurred_at=end)
        self.now += 1
        events = self.query()["events"]
        self.assertEqual([e["occurred_at"] for e in events], [start, end])
        self.assertTrue(all(e["received_at"] > e["occurred_at"] for e in events))
        self.assertEqual(events[1]["details"]["started_at"], start)

    def test_turn_record_failure_preserves_lifecycle_and_rolls_back_only_telemetry(self):
        recorder = self.store.threads.activity.record_turn
        for index, failure in enumerate((RuntimeError("write failed"), CoordinationError("invalid metadata"),
                                         sqlite3.IntegrityError("constraint failed"))):
            with self.subTest(failure=type(failure).__name__):
                def record_then_fail(db, *args, **kwargs):
                    recorder(db, *args, **kwargs)
                    db.execute("UPDATE activity_settings SET enabled=0 WHERE id=1")
                    raise failure

                turn_id = "recording-failure-" + str(index)
                started_at = self.now
                with patch.object(self.store.threads.activity, "record_turn", side_effect=record_then_fail):
                    with self.assertLogs("agent_coord.threads", level="ERROR") as logs:
                        self.store.threads.start_turn("one", turn_id=turn_id)
                    self.assertIn("turn_started", logs.output[0])
                    thread = self.store.threads.get("one")
                    self.assertEqual(thread["turn_id"], turn_id)
                    self.assertEqual(thread["turn_started_at"], started_at)
                    self.now += 1
                    with self.assertLogs("agent_coord.threads", level="ERROR") as logs:
                        self.store.threads.finish_turn("one", turn_id=turn_id, status="failed")
                    self.assertIn("turn_ended", logs.output[0])
                thread = self.store.threads.get("one")
                self.assertEqual(thread["updated_at"], self.now)
                self.assertEqual(thread["turn_completion"]["status"], "failed")
                self.assertEqual(thread["turn_completion"]["completed_at"], self.now)
                self.assertEqual(self.store.threads.completion_cursor(), index + 1)
                self.assertTrue(self.activity.settings()["enabled"])
                self.now += 1
                self.assertEqual(self.query()["events"], [])
        # A successful subsequent turn proves savepoints were released and
        # recording was not disabled by the failing recorder's partial writes.
        self.store.threads.start_turn("one", turn_id="recovered")
        self.store.threads.finish_turn("one", turn_id="recovered")
        self.now += 1
        self.assertEqual([e["kind"] for e in self.query()["events"]], ["turn_started", "turn_ended"])

    def test_repeated_turn_start_with_changed_time_or_context_keeps_original_event(self):
        started_at = self.now
        self.store.threads.start_turn("one", turn_id="same", notification_context={"origin": "coordination"})
        self.now += 1
        self.store.threads.start_turn("one", turn_id="same", occurred_at=self.now,
                                      notification_context={"origin": "user"})
        self.assertEqual(self.store.threads.get("one")["turn_started_at"], started_at)
        events = self.query()["events"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["occurred_at"], started_at)
        self.assertEqual(events[0]["details"]["trigger"], "inbox")

    def test_replayed_turn_start_metadata_conflict_cannot_abort_lifecycle(self):
        self.store.threads.start_turn("one", turn_id="original", notification_context={"origin": "coordination"})
        self.now += 1
        self.store.threads.start_turn("one", turn_id="intervening")
        self.now += 1
        with self.assertLogs("agent_coord.threads", level="ERROR") as logs:
            self.store.threads.start_turn("one", turn_id="original", occurred_at=self.now,
                                          notification_context={"origin": "user"})
        self.assertIn("Event ID already belongs to different activity", logs.output[0])
        self.assertEqual(self.store.threads.get("one")["turn_id"], "original")
        self.assertEqual(self.store.threads.get("one")["turn_started_at"], self.now)
        self.store.threads.finish_turn("one", turn_id="original")
        self.assertEqual(self.store.threads.completion_cursor(), 1)
        self.now += 1
        events = self.query()["events"]
        self.assertEqual([e["turn_id"] for e in events if e["kind"] == "turn_started"], ["original", "intervening"])

    def test_turn_pause_clear_stale_completion_and_range_boundary(self):
        self.store.threads.start_turn("one", turn_id="first")
        self.now += 1
        self.store.threads.finish_turn("one", turn_id="older", status="failed")
        self.assertEqual(self.store.threads.completion_cursor(), 0)
        self.activity.configure(False)
        self.store.threads.finish_turn("one", turn_id="first")
        self.activity.configure(True)
        self.store.threads.start_turn("one", turn_id="second")
        cutoff = self.now
        self.now += 2
        self.store.threads.finish_turn("one", turn_id="second", status="interrupted")
        self.now += 1
        result = self.query(start=cutoff + 1)
        self.assertEqual([e["kind"] for e in result["events"]], ["turn_ended"])
        self.assertEqual(result["events"][0]["details"]["started_at"], cutoff)
        self.activity.clear()
        self.store.threads.finish_turn("one", turn_id="second")
        self.store.threads.start_turn("one", turn_id="second")
        self.assertEqual(self.query()["events"], [])

    def test_turn_filter_preserves_pagination_and_human_summary(self):
        self.store.threads.start_turn("one", turn_id="work")
        self.now += 1
        self.activity.record("message_submitted", "one")
        self.store.threads.finish_turn("one", turn_id="work")
        self.now += 1
        self.activity.record("decision_submitted", "one")
        self.now += 1
        first = self.query(include_turns=False, limit=1)
        second = self.query(include_turns=False, limit=1, cursor=first["next_cursor"])
        self.assertEqual([e["kind"] for e in first["events"] + second["events"]],
                         ["message_submitted", "decision_submitted"])
        self.assertIsNone(second["next_cursor"])
        self.assertEqual(self.query()["totals"], first["totals"])
        with self.assertRaises(CoordinationError):
            self.query(include_turns=True, cursor=first["next_cursor"])
        with self.assertRaises(CoordinationError):
            self.query(include_turns="false")
        with self.assertRaises(CoordinationError):
            self.activity.record("turn_started", "one")

    def test_additive_initialization_settings_and_no_backfill(self):
        self.store.threads.capture_request("one", "private original prompt")
        self.assertEqual(self.activity.settings(), {"enabled": True, "recording_started_at": self.base})
        self.assertEqual(ActivityStore(self.store).settings(), self.activity.settings())
        result = self.query()
        self.assertEqual(result["events"], [])
        self.assertEqual(result["totals"], dict.fromkeys(METRICS, 0))
        self.assertTrue(result["coverage"]["complete"])
        self.assertIsNone(result["coverage"]["first_event_at"])
        self.assertIn("No historical silent-view backfill", result["coverage"]["note"])
        self.assertFalse(self.activity.query()["coverage"]["complete"])
        self.assertEqual(self.store.threads.get("one")["original_request"], "private original prompt")

    def test_defaults_receipt_and_separate_receive_time(self):
        receipt = self.activity.record("message_submitted", "one")
        self.assertEqual(receipt["occurred_at"], self.now)
        self.assertEqual(receipt["received_at"], self.now)
        self.assertEqual(receipt["status"], "recorded")
        receipt = self.event("message_submitted", 20)
        self.assertEqual(receipt["occurred_at"], self.base + 20)
        self.assertEqual(receipt["received_at"], self.now)
        self.now += 1
        result = self.activity.query()
        self.assertEqual(result["start"], self.now - 86400)
        self.assertEqual(result["end"], self.now)
        self.assertEqual(result["as_of"], self.now)
        self.assertEqual(result["totals"]["messages"], 2)

    def test_idempotency_omitted_time_survives_reassignment_and_pause(self):
        first = self.activity.record("message_submitted", "one", event_id="stable", details={"count": 1})
        self.now += 100
        self.store.threads.update("one", title="Changed", domain="Backend")
        self.activity.configure(False)
        again = self.activity.record("message_submitted", "one", event_id="stable", details={"count": 1})
        self.assertEqual(again, {**first, "status": "duplicate"})
        self.assertEqual(self.query()["events"][0]["snapshot"]["title"], "Thread one")
        for change in ({"kind": "decision_submitted"}, {"actor": "agent"}, {"source": "cli"},
                       {"occurred_at": self.now}, {"window_id": "other"}, {"details": {"count": 2}}):
            with self.subTest(change=change), self.assertRaises(CoordinationError):
                self.activity.record(**{"kind": "message_submitted", "thread_id": "one",
                                        "event_id": "stable", "details": {"count": 1}, **change})

    def test_concurrent_retries_have_one_winner(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            receipts = list(pool.map(lambda _: self.event("message_submitted", 10, event_id="retry"), range(12)))
        self.assertEqual(sum(r["status"] == "recorded" for r in receipts), 1)
        self.assertEqual(len({r["sequence"] for r in receipts}), 1)
        self.assertEqual(self.query()["totals"]["messages"], 1)

    def test_invalid_records_are_atomic(self):
        invalid = [{"kind": []}, {"kind": "unknown"}, {"actor": "robot"}, {"actor": {}},
                   {"thread_id": "missing"}, {"thread_id": ""}, {"event_id": ""},
                   {"source": "s" * 65}, {"visit_id": "\0"}, {"turn_id": 3},
                   {"window_id": "w" * 201}, {"occurred_at": float("nan")},
                   {"occurred_at": float("inf")}, {"occurred_at": True}, {"occurred_at": "123"},
                   {"occurred_at": 10 ** 1000}, {"details": []}, {"details": {"bad": float("inf")}},
                   {"details": {"body": "secret"}}, {"details": {"nested": {"prompt_text": "secret"}}},
                   {"details": {"x": "a" * 1025}}, {"details": {str(i): "a" * 1024 for i in range(9)}},
                   {"details": {"x": {"x": {"x": {"x": {"x": 1}}}}}}]
        for values in invalid:
            with self.subTest(values=values), self.assertRaises(CoordinationError):
                self.activity.record(**{"kind": "message_submitted", "thread_id": "one", **values})
        self.assertEqual(self.query()["events"], [])

    def test_prompt_bodies_are_not_copied(self):
        self.store.threads.capture_request("one", "secret request body")
        self.event("message_submitted", 10, details={"queued": True, "attachment_count": 2})
        data = json.dumps(self.query())
        self.assertNotIn("secret request body", data)
        self.assertIn("attachment_count", data)

    def test_range_is_half_open_and_future_end_capped(self):
        for second in (0, 1, 2, 3, 1000, 1001):
            self.event("message_submitted", second)
        result = self.query(start=self.base + 1, end=self.base + 3)
        self.assertEqual([e["occurred_at"] - self.base for e in result["events"]], [1, 2])
        result = self.query(end=self.now + 1000)
        self.assertEqual(result["end"], self.now)
        self.assertEqual(result["totals"]["messages"], 4)

    def test_epoch_times_represent_timezone_and_dst_unambiguously(self):
        first = datetime.fromisoformat("2023-11-05T01:30:00-05:00").timestamp()
        second = datetime.fromisoformat("2023-11-05T01:30:00-06:00").timestamp()
        self.assertEqual(second - first, 3600)
        self.activity.record("message_submitted", "one", occurred_at=first)
        self.activity.record("message_submitted", "one", occurred_at=second)
        result = self.activity.query(start=first, end=second)
        self.assertEqual(result["totals"]["messages"], 1)
        self.assertEqual(result["events"][0]["occurred_at"], first)

    def test_visits_pair_by_thread_window_and_visit(self):
        self.register("two")
        for second, window in ((10, "a"), (11, "b")):
            self.event("visit_started", second, window_id=window, visit_id="same")
        self.event("message_submitted", 12, window_id="a", visit_id="same")
        self.event("message_submitted", 13, actor="agent", window_id="b", visit_id="same")
        self.event("visit_ended", 14, window_id="a", visit_id="same")
        self.event("visit_ended", 15, window_id="b", visit_id="same")
        self.event("visit_started", 16, "two", window_id="a", visit_id="same")
        self.event("visit_started", 17)  # Missing visit identity is explicitly incomplete.
        self.event("decision_submitted", 18)
        result = self.query()
        self.assertEqual(result["totals"], dict(visits=4, return_visits=2, visits_without_message=1,
                                               messages=1, decisions=1, threads=2, incomplete_visits=2))

    def test_incomplete_visit_does_not_become_silent_before_end(self):
        self.event("visit_started", 10, visit_id="v")
        self.event("message_submitted", 11, actor="system", visit_id="v")
        self.event("visit_ended", 20, actor="system", visit_id="v")
        self.event("visit_ended", 30, visit_id="v")
        for end, incomplete, silent in ((20, 1, 0), (30, 1, 0), (31, 0, 1)):
            totals = self.query(end=self.base + end)["totals"]
            self.assertEqual(totals["incomplete_visits"], incomplete)
            self.assertEqual(totals["visits_without_message"], silent)
        # A completion in range does not invent a start from before the range.
        self.assertEqual(self.query(start=self.base + 11)["totals"]["visits"], 0)

    def test_revisit_is_subsequent_start_in_selected_range(self):
        for second in (1, 20, 30):
            self.event("visit_started", second, visit_id=str(second))
        self.assertEqual(self.query()["totals"]["return_visits"], 2)
        self.assertEqual(self.query(start=self.base + 20)["totals"]["return_visits"], 1)

    def test_out_of_order_delivery_and_tied_times(self):
        self.event("visit_ended", 20, visit_id="v")
        self.event("message_submitted", 10, visit_id="v")
        self.event("visit_started", 10, visit_id="v")
        result = self.query()
        self.assertEqual(result["totals"]["visits_without_message"], 0)
        self.assertEqual(result["totals"]["incomplete_visits"], 0)
        self.assertEqual([e["kind"] for e in result["events"]], ["message_submitted", "visit_started", "visit_ended"])

    def test_explicit_visit_association_handles_browser_server_clock_skew(self):
        for visit, message_time in (("before", 9), ("after", 21)):
            self.event("visit_started", 10, visit_id=visit, window_id="window")
            self.event("visit_ended", 20, visit_id=visit, window_id="window")
            self.event("message_submitted", message_time, visit_id=visit, window_id="window")
        result = self.query(start=self.base + 10)
        self.assertEqual(result["totals"]["visits_without_message"], 0)
        self.assertEqual(result["totals"]["messages"], 1)  # Earlier association is not a range message.
        cutoff = self.query(start=self.base + 10, end=self.base + 21)
        self.assertEqual(cutoff["totals"]["visits_without_message"], 1)
        self.assertEqual(cutoff["totals"]["messages"], 0)

    def test_current_organization_with_immutable_snapshots(self):
        group = self.store.threads.organization.create_project("Old group", str(self.root))
        self.store.threads.update("one", domain="web", project_id=group["id"])
        self.event("visit_started", 10, visit_id="v")
        new = self.root / "new"
        new.mkdir()
        new_group = self.store.threads.organization.create_project("New group", str(new))
        with self.store._connection() as db:
            db.execute("UPDATE work_threads SET project_cwd=? WHERE thread_id='one'", (str(new),))
        self.store.threads.update("one", title="New title", domain="backend", project_id=new_group["id"])
        self.event("visit_ended", 20, visit_id="v")
        result = self.query(project=str(new), domain="Backend", group=new_group["id"])
        self.assertEqual(result["totals"]["visits_without_message"], 1)
        row = result["groups"][0]
        self.assertEqual((row["title"], row["project"], row["domain"], row["group_name"]),
                         ("New title", str(new), "backend", "New group"))
        snapshot = result["events"][0]["snapshot"]
        self.assertEqual((snapshot["title"], snapshot["project_cwd"], snapshot["domain"], snapshot["group_id"]),
                         ("Thread one", str(self.root), "web", group["id"]))
        self.assertEqual(self.query(project=str(self.root))["totals"]["visits"], 0)
        self.assertEqual(self.query(domain="web")["events"], [])
        self.assertEqual(self.query(group=group["id"])["events"], [])

    def test_group_rows_reconcile_and_empty_domain_group_filters(self):
        self.register("two")
        self.register("three", cwd=self.root / "child")
        self.store.threads.update("two", domain="backend")
        self.event("message_submitted", 1)
        self.event("decision_submitted", 2, "two")
        self.event("visit_started", 3, "three", visit_id="v")
        for group_by in ("thread", "project", "domain", "group"):
            result = self.query(group_by=group_by, limit=1)
            self.assertEqual(len(result["events"]), 1)
            for metric in METRICS:
                self.assertEqual(sum(g[metric] for g in result["groups"]), result["totals"][metric])
            self.assertEqual(result["totals"]["threads"], 3)
        self.assertEqual(self.query(domain="")["totals"]["threads"], 2)
        self.assertEqual(self.query(group="")["totals"]["threads"], 3)
        self.assertEqual(self.query(thread_id="two")["totals"]["decisions"], 1)

    def test_workspace_boundary_descendants_siblings_and_move(self):
        child = self.root / "child"
        outsider = self.root.with_name(self.root.name + "-sibling")
        self.register("child", cwd=child)
        self.register("outside", cwd=outsider)
        for thread_id in ("one", "child", "outside"):
            self.event("message_submitted", 10, thread_id)
        result = self.query(allowed_cwd=str(self.root))
        self.assertEqual({e["thread_id"] for e in result["events"]}, {"one", "child"})
        self.assertEqual(self.query(allowed_cwd=str(self.root), thread_id="outside")["events"], [])
        self.store.register(session_id="outside", client="codex", cwd=str(child))
        with self.store._connection() as db:
            db.execute("UPDATE work_threads SET project_cwd=? WHERE thread_id='outside'", (str(child),))
        self.event("message_submitted", 11, "outside")
        result = self.query(allowed_cwd=str(self.root))
        self.assertEqual(len([e for e in result["events"] if e["thread_id"] == "outside"]), 1)
        self.assertNotIn(str(outsider), json.dumps(result))

    def test_workspace_boundary_allows_linked_worktree(self):
        repository = self.root / "repo"
        marker = repository / ".git/worktrees/other"
        marker.mkdir(parents=True)
        other = self.root / "other"
        other.mkdir()
        (other / ".git").write_text("gitdir: " + str(marker))
        (marker / "commondir").write_text("../..")
        self.register("worktree", cwd=other)
        self.event("message_submitted", 10, "worktree")
        self.assertEqual(self.query(allowed_cwd=str(repository))["totals"]["messages"], 1)

    def test_cursor_freezes_cutoff_and_high_water_with_full_summary(self):
        for second in (20, 10, 10, 30, 50):
            self.event("message_submitted", second)
        first = self.activity.query(limit=2)
        self.assertEqual(first["totals"]["messages"], 5)
        self.event("message_submitted", 15)  # Late evidence with an older timestamp.
        self.now += 500
        self.event("message_submitted", 1500)
        pages = first["events"][:]
        cursor = first["next_cursor"]
        while cursor:
            page = self.activity.query(limit=2, cursor=cursor)
            self.assertEqual(page["totals"], first["totals"])
            self.assertEqual(page["groups"], first["groups"])
            self.assertEqual(page["as_of"], first["as_of"])
            self.assertEqual(page["coverage"], first["coverage"])
            pages.extend(page["events"])
            cursor = page["next_cursor"]
        self.assertEqual([e["occurred_at"] - self.base for e in pages], [10, 10, 20, 30, 50])
        self.assertEqual(len({e["event_id"] for e in pages}), 5)

    def test_cursor_filter_binding_tampering_and_clear(self):
        for second in (1, 2, 3):
            self.event("message_submitted", second)
        first = self.query(limit=1)
        for change in ({"project": str(self.root)}, {"domain": ""}, {"group": ""},
                       {"thread_id": "one"}, {"allowed_cwd": str(self.root)}, {"group_by": "domain"},
                       {"start": self.base + 1}, {"end": self.now - 1}):
            with self.subTest(change=change), self.assertRaises(CoordinationError):
                self.query(cursor=first["next_cursor"], **change)
        with self.assertRaises(CoordinationError):
            self.query(cursor=first["next_cursor"] + "x")
        self.activity.clear(before=self.base)
        with self.assertRaisesRegex(CoordinationError, "cleared"):
            self.query(cursor=first["next_cursor"])

    def test_cursor_rejects_changed_organization(self):
        self.event("message_submitted", 1)
        self.event("message_submitted", 2)
        first = self.query(limit=1)
        self.store.threads.update("one", domain="web")
        with self.assertRaisesRegex(CoordinationError, "organization changed"):
            self.query(cursor=first["next_cursor"])

    def test_cursor_tolerates_unrelated_new_threads_and_rejects_pause(self):
        self.event("message_submitted", 1)
        self.event("message_submitted", 2)
        first = self.query(limit=1)
        self.register("new-agent")
        self.event("message_submitted", 1, "new-agent", actor="agent")
        page = self.query(cursor=first["next_cursor"])
        self.assertEqual(page["totals"], first["totals"])
        self.activity.configure(False)
        with self.assertRaisesRegex(CoordinationError, "settings changed"):
            self.query(cursor=first["next_cursor"])

    def test_invalid_queries(self):
        for values in ({"start": float("nan")}, {"end": float("inf")}, {"start": "yesterday"},
                       {"end": True}, {"start": self.now}, {"start": self.now + 1},
                       {"limit": 0}, {"limit": 501}, {"limit": True}, {"limit": 1.0},
                       {"project": "relative"}, {"domain": []}, {"domain": "d" * 65},
                       {"thread_id": ""}, {"group": []}, {"group_by": "week"}, {"group_by": []},
                       {"cursor": "bad"}, {"allowed_cwd": ""}):
            with self.subTest(values=values), self.assertRaises(CoordinationError):
                self.query(**values)

    def test_pause_resume_and_clear_coverage(self):
        self.event("message_submitted", 10)
        self.activity.configure(False)
        self.activity.configure(False)  # Idempotent configuration.
        self.assertEqual(self.event("message_submitted", 20)["status"], "skipped")
        self.now += 100
        self.activity.configure(True)
        self.event("message_submitted", 1100)
        self.now += 1
        result = self.query()
        self.assertEqual(result["totals"]["messages"], 2)
        self.assertFalse(result["coverage"]["complete"])
        self.assertEqual(result["coverage"]["paused_intervals"], [{"start": self.base + 1000, "end": self.base + 1100}])
        self.assertEqual(self.activity.clear(before=self.base + 10)["deleted"], 0)
        self.assertEqual(self.activity.clear(before=self.base + 11)["deleted"], 1)
        self.assertEqual(self.query()["coverage"]["first_event_at"], self.base + 1100)
        self.assertEqual(self.activity.clear()["deleted"], 1)
        result = self.query()
        self.assertFalse(result["coverage"]["complete"])
        self.assertIsNone(result["coverage"]["first_event_at"])
        self.assertEqual(result["coverage"]["history_cleared_at"], self.now)
        self.assertEqual(self.activity.settings()["recording_started_at"], self.base)
        for bad in (0, 1, None, "true"):
            with self.assertRaises(CoordinationError):
                self.activity.configure(bad)
        with self.assertRaises(CoordinationError):
            self.activity.clear(before=float("nan"))

    def test_buffered_visits_cannot_restore_cleared_history(self):
        for kind in ("visit_started", "visit_ended"):
            self.event(kind, 10, event_id=kind, source="navigation", visit_id="old", window_id="window")
        self.assertEqual(self.activity.clear()["deleted"], 2)
        # Covers retry of an accepted event and first upload from an offline window.
        for event_id, kind in (("visit_started", "visit_started"), ("visit_ended", "visit_ended"),
                               ("offline-window", "visit_started")):
            receipt = self.event(kind, 10, event_id=event_id, source="navigation", visit_id="old", window_id="window")
            self.assertEqual(receipt, {"status": "skipped", "reason": "history_cleared", "event_id": event_id})
        reopened = ActivityStore(CoordinationStore(self.store.database_path, clock=lambda: self.now))
        self.assertEqual(reopened.record("visit_started", "one", event_id="visit_started",
                                         occurred_at=self.base + 10, source="navigation",
                                         visit_id="old", window_id="window")["reason"], "history_cleared")
        self.assertEqual(self.query()["events"], [])
        self.assertEqual(self.activity.record("visit_started", "one", event_id="fresh", source="focus")["status"], "recorded")

    def test_full_clear_drops_exact_retries_even_with_equal_or_future_client_time(self):
        for second in (1000, 1020):
            self.event("visit_started", second, event_id="visit-" + str(second), source="focus")
        self.assertEqual(self.activity.clear()["deleted"], 2)
        self.now += 100
        for second in (1000, 1020):
            receipt = self.event("visit_started", second, event_id="visit-" + str(second), source="focus")
            self.assertEqual(receipt["reason"], "history_cleared")
        # Only one-way keyed IDs and reasons survive, not the cleared evidence.
        with self.store._connection() as db:
            retained = [dict(row) for row in db.execute("SELECT * FROM activity_discarded_visits")]
            self.assertEqual(db.execute("SELECT COUNT(*) FROM activity_events").fetchone()[0], 0)
        self.assertEqual(len(retained), 2)
        self.assertNotIn("visit-1000", json.dumps(retained))
        self.assertNotIn("thread_id", json.dumps(retained))
        self.assertNotIn("occurred_at", json.dumps(retained))
        self.assertEqual(self.activity.record("visit_started", "one", event_id="new-visit")["status"], "recorded")

    def test_partial_clear_keeps_exclusive_boundary_and_monotonic_cutoff(self):
        self.event("visit_started", 10, event_id="deleted")
        survivor = self.event("visit_started", 20, event_id="retained")
        self.assertEqual(self.activity.clear(before=self.base + 20)["deleted"], 1)
        self.assertEqual(self.event("visit_started", 20, event_id="retained"), {**survivor, "status": "duplicate"})
        self.activity.clear(before=self.base + 5)
        self.assertEqual(self.event("visit_ended", 19, event_id="late")["reason"], "history_cleared")
        self.assertEqual(self.event("visit_ended", 20, event_id="boundary")["status"], "recorded")
        self.assertEqual(self.event("visit_started", 21, event_id="later")["status"], "recorded")

    def test_paused_observations_arriving_after_resume_use_occurrence_time(self):
        self.activity.configure(False)  # Paused at +1000, resumed at +1100.
        self.now += 100
        self.activity.configure(True)
        self.now += 100
        for second in (1000, 1050, 1099.99):
            for kind in ("visit_started", "visit_ended"):
                receipt = self.event(kind, second, source="navigation")
                self.assertEqual(receipt["reason"], "recording_paused_at_occurrence")
        for second in (999.99, 1100, 1150):
            self.assertEqual(self.event("visit_started", second, source="focus")["status"], "recorded")
        self.assertEqual(self.query()["totals"]["visits"], 3)

    def test_multiple_pauses_and_delayed_uploads_survive_restart(self):
        self.activity.configure(False)
        self.now += 100
        self.activity.configure(True)
        self.now += 100
        self.activity.configure(False)
        self.now += 100
        self.activity.configure(True)
        self.activity = ActivityStore(CoordinationStore(self.store.database_path, clock=lambda: self.now))
        for second in (1050, 1250):
            self.assertEqual(self.event("visit_started", second)["reason"], "recording_paused_at_occurrence")
        self.assertEqual(self.event("visit_started", 1150)["status"], "recorded")

    def test_rejected_visit_retries_stay_skipped_and_retained_duplicates_stay_idempotent(self):
        accepted = self.event("visit_started", 10, event_id="accepted")
        self.activity.configure(False)
        rejected = self.activity.record("visit_started", "one", event_id="paused-no-time")
        ahead = self.event("visit_ended", 1500, event_id="paused-clock-ahead")
        self.assertEqual(rejected["reason"], "recording_paused")
        self.assertEqual(ahead["reason"], "recording_paused")
        self.assertEqual(self.event("visit_started", 10, event_id="accepted"), {**accepted, "status": "duplicate"})
        self.now += 100
        self.activity.configure(True)
        self.assertEqual(self.activity.record("visit_started", "one", event_id="paused-no-time"), rejected)
        self.assertEqual(self.event("visit_ended", 1500, event_id="paused-clock-ahead"), ahead)
        with self.assertRaisesRegex(CoordinationError, "different activity"):
            self.event("visit_started", 11, event_id="accepted")
        self.assertEqual(self.activity.record("visit_started", "one", event_id="fresh")["status"], "recorded")

    def test_visits_before_recording_start_skip_without_changing_backend_acceptance(self):
        receipt = self.event("visit_started", -1, source="navigation")
        self.assertEqual(receipt["reason"], "before_recording_started")
        self.activity.configure(False)
        self.now += 100
        self.activity.configure(True)
        self.activity.clear()
        for kind in ("message_submitted", "decision_submitted", "organization_changed"):
            for second in (-1, 1050):
                self.assertEqual(self.event(kind, second)["status"], "recorded")
            current = self.activity.record(kind, "one")
            self.assertEqual(current["status"], "recorded")
            self.assertEqual(current["occurred_at"], self.now)

    def creator(self, child, parent="one", mode="orchestration"):
        AppControl(self.store)
        with self.store._connection() as db:
            db.execute("""INSERT INTO app_control_requests
                (request_id, operation, sender_session_id, cwd, thread_id, payload_json, status, created_at, updated_at)
                VALUES (?, 'create', ?, ?, ?, ?, 'completed', ?, ?)""",
                ("create-" + child, parent, str(self.root), child, json.dumps({"mode": mode}), self.base, self.base))

    def test_25_direct_prompts_vs_one_prompt_and_25_agents(self):
        for n in range(25):
            self.event("message_submitted", n, event_id="direct-" + str(n))
        self.assertEqual(self.query()["totals"]["messages"], 25)
        self.activity.clear()
        self.base = self.now
        self.now += 1000
        self.event("message_submitted", 100)
        for n in range(25):
            child = "agent-" + str(n)
            self.register(child)
            self.creator(child)
            self.event("message_submitted", 101 + n, child, actor="agent", source="coordination")
            self.event("visit_started", 150 + n, child, actor="system", source="review")
        result = self.query()
        self.assertEqual(result["totals"]["messages"], 1)
        self.assertEqual(result["totals"]["threads"], 1)
        self.assertEqual(result["totals"]["visits"], 0)
        self.assertEqual(len(result["events"]), 51)
        children = [e for e in result["events"] if e["actor"] == "agent"]
        self.assertEqual(len(children), 25)
        self.assertTrue(all(e["snapshot"]["created_by_thread_id"] == "one" for e in children))
        self.assertTrue(all(e["snapshot"]["creation_mode"] == "orchestration" for e in children))

    def test_creator_outside_workspace_is_redacted(self):
        outsider = self.root.with_name(self.root.name + "-outside")
        self.register("private-parent", cwd=outsider)
        self.creator("one", parent="private-parent")
        self.event("message_submitted", 1)
        data = self.query(allowed_cwd=str(self.root))
        self.assertNotIn(str(outsider), json.dumps(data))
        self.assertNotIn("private-parent", json.dumps(data))
        self.assertTrue(data["events"][0]["snapshot"]["creator_outside_workspace"])


    def test_client_device_is_enumerated_and_never_an_arbitrary_string(self):
        self.assertEqual(DEVICE_CLASSES, {"mac_app", "mac_browser", "ipad", "iphone", "other"})
        self.assertEqual(DISPLAY_MODES, {"native", "pwa", "browser"})
        agent = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15"
        rejected = ({"device_class": agent}, {"device_class": "IPAD"}, {"device_class": "android"},
                    {"device_class": ""}, {"device_class": ["ipad"]}, {"device_class": 3}, {"device_class": True},
                    {"display_mode": "standalone"}, {"display_mode": "native "}, {"display_mode": {"mode": "pwa"}},
                    {"device_class": "ipad", "display_mode": "1024x768"})
        for index, details in enumerate(rejected):
            with self.subTest(details=details):
                with self.assertRaisesRegex(CoordinationError, "must be one of"):
                    self.event("message_submitted", 10, event_id="bad-" + str(index), details=details)
                # Outside strict validation the value is discarded, never passed through.
                kept = client_device_fields(details, strict=False)
                self.assertLessEqual(set(kept.values()), DEVICE_CLASSES | DISPLAY_MODES)
                self.assertLess(len(kept), len(details))
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM activity_events").fetchone()[0], 0)
        for index, (device_class, display_mode) in enumerate(
                (device_class, display_mode) for device_class in sorted(DEVICE_CLASSES)
                for display_mode in sorted(DISPLAY_MODES)):
            self.event("message_submitted", 20 + index, event_id="good-" + str(index),
                       details={"device_class": device_class, "display_mode": display_mode})
        with self.store._connection() as db:
            stored = [json.loads(row[0]) for row in db.execute("SELECT details_json FROM activity_events")]
        self.assertEqual(len(stored), 15)
        self.assertTrue(all(set(details) == {"device_class", "display_mode"} for details in stored))
        self.assertNotIn("Mozilla", json.dumps(stored))

    def test_query_projects_client_device_on_events_and_summarizes_the_range(self):
        ipad = {"device_class": "ipad", "display_mode": "pwa"}
        mac = {"device_class": "mac_app", "display_mode": "native"}
        self.event("visit_started", 10, event_id="start", window_id="w", visit_id="v", source="navigation",
                   details={**ipad, "surface": "sidebar"})
        self.event("message_submitted", 20, event_id="message", window_id="w", visit_id="v",
                   details={**ipad, "action": "message", "queued": False, "request_id": None})
        self.event("visit_ended", 30, event_id="end", window_id="w", visit_id="v", source="navigation",
                   details={**ipad, "surface": "sidebar"})
        self.event("decision_submitted", 40, event_id="stop", details={**mac, "action": "stop"})
        self.event("message_submitted", 50, event_id="legacy", details={"action": "message"})
        self.event("visit_started", 60, event_id="restore", window_id="w", visit_id="r", source="restore",
                   actor="system", details={"device_class": "iphone", "display_mode": "browser"})
        self.store.threads.start_turn("one", turn_id="turn-1")
        self.now += 1
        report = self.query()
        events = {event["event_id"]: event for event in report["events"]}
        self.assertEqual({key: (event["device_class"], event["display_mode"]) for key, event in events.items()
                          if not key.startswith("turn:")},
                         {"start": ("ipad", "pwa"), "message": ("ipad", "pwa"), "end": ("ipad", "pwa"),
                          "stop": ("mac_app", "native"), "legacy": (None, None), "restore": ("iphone", "browser")})
        turn = next(event for key, event in events.items() if key.startswith("turn:"))
        self.assertEqual((turn["device_class"], turn["display_mode"]), (None, None))
        # The stored details keep the same two keys beside each event's own metadata.
        self.assertEqual(events["start"]["details"], {**ipad, "surface": "sidebar"})
        self.assertEqual(events["message"]["details"]["action"], "message")
        # Human activity only, latest device first; a system restore is not a person acting.
        self.assertEqual(report["clients"], [
            {"device_class": "mac_app", "display_mode": "native", "events": 1,
             "last_occurred_at": self.base + 40, "last_kind": "decision_submitted",
             "last_thread_id": "one", "last_event_id": "stop"},
            {"device_class": "ipad", "display_mode": "pwa", "events": 3,
             "last_occurred_at": self.base + 30, "last_kind": "visit_ended",
             "last_thread_id": "one", "last_event_id": "end"}])
        # The summary covers the whole range, independently of the page.
        self.assertEqual(self.query(limit=1)["clients"], report["clients"])
        self.assertEqual(self.query(start=self.base + 45)["clients"], [])
        self.assertEqual(report["totals"]["messages"], 2)

    def test_retry_across_a_backend_update_differs_only_in_the_client_device(self):
        ipad = {"device_class": "ipad", "display_mode": "pwa"}
        visit = dict(event_id="start", window_id="w", visit_id="v", source="navigation")
        # The backend that first accepted the observation predates the device fields.
        first = self.event("visit_started", 10, details={"surface": "sidebar"}, **visit)
        retried = self.event("visit_started", 10, details={**ipad, "surface": "sidebar"}, **visit)
        self.assertEqual((retried["status"], retried["sequence"]), ("duplicate", first["sequence"]))
        self.assertEqual(self.event("visit_started", 10, details={"surface": "sidebar"}, **visit)["status"], "duplicate")
        self.assertEqual(self.event("message_submitted", 20, event_id="message", details=ipad)["status"], "recorded")
        self.assertEqual(self.event("message_submitted", 20, event_id="message")["status"], "duplicate")
        # Any other difference still names different activity.
        for details in ({**ipad, "surface": "tabs"}, ipad, {"surface": "sidebar", "extra": 1}):
            with self.subTest(details=details), self.assertRaisesRegex(CoordinationError, "different activity"):
                self.event("visit_started", 10, details=details, **visit)
        events = {event["event_id"]: event for event in self.query()["events"]}
        self.assertEqual(len(events), 2)
        self.assertEqual(events["start"]["details"], {"surface": "sidebar"})
        self.assertEqual(events["message"]["details"], ipad)

    def test_state_change_names_the_device_only_within_its_browser_request(self):
        token = CLIENT_DEVICE.set({"device_class": "iphone", "display_mode": "pwa"})
        try:
            self.store.threads.update("one", pinned=True, origin=("human", "browser_ui", None))
            self.store.threads.update("one", quiet=True, origin=("agent", "cli", "one"))
        finally:
            CLIENT_DEVICE.reset(token)
        self.store.threads.update("one", pinned=False, origin=("human", "browser_ui", None))
        self.now += 1
        changes = [event for event in self.query()["events"] if event["kind"] == "thread_state_changed"]
        self.assertEqual([(event["actor"], event["device_class"], event["display_mode"]) for event in changes],
                         [("human", "iphone", "pwa"), ("agent", None, None), ("human", None, None)])


if __name__ == "__main__":
    unittest.main()
