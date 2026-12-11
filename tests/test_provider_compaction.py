"""Native compaction must preserve provider identity and pending user context."""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import json

from test_antigravity import FakeACP, RetainedACP, successor_backend
from test_browser_providers import claude_factory
from test_codex_app_server import FakeCodex
from test_kimi import FakeKimi
from test_muse import FakeMuse
from agent_coord.antigravity import AntigravityRPC
from agent_coord.codex_app_server import BrowserNotSubmittedError, BrowserSessions
from agent_coord.kimi import KimiRPC
from agent_coord.muse_code import MuseRPC
from agent_coord.store import CoordinationStore


class ProviderCompactionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        environment = patch.dict(os.environ, {"KIMI_CODE_HOME": str(self.root / "kimi")})
        environment.start()
        self.addCleanup(environment.stop)
        self.store = CoordinationStore(self.root / "coordination.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex, claude_factory=claude_factory,
            antigravity_factory=lambda store, callback: AntigravityRPC(store, callback, connection_factory=FakeACP),
            kimi_factory=lambda store, callback: KimiRPC(store, callback, connection_factory=FakeKimi),
            muse_factory=lambda store, callback: MuseRPC(store, callback, connection_factory=FakeMuse))
        self.addCleanup(self.sessions.close)

    def kimi_journal(self, connection):
        directory = self.root / "kimi/sessions/workspace" / connection.native_id
        wire = directory / "agents/main/wire.jsonl"
        wire.parent.mkdir(parents=True)
        (directory / "state.json").write_text(json.dumps({"id": connection.native_id, "cwd": str(self.root)}))
        wire.write_text('{"type":"metadata","protocol_version":"1.5"}\n')
        return wire

    def complete_kimi_compaction(self, thread, wire):
        rpc = self.sessions.kimi
        turn_id = rpc.turns[thread]["id"]
        self.assertTrue(rpc.compactions[thread]["accepted"])
        with wire.open("a") as out:
            for event in ("full_compaction.begin", "context.apply_compaction", "full_compaction.complete"):
                out.write(json.dumps({"type": event, "agentId": "main", "source": "manual", "time": 10**15}) + "\n")
        rpc._settle_compaction(thread, turn_id)

    def test_compact_rejects_empty_busy_images_and_unsupported_focus(self):
        thread = self.sessions.create({})["session"]["thread_id"]
        submit = lambda **body: self.sessions.submit(thread, {"message": "/compact", **body})
        with self.assertRaisesRegex(BrowserNotSubmittedError, "Send a message"):
            submit()
        with self.assertRaisesRegex(BrowserNotSubmittedError, "Remove attached images"):
            submit(images=[{}])
        self.sessions.submit(thread, {"message": "Work"})
        # During a turn, a compaction that could never run is rejected before it is queued.
        for queued in (True, False):
            with self.assertRaisesRegex(BrowserNotSubmittedError, "without instructions"):
                self.sessions.submit(thread, {"message": "/compact keep decisions"}, queued=queued)
        self.assertEqual(self.sessions.queue.list(thread), [])
        self.sessions.rpc.request("turn/interrupt", {"threadId": thread, "turnId": self.sessions.active[thread]})
        with self.assertRaisesRegex(BrowserNotSubmittedError, "without instructions"):
            submit(message="/compact keep decisions")
        submit(requestId="compaction-request")
        submit(requestId="compaction-request")
        self.assertEqual([params for method, params in self.sessions.rpc.calls if method == "thread/compact/start"],
                         [{"threadId": thread}])
        self.assertFalse(any(method == "turn/steer" for method, _ in self.sessions.rpc.calls))

    def wait_until(self, predicate, description):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.01)
        self.fail("Timed out waiting for " + description)

    def test_compact_during_a_turn_is_queued_and_runs_natively_after_it_for_each_provider(self):
        command = [{"type": "text", "text": "/compact keep decisions"}]
        with self.subTest(client="claude"):
            thread = self.sessions.create({"client": "claude"})["session"]["thread_id"]
            self.sessions.submit(thread, {"message": "Remember the decision"})
            connection = self.sessions.claude.connections[thread]
            compactions = lambda: [write for write in connection.writes
                                   if (write.get("message") or {}).get("content") == command]
            result = self.sessions.submit(thread, {"message": "/compact keep decisions"})
            self.assertEqual((result["queued"], result["queuedReason"]), (True, "turn"))
            self.assertEqual(compactions(), [])
            connection.callback({"type": "result", "subtype": "success"})
            self.wait_until(compactions, "Claude to receive the queued compaction")
            self.wait_until(lambda: self.sessions.queue.list(thread) == [], "the Claude queue to drain")
            connection.callback({"type": "system", "subtype": "compact_boundary", "uuid": "boundary",
                                 "compact_metadata": {"pre_tokens": 4100, "post_tokens": 800}})
            connection.callback({"type": "result", "subtype": "success", "user_message_uuid": compactions()[-1]["uuid"]})
            self.sessions._await_persistence(thread)
            self.assertEqual(len(compactions()), 1)
            turns = self.store.transcripts.read_window(thread)["turns"]
            self.assertEqual(len(turns), 2)  # Compaction is its own turn, never steering in the first.
        for client in ("antigravity", "kimi"):
            with self.subTest(client=client):
                thread = self.sessions.create({"client": client})["session"]["thread_id"]
                provider = self.sessions._provider(client)
                self.sessions.submit(thread, {"message": "Remember the decision"})
                connection = provider.connections[thread]
                if client == "kimi":
                    wire = self.kimi_journal(connection)
                def notify(**update):
                    connection.callback({"method": "session/update", "params": {
                        "sessionId": provider.native[thread], "update": update}})
                notify(sessionUpdate="available_commands_update", availableCommands=[{"name": "help"}])
                calls = len(connection.calls)
                with self.assertRaisesRegex(BrowserNotSubmittedError, "does not offer /compact"):
                    self.sessions.submit(thread, {"message": "/compact"})
                notify(sessionUpdate="available_commands_update", availableCommands=[{"name": "compact"}])
                result = self.sessions.submit(thread, {"message": "/compact keep decisions"})
                self.assertEqual((result["queued"], result["queuedReason"]), (True, "turn"))
                self.assertEqual(len(connection.calls), calls)
                notify(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Remembered"})
                connection.future.set_result({"stopReason": "end_turn"})
                self.wait_until(lambda: connection.calls[-1][1].get("prompt") == command,
                                client + " to receive the queued compaction")
                self.assertEqual([params["prompt"] for method, params in connection.calls[calls:]
                                  if method == "session/prompt"], [command])
                connection.future.set_result({"stopReason": "end_turn"})
                if client == "kimi":
                    self.complete_kimi_compaction(thread, wire)
                self.sessions._await_persistence(thread)
                self.wait_until(lambda: thread not in self.sessions.active, client + " compaction to end")
        with self.subTest(client="muse"):
            thread = self.sessions.create({"client": "muse"})["session"]["thread_id"]
            self.sessions.submit(thread, {"message": "Remember the decision"})
            connection = self.sessions.muse.connections[thread]
            def event(method, **params):
                connection.callback({"method": method, "params": {"sessionId": connection.native_id, **params}})
            compactions = lambda: [params for method, params in connection.calls if method == "session/compact"]
            native_request = connection.request
            def request(method, params, **options):
                # Muse confirms a compaction command by its identity.
                reply = native_request(method, params, **options)
                return {"commandId": params["commandId"], "status": "accepted"} if method == "session/compact" else reply
            connection.request = request
            result = self.sessions.submit(thread, {"message": "/compact keep decisions"})
            self.assertEqual((result["queued"], result["queuedReason"]), (True, "turn"))
            self.assertEqual(compactions(), [])
            event("item/completed", item={"itemId": "answer", "turnId": connection.turn, "kind": "agentMessage",
                                          "revision": 1, "status": "completed", "text": "Remembered"})
            event("turn/completed", turnId=connection.turn, terminal="completed")
            self.wait_until(compactions, "Muse to receive the queued compaction")
            self.assertEqual(compactions()[0]["instructions"], "keep decisions")
            self.assertFalse(any(method in {"turn/steer", "turn/start"} and "/compact" in json.dumps(params)
                                 for method, params in connection.calls))
            item = {"kind": "compaction", "itemId": "compact-item", "turnId": connection.turn, "trigger": "manual"}
            event("item/started", item={**item, "status": "inProgress", "revision": 1})
            event("item/completed", item={**item, "status": "completed", "revision": 2, "outcome": "noop",
                                          "reason": "no_compactable_history"})
            self.sessions._await_persistence(thread)
            self.wait_until(lambda: thread not in self.sessions.active, "Muse compaction to end")
            self.assertEqual(self.sessions.queue.list(thread), [])

    def test_acp_advertisement_controls_admission_and_command_is_first_and_only_input(self):
        for client in ("antigravity", "kimi"):
            with self.subTest(client=client):
                thread = self.sessions.create({"client": client})["session"]["thread_id"]
                provider = self.sessions._provider(client)
                self.sessions.submit(thread, {"message": "Remember the decision"})
                connection = provider.connections[thread]
                if client == "kimi":
                    wire = self.kimi_journal(connection)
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
                if client == "kimi":
                    self.complete_kimi_compaction(thread, wire)
                self.sessions._await_persistence(thread)
                compact = self.store.transcripts.read_window(thread)["turns"][-1]
                full = self.store.transcripts.read_turn_full(thread, compact["id"])
                for persisted in (compact, full):
                    self.assertEqual(persisted["status"], "completed")
                    items = [item for item in persisted["items"] if item["type"] == "contextCompaction"]
                    self.assertEqual(len(items), 1)
                    self.assertIn("2,184" if client == "antigravity" else "completed", items[0]["detail"])
                self.sessions.submit(thread, {"message": "Continue"})
                self.assertIs(provider.connections[thread], connection)
                notify(sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Continuing"})
                connection.future.set_result({"stopReason": "end_turn"})

    def retained_antigravity(self, version):
        """An idle Antigravity thread on agy acp ``version`` and a notifier for its process."""
        factory = type("RetainedVersionACP", (RetainedACP,), {"agent_version": version})
        sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex,
            antigravity_factory=lambda store, callback: AntigravityRPC(store, callback, connection_factory=factory))
        self.addCleanup(sessions.close)
        thread = sessions.create({"client": "antigravity"})["session"]["thread_id"]
        self.complete_antigravity_turn(sessions, thread)
        return sessions, thread, factory

    def complete_antigravity_turn(self, sessions, thread):
        sessions.submit(thread, {"message": "Remember the decision"})
        self.antigravity_update(sessions, thread, sessionUpdate="agent_message_chunk",
                                content={"type": "text", "text": "Remembered"})
        sessions.antigravity.connections[thread].future.set_result({"stopReason": "end_turn"})
        sessions._await_persistence(thread)

    @staticmethod
    def antigravity_update(sessions, thread, **update):
        provider = sessions.antigravity
        provider.connections[thread].callback({"method": "session/update", "params": {
            "sessionId": provider.native[thread], "update": update}})

    def saved_compaction(self, thread):
        with self.store.reading(), self.store._connection() as db:
            row = db.execute("SELECT options_json FROM antigravity_sessions WHERE thread_id = ?", (thread,)).fetchone()
        return json.loads(row["options_json"]).get("_supports_compaction", "absent")

    def hand_over(self, thread, factory):
        sessions, attached = successor_backend(self.store, self.root, thread, factory)
        self.addCleanup(sessions.close)
        self.assertIs(sessions.antigravity.connections[thread], attached)
        self.assertFalse(hasattr(attached, "command_catalog"))
        return sessions, attached

    def test_retained_uncatalogued_antigravity_cli_admits_compact_without_restart(self):
        sessions, thread, factory = self.retained_antigravity("1.5.27")
        self.assertEqual(self.saved_compaction(thread), "absent")
        sessions, attached = self.hand_over(thread, factory)
        self.assertEqual((attached.agent_name, attached.agent_version), ("Antigravity ACP Server", "1.5.27"))
        self.assertIsNone(attached.retained_compaction)
        self.assertIs(sessions.antigravity.supports_compaction(thread), True)
        sessions.submit(thread, {"message": "/compact"})
        self.assertEqual(attached.calls, [("session/prompt", {
            "sessionId": sessions.antigravity.native[thread], "prompt": [{"type": "text", "text": "/compact"}]})])
        self.assertIs(sessions.antigravity.connections[thread], attached)
        # The version fallback is recomputed after each handover, never saved as an observation.
        self.assertEqual(self.saved_compaction(thread), "absent")

    def test_retained_antigravity_cli_below_compaction_minimum_is_not_admitted(self):
        sessions, thread, factory = self.retained_antigravity("1.5.21")
        sessions, attached = self.hand_over(thread, factory)
        self.assertIsNone(sessions.antigravity.supports_compaction(thread))
        with self.assertRaisesRegex(BrowserNotSubmittedError, "did not advertise"):
            sessions.submit(thread, {"message": "/compact"})
        self.assertEqual(attached.calls, [])

    def test_antigravity_advertisement_persists_across_handover_and_precedes_version_fallback(self):
        # Each version's fallback alone would give the opposite answer.
        for version, commands, expected in (("1.5.27", ["help"], False), ("1.5.21", ["help", "compact"], True)):
            with self.subTest(version=version, expected=expected):
                sessions, thread, factory = self.retained_antigravity(version)
                self.antigravity_update(sessions, thread, sessionUpdate="available_commands_update",
                                        availableCommands=[{"name": name} for name in commands])
                self.assertIs(self.saved_compaction(thread), expected)
                for _ in range(2):  # The saved observation survives consecutive handovers.
                    sessions, attached = self.hand_over(thread, factory)
                    self.assertIs(attached.retained_compaction, expected)
                    self.assertIs(sessions.antigravity.supports_compaction(thread), expected)
                    self.complete_antigravity_turn(sessions, thread)
                    self.assertIs(sessions.antigravity.connections[thread], attached)
                    self.assertIs(self.saved_compaction(thread), expected)
                calls = len(attached.calls)
                if expected:
                    sessions.submit(thread, {"message": "/compact"})
                    self.assertEqual(attached.calls[-1][1]["prompt"], [{"type": "text", "text": "/compact"}])
                    attached.future.set_result({"stopReason": "end_turn"})
                    sessions._await_persistence(thread)
                else:
                    with self.assertRaisesRegex(BrowserNotSubmittedError, "did not advertise"):
                        sessions.submit(thread, {"message": "/compact"})
                    self.assertEqual(calls, len(attached.calls))
                # A catalog the retained process sends later replaces the saved observation.
                self.antigravity_update(sessions, thread, sessionUpdate="available_commands_update",
                                        availableCommands=[] if expected else [{"name": "compact"}])
                self.assertIs(sessions.antigravity.supports_compaction(thread), not expected)
                self.assertIs(self.saved_compaction(thread), not expected)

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
