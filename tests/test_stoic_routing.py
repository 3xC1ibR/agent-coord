"""Role-routed Stoic runs through the real execution engine, with Stoic and the provider simulated."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from test_codex_app_server import FakeCodex
from test_stoic_integration import FakeStoic
from agent_coord import workspace_roles
from agent_coord.codex_app_server import BrowserSessions
from agent_coord.stoic_integration import StoicIntegration, StoicRequestError
from agent_coord.store import CoordinationStore
from agent_coord.supervision import USER

ROUTE = {"role": "outcomes"}
LEGACY_RECEIPT = ["runner_id", "claim_token", "receipt_id", "status", "result", "error"]


class RoutedStoic(FakeStoic):
    """The simulated Stoic API with the compact definition list."""
    def __init__(self):
        super().__init__()
        self.definitions = []
        self.definition_status = None

    def request(self, method, path, body=None):
        if path.startswith("/api/execution/definitions?"):
            self.calls.append((method, path, body))
            if self.definition_status:
                raise StoicRequestError("Definition list unavailable.", self.definition_status)
            query = parse_qs(urlsplit(path).query)
            assert query["routed"] == ["true"], query
            offset = int(query["offset"][0])
            return {"definitions": self.definitions[offset:offset + 100]}
        return super().request(method, path, body)


class PreflightStoic(RoutedStoic):
    """Stoic with the read-only task preflight endpoint; ``answers`` maps run ID to an answer or error."""
    def __init__(self):
        super().__init__()
        self.answers = {}

    def request(self, method, path, body=None):
        if path.endswith("/preflight"):
            self.calls.append((method, path, body))
            run_id = path.split("/")[-2]
            answer = self.answers.get(run_id, StoicRequestError("Stoic returned HTTP 404.", 404))
            if callable(answer):
                answer = answer()
            if isinstance(answer, Exception):
                raise answer
            return answer
        return super().request(method, path, body)


class StoicRoutingFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex)
        self.addCleanup(self.sessions.close)
        self.work = self.sessions.external_work
        self.remote = RoutedStoic()
        self.settings = {"client": "codex", "model": "available-model", "effort": "high",
                         "permission_mode": "full-access", "cwd": str(self.root)}
        self.remote.runs = {}
        self.connector = self.restart()
        self.holder_mode = None

    def restart(self):
        connector = StoicIntegration(self.work, client_factory=lambda *_: self.remote)
        self.addCleanup(connector.close)
        return connector

    def enable(self, **settings):
        modes = ["full-access"] + ([self.holder_mode] if self.holder_mode else [])
        self.connector.configure({"enabled": True, "allowed_roots": [str(self.root)],
                                  "allowed_permission_modes": {"codex": modes}, **settings})

    def offer(self, run_id, route=ROUTE, **fields):
        run = {"id": run_id, "name": "Daily outcomes", "prompt": "Review the outcomes.", "settings": self.settings,
               "source": "job", "source_id": "job-1", **fields}
        if route is not None:
            run["route"] = route
        self.remote.runs[run_id] = run
        self.connector.next_scan = 0

    def synchronize(self, times=2):
        for _ in range(times):
            self.connector.process_once()
            self.assertIsNone(self.connector.last_error, self.connector.last_error)

    def conversation(self):
        thread = self.sessions.create({})["session"]["thread_id"]
        self.holder_mode = self.sessions._record(thread)["permission_mode"]
        return thread

    def role(self, holder=None, name="outcomes"):
        role = workspace_roles.create_role(self.store, workspace=str(self.root), name=name, requester_kind=USER)
        if holder:
            self.appoint(role, holder)
        return role

    def appoint(self, role, holder):
        workspace_roles.appoint(self.store, role_id=role["role_id"], holder=holder, requester_kind=USER,
                                workspace=str(self.root))

    def local(self, run_id):
        (source,) = {row["source"] for row in self.work.list()}
        return self.work.get(source, run_id)

    def complete(self, thread, turn, text="Outcomes reviewed."):
        self.sessions._event({"method": "turn/completed", "params": {"threadId": thread, "turn": {
            "id": turn, "status": "completed",
            "items": [{"type": "agentMessage", "id": "answer", "phase": "final_answer", "text": text}]}}})
        self.assertTrue(self.sessions.persistence.flush(key=thread))

    def turns(self, thread=None):
        return [params for name, params in self.sessions.rpc.calls
                if name == "turn/start" and (thread is None or params["threadId"] == thread)]

    def heartbeats(self, run_id):
        return [body for _, path, body in self.remote.calls if path.endswith(f"/{run_id}/heartbeat")]

    def notices(self, recipient):
        with self.store.reading(), self.store._connection() as db:
            return [json.loads(row[0]) for row in db.execute("""SELECT body FROM messages WHERE recipient_session_id=?
                AND thread_id LIKE 'stoic-role-coverage:%' ORDER BY id""", (recipient,))]

    def definition(self, role="outcomes", identity="job-1"):
        return {"source": "job", "id": identity, "name": "Daily outcomes", "cwd": str(self.root),
                "route": {"role": role}}


class StoicRoutingTests(StoicRoutingFixture):
    def test_run_without_route_uses_the_unchanged_submission_and_receipt(self):
        holder = self.conversation()
        self.role(holder)
        self.enable()
        self.offer("plain", route=None)
        with patch.object(self.work, "submit", wraps=self.work.submit) as submit, \
                patch.object(self.work, "register_holder_policy") as register:
            self.synchronize()
        (call,) = submit.call_args_list
        self.assertEqual(call.args[1:], ("plain", self.settings, "Review the outcomes."))
        self.assertEqual(call.kwargs, {"name": "Daily outcomes", "request_text": None})
        register.assert_not_called()
        local = self.local("plain")
        self.assertNotIn("delivery", local)
        self.assertNotEqual(local["thread_id"], holder)
        self.assertEqual(self.turns(holder), [])
        self.complete(local["thread_id"], local["turn_id"])
        self.synchronize(1)
        receipt = self.remote.results["plain"]
        self.assertEqual(list(receipt), LEGACY_RECEIPT)
        self.assertEqual(receipt["result"], {"text": "Outcomes reviewed.", "artifacts": []})
        self.assertEqual(self.connector.status()["uncovered_roles"], [])

    def test_idle_holder_receives_the_run_and_its_final_message_is_published(self):
        holder = self.conversation()
        self.role(holder)
        self.enable()
        self.offer("routed", occurrence_id="today", scheduled_at="2026-11-22T15:00:00Z")
        threads = sum(name == "thread/start" for name, _ in self.sessions.rpc.calls)
        self.synchronize()
        local = self.local("routed")
        self.assertEqual([local["state"], local["thread_id"]], ["running", holder])
        self.assertEqual(sum(name == "thread/start" for name, _ in self.sessions.rpc.calls), threads)
        (turn,) = self.turns(holder)
        text = turn["input"][0]["text"]
        # The occurrence-context envelope precedes the unchanged instructions.
        self.assertTrue(text.startswith("Stoic execution context (immutable occurrence):\n"))
        self.assertTrue(text.endswith("\n\nInstructions:\nReview the outcomes."))
        self.assertEqual(json.loads(text.split("\n")[1])["scheduled_at"], "2026-11-22T15:00:00Z")
        self.synchronize(1)
        self.assertEqual({key: self.heartbeats("routed")[-1][key] for key in ("thread_id", "turn_id")},
                         {"thread_id": holder, "turn_id": local["turn_id"]})
        self.complete(holder, local["turn_id"], "The holder's final message.")
        self.remote.lose_result_response = True
        self.connector.process_once()
        self.synchronize(1)
        receipt = self.remote.results["routed"]
        self.assertEqual(list(receipt), LEGACY_RECEIPT + ["delivery"])
        self.assertEqual(receipt["status"], "completed")
        self.assertEqual(receipt["result"], {"text": "The holder's final message.", "artifacts": []})
        self.assertEqual(receipt["delivery"], {"route": ROUTE, "outcome": "holder", "thread_id": holder})
        # The lost response repeated one identical receipt.
        self.assertEqual(len(self.remote.receipts), 1)
        self.assertEqual(self.connector.status()["runs"], {"published": 1})

    def test_task_reminder_uses_the_current_holder_without_launch_settings_and_finishes_silently(self):
        holder = self.conversation()
        role = self.role(holder)
        successor = self.conversation()
        self.enable()
        # Desktop runtimes are not restricted to a single workspace.
        self.sessions.cwd = None
        self.offer("reminder", source="task", source_id="task-1", settings=None, notify="failures")
        self.appoint(role, successor)
        threads = sum(name == "thread/start" for name, _ in self.sessions.rpc.calls)
        self.synchronize()
        run = self.local("reminder")
        self.assertEqual(run["thread_id"], successor)
        self.assertEqual(run["delivery"]["outcome"], "holder")
        self.assertEqual(self.turns(holder), [])
        self.assertEqual(len(self.turns(successor)), 1)
        self.assertEqual(sum(name == "thread/start" for name, _ in self.sessions.rpc.calls), threads)
        self.complete(successor, run["turn_id"])
        self.synchronize(1)
        self.assertEqual(self.remote.results["reminder"]["status"], "completed")
        with self.store.reading(), self.store._connection() as db:
            context = db.execute("""SELECT silent_requested,silent_completed FROM turn_notification_context
                WHERE thread_id=? AND turn_key=?""", (successor, run["turn_id"])).fetchone()
            self.assertEqual(tuple(context), (1, 1))
            self.assertEqual(db.execute("SELECT quiet FROM work_threads WHERE thread_id=?",
                                        (successor,)).fetchone()[0], 0)
        self.assertEqual(self.sessions.completions_after(0)["events"], [])

    def test_unknown_or_vacant_task_role_reports_a_gap_and_starts_no_conversation(self):
        recipient = self.conversation()
        self.role()
        self.enable(notice_session_id=recipient)
        threads = sum(name == "thread/start" for name, _ in self.sessions.rpc.calls)
        for run_id, route, expected_reason in (
            ("vacant", ROUTE, "has no holder"),
            ("unknown", {"role": "Unknown role"}, "does not exist"),
        ):
            self.offer(run_id, route=route, source="task", source_id=run_id, settings=None, notify="failures")
            self.synchronize()
            local = self.local(run_id)
            self.assertEqual(local["state"], "failed")
            self.assertIsNone(local["thread_id"])
            self.assertIsNone(local["turn_id"])
            self.assertEqual(local["delivery"]["outcome"], "unavailable")
            self.assertIn(expected_reason, local["error"])
            self.assertEqual(self.remote.results[run_id]["delivery"], local["delivery"])
        self.assertEqual(self.turns(), [])
        self.assertEqual(sum(name == "thread/start" for name, _ in self.sessions.rpc.calls), threads)
        self.assertEqual({notice["role"] for notice in self.notices(recipient)}, {"outcomes", "Unknown role"})
        self.assertTrue(all("failed execution" in notice["guidance"] for notice in self.notices(recipient)))
        self.synchronize(3)
        self.assertEqual(len(self.notices(recipient)), 2)
        self.assertEqual(len(self.connector.status()["uncovered_roles"]), 2)

    def test_busy_holder_queues_the_run_without_consuming_execution_capacity(self):
        holder = self.conversation()
        self.role(holder)
        self.enable(max_concurrent_runs=1)
        user_turn = self.sessions.send(holder, {"message": "Other work."})["turn"]["id"]
        self.offer("queued")
        self.synchronize()
        waiting = self.local("queued")
        self.assertEqual([waiting["state"], waiting["thread_id"]], ["pending", None])
        self.assertEqual(waiting["delivery"]["outcome"], "waiting")
        self.synchronize(1)
        self.assertEqual({(beat["thread_id"], beat["turn_id"]) for beat in self.heartbeats("queued")}, {(None, None)})
        self.assertEqual(self.remote.results, {})
        # A run that only waits for its holder leaves room for other work.
        self.offer("plain", route=None)
        self.synchronize()
        self.assertEqual(self.local("plain")["state"], "running")
        self.assertEqual(len(self.turns(holder)), 1)
        self.complete(holder, user_turn, "Unrelated answer.")
        self.work.advance_routes()
        delivered = self.local("queued")
        self.assertEqual([delivered["state"], delivered["thread_id"]], ["running", holder])
        self.complete(holder, delivered["turn_id"], "Queued result.")
        self.synchronize(1)
        receipt = self.remote.results["queued"]
        self.assertEqual(receipt["result"]["text"], "Queued result.")
        self.assertEqual(receipt["delivery"]["outcome"], "holder")

    def assert_fallback(self, run_id, reason):
        local = self.local(run_id)
        self.assertEqual(local["state"], "running", local)
        started = next(params for name, params in self.sessions.rpc.calls
                       if name == "turn/start" and params["threadId"] == local["thread_id"])
        # The fallback conversation uses the run's own settings.
        self.assertEqual([started["model"], started["effort"]], ["available-model", "high"])
        self.assertEqual(started["sandboxPolicy"]["type"], "dangerFullAccess")
        self.assertTrue(self.store.threads.get(local["thread_id"])["title"].startswith("Daily outcomes"))
        self.complete(local["thread_id"], local["turn_id"], "Fallback result.")
        self.synchronize(1)
        receipt = self.remote.results[run_id]
        self.assertEqual(receipt["status"], "completed")
        self.assertEqual(receipt["result"]["text"], "Fallback result.")
        self.assertEqual(receipt["delivery"], {"route": ROUTE, "outcome": "fallback", "reason": reason})
        return local

    def test_unheld_role_falls_back_and_the_result_records_why(self):
        self.role()
        self.enable()
        self.offer("vacant")
        self.synchronize()
        self.assert_fallback("vacant", "Role 'outcomes' has no holder.")

    def test_closed_holder_falls_back_and_the_result_records_why(self):
        holder = self.conversation()
        self.role(holder)
        self.enable()
        self.store.threads.update(holder, attention="archived")
        self.offer("closed")
        self.synchronize()
        local = self.assert_fallback("closed", "The holder of role 'outcomes' is closed.")
        self.assertNotEqual(local["thread_id"], holder)
        self.assertEqual(self.turns(holder), [])

    def test_role_transfer_between_two_runs_sends_the_second_to_the_successor(self):
        first_holder, successor = self.conversation(), self.conversation()
        role = self.role(first_holder)
        self.enable()
        self.offer("monday")
        self.synchronize()
        monday = self.local("monday")
        self.assertEqual(monday["thread_id"], first_holder)
        self.complete(first_holder, monday["turn_id"], "Monday result.")
        self.synchronize(1)
        self.appoint(role, successor)
        self.offer("tuesday")
        self.synchronize()
        tuesday = self.local("tuesday")
        self.assertEqual(tuesday["thread_id"], successor)
        self.complete(successor, tuesday["turn_id"], "Tuesday result.")
        self.synchronize(1)
        self.assertEqual(self.remote.results["monday"]["delivery"]["thread_id"], first_holder)
        self.assertEqual(self.remote.results["tuesday"]["delivery"]["thread_id"], successor)
        self.assertEqual(self.remote.results["tuesday"]["result"]["text"], "Tuesday result.")
        self.assertEqual([len(self.turns(first_holder)), len(self.turns(successor))], [1, 1])

    def test_holder_outside_the_local_policy_is_not_given_the_run(self):
        holder = self.conversation()
        self.role(holder)
        self.connector.configure({"enabled": True, "allowed_roots": [str(self.root)],
                                  "allowed_permission_modes": {"codex": ["full-access"]}})
        self.assertNotEqual(self.holder_mode, "full-access")
        self.offer("guarded")
        self.synchronize()
        local = self.local("guarded")
        self.assertNotEqual(local["thread_id"], holder)
        self.assertEqual(local["delivery"]["outcome"], "fallback")
        self.assertIn("outside the local Stoic execution policy", local["delivery"]["reason"])
        self.assertEqual(self.turns(holder), [])

    def test_waiting_run_is_delivered_after_the_adapter_and_runtime_restart(self):
        holder = self.conversation()
        self.role(holder)
        self.enable()
        user_turn = self.sessions.send(holder, {"message": "Other work."})["turn"]["id"]
        self.offer("survivor")
        self.synchronize()
        self.assertEqual(self.local("survivor")["state"], "pending")
        with self.store._connection() as db:
            db.execute("UPDATE external_work SET owner='ended-runtime'")
        self.work.holder_policies.clear()
        self.connector.close()
        self.connector = self.restart()
        self.complete(holder, user_turn)
        # Reading the receipt lets the surviving runtime take over the waiting assignment.
        self.assertEqual(self.local("survivor")["state"], "pending")
        self.work.advance_routes()
        self.assertEqual(self.local("survivor")["delivery"]["reason"],
                         "Waiting for the source to restore its delivery policy.")
        self.synchronize(1)
        self.work.advance_routes()
        delivered = self.local("survivor")
        self.assertEqual([delivered["state"], delivered["thread_id"]], ["running", holder])

    def test_uncovered_role_raises_one_notice_until_the_gap_closes(self):
        recipient = self.conversation()
        self.enable(notice_session_id=recipient)
        # A definition whose directory local policy denies belongs to another runner.
        elsewhere = {**self.definition("Remote lead", "job-9"), "cwd": "/another/machine/project"}
        self.remote.definitions = [self.definition(), self.definition(identity="job-2"),
                                   self.definition("Reviewer", "job-3"), elsewhere]
        self.synchronize(1)
        notices = self.notices(recipient)
        self.assertEqual([notice["role"] for notice in notices], ["outcomes", "Reviewer"])
        self.assertEqual(notices[0]["event"], "stoic_role_uncovered")
        self.assertEqual([item["id"] for item in notices[0]["definitions"]], ["job-1", "job-2"])
        self.assertIn("does not exist", notices[0]["reason"])
        uncovered = self.connector.status()["uncovered_roles"]
        self.assertEqual([gap["role"] for gap in uncovered], ["outcomes", "Reviewer"])
        self.assertTrue(all(gap["notified_at"] for gap in uncovered))
        # The same gap on later days, and after a restart, raises nothing further.
        for _ in range(3):
            self.connector.next_coverage_check = 0
            self.synchronize(1)
        self.connector.close()
        self.connector = self.restart()
        self.synchronize(1)
        self.assertEqual(len(self.notices(recipient)), 2)
        calls = [path for _, path, _ in self.remote.calls if path.startswith("/api/execution/definitions?")]
        self.assertEqual(len(calls), 5)
        # Within a day the check is not repeated.
        self.synchronize(3)
        self.assertEqual(len([path for _, path, _ in self.remote.calls
                              if path.startswith("/api/execution/definitions?")]), 5)
        holder = self.conversation()
        role = self.role(holder)
        self.connector.next_coverage_check = 0
        self.synchronize(1)
        self.assertEqual([gap["role"] for gap in self.connector.status()["uncovered_roles"]], ["Reviewer"])
        # A new gap for the same role is announced again, once.
        self.appoint(role, None)
        for _ in range(2):
            self.connector.next_coverage_check = 0
            self.synchronize(1)
        notices = self.notices(recipient)
        self.assertEqual([notice["role"] for notice in notices], ["outcomes", "Reviewer", "outcomes"])
        self.assertEqual(notices[-1]["reason"], "Role 'outcomes' has no holder.")

    def test_fallback_announces_the_gap_once_before_the_daily_check(self):
        recipient = self.conversation()
        self.role()
        self.enable(notice_session_id=recipient)
        self.synchronize(1)
        self.assertEqual(self.notices(recipient), [])
        self.offer("first")
        self.remote.definitions = [self.definition()]
        self.synchronize(3)
        self.offer("second")
        self.synchronize(3)
        self.connector.next_coverage_check = 0
        self.synchronize(1)
        notices = self.notices(recipient)
        self.assertEqual(len(notices), 1)
        self.assertEqual([notices[0]["role"], notices[0]["reason"]], ["outcomes", "Role 'outcomes' has no holder."])
        self.assertEqual(self.local("second")["delivery"]["outcome"], "fallback")

    def test_notice_waits_for_a_recipient_and_is_then_delivered_once(self):
        self.enable()
        self.remote.definitions = [self.definition()]
        self.synchronize(1)
        (gap,) = self.connector.status()["uncovered_roles"]
        self.assertIsNone(gap["notified_at"])
        recipient = self.conversation()
        with self.assertRaisesRegex(Exception, "known conversation"):
            self.connector.configure({"notice_session_id": "missing-conversation"})
        self.connector.configure({"notice_session_id": recipient})
        self.assertEqual(self.connector.status()["notice_session_id"], recipient)
        self.synchronize(2)
        self.assertEqual(len(self.notices(recipient)), 1)
        self.assertIsNotNone(self.connector.status()["uncovered_roles"][0]["notified_at"])

    def test_stoic_release_without_the_definition_list_does_not_disturb_runs(self):
        holder = self.conversation()
        self.role(holder)
        self.enable()
        self.remote.definition_status = 404
        self.offer("routed")
        self.synchronize(3)
        self.assertEqual(self.local("routed")["thread_id"], holder)
        self.assertIsNone(self.connector.status()["route_coverage_checked_at"])
        self.assertEqual(len([path for _, path, _ in self.remote.calls
                              if path.startswith("/api/execution/definitions?")]), 1)
        self.remote.definition_status = 503
        self.connector.next_coverage_check = 0
        self.synchronize(1)
        self.assertIsNone(self.connector.last_error)


if __name__ == "__main__":
    unittest.main()


class StoicTaskPreflightTests(StoicRoutingFixture):
    """A routed task reminder is confirmed with Stoic immediately before it would use a holder turn."""
    def setUp(self):
        super().setUp()
        self.remote = PreflightStoic()
        self.remote.runs = {}

    def task(self, run_id, answer=None, route=None, source="task"):
        self.offer(run_id, route=route or {"role": "Adjutant"}, source=source, source_id="task-1",
                   occurrence_id="occurrence-" + run_id, scheduled_at="2026-12-16T23:00:00Z")
        if answer is not None:
            self.remote.answers[run_id] = answer

    def answer(self, run_id, disposition, reason="Done at 5:46 PM; the timer receipt shows it.", **changes):
        return {"disposition": disposition, "reason": reason, "occurrence_id": "occurrence-" + run_id, **changes}

    def preflights(self, run_id):
        return [body for _, path, body in self.remote.calls if path.endswith(f"/{run_id}/preflight")]

    def adjutant(self):
        holder = self.conversation()
        self.role(holder, name="Adjutant")
        self.enable()
        return holder

    def test_stale_reminder_waits_for_its_busy_holder_then_completes_without_a_turn(self):
        holder = self.adjutant()
        for disposition in ("covered", "superseded"):
            with self.subTest(disposition=disposition):
                user_turn = self.sessions.send(holder, {"message": "Other work."})["turn"]["id"]
                run_id = "reminder-" + disposition
                self.task(run_id, self.answer(run_id, disposition))
                self.synchronize()
                self.assertEqual(self.local(run_id)["delivery"]["outcome"], "waiting")
                # No question is asked while the holder is busy.
                self.assertEqual(self.preflights(run_id), [])
                turns = len(self.turns(holder))
                self.complete(holder, user_turn)
                self.work.advance_routes()
                settled = self.local(run_id)
                self.assertEqual([settled["state"], settled["thread_id"], settled["turn_id"]], ["succeeded", None, None])
                self.assertEqual(settled["resolution_method"], "source_check")
                self.assertEqual(len(self.turns(holder)), turns)
                (body,) = self.preflights(run_id)
                self.assertEqual(set(body), {"runner_id", "claim_token"})
                self.assertEqual(body["claim_token"], "claim-token")
                self.synchronize(1)
                receipt = self.remote.results[run_id]
                self.assertEqual(receipt["status"], "completed")
                self.assertEqual(receipt["result"], {"text": "Done at 5:46 PM; the timer receipt shows it.", "artifacts": []})
                self.assertEqual(receipt["delivery"], {"route": {"role": "Adjutant"}, "outcome": disposition,
                                                       "reason": "Done at 5:46 PM; the timer receipt shows it."})
        self.assertEqual({key: self.connector.preflights[key] for key in ("covered", "superseded")},
                         {"covered": 1, "superseded": 1})

    def test_holder_that_turns_busy_after_a_deliver_answer_is_asked_again_once_free(self):
        holder = self.adjutant()
        answers = iter([self.answer("race", "deliver"), self.answer("race", "covered")])
        turns = []

        def answer():
            # The user starts a turn in the holder between the answer and admission.
            if not turns:
                turns.append(self.sessions.send(holder, {"message": "I already did it."})["turn"]["id"])
            return next(answers)

        self.task("race", answer)
        self.synchronize()
        waiting = self.local("race")
        self.assertEqual([waiting["state"], waiting["delivery"]["outcome"]], ["pending", "waiting"])
        self.assertEqual(len(self.preflights("race")), 1)
        self.assertEqual(len(self.turns(holder)), 1)
        self.work.advance_routes()
        self.assertEqual(len(self.preflights("race")), 1)  # never asked while busy
        self.complete(holder, turns[0])
        self.work.advance_routes()
        settled = self.local("race")
        self.assertEqual([settled["state"], settled["delivery"]["outcome"]], ["succeeded", "covered"])
        self.assertEqual(len(self.preflights("race")), 2)
        self.assertEqual(len(self.turns(holder)), 1)

    def test_covered_reminder_for_a_vacant_role_starts_no_new_conversation(self):
        self.role(name="Adjutant")
        self.enable()
        self.task("vacant", self.answer("vacant", "covered"))
        threads = sum(name == "thread/start" for name, _ in self.sessions.rpc.calls)
        self.synchronize()
        settled = self.local("vacant")
        self.assertEqual(settled["state"], "succeeded")
        self.assertEqual(settled["delivery"]["outcome"], "covered")
        self.assertEqual(sum(name == "thread/start" for name, _ in self.sessions.rpc.calls), threads)
        self.assertEqual(len(self.preflights("vacant")), 1)
        self.assertEqual(self.remote.results["vacant"]["delivery"]["outcome"], "covered")

    def test_every_answer_that_is_not_an_explicit_match_delivers_the_reminder(self):
        holder = self.adjutant()
        cases = {
            "deliver": self.answer("deliver", "deliver"),
            "mismatch": self.answer("mismatch", "covered", occurrence_id="occurrence-other"),
            "missing": None,  # the endpoint is not deployed: HTTP 404
            "failure": StoicRequestError("Stoic is unreachable; delivery will be retried."),
            "blank": self.answer("blank", "covered", reason="  "),
            "unknown": self.answer("unknown", "skip"),
            "conflict": StoicRequestError("Stoic returned HTTP 409.", 409),
        }
        for run_id, answer in cases.items():
            with self.subTest(case=run_id):
                self.task(run_id, answer)
                self.synchronize()
                delivered = self.local(run_id)
                self.assertEqual([delivered["state"], delivered["thread_id"]], ["running", holder])
                self.assertEqual(delivered["delivery"]["outcome"], "holder")
                self.assertEqual(len(self.preflights(run_id)), 1)
                self.complete(holder, delivered["turn_id"], "Reminder handled.")
                self.synchronize(1)
                self.assertEqual(self.remote.results[run_id]["result"]["text"], "Reminder handled.")
        self.assertEqual((self.connector.preflights["deliver"], self.connector.preflights["unanswered"]), (1, 6))
        self.assertNotIn("claim-token", json.dumps(self.connector.status()))

    def test_only_task_reminders_routed_to_the_adjutant_are_checked(self):
        holder = self.adjutant()
        self.role(self.conversation(), name="outcomes")
        self.enable()
        self.task("job-run", self.answer("job-run", "covered"), source="job")
        self.synchronize()
        self.complete(holder, self.local("job-run")["turn_id"])
        self.task("other-role", self.answer("other-role", "covered"), route=ROUTE)
        self.synchronize()
        self.offer("unrouted", route=None, source="task", occurrence_id="occurrence-unrouted")
        self.remote.answers["unrouted"] = self.answer("unrouted", "covered")
        self.synchronize()
        for run_id in ("job-run", "other-role", "unrouted"):
            self.assertEqual(self.preflights(run_id), [], run_id)
            self.assertIn(self.local(run_id)["state"], {"running", "succeeded"})
            self.assertNotEqual((self.local(run_id).get("delivery") or {}).get("outcome"), "covered")

    def test_delivered_reminder_is_never_checked_again_and_a_waiting_one_is_checked_after_restart(self):
        holder = self.adjutant()
        self.task("delivered", self.answer("delivered", "deliver"))
        self.synchronize()
        delivered = self.local("delivered")
        self.assertEqual(delivered["thread_id"], holder)
        self.complete(holder, delivered["turn_id"])
        self.synchronize(1)
        user_turn = self.sessions.send(holder, {"message": "Other work."})["turn"]["id"]
        self.task("waiting", self.answer("waiting", "covered"))
        self.synchronize()
        self.assertEqual(self.local("waiting")["state"], "pending")
        # The adapter and runtime restart while the reminder waits.
        with self.store._connection() as db:
            db.execute("UPDATE external_work SET owner='ended-runtime' WHERE request_id='waiting'")
        self.work.holder_policies.clear()
        self.work.delivery_checks.clear()
        self.connector.close()
        self.connector = self.restart()
        self.complete(holder, user_turn)
        self.assertEqual(self.local("waiting")["state"], "pending")
        self.work.advance_routes()
        self.assertEqual(self.preflights("waiting"), [])
        self.synchronize(1)
        self.work.advance_routes()
        settled = self.local("waiting")
        self.assertEqual([settled["state"], settled["delivery"]["outcome"]], ["succeeded", "covered"])
        self.assertEqual(len(self.preflights("waiting")), 1)
        # The earlier reminder crossed the provider boundary; it is never asked about.
        self.assertEqual(len(self.preflights("delivered")), 1)
        self.assertEqual(len(self.turns(holder)), 2)

    def test_cancelled_reminder_is_not_settled_by_a_late_covered_answer(self):
        holder = self.adjutant()
        user_turn = self.sessions.send(holder, {"message": "Other work."})["turn"]["id"]
        self.task("cancelled", self.answer("cancelled", "covered"))
        self.synchronize()
        (source,) = {row["source"] for row in self.work.list()}
        self.work.cancel(source, "cancelled")
        self.complete(holder, user_turn)
        self.work.advance_routes()
        local = self.local("cancelled")
        self.assertEqual(local["state"], "cancelled")
        self.assertEqual(self.preflights("cancelled"), [])
