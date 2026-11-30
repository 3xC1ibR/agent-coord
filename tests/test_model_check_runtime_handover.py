"""Regression tests for counterexamples found by specs/tla/RuntimeHandover.tla.

Each test replays one model-checker trace against real runtime processes and
asserts the violated invariant, NoAcknowledgedWriteLost: a queued message the
runtime acknowledged must survive whatever the update does next. All three
fail on the implementation at cd8fd4c and are marked as expected failures
until the rollback contract is repaired. Line references are to
plugins/agent-coord/scripts/agent_coord/desktop_runtime.py unless named.

The fixtures are the process fixtures of test_desktop_runtime; only the helper
methods are borrowed so this module does not rerun that module's tests.
"""
from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins/agent-coord/scripts"))
sys.path.insert(0, str(ROOT / "tests"))
from agent_coord import desktop_runtime as runtime
import test_desktop_runtime as fixtures

PREPARATION_BARRIER = '''
_serve_before_preparation_barrier = Runtime.serve
def _serve_with_preparation_barrier(self):
    if self.commit_fd is not None:
        (self.directory / "preparation-entered").touch()
        while not (self.directory / "release-preparation").exists():
            time.sleep(.01)
        raise RuntimeError("injected candidate preparation failure")
    return _serve_before_preparation_barrier(self)
Runtime.serve = _serve_with_preparation_barrier
'''

# Holds the source coordinator between the supervisor's "prepared" reply
# (dr:1263) and the admission pause (dr:1281) so the test can kill it there.
SOURCE_PREPARED_BARRIER = '''
_supervisor_call_before_prepared_barrier = Runtime._supervisor_call
def _supervisor_call_with_prepared_barrier(self, message, timeout=35.0):
    reply = _supervisor_call_before_prepared_barrier(self, message, timeout)
    if message.get("op") == "prepare_candidate" and reply.get("ok"):
        (self.directory / "candidate-prepared").touch()
        while True:
            time.sleep(.01)
    return reply
Runtime._supervisor_call = _supervisor_call_with_prepared_barrier
'''

# Holds the committed candidate after activate_committed reopened admission
# (dr:1031) and before it writes "committed" to the supervisor (dr:1505).
ACKNOWLEDGEMENT_BARRIER = '''
_activate_before_acknowledgement_barrier = Runtime.activate_committed
def _activate_with_acknowledgement_barrier(self):
    _activate_before_acknowledgement_barrier(self)
    (self.directory / "candidate-admitting").touch()
    while not self.stopping.is_set():
        time.sleep(.01)
Runtime.activate_committed = _activate_with_acknowledgement_barrier
'''

MESSAGE = "acknowledged before the snapshot was restored"


