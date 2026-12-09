"""Muse Code 1.4.28 reliability parity with Codex, Claude and Antigravity.

Covers turns run outside Ribbon Field (SessionHistory inline and snapshot replay),
approvals after the foreground turn, turn-scoped native item identity
(agent-coord-segk), live-journal reconstruction of native frames
(agent-coord-9s0y), and native compaction on cold threads and automatically
above the context threshold.
"""
from __future__ import annotations

import copy
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_codex_app_server import BrowserSessions, CoordinationStore, FakeCodex
from test_muse import FakeMuse
from agent_coord.acp import ACPError
from agent_coord.muse_code import (AUTO_COMPACT_ENVIRONMENT, DEFAULT_MUSE_AUTO_COMPACT_TOKENS, MuseRPC,
                                   _MuseReplayCollector, auto_compact_threshold, command_id, item_key)
from agent_coord.muse_setup import parse_version, supports_native_compaction

THRESHOLD = DEFAULT_MUSE_AUTO_COMPACT_TOKENS


class ProtocolMuse(FakeMuse):
    """FakeMuse with the 1.4.28 reply shapes this suite depends on."""

    # session/resume history served on the next resume (MSP SessionHistory).
    resume_history = None
    resume_extra: dict = {}
    # session/compact: "accepted", "noop" or an ACPError to raise.
    compact_reply = "accepted"

    def initialize(self):
        result = super().initialize()
        return {**result, "serverInfo": {"name": "muse", "version": "1.4.28"}}

    def request(self, method, params, **kwargs):
        if method == "session/compact":
            self.calls.append((method, copy.deepcopy(params)))
            if isinstance(self.compact_reply, Exception):
                raise self.compact_reply
            reply = {"commandId": params["commandId"], "status": self.compact_reply}
            if self.compact_reply == "noop":
                reply["reason"] = "no_compactable_history"
            return reply
        result = super().request(method, params, **kwargs)
        if method == "session/resume" and self.resume_history is not None:
            result = {**result, "history": copy.deepcopy(self.resume_history), **copy.deepcopy(self.resume_extra)}
        return result


def native_turn(turn_id, text, answer, *, prefix=None):
    """A completed native turn as MSP folds it: user message, answer and a reminder."""
    prefix = prefix or turn_id
    return [
        {"itemId": prefix + "-user", "turnId": turn_id, "kind": "userMessage", "revision": 1, "status": "completed",
         "content": [{"type": "text", "text": text}]},
        {"itemId": prefix + "-answer", "turnId": turn_id, "kind": "agentMessage", "revision": 2, "status": "completed",
         "text": answer, "messagePhase": "finalAnswer"},
    ]


class MuseReliabilityCase(unittest.TestCase):
    connection_class = ProtocolMuse

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop(AUTO_COMPACT_ENVIRONMENT, None)
        # The installed runtime never decides these tests.
        version = patch("agent_coord.muse_code.installed_version", return_value=None)
        version.start()
        self.addCleanup(version.stop)
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.connections = []
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex,
            muse_factory=lambda store, event: MuseRPC(store, event, connection_factory=self.factory))
        self.addCleanup(self.sessions.close)
        self.provider = self.sessions.muse

    def factory(self, store, callback, options):
        connection = self.connection_class(store, callback, options)
        self.connections.append(connection)
        return connection

    # Helpers -----------------------------------------------------------------

    def create(self):
        return self.sessions.create({"client": "muse"})["session"]["thread_id"]

    def connection(self, thread):
        return self.provider.connections[thread]

    def event(self, thread, method, **params):
        connection = self.connection(thread)
        connection.callback({"method": method, "params": {"sessionId": connection.native_id, **params}})

    def send(self, thread, message="Hello"):
        self.sessions.send(thread, {"message": message})
        return self.connection(thread).turn

    def finish(self, thread, turn_id, *, text="Done", item_id="answer", used=None):
        self.event(thread, "item/completed", item={"itemId": item_id, "turnId": turn_id, "kind": "agentMessage",
                                                   "revision": 1, "status": "completed", "text": text})
        if used is not None:
            self.event(thread, "session/contextUsage", usedTokens=used, windowTokens=1_007_997, pressure="normal")
        self.event(thread, "turn/completed", turnId=turn_id, terminal="completed")
        self.settle(thread)

    def settle(self, thread):
        self.sessions._await_persistence(thread)
        self.wait_for(lambda: not any(t.name == "muse-auto-compaction" for t in threading.enumerate()),
                      "the automatic compaction thread")
        self.sessions._await_persistence(thread)

    def wait_for(self, condition, message="condition"):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(0.01)
        self.fail(f"Timed out waiting for {message}")

    def turns(self, thread):
        return self.sessions.read(thread)["thread"]["turns"]

    def reconnect(self, thread, history, **extra):
        """Close the host and resume the native session, as after an idle unload."""
        self.connection_class.resume_history = history
        self.connection_class.resume_extra = extra
        self.addCleanup(setattr, self.connection_class, "resume_history", None)
        self.addCleanup(setattr, self.connection_class, "resume_extra", {})
        self.provider._shutdown(thread)
        self.assertTrue(self.provider.prewarm(thread))
        self.sessions._await_persistence(thread)


