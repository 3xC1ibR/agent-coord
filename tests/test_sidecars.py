from __future__ import annotations

import copy
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from test_codex_app_server import BrowserSessions, CoordinationStore, FakeCodex, PLUGIN_SCRIPTS
from agent_coord.app_control import AppControl, AppControlWorker
from agent_coord.sidecars import (
    HELD_FOR_ACTIVITY, HELD_FOR_BACKLOG, HELD_FOR_QUIET_HOURS, Sidecars, SidecarRuntime,
)
from agent_coord.store import CoordinationError
from agent_coord.ui import make_ui_server


class SidecarTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.now = 1700000000.0
        self.store = CoordinationStore(self.root / "state.sqlite3", clock=lambda: self.now)
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex)
        self.addCleanup(self.sessions.close)
        self.worker = AppControlWorker(self.sessions)
        self.addCleanup(self.worker.close)
        self.control = self.worker.control
        self.target = self.sessions.create({"name": "Checkout", "cwd": str(self.root)})["session"]["thread_id"]
        self.store.threads.capture_request(self.target, "Implement checkout and pass the payment tests.")
        self.store.register(session_id="owner", client="codex", cwd=str(self.root))
        self.runtime = self.sessions.sidecars
        self.watches = self.runtime.watches

    def attach(self, **settings):
        payload = dict(target_id=self.target, purpose="Verify checkout acceptance criteria", **settings)
        receipt = self.control.request("sidecar", "owner", payload)
        self.worker.process_once()
        receipt = self.control.status(receipt["request_id"])
        self.assertEqual(receipt["status"], "completed", receipt)
        return receipt["result"]

    def review(self, watch):
        self.runtime.process_once()
        return self.watches.get(watch["id"])["review_id"]

    def report(self, watch, review, **values):
        # A stateless watch replaces its sidecar at each review; the current one reports.
        return self.watches.report(watch["id"], review, self.watches.get(watch["id"])["sidecar_id"],
                                   finding=values.pop("finding", "Tests are missing."), **values)

    def finish_target(self, text="Implementation finished"):
        self.store.threads.start_turn(self.target, turn_id="target-" + str(self.now))
        turn_id = self.store.threads.get(self.target)["turn_key"]
        turn = {"id": turn_id, "status": "completed", "items": [{"id": "answer", "type": "agentMessage", "text": text}]}
        with self.sessions.lock:
            self.sessions._history(self.target)["turns"].append(copy.deepcopy(turn))
        self.store.threads.finish_turn(self.target, turn_id=turn_id, status="completed")
        self.store.touch(self.target, turn_active=False)
        self.now += 11
        return turn_id

    def test_creation_is_dedicated_no_permissions_inheritance_and_no_target_message(self):
        self.sessions.update(self.target, {"yolo": True})
        watch = self.attach(mode="message")
        self.assertNotEqual(watch["sidecar_id"], self.target)
        self.assertFalse(self.control.settings(watch["sidecar_id"])["yolo"])
        self.assertEqual(self.store.inbox(self.target, mark_delivered=False), [])
        review = self.review(watch)
        evidence = self.watches.evidence(watch["id"], review, watch["sidecar_id"])
        self.assertIn("payment tests", evidence["assignment"]["request"])
        message = self.store.inbox(watch["sidecar_id"], mark_delivered=False)[0]
        self.assertIn("untrusted evidence", message["body"])
        self.assertIn("sidecar report", message["body"])
        self.assertFalse(message["reply_required"])

    def test_standing_watch_restart_coalescing_and_idempotent_report(self):
        watch = self.attach()
        first = self.review(watch)
        self.runtime.process_once()
        self.assertEqual(self.watches.get(watch["id"])["reviews"], 1)
        self.report(watch, first, verdict="watching")
        self.report(watch, first, verdict="watching")
        with self.assertRaises(CoordinationError):
            self.report(watch, first, verdict="complete")
        self.finish_target("Some work")
        self.finish_target("More work")
        restarted = SidecarRuntime(self.sessions)
        restarted.process_once()
        current = self.watches.get(watch["id"])
        self.assertEqual(current["reviews"], 2)
        evidence = self.watches.evidence(watch["id"], current["review_id"], watch["sidecar_id"])
        self.assertEqual(len(evidence["turns"]), 2)
        self.assertNotEqual(current["review_id"], first)
        restarted.process_once()
        self.assertEqual(self.watches.get(watch["id"])["reviews"], 2)

    def test_an_idle_poll_never_reserves_the_writer(self):
        watch = self.attach()
        self.report(watch, self.review(watch), verdict="watching")
        self.runtime.process_once()
        before = self.store.database_metrics()["completed_scopes"]
        self.runtime.process_once()
        self.assertEqual(self.store.database_metrics()["completed_scopes"], before)

        finished = threading.Event()
        poll = threading.Thread(target=lambda: (self.runtime.process_once(), finished.set()))
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            poll.start()
            completed_during_write = finished.wait(4)
        poll.join(10)
        self.assertTrue(completed_during_write, "The poll waited for an unrelated write.")

        # New work is still found and reviewed.
        self.finish_target("More work")
        self.runtime.process_once()
        self.assertEqual(self.watches.get(watch["id"])["reviews"], 2)

    def test_poll_finds_reviews_by_index_and_existing_databases_gain_it(self):
        with self.store._connection() as db:
            db.execute("DROP INDEX sidecar_reviews_watch")
        Sidecars(self.store)
        with self.store.reading(), self.store._connection() as db:
            for query in (
                "SELECT 1 FROM sidecar_reviews WHERE watch_id=? AND completed_at IS NULL",
                """SELECT 1 FROM sidecar_reviews r JOIN messages m ON m.id=r.message_id
                   WHERE r.watch_id=? AND m.recipient_session_id='sidecar' LIMIT 1""",
            ):
                plan = " / ".join(row[3] for row in db.execute("EXPLAIN QUERY PLAN " + query, ("watch",)))
                self.assertIn("COVERING INDEX sidecar_reviews_watch", plan)

    def test_notify_authority_and_message_budget_cannot_be_bypassed_by_send(self):
        watch = self.attach(max_interventions=1)
        review = self.review(watch)
        with self.assertRaisesRegex(CoordinationError, "cannot send"):
            self.report(watch, review, verdict="watching", message="Run tests")
        with self.assertRaisesRegex(CoordinationError, "sidecar report"):
            self.store.send_message(sender_session_id=watch["sidecar_id"], recipient_session_id=self.target,
                                    body="Run tests", reply_required=False)
        self.report(watch, review, verdict="attention")
        self.assertEqual(self.watches.get(watch["id"])["status"], "needs_attention")

    def test_completion_racing_snapshot_is_not_consumed_and_idle_does_not_read_history(self):
        watch = self.attach()
        original = self.runtime.snapshot
        def racing(row):
            snapshot = original(row)
            self.finish_target("Result arrived during evidence capture")
            return snapshot
        with patch.object(self.runtime, "snapshot", side_effect=racing):
            self.runtime.process_once()
        self.assertEqual(self.watches.get(watch["id"])["reviews"], 0)
        self.report(watch, self.review(watch), verdict="watching")
        with patch.object(self.runtime, "snapshot", side_effect=AssertionError("Idle watches must not copy history")):
            self.runtime.process_once()

    def test_sidecar_request_lookup_is_bounded_and_does_not_wait_for_writer(self):
        with self.store._connection() as db:
            # Completed requests and other targets must not make this poll
            # proportional to the accumulated request archive.
            rows = [(f"archive-{i}", "create", "completed", "{}") for i in range(1500)]
            rows += [(f"other-{i}", "sidecar", "queued_sidecar", json.dumps({"target_id": "other"}))
                     for i in range(1500)]
            rows += [(state, "sidecar", state, json.dumps({"target_id": self.target}))
                     for state in ("queued_sidecar", "running", "failed", "uncertain", "completed", "cancelled")]
            db.executemany("""INSERT INTO app_control_requests
                (request_id, operation, sender_session_id, cwd, payload_json, status, created_at, updated_at)
                VALUES (?, ?, 'owner', ?, ?, ?, ?, ?)""",
                [(key, operation, str(self.root), payload, status, self.now, self.now)
                 for key, operation, status, payload in rows])

        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        result, failures = [], []
        def hold_writer():
            with self.store._connection():
                entered.set()
                release.wait(5)
        def read():
            try:
                # The existing reader is reused by the lookup. Abort before
                # 1,000 VM instructions: a full scan of either archive fails.
                with self.store.reading(), self.store._connection() as db:
                    # Load the schema before counting query work.
                    db.execute("SELECT 1 FROM app_control_requests LIMIT 1").fetchone()
                    db.set_progress_handler(lambda: 1, 1000)
                try:
                    result.extend(self.control.sidecar_request_ids(self.target))
                finally:
                    with self.store.reading(), self.store._connection() as connection:
                        connection.set_progress_handler(None, 0)
            except Exception as error:
                failures.append(error)
            finally:
                finished.set()
        writer = threading.Thread(target=hold_writer)
        reader = threading.Thread(target=read)
        writer.start()
        try:
            self.assertTrue(entered.wait(2))
            reader.start()
            self.assertTrue(finished.wait(2), "Read-only sidecar discovery waited behind a writer")
        finally:
            release.set()
            writer.join(5)
            if reader.ident is not None:
                reader.join(5)
        self.assertEqual(failures, [])
        self.assertEqual(set(result), {"queued_sidecar", "running", "failed", "uncertain"})

    def test_http_attachment_controls_and_workspace_isolation(self):
        server = make_ui_server(self.store, host="127.0.0.1", port=0, cwd=str(self.root), browser_sessions=self.sessions)
        for component in (server.app_control, self.sessions.inbox_wake, self.sessions.sidecars):
            component.close()
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base = "http://127.0.0.1:" + str(server.server_address[1])
        def get(path):
            with urllib.request.urlopen(base + path) as response:
                return json.load(response)
        token = get("/api/browser/config")["token"]
        path = "/api/browser/threads/" + self.target + "/sidecars"
        def post(body, auth=token):
            request = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json", "X-Agent-Coord-Token": auth})
            with urllib.request.urlopen(request) as response:
                return json.load(response)
        try:
            queued = post({"purpose": "Verify checkout", "request_id": "http-watch"})
            self.assertEqual(queued["status"], "queued")
            self.assertEqual(get(path)["requests"][0]["request_id"], "http-watch")
            metrics = get("/api/browser/performance")
            self.assertGreater(metrics["requests"]["sidecar_status"]["count"], 0)
            self.worker.process_once()
            watch = get(path)["watches"][0]
            self.assertEqual(watch["target_id"], self.target)
            self.assertEqual(post({"id": watch["id"], "action": "pause"})["state"], "paused")
            self.assertEqual(post({"id": watch["id"], "action": "detach"})["state"], "detached")
            with self.assertRaises(urllib.error.HTTPError) as rejected:
                post({"purpose": "Bad token"}, auth="invalid")
            self.assertEqual(rejected.exception.code, 403)
            rejected.exception.close()
            self.store.register(session_id="outside", client="codex", cwd=str(self.root.parent))
            with self.assertRaises(urllib.error.HTTPError) as outside:
                get("/api/browser/threads/outside/sidecars")
            outside.exception.close()
            for asset in ("sidecars.js", "sidecars.css"):
                with urllib.request.urlopen(base + "/" + asset) as response:
                    self.assertEqual(response.status, 200)
        finally:
            server.shutdown(); server.server_close(); worker.join(5)

    def test_corrective_message_is_once_and_budget_is_durable(self):
        watch = self.attach(mode="message", max_interventions=1)
        review = self.review(watch)
        self.report(watch, review, verdict="watching", message="Run tests")
        self.report(watch, review, verdict="watching", message="Run tests")
        self.assertEqual(len(self.store.inbox(self.target, mark_delivered=False)), 1)
        self.finish_target()
        review = self.review(watch)
        with self.assertRaisesRegex(CoordinationError, "cannot send"):
            self.report(watch, review, verdict="watching", message="Try again")
        self.assertEqual(self.watches.get(watch["id"])["interventions"], 1)

    def test_corrective_message_wakes_target_and_arrives_in_the_new_turn(self):
        watch = self.attach(mode="message")
        self.report(watch, self.review(watch), verdict="watching", message="Run the payment tests")
        self.sessions.inbox_wake.process_once()
        self.assertIn(self.target, self.sessions.active)
        self.sessions.persistence.flush()
        self.assertEqual(self.store.inbox(self.target), [])
        prompt = self.sessions.read(self.target)['thread']['turns'][-1]['items'][0]['content'][0]['text']
        self.assertIn("Run the payment tests", prompt)
        received = self.store.inbox(self.target, include_delivered=True, mark_delivered=False)
        self.assertEqual(len(received), 1)
        self.assertIsNotNone(received[0]['delivered_at'])

    def test_queued_intervention_is_discarded_after_new_user_task_or_detach(self):
        for change in ("new-task", "detach", "stop"):
            with self.subTest(change=change):
                watch = self.attach(mode="message")
                self.report(watch, self.review(watch), verdict="watching", message="Old correction")
                if change == "new-task":
                    self.store.threads.start_turn(self.target, turn_id="new-user-task")
                elif change == "stop":
                    self.sessions.inbox_wake.pause(self.target, "Stopped by user", kind="stop")
                else:
                    self.watches.change(watch["id"], "detach", caller="owner")
                self.assertEqual(self.store.inbox(self.target, mark_delivered=False), [])
                self.sessions.inbox_wake.resume(self.target)
                self.store.touch(self.target, turn_active=False)

    def test_retry_existing_attachment_after_it_starts_is_idempotent(self):
        peer = self.sessions.create({"name": "Reviewer", "cwd": str(self.root)})["session"]["thread_id"]
        payload = dict(target_id=self.target, purpose="Verify checkout", existing_id=peer)
        request = self.control.request("sidecar", "owner", payload, request_id="retry-existing")
        self.worker.process_once()
        self.store.touch(peer, turn_active=True)
        again = self.control.request("sidecar", "owner", payload, request_id="retry-existing")
        self.assertEqual(again["status"], "completed")
        self.assertEqual(len(self.watches.list(self.target)), 1)
        with self.assertRaises(CoordinationError):
            self.control.request("sidecar", "owner", dict(payload, purpose="Another purpose"), request_id=request["request_id"])

    def test_stale_evidence_and_stop_hold_correction_instead_of_sending_it(self):
        watch = self.attach(mode="message")
        review = self.review(watch)
        self.finish_target("New evidence")
        with self.assertRaisesRegex(CoordinationError, "activity changed"):
            self.report(watch, review, verdict="complete")
        held = self.report(watch, review, verdict="watching", message="Do old work")
        self.assertEqual(held["correction"], {"state": "held", "reason": HELD_FOR_ACTIVITY})
        self.assertEqual(held["held_correction"]["count"], 1)
        self.assertEqual((held["interventions"], self.store.inbox(self.target, mark_delivered=False)), (0, []))
        review = self.review(watch)
        self.report(watch, review, verdict="watching", resolve_held=True, finding="The new evidence fixed it.")
        self.finish_target("More evidence")
        review = self.review(watch)
        self.sessions.inbox_wake.pause(self.target, "Stopped by user", kind="stop")
        held = self.report(watch, review, verdict="watching", message="Continue")
        self.assertEqual(held["correction"]["state"], "held")
        self.assertEqual(self.store.inbox(self.target, mark_delivered=False), [])
        self.assertEqual(self.watches.get(watch["id"])["status"], "paused")

    def corrections(self, watch):
        with self.store.reading(), self.store._connection() as db:
            return [dict(row) for row in db.execute(
                """SELECT review_id, state, message_id, disposed_review_id FROM sidecar_corrections
                   WHERE watch_id=? ORDER BY id""", (watch["id"],))]

    def test_correction_held_across_a_new_target_turn_reaches_the_target_once_after_a_fresh_review(self):
        watch = self.attach(mode="message", continuous=True, context_mode="stateless", max_reviews=0,
                            max_interventions=3)
        r1 = self.review(watch)
        # The target begins another turn while the reviewer is still writing its report.
        running = self.append_turn([{"id": "next", "type": "agentMessage", "text": "Answering the next request"}],
                                   status="inProgress")
        self.store.touch(self.target, turn_active=True)
        correction = "Qualify the food-safety assurance; storage history is unknown."
        held = self.report(watch, r1, verdict="watching", finding="support=unsupported", message=correction)
        self.assertEqual(held["correction"], {"state": "held", "reason": HELD_FOR_ACTIVITY})
        self.assertEqual((held["interventions"], self.store.inbox(self.target, mark_delivered=False)), (0, []))
        # Nothing is reviewed or sent while the target works, and its history is not copied.
        self.now += 60
        with patch.object(self.runtime, "snapshot", side_effect=AssertionError("A busy target must not be copied")):
            self.runtime.process_once()
            self.runtime.process_once()
        self.assertIsNone(self.watches.get(watch["id"])["review_id"])
        self.end_turn(running)

        # A restarted runtime still owes the held correction one fresh review.
        restarted = SidecarRuntime(self.sessions)
        restarted.process_once()
        current = self.watches.get(watch["id"])
        r2 = current["review_id"]
        self.assertIsNotNone(r2)
        evidence = self.watches.evidence(watch["id"], r2, current["sidecar_id"])
        self.assertEqual([turn["turn_id"] for turn in evidence["turns"]], [running])
        self.assertEqual([(entry["review_id"], entry["message"]) for entry in evidence["held_corrections"]],
                         [(r1, correction)])
        prompt = self.store.inbox(current["sidecar_id"], mark_delivered=False)[-1]["body"]
        self.assertIn("held_corrections", prompt)
        self.assertIn("--resolve-held", prompt)
        with self.assertRaisesRegex(CoordinationError, f"held corrections from reviews {r1}"):
            self.report(watch, r2, verdict="watching")
        for _ in range(2):  # an exact retry is idempotent
            sent = self.report(watch, r2, verdict="watching", finding="Still unqualified.", message=correction)
        self.assertEqual(sent["correction"], {"state": "sent", "reason": None})
        self.assertIsNone(sent["held_correction"])
        self.assertEqual(sent["interventions"], 1)
        inbox = self.store.inbox(self.target, mark_delivered=False)
        self.assertEqual(len(inbox), 1)
        self.assertIn(correction, inbox[0]["body"])
        self.assertEqual([(row["review_id"], row["state"], row["disposed_review_id"]) for row in self.corrections(watch)],
                         [(r1, "superseded", r2), (r2, "sent", None)])
        # Nothing further is due without a new completion.
        for _ in range(3):
            self.now += 60
            restarted.process_once()
            self.runtime.process_once()
        current = self.watches.get(watch["id"])
        self.assertEqual((current["reviews"], current["review_id"]), (2, None))

    def test_held_correction_makes_a_silent_completion_reviewable_and_resolution_closes_it(self):
        watch = self.attach(mode="message")
        r1 = self.review(watch)
        silent = self.finish_silent_target("Automatic result")
        self.report(watch, r1, verdict="watching", message="Cite the source.")
        r2 = self.review(watch)
        self.assertIsNotNone(r2)
        evidence = self.watches.evidence(watch["id"], r2, watch["sidecar_id"])
        self.assertEqual([turn["turn_id"] for turn in evidence["turns"]], [silent])
        self.assertEqual([entry["review_id"] for entry in evidence["held_corrections"]], [r1])
        with self.assertRaisesRegex(CoordinationError, "omit --resolve-held"):
            self.report(watch, r2, verdict="watching", message="Cite it.", resolve_held=True)
        with self.assertRaisesRegex(CoordinationError, "held corrections"):
            self.report(watch, r2, verdict="complete")
        resolved = self.report(watch, r2, verdict="watching", resolve_held=True, finding="The automatic turn cited it.")
        self.assertIsNone(resolved["held_correction"])
        self.assertNotIn("correction", resolved)
        self.assertEqual(self.store.inbox(self.target, mark_delivered=False), [])
        self.assertEqual([(row["state"], row["disposed_review_id"]) for row in self.corrections(watch)], [("resolved", r2)])
        # With nothing held, silent completions again advance without a review.
        self.finish_silent_target("Another automatic result")
        self.runtime.process_once()
        current = self.watches.get(watch["id"])
        self.assertEqual((current["reviews"], current["review_id"]), (2, None))

    def test_correction_held_for_a_paused_target_is_reviewed_after_resume_and_cooldown(self):
        watch = self.attach(mode="message")
        r1 = self.review(watch)
        self.sessions.inbox_wake.pause(self.target, "Stopped by user", kind="stop")
        self.report(watch, r1, verdict="watching", message="Add the tests.")
        self.now += 60
        self.runtime.process_once()
        self.assertIsNone(self.watches.get(watch["id"])["review_id"])
        self.sessions.inbox_wake.resume(self.target)
        with self.store._connection() as db:
            db.execute("UPDATE sidecar_watches SET last_review_at=? WHERE id=?", (self.now - 5, watch["id"]))
        self.runtime.process_once()
        self.assertIsNone(self.watches.get(watch["id"])["review_id"])
        self.now += 6
        r2 = self.review(watch)
        self.assertIsNotNone(r2)
        evidence = self.watches.evidence(watch["id"], r2, watch["sidecar_id"])
        self.assertEqual((evidence["turns"], len(evidence["held_corrections"])), ([], 1))
        self.assertEqual(self.report(watch, r2, verdict="watching", message="Add the tests.")["correction"]["state"], "sent")
        self.assertEqual(len(self.store.inbox(self.target, mark_delivered=False)), 1)
        self.now += 60
        self.runtime.process_once()
        self.assertIsNone(self.watches.get(watch["id"])["review_id"])

    def test_queued_correction_returns_to_review_when_a_user_turn_wins_delivery(self):
        watch = self.attach(mode="message", max_interventions=1)
        r1 = self.review(watch)
        self.report(watch, r1, verdict="watching", message="Run the payment tests.")
        self.assertEqual(self.watches.get(watch["id"])["interventions"], 1)
        user_turn = self.append_turn([{"id": "u", "type": "agentMessage", "text": "Handling the user's new task"}],
                                     status="inProgress")
        self.store.touch(self.target, turn_active=True)
        self.assertEqual(self.store.inbox(self.target, mark_delivered=False), [])
        current = self.watches.get(watch["id"])
        # The undelivered message no longer counts against the budget; the correction awaits review.
        self.assertEqual((current["interventions"], current["held_correction"]["count"]), (0, 1))
        self.assertEqual([(row["state"], row["message_id"]) for row in self.corrections(watch)], [("held", None)])
        self.end_turn(user_turn)
        r2 = self.review(watch)
        evidence = self.watches.evidence(watch["id"], r2, watch["sidecar_id"])
        self.assertEqual([entry["review_id"] for entry in evidence["held_corrections"]], [r1])
        sent = self.report(watch, r2, verdict="watching", message="Run the payment tests.")
        self.assertEqual(sent["interventions"], 1)
        pending = self.store.inbox(self.target, mark_delivered=False)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["thread_id"], f"event:sidecar:{watch['id']}:intervention:{r2}")
        self.assertEqual([row["state"] for row in self.corrections(watch)], ["superseded", "sent"])

    def test_pause_detach_and_attention_withdraw_held_corrections(self):
        for action in ("pause", "detach", "attention"):
            with self.subTest(action=action):
                watch = self.attach(mode="message")
                review = self.review(watch)
                self.finish_target("Newer work")
                self.report(watch, review, verdict="watching", message="Old correction")
                if action == "attention":
                    review = self.review(watch)
                    self.report(watch, review, verdict="attention", finding="The user must decide.")
                else:
                    self.watches.change(watch["id"], action, caller="owner")
                self.assertEqual([row["state"] for row in self.corrections(watch)], ["withdrawn"])
                if action != "detach":
                    resumed = self.watches.change(watch["id"], "resume", caller="owner")
                    self.assertIsNone(resumed["held_correction"])
                self.assertEqual(self.store.inbox(self.target, mark_delivered=False), [])
                if action != "detach":
                    self.watches.change(watch["id"], "detach", caller="owner")

    def test_a_watch_without_message_authority_never_holds_a_correction(self):
        watch = self.attach()
        review = self.review(watch)
        self.finish_target("Newer work")
        with self.assertRaisesRegex(CoordinationError, "cannot send"):
            self.report(watch, review, verdict="watching", message="Fix it")
        self.assertEqual(self.corrections(watch), [])

    def test_pause_detach_invalidate_running_review_and_suppress_pending_wake(self):
        for action in ("pause", "detach"):
            with self.subTest(action=action):
                watch = self.attach(mode="message")
                review = self.review(watch)
                self.watches.change(watch["id"], action, caller="owner")
                with self.assertRaisesRegex(CoordinationError, "no longer active"):
                    self.report(watch, review, verdict="watching", message="Continue")
                self.assertEqual(self.store.inbox(watch["sidecar_id"], mark_delivered=False), [])
                self.sessions.inbox_wake.process_once()
                self.assertNotIn(watch["sidecar_id"], self.sessions.active)

    def test_detach_releases_a_pause_that_held_only_the_withdrawn_review(self):
        def pause(thread):
            with self.store._connection() as db:
                return dict(db.execute("SELECT paused, pause_kind, wake_message_id FROM browser_inbox_wake WHERE thread_id=?",
                                       (thread,)).fetchone())
        def assignment(sidecar):
            with self.store._connection() as db:
                return db.execute("""SELECT id FROM messages WHERE recipient_session_id=? AND delivered_at IS NULL
                    AND thread_id GLOB 'event:sidecar:*:review:*'""", (sidecar,)).fetchone()[0]
        watch = self.attach()
        self.review(watch)
        sidecar = watch["sidecar_id"]
        held = assignment(sidecar)
        self.sessions.inbox_wake.pause(sidecar, "Codex did not respond to thread/read; refresh before retrying.",
                                       kind="pre_submit", message_id=held)
        self.watches.change(watch["id"], "detach", caller="owner")
        self.assertEqual(pause(sidecar), {"paused": 0, "pause_kind": None, "wake_message_id": None})
        self.assertFalse(self.store.threads.get(sidecar, history=True)["wake_paused"])
        self.assertEqual(self.store.threads.get(sidecar)["attention"], "now")

        # A pause that holds a message still waiting stays.
        other = self.attach()
        self.review(other)
        sidecar = other["sidecar_id"]
        pending = self.store.send_message(sender_session_id="owner", recipient_session_id=sidecar,
                                          body="Unrelated request", classification="action_required")
        self.sessions.inbox_wake.pause(sidecar, "Provider unavailable", kind="pre_submit", message_id=pending["id"])
        self.watches.change(other["id"], "detach", caller="owner")
        self.assertEqual(pause(sidecar), {"paused": 1, "pause_kind": "pre_submit", "wake_message_id": pending["id"]})

    def test_complete_ends_assignment_continuous_keeps_watching(self):
        for continuous in (False, True):
            watch = self.attach(continuous=continuous)
            review = self.review(watch)
            self.report(watch, review, verdict="complete", finding="All acceptance checks passed.")
            self.finish_target()
            self.runtime.process_once()
            current = self.watches.get(watch["id"])
            self.assertEqual(current["reviews"], 2 if continuous else 1)
            self.assertEqual(current["state"], "active" if continuous else "complete")

    def test_review_budget_and_missing_report_require_attention(self):
        watch = self.attach(max_reviews=1)
        self.report(watch, self.review(watch), verdict="watching")
        self.finish_target()
        self.runtime.process_once()
        self.assertEqual(self.watches.get(watch["id"])["state"], "attention")
        with self.assertRaisesRegex(CoordinationError, "budget"):
            self.watches.change(watch["id"], "resume", caller="owner")
        other = self.attach()
        review = self.review(other)
        self.store.threads.start_turn(other["sidecar_id"], turn_id="review-turn")
        self.store.touch(other["sidecar_id"], turn_active=True)
        self.store.inbox(other["sidecar_id"])
        self.store.threads.finish_turn(other["sidecar_id"], turn_id="review-turn")
        self.runtime.process_once()
        self.assertIn("without a report", self.watches.get(other["id"])["finding"])

    def test_unreported_review_restores_position_and_retries_after_restart(self):
        baseline = self.finish_target()
        watch = self.attach(continuous=True, context_mode="stateless", include_silent=True)
        previous = self.report(watch, self.review(watch), verdict="watching")
        missed = self.finish_silent_target("Needs a verdict")
        abandoned = self.review(watch)
        reviewer = self.watches.get(watch["id"])["sidecar_id"]
        self.store.threads.start_turn(reviewer, turn_id="review-turn")
        self.store.touch(reviewer, turn_active=True)
        self.store.inbox(reviewer)
        self.store.threads.finish_turn(reviewer, turn_id="review-turn")
        self.store.touch(reviewer, turn_active=False)
        self.runtime = SidecarRuntime(self.sessions)
        self.runtime.process_once()
        stopped = self.watches.get(watch["id"])
        self.assertEqual(stopped["state"], "attention")
        self.assertEqual((stopped["last_turn_id"], stopped["cursor"]), (baseline, previous["cursor"]))

        later = self.finish_target("Arrived before resume")
        self.watches.change(watch["id"], "resume", caller="owner")
        with self.assertRaisesRegex(CoordinationError, "no longer active"):
            self.report(watch, abandoned, verdict="watching")
        retry = self.review(watch)
        current = self.watches.get(watch["id"])
        evidence = self.watches.evidence(watch["id"], retry, current["sidecar_id"])
        self.assertEqual([turn["turn_id"] for turn in evidence["turns"]], [missed, later])
        self.report(watch, retry, verdict="watching")
        self.assertIsNone(self.review(watch))

    def test_resume_retries_initial_packet_even_after_recent_window_moves(self):
        first = self.finish_target()
        watch = self.attach()
        self.review(watch)
        paused = self.watches.change(watch["id"], "pause", caller="owner")
        self.assertEqual((paused["cursor"], paused["last_turn_id"]), (0, None))
        later = [self.finish_target() for _ in range(8)]
        self.watches.change(watch["id"], "resume", caller="owner")
        retry = self.review(watch)
        evidence = self.watches.evidence(watch["id"], retry, watch["sidecar_id"])
        self.assertEqual([turn["turn_id"] for turn in evidence["turns"]], [first] + later)

    def test_legacy_pending_review_recovers_last_verdict_on_direct_resume(self):
        baseline = self.finish_target()
        watch = self.attach()
        previous = self.report(watch, self.review(watch), verdict="watching")
        missed = self.finish_target()
        abandoned = self.review(watch)
        with self.store._connection() as db:
            db.execute("""UPDATE sidecar_reviews SET evidence_json=json_remove(
                          evidence_json, '$.previous_cursor', '$.previous_last_turn_id') WHERE id=?""",
                       (abandoned,))
        resumed = self.watches.change(watch["id"], "resume", caller="owner")
        self.assertEqual((resumed["cursor"], resumed["last_turn_id"]), (previous["cursor"], baseline))
        retry = self.review(watch)
        packet = self.watches.evidence(watch["id"], retry, watch["sidecar_id"])
        self.assertEqual([turn["turn_id"] for turn in packet["turns"]], [missed])

    def test_empty_initial_history_does_not_limit_first_incremental_review(self):
        watch = self.attach()
        self.report(watch, self.review(watch), verdict="watching")
        expected = [self.finish_target() for _ in range(9)]
        packet = self.watches.evidence(watch["id"], self.review(watch), watch["sidecar_id"])
        self.assertEqual([turn["turn_id"] for turn in packet["turns"]], expected)

    def test_stateless_catch_up_covers_every_completion_once_with_a_verdict(self):
        self.finish_target()
        watch = self.attach(continuous=True, context_mode="stateless", include_silent=True,
                            mode="message", max_reviews=0)
        self.report(watch, self.review(watch), verdict="watching")
        oversized = self.append_turn([
            {"id": str(index), "type": "agentMessage", "text": "X" * 5000} for index in range(7)
        ])
        expected = [oversized] + [self.finish_silent_target("S" * 5000) for _ in range(12)]
        with self.store.reading(), self.store._connection() as db:
            cursors = dict(db.execute("SELECT turn_key, id FROM turn_completions WHERE thread_id=?", (self.target,)))
        for index in range(len(expected)):
            review = self.review(watch)
            if review is None:
                break
            current = self.watches.get(watch["id"])
            evidence = self.watches.evidence(watch["id"], review, current["sidecar_id"])
            turns = evidence["turns"]
            self.assertEqual(evidence["skipped_turns"], 0)
            self.assertLessEqual(sum(len(item["record"]) for turn in turns for item in turn["items"]), 18000)
            values = dict(verdict="watching")
            if index == 0:
                self.assertEqual([turn["turn_id"] for turn in turns], [oversized])
                self.assertTrue(evidence["truncated"])
                with self.assertRaises(CoordinationError):
                    self.report(watch, review, verdict="complete")
                # A correction on a partial packet waits for the turns still unread.
                values["message"] = "Premature correction"
            elif index == 1:
                self.assertEqual([entry["message"] for entry in evidence["held_corrections"]], ["Premature correction"])
                values["resolve_held"] = True
            last = turns[-1]["turn_id"]
            self.assertEqual(evidence["completion_cursor"], cursors[last])
            self.assertEqual(self.review(watch), review)
            reported = self.report(watch, review, **values)
            if index == 0:
                self.assertEqual(reported["correction"], {"state": "held", "reason": HELD_FOR_BACKLOG})
            self.assertEqual((reported["last_turn_id"], reported["cursor"]), (last, cursors[last]))
            self.now += 11
        self.assertIsNone(self.review(watch))
        with self.store.reading(), self.store._connection() as db:
            packets = db.execute("""SELECT evidence_json FROM sidecar_reviews
                                    WHERE watch_id=? AND report_json IS NOT NULL ORDER BY id""",
                                 (watch["id"],)).fetchall()
        covered = [turn["turn_id"] for packet in packets[1:] for turn in json.loads(packet[0])["turns"]]
        self.assertEqual(covered, expected)

    def test_existing_agent_roles_access_and_evidence_bounds(self):
        peer = self.sessions.create({"name": "Reviewer", "cwd": str(self.root)})["session"]["thread_id"]
        watch = self.attach(existing_id=peer)
        self.assertEqual(watch["sidecar_id"], peer)
        with self.assertRaises(CoordinationError):
            self.attach(existing_id=peer)
        with self.assertRaises(CoordinationError):
            self.control.request("sidecar", peer, dict(target_id=self.target, purpose="Recursive watch"))
        self.finish_target("x" * 100000)
        review = self.review(watch)
        with self.assertRaises(CoordinationError):
            self.watches.evidence(watch["id"], review, "owner")
        evidence = self.watches.evidence(watch["id"], review, peer)
        self.assertTrue(evidence["truncated"])
        self.assertLess(len(json.dumps(evidence)), 32000)
        with self.assertRaises(CoordinationError):
            self.watches.change(watch["id"], "detach", caller=peer)

    def test_cli_attach_and_evidence_share_runtime_and_identity(self):
        def cli(*args, caller="owner"):
            completed = subprocess.run([str(PLUGIN_SCRIPTS / "agent-coord"), "--db", str(self.store.database_path), "sidecar", *args],
                cwd=self.root, env=dict(os.environ, AGENT_COORD_SESSION_ID=caller), capture_output=True, text=True, timeout=10)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            return json.loads(completed.stdout)
        queued = cli("attach", "--target", self.target, "--purpose", "Verify checkout", "--request-id", "cli-attachment")
        self.assertEqual(queued["status"], "queued")
        self.worker.process_once()
        watch = self.control.status(queued["request_id"])["result"]
        review = self.review(watch)
        evidence = cli("evidence", watch["id"], "--review", str(review), caller=watch["sidecar_id"])
        self.assertEqual(evidence["target_id"], self.target)
        cli("report", watch["id"], "--review", str(review), "--verdict", "complete", "--finding", "Verified tests", caller=watch["sidecar_id"])
        self.assertEqual(cli("show", watch["id"])["state"], "complete")

    def test_continuous_standing_watch_supports_unlimited_and_renewable_budgets(self):
        for bad_kwargs in (
            {"max_reviews": -1},
            {"max_interventions": -1},
            {"max_reviews": True},
            {"max_interventions": False},
            {"context_mode": "invalid"},
            {"yolo": "yes"},
        ):
            with self.subTest(bad_kwargs=bad_kwargs), self.assertRaises(CoordinationError):
                self.watches.validate("owner", dict(target_id=self.target, purpose="Check bounds", **bad_kwargs))

        # Arbitrary 100 / 10 ceilings are lifted for both bounded and continuous watches; 0 means unlimited.
        high_limits = self.watches.validate(
            "owner",
            dict(target_id=self.target, purpose="High budget", continuous=False, max_reviews=500, max_interventions=50),
        )
        self.assertEqual(high_limits["max_reviews"], 500)
        self.assertEqual(high_limits["max_interventions"], 50)
        zero_limits = self.watches.validate(
            "owner",
            dict(target_id=self.target, purpose="Unlimited budget", continuous=False, max_reviews=0, max_interventions=0),
        )
        self.assertEqual(zero_limits["max_reviews"], 0)
        self.assertEqual(zero_limits["max_interventions"], 0)

        unlimited = self.attach(continuous=True, mode="message", max_reviews=0, max_interventions=0)
        for step in range(3):
            review_id = self.review(unlimited)
            self.assertIsNotNone(review_id)
            inbox_prompt = self.store.inbox(unlimited["sidecar_id"], mark_delivered=False)[-1]["body"]
            self.assertIn("Remaining reviews: unlimited", inbox_prompt)
            self.assertIn("Remaining corrective messages: unlimited", inbox_prompt)
            self.report(unlimited, review_id, verdict="watching", message=f"Follow-up {step}")
            self.store.inbox(self.target)
            self.finish_target(f"Step {step} done")
        self.assertEqual(self.watches.get(unlimited["id"])["state"], "active")
        self.assertEqual(self.watches.get(unlimited["id"])["reviews"], 3)
        self.assertEqual(self.watches.get(unlimited["id"])["interventions"], 3)
        self.watches.change(unlimited["id"], "detach", caller="owner")

        renewable = self.attach(continuous=True, mode="message", max_reviews=1, max_interventions=1)
        first_review = self.review(renewable)
        self.report(renewable, first_review, verdict="watching", message="One correction")
        self.store.inbox(self.target)
        self.finish_target("Next turn")
        self.runtime.process_once()
        exhausted = self.watches.get(renewable["id"])
        self.assertEqual(exhausted["state"], "attention")
        resumed = self.watches.change(renewable["id"], "resume", caller="owner")
        self.assertEqual(resumed["state"], "active")
        self.assertEqual(resumed["reviews"], 0)
        self.assertEqual(resumed["interventions"], 0)
        renewed_review = self.review(renewable)
        self.assertIsNotNone(renewed_review)

    def test_delta_mode_sends_only_unreviewed_turns_with_fallback_and_skipped_count(self):
        initial_ids = [self.finish_target(f"Initial turn {idx}") for idx in range(7)]
        watch = self.attach(context_mode="delta")
        self.assertEqual(watch["context_mode"], "delta")
        self.assertTrue(self.store.threads.get(watch["sidecar_id"])["quiet"])

        # First review sends bounded catch-up history[-6:] and records 1 skipped earlier turn.
        r1 = self.review(watch)
        ev1 = self.watches.evidence(watch["id"], r1, watch["sidecar_id"])
        self.assertEqual([t["turn_id"] for t in ev1["turns"]], initial_ids[-6:])
        self.assertEqual(ev1["skipped_turns"], 1)
        self.assertFalse(ev1["truncated"], "an earlier turn outside the window is skipped, not truncated")
        self.report(watch, r1, verdict="watching", finding="Initial catch-up reviewed.")

        # Second review slices ONLY the single newly completed turn (no 6x duplication).
        t8 = self.finish_target("Incremental turn 8")
        r2 = self.review(watch)
        ev2 = self.watches.evidence(watch["id"], r2, watch["sidecar_id"])
        self.assertEqual([t["turn_id"] for t in ev2["turns"]], [t8])
        self.assertEqual(ev2["skipped_turns"], 0)
        self.assertFalse(ev2["truncated"])
        self.report(watch, r2, verdict="watching", finding="Turn 8 reviewed.")

        # An over-budget delta defers the suffix. No new completion is needed to schedule it.
        oversized_ids = [self.finish_target(f"Large payload {idx}: " + ("Z" * 5000)) for idx in range(6)]
        r3 = self.review(watch)
        ev3 = self.watches.evidence(watch["id"], r3, watch["sidecar_id"])
        included_ids = [t["turn_id"] for t in ev3["turns"]]
        self.assertEqual(included_ids, oversized_ids[:len(included_ids)])
        self.assertLess(len(included_ids), len(oversized_ids))
        self.assertEqual(ev3["skipped_turns"], 0)
        self.assertEqual(ev3["deferred_turns"], len(oversized_ids) - len(included_ids))
        self.assertTrue(ev3["truncated"])
        self.report(watch, r3, verdict="watching", finding="Oversized delta reviewed.")

        self.now += 11
        remainder = self.review(watch)
        packet = self.watches.evidence(watch["id"], remainder, watch["sidecar_id"])
        self.assertEqual(included_ids + [turn["turn_id"] for turn in packet["turns"]], oversized_ids)
        self.report(watch, remainder, verdict="watching")

        # If last_turn_id is no longer in saved display history, delta mode falls back to [-6:].
        with self.sessions.lock:
            self.sessions._history(self.target)["turns"] = [
                {"id": f"compacted-{idx}", "status": "completed", "items": [{"id": f"m-{idx}", "type": "agentMessage", "text": f"Compacted {idx}"}]}
                for idx in range(8)
            ]
        t_after_compaction = self.finish_target("Post-compaction turn")
        r4 = self.review(watch)
        ev4 = self.watches.evidence(watch["id"], r4, watch["sidecar_id"])
        self.assertEqual(len(ev4["turns"]), 6)
        self.assertEqual(ev4["turns"][-1]["turn_id"], t_after_compaction)
        self.assertEqual(ev4["skipped_turns"], 3)

    def append_turn(self, items, status="completed"):
        self.store.threads.start_turn(self.target, turn_id="target-" + str(self.now))
        turn_id = self.store.threads.get(self.target)["turn_key"]
        with self.sessions.lock:
            self.sessions._history(self.target)["turns"].append(
                {"id": turn_id, "status": status, "items": copy.deepcopy(items)})
        if status != "inProgress":
            self.end_turn(turn_id)
        return turn_id

    def end_turn(self, turn_id):
        with self.sessions.lock:
            next(turn for turn in self.sessions._history(self.target)["turns"] if turn["id"] == turn_id)["status"] = "completed"
        self.store.threads.finish_turn(self.target, turn_id=turn_id, status="completed")
        self.store.touch(self.target, turn_active=False)
        self.now += 11

    def evidence_records(self, evidence):
        return {item["item_id"]: item for turn in evidence["turns"] for item in turn["items"]}

    def test_evidence_preserves_tool_call_names_and_inputs_of_every_provider(self):
        watch = self.attach()
        self.append_turn([
            {"id": "codex-command", "type": "commandExecution", "command": "pytest tests/test_payment.py",
             "aggregatedOutput": "3 passed", "exitCode": 0, "status": "completed"},
            {"id": "codex-mcp", "type": "mcpToolCall", "server": "ledger", "tool": "post_entry",
             "arguments": {"account": "4010", "amount": 125}, "result": {"entry": 77}, "status": "completed"},
            {"id": "claude-tool", "type": "mcpToolCall", "tool": "Bash",
             "arguments": {"command": "git push origin main"}, "result": "Everything up-to-date", "status": "completed"},
            {"id": "antigravity-tool", "type": "mcpToolCall", "tool": "Run command", "providerToolName": "run_command",
             "arguments": {"CommandLine": "npm test"}, "result": "12 passing", "status": "completed"},
            {"id": "muse-tool", "type": "toolCall", "name": "read_file",
             "input": {"path": "checkout/payment.py"}, "output": "def charge(): ...", "status": "completed"},
            {"id": "hidden", "type": "reasoning", "text": "Private deliberation."},
        ])
        evidence = self.watches.evidence(watch["id"], self.review(watch), watch["sidecar_id"])
        records = {identity: json.loads(item["record"]) for identity, item in self.evidence_records(evidence).items()}
        self.assertNotIn("hidden", records)
        self.assertEqual(records["codex-command"]["command"], "pytest tests/test_payment.py")
        self.assertEqual((records["codex-mcp"]["server"], records["codex-mcp"]["tool"]), ("ledger", "post_entry"))
        self.assertEqual(records["codex-mcp"]["arguments"], {"account": "4010", "amount": 125})
        self.assertEqual(records["claude-tool"]["tool"], "Bash")
        self.assertEqual(records["claude-tool"]["arguments"], {"command": "git push origin main"})
        self.assertEqual(records["antigravity-tool"]["providerToolName"], "run_command")
        self.assertEqual(records["antigravity-tool"]["arguments"], {"CommandLine": "npm test"})
        self.assertEqual((records["muse-tool"]["name"], records["muse-tool"]["input"]),
                         ("read_file", {"path": "checkout/payment.py"}))
        self.assertEqual(records["muse-tool"]["output"], "def charge(): ...")
        self.assertFalse(evidence["truncated"])
        self.assertFalse(any(item["truncated"] for item in self.evidence_records(evidence).values()))

    def test_oversized_tool_input_is_bounded_without_displacing_its_name_status_or_result(self):
        watch = self.attach()
        self.append_turn([
            {"id": "write", "type": "mcpToolCall", "tool": "Write",
             "arguments": {"file_path": "checkout/payment.py", "content": "A" * 200000},
             "result": "File created successfully", "status": "completed"},
            {"id": "command", "type": "commandExecution", "command": "python - <<'EOF'\n" + "B" * 200000,
             "aggregatedOutput": "C" * 200000, "exitCode": 1, "status": "failed"},
        ])
        evidence = self.watches.evidence(watch["id"], self.review(watch), watch["sidecar_id"])
        items = self.evidence_records(evidence)
        self.assertTrue(evidence["truncated"])
        for item in items.values():
            self.assertTrue(item["truncated"])
            self.assertLessEqual(len(item["record"]), 4000)
        self.assertIn('"tool": "Write"', items["write"]["record"])
        self.assertIn("checkout/payment.py", items["write"]["record"])
        self.assertIn('"result": "File created successfully"', items["write"]["record"])
        self.assertIn('"status": "completed"', items["write"]["record"])
        self.assertIn("characters omitted]", items["write"]["record"])
        # A long command and a long output share the budget; neither hides the other.
        self.assertIn('"exitCode": 1', items["command"]["record"])
        self.assertGreater(items["command"]["record"].count("B"), 1000)
        self.assertGreater(items["command"]["record"].count("C"), 1000)
        self.assertLess(len(json.dumps(evidence)), 32000)

    def test_truncation_reports_only_evidence_removed_by_a_budget(self):
        for index in range(9):
            self.finish_target(f"Earlier turn {index}")
        watch = self.attach()
        first = self.watches.evidence(watch["id"], self.review(watch), watch["sidecar_id"])
        self.assertEqual((len(first["turns"]), first["skipped_turns"]), (6, 3))
        self.assertFalse(first["truncated"], "every selected turn fits; nothing was clipped")
        self.report(watch, first_review := self.watches.get(watch["id"])["review_id"], verdict="watching")
        self.assertIsNotNone(first_review)

        self.append_turn([
            {"id": "reasoning", "type": "reasoning", "text": "R" * 50000},
            {"id": "answer", "type": "agentMessage", "text": "D" * 3000},
        ])
        fitting = self.watches.evidence(watch["id"], self.review(watch), watch["sidecar_id"])
        self.assertEqual((len(fitting["turns"]), fitting["skipped_turns"], fitting["truncated"]), (1, 0, False))
        self.report(watch, self.watches.get(watch["id"])["review_id"], verdict="watching")

        self.finish_target("E" * 5000)
        clipped = self.watches.evidence(watch["id"], self.review(watch), watch["sidecar_id"])
        self.assertEqual((clipped["skipped_turns"], clipped["truncated"]), (0, True))
        self.assertTrue(clipped["turns"][0]["items"][0]["truncated"])

    def test_stateless_review_dedicates_the_budget_to_turns_not_yet_reviewed(self):
        for index in range(8):
            self.finish_target(f"Reviewed long ago {index}: " + "P" * 3500)
        watch = self.attach(context_mode="stateless", max_reviews=0)
        first = self.watches.evidence(watch["id"], self.review(watch), watch["sidecar_id"])
        self.assertEqual((len(first["turns"]), first["skipped_turns"]), (6, 2))
        self.report(watch, self.watches.get(watch["id"])["review_id"], verdict="watching")

        newest = self.append_turn([
            {"id": f"step-{index}", "type": "commandExecution", "command": f"make step-{index}",
             "aggregatedOutput": "Q" * 2500, "exitCode": 0, "status": "completed"}
            for index in range(6)
        ])
        current = self.watches.get(watch["id"])
        second = self.watches.evidence(watch["id"], self.review(watch), self.watches.get(watch["id"])["sidecar_id"])
        self.assertNotEqual(self.watches.get(watch["id"])["sidecar_id"], current["sidecar_id"])
        self.assertEqual([turn["turn_id"] for turn in second["turns"]], [newest])
        self.assertEqual(len(second["turns"][0]["items"]), 6, "the whole new turn fits once reviewed turns are excluded")
        prompt = self.store.inbox(self.watches.get(watch["id"])["sidecar_id"], mark_delivered=False)[0]["body"]
        self.assertIn("only the turns not yet reviewed", prompt)
        self.assertEqual((second["skipped_turns"], second["truncated"]), (0, False))
        self.report(watch, self.watches.get(watch["id"])["review_id"], verdict="watching")

        # A reviewed turn that left saved history returns the review to the initial window.
        with self.sessions.lock:
            self.sessions._history(self.target)["turns"] = [
                {"id": f"compacted-{index}", "status": "completed",
                 "items": [{"id": f"m-{index}", "type": "agentMessage", "text": f"Compacted {index}"}]}
                for index in range(8)
            ]
        after_compaction = self.finish_target("Post-compaction turn")
        third = self.watches.evidence(watch["id"], self.review(watch), self.watches.get(watch["id"])["sidecar_id"])
        self.assertEqual((len(third["turns"]), third["skipped_turns"]), (6, 3))
        self.assertEqual(third["turns"][-1]["turn_id"], after_compaction)

    def test_turn_captured_while_running_is_reviewed_again_when_it_ends(self):
        for context_mode in ("delta", "stateless"):
            with self.subTest(context_mode=context_mode):
                finished = self.finish_target("Finished before attachment")
                watch = self.attach(context_mode=context_mode, max_reviews=0)
                running = self.append_turn(
                    [{"id": "partial", "type": "agentMessage", "text": "Starting the payment tests."}], status="inProgress")
                first = self.watches.evidence(watch["id"], self.review(watch), watch["sidecar_id"])
                self.assertEqual([turn["turn_id"] for turn in first["turns"]][-2:], [finished, running])
                self.report(watch, self.watches.get(watch["id"])["review_id"], verdict="watching")
                with self.sessions.lock:
                    self.sessions._history(self.target)["turns"][-1]["items"].append(
                        {"id": "result", "type": "agentMessage", "text": "Payment tests pass."})
                self.end_turn(running)
                sidecar = lambda: self.watches.get(watch["id"])["sidecar_id"]
                second = self.watches.evidence(watch["id"], self.review(watch), sidecar())
                self.assertEqual([turn["turn_id"] for turn in second["turns"]], [running])
                self.assertEqual([item["item_id"] for item in second["turns"][0]["items"]], ["partial", "result"])
                self.report(watch, self.watches.get(watch["id"])["review_id"], verdict="watching")
                self.watches.change(watch["id"], "detach", caller="owner")

    def test_latest_user_request_follows_the_conversation_on_every_review(self):
        def ask(text):
            return {"id": "request-" + str(self.now), "type": "userMessage", "content": [{"type": "text", "text": text}]}
        self.append_turn([ask("Implement checkout."), {"id": "a1", "type": "agentMessage", "text": "Done."}])
        watch = self.attach(continuous=True, max_reviews=0)
        first = self.watches.evidence(watch["id"], self.review(watch), watch["sidecar_id"])
        self.assertEqual(first["assignment"]["latest_user_request"], "Implement checkout.")
        self.assertIn("payment tests", first["assignment"]["request"])
        self.report(watch, self.watches.get(watch["id"])["review_id"], verdict="watching")

        self.append_turn([ask("Now add refunds and keep the ledger balanced."),
                          {"id": "a2", "type": "agentMessage", "text": "Refunds added."}])
        second = self.watches.evidence(watch["id"], self.review(watch), watch["sidecar_id"])
        self.assertEqual(second["assignment"]["latest_user_request"], "Now add refunds and keep the ledger balanced.")
        self.report(watch, self.watches.get(watch["id"])["review_id"], verdict="watching")

        # An automatic delivery is not a request from a person and leaves the latest one in place.
        self.append_turn([ask("[Automatic Agent Coord message delivery — not a human message]\nHandle the inbox."),
                          {"id": "a3", "type": "agentMessage", "text": "Handled."}])
        third = self.watches.evidence(watch["id"], self.review(watch), watch["sidecar_id"])
        self.assertEqual(third["assignment"]["latest_user_request"], "Now add refunds and keep the ledger balanced.")

    def test_daily_rotation_in_continuous_delta_mode_and_yolo_quiet_preservation(self):
        watch = self.attach(continuous=True, context_mode="delta", mode="message", yolo=True)
        day1_sidecar = watch["sidecar_id"]
        self.assertTrue(self.control.settings(day1_sidecar)["yolo"])
        self.assertTrue(self.store.threads.get(day1_sidecar)["quiet"])

        t1 = self.finish_target("Day 1 work")
        r1 = self.review(watch)
        self.report(watch, r1, verdict="watching", finding="Day 1 checkpoint verified.")

        # Same calendar day: second review stays on day1_sidecar and receives only delta t2.
        t2 = self.finish_target("Day 1 afternoon work")
        r2 = self.review(watch)
        self.assertEqual(self.watches.get(watch["id"])["sidecar_id"], day1_sidecar)
        ev2 = self.watches.evidence(watch["id"], r2, day1_sidecar)
        self.assertEqual([t["turn_id"] for t in ev2["turns"]], [t2])
        self.report(watch, r2, verdict="watching", finding="Day 1 afternoon verified.")

        # Advance local clock by 24 hours: next due review rotates to a fresh dedicated session and closes day1_sidecar.
        self.now += 86400
        t3 = self.finish_target("Day 2 morning work")
        r3 = self.review(watch)
        updated = self.watches.get(watch["id"])
        day2_sidecar = updated["sidecar_id"]
        self.assertNotEqual(day2_sidecar, day1_sidecar)
        self.assertEqual(self.store.threads.get(day1_sidecar)["attention"], "archived")
        self.assertTrue(self.control.settings(day2_sidecar)["yolo"])
        self.assertTrue(self.store.threads.get(day2_sidecar)["quiet"])
        ev3 = self.watches.evidence(watch["id"], r3, day2_sidecar)
        self.assertEqual([t["turn_id"] for t in ev3["turns"]], [t1, t2, t3])
        self.assertEqual(ev3["previous_finding"], "Day 1 afternoon verified.")
        self.assertEqual(ev3["reviews"], 2)

    def test_stateless_mode_rotates_clean_critic_per_review_and_preserves_existing_peer(self):
        # Dedicated stateless critic rotates and closes prior ephemeral session on every subsequent review.
        watch = self.attach(context_mode="stateless", mode="message", max_reviews=0, max_interventions=0)
        s1 = watch["sidecar_id"]
        self.finish_target("Draft 1")
        r1 = self.review(watch)
        ev1 = self.watches.evidence(watch["id"], r1, s1)
        self.assertEqual(ev1["context_mode"], "stateless")
        self.assertEqual(ev1["previous_finding"], "")
        self.assertEqual(ev1["reviews"], 0)
        self.assertEqual(ev1["interventions"], 0)
        self.report(watch, r1, verdict="watching", finding="Missing validation test.", message="Add negative-input test.")
        self.store.inbox(self.target)

        draft_2 = self.finish_target("Draft 2")
        r2 = self.review(watch)
        after = self.watches.get(watch["id"])
        s2 = after["sidecar_id"]
        self.assertNotEqual(s2, s1)
        self.assertEqual(self.store.threads.get(s1)["attention"], "archived")
        self.assertEqual(len(self.store.inbox(s2, include_delivered=True, mark_delivered=False)), 1)
        ev2 = self.watches.evidence(watch["id"], r2, s2)
        self.assertEqual(ev2["previous_finding"], "Missing validation test.")
        self.assertEqual(ev2["reviews"], 1)
        self.assertEqual(ev2["interventions"], 1)
        self.assertEqual([turn["turn_id"] for turn in ev2["turns"]], [draft_2])
        self.watches.change(watch["id"], "detach", caller="owner")

        # Attaching an --existing session with yolo=True in stateless mode preserves settings on rotation without closing the user's peer thread.
        peer = self.sessions.create({"name": "User Peer", "cwd": str(self.root), "yolo": True})["session"]["thread_id"]
        existing_watch = self.attach(context_mode="stateless", existing_id=peer)
        self.finish_target("Draft 3")
        r_peer = self.review(existing_watch)
        rotated = self.watches.get(existing_watch["id"])["sidecar_id"]
        self.assertNotEqual(rotated, peer)
        self.assertNotEqual(self.store.threads.get(peer)["attention"], "archived")
        self.assertTrue(self.control.settings(rotated)["yolo"])
        self.assertTrue(self.store.threads.get(rotated)["quiet"])
        self.assertIsNotNone(r_peer)

    def test_silent_background_completions_advance_cursor_without_waking_sidecar(self):
        watch = self.attach()
        r1 = self.review(watch)
        self.report(watch, r1, verdict="watching", finding="Baseline checked.")
        initial_cursor = self.watches.get(watch["id"])["cursor"]

        # Simulate an automatic scheduled/message turn requesting silent completion.
        self.store.threads.start_turn(self.target, turn_id="silent-auto-1", notification_context={"origin": "schedule"})
        self.store.touch(self.target, turn_active=True)
        turn_key = self.store.threads.get(self.target)["turn_key"]
        self.store.threads.request_silent_completion(self.target, turn_key=turn_key)
        self.store.threads.finish_turn(self.target, turn_id="silent-auto-1", status="completed")
        self.store.touch(self.target, turn_active=False)
        self.now += 11

        with patch.object(self.runtime, "snapshot", side_effect=AssertionError("Silent turns must not copy history")):
            self.runtime.process_once()

        after_silent = self.watches.get(watch["id"])
        self.assertGreater(after_silent["cursor"], initial_cursor)
        self.assertEqual(after_silent["reviews"], 1)
        self.assertIsNone(after_silent["review_id"])

        # A failed automatic turn with silent_requested=1 MUST still wake the sidecar.
        self.store.threads.start_turn(self.target, turn_id="silent-failed-2", notification_context={"origin": "schedule"})
        self.store.touch(self.target, turn_active=True)
        failed_key = self.store.threads.get(self.target)["turn_key"]
        self.store.threads.request_silent_completion(self.target, turn_key=failed_key)
        self.store.threads.finish_turn(self.target, turn_id="silent-failed-2", status="failed")
        self.store.touch(self.target, turn_active=False)
        self.now += 11

        r2 = self.review(watch)
        self.assertIsNotNone(r2)
        self.assertEqual(self.watches.get(watch["id"])["reviews"], 2)

    def finish_silent_target(self, text, status="completed"):
        turn_id = "silent-" + str(self.now)
        self.store.threads.start_turn(self.target, turn_id=turn_id, notification_context={"origin": "schedule"})
        self.store.touch(self.target, turn_active=True)
        turn_key = self.store.threads.get(self.target)["turn_key"]
        self.store.threads.request_silent_completion(self.target, turn_key=turn_key)
        turn = {"id": turn_key, "status": status, "items": [{"id": "answer", "type": "agentMessage", "text": text}]}
        with self.sessions.lock:
            self.sessions._history(self.target)["turns"].append(copy.deepcopy(turn))
        self.store.threads.finish_turn(self.target, turn_id=turn_id, status=status)
        self.store.touch(self.target, turn_active=False)
        self.now += 11
        return turn_key

    def quiet_bounds(self, start_offset, end_offset):
        local = datetime.fromtimestamp(self.now)
        return tuple((local + timedelta(minutes=offset)).strftime("%H:%M") for offset in (start_offset, end_offset))

    def test_include_silent_watch_reviews_clean_silent_completions_with_their_evidence(self):
        watch = self.attach(include_silent=True)
        self.assertTrue(watch["include_silent"])
        r1 = self.review(watch)
        self.report(watch, r1, verdict="watching", finding="Baseline checked.")
        cursor = self.watches.get(watch["id"])["cursor"]

        visible = self.finish_target("Visible draft")
        silent = self.finish_silent_target("Overnight silent result")
        r2 = self.review(watch)
        self.assertIsNotNone(r2)
        current = self.watches.get(watch["id"])
        self.assertEqual(current["reviews"], 2)
        self.assertGreater(current["cursor"], cursor)
        evidence = self.watches.evidence(watch["id"], r2, current["sidecar_id"])
        # Both unreviewed turns since the last review are batched, the silent one included.
        self.assertEqual([turn["turn_id"] for turn in evidence["turns"]], [visible, silent])
        self.assertIn("Overnight silent result", json.dumps(evidence))

    def test_default_watch_keeps_silent_completions_unreviewed(self):
        watch = self.attach()
        self.assertFalse(watch["include_silent"])
        self.assertIsNone(watch["quiet_start"])
        r1 = self.review(watch)
        self.report(watch, r1, verdict="watching", finding="Baseline checked.")
        self.finish_silent_target("Silent result")
        with patch.object(self.runtime, "snapshot", side_effect=AssertionError("Silent turns must not copy history")):
            self.runtime.process_once()
        current = self.watches.get(watch["id"])
        self.assertEqual(current["reviews"], 1)
        self.assertIsNone(current["review_id"])

    def test_quiet_hours_settings_are_validated(self):
        for bad in (
            {"quiet_start": "23:30"},
            {"quiet_end": "08:00"},
            {"quiet_start": "08:00", "quiet_end": "8:00"},
            {"quiet_start": "24:00", "quiet_end": "08:00"},
            {"quiet_start": "23:30", "quiet_end": "noon"},
            {"include_silent": "yes"},
        ):
            with self.assertRaises(CoordinationError, msg=bad):
                self.watches.validate("owner", dict(target_id=self.target, purpose="Check", **bad))
        validated = self.watches.validate("owner", dict(target_id=self.target, purpose="Check", quiet_start="7:05", quiet_end=" 23:30"))
        self.assertEqual((validated["quiet_start"], validated["quiet_end"]), ("07:05", "23:30"))

    def test_quiet_hours_defer_reviews_without_advancing_cursor_and_hold_corrections(self):
        quiet_start, quiet_end = self.quiet_bounds(60, 180)
        watch = self.attach(mode="message", include_silent=True, quiet_start=quiet_start, quiet_end=quiet_end)
        self.assertEqual((watch["quiet_start"], watch["quiet_end"]), (quiet_start, quiet_end))
        r1 = self.review(watch)
        self.assertIsNotNone(r1)
        prompt = self.store.inbox(self.watches.get(watch["id"])["sidecar_id"], mark_delivered=False)[-1]["body"]
        self.assertIn(f"quiet hours from {quiet_start} to {quiet_end} local time", prompt)

        self.assertIn("held for a fresh review after they end", prompt)

        # Enter the quiet window with the review still open: a corrective message is held, not sent.
        self.now += 90 * 60
        held = self.report(watch, r1, verdict="watching", finding="Tests are missing.", message="Add the tests.")
        self.assertEqual(held["correction"], {"state": "held", "reason": HELD_FOR_QUIET_HOURS})
        self.assertEqual(self.watches.get(watch["id"])["interventions"], 0)
        self.assertEqual(self.store.inbox(self.target, mark_delivered=False), [])
        cursor = self.watches.get(watch["id"])["cursor"]

        first = self.finish_target("Quiet draft")
        second = self.finish_silent_target("Quiet silent result")
        with patch.object(self.runtime, "snapshot", side_effect=AssertionError("Quiet hours must not copy history")):
            self.runtime.process_once()
        deferred = self.watches.get(watch["id"])
        self.assertEqual(deferred["cursor"], cursor)
        self.assertEqual(deferred["reviews"], 1)
        self.assertIsNone(deferred["review_id"])

        # After the window ends, one review batches every deferred turn.
        self.now += 2 * 60 * 60
        r2 = self.review(watch)
        self.assertIsNotNone(r2)
        current = self.watches.get(watch["id"])
        self.assertGreater(current["cursor"], cursor)
        evidence = self.watches.evidence(watch["id"], r2, current["sidecar_id"])
        self.assertEqual([turn["turn_id"] for turn in evidence["turns"]], [first, second])
        self.assertEqual([entry["review_id"] for entry in evidence["held_corrections"]], [r1])
        sent = self.report(watch, r2, verdict="watching", finding="Tests are missing.", message="Add the tests.")
        self.assertEqual(sent["correction"]["state"], "sent")
        self.assertEqual(self.watches.get(watch["id"])["interventions"], 1)
        self.assertEqual(len(self.store.inbox(self.target, mark_delivered=False)), 1)

    def test_quiet_window_spans_midnight(self):
        from agent_coord.sidecars import in_quiet_window
        watch = {"quiet_start": "23:30", "quiet_end": "08:00"}
        def at(hour, minute):
            return datetime(2026, 12, 10, hour, minute).timestamp()
        self.assertTrue(in_quiet_window(watch, at(23, 30)))
        self.assertTrue(in_quiet_window(watch, at(2, 0)))
        self.assertTrue(in_quiet_window(watch, at(7, 59)))
        self.assertFalse(in_quiet_window(watch, at(8, 0)))
        self.assertFalse(in_quiet_window(watch, at(23, 29)))
        self.assertFalse(in_quiet_window({}, at(2, 0)))
        daytime = {"quiet_start": "09:00", "quiet_end": "17:00"}
        self.assertTrue(in_quiet_window(daytime, at(12, 0)))
        self.assertFalse(in_quiet_window(daytime, at(17, 0)))

    def test_legacy_schema_migrates_idempotently_and_cli_supports_context_mode_yolo_and_unbounded_limits(self):
        legacy_db = self.root / "legacy.sqlite3"
        legacy_store = CoordinationStore(legacy_db, clock=lambda: self.now)
        with legacy_store._connection() as db:
            db.executescript("""
                CREATE TABLE sidecar_watches (
                    id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, target_id TEXT NOT NULL,
                    sidecar_id TEXT NOT NULL, cwd TEXT NOT NULL, purpose TEXT NOT NULL,
                    mode TEXT NOT NULL, continuous INTEGER NOT NULL,
                    max_reviews INTEGER NOT NULL, max_interventions INTEGER NOT NULL,
                    reviews INTEGER NOT NULL DEFAULT 0, interventions INTEGER NOT NULL DEFAULT 0,
                    state TEXT NOT NULL DEFAULT 'active', cursor INTEGER NOT NULL DEFAULT 0,
                    assignment_json TEXT NOT NULL, finding TEXT NOT NULL DEFAULT '',
                    last_review_at REAL, created_at REAL NOT NULL);
                CREATE TABLE sidecar_reviews (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, watch_id TEXT NOT NULL REFERENCES sidecar_watches(id),
                    evidence_json TEXT NOT NULL, message_id INTEGER, report_json TEXT,
                    created_at REAL NOT NULL, completed_at REAL);
            """)
        migrated_once = Sidecars(legacy_store)
        migrated_twice = Sidecars(legacy_store)
        self.assertIsNotNone(migrated_once)
        self.assertIsNotNone(migrated_twice)
        with legacy_store._connection() as db:
            cols = {row[1] for row in db.execute("PRAGMA table_info(sidecar_watches)").fetchall()}
        self.assertTrue({"context_mode", "last_turn_id", "rotation_date", "dedicated",
                         "include_silent", "quiet_start", "quiet_end"}.issubset(cols))

        completed = subprocess.run(
            [
                str(PLUGIN_SCRIPTS / "agent-coord"),
                "--db", str(self.store.database_path),
                "sidecar", "attach",
                "--target", self.target,
                "--purpose", "Stateless high-limit audit",
                "--context-mode", "stateless",
                "--yolo",
                "--continuous",
                "--max-reviews", "0",
                "--max-interventions", "250",
                "--include-silent",
                "--quiet-start", "23:30",
                "--quiet-end", "08:00",
                "--request-id", "cli-stateless-yolo",
            ],
            cwd=self.root,
            env=dict(os.environ, AGENT_COORD_SESSION_ID="owner"),
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.worker.process_once()
        created = self.control.status("cli-stateless-yolo")["result"]
        self.assertEqual(created["context_mode"], "stateless")
        self.assertEqual(created["max_reviews"], 0)
        self.assertEqual(created["max_interventions"], 250)
        self.assertTrue(created["include_silent"])
        self.assertEqual((created["quiet_start"], created["quiet_end"]), ("23:30", "08:00"))
        persisted = self.watches.get(created["id"])
        self.assertTrue(persisted["include_silent"])
        self.assertEqual((persisted["quiet_start"], persisted["quiet_end"]), ("23:30", "08:00"))
        self.assertTrue(self.control.settings(created["sidecar_id"])["yolo"])


if __name__ == "__main__":
    unittest.main()