class RuntimeHandoverModelTests(unittest.TestCase):
    setUp = fixtures.RuntimeTests.setUp
    tearDown = fixtures.RuntimeTests.tearDown
    wait = fixtures.RuntimeTests.wait
    launch = fixtures.RuntimeTests.launch
    log = fixtures.RuntimeTests.log
    api = fixtures.RuntimeTests.api
    calls = fixtures.RuntimeTests.calls
    prepare_requested_update = fixtures.RuntimeTests.prepare_requested_update
    wait_update = fixtures.RuntimeTests.wait_update

    def stage_candidate(self, base, patch):
        """Stage a same-schema candidate whose runtime carries one test barrier."""
        candidate = self.root / "ModelCandidate/Contents/Resources"
        shutil.copytree(base, candidate)
        source = candidate / "backend/agent_coord/desktop_runtime.py"
        source.write_text(source.read_text() + patch)
        metadata = json.loads((candidate / "backend.json").read_text())
        metadata["runtime_version"] = "3+3"
        (candidate / "backend.json").write_text(json.dumps(metadata))
        return self.launch(candidate)

    def bootstrap(self):
        return subprocess.run([sys.executable, "-B", str(self.resources / "backend.py"), "--runtime-bootstrap",
                               "--resources", str(self.resources), "--db", str(self.database)],
                              env=self.env, text=True, capture_output=True, timeout=60)

    def queued_messages(self):
        with closing(sqlite3.connect(self.database)) as db:
            return [row[0] for row in db.execute("SELECT message FROM browser_message_queue ORDER BY created_at")]

    def delivered(self):
        return [call for call in self.calls() if call.get("method") == "turn/start"
                and call["params"]["input"][0].get("text") == MESSAGE]

    def assert_message_retained(self):
        # The conversation still awaits its approval, so the acknowledged
        # follow-up must remain queued and must not have reached the provider.
        self.assertEqual((self.queued_messages(), len(self.delivered())), ([MESSAGE], 0))

    # Counterexample 1, NoAcknowledgedWriteLost (RuntimeHandover.durability.cfg):
    #   AdmitSource -> StartHandover -> Complete -> SupervisorStartsCandidate ->
    #   CandidateFailsPreparation -> SourceLeaves -> SupervisorRollsBack.
    # desktop_runtime.py:1243 takes the rollback snapshot before the warm
    # standby starts and leaves admission open until :1281. When the candidate
    # does not report "prepared" (:1933-1940) the source exits (:1264-1265) and
    # the supervisor replaces the live database with that snapshot (:1846-1847),
    # discarding every request the source acknowledged in between. The cutover
    # path refreshes the snapshot at the quiescent point (:1341-1346); this path
    # has no equivalent. A repair must keep those writes without retaining a
    # failed candidate's schema changes, which one whole-file snapshot cannot
    # separate, so the design choice is left to the owner of the update contract.
    # RuntimeHandover.repaired.cfg checks one such design in the model.
    @unittest.expectedFailure
    def test_write_acknowledged_during_candidate_preparation_survives_failed_candidate(self):
        first, record, thread, _, base = self.prepare_requested_update()
        staged = self.stage_candidate(base, PREPARATION_BARRIER)
        directory = runtime.runtime_directory(self.database)
        runtime.control(record, "activate-update", request_id="preparation-failure", payload=staged["pending"])
        self.wait(lambda: (directory / "preparation-entered").exists(), timeout=20)
        try:
            status = runtime.control(record, "status")
            self.assertEqual(status["instance"], first["instance"])
            self.assertEqual(status["update"]["phase"], "trial")
            self.assertFalse(status["paused"], "the source backend admits work while the candidate warms")
            self.api(first["url"], f"api/browser/sessions/{thread}/queue", {"message": MESSAGE})
            self.assert_message_retained()
        finally:
            (directory / "release-preparation").touch()
        current = self.wait_update("rolled-back")
        self.assertEqual(current["payload"], first["payload"])
        self.assert_message_retained()

    # Counterexample 2 (QuiescentSnapshot = TRUE in the durability configuration):
    #   ... SupervisorCommits -> CandidateActivates -> AdmitCandidate -> Complete ->
    #   CommitTimeout -> SourceLeaves -> SupervisorRollsBack.
    # The supervisor records "committed" (:1957) and the candidate reopens
    # admission inside activate_committed (:1031 -> :1010) before it writes
    # "committed" back (:1505). When that reply misses the 20 second deadline
    # (:1980-1996) the supervisor terminates the candidate and restores the
    # snapshot, discarding what the candidate acknowledged. Admission must stay
    # closed until the supervisor has accepted the acknowledgement, which needs
    # a third message on the commit channel; left to the contract owner.
    @unittest.expectedFailure
    def test_write_acknowledged_by_committed_candidate_survives_commit_deadline(self):
        first, record, thread, _, base = self.prepare_requested_update()
        staged = self.stage_candidate(base, ACKNOWLEDGEMENT_BARRIER)
        directory = runtime.runtime_directory(self.database)
        runtime.control(record, "activate-update", request_id="commit-deadline", payload=staged["pending"])
        self.wait(lambda: (directory / "candidate-admitting").exists(), timeout=30)
        self.assertEqual(runtime.read_json(directory / "update.json")["phase"], "committed")
        self.assertTrue(runtime.control(record, "transfer-admission")["paused"], "the source backend is closed")
        self.api(first["url"], f"api/browser/sessions/{thread}/queue", {"message": MESSAGE})
        self.assert_message_retained()
        current = self.wait_update("rolled-back")
        self.assertEqual(current["payload"], first["payload"])
        self.assert_message_retained()

    # Counterexample 3 (QuiescentSnapshot and AdmitAfterCommitAck = TRUE, one crash):
    #   StartHandover -> SupervisorStartsCandidate -> CandidatePrepared ->
    #   CrashSource -> SupervisorRespawns -> AdmitSource -> Complete ->
    #   StopAndQuit -> Bootstrap.
    # A coordinator that dies after the candidate reported "prepared" is
    # restarted by the supervisor (:1887-1892, :2015-2050, :1853-1879). Its
    # startup settles only "accepted" and "draining" records (:937-947), so
    # update.json stays "trial" while the coordinator serves indefinitely. The
    # next bootstrap restores the snapshot for a "trial" record
    # (runtime_update.py:219-221), discarding everything acknowledged since. The
    # restored projection also names the transport that Stop retired, so the
    # relaunch itself fails ("saved coordinator projection does not match the
    # surviving transport", coordinator_projection.py:438-442). The test holds
    # the coordinator at :1263 to place the kill; unassisted, the exposed
    # interval is the flush, freeze and clone before commit_candidate.
    @unittest.expectedFailure
    def test_write_acknowledged_after_coordinator_restart_survives_next_bootstrap(self):
        source = self.resources / "backend/agent_coord/desktop_runtime.py"
        source.write_text(source.read_text() + SOURCE_PREPARED_BARRIER)
        first, record, thread, staged, _ = self.prepare_requested_update()
        directory = runtime.runtime_directory(self.database)
        runtime.control(record, "activate-update", request_id="coordinator-crash", payload=staged["pending"])
        self.wait(lambda: (directory / "candidate-prepared").exists(), timeout=30)
        os.kill(first["pid"], signal.SIGKILL)

        def restarted():
            try:
                current = runtime.discover(self.database, timeout=1)
                status = runtime.control(current, "status", timeout=1) if current else None
            except (OSError, RuntimeError):
                return None
            return (current, status) if status and status["instance"] != first["instance"] and not status["paused"] else None
        current, status = self.wait(restarted, timeout=30)
        self.assertEqual(status["payload"], first["payload"])
        self.assertEqual(status["update"]["phase"], "trial")
        self.api(status["url"], f"api/browser/sessions/{thread}/queue", {"message": MESSAGE})
        self.assert_message_retained()
        runtime.control(current, "stop")
        self.wait(lambda: runtime.owner_available(directory), timeout=25)
        self.assertEqual(self.queued_messages(), [MESSAGE])
        relaunch = self.bootstrap()
        self.assertEqual(self.queued_messages(), [MESSAGE])
        self.assertEqual(relaunch.returncode, 0, relaunch.stderr)

if __name__ == "__main__":
    unittest.main()