class OutsideTurnReplayTests(MuseReliabilityCase):
    """Turns run with `muse resume` or another MSP client appear in Ribbon Field."""

    def recorded_turn(self, thread):
        turn = self.send(thread, "Inside Ribbon Field")
        self.finish(thread, turn, text="Inside answer", item_id=turn + "-answer")
        return turn

    def assert_outside_turns(self, thread, inside, outside):
        turns = self.turns(thread)
        self.assertEqual([turn["id"] for turn in turns], [inside, *outside])
        self.assertEqual([turn["status"] for turn in turns], ["completed"] * (1 + len(outside)))
        inside_items = turns[0]["items"]
        self.assertEqual(sum(item["type"] == "userMessage" for item in inside_items), 1)
        self.assertEqual(sum(item["type"] == "agentMessage" for item in inside_items), 1)
        for turn, number in zip(turns[1:], range(len(outside))):
            texts = [(item["type"], item.get("text") or item["content"][0]["text"]) for item in turn["items"]]
            self.assertEqual(texts, [("userMessage", f"outside {number}"), ("agentMessage", f"echo: outside {number}")])

    def outside(self, count=2):
        return [command_id() for _ in range(count)]

    def test_inline_history_imports_outside_turns_without_duplicating_recorded_ones(self):
        thread = self.create()
        inside = self.recorded_turn(thread)
        outside = self.outside()
        items = native_turn(inside, "Inside Ribbon Field", "Inside answer", prefix=inside)
        for number, turn_id in enumerate(outside):
            items += native_turn(turn_id, f"outside {number}", f"echo: outside {number}")
        self.reconnect(thread, {"mode": "inline", "items": items, "snapshot": None},
                       lastTurn={"turnId": outside[-1], "terminal": "completed"})
        self.assert_outside_turns(thread, inside, outside)
        # A second resume serving the same history changes nothing.
        self.reconnect(thread, {"mode": "inline", "items": items, "snapshot": None})
        self.assert_outside_turns(thread, inside, outside)
        saved = self.store.transcripts.read_window(thread)["turns"]
        self.assertEqual([turn["id"] for turn in saved], [inside, *outside])

    def test_snapshot_history_imports_outside_turns_and_leaves_running_ones(self):
        thread = self.create()
        inside = self.recorded_turn(thread)
        outside = self.outside(3)
        items = native_turn(inside, "Inside Ribbon Field", "Inside answer", prefix=inside)
        for number, turn_id in enumerate(outside):
            items += native_turn(turn_id, f"outside {number}", f"echo: outside {number}")
        # The last outside turn is still queued in the native session: never settled here.
        state = {"items": items, "activeTurn": None, "queuedTurns": [{"turnId": outside[-1], "commandId": outside[-1]}],
                 "turnCount": 3}
        self.reconnect(thread, {"mode": "snapshot", "items": None,
                                "snapshot": {"schemaVersion": 1, "viewCursor": "c", "state": state}})
        self.assert_outside_turns(thread, inside, outside[:2])

    def test_last_turn_terminal_marks_a_failed_outside_turn(self):
        thread = self.create()
        inside = self.recorded_turn(thread)
        failed = command_id()
        items = native_turn(inside, "Inside Ribbon Field", "Inside answer", prefix=inside)
        items += native_turn(failed, "outside 0", "partial")
        self.reconnect(thread, {"mode": "inline", "items": items, "snapshot": None},
                       lastTurn={"turnId": failed, "terminal": "failed", "error": {"message": "quota exhausted"}})
        turn = self.turns(thread)[-1]
        self.assertEqual((turn["id"], turn["status"]), (failed, "failed"))
        self.assertEqual(turn["error"]["message"], "quota exhausted")

    def test_a_recorded_interrupted_turn_keeps_its_status(self):
        thread = self.create()
        stopped = self.send(thread, "Stop me")
        self.sessions.muse.request("turn/interrupt", {"threadId": thread, "turnId": stopped})
        self.sessions._await_persistence(thread)
        self.assertEqual(self.turns(thread)[-1]["status"], "interrupted")
        items = native_turn(stopped, "Stop me", "Late answer")
        self.reconnect(thread, {"mode": "inline", "items": items, "snapshot": None})
        turn = self.turns(thread)[-1]
        self.assertEqual(turn["status"], "interrupted")
        self.assertIn("Late answer", [item.get("text") for item in turn["items"]])

    def test_collector_without_folded_history_never_infers_terminals(self):
        collector = _MuseReplayCollector("thread", MuseRPC._item)
        collector.observe_native_item({"itemId": "a", "turnId": "t", "kind": "agentMessage", "revision": 1,
                                       "status": "completed", "text": "x"})
        self.assertEqual(collector.finalize(), [])


