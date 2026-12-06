"""Native compaction must preserve provider identity and pending user context."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_antigravity import FakeACP
from test_browser_providers import claude_factory
from test_codex_app_server import FakeCodex
from test_kimi import FakeKimi
from test_muse import FakeMuse
from agent_coord.antigravity import AntigravityRPC
from agent_coord.codex_app_server import BrowserBusyError, BrowserNotSubmittedError, BrowserSessions
from agent_coord.kimi import KimiRPC
from agent_coord.muse_code import MuseRPC
from agent_coord.store import CoordinationStore


class ProviderCompactionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.store = CoordinationStore(self.root / "coordination.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex, claude_factory=claude_factory,
            antigravity_factory=lambda store, callback: AntigravityRPC(store, callback, connection_factory=FakeACP),
            kimi_factory=lambda store, callback: KimiRPC(store, callback, connection_factory=FakeKimi),
            muse_factory=lambda store, callback: MuseRPC(store, callback, connection_factory=FakeMuse))
        self.addCleanup(self.sessions.close)

    def test_compact_rejects_empty_busy_images_and_unsupported_focus(self):
        thread = self.sessions.create({})["session"]["thread_id"]
        submit = lambda **body: self.sessions.submit(thread, {"message": "/compact", **body})
        with self.assertRaisesRegex(BrowserNotSubmittedError, "Send a message"):
            submit()
        with self.assertRaisesRegex(BrowserNotSubmittedError, "Remove attached images"):
            submit(images=[{}])
        self.sessions.submit(thread, {"message": "Work"})
        for queued in (True, False):
            with self.assertRaisesRegex(BrowserBusyError, "Wait for the active turn"):
                self.sessions.submit(thread, {"message": "/compact"}, queued=queued)
        self.sessions.rpc.request("turn/interrupt", {"threadId": thread, "turnId": self.sessions.active[thread]})
        with self.assertRaisesRegex(BrowserNotSubmittedError, "without instructions"):
            submit(message="/compact keep decisions")
        submit(requestId="compaction-request")
        submit(requestId="compaction-request")
        self.assertEqual([params for method, params in self.sessions.rpc.calls if method == "thread/compact/start"],
                         [{"threadId": thread}])
        self.assertFalse(any(method == "turn/steer" for method, _ in self.sessions.rpc.calls))

    def test_acp_advertisement_controls_admission_and_command_is_first_and_only_input(self):
        for client in ("antigravity", "kimi"):
            with self.subTest(client=client):
                thread = self.sessions.create({"client": client})["session"]["thread_id"]
                provider = self.sessions._provider(client)
                self.sessions.submit(thread, {"message": "Remember the decision"})
                connection = provider.connections[thread]
                def notify(**update):
                    connection.callback({"method": "session/update", "params": {
                        "sessionId": provider.native[thread], "update": update}})
                notify(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Remembered"})
                connection.future.set_result({"stopReason": "end_turn"})
                notify(sessionUpdate="available_commands_update", availableCommands=[{"name": "help"}])
                calls = len(connection.calls)
                with self.assertRaisesRegex(BrowserNotSubmittedError, "did not advertise"):
                    self.sessions.submit(thread, {"message": "/compact"})
                self.assertEqual(calls, len(connection.calls))
                notify(sessionUpdate="available_commands_update", availableCommands=[{"name": "compact"}])
                with patch.object(self.sessions.dispatch, "prepare_context", side_effect=AssertionError), \
                        patch.object(self.store.threads, "observe_context", side_effect=AssertionError):
                    if client == "antigravity":
                        with patch.object(provider.conversation_sync, "begin", side_effect=AssertionError), \
                                patch.object(provider.delivery, "prepare", side_effect=AssertionError):
                            self.sessions.submit(thread, {"message": "/COMPACT keep decisions"})
                    else:
                        self.sessions.submit(thread, {"message": "/COMPACT keep decisions"})
                self.assertEqual(connection.calls[-1][1]["prompt"], [{"type": "text", "text": "/compact keep decisions"}])
                if client == "kimi":
                    notify(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Compaction started."})
                else:
                    notify(sessionUpdate="usage_update", used=2184, size=10000)
                connection.future.set_result({"stopReason": "end_turn"})
                self.sessions._await_persistence(thread)
                compact = self.store.transcripts.read_window(thread)["turns"][-1]
                full = self.store.transcripts.read_turn_full(thread, compact["id"])
                for persisted in (compact, full):
                    self.assertEqual(persisted["status"], "completed")
                    items = [item for item in persisted["items"] if item["type"] == "contextCompaction"]
                    self.assertEqual(len(items), 1)
                    self.assertIn("2,184" if client == "antigravity" else "started", items[0]["detail"])
                self.sessions.submit(thread, {"message": "Continue"})
                self.assertIs(provider.connections[thread], connection)
                notify(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Continuing"})
                connection.future.set_result({"stopReason": "end_turn"})

    def test_claude_boundary_only_result_completes(self):
        thread = self.sessions.create({"client": "claude"})["session"]["thread_id"]
        self.sessions.submit(thread, {"message": "Remember the decision"})
        connection = self.sessions.claude.connections[thread]
        connection.callback({"type": "result", "subtype": "success"})
        self.sessions.submit(thread, {"message": "/compact keep decisions"})
        self.assertEqual(connection.writes[-1]["message"]["content"], [{"type": "text", "text": "/compact keep decisions"}])
        connection.callback({"type": "system", "subtype": "compact_boundary", "uuid": "boundary",
                             "compact_metadata": {"pre_tokens": 4100, "post_tokens": 800}})
        connection.callback({"type": "result", "subtype": "success", "user_message_uuid": connection.writes[-1]["uuid"]})
        self.sessions._await_persistence(thread)
        turn = self.store.transcripts.read_window(thread)["turns"][-1]
        self.assertEqual(turn["status"], "completed")
        item = next(item for item in turn["items"] if item["type"] == "contextCompaction")
        self.assertEqual(item["detail"], "Context changed from 4,100 to 800 tokens.")

    def test_muse_compaction_settles_on_existing_native_turn(self):
        thread = self.sessions.create({"client": "muse"})["session"]["thread_id"]
        self.sessions.submit(thread, {"message": "Remember the decision"})
        connection = self.sessions.muse.connections[thread]
        def event(method, **params):
            connection.callback({"method": method, "params": {"sessionId": connection.native_id, **params}})
        event("item/completed", item={"itemId": "answer", "turnId": connection.turn, "kind": "agentMessage",
                                      "revision": 1, "status": "completed", "text": "Remembered"})
        event("turn/completed", turnId=connection.turn, terminal="completed")
        with patch.object(connection, "request", side_effect=lambda method, params: {
                "commandId": params["commandId"], "status": "accepted"}) as request:
            self.sessions.submit(thread, {"message": "/compact"})
        self.assertEqual(request.call_args.args[0], "session/compact")
        self.assertEqual(set(request.call_args.args[1]), {"commandId", "sessionId"})
        item = {"kind": "compaction", "itemId": "compact-item", "turnId": connection.turn, "trigger": "manual"}
        event("item/started", item={**item, "status": "inProgress", "revision": 1})
        event("item/completed", item={**item, "status": "completed", "revision": 2, "outcome": "noop",
                                      "reason": "no_compactable_history"})
        self.sessions._await_persistence(thread)
        saved = self.store.transcripts.read_turn_full(thread, connection.turn)
        compactions = [entry for entry in saved["items"] if entry["type"] == "contextCompaction"]
        self.assertEqual(len(compactions), 1)
        self.assertIn("No history needed", compactions[0]["detail"])
        self.assertNotIn(thread, self.sessions.active)
