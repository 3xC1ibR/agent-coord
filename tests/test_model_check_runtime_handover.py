"""Regression tests for counterexamples found by specs/tla/RuntimeHandover.tla.

Each test replays one model-checker trace against real runtime processes and
asserts the violated invariant, NoAcknowledgedWriteLost: a queued message the
runtime acknowledged must survive whatever the update does next. The barriers place writes and
failures on either side of the durable ownership decision.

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
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugins/agent-coord/scripts"))
sys.path.insert(0, str(ROOT / "tests"))
from agent_coord import desktop_runtime as runtime
import test_desktop_runtime as fixtures

PREPARATION_BARRIER = '''
_write_before_warm = os.write
def write_with_warm_barrier(fd, data):
    if data == b"warm\\n":
        directory = Path(BARRIER_DIRECTORY)
        (directory / "preload-entered").touch()
        while not (directory / "release-preload").exists():
            time.sleep(.01)
    return _write_before_warm(fd, data)
os.write = write_with_warm_barrier

_serve_before_preparation_barrier = Runtime.serve
def _serve_with_preparation_barrier(self):
    if self.commit_fd is not None:
        from contextlib import closing
        with closing(sqlite3.connect(self.database)) as db:
            db.execute("CREATE TABLE trial_migration (id INTEGER)")
        atomic_json(self.directory / "schema.json", {"schema": 999, "fingerprint": "trial"})
        (self.directory / "preparation-entered").touch()
        while not (self.directory / "release-preparation").exists():
            time.sleep(.01)
        raise RuntimeError("injected candidate preparation failure")
    return _serve_before_preparation_barrier(self)
Runtime.serve = _serve_with_preparation_barrier
'''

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

ACKNOWLEDGEMENT_BARRIER = '''
_activate_before_acknowledgement_barrier = Runtime.activate_committed
def _activate_with_acknowledgement_barrier(self):
    _activate_before_acknowledgement_barrier(self)
    (self.directory / "candidate-admitting").write_text(str(os.getpid()))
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

    def stage_candidate(self, base, patch, *, schema=None):
        """Stage a candidate carrying the specified process fault or barrier."""
        candidate = self.root / "ModelCandidate/Contents/Resources"
        shutil.copytree(base, candidate)
        source = candidate / "backend/agent_coord/desktop_runtime.py"
        contents = source.read_text()
        if schema is not None:
            contents = contents.replace(f"SCHEMA_VERSION = {runtime.SCHEMA_VERSION}", f"SCHEMA_VERSION = {schema}")
        source.write_text(contents + patch)
        metadata = json.loads((candidate / "backend.json").read_text())
        if schema is not None:
            metadata["runtime_schema_max"] = schema
        metadata["runtime_version"] = "3+3"
        (candidate / "backend.json").write_text(json.dumps(metadata))
        return self.launch(candidate)

    def bootstrap(self, resources=None):
        resources = resources or self.resources
        return subprocess.run([sys.executable, "-B", str(resources / "backend.py"), "--runtime-bootstrap",
                               "--resources", str(resources), "--db", str(self.database)],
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

    def test_preload_reply_timeout_preserves_source_and_allows_retry(self):
        source = self.resources / "backend/agent_coord/desktop_runtime.py"
        source.write_text(source.read_text() + """
_call = Runtime._supervisor_call
def expire_first_preload(self, message, timeout=35.0):
    marker = self.directory / "expire-preload"
    if message.get("op") == "warm_candidate" and not marker.exists():
        marker.touch()
        timeout = 0  # The real request goes onto the pipe; its response arrives late.
    return _call(self, message, timeout)
