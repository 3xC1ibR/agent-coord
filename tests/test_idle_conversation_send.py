"""Recovery across Codex read replies during a first send."""
from __future__ import annotations

from concurrent.futures import Future
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import test_codex_app_server as base
from agent_coord.codex_app_server import BrowserSessions, CodexRPC
from agent_coord.coordinator_projection import CoordinatorProjection
from agent_coord.history_persistence import read_history
from agent_coord.store import CoordinationStore
from agent_coord.submission_receipts import SubmissionUncertainError

BODY = {"message": "Continue", "requestId": "same-submission"}
THREAD = "thread-1"


class RetainedCodex:
    """The transport survives a coordinator exit, including replies still to project."""

    record = {"instance": "retained-codex"}
    epoch = 2

    def __init__(self, sessions, root, stop):
        self.path = root / "transport.jsonl"
        self.stop = stop
        self.receipts = set()
        self.events = []
        self.provider = base.FakeCodex(sessions.store, self.notify)
        self.provider.threads[THREAD] = {"id": THREAD, "cwd": str(root), "turns": [
            {"id": name, "status": "completed", "items": []} for name in ("original", "outside")
        ]}
        self.provider.provider_loaded = [THREAD, "other", "another"]
        self.projection = CoordinatorProjection(sessions, self)
        sessions.projection = sessions.store.provider_projection = self.projection
        if self.path.exists():
            for line in self.path.read_text().splitlines():
                self.accept(**json.loads(line))

    def boundary(self, name):
        if self.stop == name:
            os._exit(75)

    def notify(self, message):
        self.events.append({"sequence": len(self.events) + 1, "channel": self.channel,
                            "stream": "stdout", "data": json.dumps(message)})

    def accept(self, command_id, channel, message):
        assert command_id not in self.receipts
        self.receipts.add(command_id)
        self.channel = channel
        method, params = message["method"], message["params"]
        if method == "thread/resume":
            self.notify({"method": "thread/status/changed", "params": {"threadId": THREAD, "status": {"type": "idle"}}})
            self.notify({"method": "thread/goal/cleared", "params": {"threadId": THREAD}})
        if method == "thread/list":
            result = {"data": [{"id": tid, "sessionId": tid, "parentThreadId": None}
                               for tid in params["includedThreadIds"]]}
        else:
            result = self.provider.request(method, params)
        self.notify({"id": message["id"], "result": result})

    def call(self, action, **values):
        if action == "acknowledge_events":
            assert values["cursor"] <= self.projection.durable_cursor
            return {}
        written = {"outcome": "written", "result": {}}
        if action == "outcome":
            return written if values["command_id"] in self.receipts else {"outcome": "absent"}
        assert action == "command" and values["operation"] == "write"
        message = json.loads(values["value"]["data"])
        name = message["params"].get("itemsView", message["method"])
        self.boundary(name + ".registered")
        command = dict(command_id=values["command_id"], channel=values["channel"], message=message)
        with self.path.open("a") as journal:
            journal.write(json.dumps(command) + "\n")
        first = len(self.events)
        self.accept(**command)
        self.boundary(name + ".written")
        if self.stop:
            for event in self.events[first:]:
                self.projection.project(event)
                method = json.loads(event["data"]).get("method")
                if method:
                    self.boundary(method)
            self.boundary(name + ".projected")
        return written


@contextmanager
def coordinator(root, stop=None):
    store = CoordinationStore(root / "test.sqlite3")
    sessions = BrowserSessions(store, str(root), rpc_factory=base.FakeCodex)
    try:
        if stop:
            sessions.create({})
            sessions.rpc.threads[THREAD]["turns"] = [{"id": "original", "status": "completed", "items": []}]
            sessions.read(THREAD)
            assert sessions.persistence.flush()
            sessions.loaded.discard(THREAD)
            sessions.histories.clear()
        rpc = sessions.rpc = CodexRPC(store, sessions._event)
        owner = RetainedCodex(sessions, root, stop)
        projection = owner.projection
        if stop:
            rpc.ready = True
            rpc.process = projection.attach(rpc.channel, 123, rpc._message, provider="codex")
            projection.checkpoint()
        else:
            projection.load()
            projection.recover_commands()
            projection.project_batch(owner.events)
        yield sessions, owner
    finally:
        sessions.transport_handover = True
        sessions.projection = store.provider_projection = None
        sessions.rpc.process = None
        sessions.close()


def interrupt_submission(root, point):
    with coordinator(root, point) as (sessions, owner):
        deliver = owner.projection.deliver

        def deliver_then_stop(*args, **kwargs):
            result = deliver(*args, **kwargs)
            message = json.loads(args[3]["data"])
            owner.boundary(message["params"].get("itemsView", message["method"]) + ".recorded")
            return result

        owner.projection.deliver = deliver_then_stop
        if point == "reserved":
            sessions._send_composer = lambda *args: owner.boundary("reserved")
        sessions.submit(THREAD, BODY)
        owner.boundary("completed")
        raise AssertionError("Did not reach " + point)