class LateApprovalTests(MuseReliabilityCase):
    """Approvals of background or continuation turns after the foreground turn ended."""

    def request_approval(self, thread, turn_id, approval="late", cursor="late:0"):
        self.event(thread, "approval/requested", approvalId=approval, turnId=turn_id,
                   currentRequirementId={"approvalId": approval, "sourceIndex": 0},
                   toolName="bash", subject={"command": "touch late"}, availableChoices=[
                       {"choiceId": "allow", "decision": "approved", "scope": "once"},
                       {"choiceId": "deny", "decision": "denied", "scope": "once"}], viewCursor=cursor)

    def background_turn(self, thread):
        turn = self.send(thread, "Research in the background")
        self.event(thread, "item/updated", item={"itemId": "workflow", "turnId": turn, "kind": "workflow",
                   "revision": 1, "status": "inProgress", "workflowRunId": "run", "fallbackText": "Workflow"})
        self.finish(thread, turn)
        return turn

    def test_a_request_after_the_turn_ended_is_shown_and_answered_over_msp(self):
        thread = self.create()
        turn = self.background_turn(thread)
        self.assertNotIn(thread, self.sessions.active)
        self.request_approval(thread, turn)
        pending = self.sessions.pending_requests(thread)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["params"]["turnId"], turn)
        self.sessions.answer(thread, pending[0]["key"], {"decision": "accept"})
        decide = [params for method, params in self.connection(thread).calls if method == "approval/decide"][-1]
        self.assertEqual((decide["approvalId"], decide["choiceId"]), ("late", "allow"))
        self.event(thread, "approval/resolved", approvalId="late", viewCursor="late:resolved")
        self.assertEqual(self.sessions.pending_requests(thread), [])

    def test_a_foreground_turn_ending_keeps_a_background_turns_request(self):
        thread = self.create()
        background = self.background_turn(thread)
        foreground = self.send(thread, "Something else")
        self.request_approval(thread, background)
        self.assertEqual(len(self.sessions.pending_requests(thread)), 1)
        self.finish(thread, foreground, item_id="second")
        pending = self.sessions.pending_requests(thread)
        self.assertEqual([request["params"]["turnId"] for request in pending], [background])
        self.assertEqual(len(self.provider.requests), 1)
        self.assertFalse(self.provider.release(thread))  # The host answering it stays open.

    def test_cancel_of_a_background_request_declines_it_without_stopping_other_work(self):
        thread = self.create()
        background = self.background_turn(thread)
        self.request_approval(thread, background)
        key = self.sessions.pending_requests(thread)[0]["key"]
        self.sessions.answer(thread, key, {"decision": "cancel"})
        calls = self.connection(thread).calls
        self.assertEqual([params["choiceId"] for method, params in calls if method == "approval/decide"], ["deny"])
        self.assertNotIn("turn/interrupt", [method for method, _ in calls])

    def test_a_backend_update_hides_only_the_stopped_turns_late_request(self):
        thread = self.create()
        background = self.background_turn(thread)
        stopped = self.send(thread, "Being updated")
        # The host survives the update; only the stopped turn ends.
        with patch.object(self.provider, "_shutdown"):
            self.provider.request("turn/interrupt", {"threadId": thread, "turnId": stopped, "runtimeUpdate": True})
        self.sessions._await_persistence(thread)
        self.assertEqual(self.provider.update_stopped_turns[thread], stopped)
        self.request_approval(thread, stopped, approval="stopped", cursor="stopped:0")
        self.assertEqual(self.provider.requests, {})
        self.request_approval(thread, background)
        self.assertEqual([entry["turn"] for entry in self.provider.requests.values()], [background])

    def test_a_restored_request_reattaches_under_its_own_turn(self):
        thread = self.create()
        background = self.background_turn(thread)
        self.request_approval(thread, background)
        saved = self.provider.requests
        entry = next(iter(saved.values()))
        self.assertEqual(entry["turn"], background)
        method, display = MuseRPC._approval_display(thread, entry.get("turn"), entry)
        self.assertEqual((method, display["turnId"]), ("item/commandExecution/requestApproval", background))