Runtime._supervisor_call = expire_first_preload
""")
        first, record, thread, staged, base = self.prepare_requested_update()
        runtime.control(record, "activate-update", request_id="preload-timeout", payload=staged["pending"])
        failed = self.wait_update("failed")
        self.assertEqual(failed["pid"], first["pid"])
        self.assertIn("timed out", failed["update"]["error"])
        self.api(first["url"], f"api/browser/sessions/{thread}/queue", {"message": MESSAGE})
        staged = self.stage_candidate(base, "")
        runtime.control(record, "activate-update", request_id="retry-preload", payload=staged["pending"])
        self.assertEqual(self.wait_update("committed")["payload"], staged["pending"])
        self.assert_message_retained()
        # The supervisor outlives the handover on the payload that started it;
        # payload retention reads this pointer to keep that payload.
        supervisor_record = runtime.runtime_directory(self.database) / "supervisor.json"
        adopted = self.wait(lambda: (lambda record: record if record.get("payload") == staged["pending"] else None)(
            runtime.read_json(supervisor_record)))
        self.assertEqual(adopted["supervisor_payload"], first["payload"])
        self.assertNotEqual(adopted["supervisor_payload"], adopted["payload"])

    def test_broken_preload_pipe_keeps_source_admitting(self):
        first, record, thread, staged, _ = self.prepare_requested_update()
        directory = runtime.runtime_directory(self.database)
        os.kill(runtime.read_json(directory / "supervisor.json")["pid"], signal.SIGKILL)
        runtime.control(record, "activate-update", request_id="supervisor-exited", payload=staged["pending"])
        failed = self.wait_update("failed")
        self.assertEqual(failed["pid"], first["pid"])
        self.assertFalse(failed["paused"])
        self.api(first["url"], f"api/browser/sessions/{thread}/queue", {"message": MESSAGE})
        self.assert_message_retained()

    def test_candidate_import_failure_keeps_source_admitting(self):
        first, record, thread, _, base = self.prepare_requested_update()
        staged = self.stage_candidate(base, """
if __name__ == "agent_coord.desktop_runtime" and "--runtime-serve" not in sys.argv and "RIBBON_RUNTIME_FROZEN_PROJECTION" in os.environ:
    raise RuntimeError("injected preload import failure")
""")
        runtime.control(record, "activate-update", request_id="failed-import", payload=staged["pending"])
        failed = self.wait_update("failed")
        self.assertEqual(failed["pid"], first["pid"])
        self.assertFalse(failed["paused"])
        self.assertFalse(failed["update"].get("backup"))
        self.assertIn("failed to load", failed["update"]["error"])
        self.api(first["url"], f"api/browser/sessions/{thread}/queue", {"message": MESSAGE})
        self.assert_message_retained()

    def assert_committed_stop(self, patch, *, write_on_candidate):
        first, record, thread, _, base = self.prepare_requested_update()
        staged = self.stage_candidate(base, patch, schema=runtime.SCHEMA_VERSION + 1)
        directory = runtime.runtime_directory(self.database)
        if not write_on_candidate:
            self.api(first["url"], f"api/browser/sessions/{thread}/queue", {"message": MESSAGE})
        runtime.control(record, "activate-update", request_id="stop-after-commit", payload=staged["pending"])
        self.wait(lambda: (directory / "activation-barrier").exists(), timeout=30)
        self.assertEqual(runtime.read_json(directory / "update.json")["phase"], "committed")
        if write_on_candidate:
            self.api(first["url"], f"api/browser/sessions/{thread}/queue", {"message": MESSAGE})
        schema = runtime.read_json(directory / "schema.json")
        self.assertEqual(schema["schema"], runtime.SCHEMA_VERSION + 1)
        target = Path(staged["pending"])
        stop = subprocess.run([sys.executable, "-B", str(target / "backend.py"),
                               "--db", str(self.database), "--runtime-command", "stop"],
                              env=self.env, text=True, capture_output=True, timeout=25)
        self.assertEqual(stop.returncode, 0, stop.stderr)
        self.assertEqual(json.loads(stop.stdout)["status"], "stopped")
        self.assertTrue(runtime.owner_available(directory))
        self.assertFalse((directory / "provider-transport/owner.json").exists())
        self.assertEqual(runtime.read_json(directory / "update.json")["phase"], "committed")
        self.assertEqual(runtime.read_json(directory / "schema.json"), schema)
        self.assert_message_retained()
        relaunch = self.bootstrap(target)
        self.assertEqual(relaunch.returncode, 0, relaunch.stderr)
        self.assertEqual(json.loads(relaunch.stdout)["payload"], staged["pending"])
        self.assert_message_retained()

    def test_stop_after_commit_before_activation_stops_the_runtime(self):
        self.assert_committed_stop("""
