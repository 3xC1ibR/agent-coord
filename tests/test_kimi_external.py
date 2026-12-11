import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from test_kimi import BrowserSessions, CoordinationStore, FakeCodex, FakeKimi, KimiRPC


class KimiExternalTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "kimi"
        env = patch.dict(os.environ, {"KIMI_CODE_HOME": str(self.home)})
        env.start()
        self.addCleanup(env.stop)
        self.store = CoordinationStore(self.root / "coordination.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex,
            kimi_factory=lambda store, callback: KimiRPC(store, callback, connection_factory=FakeKimi))
        self.addCleanup(self.sessions.close)
        self.directory = self.home / "sessions/workspace/session_external"
        self.wire = self.directory / "agents/main/wire.jsonl"
        self.wire.parent.mkdir(parents=True)
        self.wire.write_text('{"type":"metadata","protocol_version":"1.5"}\n')
        self.index = self.home / "session_index.jsonl"
        entry = {"sessionId": "session_external", "sessionDir": str(self.directory), "workDir": str(self.root)}
        self.index.write_text((json.dumps(entry) + "\n") * 2 + '{"incomplete"')
        (self.directory / "state.json").write_text(json.dumps({"id": "session_external", "cwd": str(self.root),
                                                             "version": 2, "title": "External session"}))
        self.identity = "kimi-native-session_external"

    def test_passive_replay_then_explicit_adoption(self):
        with self.wire.open("a") as source:
            for n in range(2):
                for event in [
                    {"type": "turn.prompt", "input": [{"type": "text", "text": "Same text"}]},
                    {"type": "context.append_loop_event", "event": {"type": "tool.call", "toolCallId": f"tool{n}", "name": "Read"}},
                    {"type": "context.append_loop_event", "event": {"type": "tool.result", "toolCallId": f"tool{n}", "result": {"output": "Result"}}},
                    {"type": "turn.ended", "reason": "completed"}]:
                    source.write(json.dumps({"agentId": "main", "turnId": n, "promptId": str(n), **event}) + "\n")
        initial = self.wire.read_bytes()
        self.assertEqual([t["thread_id"] for t in self.sessions.list_work_threads()], [self.identity])
        page = self.sessions.read(self.identity, recent=True, limit=1)["thread"]
        self.assertEqual(page["earlierTurns"], 1)
        self.assertEqual(page["turns"][0]["items"][1]["result"], "Result")
        self.assertEqual(self.wire.read_bytes(), initial)
        self.assertEqual(self.sessions.kimi.connections, {})
        self.assertFalse(self.store.threads.is_browser_session(self.identity))
        lock = self.home / "locks/sessions/session_external.lock"
        lock.parent.mkdir(parents=True)
        lock.touch()
        with self.assertRaisesRegex(Exception, "terminal|owner"):
            self.sessions.resume_work_thread(self.identity)
        lock.unlink()
        adopted = self.sessions.resume_work_thread(self.identity)
        self.assertTrue(adopted["browser_session"])
        methods = [method for method, _ in self.sessions.kimi.connections[self.identity].calls]
        self.assertIn("session/load", methods)
        self.assertNotIn("session/new", methods)
        self.assertNotIn("session/prompt", methods)
        self.assertEqual([t["thread_id"] for t in self.sessions.list_work_threads()], [self.identity])
