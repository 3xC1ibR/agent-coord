"""CoordinatorProjection Stage 2/3 contracts: 5-provider attach/EOF/stderr, lock separation, and zero delta writes."""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
import copy
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import urllib.request
import zlib

from test_codex_app_server import FakeCodex
from agent_coord.codex_app_server import BrowserSessions
from agent_coord.coordinator_projection import CoordinatorProjection, pack, unpack
from agent_coord.history_persistence import read_history
from agent_coord.provider_transport import ProviderCommandRejected, ProviderLaunchRejected, TransportError
from agent_coord.store import CoordinationError, CoordinationStore
from agent_coord.transcript_store import JournalBusy, _journal_file_frames


class ProjectionCodex(FakeCodex):
    def __init__(self, *args):
        super().__init__(*args)
        self.next_id, self.ready = 0, True

    def _message(self, message):
        self.callback(message)


class TransportClient:
    record = {"instance": "test-transport", "pid": 123}
    epoch = 1

    def __init__(self):
        self.commands = []

    def call(self, action, **values):
        self.commands.append((action, values))
        return {"outcome": "written", "result": {}}

    def command(self, *args, **kwargs):
        return {"closed": True}


class ProviderOwner(TransportClient):
    """Owner double that launches channels and answers Codex initialization."""

    pid = 456

    def __init__(self, projection, channels):
        super().__init__()
        self.projection, self.channels = projection, dict(channels)
        self.opened, self.closed = [], []

    def call(self, action, **values):
        if action == "status":
            return {"channels": [{"channel": name, "pid": 123, "state": state}
                                 for name, state in self.channels.items()]}
        if action == "events":
            return {"events": []}
        if action != "command":
            return super().call(action, **values)
        channel, operation, value = values["channel"], values["operation"], values["value"]
        if operation == "open":
            self.opened.append(channel)
            self.channels[channel] = "running"
            return {"outcome": "written", "result": {"pid": self.pid, "attached": False}}
        if operation == "close":
            self.closed.append(channel)
            self.channels[channel] = "closed"
            return {"outcome": "written", "result": {"closed": True}}
        message = json.loads(value["data"])
        if message.get("method") == "initialize":
            response = {"sequence": self.projection.cursor + 1, "channel": channel, "stream": "stdout",
                        "data": json.dumps({"id": message["id"], "result": {}})}
            threading.Thread(target=self.projection.project, args=(response,), daemon=True).start()
        return {"outcome": "written", "result": {"bytes": len(value["data"])}}

    def command(self, channel, operation, value, **_):
        return self.call("command", channel=channel, operation=operation, value=value)["result"]


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.store = CoordinationStore(Path(self.temporary.name) / "state.sqlite3")
        self.sessions = BrowserSessions(self.store, self.temporary.name, rpc_factory=ProjectionCodex)
        self.addCleanup(self.sessions.close)
        self.identity = self.sessions.create({})["session"]["thread_id"]
        self.sessions.send(self.identity, {"message": "Initial work"})
        self.assertTrue(self.sessions.persistence.flush())
        self.client = TransportClient()
        self.projection = CoordinatorProjection(self.sessions, self.client)
        self.sessions.projection = self.projection
        self.store.provider_projection = self.projection
        self.projection.attach("codex", 123, self.sessions._event, provider="codex")
        self.turn_id = self.sessions.active[self.identity]

    def kept_evidence(self, item_id):
        """The output kept on evidence lines of the conversation's journals, in order."""
        transcripts = self.store.transcripts
        return "".join(entry["text"] for path in transcripts._journal_files(self.identity)
                       for entry in _journal_file_frames(path)
                       if entry.get("journalEvidence") and entry.get("item") == item_id)

    def event(self, sequence, method, **params):
        return {"sequence": sequence, "channel": "codex", "stream": "stdout",
                "data": json.dumps({"method": method, "params": {
                    "threadId": self.identity, "turnId": self.turn_id, **params}})}

    def saved_conversation(self):
        identity = "saved-conversation"
        self.store.register(session_id=identity, client="codex", cwd=self.temporary.name, name="Saved")
        history = {"id": identity, "turns": [{"id": "old", "status": "completed",
                    "items": [{"type": "agentMessage", "id": "message", "text": "Saved answer"}]}]}
        with self.store._connection() as db:
            db.execute("""INSERT INTO browser_sessions(thread_id,cwd,name,created_at,updated_at)
                VALUES(?,?,?,1,1)""", (identity, self.temporary.name, "Saved"))
        self.store.transcripts.save_turns(identity, history)
        return identity

    def test_codec_preserves_integer_indices_tuples_and_sets(self):
        value = {
            "blocks": {"thread": {0: {"id": "item"}}},
            "requests": {("thread", ("turn", 1)): ["pending"]},
            "confirmed": {("thread", "item")},
            "empty": set(),
        }
        self.assertEqual(unpack(json.loads(json.dumps(pack(value)))), value)
        with self.assertRaises(TypeError):
            pack(object())

    def test_batched_checkpoint_matches_original_encoding_across_map_boundaries(self):
        from agent_coord.coordinator_projection import _checkpoint_json
        for size in (0, 64, 65, 128, 129):
            with self.subTest(size=size):
                entries = {("thread", index): {index: ["雪", None, True, {index}]} for index in range(size)}
                state = {"browser": {"requests": entries}, "claude": {"blocks": entries},
                         "channels": entries, "events": [], "sequence": 4}
                if size:
                    entries[("thread", size - 1)] = "x" * 16384
                references = []
                def reference(text):
                    references.append(text)
                    return ["digest"]
                expected = json.dumps(pack(state, reference), separators=(",", ":")).encode()
                references.clear()
                self.assertEqual(_checkpoint_json(state, reference), expected)
                self.assertEqual(references, ["x" * 16384] * (3 if size else 0))

    def test_projection_lock_is_distinct_from_sessions_lock_and_encodes_outside_sessions_lock(self):
        self.assertIsNot(self.projection.projection_lock, self.sessions.lock)
        observed_locked = []
        real_compress = zlib.compress

        def check_lock_during_compress(data, *args, **kwargs):
            # Another thread must be able to acquire sessions.lock while projection compresses state.
            with ThreadPoolExecutor(max_workers=1) as pool:
                can_acquire = pool.submit(lambda: self.sessions.lock.acquire(timeout=0.5)).result(timeout=1.0)
                if can_acquire:
                    pool.submit(self.sessions.lock.release)
            observed_locked.append(can_acquire)
            return real_compress(data, *args, **kwargs)

        with patch("agent_coord.coordinator_projection.zlib.compress", side_effect=check_lock_during_compress):
            self.projection.checkpoint()
        self.assertEqual(observed_locked, [True])

    def test_checkpoint_copies_each_scalar_collection_and_keeps_nested_requests_isolated(self):
        from agent_coord.coordinator_projection import _SCALAR_COLLECTIONS
        identity = self.identity
        self.sessions.requests["pending"] = {"params": {"threadId": identity, "items": [1]}}
        self.sessions.execution.turn_waits[identity] = {
            "turn_id": self.turn_id, "waiting_since": None, "wait_seconds": 3.0}
        snapshot = self.projection.state(durable=True)
        for name in _SCALAR_COLLECTIONS:
            original = getattr(self.sessions, name)
            self.assertIsNot(snapshot["browser"][name], original)
            self.assertEqual(snapshot["browser"][name], original)
        self.sessions.requests["pending"]["params"]["items"].append(2)
        self.sessions.execution.turn_waits[identity]["wait_seconds"] = 4.0
        self.sessions.requests.pop("pending")
        self.assertEqual(snapshot["browser"]["requests"]["pending"]["params"]["items"], [1])
        self.assertEqual(snapshot["turn_waits"][identity]["wait_seconds"], 3.0)
        self.assertEqual(unpack(json.loads(json.dumps(pack(snapshot)))), snapshot)

    def test_permission_observation_during_checkpoint(self):
        execution = self.sessions.execution
        record = {"client": "codex", "permission_mode": "workspace-write", "permission_mode_effective": "read-only"}
        copying = threading.Event()
        attempted = threading.Event()
        lock = self.sessions.lock

        class SessionLock:
            def __enter__(self):
                if not lock.acquire(blocking=False):
                    if threading.current_thread() is writer_thread:
                        attempted.set()
                    if not lock.acquire(timeout=3):
                        raise AssertionError("Session lock did not become available")

            def __exit__(self, *args):
                lock.release()

        class Observation(dict):
            def __deepcopy__(self, memo):
                # The real permissions iterator is live. Resume once the writer
                # encounters the held lock or completes an unprotected insert.
                copying.set()
                if not attempted.wait(3):
                    raise AssertionError("Permission writer did not reach the snapshot")
                return copy.deepcopy(dict(self), memo)

        def observe():
            self.assertTrue(copying.wait(3))
            execution.observe_permissions("second", record)
            attempted.set()

        execution.permissions[self.identity] = Observation(execution.permissions[self.identity])
        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(self.sessions, "lock", SessionLock()):
            writer_thread = pool.submit(threading.current_thread).result(timeout=3)
            writer = pool.submit(observe)
            self.projection.checkpoint()
            writer.result(timeout=3)

        def saved():
            with self.store.reading(), self.store._connection() as db:
                encoded = db.execute("SELECT state FROM coordinator_projection").fetchone()[0]
            return unpack(json.loads(zlib.decompress(encoded)))

        first = saved()
        self.assertNotIn("second", first["permissions"])
        self.assertNotIn("second", first["browser"]["permission_effective"])
        self.projection.checkpoint()
        second = saved()
        self.assertEqual(second["permissions"]["second"]["selected_mode"], "workspace-write")
        self.assertEqual(second["permissions"]["second"]["effective_mode"], "read-only")
        self.assertEqual(second["browser"]["permission_effective"]["second"], "read-only")
        self.projection.restore(first)
        self.assertNotIn("second", execution.permissions)
        self.assertNotIn("second", self.sessions.permission_effective)
        self.projection.restore(second)
        self.assertEqual(execution.permissions["second"], second["permissions"]["second"])
        self.assertEqual(self.sessions.permission_effective["second"], "read-only")

    def test_failed_approval_projection_preserves_independent_permission_observation(self):
        execution = self.sessions.execution
        event = self.event(1, "item/commandExecution/requestApproval")
        event["data"] = json.dumps({**json.loads(event["data"]), "id": 17})
        prior_waits = copy.deepcopy(execution.turn_waits)
        record = {"client": "codex", "permission_mode": "workspace-write", "permission_mode_effective": "read-only"}

        def fail_save(db, encoded, cursor):
            self.assertTrue(self.sessions.requests)
            self.assertIsNotNone(execution.turn_waits[self.identity]["waiting_since"])
            pool.submit(execution.observe_permissions, self.identity, record).result(timeout=3)
            raise sqlite3.IntegrityError("injected checkpoint failure")

        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(self.projection, "_save", fail_save):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "injected checkpoint failure"):
                self.projection.project(event)
        self.assertEqual(self.projection.cursor, 0)
        self.assertFalse(self.sessions.requests)
        self.assertEqual(execution.turn_waits, prior_waits)
        self.assertEqual(execution.permissions[self.identity]["effective_mode"], "read-only")
        self.assertEqual(self.sessions.permission_effective[self.identity], "read-only")
        self.projection.project(event)
        self.projection.project(event)
        self.assertEqual(len(self.sessions.requests), 1)
        self.assertIsNotNone(execution.turn_waits[self.identity]["waiting_since"])
        evidence = self.store.get_session(self.identity)["execution"]
        self.assertEqual(evidence["state"], "waiting_approval")
        self.assertEqual(evidence["permissions"]["effective_mode"], "read-only")

    def approval_event(self, sequence, native_id):
        event = self.event(sequence, "item/commandExecution/requestApproval")
        return {**event, "data": json.dumps({**json.loads(event["data"]), "id": native_id})}

    def attach_codex_rpc(self):
        from agent_coord.codex_app_server import CodexRPC

        rpc = self.sessions.rpc = CodexRPC(self.store, self.sessions._event)
        rpc.ready, rpc.channel = True, "codex"
        rpc.process = self.projection.attach(rpc.channel, 123, rpc._message, provider="codex")
        self.sessions.retain_transport_on_close = True

    def test_failed_boundary_cannot_reopen_a_written_decline(self):
        self.attach_codex_rpc()
        self.projection.project(self.approval_event(1, 17))
        key, = self.sessions.requests
        since = self.sessions.execution.turn_waits[self.identity]["waiting_since"]
        event = self.event(2, "thread/status/changed", status={"type": "active"})
        delivering, release, settled = threading.Event(), threading.Event(), threading.Event()
        lock = self.projection.projection_lock
        original_call = self.client.call
        snapshot = self.projection.state

        def deliver(action, **values):
            if action == "command":
                delivering.set()
                self.assertTrue(release.wait(3))
            return original_call(action, **values)

        class ProjectionLock:
            def __enter__(self):
                if not lock.acquire(blocking=False):
                    # The answer reached its commit boundary behind this event.
                    settled.set()
                    if not lock.acquire(timeout=3):
                        raise AssertionError("Projection lock did not become available")

            def __exit__(self, *args):
                lock.release()

        def take_snapshot(**kwargs):
            before = snapshot(**kwargs)
            if not release.is_set():
                self.assertIn(key, before["browser"]["requests"])
                release.set()
                # Without serialization the entire answer finishes here.
                self.assertTrue(settled.wait(3))
            return before

        with (ThreadPoolExecutor(max_workers=1) as pool, patch.object(self.client, "call", deliver),
              patch.object(self.store, "clock", return_value=since + 12),
              patch.object(self.projection, "projection_lock", ProjectionLock())):
            answer = pool.submit(self.sessions.answer, self.identity, key, {"decision": "decline"})
            answer.add_done_callback(lambda _: settled.set())
            try:
                self.assertTrue(delivering.wait(3))
                with (patch.object(self.projection, "state", take_snapshot),
                      patch.object(self.projection, "_save", side_effect=sqlite3.IntegrityError("checkpoint failed")),
                      self.assertRaisesRegex(sqlite3.IntegrityError, "checkpoint failed")):
                    self.projection.project(event)
            finally:
                release.set()
            self.assertEqual(answer.result(timeout=3), {})

        self.assertEqual(self.projection.cursor, 1)
        self.assertTrue(self.sessions.persistence.flush())
        execution = self.store.get_session(self.identity)["execution"]
        self.assertEqual((execution["state"], execution["pending_requests"]), ("running", []))
        self.assertEqual((execution["turn_wait_seconds"], execution["turn_waiting_since"]), (12, None))
        with self.store.reading(), self.store._connection() as db:
            self.assertEqual([r[0] for r in db.execute("SELECT outcome FROM coordinator_commands")], ["written"])
        wait = self.sessions.execution.turn_waits[self.identity]
        pending = [request["key"] for request in self.sessions.pending_requests(self.identity)]
        self.assertEqual((pending, wait["wait_seconds"], wait["waiting_since"]), ([], 12, None))
        with self.assertRaisesRegex(CoordinationError, "no longer pending"):
            self.sessions.answer(self.identity, key, {"decision": "accept"})
        self.projection.project(event)
        self.projection.project(event)
        self.projection.recover_commands()
        self.projection.load()
        self.assertFalse(self.sessions.requests)
        self.assertEqual(self.sessions.execution.turn_waits[self.identity], wait)
        self.assertEqual(self.projection.cursor, 2)
        writes = [json.loads(values["value"]["data"]) for action, values in self.client.commands if action == "command"]
        self.assertEqual(writes, [{"id": 17, "result": {"decision": "decline"}}])

    def test_overlapping_approvals_survive_a_failed_resolution_and_one_decline(self):
        self.attach_codex_rpc()
        self.projection.project(self.approval_event(1, 17))
        first, = self.sessions.requests
        since = self.sessions.execution.turn_waits[self.identity]["waiting_since"]
        entered, release = threading.Event(), threading.Event()
        record = self.projection._record_outcome

        def record_outcome(*args, **kwargs):
            # Other events must progress even if the command receipt is delayed.
            entered.set()
            self.assertTrue(release.wait(3))
            return record(*args, **kwargs)

        with (ThreadPoolExecutor(max_workers=1) as pool,
              patch.object(self.projection, "_record_outcome", record_outcome)):
            answer = pool.submit(self.sessions.answer, self.identity, first, {"decision": "decline"})
            try:
                self.assertTrue(entered.wait(3))
                self.projection.project(self.approval_event(2, 18))
                second, = self.sessions.requests.keys() - {first}
                with (patch.object(self.projection, "_save", side_effect=sqlite3.IntegrityError("checkpoint failed")),
                      self.assertRaisesRegex(sqlite3.IntegrityError, "checkpoint failed")):
                    self.projection.project(self.event(3, "serverRequest/resolved", requestId=18))
                self.assertEqual(set(self.sessions.requests), {first, second})
                with self.assertRaisesRegex(CoordinationError, "already being submitted"):
                    self.sessions.answer(self.identity, first, {"decision": "accept"})
            finally:
                release.set()
            answer.result(timeout=3)
        self.assertTrue(self.sessions.persistence.flush())
        execution = self.store.get_session(self.identity)["execution"]
        self.assertEqual(execution["state"], "waiting_approval")
        self.assertEqual([r["request_key"] for r in execution["pending_requests"]], [second])
        self.assertEqual(set(self.sessions.requests), {second})
        self.assertEqual(execution["turn_waiting_since"], since)
        self.assertEqual(self.sessions.execution.turn_waits[self.identity]["waiting_since"], since)
        self.projection.project(self.event(3, "serverRequest/resolved", requestId=18))
        self.assertFalse(self.sessions.requests)
        self.assertIsNone(self.store.get_session(self.identity)["execution"]["turn_waiting_since"])
        self.assertEqual(sum(action == "command" for action, _ in self.client.commands), 1)

    def test_late_decline_does_not_replace_stop_or_a_reused_native_id(self):
        self.attach_codex_rpc()
        self.projection.project(self.approval_event(1, 17))
        first, = self.sessions.requests
        original_call = self.client.call

        def resolve_and_replace(action, **values):
            if action == "command":
                self.projection.project(self.event(2, "serverRequest/resolved", requestId=17))
                self.projection.project(self.approval_event(3, 17))
            return original_call(action, **values)

        with patch.object(self.client, "call", resolve_and_replace):
            self.sessions.answer(self.identity, first, {"decision": "decline"})
        second, = self.sessions.requests
        self.assertNotEqual(first, second)
        self.assertTrue(self.sessions.persistence.flush())
        execution = self.store.get_session(self.identity)["execution"]
        self.assertEqual([r["request_key"] for r in execution["pending_requests"]], [second])

        def stop(action, **values):
            if action == "command":
                self.store.threads.request_stop(self.identity, self.turn_id)
                turn = {"id": self.turn_id, "status": "interrupted", "termination": {"origin": "user"}, "items": []}
                self.projection.project(self.event(4, "turn/completed", turn=turn))
            return original_call(action, **values)

        with patch.object(self.client, "call", stop):
            self.sessions.answer(self.identity, second, {"decision": "decline"})
        self.assertTrue(self.sessions.persistence.flush())
        self.assertFalse(self.sessions.requests)
        self.assertEqual(self.store.get_session(self.identity)["execution"]["state"], "stopped")
        with self.store.reading(), self.store._connection() as db:
            row = db.execute("SELECT state,source,turn_id FROM execution_snapshots WHERE thread_id=?",
                             (self.identity,)).fetchone()
        self.assertEqual(tuple(row), ("stopped", "user_stop", self.turn_id))

    def test_unsuccessful_declines_cannot_settle_an_approval(self):
        self.attach_codex_rpc()
        self.projection.project(self.approval_event(1, 17))
        key, = self.sessions.requests
        before = self.store.get_session(self.identity)["execution"]
        for outcome, error in (("rejected", ProviderCommandRejected), ("uncertain", TransportError)):
            receipt = {"outcome": outcome, "result": {"error": "delivery failed"}}
            with patch.object(self.client, "call", return_value=receipt) as call:
                with self.assertRaises(error):
                    self.sessions.answer(self.identity, key, {"decision": "decline"})
                self.projection.recover_commands()
                call.assert_called_once()
            self.assertTrue(self.sessions.persistence.flush())
            self.assertEqual(set(self.sessions.requests), {key})
            self.assertEqual(self.store.get_session(self.identity)["execution"], before)
        self.assertIn("uncertain", self.projection.delivery_error)

    def test_failed_boundary_preserves_another_turns_wait_settlement(self):
        other = self.sessions.create({})["session"]["thread_id"]
        self.sessions.send(other, {"message": "Separate turn"})
        self.assertTrue(self.sessions.persistence.flush())
        execution = self.sessions.execution
        # Two restored waits whose requests did not survive the handover.
        # The event settles one without changing the active turn or request
        # map. The independent heartbeat path settles the other.
        since = self.store.clock() - 15
        with self.sessions.lock:
            for tid in (self.identity, other):
                execution.turn_waits[tid] = {"turn_id": self.sessions.active[tid], "wait_seconds": 2.0,
                                             "waiting_since": since}

        def fail_save(db, encoded, cursor):
            self.assertIsNone(execution.turn_waits[self.identity]["waiting_since"])
            pool.submit(execution.settle_turn_waits).result(timeout=3)
            self.assertIsNone(execution.turn_waits[other]["waiting_since"])
            raise sqlite3.IntegrityError("injected checkpoint failure")

        started = {"id": self.turn_id, "status": "inProgress", "items": []}
        with ThreadPoolExecutor(max_workers=1) as pool, patch.object(self.projection, "_save", fail_save):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "injected checkpoint failure"):
                self.projection.project(self.event(1, "turn/started", turn=started))
        self.assertEqual(self.sessions.active[self.identity], self.turn_id)
        self.assertEqual(execution.turn_waits[self.identity]["waiting_since"], since)
        self.assertTrue(self.sessions.persistence.flush())
        wait = execution.turn_waits[other]
        self.assertIsNone(wait["waiting_since"])
        self.assertGreaterEqual(wait["wait_seconds"], 17)
        self.assertEqual(wait["wait_seconds"], self.store.get_session(other)["execution"]["turn_wait_seconds"])

    def test_streaming_deltas_perform_zero_sqlite_writes_and_append_to_live_jsonl(self):
        self.projection.checkpoint()
        before_scopes = self.store.database_metrics()["completed_scopes"]
        batch = [
            self.event(1, "item/started", item={"id": "output", "type": "agentMessage", "text": ""}),
            self.event(2, "item/agentMessage/delta", itemId="output", delta="Hello "),
            self.event(3, "item/agentMessage/delta", itemId="output", delta="world"),
            self.event(4, "item/completed", item={"id": "output", "type": "agentMessage", "text": "Hello world"}),
        ]
        self.projection.project_batch(batch)
        after_scopes = self.store.database_metrics()["completed_scopes"]
        self.assertEqual(after_scopes - before_scopes, 0, "Streaming frames must perform zero SQLite writes")
        self.assertEqual(self.projection.cursor, 4)

        live_events = self.store.transcripts.read_live_events(self.identity)
        self.assertTrue(live_events[0]["journalCheckpoint"])  # The turn before its first journaled frame.
        self.assertEqual(len([event for event in live_events if not event.get("journalCheckpoint")]), 4)

        # Boundary turn/completed commits finalized turn to TranscriptStore and truncates live.jsonl.
        completed = {"id": self.turn_id, "status": "completed", "items": [
            {"id": "output", "type": "agentMessage", "text": "Hello world"}]}
        self.projection.project(self.event(5, "turn/completed", turn=completed))
        self.assertGreater(self.store.database_metrics()["completed_scopes"], after_scopes)
        self.store.transcripts.drain_live(self.identity)  # Retired by the journal writer.
        self.assertEqual(self.store.transcripts.read_live_events(self.identity), [])
        self.assertEqual(read_history(self.store, self.identity)["turns"][-1]["items"][-1]["text"], "Hello world")

    def test_a_save_never_commits_ahead_of_the_journal_and_the_frame_is_shown_once(self):
        self.projection.project_batch([
            self.event(1, "item/started", item={"id": "output", "type": "agentMessage", "text": ""}),
            self.event(2, "item/agentMessage/delta", itemId="output", delta="alpha"),
        ])
        self.projection.checkpoint()
        transcripts = self.store.transcripts
        original = type(transcripts)._write_live
        applied, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def paused(journal, fd, data):
            if b"-omega" in data:
                applied.set()  # The slice's frame is applied; its journal write has not finished.
                release.wait(5)
            return original(journal, fd, data)

        with patch.object(type(transcripts), "_write_live", staticmethod(paused)):
            slice_ = threading.Thread(target=self.projection.project_batch, args=([
                self.event(3, "item/agentMessage/delta", itemId="output", delta="-omega")],))
            slice_.start()
            self.assertTrue(applied.wait(5))
            with self.sessions.lock:
                self.sessions._dirty_history(self.identity)
            # The save waits a bounded time for the journal, then is retried; it never commits first.
            with self.assertRaises(JournalBusy):
                list(self.sessions._persist_history(self.identity))
            self.assertTrue(slice_.is_alive())
            release.set()
            slice_.join(5)
        list(self.sessions._persist_history(self.identity))
        fresh = CoordinationStore(Path(self.temporary.name) / "state.sqlite3")
        try:
            items = read_history(fresh, self.identity)["turns"][-1]["items"]
        finally:
            fresh.transcripts.close()
        self.assertEqual(next(item for item in items if item["id"] == "output")["text"], "alpha-omega")

    def test_freeze_returns_only_after_journal_work_the_writer_has_taken_is_finished(self):
        # The next runtime begins when freeze returns; a retirement still running here would
        # remove the journal it writes.
        transcripts = self.store.transcripts
        self.projection.project(self.event(1, "item/started", item={
            "id": "command", "type": "commandExecution", "status": "inProgress", "aggregatedOutput": ""}))
        self.projection.checkpoint(inline=True)
        transcripts.drain_live(self.identity)
        self.projection.project(self.event(2, "item/commandExecution/outputDelta", itemId="command", delta="alpha"))
        self.assertTrue(self.sessions.persistence.flush())
        retire, drain_all = transcripts._retire_live, transcripts.drain_all_live
        reached, release, finished = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def stalled(*args):
            reached.set()
            release.wait(5)
            return retire(*args)

        def once_the_writer_has_taken_it():
            self.assertTrue(reached.wait(5))  # The queue is empty; the retirement is in progress.
            return drain_all()

        def freeze():
            self.projection.freeze()
            finished.set()

        with patch.object(transcripts, "_retire_live", stalled), \
                patch.object(transcripts, "drain_all_live", once_the_writer_has_taken_it):
            worker = threading.Thread(target=freeze)
            worker.start()
            self.assertTrue(reached.wait(6))
            self.assertFalse(finished.wait(0.5))
            release.set()
            self.assertTrue(finished.wait(5))
            worker.join(5)

    def test_output_no_save_published_is_downloadable_after_the_cursor_commits(self):
        corrected = "B" * 80_000 + "MIDDLE-MARK" + "B" * 80_000
        transcripts = self.store.transcripts
        original = transcripts._append_entry
        reached, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def paused(thread_id, journal, line, outputs, *rest):
            if outputs:
                reached.set()  # Applied; its evidence is not yet journaled.
                release.wait(5)
            return original(thread_id, journal, line, outputs, *rest)

        from agent_coord.output_retention import OutputFile
        with patch.object(OutputFile, "_open_locked", side_effect=OSError("cannot create")), \
                patch.object(transcripts, "_append_entry", side_effect=paused):
            batch = threading.Thread(target=self.projection.project_batch, args=([
                self.event(1, "item/completed", item={"id": "exec", "type": "commandExecution",
                                                      "aggregatedOutput": corrected, "status": "completed"}),
                self.event(2, "turn/completed", turn={"id": self.turn_id, "status": "completed", "items": []})],))
            batch.start()
            self.assertTrue(reached.wait(5))
            with self.sessions.lock:
                self.sessions._dirty_history(self.identity)
            # The completed turn is not committed before the journal holds its only output.
            with self.assertRaises(JournalBusy):
                list(self.sessions._persist_history(self.identity))
            release.set()
            batch.join(5)
        self.assertEqual(self.projection.cursor, 2)
        for resident in (True, False):
            with self.subTest(resident=resident):
                if not resident:
                    with self.sessions.lock:
                        self.sessions.histories.pop(self.identity, None)
                handle = self.sessions.open_output(self.identity, self.turn_id, "exec")
                self.assertIsNotNone(handle)
                with handle:
                    self.assertEqual(handle.read().decode("utf-8"), corrected)

    def test_cross_track_contract_stderr_eof_owns_provider_and_all_five_provider_reattach(self):
        stderr_chunks = []
        acp_events = []
        claude_events = []

        self.client.call = lambda action, **values: (
            {"outcome": "written", "result": {"pid": 789}} if action == "command" else {"outcome": "written", "result": {}}
        )
        self.projection.open(
            "antigravity:t-ag",
            ["agy"],
            {},
            self.temporary.name,
            acp_events.append,
            stderr_callback=stderr_chunks.append,
            provider="antigravity",
            thread_id="t-ag",
        )
        self.projection.attach(
            "kimi:t-km",
            790,
            acp_events.append,
            stderr_callback=stderr_chunks.append,
            provider="kimi",
            thread_id="t-km",
        )
        self.projection.attach(
            "muse:t-mu",
            791,
            acp_events.append,
            provider="muse",
            thread_id="t-mu",
        )
        self.projection.attach(
            "claude:t-cl",
            792,
            claude_events.append,
            provider="claude",
            thread_id="t-cl",
        )

        # Verify owns_provider across all 5 providers.
        self.assertTrue(self.projection.owns_provider("codex"))
        self.assertTrue(self.projection.owns_provider("antigravity", "t-ag"))
        self.assertFalse(self.projection.owns_provider("antigravity", "other-thread"))
        self.assertTrue(self.projection.owns_provider("kimi", "t-km"))
        self.assertTrue(self.projection.owns_provider("muse", "t-mu"))
        self.assertTrue(self.projection.owns_provider("claude", "t-cl"))

        # Verify stderr forwarding on both open() and attach() channels.
        self.projection.project_batch([
            {"sequence": 1, "channel": "antigravity:t-ag", "stream": "stderr", "data": "OAuth URL: https://example.test\n"},
            {"sequence": 2, "channel": "kimi:t-km", "stream": "stderr", "data": "kimi diagnostic\n"},
        ])
        self.assertEqual(stderr_chunks, ["OAuth URL: https://example.test\n", "kimi diagnostic\n"])
        self.assertEqual(acp_events, [])

        # Verify load() reattaches antigravity, kimi, and muse via adapter.attach_channel.
        with self.store._connection() as db:
            db.execute("INSERT OR REPLACE INTO coordinator_channels VALUES ('kimi:t-km','kimi','t-km','main',790,0)")
            db.execute("INSERT OR REPLACE INTO coordinator_channels VALUES ('muse:t-mu','muse','t-mu','main',791,0)")
        self.projection.checkpoint()

        reattached = []
        for provider_name in ("antigravity", "kimi", "muse"):
            setattr(
                self.sessions,
                provider_name,
                SimpleNamespace(
                    attach_channel=lambda tid, ch, pid, returncode=None, p=provider_name: reattached.append(
                        (p, tid, ch, pid, returncode)
                    ),
                    close=lambda: None,
                    discard_persisted_completion=lambda *a: None,
                    _read_history=lambda tid: read_history(self.store, tid),
                ),
            )
        restored = CoordinatorProjection(self.sessions, self.client)
        self.store.provider_projection = restored
        try:
            restored.load()
        finally:
            self.store.provider_projection = self.projection
        self.assertEqual(
            set(reattached),
            {
                ("antigravity", "t-ag", "antigravity:t-ag", 789, None),
                ("kimi", "t-km", "kimi:t-km", 790, None),
                ("muse", "t-mu", "muse:t-mu", 791, None),
            },
        )

        # Verify EOF framing per provider family.
        self.projection.project({"sequence": 3, "channel": "antigravity:t-ag", "stream": "eof", "data": ""})
        self.projection.project({"sequence": 4, "channel": "kimi:t-km", "stream": "eof", "data": ""})
        self.projection.project({"sequence": 5, "channel": "muse:t-mu", "stream": "eof", "data": ""})
        self.projection.project({"sequence": 6, "channel": "claude:t-cl", "stream": "eof", "data": ""})
        self.assertEqual(
            acp_events,
            [{"method": "disconnected", "params": {"error": "Provider transport closed."}}] * 3,
        )
        self.assertEqual(claude_events, [{"type": "disconnected", "error": "Provider transport closed."}])

    def test_per_channel_callback_fault_isolation_prevents_global_cursor_halt(self):
        def broken_callback(_message):
            raise ValueError("unexpected provider schema")

        self.projection.attach("kimi:broken", 901, broken_callback, provider="kimi", thread_id="broken-thread")
        with self.assertLogs("agent_coord.coordinator_projection", "ERROR"):
            self.projection.project_batch([
                {"sequence": 1, "channel": "kimi:broken", "stream": "stdout",
                 "data": json.dumps({"method": "session/update", "params": {}})},
                self.event(2, "item/started", item={"id": "healthy", "type": "agentMessage", "text": "healthy output"}),
            ])
        self.assertEqual(self.projection.cursor, 2)
        self.assertIn("unexpected provider schema", self.projection.channels["kimi:broken"]["isolated_error"])
        self.assertEqual(self.sessions.histories[self.identity]["turns"][-1]["items"][-1]["text"], "healthy output")

    def test_sampled_claude_watchdog_does_not_block_codex_command_or_restore(self):
        from agent_coord.claude_progress import TranscriptProgress
        native = "00000000-0000-0000-0000-000000000001"
        config = Path(self.temporary.name) / "claude"
        transcript = config / "projects" / "project" / (native + ".jsonl")
        transcript.parent.mkdir(parents=True)
        transcript.write_text("{}\n")
        watchdog = self.sessions.watchdog
        observed = watchdog._new("claude-turn")
        observed.update(tools={"active-tool"}, classification="long_running_tool",
                        alert_pending=True, next_alert_at=self.store.clock() + 60)
        watchdog.observed["claude-thread"] = observed
        retained = copy.deepcopy(observed)
        with patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(config)}), \
                patch("agent_coord.turn_watchdog.native_id", return_value=native):
            latest, _ = watchdog._sample_claude("claude-thread", observed, lambda: {})
            self.assertEqual(latest, transcript.stat().st_mtime)
            sampler = observed["transcripts"]
            self.assertIsInstance(sampler, TranscriptProgress)
            self.projection.checkpoint()
            self.assertIs(observed["transcripts"], sampler)
            self.assertIsInstance(self.projection.state()["watchdog"]["claude-thread"]["transcripts"],
                                  TranscriptProgress)
            self.projection.write("codex", {"id": 9, "method": "turn/start", "params": {}})
            self.assertEqual(len(self.client.commands), 1)
            self.projection.load()
            restored = watchdog.observed["claude-thread"]
            self.assertEqual(restored, retained)
            self.assertEqual(watchdog._sample_claude("claude-thread", restored, lambda: {})[0], latest)
            self.assertIsInstance(restored["transcripts"], TranscriptProgress)
            self.assertIsNot(restored["transcripts"], sampler)

    def test_existing_legacy_payload_database_loads_cleanly_and_cleans_payload_table_on_checkpoint(self):
        text = "v3-segment-" * 4000
        raw_bytes = text.encode("utf-8")
        digest = __import__("hashlib").sha256(raw_bytes).hexdigest()
        state = self.projection.state(durable=True)
        state["claude"]["turns"] = {self.identity: {"id": "old", "items": [{"id": "i1", "text": text}]}}
        packed = pack(state, encode_text=lambda _s: [digest])
        with self.store._connection() as db:
            db.execute("CREATE TABLE coordinator_projection_payloads (digest TEXT PRIMARY KEY, compressed BLOB NOT NULL)")
            db.execute("INSERT INTO coordinator_projection_payloads VALUES (?, ?)", (digest, zlib.compress(raw_bytes)))
            db.execute(
                "INSERT OR REPLACE INTO coordinator_projection VALUES (1, 3, ?, 0, ?)",
                (self.client.record["instance"], zlib.compress(json.dumps(packed).encode("utf-8"))),
            )
        self.sessions.claude.turns.clear()
        reloaded = CoordinatorProjection(self.sessions, self.client)
        reloaded.load()
        self.assertEqual(self.sessions.claude.turns[self.identity]["items"][0]["text"], text)
        reloaded.checkpoint()
        with self.store.reading(), self.store._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM coordinator_projection_payloads").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT version FROM coordinator_projection").fetchone()[0], 1)

    def test_unloaded_conversation_opens_while_another_provider_checkpoint_is_pending(self):
        identity = self.saved_conversation()
        entered, release = threading.Event(), threading.Event()
        encode = self.projection._encode_checkpoint

        def held_encode(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise AssertionError("Checkpoint barrier was not released")
            return encode(*args, **kwargs)

        def open_saved():
            with self.store.reading():
                return self.sessions.read(identity, recent=True, snapshot=True)

        completed = {"id": self.turn_id, "status": "completed", "items": []}
        with patch.object(self.projection, "_encode_checkpoint", side_effect=held_encode), ThreadPoolExecutor(2) as pool:
            event = self.event(1, "turn/completed", turn=completed)
            projection = pool.submit(self.projection.project_batch, [event])
            try:
                self.assertTrue(entered.wait(2))
                response = pool.submit(open_saved).result(timeout=1)
                self.assertEqual(response["thread"]["turns"][0]["items"][0]["text"], "Saved answer")
                self.assertEqual(response["requests"], [])
                self.assertFalse(response["running"])
            finally:
                release.set()
            projection.result(timeout=2)

    def test_boundary_restages_when_background_history_save_wins_writer_admission(self):
        encode = self.projection._encode_checkpoint
        staged_revisions = []

        def overlap(*args, pending_plans, **kwargs):
            result = encode(*args, pending_plans=pending_plans, **kwargs)
            plan = next(plan for tid, _, plan in pending_plans if tid == self.identity)
            staged_revisions.append(plan["base_revision"])
            if len(staged_revisions) == 1:
                self.store.transcripts.save_turns(self.identity, {"id": self.identity, "turns": []})
            return result

        completed = {"id": self.turn_id, "status": "completed", "items": []}
        with patch.object(self.projection, "_encode_checkpoint", side_effect=overlap):
            self.projection.project_batch([self.event(1, "turn/completed", turn=completed)])
        self.assertEqual(staged_revisions, [staged_revisions[0], staged_revisions[0] + 1])
        self.assertEqual(self.projection.cursor, 1)
        turn = self.store.transcripts.read_turn_full(self.identity, self.turn_id)
        self.assertEqual(turn["status"], "completed")
        self.projection.freeze()

    def test_saved_open_rechecks_input_when_a_projection_overtakes_the_read(self):
        from agent_coord import codex_app_server
        identity = self.saved_conversation()
        orig_read = codex_app_server.read_history
        self.projection.unloaded_observation = {"excluded": {self.identity}, "revisions": {}}

        def crossed_commit(store, thread_id, **options):
            history = orig_read(store, thread_id, **options)
            if self.projection.unloaded_observation is not None:
                with self.sessions.lock:
                    self.sessions.requests["waiting"] = {
                        "id": 33, "key": "waiting", "method": "item/tool/requestUserInput",
                        "received_at": store.clock(), "params": {"threadId": identity}}
                    self.projection.unloaded_observation = None
            return history

        with patch.object(codex_app_server, "read_history", side_effect=crossed_commit), self.store.reading():
            response = self.sessions.read(identity, recent=True, snapshot=True)
        self.assertEqual([request["key"] for request in response["requests"]], ["waiting"])
        self.assertEqual(response["work_thread"]["status"], "needs input")

    def test_boundary_projection_failure_rolls_back_effects_state_and_cursor(self):
        completed = {"id": self.turn_id, "status": "completed", "items": []}
        event = self.event(1, "turn/completed", turn=completed)
        original = self.projection._save

        def failed(db, state, cursor):
            db.execute("UPDATE browser_sessions SET name='uncommitted' WHERE thread_id=?", (self.identity,))
            original(db, state, cursor)
            raise sqlite3.IntegrityError("injected after projection writes")

        before = self.projection.state()
        with patch.object(self.projection, "_save", side_effect=failed):
            with self.assertRaisesRegex(sqlite3.IntegrityError, "injected"):
                self.projection.project(event)
        self.assertEqual(self.projection.state(), before)
        self.assertEqual(self.projection.cursor, 0)
        with self.store.reading(), self.store._connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM coordinator_projection").fetchone()[0], 0)
            self.assertNotEqual(db.execute("SELECT name FROM browser_sessions WHERE thread_id=?", (self.identity,)).fetchone()[0], "uncommitted")
        self.projection.project(event)
        self.assertEqual(self.projection.cursor, 1)

    def test_only_committed_matching_completions_leave_recovery_state(self):
        completed = {"id": self.turn_id, "status": "completed", "items": []}
        self.sessions.claude.completed[self.identity] = copy.deepcopy(completed)
        self.sessions.histories[self.identity] = {"id": self.identity, "turns": [{**completed, "status": "failed"}]}
        self.sessions._dirty_history(self.identity)
        self.projection.checkpoint()
        self.assertIn(self.identity, self.sessions.claude.completed)
        self.sessions.histories[self.identity]["turns"] = [completed]
        self.sessions._dirty_history(self.identity)
        with patch.object(self.projection, "_save", side_effect=sqlite3.IntegrityError("rollback")):
            with self.assertRaises(sqlite3.IntegrityError):
                self.projection.checkpoint()
        self.assertIn(self.identity, self.sessions.claude.completed)
        self.assertEqual(read_history(self.store, self.identity)["turns"][0]["status"], "failed")
        self.projection.checkpoint()
        self.assertNotIn(self.identity, self.sessions.claude.completed)
        with self.store.reading(), self.store._connection() as db:
            encoded = db.execute("SELECT state FROM coordinator_projection").fetchone()[0]
        self.assertNotIn(self.identity, unpack(json.loads(zlib.decompress(encoded)))["claude"]["completed"])
        self.assertEqual(read_history(self.store, self.identity)["turns"], [completed])

    def test_legacy_completion_reconciles_from_saved_transcripts_after_readiness(self):
        completed = {"id": self.turn_id, "status": "interrupted", "items": [{"id": "large", "text": "x" * 300000}]}
        self.sessions.histories[self.identity] = {"id": self.identity, "turns": [completed]}
        self.sessions._dirty_history(self.identity)
        self.projection.checkpoint()
        self.sessions.claude.completed.update({self.identity: completed, "unpublished": completed})
        with self.store._connection() as db:
            state = self.projection.state(durable=True)
            db.execute("UPDATE coordinator_projection SET state=? WHERE singleton=1",
                       (zlib.compress(json.dumps(pack(state)).encode("utf-8")),))
        self.projection.load()
        self.assertEqual(self.sessions.histories, {})
        while self.projection.restored_completions:
            self.projection.reconcile_restored_completion()
        self.assertEqual(self.sessions.histories, {})
        self.assertEqual(self.sessions.claude.completed, {"unpublished": completed})

    def test_external_http_history_read_journals_transport_without_claiming_session(self):
        from agent_coord.codex_app_server import CodexRPC
        from agent_coord.ui import make_ui_server

        self.store.register(session_id="terminal", client="codex", cwd=self.temporary.name)
        before = self.store.get_session("terminal")
        rpc = self.sessions.history_rpc = CodexRPC(self.store, lambda _: None)
        rpc.channel, rpc.ready = "history", True
        self.projection.attach(rpc.channel, 123, rpc._message, provider="codex")
        native = {"id": "terminal", "turns": [{"id": "saved", "status": "completed", "items": []}]}

        def deliver(action, **values):
            if action == "command":
                message = json.loads(values["value"]["data"])
                self.assertIn(message["method"], {"thread/read", "thread/turns/list"})
                result = {"thread": native} if message["method"] == "thread/read" else {"data": native["turns"]}
                rpc._message({"id": message["id"], "result": result})
            return {"outcome": "written", "result": {}}

        self.client.call = deliver
        server = make_ui_server(self.store, port=0, cwd=self.temporary.name, browser_sessions=self.sessions)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            for view in ("recent", "complete"):
                request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/api/browser/sessions/terminal",
                                                 headers={"X-Agent-Coord-History-View": view})
                with urllib.request.urlopen(request, timeout=5) as response:
                    result = json.load(response)
                self.assertFalse(result["thread"]["historyUnavailable"])
                self.assertEqual(result["thread"]["turns"][0]["id"], "saved")
        finally:
            server.shutdown()
            server.server_close()
            worker.join(2)
        self.assertEqual(self.store.get_session("terminal"), before)
        with self.store.reading(), self.store._connection() as db:
            count = db.execute("SELECT COUNT(*) FROM coordinator_commands WHERE channel='history' AND outcome='written'").fetchone()[0]
        # Each view reads the thread, its turn index and its newest page.
        self.assertEqual(count, 6)

    def test_oversized_command_completion_is_journaled_bounded_with_its_stored_output(self):
        from agent_coord.coordinator_projection import JOURNAL_FRAME_CHARACTERS
        from agent_coord.output_retention import RETENTION_FIELD
        piece = "rg: 日本語 ✓ 🙂 match\n" * 400
        complete = piece * 60
        self.assertGreater(len(complete), JOURNAL_FRAME_CHARACTERS)
        batch = [self.event(1, "item/started", item={"id": "exec", "type": "commandExecution",
                                                     "aggregatedOutput": None, "status": "inProgress"})]
        batch += [self.event(2 + index, "item/commandExecution/outputDelta", itemId="exec", delta=piece)
                  for index in range(60)]
        batch.append(self.event(62, "item/completed", item={"id": "exec", "type": "commandExecution",
                                                            "aggregatedOutput": complete, "status": "completed"}))
        self.projection.project_batch(batch)
        stored = self.sessions.output_file(self.identity, self.turn_id, "exec")
        self.assertEqual(stored.read_text(encoding="utf-8"), complete)
        live = self.store.transcripts.read_live_events(self.identity)
        self.assertLess(max(len(json.dumps(event, ensure_ascii=False)) for event in live), JOURNAL_FRAME_CHARACTERS)
        turn = self.store.transcripts.reconstruct_live_turn(self.identity)
        item = next(item for item in turn["items"] if item["id"] == "exec")
        self.assertEqual(item[RETENTION_FIELD]["characters"], len(complete))
        self.assertEqual(item[RETENTION_FIELD]["storedBytes"], stored.stat().st_size)

    def test_oversized_completion_is_kept_as_evidence_when_its_output_cannot_be_stored(self):
        from agent_coord.coordinator_projection import JOURNAL_FRAME_CHARACTERS
        piece = "rg: 日本語 ✓ 🙂 match\n" * 400
        corrected = piece * 30 + "corrected middle ✓\n" + piece * 30
        batch = [self.event(1, "item/started", item={"id": "exec", "type": "commandExecution",
                                                     "aggregatedOutput": None, "status": "inProgress"})]
        batch += [self.event(2 + index, "item/commandExecution/outputDelta", itemId="exec", delta=piece)
                  for index in range(60)]
        batch.append(self.event(62, "item/completed", item={"id": "exec", "type": "commandExecution",
                                                            "aggregatedOutput": corrected, "status": "completed"}))
        with patch.object(self.store.transcripts, "store_output", return_value=None):
            self.projection.project_batch(batch)
        transcripts = self.store.transcripts
        # The correction exists only in the journal: it is kept on bounded evidence lines.
        self.assertEqual(self.kept_evidence("exec"), corrected)
        # Readers of the display receive the shortened frame, never the complete one.
        shown = transcripts.read_live_events(self.identity)
        self.assertLess(max(len(json.dumps(event, ensure_ascii=False)) for event in shown), JOURNAL_FRAME_CHARACTERS)
        completed = [event for event in shown if event.get("method") == "item/completed"]
        self.assertEqual([frame["params"]["item"]["id"] for frame in completed], ["exec"])

    def test_a_completion_below_the_frame_threshold_is_journaled_shortened(self):
        piece = "rg: 日本語 ✓ 🙂 match\n" * 400
        corrected = piece * 10 + "corrected middle ✓\n" + piece * 10
        batch = [self.event(1, "item/started", item={"id": "exec", "type": "commandExecution",
                                                     "aggregatedOutput": None, "status": "inProgress"})]
        batch.append(self.event(2, "item/completed", item={"id": "exec", "type": "commandExecution",
                                                           "aggregatedOutput": corrected, "status": "completed"}))
        with patch.object(self.store.transcripts, "store_output", return_value=None):
            self.projection.project_batch(batch)
        transcripts = self.store.transcripts
        self.assertEqual(self.kept_evidence("exec"), corrected)
        shown = transcripts.read_live_events(self.identity)
        self.assertLess(max(len(json.dumps(event, ensure_ascii=False)) for event in shown), 100_000)

    def test_a_completion_stored_on_retry_is_journaled_shortened(self):
        from agent_coord.coordinator_projection import JOURNAL_FRAME_CHARACTERS
        complete = ("rg: 日本語 ✓ 🙂 match\n" * 400) * 40
        batch = [self.event(1, "item/started", item={"id": "exec", "type": "commandExecution",
                                                     "aggregatedOutput": None, "status": "inProgress"}),
                 self.event(2, "item/completed", item={"id": "exec", "type": "commandExecution",
                                                       "aggregatedOutput": complete, "status": "completed"})]
        transcripts = self.store.transcripts
        original = transcripts.store_output
        attempts = []

        def store_output(*args, **kwargs):
            attempts.append(1)
            return None if len(attempts) == 1 else original(*args, **kwargs)

        with patch.object(transcripts, "store_output", side_effect=store_output):
            self.projection.project_batch(batch)
        self.assertGreaterEqual(len(attempts), 2)
        shown = transcripts.read_live_events(self.identity)
        self.assertLess(max(len(json.dumps(event, ensure_ascii=False)) for event in shown), JOURNAL_FRAME_CHARACTERS)
        self.assertEqual(self.kept_evidence("exec"), "")

    def test_oversized_in_progress_snapshot_is_journaled_bounded(self):
        from agent_coord.coordinator_projection import JOURNAL_FRAME_CHARACTERS
        snapshot = "rg: 日本語 ✓ 🙂 match\n" * 40_000
        self.projection.project_batch([self.event(1, "item/started", item={
            "id": "exec", "type": "commandExecution", "aggregatedOutput": snapshot, "status": "inProgress"})])
        live = self.store.transcripts.read_live_events(self.identity)
        self.assertLess(max(len(json.dumps(event, ensure_ascii=False)) for event in live), JOURNAL_FRAME_CHARACTERS)

    def test_starting_snapshot_reaches_disk_before_its_bounded_frame_is_journaled(self):
        snapshot = "head ✓\n" * 20_000 + "UNIQUE-MIDDLE-MARKER" + "tail ✓\n" * 40_000
        self.projection.project_batch([self.event(1, "item/started", item={
            "id": "exec", "type": "commandExecution", "aggregatedOutput": snapshot, "status": "inProgress"})])
        outputs = self.store.transcripts.directory_for(self.identity) / "outputs"
        written = "".join(path.read_text(encoding="utf-8") for path in outputs.glob("*.partial"))
        self.assertEqual(written, snapshot)

    def test_a_starting_snapshot_that_cannot_reach_disk_is_kept_as_evidence_and_released(self):
        snapshot = "head ✓\n" * 20_000 + "UNIQUE-MIDDLE-MARKER" + "tail ✓\n" * 40_000
        with patch.object(type(self.sessions), "flush_streaming_outputs", return_value=False):
            self.projection.project_batch([self.event(1, "item/started", item={
                "id": "exec", "type": "commandExecution", "aggregatedOutput": snapshot, "status": "inProgress"})])
        # The complete snapshot is not referenced once the frame is journaled.
        self.assertIsNone(getattr(self.sessions.frame_evidence, "outputs", None))
        self.assertEqual(self.kept_evidence("exec"), snapshot)

    def test_terminal_correction_that_cannot_be_stored_is_kept_in_the_journal(self):
        from agent_coord import output_retention
        piece = "A" * 4000
        corrected = piece * 30 + "CORRECTED-MIDDLE" + piece * 30
        batch = [self.event(1, "item/started", item={"id": "exec", "type": "commandExecution",
                                                     "aggregatedOutput": None, "status": "inProgress"})]
        batch += [self.event(2 + index, "item/commandExecution/outputDelta", itemId="exec", delta=piece)
                  for index in range(60)]
        batch.append(self.event(62, "turn/completed", turn={"id": self.turn_id, "status": "completed", "items": [
            {"id": "exec", "type": "commandExecution", "aggregatedOutput": corrected, "status": "completed"}]}))
        with patch.object(output_retention.OutputFile, "_open_locked", side_effect=OSError("cannot create")):
            self.projection.project_batch(batch)
        self.store.transcripts.drain_live(self.identity)  # Moved aside by the journal writer.
        directory = self.store.transcripts.directory_for(self.identity)
        journals = [directory / "live.jsonl"] + list((directory / "outputs").glob("journal-*.jsonl"))
        kept = "".join(path.read_text(encoding="utf-8") for path in journals if path.exists())
        self.assertIn("CORRECTED-MIDDLE", kept)

    def test_terminal_correction_after_a_retired_journal_is_kept(self):
        from agent_coord import output_retention
        piece = "A" * 4000
        self.projection.project_batch(
            [self.event(1, "item/started", item={"id": "exec", "type": "commandExecution",
                                                 "aggregatedOutput": None, "status": "inProgress"})]
            + [self.event(2 + index, "item/commandExecution/outputDelta", itemId="exec", delta=piece)
               for index in range(40)])
        # A save reflecting every journaled frame retires the journal while the turn runs.
        with self.sessions.lock:
            self.sessions._dirty_history(self.identity)
        list(self.sessions._persist_history(self.identity))
        self.store.transcripts.drain_live(self.identity)  # Retired by the journal writer.
        self.assertFalse((self.store.transcripts.directory_for(self.identity) / "live.jsonl").exists())
        corrected = piece * 20 + "CORRECTED-MIDDLE" + piece * 20
        with patch.object(output_retention.OutputFile, "_open_locked", side_effect=OSError("cannot create")):
            self.projection.project_batch([self.event(50, "turn/completed", turn={
                "id": self.turn_id, "status": "completed", "items": [{
                    "id": "exec", "type": "commandExecution", "aggregatedOutput": corrected,
                    "status": "completed"}]})])
        self.store.transcripts.drain_live(self.identity)  # Moved aside by the journal writer.
        directory = self.store.transcripts.directory_for(self.identity)
        journals = [directory / "live.jsonl"] + list((directory / "outputs").glob("journal-*.jsonl"))
        self.assertIn("CORRECTED-MIDDLE", "".join(path.read_text(encoding="utf-8")
                                                 for path in journals if path.exists()))

    def test_a_starting_snapshot_flushes_only_its_own_output(self):
        from agent_coord import output_retention
        released = []
        original = output_retention.OutputFile.release

        def release(writer):
            released.append(writer.path.name)
            return original(writer)

        with patch.object(output_retention.OutputFile, "release", release):
            for index in range(12):
                self.projection.project_batch([self.event(1 + index, "item/started", item={
                    "id": f"exec-{index}", "type": "commandExecution",
                    "aggregatedOutput": f"snapshot {index} ✓\n" * 30_000, "status": "inProgress"})])
        self.assertLessEqual(len(released), 2 * 12)

    def test_replaying_committed_delta_has_no_second_effect_and_watermark_persists_cursor(self):
        self.projection.project(self.event(1, "item/started", item={"id": "output", "type": "agentMessage", "text": ""}))
        delta = self.event(2, "item/agentMessage/delta", itemId="output", delta="once")
        self.projection.project(delta)
        sequence = self.sessions.sequence
        self.projection.project(delta)
        self.assertEqual(self.sessions.sequence, sequence)
        turn = self.sessions.histories[self.identity]["turns"][-1]
        self.assertEqual(next(item["text"] for item in turn["items"] if item["id"] == "output"), "once")
        self.projection._persist_watermark()
        with self.store.reading(), self.store._connection() as db:
            self.assertEqual(db.execute("SELECT cursor FROM coordinator_projection").fetchone()[0], 2)

    def test_signed_legacy_watchdog_restores_approval_and_processes_next_event(self):
        self.projection.attach("codex", 123, self.sessions.rpc._message, provider="codex")
        self.projection.project(self.event(1, "item/started", item={"id": "output", "type": "agentMessage", "text": ""}))
        self.projection.checkpoint()
        state = self.projection.state(durable=True)
        progress = self.sessions.watchdog.clock() - 45
        state["watchdog"] = {self.identity: {"turn_id": self.turn_id, "progress": progress, "probe": None,
                                            "state": "waiting", "detail": None, "tools": {"original-tool"}}}
        request = {"id": 7, "key": "approval-7", "method": "item/commandExecution/requestApproval",
                   "params": {"threadId": self.identity, "turnId": self.turn_id}}
        state["browser"]["requests"] = {"approval-7": request}
        with self.store._connection() as db:
            db.execute("UPDATE coordinator_projection SET version=1,state=? WHERE singleton=1",
                       (zlib.compress(json.dumps(pack(state)).encode()),))
        self.projection.load()
        watchdog = self.sessions.watchdog
        self.assertEqual(watchdog.observed[self.identity]["progress"], progress)
        self.assertEqual(watchdog.observed[self.identity]["tools"], {"original-tool"})
        self.assertGreaterEqual(watchdog.snapshot(self.identity)["quiet_seconds"], 45)
        event = self.event(2, "item/agentMessage/delta", itemId="output", delta="continued")
        self.projection.project(event)
        self.projection.project(event)
        self.assertEqual(self.projection.cursor, 2)
        self.assertEqual(self.sessions.histories[self.identity]["turns"][-1]["items"][-1]["text"], "continued")
        self.assertEqual(self.sessions.requests, {"approval-7": request})

    def test_restore_keeps_histories_lazy_and_replays_live_jsonl_on_first_event(self):
        self.projection.attach("codex", 123, self.sessions.rpc._message, provider="codex")
        self.projection.checkpoint()
        self.projection.project(self.event(1, "item/started", item={"id": "output", "type": "agentMessage", "text": "retained "}))
        self.projection._persist_watermark()
        with patch("agent_coord.history_persistence.read_history", side_effect=AssertionError("eager startup history read")):
            self.projection.load()
        self.assertEqual(self.sessions.histories, {})
        self.assertEqual(self.sessions.dirty_histories, set())
        self.assertIn(self.identity, self.sessions.loaded)
        self.assertEqual(self.sessions.active[self.identity], self.turn_id)
        self.assertEqual(self.projection.cursor, 1)
        delta = self.event(2, "item/agentMessage/delta", itemId="output", delta="once")
        self.projection.project(delta)
        self.projection.project(delta)
        self.assertEqual(self.sessions.histories[self.identity]["turns"][-1]["items"][-1]["text"], "retained once")
        self.assertEqual(self.projection.cursor, 2)

    def test_projected_turn_completion_saves_its_summary(self):
        self.projection.checkpoint()
        completed = {"id": self.turn_id, "status": "completed", "items": [
            {"id": "output", "type": "agentMessage", "text": "Projected final answer"}]}
        self.projection.project(self.event(1, "turn/completed", turn=completed))
        self.assertEqual(self.store.threads.get(self.identity)["completion_summary"], "Projected final answer")

    def claude_wake_channel(self):
        """An idle Claude conversation whose kept-alive process can wake on its own."""
        tid = "claude-wake-thread"
        self.store.register(session_id=tid, client="claude", cwd=self.temporary.name, name="Wake")
        with self.store._connection() as db:
            db.execute("""INSERT INTO browser_sessions(thread_id,cwd,name,created_at,updated_at)
                VALUES(?,?,?,1,1)""", (tid, self.temporary.name, "Wake"))

        class Process:
            closed = False

            def close(self):
                self.closed = True

        self.sessions.claude.connections[tid] = Process()
        channel = "claude:" + tid
        self.projection.attach(channel, 456, lambda message: self.sessions.claude._message(tid, message),
                               provider="claude", thread_id=tid)
        self.projection.checkpoint()
        sequence = iter(range(1, 100))

        def frame(event=None, **payload):
            body = {"type": "stream_event", "event": event} if event is not None else payload
            return {"sequence": next(sequence), "channel": channel, "stream": "stdout", "data": json.dumps(body)}

        return tid, frame

    def retained_candidate(self, *, approval=True):
        from agent_coord import desktop_runtime, runtime_update
        from agent_coord.codex_app_server import CodexRPC

        # FakeCodex.close always reports a disconnect. Use the real retained
        # close path on a process handle without starting a provider.
        rpc = self.sessions.rpc = CodexRPC(self.store, self.sessions._event)
        rpc.ready, rpc.channel = True, "codex"
        rpc.process = self.projection.attach(rpc.channel, 123, rpc._message, provider="codex")
        tid, frame = self.claude_wake_channel()
        self.projection.project(frame({"type": "message_start", "message": {"id": "msg_retained"}}))
        if approval:
            self.projection.project(frame(type="control_request", request_id="approval",
                                          request={"subtype": "can_use_tool", "tool_name": "Read", "input": {}}))
        self.sessions.admission.pause()
        self.sessions.retain_transport_on_close = True
        self.assertTrue(self.sessions.persistence.flush())
        self.projection.freeze()
        self.before_transfer = self.store.get_session(tid)["execution"]
        self.assertEqual(self.before_transfer["freshness"], "live")

        store = CoordinationStore(self.store.database_path)
        runtime = desktop_runtime.Runtime(store.database_path, Path(self.temporary.name) / "candidate",
                                          None, commit_fd=1, start_paused=True)
        candidate = BrowserSessions(store, self.temporary.name)
        candidate.retain_transport_on_close = True
        self.addCleanup(candidate.close)
        candidate.admission.pause()
        runtime.server = SimpleNamespace(browser_sessions=candidate)
        client = TransportClient()
        client.coordinator, client.epoch = runtime.instance, self.client.epoch + 1
        candidate.projection = store.provider_projection = CoordinatorProjection(candidate, client)
        candidate.projection.load()
        self.assertEqual(candidate.active[tid], self.before_transfer["turn_id"])
        self.assertEqual(candidate.requests, self.sessions.requests)
        self.assertEqual(candidate.execution.turn_waits, self.sessions.execution.turn_waits)
        self.assertEqual(store.get_session(tid)["execution"], self.before_transfer)
        self.status = {**client.record, "epoch": client.epoch, "coordinator": runtime.instance,
                       "sequence": self.projection.cursor,
                       "channels": [{"channel": "claude:" + tid, "pid": 456, "pgid": 456, "state": "running"},
                                    {"channel": "codex", "pid": 123, "pgid": 123, "state": "running"}]}
        desktop_runtime.atomic_json(runtime.directory / "discovery.json", {
            "instance": "source", "pid": os.getpid(), "database": runtime.database, "payload": "previous",
            "transport": {**self.client.record, "epoch": self.client.epoch}})
        runtime_update.write(runtime.directory, {"id": "transfer", "phase": "prepared", "uninterrupted": True,
                             "database": runtime.database, "previous": "previous", "target": str(runtime.payload),
                             "source_instance": "source"})
        return runtime, candidate, tid, frame

    def commit_candidate(self, runtime, *, status_error=None, **changes):
        from agent_coord import desktop_runtime, runtime_update

        candidate = runtime.server.browser_sessions
        runtime_update.write(runtime.directory, runtime_update.read(runtime.directory), phase="committed", **changes)
        self.addCleanup(desktop_runtime._OWNED_DATABASES.discard, runtime.database)
        with (patch.object(runtime, "resume_work"), patch.object(runtime, "_start_artifact_retention"),
              patch.object(candidate, "start_database_checkpoint"), patch.object(candidate, "start_search_index"),
              patch.object(candidate.projection.client, "call", return_value=self.status, side_effect=status_error) as transport,
              patch.object(candidate.projection.client, "command") as command,
              patch.object(candidate.execution, "capture") as capture,
              patch.object(candidate.queue, "wake") as queue, patch.object(candidate.dispatch, "wake") as dispatch):
            runtime.activate_committed()
            self.assertLessEqual(transport.call_count, 1)
            self.assertTrue(all(call.args == ("status",) for call in transport.call_args_list))
            command.assert_not_called()
            capture.assert_not_called()
            queue.assert_not_called()
            dispatch.assert_not_called()

    def test_restoring_a_projection_alone_cannot_revive_a_closed_owners_requests(self):
        runtime, candidate, tid, frame = self.retained_candidate()
        self.sessions.close()
        candidate.execution.heartbeat()
        candidate.projection.project(frame({"type": "content_block_start", "index": 0,
                                            "content_block": {"type": "text", "text": "continued"}}))
        current = candidate.store.get_session(tid)["execution"]
        self.assertEqual((current["state"], current["freshness"], current["pending_requests"]),
                         ("unknown", "stale", []))
        self.assertEqual(candidate.active[tid], current["turn_id"])
        self.assertTrue(candidate.requests)
        self.assertEqual(current["turn_waiting_since"], self.before_transfer["turn_waiting_since"])

        # Only a new request triggers an ordinary capture in this sequence.
        candidate.projection.project(frame(type="control_request", request_id="second",
                                           request={"subtype": "can_use_tool", "tool_name": "Read", "input": {}}))
        captured = candidate.store.get_session(tid)["execution"]
        self.assertEqual((captured["state"], captured["freshness"]), ("waiting_approval", "live"))
        self.assertEqual(captured["runtime_id"], candidate.execution.runtime_id)
        self.assertEqual(len(captured["pending_requests"]), 2)
        self.assertEqual(captured["turn_waiting_since"], current["turn_waiting_since"])

    def test_committed_transfer_preserves_live_execution_until_the_next_transition(self):
        runtime, candidate, tid, frame = self.retained_candidate()
        self.assertEqual(self.before_transfer["state"], "waiting_approval")
        self.assertEqual(len(self.before_transfer["pending_requests"]), 1)
        sequence = candidate.sequence
        self.commit_candidate(runtime)
        self.sessions.close()
        self.assertEqual(candidate.sequence, sequence)
        current = candidate.store.get_session(tid)["execution"]
        self.assertEqual(current, {**self.before_transfer, "runtime_id": candidate.execution.runtime_id,
                                   "runtime_heartbeat_at": current["runtime_heartbeat_at"]})

        # A duplicate resolution neither reopens the request nor counts its wait twice.
        since = current["turn_waiting_since"]
        resolution = frame(type="control_cancel_request", request_id="approval")
        with patch.object(candidate.store, "clock", return_value=since + 45):
            candidate.projection.project(resolution)
            candidate.projection.project(resolution)
        resolved = candidate.store.get_session(tid)["execution"]
        self.assertEqual((resolved["state"], resolved["pending_requests"]), ("running", []))
        self.assertEqual(resolved["turn_wait_seconds"], current["turn_wait_seconds"] + 45)
        self.assertIsNone(resolved["turn_waiting_since"])

    def test_committed_transfer_preserves_streaming_turns_and_permission_provenance(self):
        runtime, candidate, tid, frame = self.retained_candidate(approval=False)
        codex = self.store.get_session(self.identity)["execution"]
        self.commit_candidate(runtime)
        self.sessions.close()
        candidate.execution.heartbeat()
        candidate.projection.project(frame({"type": "content_block_start", "index": 0,
                                            "content_block": {"type": "text", "text": "continued"}}))
        for thread_id, before in ((tid, self.before_transfer), (self.identity, codex)):
            current = candidate.store.get_session(thread_id)["execution"]
            self.assertEqual((current["state"], current["freshness"]), ("running", "live"))
            self.assertEqual(current["runtime_id"], candidate.execution.runtime_id)
            self.assertEqual(current["turn_id"], before["turn_id"])
            self.assertEqual(current["observed_at"], before["observed_at"])
            self.assertEqual(current["permissions"], before["permissions"])
        self.assertEqual(codex["permissions"]["runtime_id"], self.sessions.execution.runtime_id)

    def test_rollback_and_cancel_leave_execution_with_source(self):
        from agent_coord import runtime_update

        runtime, candidate, tid, _ = self.retained_candidate()
        with patch.object(candidate.projection.client, "call") as transport:
            for phase in ("prepared", "rolled-back", "committed"):
                runtime_update.write(runtime.directory, runtime_update.read(runtime.directory),
                                     phase=phase, cancelled=phase == "committed")
                with self.assertRaisesRegex(RuntimeError, "not committed"):
                    runtime.activate_committed()
            transport.assert_not_called()
        self.assertEqual(candidate.store.get_session(tid)["execution"], self.before_transfer)

    def test_retained_execution_requires_current_fence_and_drained_journal(self):
        runtime, candidate, tid, _ = self.retained_candidate()
        projection = candidate.projection
        previous = {**self.client.record, "epoch": self.client.epoch}
        for change in ({"instance": "other"}, {"pid": 987}, {"coordinator": "other"},
                       {"epoch": self.client.epoch}, {"sequence": projection.cursor + 1}, {"channels": None}):
            with self.subTest(change=change), patch.object(projection.client, "call", return_value={**self.status, **change}):
                self.assertFalse(projection.retained_turns(runtime.instance, previous))
        for change in ({"state": "closed"}, {"state": "write-uncertain"}, {"pgid": None},
                       {"pid": 999, "pgid": 999}, {"channel": "other"}):
            channel = {**self.status["channels"][0], **change}
            status = {**self.status, "channels": [channel]}
            with self.subTest(change=change), patch.object(projection.client, "call", return_value=status):
                self.assertFalse(projection.retained_turns(runtime.instance, previous))
        with patch.object(projection.client, "call", return_value=self.status):
            self.assertFalse(projection.retained_turns(runtime.instance, {**previous, "epoch": 0}))
            candidate.claude.turns[tid]["id"] = "different"
            self.assertNotIn(tid, projection.retained_turns(runtime.instance, previous))
        self.assertEqual(candidate.store.get_session(tid)["execution"], self.before_transfer)

    def test_transfer_refuses_unavailable_transport(self):
        from agent_coord.provider_transport import TransportError

        runtime, candidate, tid, _ = self.retained_candidate()
        with self.assertLogs("agent_coord.desktop_runtime", level="WARNING"):
            self.commit_candidate(runtime, status_error=TransportError("unavailable"))
        self.assertEqual(candidate.store.get_session(tid)["execution"], self.before_transfer)

    def test_unexpected_transfer_defect_cannot_prevent_committed_activation(self):
        runtime, candidate, tid, _ = self.retained_candidate()
        with (patch.object(candidate.execution, "transfer_retained", side_effect=AttributeError("defect")),
              self.assertLogs("agent_coord.desktop_runtime", level="WARNING")):
            self.commit_candidate(runtime)
        self.assertFalse(runtime.trial)
        self.assertEqual(candidate.store.get_session(tid)["execution"], self.before_transfer)

    def test_transfer_refuses_wrong_source_instance(self):
        runtime, candidate, tid, _ = self.retained_candidate()
        self.commit_candidate(runtime, source_instance="unrelated")
        self.assertEqual(candidate.store.get_session(tid)["execution"], self.before_transfer)

    def test_transfer_refuses_unverified_provider(self):
        runtime, candidate, tid, _ = self.retained_candidate()
        self.status["channels"][0]["state"] = "closed"
        self.status["channels"][1]["pgid"] = None
        self.commit_candidate(runtime)
        self.assertEqual(candidate.store.get_session(tid)["execution"], self.before_transfer)
        self.assertEqual(candidate.store.get_session(self.identity)["execution"]["runtime_id"],
                         self.sessions.execution.runtime_id)

    def test_transfer_refuses_expired_source_heartbeat(self):
        runtime, candidate, tid, _ = self.retained_candidate()
        with candidate.store._connection() as db:
            db.execute("UPDATE execution_runtimes SET heartbeat_at=0 WHERE runtime_id=?",
                       (self.sessions.execution.runtime_id,))
        self.commit_candidate(runtime)
        current = candidate.store.get_session(tid)["execution"]
        self.assertEqual((current["runtime_id"], current["freshness"], current["pending_requests"]),
                         (self.sessions.execution.runtime_id, "stale", []))

    def test_transfer_cannot_override_stop_or_completion(self):
        runtime, candidate, tid, _ = self.retained_candidate()
        candidate.store.threads.request_stop(tid, candidate.active[tid])
        candidate.store.threads.finish_turn(self.identity, turn_id=self.turn_id, status="completed")
        self.commit_candidate(runtime)
        with candidate.store.reading(), candidate.store._connection() as db:
            owners = dict(db.execute("SELECT thread_id, runtime_id FROM execution_snapshots"))
        for identity in (tid, self.identity):
            self.assertEqual(owners[identity], self.sessions.execution.runtime_id)

    def test_transfer_rejects_newer_observation_and_changed_turn(self):
        runtime, candidate, tid, _ = self.retained_candidate()
        candidate.store.threads.start_turn(self.identity, turn_id="later")
        with candidate.store._connection() as db:
            db.execute("UPDATE execution_snapshots SET observed_at=? WHERE thread_id=?",
                       (candidate.store.clock(), tid))
            prior = [tuple(row) for row in db.execute("SELECT * FROM execution_snapshots ORDER BY thread_id")]
        self.commit_candidate(runtime)
        with candidate.store.reading(), candidate.store._connection() as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT * FROM execution_snapshots ORDER BY thread_id")],
                             prior)

    def test_transfer_rejects_request_mismatch_and_terminal_snapshot(self):
        runtime, candidate, tid, _ = self.retained_candidate()
        candidate.claude.requests.clear()
        with candidate.store._connection() as db:
            db.execute("UPDATE execution_snapshots SET state='stopped' WHERE thread_id=?", (self.identity,))
        self.commit_candidate(runtime)
        self.sessions.close()
        self.assertEqual(candidate.store.get_session(tid)["execution"]["pending_requests"], [])
        current = candidate.store.get_session(self.identity)["execution"]
        self.assertEqual((current["state"], current["freshness"]), ("stopped", "recorded"))

    def saved_claude_state(self):
        with self.store.reading(), self.store._connection() as db:
            encoded = db.execute("SELECT state FROM coordinator_projection").fetchone()[0]
        return unpack(json.loads(zlib.decompress(encoded)))["claude"]

    def test_claude_turn_opened_by_a_stream_frame_is_saved_before_the_cursor_moves(self):
        tid, frame = self.claude_wake_channel()
        self.projection.project(frame({"type": "message_start", "message": {"id": "msg_wake"}}))
        self.assertIn(tid, self.sessions.claude.turns)
        saved = self.saved_claude_state()
        self.assertEqual(saved["turns"][tid]["id"], self.sessions.claude.turns[tid]["id"])
        self.assertEqual(saved["stream_messages"][tid], "msg_wake")

    def test_restore_applies_each_journaled_claude_frame_exactly_once(self):
        tid, frame = self.claude_wake_channel()
        text = lambda value: {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": value}}
        for event in ({"type": "message_start", "message": {"id": "msg_once"}},
                      {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                      text("Alpha")):
            self.projection.project(frame(event))
        self.projection.checkpoint()  # The saved state already contains "Alpha".
        late = frame(text(" beta"))
        self.projection.project(late)  # Journaled, but the durable cursor stays behind it.
        self.projection.load()
        self.assertEqual(self.sessions.claude.turns[tid]["items"][0]["text"], "Alpha")
        self.projection.project(late)  # The transport redelivers it after the durable cursor.
        self.assertEqual(self.sessions.claude.turns[tid]["items"][0]["text"], "Alpha beta")

    def test_restore_replays_claude_frames_the_saved_adapter_state_does_not_reflect(self):
        tid, frame = self.claude_wake_channel()
        with self.sessions.lock:
            self.sessions.loaded.add(tid)  # Open in the browser: its history is saved as it changes.
        text = lambda value: {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": value}}
        for event in ({"type": "message_start", "message": {"id": "msg_rows"}},
                      {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                      text("Alpha")):
            self.projection.project(frame(event))
        self.projection.checkpoint()  # The adapter's saved state contains "Alpha".
        transport = self.store.transcripts.directory_for(tid) / "transport.jsonl"
        self.assertFalse(transport.exists() and transport.stat().st_size)
        self.projection.project(frame(text(" beta")))
        self.assertIn(" beta", transport.read_text(encoding="utf-8"))
        with self.sessions.lock:
            self.sessions._dirty_history(tid)
        list(self.sessions._persist_history(tid))  # History saves never touch the transport journal.
        self.assertIn(" beta", transport.read_text(encoding="utf-8"))
        self.projection._persist_watermark()  # The cursor passes " beta"; the adapter state does not.
        self.projection.load()
        self.assertEqual(self.sessions.claude.turns[tid]["items"][0]["text"], "Alpha beta")
        self.projection.project(frame(text("!")))
        self.assertEqual(self.sessions.claude.turns[tid]["items"][0]["text"], "Alpha beta!")

    def test_failed_wake_commit_is_retried_as_a_boundary(self):
        tid, frame = self.claude_wake_channel()
        opening = frame({"type": "message_start", "message": {"id": "msg_retry"}})
        with patch.object(self.projection, "_save", side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(sqlite3.OperationalError):
                self.projection.project(opening)
        self.assertNotIn(tid, self.sessions.claude.turns)
        self.projection.project(opening)
        saved = self.saved_claude_state()
        self.assertEqual(saved["turns"][tid]["id"], self.sessions.claude.turns[tid]["id"])
        self.assertEqual(self.store.threads.get(tid)["turn_id"], self.sessions.claude.turns[tid]["id"])

    def test_a_background_turn_of_an_unopened_claude_conversation_is_shown_to_cold_readers(self):
        tid, frame = self.claude_wake_channel()
        for event in ({"type": "message_start", "message": {"id": "msg_late"}},
                      {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                      {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta",
                                                                            "text": "Background output"}}):
            self.projection.project(frame(event))
        self.projection._persist_watermark()
        self.assertNotIn(tid, self.sessions.loaded)
        for view in (self.store.transcripts.read_window(tid), self.store.transcripts.read_full_history(tid)):
            self.assertIsNotNone(view)
            self.assertEqual(view["turns"][-1]["items"][-1]["text"], "Background output")

    def test_restores_after_an_upgrade_replay_frames_an_earlier_versions_journal_held(self):
        tid, frame = self.claude_wake_channel()
        text = lambda value: {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": value}}
        for event in ({"type": "message_start", "message": {"id": "msg_upgrade"}},
                      {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                      text("Alpha")):
            self.projection.project(frame(event))
        self.projection.checkpoint()  # The adapter's saved state holds "Alpha".
        self.projection.project(frame(text(" beta")))
        self.projection._persist_watermark()  # The cursor passes " beta"; the adapter state does not.
        # As an earlier version left it: its live journal held the transport frames.
        directory = self.store.transcripts.directory_for(tid)
        transport = directory / "transport.jsonl"
        frames = [json.loads(line) for line in transport.read_text(encoding="utf-8").splitlines() if line]
        self.assertTrue(any(" beta" in frame["data"] for frame in frames))
        self.store.transcripts.truncate_transport()
        transport.unlink()
        (directory / "live.jsonl").unlink(missing_ok=True)
        for earlier in frames:
            self.store.transcripts.append_live(tid, earlier)
        self.projection.load()
        self.assertEqual(self.sessions.claude.turns[tid]["items"][0]["text"], "Alpha beta")
        self.projection.project(frame(text(" gamma")))
        self.projection._persist_watermark()
        self.projection.load()
        self.assertEqual(self.sessions.claude.turns[tid]["items"][0]["text"], "Alpha beta gamma")

    def test_restored_claude_turn_continues_the_message_the_journal_started(self):
        tid, frame = self.claude_wake_channel()
        text = lambda value: {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": value}}
        start = {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}
        for event in ({"type": "message_start", "message": {"id": "msg_a"}}, start, text("Alpha"),
                      {"type": "content_block_stop", "index": 0},
                      {"type": "message_start", "message": {"id": "msg_b"}}, start, text("Bra")):
            self.projection.project(frame(event))
        self.projection._persist_watermark()
        self.projection.load()
        self.projection.project(frame(text("vo")))
        items = self.sessions.claude.turns[tid]["items"]
        self.assertEqual([(item["id"], item["text"]) for item in items],
                         [("claude-msg_a-0", "Alpha"), ("claude-msg_b-0", "Bravo")])

    def test_command_identity_and_state_are_durable_before_delivery(self):
        def deliver(action, **values):
            with self.store.reading(), self.store._connection() as db:
                row = db.execute("SELECT * FROM coordinator_commands WHERE command_id=?", (values["command_id"],)).fetchone()
                self.assertEqual(row["outcome"], "pending")
                self.assertEqual(db.execute("SELECT cursor FROM coordinator_projection").fetchone()[0], 0)
            self.client.commands.append(values["command_id"])
            return {"outcome": "written", "result": {"bytes": 1}}

        self.client.call = deliver
        self.projection.write("codex", {"id": 9, "method": "turn/start", "params": {}})
        with self.store.reading(), self.store._connection() as db:
            self.assertEqual(db.execute("SELECT outcome FROM coordinator_commands").fetchone()[0], "written")

    def test_borrowed_transaction_cannot_commit_and_rolls_back_as_a_unit(self):
        with self.assertRaisesRegex(ValueError, "rollback"):
            with self.store._connection() as db:
                db.execute("BEGIN IMMEDIATE")
                with self.store.sharing_transaction(db):
                    with self.store._connection() as nested:
                        nested.execute("BEGIN IMMEDIATE")
                        nested.execute("UPDATE browser_sessions SET name='uncommitted' WHERE thread_id=?", (self.identity,))
                        with self.assertRaises(CoordinationError):
                            nested.commit()
                raise ValueError("rollback")
        with self.store.reading(), self.store._connection() as db:
            self.assertNotEqual(db.execute("SELECT name FROM browser_sessions WHERE thread_id=?", (self.identity,)).fetchone()[0], "uncommitted")

    def test_malformed_frames_advance_without_losing_later_output(self):
        invalid = {"sequence": 1, "channel": "codex", "stream": "stdout", "data": "warning: diagnostic\n"}
        valid = self.event(2, "item/started", item={"id": "output", "type": "agentMessage", "text": "retained"})
        with self.assertLogs("agent_coord.coordinator_projection", "WARNING"):
            self.projection.project_batch([invalid, valid])
        self.assertEqual(self.projection.cursor, 2)
        self.assertEqual(self.sessions.histories[self.identity]["turns"][-1]["items"][-1]["text"], "retained")

    def test_pending_written_command_is_reconciled_without_resend(self):
        with self.store._connection() as db:
            db.execute("INSERT INTO coordinator_commands VALUES ('retained','codex','write',?, 'pending',NULL)",
                       (json.dumps({"data": "frame\n"}),))
        calls = []

        def retained(action, **_values):
            calls.append(action)
            return {"outcome": "written", "result": "{}"}

        self.client.call = retained
        self.projection.recover_commands()
        self.assertEqual(calls, ["outcome"])
        with self.store.reading(), self.store._connection() as db:
            self.assertEqual(db.execute("SELECT outcome FROM coordinator_commands").fetchone()[0], "written")

    def test_transport_refusal_is_terminal_and_is_not_replayed_after_recovery(self):
        with patch.object(self.client, "call", side_effect=ProviderCommandRejected("Receipt capacity reached")):
            with self.assertRaises(ProviderCommandRejected):
                self.projection.write("codex", {"id": 9, "method": "turn/start", "params": {}})
        with self.store.reading(), self.store._connection() as db:
            row = db.execute("SELECT outcome,value_json FROM coordinator_commands").fetchone()
        self.assertEqual(row["outcome"], "rejected")
        self.assertEqual(row["value_json"], "{}")
        with patch.object(self.client, "call") as call:
            self.projection.recover_commands()
            call.assert_not_called()

    def test_failed_open_from_retained_transport_has_no_provider_input(self):
        error = "[Errno 2] No such file or directory: '/removed-worktree'"
        receipt = {"outcome": "uncertain", "result": {"error": error}}
        channel = "claude:missing-worktree"
        status = {"channels": [{"channel": channel, "pid": None, "state": "closed"}]}
        with patch.object(self.client, "call", side_effect=[receipt, status]):
            with self.assertRaisesRegex(ProviderLaunchRejected, "removed-worktree"):
                self.projection.open(channel, ["claude"], {}, "/removed-worktree", lambda _: None,
                                     provider="claude", thread_id=self.identity)
        with self.store.reading(), self.store._connection() as db:
            command = db.execute("SELECT outcome,value_json FROM coordinator_commands WHERE command_id=?",
                                 ("open:" + channel,)).fetchone()
            self.assertEqual(tuple(command), ("rejected", "{}"))
            self.assertIsNone(db.execute("SELECT 1 FROM coordinator_channels WHERE channel=?", (channel,)).fetchone())

    def test_absent_process_write_receipts_are_terminal_across_broker_versions(self):
        for outcome, error in (("uncertain", "Provider transport is unavailable; delivery requires review."),
                               ("rejected", "Provider channel is unavailable. No bytes were written.")):
            with self.subTest(outcome=outcome), patch.object(self.client, "call", return_value={
                    "outcome": outcome, "result": {"error": error}}) as transport:
                with self.assertRaises(ProviderCommandRejected):
                    self.projection.write("closed-codex", {"id": 9, "method": "model/list"})
                self.projection.recover_commands()
                transport.assert_called_once()
                self.assertIsNone(self.projection.delivery_error)
        with self.store.reading(), self.store._connection() as db:
            self.assertEqual([tuple(row) for row in db.execute("SELECT outcome,value_json FROM coordinator_commands")],
                             [("rejected", "{}")] * 2)

    def test_reconciliation_repairs_only_proven_unwritten_closed_channel_commands(self):
        legacy = json.dumps({"error": "Provider transport is unavailable; delivery requires review."})
        partial = json.dumps({"error": "Provider pipe write did not finish; delivery is uncertain."})
        rows = (("unwritten", "closed", "write", "uncertain", legacy),
                ("partial", "closed", "write", "uncertain", partial),
                ("in-flight", "closed", "write", "writing", legacy),
                ("close", "closed", "close", "uncertain", legacy),
                ("open-channel", "running", "write", "uncertain", legacy),
                ("unknown-channel", "absent", "write", "uncertain", legacy))
        with self.store._connection() as db:
            db.executemany("INSERT INTO coordinator_channels VALUES (?, 'codex', NULL, 'main', 123, ?)",
                           (("closed", 1), ("running", 0)))
            db.executemany("INSERT INTO coordinator_commands VALUES (?,?,?,'{ \"data\": \"input\" }',?,?)", rows)
        with patch.object(self.client, "call") as transport:
            self.projection.recover_commands()
            self.assertIsNotNone(self.projection.delivery_error)
            with self.store._connection() as db:
                for identity, _, _, state, evidence in rows:
                    result = db.execute("SELECT outcome,value_json,result_json FROM coordinator_commands WHERE command_id=?",
                                        (identity,)).fetchone()
                    expected = ("rejected", "{}") if identity == "unwritten" else (state, '{ "data": "input" }')
                    self.assertEqual(tuple(result), (*expected, evidence))
                db.execute("DELETE FROM coordinator_commands WHERE command_id != 'unwritten'")
            self.projection.recover_commands()
            self.assertIsNone(self.projection.delivery_error)
            transport.assert_not_called()

    def launch_with_credential(self, channel="claude:credential"):
        """Open a provider whose environment holds a credential; return the credential."""
        credential = "launch-credential-" + os.urandom(16).hex()
        environment = {"PATH": "/usr/bin", "PROVIDER_API_KEY": credential}
        self.projection.open(channel, ["claude"], environment, self.temporary.name, lambda _: None,
                             provider="claude", thread_id=self.identity)
        return credential

    def assert_not_saved(self, credential):
        files = [path for path in Path(self.temporary.name).rglob("*") if path.is_file()]
        self.assertIn("state.sqlite3-wal", {path.name for path in files})
        for path in files:
            self.assertNotIn(credential.encode(), path.read_bytes(), path.name)

    def test_launch_environment_is_never_saved_before_during_or_after_delivery(self):
        delivered = []

        def deliver(action, **values):
            if action == "command":
                credential = values["value"]["env"]["PROVIDER_API_KEY"]
                delivered.append(credential)
                with self.store.reading(), self.store._connection() as db:
                    row = db.execute("SELECT outcome,value_json FROM coordinator_commands WHERE command_id=?",
                                     (values["command_id"],)).fetchone()
                self.assertEqual(row["outcome"], "pending")
                self.assertRegex(json.loads(row["value_json"])["specification"], "^sha256:[0-9a-f]{64}$")
                self.assert_not_saved(credential)
            return {"outcome": "written", "result": {"pid": 456, "attached": False}}

        with patch.object(self.client, "call", side_effect=deliver):
            credential = self.launch_with_credential()
        self.assertEqual(delivered, [credential])
        self.assert_not_saved(credential)
        self.assertEqual(self.projection._launches, {})

    def test_uncertain_launch_keeps_its_evidence_without_its_environment(self):
        receipt = {"outcome": "uncertain", "result": {"error": "Provider exited during launch"}}
        with patch.object(self.client, "call", return_value=receipt), self.assertRaises(TransportError):
            self.launch_with_credential()
        with self.store.reading(), self.store._connection() as db:
            row = db.execute("SELECT outcome,value_json,result_json FROM coordinator_commands").fetchone()
        self.assertEqual(tuple(row), ("uncertain", "{}", json.dumps(receipt["result"])))
        self.assertEqual(self.projection._launches, {})

    def test_lost_launch_acknowledgement_is_redelivered_with_the_original_environment(self):
        delivered = []

        def owner(action, **values):
            if action == "outcome":
                return {"outcome": "absent"}
            delivered.append(values)
            if len(delivered) == 1:
                raise TransportError("The acknowledgement was lost.")
            return {"outcome": "written", "result": {"pid": 456, "attached": False}}

        with patch.object(self.client, "call", side_effect=owner):
            with self.assertRaises(TransportError):
                self.launch_with_credential()
            self.projection.recover_commands()
        self.assertEqual(len(delivered), 2)
        self.assertEqual(delivered[0], delivered[1])
        self.assert_not_saved(delivered[0]["value"]["env"]["PROVIDER_API_KEY"])
        with self.store.reading(), self.store._connection() as db:
            self.assertEqual(db.execute("SELECT pid FROM coordinator_channels WHERE channel='claude:credential'")
                             .fetchone()[0], 456)
        self.assertIsNone(self.projection.delivery_error)

    def test_restart_discards_an_unaccepted_launch_and_allows_a_new_one(self):
        self.projection.checkpoint()
        with patch.object(self.client, "call", side_effect=TransportError("The coordinator ended.")):
            with self.assertRaises(TransportError):
                self.launch_with_credential()
        with patch.object(self.client, "call", return_value={"outcome": "absent"}) as transport:
            restored = CoordinatorProjection(self.sessions, self.client)
            restored.load()
            transport.assert_called_once_with("outcome", command_id="open:claude:credential")
        self.assertNotIn("claude:credential", restored.channels)
        self.assertIsNone(restored.delivery_error)
        with self.store.reading(), self.store._connection() as db:
            self.assertEqual(tuple(db.execute("SELECT outcome,value_json FROM coordinator_commands").fetchone()),
                             ("rejected", "{}"))
        self.projection = restored
        opened = {"outcome": "written", "result": {"pid": 789, "attached": False}}
        with patch.object(self.client, "call", return_value=opened):
            self.launch_with_credential("claude:replacement")
        self.assertEqual(restored.channels["claude:replacement"]["process"].pid, 789)

    def test_launch_saved_by_an_earlier_version_is_recovered_and_then_cleared(self):
        self.projection.checkpoint()
        value = {"args": ["claude"], "env": {"PROVIDER_API_KEY": "earlier-credential"}, "cwd": None}
        with self.store._connection() as db:
            for channel, outcome in (("claude:pending", "pending"), ("claude:uncertain", "uncertain")):
                db.execute("INSERT INTO coordinator_commands VALUES (?,?,'open',?,?,NULL)",
                           ("open:" + channel, channel, json.dumps(value), outcome))
            db.execute("INSERT INTO coordinator_channels VALUES ('claude:pending','claude',?,'main',NULL,0)",
                       (self.identity,))
        delivered = []

        def owner(action, **values):
            if action == "outcome":
                return {"outcome": "absent"}
            delivered.append((values["channel"], values["value"]))
            return {"outcome": "written", "result": {"pid": 456, "attached": False}}

        with patch.object(self.client, "call", side_effect=owner):
            restored = self.store.provider_projection = CoordinatorProjection(self.sessions, self.client)
            restored.load()
        self.assertEqual(delivered, [("claude:pending", value)])
        self.assertEqual(restored.channels["claude:pending"]["process"].pid, 456)
        with self.store.reading(), self.store._connection() as db:
            self.assertEqual([tuple(row) for row in db.execute(
                "SELECT outcome,value_json FROM coordinator_commands ORDER BY rowid")],
                [("written", "{}"), ("uncertain", "{}")])

    def test_restart_recovers_rejected_open_without_replay_or_inert_channel(self):
        self.projection.checkpoint()
        channel = "claude:rejected-launch"
        with self.store._connection() as db:
            db.execute("INSERT INTO coordinator_channels VALUES (?, 'claude', ?, 'main', NULL, 0)",
                       (channel, self.identity))
            db.execute("INSERT INTO coordinator_commands VALUES (?, ?, 'open', '{}', 'pending', NULL)",
                       ("open:" + channel, channel))
        receipt = {"outcome": "rejected", "result": {"error": "Launch directory was removed"}}
        with patch.object(self.client, "call", return_value=receipt) as transport:
            projection = CoordinatorProjection(self.sessions, self.client)
            projection.load()
            projection.checkpoint()
            restored = CoordinatorProjection(self.sessions, self.client)
            restored.load()
            transport.assert_called_once_with("outcome", command_id="open:" + channel)
        self.assertNotIn(channel, restored.channels)
        self.assertIsNone(restored.delivery_error)

    def test_provider_delivery_does_not_hold_browser_lock(self):
        from agent_coord.codex_app_server import CodexRPC
        rpc = self.sessions.rpc = CodexRPC(self.store, self.sessions._event)
        rpc.channel = "codex"
        entered, release = threading.Event(), threading.Event()
        outcomes = []

        def blocked_delivery(_action, **_values):
            entered.set()
            if not release.wait(timeout=3):
                raise TimeoutError("Test did not release delivery")
            return {"outcome": "written", "result": {"bytes": 1}}

        def request():
            try:
                outcomes.append(rpc.request("thread/read", start=False, timeout=3))
            except Exception as error:
                outcomes.append(error)

        self.client.call = blocked_delivery
        worker = threading.Thread(target=request)
        worker.start()
        try:
            self.assertTrue(entered.wait(timeout=2))
            acquired = self.sessions.lock.acquire(timeout=.25)
            try:
                self.assertTrue(acquired, "Provider input backpressure blocked browser state")
                with self.store.reading(), self.store._connection() as db:
                    row = db.execute("SELECT state FROM coordinator_projection").fetchone()
                    state = unpack(json.loads(zlib.decompress(row[0])))
                    command = db.execute("SELECT value_json FROM coordinator_commands").fetchone()
                message = json.loads(json.loads(command[0])["data"])
                self.assertEqual(state["codex"]["pending_methods"][message["id"]], "thread/read")
            finally:
                if acquired:
                    self.sessions.lock.release()
        finally:
            release.set()
            rpc._message({"id": 1, "result": {"thread": "retained"}})
            worker.join(timeout=4)
        self.assertEqual(outcomes, [{"thread": "retained"}])

    def test_provider_eof_rejects_pending_rpc_only_after_commit(self):
        from agent_coord.codex_app_server import CodexRPC
        rpc = CodexRPC(self.store, self.sessions._event)
        self.sessions.rpc = rpc
        rpc.ready = True
        rpc.channel = "codex"
        rpc.process = self.projection.attach("codex", 123, rpc._message, provider="codex")
        future = rpc.pending[1] = Future()
        rpc.pending_methods[1] = "thread/read"
        event = {"sequence": 1, "channel": "codex", "stream": "eof", "data": ""}
        with patch.object(self.projection, "_save", side_effect=sqlite3.IntegrityError("rollback")):
            with self.assertRaises(sqlite3.IntegrityError):
                self.projection.project(event)
        self.assertTrue(rpc.ready)
        self.assertFalse(future.done())
        self.projection.project(event)
        self.assertFalse(rpc.ready)
        with self.assertRaisesRegex(CoordinationError, "disconnected"):
            future.result(timeout=1)

    def test_next_request_replaces_codex_provider_whose_output_ended(self):
        from agent_coord.codex_app_server import CodexRPC
        for retained in ("running", "closed"):
            with self.subTest(retained=retained):
                transport = ProviderOwner(self.projection, {"codex": retained})
                self.projection.client = transport
                rpc = CodexRPC(self.store, self.sessions._event)
                self.sessions.rpc = rpc
                rpc.ready = rpc.initialized_response = True
                rpc.channel = "codex"
                rpc.process = self.projection.attach("codex", 123, rpc._message, provider="codex")
                self.projection.project({"sequence": self.projection.cursor + 1, "channel": "codex",
                                         "stream": "eof", "data": ""})
                self.assertFalse(rpc.ready)
                rpc.start()
                self.assertEqual(transport.closed, ["codex"] if retained == "running" else [])
                self.assertNotEqual(rpc.channel, "codex")
                self.assertEqual(transport.opened, [rpc.channel])
                self.assertTrue(rpc.ready)

    def test_confirmed_stop_clears_transport_projection_but_retains_history(self):
        from agent_coord.desktop_runtime import clear_stopped_projection
        self.projection.project(self.event(1, "item/started", item={"id": "output", "type": "agentMessage", "text": "retained"}))
        clear_stopped_projection(self.store.database_path)
        with self.store.reading(), self.store._connection() as db:
            for table in ("coordinator_projection", "coordinator_commands", "coordinator_channels", "coordinator_events"):
                self.assertEqual(db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0], 0)
        history = read_history(self.store, self.identity)
        self.assertEqual(history["turns"][-1]["items"][-1]["text"], "retained")

    def test_lost_owner_maintenance_retains_commands_and_interrupts_work(self):
        from agent_coord.desktop_runtime import interrupt_stopped_projection
        self.sessions.active["unregistered-native-child"] = "child-turn"
        self.sessions.usage_recovery_attempts.add((self.identity, self.turn_id))
        self.projection.project(self.event(1, "item/started", item={"id": "output", "type": "agentMessage", "text": "retained"}))
        self.projection._persist_watermark()
        self.sessions.queue.enqueue(self.identity, {"message": "Review before sending"})
        with self.store._connection() as db:
            db.execute("INSERT INTO coordinator_commands VALUES ('uncertain-command','codex','write','{}','uncertain',NULL)")
            # A launch intent as an earlier version saved it.
            db.execute("INSERT INTO coordinator_commands VALUES ('open:codex','codex','open',?,'pending',NULL)",
                       (json.dumps({"env": {"PROVIDER_API_KEY": "earlier-credential"}}),))
        archive = Path(self.temporary.name) / "retained-evidence"
        archive.mkdir()
        for _ in range(2):
            interrupt_stopped_projection(self.store.database_path, archive, "Provider ownership ended in a previous boot")
        with closing(sqlite3.connect(archive / "coordinator.sqlite3")) as evidence:
            self.assertEqual(evidence.execute("SELECT outcome FROM coordinator_commands").fetchone()[0], "uncertain")
            self.assertEqual(evidence.execute("SELECT cursor FROM coordinator_projection").fetchone()[0], 1)
            self.assertEqual(tuple(evidence.execute(
                "SELECT outcome,value_json FROM coordinator_commands WHERE operation='open'").fetchone()), ("pending", "{}"))
        self.assertNotIn(b"earlier-credential", (archive / "coordinator.sqlite3").read_bytes())
        with self.store.reading(), self.store._connection() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM coordinator_projection").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT status FROM turn_completions WHERE thread_id=?", (self.identity,)).fetchone()[0], "interrupted")
            self.assertEqual(db.execute("SELECT state FROM browser_message_queue WHERE thread_id=?", (self.identity,)).fetchone()[0], "paused")

    def test_sse_publication_and_future_wait_for_commit(self):
        observed = []
        original = self.sessions._event

        def callback(message):
            original(message)
            self.projection.after_commit(lambda: observed.append("committed"))

        self.projection.channels["codex"]["callback"] = callback
        event = self.event(1, "item/started", item={"id": "output", "type": "agentMessage", "text": ""})
        sequence = self.sessions.sequence

        def reject(*_args):
            self.assertEqual(self.sessions.sequence, sequence)
            raise sqlite3.IntegrityError("failure")

        with patch.object(self.projection, "_save", side_effect=reject):
            with self.assertRaises(sqlite3.IntegrityError):
                self.projection.project(event)
        self.assertEqual(observed, [])
        self.projection.project(event)
        self.assertEqual(observed, ["committed"])
        with self.store.reading(), self.store._connection() as db:
            row = db.execute("SELECT event_json FROM coordinator_events ORDER BY sequence DESC LIMIT 1").fetchone()
            self.assertEqual(json.loads(row[0])["seq"], self.sessions.sequence)

    def test_delayed_native_read_cannot_replace_newer_completed_output(self):
        stale = copy.deepcopy(self.sessions.histories[self.identity])
        completed = {"id": self.turn_id, "status": "completed", "items": [
            {"id": "output", "type": "agentMessage", "text": "Complete output"}]}

        def read(*_args, **_kwargs):
            self.projection.project(self.event(1, "turn/completed", turn=completed))
            return stale

        with patch.object(self.sessions, "_query_thread", side_effect=read):
            result = self.sessions._read_thread(self.identity)
        self.assertEqual(result["turns"][-1]["status"], "completed")
        self.assertIn("Complete output", [item.get("text") for item in result["turns"][-1]["items"]])

    def test_partial_native_history_retains_committed_stream_items(self):
        stale = copy.deepcopy(self.sessions.histories[self.identity])
        self.projection.project(self.event(1, "item/started", item={"id": "output", "type": "agentMessage", "text": "Live output"}))
        with patch.object(self.sessions, "_query_thread", return_value=stale):
            result = self.sessions._read_thread(self.identity)
        self.assertIn("Live output", [item.get("text") for item in result["turns"][-1]["items"]])

    def test_concurrent_projection_and_direct_publish_produce_strictly_monotonic_sequences(self):
        start_seq = self.sessions.sequence
        barrier = threading.Barrier(3)
        stop = threading.Event()
        observed_seqs: list[int] = []

        def sse_reader():
            cursor = start_seq
            barrier.wait()
            while not stop.is_set() or cursor < self.sessions.sequence:
                batch = self.sessions.events_after(cursor, timeout=0.05)
                for ev in batch["events"]:
                    observed_seqs.append(ev["seq"])
                cursor = batch["seq"]
                if stop.is_set() and not self.sessions._inflight_sequences and cursor >= self.sessions.sequence:
                    break

        def direct_publisher():
            barrier.wait()
            for idx in range(60):
                self.sessions._publish("browser/changed", {"threadId": self.identity, "step": idx})

        reader_thread = threading.Thread(target=sse_reader, daemon=True)
        pub_thread = threading.Thread(target=direct_publisher, daemon=True)
        reader_thread.start()
        pub_thread.start()
        barrier.wait()
        self.projection.project(self.event(1, "item/started", item={"id": "msg-1", "type": "agentMessage", "text": ""}))
        for seq_num in range(2, 62):
            self.projection.project(
                self.event(seq_num, "item/agentMessage/delta", itemId="msg-1", delta=f"t{seq_num}")
            )
        pub_thread.join(timeout=5)
        stop.set()
        with self.sessions.events_changed:
            self.sessions.events_changed.notify_all()
        reader_thread.join(timeout=5)

        expected = list(range(start_seq + 1, self.sessions.sequence + 1))
        self.assertEqual(observed_seqs, expected)
        self.assertEqual(len(observed_seqs), len(set(observed_seqs)))

    def test_maintain_receipts_bounds_transport_and_local_commands_while_preserving_pending(self):
        from agent_coord.provider_transport import Owner

        transport_dir = tempfile.TemporaryDirectory()
        self.addCleanup(transport_dir.cleanup)
        owner = Owner(transport_dir.name)
        claim = owner.dispatch({"action": "claim", "expected_epoch": 0, "coordinator": "coord-1"})

        def cleanup_owner():
            for process in owner.processes.values():
                process.kill()
                process.wait(timeout=5)
                for stream in (process.stdin, process.stdout, process.stderr):
                    stream.close()
            owner.journal.close()

        self.addCleanup(cleanup_owner)

        class DirectOwnerClient:
            record = {"instance": owner.instance, "pid": os.getpid()}

            def call(self, action, **values):
                payload = {"action": action, **values}
                if action != "status":
                    payload.update(claim)
                return owner.dispatch(payload)

            def command(self, channel, operation, value, **_):
                return self.call(
                    "command",
                    command_id=f"{operation}:{channel}",
                    channel=channel,
                    operation=operation,
                    value=value,
                )["result"]

        import sys
        projection = CoordinatorProjection(self.sessions, DirectOwnerClient())
        projection.open(
            "codex",
            [sys.executable, "-u", "-c", "import sys\nfor line in sys.stdin: pass"],
            dict(os.environ),
            self.temporary.name,
            lambda _: None,
            provider="codex",
        )
        projection.write("codex", {"method": "initialized"})

        # Seed a pending local command whose transport write already completed (simulating lost ack).
        pending_id = "pending-awaiting-reconcile"
        with self.store._connection() as db:
            db.execute(
                "INSERT INTO coordinator_commands VALUES (?,'codex','write',?,'pending',NULL)",
                (pending_id, json.dumps({"data": "{\"id\":0}\n"})),
            )
        owner.dispatch({
            "action": "command",
            "command_id": pending_id,
            "channel": "codex",
            "operation": "write",
            "value": {"data": "{\"id\":0}\n"},
            **claim,
        })

        with patch("agent_coord.provider_transport.MAX_RECEIPTS", 15):
            for idx in range(30):
                projection.write("codex", {"id": idx + 1, "method": "ping", "params": {}})
                if idx % 4 == 3:
                    projection.maintain_receipts(force=True, retain_count=4, max_batches=4)

        projection.maintain_receipts(force=True, retain_count=4, max_batches=8)

        remote_ids = {
            row[0] for row in owner.journal.db.execute("SELECT command_id FROM commands").fetchall()
        }
        self.assertLessEqual(len(remote_ids), 10)
        self.assertIn("open:codex", remote_ids)
        self.assertIn("initialized:codex", remote_ids)
        self.assertIn(pending_id, remote_ids)

        with self.store.reading(), self.store._connection() as db:
            local_ids = {row[0] for row in db.execute("SELECT command_id FROM coordinator_commands").fetchall()}
        self.assertLessEqual(len(local_ids), 10)
        self.assertIn("open:codex", local_ids)
        self.assertIn("initialized:codex", local_ids)
        self.assertIn(pending_id, local_ids)

    def test_maintain_receipts_degrades_gracefully_on_legacy_transport_and_prunes_local_commands(self):
        legacy_client = ProviderOwner(self.projection, {"codex": "running"})
        projection = CoordinatorProjection(self.sessions, legacy_client)
        with self.store._connection() as db:
            db.execute("INSERT INTO coordinator_channels VALUES ('codex','codex',NULL,'main',123,0)")
            db.execute("INSERT INTO coordinator_commands VALUES ('open:codex','codex','open','{}','written','{}')")
            db.execute("INSERT INTO coordinator_commands VALUES ('initialized:codex','codex','write','{}','written','{}')")
            db.execute("INSERT INTO coordinator_commands VALUES ('uncertain-1','codex','write','{}','uncertain','{}')")
            for idx in range(25):
                db.execute(
                    "INSERT INTO coordinator_commands VALUES (?,'codex','write','{}','written','{}')",
                    (f"w-{idx}",),
                )
        result = projection.maintain_receipts(force=True, retain_count=5)
        self.assertFalse(projection._transport_supports_receipt_retirement)
        self.assertEqual(result["remote_retired"], 0)
        self.assertGreater(result["local_retired"], 0)
        with self.store.reading(), self.store._connection() as db:
            remaining = {row[0] for row in db.execute("SELECT command_id FROM coordinator_commands").fetchall()}
        self.assertTrue({"open:codex", "initialized:codex", "uncertain-1"} <= remaining)
        self.assertLessEqual(len(remaining), 9)

        # Capacity rejection schedules asynchronous maintenance without making extra synchronous RPC calls.
        with patch.object(self.client, "call", side_effect=ProviderCommandRejected("Transport receipt capacity reached")):
            with self.assertRaises(ProviderCommandRejected):
                self.projection.write("codex", {"id": 99, "method": "turn/start", "params": {}})
        self.assertTrue(self.projection._receipt_maintenance_requested)


if __name__ == "__main__":
    unittest.main()