class TurnScopedItemTests(MuseReliabilityCase):
    """agent-coord-segk: an item id names one item within its turn."""

    def tool(self, thread, turn_id, **fields):
        self.event(thread, "item/updated", item={"itemId": "tool", "turnId": turn_id, "kind": "toolCall",
                   "tool": "bash", "revision": fields.pop("revision", 1), "status": fields.pop("status", "inProgress"),
                   **fields})

    def test_overlapping_turns_reusing_an_item_id_keep_separate_items_and_outputs(self):
        thread = self.create()
        background = self.send(thread, "Background")
        self.event(thread, "item/updated", item={"itemId": "workflow", "turnId": background, "kind": "workflow",
                   "revision": 1, "status": "inProgress", "fallbackText": "Workflow"})
        self.finish(thread, background)
        foreground = self.send(thread, "Foreground")
        # The background workflow and the foreground turn both report an item "tool".
        self.tool(thread, background, visibleOutput="")
        self.event(thread, "item/delta", itemId="tool", field="output", delta="B" * 10)
        self.tool(thread, foreground, visibleOutput="")
        self.event(thread, "item/delta", itemId="tool", field="output", delta="F" * 10)
        self.tool(thread, foreground, revision=2, status="completed")
        self.tool(thread, background, revision=2, status="completed")
        items = self.provider.items[thread]
        self.assertIn(item_key(background, "tool"), items)
        self.assertIn(item_key(foreground, "tool"), items)
        self.assertEqual(items[item_key(foreground, "tool")]["visibleOutput"], "F" * 10)
        self.assertEqual(items[item_key(background, "tool")]["visibleOutput"], "B" * 10)
        self.finish(thread, foreground, item_id="second")
        results = {turn["id"]: next(item["result"] for item in turn["items"] if item["id"] == "tool")
                   for turn in self.turns(thread)}
        self.assertEqual(results, {background: "B" * 10, foreground: "F" * 10})

    def test_saved_item_only_keys_are_rekeyed_by_turn(self):
        from agent_coord.muse_code import scoped_items
        native = {"itemId": "tool", "turnId": "turn", "kind": "toolCall"}
        self.assertEqual(scoped_items({"tool": native}), {item_key("turn", "tool"): native})

    def test_replay_keeps_reused_item_ids_in_their_turns(self):
        collector = _MuseReplayCollector("thread", MuseRPC._item)
        for turn_id, text in (("one", "first"), ("two", "second")):
            collector.observe_native_item({"itemId": "answer", "turnId": turn_id, "kind": "agentMessage",
                                           "revision": 1, "status": "completed", "text": text})
            collector.observe_event({"method": "turn/completed", "params": {"turnId": turn_id, "terminal": "completed"}})
        turns = collector.finalize()
        self.assertEqual([turn["items"][0]["text"] for turn in turns], ["first", "second"])