_activation = Runtime.activate_committed
def stop_before_activation(self):
    (self.directory / "activation-barrier").touch()
    while not (self.directory / "update-cancellation.json").exists() and not self.stopping.is_set():
        time.sleep(.01)
    _activation(self)
Runtime.activate_committed = stop_before_activation
""", write_on_candidate=False)

    def test_stop_after_candidate_write_preserves_committed_database(self):
        self.assert_committed_stop(ACKNOWLEDGEMENT_BARRIER.replace("candidate-admitting", "activation-barrier"),
                                   write_on_candidate=True)

    def test_stop_at_retiring_source_after_activation_receipt(self):
        source = self.resources / "backend/agent_coord/desktop_runtime.py"
        source.write_text(source.read_text() + """
_call = Runtime._supervisor_call
def hold_retiring_source(self, message, timeout=35.0):
    result = _call(self, message, timeout)
    if message.get("op") == "commit_candidate" and result.get("ok"):
        (self.directory / "commit-acknowledged").touch()
        while not self.stopping.is_set():
            time.sleep(.01)
    return result
Runtime._supervisor_call = hold_retiring_source
""")
        first, source_record, thread, staged, _ = self.prepare_requested_update()
        directory = runtime.runtime_directory(self.database)
        runtime.control(source_record, "activate-update", request_id="retiring-source", payload=staged["pending"])
        self.wait(lambda: (directory / "commit-acknowledged").exists(), timeout=30)
        self.api(first["url"], f"api/browser/sessions/{thread}/queue", {"message": MESSAGE})
        # A caller that already resolved the source can still deliver an authenticated Stop.
        runtime.control(source_record, "stop")
        self.wait(lambda: runtime.owner_available(directory), timeout=20)
        self.assertFalse((directory / "provider-transport/owner.json").exists())
        self.assertEqual(runtime.read_json(directory / "stop-proof.json")["instance"], source_record["instance"])
        self.assertEqual(runtime.read_json(directory / "update.json")["phase"], "committed")
        self.assert_message_retained()

    def test_write_acknowledged_during_candidate_preparation_survives_failed_candidate(self):
        first, record, thread, _, base = self.prepare_requested_update()
        directory = runtime.runtime_directory(self.database)
        staged = self.stage_candidate(base, PREPARATION_BARRIER.replace("BARRIER_DIRECTORY", repr(str(directory))))
        runtime.control(record, "activate-update", request_id="preparation-failure", payload=staged["pending"])
        self.wait(lambda: (directory / "preload-entered").exists(), timeout=20)
        try:
            self.api(first["url"], f"api/browser/sessions/{thread}/queue", {"message": MESSAGE})
            self.assert_message_retained()
        finally:
            (directory / "release-preload").touch()
        self.wait(lambda: (directory / "preparation-entered").exists(), timeout=20)
        try:
            self.assertTrue(runtime.control(record, "transfer-admission")["paused"])
            rejected = runtime.control(record, "client-request", request={})
            self.assertIn("pausing new coordination requests", rejected["failure"]["message"])
            with closing(sqlite3.connect(self.database)) as db:
                self.assertIsNotNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='trial_migration'").fetchone())
        finally:
            (directory / "release-preparation").touch()
        current = self.wait_update("rolled-back")
        self.assertEqual(current["payload"], first["payload"])
        with closing(sqlite3.connect(self.database)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='trial_migration'").fetchone())
        self.assertEqual(runtime.read_json(directory / "schema.json")["schema"], runtime.SCHEMA_VERSION)
        self.assert_message_retained()

    def test_failed_projection_load_undoes_trial_migration_and_preserves_source_queue(self):
        first, record, thread, _, base = self.prepare_requested_update()
        staged = self.stage_candidate(base, """
