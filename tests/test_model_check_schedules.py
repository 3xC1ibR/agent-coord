"""Regressions for counterexamples found by specs/tla/ScheduledPrompts.tla.

Each test replays one trace of the model against the real scheduler. The
trace is given in the test's docstring as the model's action names.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent_coord.message_delivery import SCHEDULED_PROMPT_LABEL, label_automatic_prompt
from agent_coord.provider_transport import ProviderCommandRejected
import test_schedules

Fixture = test_schedules.ScheduledPromptTests

SPECIFICATIONS = Path(__file__).resolve().parents[1] / "specs/tla"
EVERYSTATE = os.environ.get("EVERYSTATE") or shutil.which("everystate")
RECURRENCE = {"frequency": "interval", "minutes": 5}
REFUSAL = "Transport receipt capacity reached; no command was accepted. Retained receipts require maintenance."


class ScheduleModelCheckTests(unittest.TestCase):
    setUp, runtime, body, item, starts = Fixture.setUp, Fixture.runtime, Fixture.body, Fixture.item, Fixture.starts
    existing_thread, target_body = Fixture.existing_thread, Fixture.target_body

    def refuse_turn_start(self):
        """Reject turn/start before the provider accepts any input."""
        accepted = self.sessions.rpc.request

        def request(method, params=None):
            if method == "turn/start":
                raise ProviderCommandRejected(REFUSAL)
            return accepted(method, params)
        return patch.object(self.sessions.rpc, "request", request)

    def provider_turn(self, thread_id, identity, *, status=None):
        """A turn the provider starts without BrowserSessions.send."""
        turn = {"id": identity, "status": "inProgress", "items": []}
        self.sessions.rpc.threads[thread_id]["turns"].append(turn)
        self.sessions._event({"method": "turn/started", "params": {"threadId": thread_id, "turn": turn}})
        if status:
            self.finish_provider_turn(thread_id, turn, status)
        return turn

    def finish_provider_turn(self, thread_id, turn, status="completed"):
        turn["status"] = status
        self.sessions._event({"method": "turn/completed", "params": {"threadId": thread_id, "turn": turn}})
        self.assertTrue(self.sessions.persistence.flush(key=thread_id))

    def during_send(self, action):
        """Run ``action`` after the schedule is claimed and before its send
        reaches the provider: the persistence barrier at the start of
        BrowserSessions._send."""
        barrier = self.sessions._await_persistence
        ran = []

        def await_persistence(thread_id, **options):
            if "before_input" in options and not ran:
                ran.append(True)
                action()
            return barrier(thread_id, **options)
        return patch.object(self.sessions, "_await_persistence", await_persistence)

    def scheduled_starts(self, message):
        text = label_automatic_prompt(message, SCHEDULED_PROMPT_LABEL)
        return [start for start in self.starts() if start["input"][-1]["text"] == text]

    def test_refused_send_does_not_stop_a_recurring_schedule_for_review(self):
        """ClaimDue, DispatchRead, DispatchClaim, DispatchSend (Refused), DispatchFailed.

        The provider transport refused the command before accepting it. The
        prompt was provably not sent, so the occurrence fails and the
        recurrence continues; it must not wait for a review of a delivery
        that cannot have started.
        """
        thread_id = self.existing_thread()
        item = self.schedules.create(self.target_body(thread_id, recurrence=RECURRENCE))
        self.now = item["run_at"]
        with self.refuse_turn_start():
            self.schedules.process_once()
        refused = self.item(item)
        self.assertNotEqual(refused["state"], "review")
        self.assertNotIn("Delivery may have started", refused["last_run"]["error"])
        self.assertEqual((refused["state"], refused["recurrence_status"]), ("scheduled", "active"))
        self.assertEqual(refused["last_run"]["state"], "failed")
        self.assertIn(REFUSAL, refused["last_run"]["error"])
        self.assertEqual(refused["run_at"], item["run_at"] + 300)
        self.assertFalse(self.scheduled_starts(item["message"]))

        self.now = refused["run_at"]
        self.schedules.process_once()
        self.assertEqual(self.item(item)["state"], "running")
        self.assertEqual(len(self.scheduled_starts(item["message"])), 1)

    def test_refused_send_fails_a_one_time_schedule_without_claiming_delivery(self):
        """ClaimDue, DispatchRead, DispatchClaim, DispatchSend (Refused), DispatchFailed."""
        thread_id = self.existing_thread()
        item = self.schedules.create(self.target_body(thread_id))
        self.now = item["run_at"]
        with self.refuse_turn_start():
            self.schedules.process_once()
        refused = self.item(item)
        self.assertEqual(refused["state"], "failed")
        self.assertIn(REFUSAL, refused["error"])
        self.assertNotIn("Delivery may have started", refused["error"])
        self.schedules.process_once()
        self.assertFalse(self.scheduled_starts(item["message"]))

    def test_turn_started_by_the_provider_during_dispatch_keeps_the_schedule_waiting(self):
        """ClaimDue, DispatchRead, DispatchClaim, NativeStart, Persist,
        DispatchSend (Busy), DispatchFailed, Finish, Persist.

        A turn that the provider starts on its own makes the conversation
        busy after the schedule was claimed. Nothing was sent, so the schedule
        waits for the conversation and is then delivered exactly once. It is
        never recorded with the other turn's identity or outcome.
        """
        thread_id = self.existing_thread()
        item = self.schedules.create(self.target_body(thread_id))
        self.now = item["run_at"]
        started = []
        with self.during_send(lambda: started.append(self.provider_turn(thread_id, "provider-turn"))):
            self.schedules.process_once()
        waiting = self.item(item)
        self.assertEqual((waiting["state"], waiting["turn_id"], waiting["error"]), ("waiting", None, None))
        self.assertFalse(self.scheduled_starts(item["message"]))

        self.finish_provider_turn(thread_id, started[0])
        self.assertEqual(self.item(item)["state"], "waiting")
        self.schedules.process_once()
        delivered = self.item(item)
        self.assertEqual(delivered["state"], "running")
        self.assertNotEqual(delivered["turn_id"], "provider-turn")
        self.assertEqual(len(self.scheduled_starts(item["message"])), 1)

    def test_busy_recurring_schedule_is_delivered_when_the_conversation_is_free(self):
        """The same trace for a recurrence: the occurrence is not recorded as
        completed by the other turn and is not skipped."""
        thread_id = self.existing_thread()
        item = self.schedules.create(self.target_body(thread_id, recurrence=RECURRENCE))
        self.now = item["run_at"]
        started = []
        with self.during_send(lambda: started.append(self.provider_turn(thread_id, "provider-turn"))):
            self.schedules.process_once()
        self.finish_provider_turn(thread_id, started[0])
        self.schedules.process_once()
        delivered = self.item(item)
        self.assertEqual((delivered["state"], delivered["run_at"]), ("running", item["run_at"]))
        self.assertIsNone(delivered["last_run"])
        self.assertEqual(len(self.scheduled_starts(item["message"])), 1)

    @unittest.expectedFailure
    def test_turn_finished_by_the_provider_during_dispatch_is_not_the_schedule_outcome(self):
        """ClaimDue, DispatchRead, DispatchClaim, NativeStart, Persist, Finish,
        Persist, DispatchSend (Started), DispatchBind.

        Open counterexample (specs/tla/ScheduledPrompts.open.cfg). While a
        schedule is "starting" and has no turn, ScheduledPrompts.event binds
        the next turn that starts in the conversation, whoever started it. A
        provider turn that starts and ends between the claim and the send is
        recorded as the schedule's outcome; the schedule's own turn then runs
        untracked. The prompt is still delivered exactly once.

        Not fixed here because the remedy is a design decision: binding only
        from the reply to the scheduler's own turn/start closes this, but an
        uncertain send whose turn did start would then stay for review
        instead of settling when that turn ends.
        """
        thread_id = self.existing_thread()
        item = self.schedules.create(self.target_body(thread_id))
        self.now = item["run_at"]
        with self.during_send(lambda: self.provider_turn(thread_id, "provider-turn", status="failed")):
            self.schedules.process_once()
        self.assertEqual(len(self.scheduled_starts(item["message"])), 1)
        delivered = self.item(item)
        self.assertEqual(delivered["state"], "running")
        self.assertNotEqual(delivered["turn_id"], "provider-turn")

    @unittest.expectedFailure
    def test_recurring_schedule_can_be_edited_while_its_run_is_in_progress(self):
        """ClaimDue, DispatchRead, DispatchClaim, DispatchSend (Started),
        DispatchBind, then Edit, which the model enables only for a schedule
        that is scheduled, missed, waiting or paused.

        Open. ScheduledPrompts.change rejects an edit while the row is
        starting or running, although pause and cancel are accepted then and
        apply to later occurrences. An agent that is woken only by its own
        recurring schedule is always inside that run when it acts, so it can
        never change the schedule's prompt or cadence.

        Not fixed here because the remedy is a product decision: an edit made
        during a run would apply from the next occurrence (store the new
        prompt, recurrence and anchor, keep the run's state, run_at and turn),
        and the meaning of removing the recurrence during a run must be chosen.
        """
        thread_id = self.existing_thread()
        item = self.schedules.create(self.target_body(thread_id, recurrence=RECURRENCE))
        self.now = item["run_at"]
        self.schedules.process_once()
        running = self.item(item)
        self.assertEqual(running["state"], "running")
        edited = self.schedules.change(item["id"], {
            **self.target_body(thread_id, message="Check less often", run_at=self.now + 3600,
                               recurrence={"frequency": "interval", "minutes": 60}),
            "id": item["id"], "action": "edit", "version": running["version"]})
        self.assertEqual((edited["state"], edited["turn_id"]), ("running", running["turn_id"]))
        turn = self.sessions.rpc.threads[thread_id]["turns"][-1]
        self.finish_provider_turn(thread_id, turn)
        self.schedules.process_once()
        following = self.item(item)
        self.assertEqual((following["state"], following["message"], following["run_at"]),
                         ("scheduled", "Check less often", item["run_at"] + 3600))

    def observe(self, item):
        """Record the model's variables after every schedule transition and
        every provider turn event of the real scheduler."""
        observations, turns = [], {}

        def snapshot():
            with self.store.reading(), self.store._connection() as db:
                row = db.execute("SELECT state, recurrence_status, turn_id FROM scheduled_prompts WHERE id = ?", (item["id"],)).fetchone()
            with self.sessions.lock:
                active = self.sessions.active.get(item["target_thread_id"])
            for identity in (active, row["turn_id"]):
                if identity is not None:
                    turns.setdefault(identity, len(turns) + 1)
            state = {"st": {"a": row["state"]}, "rs": {"a": row["recurrence_status"]},
                     "tid": {"a": turns.get(row["turn_id"], 0)}, "active": turns.get(active, 0)}
            if not observations or observations[-1]["state"] != state:
                observations.append({"state": state})

        def after(owner, name):
            original = getattr(owner, name)

            def observed(*arguments, **options):
                try:
                    return original(*arguments, **options)
                finally:
                    snapshot()
            patcher = patch.object(owner, name, observed)
            patcher.start()
            self.addCleanup(patcher.stop)
        snapshot()
        after(self.schedules, "_changed")
        after(self.sessions, "_event")
        after(self.sessions, "_persist_event")
        return observations

    @unittest.skipUnless(EVERYSTATE, "everystate is not installed")
    def test_recorded_run_conforms_to_the_model(self):
        """The real scheduler, driven through a busy conversation, a completed
        run and a refused send, behaves as specs/tla/ScheduledPrompts.tla allows."""
        thread_id = self.existing_thread()
        item = self.schedules.create(self.target_body(thread_id, recurrence=RECURRENCE))
        observations = self.observe(item)
        self.now = item["run_at"]
        started = []
        with self.during_send(lambda: started.append(self.provider_turn(thread_id, "provider-turn"))):
            self.schedules.process_once()
        self.finish_provider_turn(thread_id, started[0])
        self.schedules.process_once()
        turn = self.sessions.rpc.threads[thread_id]["turns"][-1]
        self.finish_provider_turn(thread_id, turn)
        self.schedules.process_once()
        self.now = self.item(item)["run_at"]
        with self.refuse_turn_start():
            self.schedules.process_once()
        self.assertEqual(self.item(item)["state"], "scheduled")
        self.assertIn({"st": {"a": "waiting"}, "rs": {"a": "active"}, "tid": {"a": 0}, "active": 1},
                      [observation["state"] for observation in observations])

        trace = self.root / "schedule-trace.jsonl"
        trace.write_text("".join(json.dumps(observation) + "\n" for observation in observations))
        result = subprocess.run(
            [EVERYSTATE, "conform", "-hidden", "3", "-trace", str(trace),
             "-config", str(SPECIFICATIONS / "ScheduledPrompts.liveness.cfg"), str(SPECIFICATIONS / "ScheduledPrompts.tla")],
            capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr + trace.read_text())
        if os.environ.get("SCHEDULE_TRACE"):
            shutil.copy(trace, os.environ["SCHEDULE_TRACE"])


del Fixture  # The loader must not collect the borrowed fixture's own tests.

if __name__ == "__main__":
    unittest.main()