class NativeJournalReconstructionTests(MuseReliabilityCase):
    """agent-coord-9s0y: journaled native Muse frames reconstruct their items."""

    def journal_thread(self):
        """A conversation no session owns: a session's background save retires an
        earlier version's journal, which would race these appended frames."""
        return f"journal-{self._testMethodName}"

    def frames(self, turn_id):
        return [
            {"method": "turn/started", "params": {"sessionId": "native", "turnId": turn_id}},
            {"method": "item/started", "params": {"sessionId": "native", "item": {
                "itemId": "tool", "turnId": turn_id, "kind": "toolCall", "tool": "bash", "revision": 1,
                "status": "inProgress", "args": "{\"command\": \"ls\"}"}}},
            *({"method": "item/delta", "params": {"sessionId": "native", "itemId": "tool", "field": "output",
                                                  "delta": "line\n"}} for _ in range(3)),
            {"method": "item/started", "params": {"sessionId": "native", "item": {
                "itemId": "answer", "turnId": turn_id, "kind": "agentMessage", "revision": 1, "status": "inProgress"}}},
            {"method": "item/delta", "params": {"sessionId": "native", "itemId": "answer", "field": "text", "delta": "Do"}},
            {"method": "item/delta", "params": {"sessionId": "native", "itemId": "answer", "field": "text", "delta": "ne"}},
        ]

    def test_live_journal_native_frames_reconstruct_items(self):
        thread = self.journal_thread()
        transcripts = self.store.transcripts
        for frame in self.frames("turn-1"):
            transcripts.append_live(thread, frame)
        turn = transcripts.reconstruct_live_turn(thread)
        self.assertEqual(turn["id"], "turn-1")
        items = {item["id"]: item for item in turn["items"]}
        self.assertEqual(items["tool"]["type"], "mcpToolCall")
        self.assertEqual(items["tool"]["arguments"], {"command": "ls"})
        self.assertEqual(items["tool"]["result"], "line\n" * 3)
        self.assertEqual((items["answer"]["type"], items["answer"]["text"]), ("agentMessage", "Done"))

    def test_transport_stream_native_frames_reconstruct_items(self):
        import json
        thread = self.journal_thread()
        transcripts = self.store.transcripts
        for frame in self.frames("turn-2"):
            transcripts.append_live(thread, {"stream": "stdout", "data": json.dumps(frame)})
        turn = transcripts.reconstruct_live_turn(thread)
        items = {item["id"]: item for item in turn["items"]}
        self.assertEqual(set(items), {"tool", "answer"})
        self.assertEqual(items["tool"]["result"], "line\n" * 3)

    def test_a_completed_snapshot_is_authoritative_and_older_revisions_are_ignored(self):
        thread = self.journal_thread()
        transcripts = self.store.transcripts
        frames = self.frames("turn-3") + [
            {"method": "item/completed", "params": {"sessionId": "native", "item": {
                "itemId": "tool", "turnId": "turn-3", "kind": "toolCall", "tool": "bash", "revision": 3,
                "status": "completed", "visibleOutput": "final"}}},
            {"method": "item/updated", "params": {"sessionId": "native", "item": {
                "itemId": "tool", "turnId": "turn-3", "kind": "toolCall", "tool": "bash", "revision": 2,
                "status": "inProgress", "visibleOutput": "stale"}}},
        ]
        for frame in frames:
            transcripts.append_live(thread, frame)
        item = next(item for item in transcripts.reconstruct_live_turn(thread)["items"] if item["id"] == "tool")
        self.assertEqual((item["status"], item["result"]), ("completed", "final"))

    def test_native_user_messages_are_not_duplicated(self):
        thread = self.journal_thread()
        transcripts = self.store.transcripts
        base = {"id": "turn-4", "status": "inProgress", "items": [
            {"id": "local-user", "type": "userMessage", "content": [{"type": "text", "text": "Hi"}]}]}
        transcripts.append_live(thread, {"method": "item/completed", "params": {"sessionId": "native", "item": {
            "itemId": "native-user", "turnId": "turn-4", "kind": "userMessage", "revision": 1,
            "status": "completed", "content": [{"type": "text", "text": "Hi"}]}}})
        turn = transcripts.reconstruct_live_turn(thread, base)
        self.assertEqual([item["id"] for item in turn["items"]], ["local-user"])