from .coordinator_projection import CoordinatorProjection

def fail_projection_load(self):
    with self.store._connection() as db:
        db.execute("CREATE TABLE failed_projection_migration (id INTEGER)")
    directory = runtime_directory(self.store.database_path)
    atomic_json(directory / "schema.json", {"schema": 999, "fingerprint": "failed-migration"})
    (directory / "projection-load-failed").touch()
    raise RuntimeError("injected projection load failure")
CoordinatorProjection.load = fail_projection_load
""")
        directory = runtime.runtime_directory(self.database)
        previous_schema = runtime.read_json(directory / "schema.json")
        self.api(first["url"], f"api/browser/sessions/{thread}/queue", {"message": MESSAGE})
        runtime.control(record, "activate-update", request_id="projection-load-failure", payload=staged["pending"])
        current = self.wait_update("rolled-back")
        self.assertTrue((directory / "projection-load-failed").exists())
        self.assertEqual(current["payload"], first["payload"])
        self.assertEqual(runtime.read_json(directory / "schema.json"), previous_schema)
        with closing(sqlite3.connect(self.database)) as db:
            self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='failed_projection_migration'").fetchone())
        self.assert_message_retained()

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
        # The candidate is serving through the edge but has withheld its pipe
        # reply. Wait for the supervisor to retire it and recover the target.
        current = self.wait_update("committed")
        self.assertEqual(current["payload"], staged["pending"])
        self.assertNotEqual(current["pid"], int((directory / "candidate-admitting").read_text()))
        self.assertFalse(current["paused"])
        self.assert_message_retained()

    def use_retained_supervisor(self, patch=""):
        source = self.resources / "backend/agent_coord/desktop_runtime.py"
        frozen = (ROOT / "tests/fixtures/supervisor_d2c7734.py").read_text()
        source.write_text(source.read_text() + '\nif "--runtime-supervise" in sys.argv:\n'
                          + textwrap.indent(frozen + patch, "    "))

    def test_retained_supervisor_adopts_candidate_before_admission(self):
        self.use_retained_supervisor("""
_publish = atomic_json
def hold_adoption(path, value):
    if path.name == "supervisor.json" and path.exists():
        (path.parent / "adoption-pending").touch()
        while not (path.parent / "release-adoption").exists():
            time.sleep(.01)
    _publish(path, value)
atomic_json = hold_adoption
""")
        first, record, thread, _, base = self.prepare_requested_update()
        staged = self.stage_candidate(base, """
_read = read_json
def observe_adoption(path):
    value = _read(path)
    if "--commit-ack-fd" in sys.argv and path.name == "supervisor.json":
        (path.parent / "waiting-for-adoption").touch()
    return value
read_json = observe_adoption
""")
        directory = runtime.runtime_directory(self.database)
        self.assertNotIn("candidate_preload", runtime.read_json(directory / "supervisor.json"))
        self.api(first["url"], f"api/browser/sessions/{thread}/queue", {"message": MESSAGE})
        runtime.control(record, "activate-update", request_id="legacy-adoption", payload=staged["pending"])
        try:
            self.wait(lambda: (directory / "adoption-pending").exists() and
                      (directory / "waiting-for-adoption").exists(), timeout=30)
            self.assertEqual(runtime.read_json(directory / "edge-route.json")["state"], "cutover")
        finally:
            (directory / "release-adoption").touch()
        self.assertEqual(self.wait_update("committed")["payload"], staged["pending"])
        self.assert_message_retained()

    def test_source_respawned_by_retained_supervisor_settles_trial(self):
        self.use_retained_supervisor()
        self.assert_restart_preserves_queue()

    def test_write_acknowledged_after_coordinator_restart_survives_next_bootstrap(self):
        self.assert_restart_preserves_queue()

    def assert_restart_preserves_queue(self):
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
        self.assertEqual(status["update"]["phase"], "rolled-back")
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
