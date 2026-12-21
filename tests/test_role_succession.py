"""Disposable, provider-free exercise of the operator control boundary."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from test_codex_app_server import BrowserSessions, CoordinationStore, FakeCodex
from agent_coord import role_succession, workspace_roles
from agent_coord.app_control import AppControlWorker
from agent_coord.desktop_runtime import Runtime
from agent_coord.jobs import ManagedJobs, supervise
from agent_coord.message_delivery import MessageDelivery
from agent_coord.store import CoordinationError


ORIGINAL_AUTHORIZATION = role_succession._authorize


class SuccessionFixture(unittest.TestCase):
    role_name = "Review lead"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.now = 1800000000.
        self.store = CoordinationStore(self.root / "state.sqlite3", clock=lambda: self.now)
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex)
        self.addCleanup(self.sessions.close)
        self.runtime = SimpleNamespace(trial=False, server=SimpleNamespace(browser_sessions=self.sessions),
                                       identity=lambda: {"instance": "test", "database": str(self.store.database_path)})
        authorization = patch.object(role_succession, "_authorize")
        self.authorization = authorization.start()
        self.addCleanup(authorization.stop)
        project = self.store.threads.workspace_projects.create("Inspection", str(self.root))
        record = self.sessions.create({"name": "Lead", "model": "available-model", "effort": "high",
            "yolo": True, "service_tier": "fast", "workspace_project_id": project["id"],
            "system_instructions": "Follow the inspection procedure."})["session"]
        self.source = record["thread_id"]
        self.role = workspace_roles.create_role(self.store, workspace=str(self.root), name=self.role_name,
            requester_kind="session", requester_session=self.source)["role_id"]
        self.store.register(session_id="peer", client="codex", cwd=str(self.root))
        self.request = dict(request_id="inspection-1", predecessor=self.source, role_id=self.role,
            appointment=self.scalar("SELECT MAX(id) FROM workspace_role_appointments"), completion=None,
            instruction_revision=record["instruction_revision"], archive_digest="a"*64, turn_key=None,
            start="Read the current assignment before handling incoming work.")

    def scalar(self, query, *parameters):
        with self.store.reading(), self.store._connection() as db:
            return db.execute(query, parameters).fetchone()[0]

    def move(self, **changes):
        return Runtime.dispatch(self.runtime, {"instance": "test", "action": "role-succession",
            "request": {**self.request, **changes}})["receipt"]

    def finish(self, thread):
        turn = self.sessions.rpc.threads[thread]["turns"][-1]
        turn["status"] = "completed"
        self.sessions._event({"method": "turn/completed", "params": {"threadId": thread, "turn": turn}})
        self.assertTrue(self.sessions.persistence.flush(key=thread))

    def send(self, **options):
        return self.store.send_message(sender_session_id="peer", recipient_session_id=self.source,
            body="Review the inspection.", reply_required=True, **options)["id"]

    def schedule(self, message, **settings):
        return self.sessions.schedules.create(dict(id=str(uuid.uuid4()), message=message, run_at=self.now+60,
            timezone="America/Chicago", target_thread_id=self.source, **settings), creator_session_id=self.source)["id"]

    def exercise_transfer(self, move):
        repeating = self.schedule("Repeat inspection", recurrence={"frequency": "interval", "minutes": 5})
        single = self.schedule("Single inspection")
        child = self.sessions.create({"name": "Worker"})["session"]["thread_id"]
        workspace_roles.assign_supervisor(self.store, thread_id=child, holder=self.source)
        worker = AppControlWorker(self.sessions)
        self.addCleanup(worker.close)
        control = worker.control
        creation = control.request("sidecar", self.source, dict(target_id=self.source, purpose="Review inspection",
                                                                continuous=True, mode="message"))
        worker.process_once()
        watch = control.status(creation["request_id"])["result"]["id"]
        ask = self.store.asks.create(self.source, "Proceed?", blocking=True)
        message = self.send()
        events = self.sessions.event_subscriptions
        self.store.threads.start_turn("peer", turn_id="peer-turn")
        turn_wait = events.create(self.source, sessions=["peer"], continuation="Record inspection")
        jobs = ManagedJobs(self.store)
        job = jobs.create(self.source, [sys.executable, "-c", "print('finished')"], timeout=10)
        job_wait = events.create(self.source, jobs=[job["id"]], continuation="Record command")
        # Exercise the real supervisor with a single dummy child held at process creation.
        with self.store._connection() as db:
            db.execute("UPDATE jobs SET state='starting',supervisor_token='test' WHERE id=?", (job["id"],))
        ready, proceed = threading.Event(), threading.Event()

        def child_process(*args, **kwargs):
            ready.set()
            if not proceed.wait(20):
                raise TimeoutError("Test release missing")
            return subprocess.Popen(*args, **kwargs)

        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(supervise, self.store, job["id"], "test", popen=child_process)
            try:
                self.assertTrue(ready.wait(5))
                receipt = move()
                self.assertEqual(move(), receipt)
            finally:
                proceed.set()
            self.assertEqual(result.result(timeout=10)["exit_code"], 0)
        target = receipt["successor"]
        self.assertEqual(self.scalar("SELECT holder_session_id FROM workspace_roles"), target)
        self.assertEqual(self.scalar("SELECT supervisor_session_id FROM agent_supervisors WHERE thread_id=?", child), target)
        self.assertEqual(jobs.get(target, job["id"])["exit_code"], 0)
        self.assertEqual(self.scalar("SELECT session_id FROM asks WHERE id=?", ask["id"]), self.source)
        self.assertEqual(self.store.asks.get(ask["id"])["owner_session_id"], target)
        self.store.asks.answer(ask["id"], answer="Proceed")
        answer = self.scalar("SELECT answer_message_id FROM asks WHERE id=?", ask["id"])
        self.store.threads.finish_turn("peer", turn_id="peer-turn", status="completed")
        events.process_once()
        events.process_once()
        expected = [message, answer, receipt["start_message_id"]]
        for waiting in (turn_wait, job_wait):
            matched = events.get(target, waiting["id"])
            self.assertEqual(len(matched["message_ids"]), 1)
            expected += matched["message_ids"]
        self.now += 60
        self.sessions.schedules.process_once()
        self.assertFalse(self.sessions.rpc.threads[target]["turns"])
        for _ in range(2):
            self.sessions.inbox_wake._dispatch(target)
            self.finish(target)
        self.sessions.inbox_wake._dispatch(target)
        self.assertEqual(len(self.sessions.rpc.threads[target]["turns"]), 2)
        for identifier in expected:
            self.assertEqual(self.scalar("""SELECT COUNT(*) FROM messages WHERE id=? AND recipient_session_id=?
                AND delivered_at IS NOT NULL""", identifier, target), 1)
            self.assertEqual(self.scalar("SELECT COUNT(*) FROM message_delivery_attempts WHERE message_id=?", identifier), 1)
        self.store.reply_message(sender_session_id=target, message_id=message, body="Inspection accepted")
        for _ in range(2):
            self.sessions.schedules.process_once()
            self.finish(target)
        self.sessions.schedules.process_once()
        self.assertEqual(self.scalar("SELECT state FROM scheduled_prompts WHERE id=?", single), "completed")
        self.assertEqual(self.scalar("SELECT run_at FROM scheduled_prompts WHERE id=?", repeating), self.now+300)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM scheduled_prompts WHERE creator_session_id=?", target), 2)
        self.sessions.sidecars.process_once()
        self.sessions.sidecars.process_once()
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM sidecar_reviews WHERE watch_id=?", watch), 1)
        self.assertEqual(self.scalar("SELECT target_id FROM sidecar_watches WHERE id=?", watch), target)
        self.assertEqual(self.scalar("SELECT owner_id FROM sidecar_watches WHERE id=?", watch), target)
        self.assertEqual(self.scalar("""SELECT COUNT(*) FROM sidecar_reviews r JOIN messages m ON r.message_id=m.id
            JOIN sidecar_watches w ON r.watch_id=w.id WHERE m.recipient_session_id=w.sidecar_id AND
            json_extract(r.evidence_json,'$.target_id')=?""", target), 1)
        turns = self.sessions.rpc.threads[target]["turns"]
        self.assertEqual(len(turns), 4)
        self.assertCountEqual([t["items"][0]["content"][0]["text"].splitlines()[0] for t in turns[2:]],
                              ["Repeat inspection", "Single inspection"])
        watches = self.sessions.sidecars.watches
        current = watches.get(watch)
        for _ in range(2):
            watches.report(watch, current["review_id"], current["sidecar_id"], verdict="watching",
                           finding="Inspection complete", message="Check the final result")
        self.sessions.inbox_wake._dispatch(target)
        self.finish(target)
        self.sessions.inbox_wake._dispatch(target)
        self.assertEqual(len(turns), 5)
        self.assertIn("Check the final result", str(turns[-1]))
        self.assertFalse(self.sessions.rpc.threads[self.source]["turns"])
        self.assertEqual(self.authorization.call_count, 1)
        return receipt


class RoleSuccessionTests(SuccessionFixture):
    def test_all_duties_and_exact_retry(self):
        receipt = self.exercise_transfer(self.move)
        self.assertIn(self.request["start"], str(self.sessions.rpc.threads[receipt["successor"]]["turns"][0]))
        self.assertEqual(self.move(), receipt)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM workspace_role_appointments"), 2)
        with self.assertRaisesRegex(CoordinationError, "another succession"):
            self.move(start="Changed")

    def test_denied_operator_and_stale_holder(self):
        self.authorization.side_effect = CoordinationError("Denied")
        with self.assertRaisesRegex(CoordinationError, "Denied"):
            self.move()
        for changes in ({"requester_kind": "user"}, {"appointment": 0}, {"predecessor": "peer"},
                        {"turn_key": "stale"}, {"instruction_revision": None}):
            with self.assertRaises(CoordinationError):
                self.move(**changes)
        self.assertEqual(len(self.sessions.rpc.threads), 1)
        self.assertEqual(self.scalar("SELECT holder_session_id FROM workspace_roles"), self.source)

    def test_rollback_and_reuse_after_crash(self):
        self.send()
        self.schedule("Only once")
        with patch.object(self.store, "_insert_message", side_effect=RuntimeError("crash")):
            with self.assertRaisesRegex(RuntimeError, "crash"):
                self.move()
        for query in ("SELECT holder_session_id FROM workspace_roles", "SELECT recipient_session_id FROM messages",
                      "SELECT creator_session_id FROM scheduled_prompts"):
            self.assertEqual(self.scalar(query), self.source)
        self.assertEqual(self.move()["successor"], "thread-2")
        self.assertEqual(len(self.sessions.rpc.threads), 2)

    def test_delivery_claim_prevents_move_and_stale_batch_cannot_submit(self):
        self.send()
        delivery = MessageDelivery(self.store)
        stale = delivery.prepare(self.source, "before")
        self.assertTrue(self.sessions.inbox_wake._claim(self.source))
        with self.assertRaisesRegex(CoordinationError, "dispatching"):
            self.move()
        with self.store._connection() as db:
            db.execute("DELETE FROM message_wake_attempts")
            db.execute("UPDATE browser_inbox_wake SET dispatching=0")
        self.move()
        with self.assertRaisesRegex(CoordinationError, "delivery changed"):
            delivery.attempted("late", stale)

    def test_concurrent_retry(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(lambda _: self.move(), range(2))
        self.assertEqual(first, second)
        self.assertEqual(len(self.sessions.rpc.threads), 2)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM messages"), 1)

    def test_response_lost_after_commit_and_ambiguous_creation(self):
        with patch.object(self.sessions, "_publish", side_effect=ConnectionError("response lost")):
            with self.assertRaises(ConnectionError):
                self.move()
        # Creation published its browser notification before appointment.
        self.assertEqual(self.scalar("SELECT holder_session_id FROM workspace_roles"), self.source)
        with patch.object(self.sessions, "_publish", side_effect=ConnectionError("response lost")):
            with self.assertRaises(ConnectionError):
                self.move()
        self.assertEqual(self.scalar("SELECT holder_session_id FROM workspace_roles"), self.move()["successor"])
        self.assertEqual(len(self.sessions.rpc.threads), 2)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM messages"), 1)

    def test_provider_creation_outcome_unknown_does_not_launch_twice(self):
        original = self.sessions.rpc.request

        def lose_response(method, *args, **kwargs):
            result = original(method, *args, **kwargs)
            if method == "thread/start":
                raise ConnectionError("provider lost")
            return result

        with patch.object(self.sessions.rpc, "request", side_effect=lose_response):
            with self.assertRaises(ConnectionError):
                self.move()
        with self.assertRaisesRegex(CoordinationError, "uncertain"):
            self.move()
        self.assertEqual(self.scalar("SELECT holder_session_id FROM workspace_roles"), self.source)
        self.assertEqual(len(self.sessions.rpc.threads), 2)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM messages"), 0)

    def test_earlier_schedule_claim_loses_version_and_answer_during_creation_follows(self):
        schedule = self.schedule("Review", recurrence={"frequency": "interval", "minutes": 10})
        ask = self.store.asks.create(self.source, "Choose?", blocking=True)
        self.now += 60
        scheduler = self.sessions.schedules
        with patch.object(scheduler, "_dispatch") as dispatch:
            scheduler.process_once()
        stale = dispatch.call_args.args[0]
        create = self.sessions.create

        def overlap(*args, **kwargs):
            result = create(*args, **kwargs)
            self.store.asks.answer(ask["id"], answer="Blue")
            return result

        with patch.object(self.sessions, "create", side_effect=overlap):
            receipt = self.move()
        scheduler._dispatch(stale)
        target = receipt["successor"]
        self.assertFalse(self.sessions.rpc.threads[self.source]["turns"])
        answer = self.scalar("SELECT answer_message_id FROM asks WHERE id=?", ask["id"])
        self.assertIn(answer, receipt["moved"]["messages"])
        self.sessions.inbox_wake._dispatch(target)
        self.finish(target)
        scheduler.process_once()
        self.finish(target)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM scheduled_prompt_runs WHERE schedule_id=?", schedule), 1)
        self.assertEqual(self.scalar("SELECT recipient_session_id FROM messages WHERE id=?", answer), target)
        self.sessions.inbox_wake._dispatch(target)
        self.finish(target)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM message_delivery_attempts WHERE message_id=?", answer), 1)

    def test_busy_worker_or_inequivalent_successor_blocks_entire_transfer(self):
        child = self.sessions.create({"name": "Worker"})["session"]["thread_id"]
        workspace_roles.assign_supervisor(self.store, thread_id=child, holder=self.source)
        self.store.touch(child, turn_active=True)
        with self.assertRaisesRegex(CoordinationError, "Supervised thread"):
            self.move()
        self.assertFalse(self.authorization.called)
        self.store.touch(child, turn_active=False)
        create = self.sessions.create

        def substitute(settings, **kwargs):
            return create(dict(settings, effort="medium"), **kwargs)

        with patch.object(self.sessions, "create", side_effect=substitute):
            with self.assertRaisesRegex(CoordinationError, "do not match"):
                self.move()
        self.assertEqual(self.scalar("SELECT holder_session_id FROM workspace_roles"), self.source)
        self.assertEqual(self.scalar("SELECT supervisor_session_id FROM agent_supervisors"), self.source)

    def test_antigravity_binding_is_native_and_permissions_are_explicit(self):
        from test_instruction_bindings import AppendACP
        with patch.object(self.sessions.antigravity, "connection_factory", AppendACP):
            record = self.sessions.create({"client": "antigravity", "name": "Operator", "model": "gemini-test",
                "yolo": True, "system_instructions": "Follow the inspection procedure."})["session"]
            workspace_roles.appoint(self.store, role_id=self.role, holder=record["thread_id"], requester_kind="user")
            target = self.move(predecessor=record["thread_id"], instruction_revision=record["instruction_revision"],
                               appointment=self.scalar("SELECT MAX(id) FROM workspace_role_appointments"))["successor"]
            actual = self.sessions._record(target)
            for field in ("model", "client", "permission_mode", "yolo", "instruction_revision", "cwd"):
                self.assertEqual(actual[field], record[field])
            self.assertTrue(self.sessions.antigravity.bound_append(target).endswith("Follow the inspection procedure."))

    def test_operator_authentication_denies_timeout_or_unexpected_output(self):
        # The OS authentication process itself must never run in this suite.
        with patch.object(role_succession, "_authorize", new=ORIGINAL_AUTHORIZATION), \
                patch.object(role_succession.sys, "platform", "darwin"), \
                patch.object(role_succession.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, stdout=b"denied")
            with self.assertRaisesRegex(CoordinationError, "authorize"):
                self.move()
            run.side_effect = subprocess.TimeoutExpired("authentication", 90)
            with self.assertRaisesRegex(CoordinationError, "authenticate"):
                self.move()
        self.assertEqual(len(self.sessions.rpc.threads), 1)

    def test_ordinary_ask_and_previously_fired_job_follow_pending_delivery(self):
        ask = self.store.asks.create(self.source, "Confirm?", blocking=True)
        with self.store._connection() as db:
            db.execute("UPDATE asks SET role_id=NULL WHERE id=?", (ask["id"],))
        jobs = ManagedJobs(self.store)
        job = jobs.create(self.source, [sys.executable, "-c", "pass"])
        events = self.sessions.event_subscriptions
        events.create(self.source, jobs=[job["id"]])
        jobs.cancel(self.source, job["id"])
        events.process_once()
        receipt = self.move()
        self.assertEqual(receipt["moved"]["jobs"], [job["id"]])
        self.assertEqual(len(receipt["moved"]["messages"]), 1)
        self.assertEqual(self.store.asks.get(ask["id"])["owner_session_id"], receipt["successor"])
        self.assertEqual(self.store.asks.get(ask["id"])["session_id"], self.source)

    def test_later_page_of_messages_cannot_displace_start(self):
        for _ in range(10):
            self.send()
        target = self.move()["successor"]
        for _ in range(3):
            self.sessions.inbox_wake._dispatch(target)
            self.finish(target)
        turns = self.sessions.rpc.threads[target]["turns"]
        self.assertIn(self.request["start"], str(turns[0]))
        self.assertNotIn("Review the inspection.", str(turns[0]))
        self.assertEqual(str(turns).count("Review the inspection."), 10)