class CompactionCapabilityTests(MuseReliabilityCase):
    """/compact works on cold and handover-retained Muse threads."""

    def established(self):
        thread = self.create()
        turn = self.send(thread)
        self.finish(thread, turn)
        return thread

    def test_versions(self):
        self.assertEqual(parse_version("Muse Code 1.4.28 (1.4.28-R10562.1)"), (1, 4, 28))
        self.assertTrue(supports_native_compaction("1.4.28"))
        self.assertTrue(supports_native_compaction("1.5.0"))
        self.assertFalse(supports_native_compaction("1.4.27"))
        self.assertFalse(supports_native_compaction(None))

    def test_live_host_version_is_saved_and_survives_a_cold_restart(self):
        thread = self.established()
        self.assertIs(self.provider.supports_compaction(thread), True)
        self.provider._shutdown(thread)
        self.assertNotIn(thread, self.provider.connections)
        cold = MuseRPC(self.store, lambda message: None, connection_factory=self.factory)
        self.addCleanup(cold.close)
        self.assertIs(cold.supports_compaction(thread), True)
        self.assertIs(self.sessions._record(thread)["supports_compaction"], True)

    def test_an_unsaved_established_session_infers_from_the_installed_runtime(self):
        thread = self.established()
        with self.store._connection() as db:
            db.execute("UPDATE muse_sessions SET options_json = NULL WHERE thread_id = ?", (thread,))
        for version, expected in (((1, 4, 28), True), ((1, 4, 20), None), (None, None)):
            cold = MuseRPC(self.store, lambda message: None, connection_factory=self.factory)
            self.addCleanup(cold.close)
            with patch("agent_coord.muse_code.installed_version", return_value=version):
                self.assertIs(cold.supports_compaction(thread), expected)

    def test_a_session_without_a_first_turn_is_unknown(self):
        thread = self.create()
        self.assertIsNone(self.provider.supports_compaction(thread))

    def test_a_host_without_session_compact_is_saved_as_unsupported(self):
        thread = self.established()
        self.connection_class.compact_reply = ACPError("Method not found", -32601)
        self.addCleanup(setattr, self.connection_class, "compact_reply", "accepted")
        with self.assertRaises(Exception):
            self.sessions.submit(thread, {"message": "/compact"})
        cold = MuseRPC(self.store, lambda message: None, connection_factory=self.factory)
        self.addCleanup(cold.close)
        self.assertIs(cold.supports_compaction(thread), False)
        self.assertNotIn(thread, self.sessions.active)

    def test_manual_compact_on_a_cold_thread_holds_input_until_the_compaction_item(self):
        thread = self.established()
        last_turn = self.connection(thread).turn
        self.provider._shutdown(thread)
        result = self.sessions.submit(thread, {"message": "/compact keep decisions"})
        self.assertEqual(result["command"]["name"], "/compact")
        compact = [params for method, params in self.connection(thread).calls if method == "session/compact"]
        self.assertEqual(compact[-1]["instructions"], "keep decisions")
        self.assertIn(thread, self.sessions.active)
        self.assertTrue(self.provider.compacting(thread))
        held = self.sessions.submit(thread, {"message": "After compaction"})
        self.assertEqual(held.get("queuedReason"), "compaction")
        # Reconciling with the provider (as the queue does before delivery) keeps the hold.
        self.assertTrue(self.sessions.read(thread)["running"])
        self.assertIn(thread, self.sessions.active)
        self.assertEqual(self.provider._history(thread, include_turns=False)["status"], {"type": "active"})
        self.assertNotIn("turn/start", [method for method, _ in self.connection(thread).calls])
        self.event(thread, "item/completed", item={"itemId": "compaction", "turnId": last_turn, "kind": "compaction",
                   "revision": 2, "status": "completed", "outcome": "compacted", "tokensBefore": 900, "tokensAfter": 100})
        self.wait_for(lambda: "turn/start" in [method for method, _ in self.connection(thread).calls],
                      "the held message")
        self.assertFalse(self.provider.compacting(thread))
        self.assertEqual(self.provider.context_used[thread], 100)


