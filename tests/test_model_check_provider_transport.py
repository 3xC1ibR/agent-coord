"""Regressions for counterexamples found by model checking specs/tla/ProviderTransport.tla.

Each test replays one counterexample trace against the real coordinator
projection or transport owner. The configuration that produces the trace is
named in the test's docstring.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

from test_coordinator_projection import ProjectionCodex
from agent_coord.codex_app_server import BrowserSessions
from agent_coord.coordinator_projection import CoordinatorProjection
from agent_coord.provider_transport import Owner, TransportError
from agent_coord.store import CoordinationStore


class ScriptedOwner:
    """Transport client double whose command and outcome replies follow a script."""

    record = {"instance": "model-check-transport", "pid": 123}
    epoch = 1

    def __init__(self):
        self.receipts = {}
        self.delivered = []
        self.unreachable = set()
        self.outcome_entered = threading.Event()
        self.outcome_released = threading.Event()
        self.outcome_released.set()

    def call(self, action, **values):
        if action == "status":
            return {"channels": [{"channel": "codex", "pid": 123, "state": "running"}]}
        if action == "events":
            return {"events": []}
        if action == "outcome":
            self.outcome_entered.set()
            if not self.outcome_released.wait(10):
                raise AssertionError("The scripted outcome query was never released.")
            return self.receipts.get(values["command_id"], {"outcome": "absent", "result": None})
        if action != "command":
            return {}
        identity = values["command_id"]
        method = json.loads(values["value"]["data"]).get("method")
        if method in self.unreachable:
            raise TransportError("Provider transport outcome unavailable; do not retry delivery blindly.")
        if identity not in self.receipts:
            self.delivered.append(method)
            self.receipts[identity] = {"outcome": "written", "result": {"bytes": len(values["value"]["data"])}}
        return self.receipts[identity]


class RecoveryPassTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = CoordinationStore(Path(self.temporary.name) / "state.sqlite3")
        self.sessions = BrowserSessions(self.store, self.temporary.name, rpc_factory=ProjectionCodex)
        self.addCleanup(self.sessions.close)
        self.client = ScriptedOwner()
        self.projection = CoordinatorProjection(self.sessions, self.client)
        self.sessions.projection = self.projection
        self.store.provider_projection = self.projection
        self.projection.attach("codex", 123, lambda _: None, provider="codex")

    def pending_methods(self):
        with self.store.reading(), self.store._connection() as db:
            return sorted(json.loads(json.loads(row[0])["data"])["method"] for row in db.execute(
                "SELECT value_json FROM coordinator_commands WHERE outcome='pending'"))

    def worker_iteration(self):
        # The reconciliation step of CoordinatorProjection._run.
        if self.projection.delivery_error:
            self.projection.recover_commands()

    def test_delivery_failing_during_a_recovery_pass_is_still_reconciled(self):
        """ProviderTransport.discarded-failure.cfg, property EventuallyReconciled.

        A recovery pass reads its pending rows once. A command registered after
        that read whose delivery fails before the pass ends raised the failure
        flag, and the end of the pass cleared it. The command then stayed
        pending in a running coordinator and was sent only at the next
        unrelated delivery failure or coordinator restart.
        """
        self.client.unreachable = {"first", "second"}
        with self.assertRaises(TransportError):
            self.projection.write("codex", {"id": 1, "method": "first", "params": {}})
        self.assertEqual(self.pending_methods(), ["first"])
        self.assertIsNotNone(self.projection.delivery_error)

        # The worker's pass has read its pending rows and is querying the
        # retained outcome of the first command.
        self.client.unreachable = {"second"}
        self.client.outcome_released.clear()
        self.client.outcome_entered.clear()
        recovery = threading.Thread(target=self.projection.recover_commands)
        recovery.start()
        self.addCleanup(recovery.join, 10)
        self.addCleanup(self.client.outcome_released.set)
        self.assertTrue(self.client.outcome_entered.wait(10))

        # Another thread registers a command; its request never reaches the owner.
        with self.assertRaises(TransportError):
            self.projection.write("codex", {"id": 2, "method": "second", "params": {}})

        self.client.outcome_released.set()
        recovery.join(10)
        self.assertFalse(recovery.is_alive())
        self.assertEqual(self.pending_methods(), ["second"])

        # The transport is reachable again. The next worker iteration must
        # reconcile the command instead of leaving it for a later restart.
        self.client.unreachable = set()
        self.worker_iteration()
        self.assertEqual(self.pending_methods(), [])
        self.assertEqual(self.client.delivered, ["first", "second"])
        self.worker_iteration()
        self.assertIsNone(self.projection.delivery_error)


class ReceiptRowidTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.owner = Owner(self.directory.name)
        self.claim = self.owner.dispatch({"action": "claim", "expected_epoch": 0, "coordinator": "first"})

    def tearDown(self):
        self.owner.journal.stop_waits()
        for process in list(self.owner.processes.values()):
            if process.returncode is None:
                self.owner._close_process(process)
        for reader in self.owner.readers:
            reader.join(timeout=5)
        for process in self.owner.processes.values():
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
        self.owner.journal.close()
        self.directory.cleanup()

    def command(self, identity, operation, value):
        return self.owner.dispatch({"action": "command", "command_id": identity, "channel": "provider",
                                    "operation": operation, "value": value, **self.claim})

    def retire(self, up_to_rowid):
        return self.owner.dispatch({"action": "retire_receipts", "up_to_rowid": up_to_rowid,
                                    "retain_count": 0, "exclude_command_ids": [], **self.claim})

    def test_retired_newest_receipt_does_not_lend_its_rowid_to_a_later_command(self):
        """ProviderTransport.reused-rowid.cfg, invariants RetainedUntilReconciled and AtMostOnce.

        retire_receipts trusts that a command at or below up_to_rowid was
        accepted before the coordinator read its pending identities. With
        retain_count=0 the newest receipt is retired and SQLite assigned its
        rowid to the next command, so a cutoff observed earlier covered a
        command accepted later and retired a receipt the coordinator still
        needed. The reconciling redelivery then wrote the frame twice.
        """
        self.command("open", "open", {"args": [sys.executable, "-u", "-c",
            "import sys\nfor line in sys.stdin: print(line.rstrip(), flush=True)"], "env": dict(os.environ)})
        self.command("first", "write", {"data": "first\n"})
        self.assertEqual(self.retire(self.owner.journal.max_receipt_rowid)["retired"], 1)

        # maintain_receipts: the high-water mark is observed, then the pending
        # identities are read (none), then retirement is requested.
        cutoff = self.owner.dispatch({"action": "status"})["retention"]["max_receipt_rowid"]
        excluded = []

        # A command registered after that read is accepted and written.
        later = self.command("later", "write", {"data": "later\n"})
        self.assertEqual(later["outcome"], "written")
        self.owner.dispatch({"action": "retire_receipts", "up_to_rowid": cutoff, "retain_count": 0,
                             "exclude_command_ids": excluded, **self.claim})

        # Its acknowledgement was lost, so the coordinator reconciles it.
        outcome = self.owner.dispatch({"action": "outcome", "command_id": "later", **self.claim})
        self.assertEqual(outcome["outcome"], "written")
        self.assertEqual(self.command("later", "write", {"data": "later\n"}), later)
        deadline = time.monotonic() + 5
        while len(self.owner.journal.events(0)) < 2 and time.monotonic() < deadline:
            time.sleep(.01)
        time.sleep(.2)
        self.assertEqual([event["data"] for event in self.owner.journal.events(0)], ["first\n", "later\n"])


if __name__ == "__main__":
    unittest.main()