class IdleSendTests(unittest.TestCase):
    def test_exit_at_each_command_boundary(self):
        commands = ("thread/resume", "thread/loaded/list", "thread/list", "thread/read",
                    "notLoaded", "full", "turn/start")
        points = [method + "." + step for method in commands
                  for step in ("registered", "written", "projected", "recorded")]
        for point in ["reserved", "thread/status/changed", "thread/goal/cleared", *points, "turn/started", "completed"]:
            with self.subTest(point=point), tempfile.TemporaryDirectory() as directory:
                root = Path(directory).resolve()
                child = subprocess.run([sys.executable, "-B", __file__, "--interrupt", directory, point],
                                       capture_output=True, text=True, timeout=30)
                self.assertEqual(child.returncode, 75, child.stderr)
                with coordinator(root) as (sessions, owner):
                    if point == "completed":
                        self.assertEqual(sessions.submit(THREAD, BODY)["turn"]["id"], "turn-2")
                    else:
                        with self.assertRaises(SubmissionUncertainError):
                            sessions.submit(THREAD, BODY)
                    expected = point.startswith("turn/start.") or point in {"turn/started", "completed"}
                    calls = [p for method, p in owner.provider.calls if method == "turn/start"]
                    self.assertEqual(len(calls), int(expected))
                    if expected:
                        self.assertEqual(calls[0]["input"][0]["text"], BODY["message"])
                        recovered = sessions.history_snapshot(THREAD)
                        self.assertEqual([t["id"] for t in recovered["turns"]], ["original", "outside", "turn-2"])
                    # Ask the surviving provider for the authoritative history on reopen.
                    owner.stop = "reopened"
                    history = sessions.read(THREAD)["thread"]
                    ids = ["original", "outside"] + (["turn-2"] if expected else [])
                    self.assertEqual([t["id"] for t in history["turns"]], ids)
                    self.assertTrue(sessions.persistence.flush())
                    saved = read_history(sessions.store, THREAD)
                    self.assertEqual([t["id"] for t in saved["turns"]], ids)
                    self.assertFalse(sessions.rpc.pending_methods)

    def test_failed_query_registration_never_reaches_transport(self):
        with tempfile.TemporaryDirectory() as directory, coordinator(Path(directory), "observe") as (sessions, owner):
            with sessions.store._connection() as db:
                db.execute("""CREATE TRIGGER registration_failure BEFORE INSERT ON coordinator_commands
                           BEGIN SELECT RAISE(ABORT, 'registration failure'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "registration failure"):
                sessions.rpc.request("thread/loaded/list", {})
            self.assertFalse(owner.receipts)
            self.assertFalse(sessions.rpc.pending)
            self.assertEqual(sessions.rpc.next_id, 0)

    def test_queries_leave_counter_and_durable_cursor_alone(self):
        with tempfile.TemporaryDirectory() as directory, coordinator(Path(directory), "observe") as (sessions, owner):
            rpc, projection = sessions.rpc, owner.projection
            with patch.object(projection, "_encode_checkpoint", wraps=projection._encode_checkpoint) as encode:
                rpc.request("thread/read", {"threadId": THREAD, "includeTurns": False})
                self.assertEqual((rpc.next_id, rpc.pending_methods), (0, {}))
                self.assertEqual((projection.cursor, projection.durable_cursor), (1, 0))
                encode.assert_not_called()
                rpc.request("thread/resume", {"threadId": THREAD, "excludeTurns": True})
                self.assertEqual(encode.call_count, 2)
                self.assertEqual((rpc.next_id, projection.durable_cursor), (1, 4))
                self.assertEqual([e["method"] for e in sessions.events][-2:],
                                 ["thread/status/changed", "thread/goal/cleared"])

    def test_delayed_query_cannot_complete_command_or_acknowledge_earlier_output(self):
        with tempfile.TemporaryDirectory() as directory, coordinator(Path(directory), "observe") as (sessions, owner):
            rpc, projection = sessions.rpc, owner.projection
            rpc.request("thread/loaded/list", {})
            old = json.loads(owner.events[0]["data"])
            pending = rpc.pending[1] = Future()
            projection.project_batch([
                {"sequence": 2, "stream": "stderr", "channel": rpc.channel, "data": "diagnostic"},
                {**owner.events[0], "sequence": 3},
            ])
            self.assertFalse(pending.done())
            self.assertEqual((projection.cursor, projection.durable_cursor), (3, 0))
            # A provider request with a similar identifier remains a durable boundary.
            request = {"method": "thread/name/updated", "params": {"threadId": THREAD}, "id": old["id"]}
            projection.project({**owner.events[0], "sequence": 4, "data": json.dumps(request)})
            self.assertEqual(projection.durable_cursor, 4)
            self.assertFalse(pending.done())
            rpc.pending.clear()

    def test_restore_children_in_provider_order_when_index_is_incomplete(self):
        with tempfile.TemporaryDirectory() as directory:
            store = CoordinationStore(Path(directory) / "state.sqlite3")
            sessions = BrowserSessions(store, directory, rpc_factory=base.FakeCodex)
            try:
                rpc = sessions.rpc
                rpc.provider_loaded = ["root", "resident", "child", "nested", "unrelated"]
                sessions.loaded.add("resident")
                for tid in ("child", "nested", "unrelated"):
                    rpc.threads[tid] = {"id": tid, "sessionId": "root" if tid != "unrelated" else "other",
                                        "parentThreadId": "child" if tid == "nested" else "root", "turns": []}
                request = rpc.request

                def partial_index(method, params):
                    if method == "thread/list":
                        self.assertEqual(params["includedThreadIds"], ["child", "nested", "unrelated"])
                        return {"data": [rpc.threads["unrelated"], {"id": "nested"}, rpc.threads["child"],
                                         {"id": "unexpected", "sessionId": "root", "parentThreadId": "root"}]}
                    return request(method, params)

                with patch.object(rpc, "request", partial_index):
                    sessions._restore_subagents("root")
                self.assertEqual([(m, p.get("threadId")) for m, p in rpc.calls],
                                 [("thread/loaded/list", None), ("thread/read", "nested"),
                                  ("thread/resume", "child"), ("thread/resume", "nested")])
            finally:
                sessions.close()


if __name__ == "__main__":
    if sys.argv[1:2] == ["--interrupt"]:
        interrupt_submission(Path(sys.argv[2]).resolve(), sys.argv[3])
    else:
        unittest.main()