class AutomaticCompactionTests(MuseReliabilityCase):
    """Native session/compact after an ordinary completed turn at or above the threshold."""

    def compactions(self, thread):
        return [params for connection in self.connections for method, params in connection.calls
                if method == "session/compact" and connection.options.get("threadId") == thread]

    def turn(self, thread, *, used, message="Work"):
        turn = self.send(thread, message)
        self.finish(thread, turn, item_id="answer-" + turn, used=used)
        return turn

    def settle_compaction(self, thread, turn, *, outcome="compacted", after=50_000):
        self.event(thread, "item/completed", item={"itemId": "compaction-" + turn, "turnId": turn, "kind": "compaction",
                   "revision": 2, "status": "completed", "outcome": outcome, "tokensAfter": after})
        self.settle(thread)

    def test_threshold_setting(self):
        self.assertEqual(auto_compact_threshold(), 400_000)
        for raw, expected in (("0", 0), ("250_000", 250_000), ("invalid", 400_000), ("-5", 0)):
            with patch.dict(os.environ, {AUTO_COMPACT_ENVIRONMENT: raw}):
                self.assertEqual(auto_compact_threshold(), expected)

    def test_below_threshold_never_compacts(self):
        thread = self.create()
        self.turn(thread, used=THRESHOLD - 1)
        self.assertEqual(self.compactions(thread), [])
        self.assertNotIn(thread, self.sessions.active)

    def test_compacts_after_a_long_turn_and_holds_queued_work_until_it_ends(self):
        thread = self.create()
        turn = self.turn(thread, used=THRESHOLD)
        self.wait_for(lambda: self.compactions(thread), "automatic compaction")
        self.assertNotIn("instructions", self.compactions(thread)[0])
        self.assertIn(thread, self.sessions.active)
        held = self.sessions.submit(thread, {"message": "Queued during compaction"})
        self.assertEqual(held.get("queuedReason"), "compaction")
        self.assertTrue(self.sessions.read(thread)["running"])
        starts = lambda: [method for method, _ in self.connection(thread).calls].count("turn/start")
        self.assertEqual(starts(), 1)
        self.settle_compaction(thread, turn)
        self.wait_for(lambda: starts() == 2, "the queued message")
        self.assertEqual(self.provider.context_used[thread], 50_000)

    def test_disabled_by_zero(self):
        os.environ[AUTO_COMPACT_ENVIRONMENT] = "0"
        thread = self.create()
        self.turn(thread, used=THRESHOLD * 2)
        self.assertEqual(self.compactions(thread), [])

    def test_one_attempt_per_turn_and_backoff_after_an_ineffective_compaction(self):
        thread = self.create()
        turn = self.turn(thread, used=THRESHOLD)
        self.wait_for(lambda: len(self.compactions(thread)) == 1, "first compaction")
        self.settle_compaction(thread, turn, outcome="failed", after=None)
        self.assertNotIn(thread, self.sessions.active)
        # Not paused, no failure notification, and no retry at the same occupancy.
        self.assertEqual(self.sessions.queue.list(thread), [])
        turn = self.turn(thread, used=THRESHOLD + 1)
        self.assertEqual(len(self.compactions(thread)), 1)
        # Growth by a quarter of the threshold past the failed attempt compacts again.
        turn = self.turn(thread, used=THRESHOLD + THRESHOLD // 4)
        self.wait_for(lambda: len(self.compactions(thread)) == 2, "second compaction")
        self.settle_compaction(thread, turn, after=THRESHOLD + 10)
        # Still above the threshold afterwards: wait for another quarter of growth.
        self.turn(thread, used=THRESHOLD + 20)
        self.assertEqual(len(self.compactions(thread)), 2)

    def test_a_noop_reply_releases_the_hold_immediately(self):
        self.connection_class.compact_reply = "noop"
        self.addCleanup(setattr, self.connection_class, "compact_reply", "accepted")
        thread = self.create()
        self.turn(thread, used=THRESHOLD)
        self.wait_for(lambda: self.compactions(thread), "automatic compaction")
        self.settle(thread)
        self.assertNotIn(thread, self.sessions.active)
        self.assertFalse(self.provider.compacting(thread))
        self.turn(thread, used=THRESHOLD)
        self.assertEqual(len(self.compactions(thread)), 1)

    def test_a_rejected_start_backs_off_without_holding_the_thread(self):
        self.connection_class.compact_reply = ACPError("session/compact rejected: run_active", -32030)
        self.addCleanup(setattr, self.connection_class, "compact_reply", "accepted")
        thread = self.create()
        self.turn(thread, used=THRESHOLD)
        self.wait_for(lambda: self.compactions(thread), "automatic compaction")
        self.settle(thread)
        self.assertNotIn(thread, self.sessions.active)
        self.assertFalse(self.provider.compacting(thread))
        self.turn(thread, used=THRESHOLD + 1)
        self.assertEqual(len(self.compactions(thread)), 1)

    def test_a_disconnect_during_compaction_releases_held_input(self):
        thread = self.create()
        self.turn(thread, used=THRESHOLD)
        self.wait_for(lambda: self.compactions(thread), "automatic compaction")
        self.assertIn(thread, self.sessions.active)
        self.connection(thread).callback({"method": "disconnected", "params": {"error": "gone"}})
        self.settle(thread)
        self.assertNotIn(thread, self.sessions.active)
        self.assertFalse(self.provider.compacting(thread))

    def test_background_work_and_pending_requests_defer_compaction(self):
        thread = self.create()
        turn = self.send(thread, "Background")
        self.event(thread, "item/updated", item={"itemId": "workflow", "turnId": turn, "kind": "workflow",
                   "revision": 1, "status": "inProgress", "fallbackText": "Workflow"})
        self.finish(thread, turn, used=THRESHOLD * 2)
        self.assertEqual(self.compactions(thread), [])

    def test_occupancy_after_a_restart_comes_from_saved_usage(self):
        thread = self.create()
        self.turn(thread, used=THRESHOLD - 1)
        self.event(thread, "session/contextUsage", usedTokens=THRESHOLD + 5, windowTokens=1_007_997, pressure="normal")
        self.sessions._await_persistence(thread)
        cold = MuseRPC(self.store, lambda message: None, connection_factory=self.factory)
        self.addCleanup(cold.close)
        cold.options[thread] = {}
        self.assertEqual(cold._context_used(thread), THRESHOLD + 5)


if __name__ == "__main__":
    unittest.main()
