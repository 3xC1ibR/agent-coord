"""Exercise the runtime replacement boundary with a disposable role."""
from concurrent.futures import ThreadPoolExecutor
import json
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
from agent_coord import instruction_bindings, role_succession, workspace_roles
from agent_coord.app_control import AppControlWorker
from agent_coord.desktop_runtime import Runtime
from agent_coord.jobs import ManagedJobs, supervise
from agent_coord.message_delivery import MessageDelivery
from agent_coord.store import CoordinationError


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
        project = self.store.threads.workspace_projects.create("Inspection", str(self.root))
        record = self.sessions.create({"name": "Lead", "model": "available-model", "effort": "high",
            "yolo": True, "service_tier": "fast", "workspace_project_id": project["id"],
            "system_instructions": "Follow the inspection procedure."})["session"]
        self.source = record["thread_id"]
        self.role = workspace_roles.create_role(self.store, workspace=str(self.root), name=self.role_name,
            requester_kind="session", requester_session=self.source)["role_id"]
        self.store.register(session_id="peer", client="codex", cwd=str(self.root))
        self.request = dict(request_id="inspection-1", role=self.role_name, cwd=str(self.root),
                            instructions="  Follow the updated inspection procedure.\r\n\n",
                            reason="Renew the inspection conversation.", requester="peer")
        self.start = f"You now hold the {self.role_name} role. Run your startup procedure before handling incoming work."

    def scalar(self, query, *parameters):
        with self.store.reading(), self.store._connection() as db:
            return db.execute(query, parameters).fetchone()[0]

    def move(self, **changes):
        return Runtime.dispatch(self.runtime, {"instance": "test", "action": "role-replace",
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

    def incoming(self, **settings):
        """An existing conversation with the role holder's permissions unless overridden."""
        return self.sessions.create({"name": "Incoming lead", "yolo": True, **settings})["session"]["thread_id"]

    def appoint(self, holder, **options):
        options.setdefault("requester", "peer")
        options.setdefault("reason", "Cover the inspection")
        return workspace_roles.appoint_named(self.store, name=self.role_name, holder=holder,
                                             directory=str(self.root), **options)

    def watch(self):
        worker = AppControlWorker(self.sessions)
        self.addCleanup(worker.close)
        creation = worker.control.request("sidecar", self.source,
            dict(target_id=self.source, purpose="Review inspection", continuous=True))
        worker.process_once()
        return worker.control.status(creation["request_id"])["result"]["id"]

    def test_appointment_keeps_a_schedule_whose_execution_permissions_would_change(self):
        target = self.incoming(yolo=False)
        schedule = self.schedule("Continue the inspection")
        receipt = self.appoint(target)
        self.assertEqual(receipt["moved_duties"]["schedules"], [])
        self.assertEqual(receipt["kept_duties"]["schedules"], [schedule])
        self.assertEqual(self.scalar("SELECT target_thread_id FROM scheduled_prompts WHERE id=?", schedule), self.source)
        self.assertEqual(self.scalar("SELECT creator_session_id FROM scheduled_prompts WHERE id=?", schedule), self.source)

    def test_filling_a_vacancy_moves_only_duties_held_when_the_role_was_vacated(self):
        role_duty = self.schedule("Continue the inspection")
        workspace_roles.appoint(self.store, role_id=self.role, holder=None, requester_kind="session",
                                requester_session=self.source, reason="Stepping away", workspace=str(self.root))
        self.now += 60
        # A former holder is not a schedule destination, so its later reminder starts a new thread.
        record = self.sessions._record(self.source)
        unrelated = self.sessions.schedules.create(dict(id=str(uuid.uuid4()), message="Unrelated personal reminder",
            run_at=self.now + 60, timezone="America/Chicago",
            settings={**{key: record[key] for key in ("cwd", "client", "model", "effort")}, "yolo": bool(record["yolo"])}),
            creator_session_id=self.source)["id"]
        jobs = ManagedJobs(self.store)
        later_job = jobs.create(self.source, [sys.executable, "-c", "import time; time.sleep(30)"])["id"]
        self.addCleanup(lambda: jobs.cancel(self.source, later_job))
        target = self.incoming()

        receipt = self.appoint(target, reason="Restore coverage")

        self.assertEqual(receipt["moved_duties"]["schedules"], [role_duty])
        self.assertEqual(receipt["moved_duties"]["jobs"], [])
        self.assertEqual(self.scalar("SELECT creator_session_id FROM scheduled_prompts WHERE id=?", unrelated), self.source)
        self.assertEqual(self.scalar("SELECT owner_session_id FROM jobs WHERE id=?", later_job), self.source)
        notice = self.scalar("""SELECT body FROM messages WHERE recipient_session_id=?
            AND thread_id LIKE 'role-appointment:%'""", self.source)
        self.assertEqual(json.loads(notice)["moved_duties"]["schedules"], [role_duty])

    def test_a_vacancy_recorded_before_duty_snapshots_moves_no_duties(self):
        schedule = self.schedule("Continue the inspection")
        workspace_roles.appoint(self.store, role_id=self.role, holder=None, requester_kind="user")
        with self.store._connection() as db:
            db.execute("UPDATE workspace_role_appointments SET vacated_duties=NULL")
        receipt = self.appoint(self.incoming())
        self.assertEqual(receipt["moved_duties"]["schedules"], [])
        self.assertEqual(self.scalar("SELECT target_thread_id FROM scheduled_prompts WHERE id=?", schedule), self.source)

    def test_appointment_moves_a_finished_job_with_its_undelivered_completion(self):
        jobs = ManagedJobs(self.store)
        job = jobs.create(self.source, [sys.executable, "-c", "pass"])["id"]
        events = self.sessions.event_subscriptions
        wait = events.create(self.source, jobs=[job])["id"]
        jobs.cancel(self.source, job)
        events.process_once()
        completion = self.scalar("SELECT message_id FROM event_subscriptions WHERE id=?", wait)
        self.assertIsNotNone(completion)
        target = self.incoming()

        receipt = self.appoint(target)

        self.assertEqual(receipt["moved_duties"]["jobs"], [job])
        self.assertEqual(receipt["moved_duties"]["subscriptions"], [wait])
        self.assertEqual(receipt["moved_duties"]["messages"], [completion])
        self.assertEqual(self.scalar("SELECT owner_session_id FROM event_subscriptions WHERE id=?", wait), target)
        self.assertEqual(self.scalar("SELECT recipient_session_id FROM messages WHERE id=?", completion), target)

    def test_a_job_whose_completion_is_being_delivered_stays_with_its_subscription(self):
        jobs = ManagedJobs(self.store)
        job = jobs.create(self.source, [sys.executable, "-c", "pass"])["id"]
        events = self.sessions.event_subscriptions
        wait = events.create(self.source, jobs=[job])["id"]
        jobs.cancel(self.source, job)
        events.process_once()
        completion = self.scalar("SELECT message_id FROM event_subscriptions WHERE id=?", wait)
        with self.store._connection() as db:
            db.execute("""INSERT INTO message_wake_attempts (message_id, session_id, attempted_at, outcome)
                VALUES (?, ?, ?, 'claimed')""", (completion, self.source, self.now))

        receipt = self.appoint(self.incoming())

        self.assertEqual((receipt["moved_duties"]["jobs"], receipt["moved_duties"]["subscriptions"]), ([], []))
        self.assertEqual(receipt["kept_duties"]["subscriptions"], [wait])
        self.assertEqual(self.scalar("SELECT owner_session_id FROM jobs WHERE id=?", job), self.source)
        self.assertEqual(self.scalar("SELECT recipient_session_id FROM messages WHERE id=?", completion), self.source)

    def test_a_staged_replacement_successor_cannot_be_appointed(self):
        target = self.incoming()
        with self.store._connection() as db:
            role_succession.initialize(db)
            db.execute("""INSERT INTO role_successions (request_id, fingerprint, role_id, predecessor, successor,
                created_at) VALUES ('pending', 'f', ?, ?, ?, ?)""", (self.role, self.source, target, self.now))
        with self.assertRaisesRegex(CoordinationError, "being prepared"):
            self.appoint(target)
        with self.assertRaisesRegex(CoordinationError, "being prepared"):
            workspace_roles.appoint(self.store, role_id=self.role, holder=target, requester_kind="user")
        self.assertEqual(self.scalar("SELECT holder_session_id FROM workspace_roles WHERE role_id=?", self.role),
                         self.source)

    def test_review_watch_with_an_outstanding_review_stays_with_the_reviewed_holder(self):
        watch = self.watch()
        with self.store._connection() as db:
            db.execute("""INSERT INTO sidecar_reviews (watch_id, evidence_json, created_at)
                VALUES (?, '{}', ?)""", (watch, self.now))
        receipt = self.appoint(self.incoming())
        self.assertEqual(receipt["moved_duties"]["review_watches"], [])
        self.assertEqual(receipt["kept_duties"]["review_watches"], [watch])
        self.assertEqual(self.scalar("SELECT target_id FROM sidecar_watches WHERE id=?", watch), self.source)

    def test_review_watch_with_unprocessed_completions_stays_with_the_reviewed_holder(self):
        watch = self.watch()
        with self.store._connection() as db:
            db.execute("""INSERT INTO turn_completions (thread_id, turn_key, status, completed_at)
                VALUES (?, 'finished-turn', 'completed', ?)""", (self.source, self.now))
        receipt = self.appoint(self.incoming())
        self.assertEqual(receipt["kept_duties"]["review_watches"], [watch])
        self.assertEqual(self.scalar("SELECT target_id FROM sidecar_watches WHERE id=?", watch), self.source)

    def test_appointment_of_existing_conversation_moves_continuing_duties(self):
        target = self.incoming()
        child = self.sessions.create({"name": "Worker"})["session"]["thread_id"]
        workspace_roles.assign_supervisor(self.store, thread_id=child, holder=self.source)
        schedule = self.schedule("Continue the inspection")
        jobs = ManagedJobs(self.store)
        job = jobs.create(self.source, [sys.executable, "-c", "pass"])["id"]
        wait = self.sessions.event_subscriptions.create(self.source, jobs=[job])["id"]
        worker = AppControlWorker(self.sessions)
        self.addCleanup(worker.close)
        creation = worker.control.request("sidecar", self.source,
            dict(target_id=self.source, purpose="Review inspection", continuous=True))
        worker.process_once()
        watch = worker.control.status(creation["request_id"])["result"]["id"]

        receipt = workspace_roles.appoint_named(self.store, name=self.role_name, holder=target,
            requester="peer", reason="Cover the inspection", directory=str(self.root))

        self.assertEqual(receipt["moved_thread_ids"], [child])
        self.assertEqual(receipt["moved_duties"], {"schedules": [schedule], "jobs": [job], "subscriptions": [wait],
                                                   "messages": [], "review_watches": [watch]})
        self.assertEqual(receipt["kept_duties"], {"schedules": [], "subscriptions": [], "review_watches": []})
        self.assertEqual(self.scalar("SELECT target_thread_id FROM scheduled_prompts WHERE id=?", schedule), target)
        self.assertEqual(self.scalar("SELECT owner_session_id FROM event_subscriptions WHERE id=?", wait), target)
        self.assertEqual(self.scalar("SELECT owner_session_id FROM jobs WHERE id=?", job), target)
        self.assertEqual(self.scalar("SELECT target_id FROM sidecar_watches WHERE id=?", watch), target)
        self.assertEqual(self.scalar("SELECT owner_id FROM sidecar_watches WHERE id=?", watch), target)
        self.assertNotEqual(self.scalar("SELECT attention FROM work_threads WHERE thread_id=?", self.source), "archived")

    def test_appointment_to_a_vacancy_recovers_the_former_holders_schedule(self):
        target = self.incoming()
        schedule = self.schedule("Continue the inspection")
        workspace_roles.appoint(self.store, role_id=self.role, holder=None, requester_kind="user")

        receipt = workspace_roles.appoint_named(self.store, name=self.role_name, holder=target,
            requester="peer", reason="Restore coverage", directory=str(self.root))

        self.assertEqual(receipt["moved_duties"]["schedules"], [schedule])
        self.assertEqual(self.scalar("SELECT target_thread_id FROM scheduled_prompts WHERE id=?", schedule), target)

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
        return receipt


class RoleSuccessionTests(SuccessionFixture):
    def test_all_duties_and_exact_retry(self):
        receipt = self.exercise_transfer(self.move)
        self.assertIn(self.start, str(self.sessions.rpc.threads[receipt["successor"]]["turns"][0]))
        self.assertEqual(self.move(), receipt)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM workspace_role_appointments"), 2)
        with self.assertRaisesRegex(CoordinationError, "another succession"):
            self.move(instructions="Changed")

    def test_verbatim_binding_renames_and_closes_predecessor(self):
        self.sessions.create({"name": "Lead-g4"})
        receipt = self.move()
        target = receipt["successor"]
        binding = instruction_bindings.load(self.store, target)
        self.assertEqual(binding.text.encode(), self.request["instructions"].encode())
        self.assertEqual(receipt["instructions"]["system_instructions_bytes"], len(binding.text.encode()))
        self.assertEqual(receipt["instructions"]["revision"], binding.revision)
        self.assertEqual(receipt["predecessor_title"], "Lead-g5")
        self.assertEqual(self.sessions._record(target)["name"], "Lead")
        self.assertEqual(self.sessions._record(self.source)["name"], "Lead-g5")
        self.assertTrue(self.sessions._record(self.source)["archived"])
        self.assertTrue(self.store.threads.is_archived(self.source))
        self.assertIsNotNone(self.scalar("SELECT ended_at FROM sessions WHERE session_id=?", self.source))
        self.assertEqual(self.scalar("SELECT reason FROM workspace_role_appointments ORDER BY id DESC LIMIT 1"),
                         self.request["reason"])

    def test_vacant_role_uses_its_last_holder(self):
        workspace_roles.appoint(self.store, role_id=self.role, holder=None, requester_kind="user")
        self.sessions.close_work_thread(self.source)
        receipt = self.move()
        self.assertEqual(receipt["predecessor"], self.source)
        self.assertEqual(receipt["predecessor_title"], "Lead-g0")
        self.assertEqual(self.scalar("SELECT holder_session_id FROM workspace_roles"), receipt["successor"])

    def test_coverage_notice_follows_original_holder_across_replacements(self):
        from agent_coord.stoic_integration import StoicIntegration

        connector = StoicIntegration(self.sessions.external_work)
        self.addCleanup(connector.close)
        connector.configure({"notice_session_id": self.source})
        first = self.move()["successor"]
        self.sessions.inbox_wake._dispatch(first)
        self.finish(first)
        second = self.move(request_id="inspection-2")["successor"]
        connector._record_gaps({"review": {"role": "Reviewer", "reason": "Vacant", "definitions": []}}, complete=True)
        connector._notify_gaps(connector._configuration())
        connector._notify_gaps(connector._configuration())
        self.assertEqual(connector.status()["notice_session_id"], second)
        self.assertEqual(self.scalar("""SELECT recipient_session_id FROM messages
            WHERE thread_id LIKE 'stoic-role-coverage:%'"""), second)
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM messages WHERE thread_id LIKE 'stoic-role-coverage:%'"), 1)

    def test_uncertain_start_resumes_without_replay_or_fictitious_delivery(self):
        self.check_recovery("explicit")

    def test_interrupted_after_confirmation_does_not_repeat_start(self):
        receipt = self.move()
        target = receipt["successor"]
        self.sessions.inbox_wake._dispatch(target)
        self.finish(target)
        with self.store._connection() as db:
            db.execute("UPDATE browser_inbox_wake SET dispatching=1 WHERE thread_id=?", (target,))
        role_succession.recover_interrupted_starts(self.sessions)
        self.store.send_message(sender_session_id="peer", recipient_session_id=target, body="Later work")
        self.sessions.inbox_wake._dispatch(target)
        self.finish(target)
        turns = self.sessions.rpc.threads[target]["turns"]
        self.assertEqual(len(turns), 2)
        self.assertEqual(str(turns).count(self.start), 1)
        self.assertEqual(str(turns).count("Later work"), 1)

    def test_direct_user_input_resumes_after_uncertain_start(self):
        self.check_recovery("user")

    def test_interrupted_claim_requires_recovery_without_resubmission(self):
        self.check_recovery("restart")

    def check_recovery(self, reason):
        schedule = self.schedule("Continue inspection")
        receipt = self.move()
        target, start = receipt["successor"], receipt["start_message_id"]
        wake = self.sessions.inbox_wake
        if reason == "restart":
            self.assertEqual(wake._claim(target), [start])
            role_succession.recover_interrupted_starts(self.sessions)
            role_succession.recover_interrupted_starts(self.sessions)
        else:
            with patch.object(self.sessions, "send", side_effect=RuntimeError("Transport interrupted")):
                wake._dispatch(target)
        self.assertEqual(self.scalar("SELECT paused FROM browser_inbox_wake WHERE thread_id=?", target), 1)
        self.now += 60
        self.sessions.schedules.process_once()
        turns = self.sessions.rpc.threads[target]["turns"]
        self.assertFalse(turns)
        if reason == "user":
            self.sessions.send(target, {"message": "Operator input"})
            self.finish(target)
        else:
            wake.recover_wake(target, start, None)
        self.store.send_message(sender_session_id="peer", recipient_session_id=target, body="Subsequent inspection")
        wake._dispatch(target)
        self.finish(target)
        wake._dispatch(target)
        self.sessions.schedules.process_once()
        self.finish(target)
        self.sessions.schedules.process_once()
        self.assertEqual(str(turns).count("Subsequent inspection"), 1)
        self.assertEqual(str(turns).count("Continue inspection"), 1)
        self.assertNotIn(self.start, str(turns))
        self.assertEqual(self.scalar("SELECT state FROM scheduled_prompts WHERE id=?", schedule), "completed")
        self.assertEqual(self.scalar("SELECT outcome FROM message_wake_attempts WHERE message_id=?", start), "failed")
        self.assertIsNone(self.scalar("SELECT delivered_at FROM messages WHERE id=?", start))
        self.assertFalse(MessageDelivery(self.store).pending(target))
        self.assertEqual(self.move(), receipt)

    def test_outstanding_peer_reply_follows_successor_and_stale_id_is_refused(self):
        request = self.store.send_message(sender_session_id=self.source, recipient_session_id="peer",
                                          body="Provide evidence", reply_required=True)
        self.store.inbox("peer")
        receipt = self.move()
        self.assertIn(request["id"], receipt["moved"]["reply_destinations"])
        target = receipt["successor"]
        for _ in range(2):
            answer = self.store.reply_message(sender_session_id="peer", message_id=request["id"],
                                              request_id="answer", body="Inspection evidence")
            self.assertEqual(answer["recipient_session_id"], target)
        redirected = self.send()
        self.assertEqual(self.scalar("SELECT recipient_session_id FROM messages WHERE id=?", redirected), target)
        self.assertEqual(self.scalar("SELECT addressee_session_id FROM message_addressees WHERE message_id=?",
                                     redirected), self.source)
        for _ in range(2):
            self.sessions.inbox_wake._dispatch(target)
            self.finish(target)
        self.sessions.inbox_wake._dispatch(self.source)
        self.assertFalse(self.sessions.rpc.threads[self.source]["turns"])
        self.assertEqual(str(self.sessions.rpc.threads[target]["turns"]).count("Inspection evidence"), 1)
        self.assertEqual(self.scalar("SELECT sender_session_id FROM messages WHERE id=?", request["id"]), self.source)

    def test_adopted_control_transfers_without_reviving_stale_or_unrelated_grants(self):
        from agent_coord.session_control import SessionControl
        control = SessionControl(self.store)
        adopted, stale, independent = [self.sessions.create({"name": name})["session"]["thread_id"]
                                       for name in ("Adopted", "Transferred", "Independent")]
        control.adopt(self.source, adopted)
        workspace_roles.assign_supervisor(self.store, thread_id=stale, holder=self.source)
        control.bind(self.source, stale)
        workspace_roles.assign_supervisor(self.store, thread_id=stale, holder="peer")
        control.adopt("peer", independent)
        receipt = self.move()
        target = receipt["successor"]
        self.assertEqual(receipt["moved"]["interactive_controls"], [adopted])
        control.authorize(target, adopted)
        control.authorize("peer", independent)
        for method in (control.adopt, control.authorize, control.bind):
            with self.assertRaises(CoordinationError):
                method(self.source, adopted)
        with self.assertRaises(CoordinationError):
            control.adopt(self.source, self.sessions.create({"name": "Unbound"})["session"]["thread_id"])
        for thread in (stale, independent):
            with self.assertRaises(CoordinationError):
                control.authorize(target, thread)

    def test_exact_turn_stays_historical_and_assignment_follows_role(self):
        self.sessions.send(self.source, {"message": "Earlier work"})
        self.finish(self.source)
        self.store.threads.start_turn("peer", turn_id="peer-turn")
        events = self.sessions.event_subscriptions
        turn = self.scalar("SELECT turn_key FROM work_threads WHERE thread_id=?", self.source)
        exact = events.create("peer", sessions=[self.source])
        explicit = events.create("peer", turns=[{"session_id": self.source, "turn_id": turn}])
        assignment = events.create("peer", terminal_sessions=[self.source])
        receipt = self.move()
        target = receipt["successor"]
        self.assertEqual(receipt["moved"]["assignment_waits"], [assignment["id"]])
        events.process_once()
        self.assertFalse(events.get("peer", assignment["id"])["message_ids"])
        self.sessions.inbox_wake._dispatch(target)
        self.store.threads.checkpoint(target, {"phase": "finished", "summary": "Assignment completed."})
        self.finish(target)
        events.process_once()
        self.assertEqual(events.process_once(), [])
        for subscription, expected in ((exact, self.source), (explicit, self.source), (assignment, target)):
            matched = events.get("peer", subscription["id"])
            self.assertEqual(len(matched["message_ids"]), 1)
            outcome = matched["items"][0]["outcome"]
            self.assertEqual(outcome["session_id"], expected)
            if expected == self.source:
                self.assertEqual(outcome["turn_id"], turn)
            else:
                self.assertEqual(outcome["state"], "finished")
        self.assertEqual(len(self.store.inbox("peer")), 3)
        self.assertFalse(self.store.inbox("peer"))

    def test_delivered_assignment_follows_role_without_rewriting_delivery(self):
        events = self.sessions.event_subscriptions
        self.store.threads.start_turn("peer", turn_id="peer-turn")
        message_id = self.send()
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            message = db.execute("SELECT * FROM messages WHERE id=?", (message_id,)).fetchone()
            assignment = events.create_for_message(db, message, terminal=True)
        self.sessions.inbox_wake._dispatch(self.source)
        self.finish(self.source)
        receipt = self.move()
        self.assertIn(assignment, receipt["moved"]["assignment_waits"])
        self.assertEqual(self.scalar("SELECT recipient_session_id FROM messages WHERE id=?", message_id), self.source)
        target = receipt["successor"]
        self.sessions.inbox_wake._dispatch(target)
        self.store.threads.checkpoint(target, {"phase": "finished", "summary": "Current assignment completed."})
        self.finish(target)
        events.process_once()
        self.assertEqual(events.process_once(), [])
        matched = events.get("peer", assignment)
        self.assertEqual(len(matched["message_ids"]), 1)
        outcome = matched["items"][0]["outcome"]
        self.assertEqual((outcome["assignment_message_id"], outcome["session_id"]), (message_id, target))

    def test_finished_assignment_keeps_existing_result_until_emitted(self):
        self.store.threads.start_turn("peer", turn_id="peer-turn")
        events = self.sessions.event_subscriptions
        assignment = events.create("peer", terminal_sessions=[self.source])
        self.store.threads.checkpoint(self.source, {"phase": "finished", "summary": "Already completed."})
        self.assertFalse(self.move()["moved"]["assignment_waits"])
        events.process_once()
        self.assertEqual(events.process_once(), [])
        matched = events.get("peer", assignment["id"])
        self.assertEqual(len(matched["message_ids"]), 1)
        self.assertEqual(matched["items"][0]["outcome"]["session_id"], self.source)

    def test_granted_request_keeps_original_decision_and_creator(self):
        ask = self.store.asks.create(self.source, "Read report?", kind="request", unblocks="Read the public report.",
                                     blocking=True)
        self.store.asks.resolve(ask["id"], "granted")
        receipt = self.move()
        self.assertNotIn(ask["id"], receipt["moved"]["open_asks"])
        saved = self.store.asks.get(ask["id"])
        self.assertEqual(saved["session_id"], self.source)
        self.assertEqual(saved["resolution"], "granted")
        self.assertEqual(saved["role_id"], self.role)

    def test_invalid_request_or_active_holder_does_not_create_a_successor(self):
        for changes in ({"requester_kind": "user"}, {"request_id": "not/id"}, {"role": "missing"},
                        {"instructions": " "}, {"reason": ""}):
            with self.assertRaises(CoordinationError):
                self.move(**changes)
        self.sessions.send(self.source, {"message": "Still running"})
        with self.assertRaisesRegex(CoordinationError, "active|running"):
            self.move()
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
        self.store.touch(child, turn_active=False)
        create = self.sessions.create

        def substitute(settings, **kwargs):
            return create(dict(settings, effort="medium"), **kwargs)

        with patch.object(self.sessions, "create", side_effect=substitute):
            with self.assertRaisesRegex(CoordinationError, "do not match"):
                self.move()
        self.assertEqual(self.scalar("SELECT holder_session_id FROM workspace_roles"), self.source)
        self.assertEqual(self.scalar("SELECT supervisor_session_id FROM agent_supervisors"), self.source)
        staged = self.scalar("SELECT successor FROM role_successions")
        self.assertTrue(self.sessions._record(staged)["name"].startswith("Pending role appointment "))
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM browser_sessions WHERE name='Lead'"), 1)
        with self.assertRaisesRegex(CoordinationError, "do not match"):
            self.move()
        with self.assertRaisesRegex(CoordinationError, "unavailable"):
            self.store.send_message(sender_session_id="peer", recipient_session_id=staged, body="New work")
        receipt = self.move(request_id="corrected-request")
        self.assertEqual(self.sessions._record(receipt["successor"])["name"], "Lead")
        self.assertFalse(self.sessions.rpc.threads[staged]["turns"])
        self.assertEqual(self.scalar("SELECT COUNT(*) FROM messages WHERE thread_id LIKE 'event:succession:%'"), 1)

    def test_antigravity_binding_is_native_and_permissions_are_explicit(self):
        from test_instruction_bindings import AppendACP
        with patch.object(self.sessions.antigravity, "connection_factory", AppendACP):
            record = self.sessions.create({"client": "antigravity", "name": "Operator", "model": "gemini-test",
                "yolo": True, "system_instructions": "Follow the inspection procedure."})["session"]
            workspace_roles.appoint(self.store, role_id=self.role, holder=record["thread_id"], requester_kind="user")
            target = self.move()["successor"]
            actual = self.sessions._record(target)
            for field in ("model", "client", "permission_mode", "yolo", "cwd"):
                self.assertEqual(actual[field], record[field])
            self.assertTrue(self.sessions.antigravity.bound_append(target).endswith(self.request["instructions"]))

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
        self.assertIn(self.start, str(turns[0]))
        self.assertNotIn("Review the inspection.", str(turns[0]))
        self.assertEqual(str(turns).count("Review the inspection."), 10)
