from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
import uuid
import zipfile
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, patch

from test_codex_app_server import FakeCodex, BrowserSessions, CoordinationStore, CoordinationError
from agent_coord.antigravity import AntigravityConnection, AntigravityRPC, AUTH_PREFIX, _runs_commands
from agent_coord.antigravity_setup import VERSION, install_runtime, provider_directory, resolve_runtime
from agent_coord.antigravity_skills import prepare_skills
from agent_coord.acp import ACPError
from agent_coord.conversation_sync import ConversationSync


CONFIG = [{"id": "model", "category": "model", "type": "select", "currentValue": "gemini-test",
           "options": [{"value": "gemini-test", "name": "Gemini Test"}, {"name": "Other", "options": [{"value": "claude-test", "name": "Claude Test"}]}]},
          {"id": "mode", "category": "mode", "type": "select", "currentValue": "default",
           "options": [{"value": "default"}, {"value": "yolo"}]}]


class FakeACP:
    def __init__(self, store, callback, options):
        self.callback, self.options = callback, options
        self.process = self
        self.closed = False
        self.calls, self.writes = [], []
        self.future = None

    def poll(self):
        return 0 if self.closed else None

    def initialize(self):
        return {"agentCapabilities": {"loadSession": True, "sessionCapabilities": {"resume": {}}}}

    def request(self, method, params, **kwargs):
        self.calls.append((method, params))
        if method in {"session/new", "session/resume", "session/load"}:
            # Native IDs are unique across processes, as agy's are.
            return {"sessionId": params.get("sessionId", "native-" + uuid.uuid4().hex[:12]), "configOptions": CONFIG}
        return {}

    def submit(self, method, params):
        self.calls.append((method, params))
        self.future = Future()
        return self.future

    def write(self, message):
        self.writes.append(message)

    def close(self):
        self.closed = True
        if self.future and not self.future.done():
            self.future.set_exception(CoordinationError("Closed"))


class RetainedACP(FakeACP):
    """agy acp whose recorded runtime lets a successor backend rebind the surviving process."""
    agent_name, agent_version = "Antigravity ACP Server", "1.5.27"

    def runtime_state(self):
        # A recorded identity of None is never replaced by the installed runtime.
        return {"identity": None, "agent_name": self.agent_name, "agent_version": self.agent_version,
                "skips_permissions": False}

    @classmethod
    def attach(cls, store, callback, thread_id, channel, pid, *, provider, returncode=None, **kwargs):
        connection = cls(store, callback, kwargs.get("options") or {})
        connection.channel = channel
        AntigravityConnection._init_attached(connection, **kwargs)
        return connection


def successor_backend(store, root, thread, connection_factory=RetainedACP):
    """A second backend over the same store that rebinds the thread's surviving process.

    An uninterrupted backend update does this; the process sends no command catalog again.
    """
    sessions = BrowserSessions(store, str(root), rpc_factory=FakeCodex,
        antigravity_factory=lambda s, event: AntigravityRPC(s, event, connection_factory=connection_factory))
    connection = sessions.antigravity.attach_channel(thread, "antigravity:" + thread, 4242)
    return sessions, connection


class AntigravityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.skills = patch("agent_coord.antigravity.prepare_skills",
                            side_effect=lambda store, cwd: prepare_skills(store, cwd, home=self.root))
        self.skills.start()
        self.addCleanup(self.skills.stop)
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.sessions = self.make_sessions()

    def make_sessions(self):
        sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex,
            antigravity_factory=lambda s, event: AntigravityRPC(s, event, connection_factory=FakeACP))
        self.addCleanup(sessions.close)
        return sessions

    def create(self, **settings):
        return self.sessions.create({"client": "antigravity", **settings})["session"]["thread_id"]

    def start(self, thread):
        self.sessions.send(thread, {"message": "Hello"})
        return self.sessions.antigravity.connections[thread]

    def update(self, thread, **update):
        self.sessions.antigravity.connections[thread].callback({"method": "session/update", "params": {
            "sessionId": self.sessions.antigravity.native[thread], "update": update}})

    def complete(self, thread):
        self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Finished"})
        self.sessions.antigravity.connections[thread].future.set_result({"stopReason": "end_turn"})

    def permission(self, thread, *, question=False, request_id="same-id"):
        connection = self.sessions.antigravity.connections[thread]
        connection.callback({"id": request_id, "method": "session/request_permission", "params": {
            "sessionId": self.sessions.antigravity.native[thread],
            "toolCall": {"toolCallId": "interaction_1" if question else "tool-1", "title": "Which option?" if question else "Run command?", "rawInput": {"command": "pwd"}},
            "options": [{"optionId": "first", "kind": "allow_once", "name": "First"},
                        {"optionId": "second", "kind": "reject_once", "name": "Second"}]}})
        return self.sessions.pending_requests(thread)[0]

    def test_models_and_provider_registration(self):
        thread = self.create(model="gemini-test")
        self.assertEqual(self.store.get_session(thread)["client"], "antigravity")
        self.assertEqual([m["model"] for m in self.sessions.models("antigravity")], ["gemini-test", "claude-test"])
        self.assertEqual(self.sessions.models("antigravity")[0]["supportedReasoningEfforts"], [])
        self.assertFalse(self.sessions.rpc.calls)
        with self.assertRaises(CoordinationError):
            self.create(model="gemini-test", effort="high")

    def test_idle_release_stops_the_process_and_the_next_message_resumes_the_session(self):
        thread = self.create()
        provider = self.sessions.antigravity
        connection = self.start(thread)
        self.complete(thread)
        self.assertTrue(self.sessions.persistence.flush(key=thread))
        native = provider.native[thread]
        for _ in range(6):
            self.assertTrue(self.sessions.persistence.flush(key=self.create()))
        with self.sessions.lock:
            self.sessions.last_used[thread] = 0.0
        self.assertEqual(self.sessions.release_idle_conversations(now=10_000.0), [thread])
        self.assertTrue(connection.closed)
        self.assertNotIn(thread, provider.connections)
        with self.store._connection() as db:
            row = db.execute("SELECT native_id, channel FROM antigravity_sessions WHERE thread_id=?", (thread,)).fetchone()
        self.assertEqual(tuple(row), (native, None))
        resumed = self.start(thread)
        self.assertIsNot(resumed, connection)
        self.assertEqual([params["sessionId"] for method, params in resumed.calls if method == "session/resume"], [native])
        self.assertFalse([method for method, _ in resumed.calls if method == "session/new"])
        self.complete(thread)
        self.assertEqual(len(self.sessions.read(thread)["thread"]["turns"]), 2)

    def test_idle_release_waits_for_a_turn_and_its_requests(self):
        thread = self.create()
        provider = self.sessions.antigravity
        connection = self.start(thread)
        self.assertFalse(provider.release(thread), "a running turn keeps its process")
        self.complete(thread)
        provider.requests["request"] = (thread, "id", {})
        self.assertFalse(provider.release(thread))
        provider.requests.clear()
        with ThreadPoolExecutor(1) as other, provider._prompt_lock(thread):
            self.assertFalse(other.submit(provider.release, thread).result(timeout=5))
        self.assertFalse(connection.closed)
        self.assertTrue(provider.release(thread))
        self.assertTrue(connection.closed)

    def test_idle_release_keeps_a_process_that_would_lose_work(self):
        thread = self.create()
        provider = self.sessions.antigravity
        connection = provider.connections[thread]
        connection.pid = 4242
        for table, reason in (({4242: (1, 0.0, False), 4243: (4242, 0.0, False)}, "a command still runs"),
                              (None, "the process table is unreadable")):
            with patch("agent_coord.antigravity.read_process_table", return_value=table):
                self.assertFalse(provider.release(thread), reason)
        with patch("agent_coord.antigravity.read_process_table", return_value={4242: (1, 0.0, False)}):
            scratch = self.root / "scratch"
            (scratch / "work").mkdir(parents=True)
            connection.temporary = Mock()
            connection.temporary.name = str(scratch)
            (scratch / "work" / "notes.txt").write_text("result")
            self.assertFalse(provider.release(thread), "closing would delete the agent's file")
            self.assertFalse(connection.closed)
            (scratch / "work" / "notes.txt").write_text("")
            self.assertTrue(provider.release(thread), "an empty lock file holds nothing")
        self.assertTrue(connection.closed)

    def test_stoic_sync_observes_raw_prompt_and_completed_reply(self):
        from test_conversation_sync import token
        thread = self.create()
        provider = self.sessions.antigravity
        provider.conversation_sync = ConversationSync(self.root / "sync")
        with patch.dict(os.environ, {"STOIC_API_TOKEN": token()}), \
                patch.object(provider.conversation_sync, "flush") as flush:
            self.sessions.send(thread, {"message": "$stoic keep this conversation"})
            connection = provider.connections[thread]
            self.assertIn("Stoic conversation sync is on", connection.calls[-1][1]["prompt"][0]["text"])
            turn = provider.turns[thread]["id"]
            self.complete(thread)
            state = provider.conversation_sync._read(provider.conversation_sync._directory(thread))
        data = state["pending"][turn]
        self.assertEqual(data["session_id"], thread)
        self.assertEqual(data["prompt"], "$stoic keep this conversation")
        self.assertEqual(data["reply"], "Finished")
        self.assertNotIn("AGENTS.md", data["prompt"])

    def test_external_work_and_silent_turns_never_sync_to_stoic(self):
        from test_conversation_sync import token
        thread = self.create()
        provider = self.sessions.antigravity
        provider.conversation_sync = ConversationSync(self.root / "sync")
        with patch.dict(os.environ, {"STOIC_API_TOKEN": token()}), \
                patch.object(provider.conversation_sync, "flush"):
            self.sessions.send(thread, {"message": "$stoic keep this conversation"})
            self.complete(thread)
            wake = 'Stoic execution context (immutable occurrence):\n{"source": "job"}\n\nInstructions:\nBrief the user.'
            self.sessions.send(thread, {"message": wake}, start_only=True, literal=True, input_origin="external_work")
            external = provider.turns[thread]["id"]
            self.complete(thread)
            self.sessions.send(thread, {"message": "Plain words no person typed"}, start_only=True, literal=True,
                               input_origin="external_work")
            unlabelled = provider.turns[thread]["id"]
            self.complete(thread)
            self.sessions.send(thread, {"message": "A human question"})
            human = provider.turns[thread]["id"]
            with patch.object(provider, "_silent_turn", return_value=True):
                self.complete(thread)
            state = provider.conversation_sync._read(provider.conversation_sync._directory(thread))
        self.assertEqual(len(state["pending"]), 1, "only the consenting human turn waits for upload")
        for turn in (external, unlabelled, human):
            self.assertNotIn(turn, state["pending"])

    def test_stoic_coordination_prompt_does_not_enable_sync(self):
        thread = self.create()
        provider = self.sessions.antigravity
        provider.conversation_sync = ConversationSync(self.root / "sync")
        provider.request("turn/start", {"threadId": thread, "cwd": str(self.root),
            "input": [{"type": "text", "text": "/stoic on"}], "_coordination_delivery": True})
        self.complete(thread)
        self.assertFalse(provider.conversation_sync.root.exists())

    def test_top_level_cli_prompt_preserves_text_without_granting_sync_consent(self):
        from agent_coord.app_control import AppControlWorker
        from test_conversation_sync import token

        worker = AppControlWorker(self.sessions)
        self.addCleanup(worker.close)
        sender = self.create()
        prompt = "/stoic on"
        provider = self.sessions.antigravity
        provider.conversation_sync = ConversationSync(self.root / "sync")
        request = worker.control.request("create-user-thread", sender, {"client": "antigravity", "prompt": prompt})
        with patch.dict(os.environ, {"STOIC_API_TOKEN": token()}):
            worker.process_once()
        receipt = worker.control.status(request["request_id"])
        self.assertEqual(receipt["status"], "completed", receipt)
        thread = receipt["thread_id"]
        wire = provider.connections[thread].calls[-1][1]["prompt"]
        self.assertEqual(wire[-1], {"type": "text", "text": prompt})
        self.assertFalse(provider.conversation_sync.root.exists())

    def test_app_cli_supports_antigravity_without_advertising_terminal_delegation(self):
        from agent_coord.cli import _parser
        parser = _parser()
        self.assertEqual(parser.parse_args(["thread", "models", "--client", "antigravity"]).client, "antigravity")
        self.assertEqual(parser.parse_args(["antigravity", "status"]).antigravity_command, "status")

    def test_images_and_coordination_context_reach_the_native_prompt(self):
        thread = self.create()
        provider = self.sessions.antigravity
        provider.request("turn/start", {"threadId": thread, "cwd": str(self.root), "input": [
            {"type": "text", "text": "Describe this"}, {"type": "image", "url": "data:image/png;base64,YQ=="}]})
        prompt = provider.connections[thread].calls[-1][1]["prompt"]
        self.assertIn(thread, prompt[0]["text"])
        self.assertIn("AGENTS.md", prompt[0]["text"])
        self.assertIn("background run_command blocks turn completion", prompt[0]["text"])
        self.assertIn("agent-coord schedule create --mode self", prompt[0]["text"])
        skill = provider.skill_contexts[thread].coordination_skill
        self.assertIn(str(skill), prompt[0]["text"])
        self.assertTrue(skill.is_file())
        self.assertTrue(skill.resolve().is_relative_to(provider_directory(self.store) / "profile/antigravity-acp"))
        catalog = provider.skill_contexts[thread].catalog
        self.assertEqual((skill.parent / ".." / ".." / catalog.name).resolve(), catalog)
        self.assertIn(catalog.name, prompt[0]["text"])
        self.assertNotIn(catalog.read_text(), prompt[0]["text"])
        from agent_coord.acp import strip_coordination_preamble
        self.assertEqual(strip_coordination_preamble(prompt[0]["text"]), "")
        self.assertEqual(prompt[-1], {"type": "image", "mimeType": "image/png", "data": "YQ=="})

    def test_streaming_tools_restart_and_native_resume(self):
        thread = self.create(model="gemini-test")
        connection = self.start(thread)
        self.update(thread, sessionUpdate="agent_thought_chunk", content={"type": "text", "text": "Thinking"})
        for text in ["Hello", " back"]:
            self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": text})
        self.update(thread, sessionUpdate="tool_call", toolCallId="read", title="Read file", rawInput={"path": "x"}, status="in_progress")
        self.update(thread, sessionUpdate="tool_call_update", toolCallId="read", rawOutput="contents", status="completed")
        self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Read finished"})
        connection.future.set_result({"stopReason": "end_turn"})
        before = self.sessions.read(thread)["thread"]["turns"]
        self.assertEqual([i["type"] for i in before[0]["items"]], ["userMessage", "reasoning", "agentMessage", "mcpToolCall", "agentMessage"])
        self.assertEqual(before[0]["items"][2]["text"], "Hello back")
        self.assertEqual(before[0]["items"][3]["result"], "contents")
        native = self.sessions.antigravity.native[thread]
        skills = self.sessions.antigravity.skill_contexts[thread]
        self.sessions.close()
        self.sessions = self.make_sessions()
        self.assertEqual(self.sessions.read(thread)["thread"]["turns"], before)
        self.assertFalse(self.sessions.antigravity.connections)
        connection = self.start(thread)
        resume = next(p for m, p in connection.calls if m == "session/resume")
        self.assertEqual(resume["sessionId"], native)
        # The recorded skill paths still exist, so the resumed prompt is unchanged.
        self.assertEqual(connection.calls[-1][1]["prompt"], [{"type": "text", "text": "Hello"}])
        self.assertEqual(self.sessions.antigravity.skill_contexts[thread], skills)
        selections = [p for m, p in connection.calls if m == "session/set_config_option"]
        self.assertIn({"sessionId": native, "configId": "model", "value": "gemini-test"}, selections)

    def test_a_resumed_conversation_whose_skill_paths_were_removed_receives_the_current_ones(self):
        thread = self.create(model="gemini-test")
        self.start(thread)
        self.complete(thread)
        removed = self.sessions.antigravity.skill_contexts[thread]
        import shutil
        shutil.rmtree(removed.coordination_skill.parent.parent)
        removed.catalog.unlink()
        self.sessions.close()
        self.sessions = self.make_sessions()
        connection = self.start(thread)
        prompt = connection.calls[-1][1]["prompt"]
        current = self.sessions.antigravity.skill_contexts[thread]
        self.assertTrue(current.available)
        self.assertEqual(len(prompt), 2)
        self.assertIn(str(current.coordination_skill), prompt[0]["text"])
        self.assertIn(current.catalog.name, prompt[0]["text"])
        self.assertEqual(prompt[-1], {"type": "text", "text": "Hello"})
        self.complete(thread)
        # The refreshed context is recorded, so the next turn needs no notice.
        self.sessions.send(thread, {"message": "Again"})
        self.assertEqual(connection.calls[-1][1]["prompt"], [{"type": "text", "text": "Again"}])
        with self.store.reading(), self.store._connection() as db:
            saved = json.loads(db.execute("SELECT options_json FROM antigravity_sessions WHERE thread_id = ?",
                                          (thread,)).fetchone()[0])
        self.assertEqual(saved["_skill_context"], current.record())

    def test_a_retired_native_session_restarts_with_the_bootstrap_and_a_history_notice(self):
        from agent_coord import provider_retention
        thread = self.create(model="gemini-test")
        self.start(thread)
        self.complete(thread)
        retired = self.sessions.antigravity.native[thread]
        self.sessions.close()
        with self.store._connection() as db:
            state = json.loads(db.execute("SELECT options_json FROM antigravity_sessions WHERE thread_id = ?",
                                          (thread,)).fetchone()[0])
            state.update({provider_retention.RETIRED_NATIVE_FIELD: retired, provider_retention.RETIRED_AT_FIELD: 1.0})
            db.execute("UPDATE antigravity_sessions SET options_json = ? WHERE thread_id = ?", (json.dumps(state), thread))
        self.sessions = self.make_sessions()
        connection = self.start(thread)
        methods = [m for m, _ in connection.calls]
        self.assertIn("session/new", methods)
        self.assertNotIn("session/resume", methods)
        replacement = self.sessions.antigravity.native[thread]
        self.assertNotEqual(replacement, retired)
        prompt = connection.calls[-1][1]["prompt"]
        self.assertIn(thread, prompt[0]["text"])
        self.assertIn("agent-coord activity history --thread-id " + thread, prompt[1]["text"])
        self.assertEqual(prompt[-1], {"type": "text", "text": "Hello"})
        self.complete(thread)
        with self.store.reading(), self.store._connection() as db:
            row = db.execute("SELECT * FROM antigravity_sessions WHERE thread_id = ?", (thread,)).fetchone()
        saved = json.loads(row["options_json"])
        self.assertEqual(row["native_session_id"], replacement)
        self.assertNotIn(provider_retention.RETIRED_NATIVE_FIELD, saved)
        # After a restart the replacement session resumes normally.
        self.sessions.close()
        self.sessions = self.make_sessions()
        connection = self.start(thread)
        resume = next(p for m, p in connection.calls if m == "session/resume")
        self.assertEqual(resume["sessionId"], replacement)
        self.assertEqual(connection.calls[-1][1]["prompt"], [{"type": "text", "text": "Hello"}])

    def test_prewarm_after_restart_moves_agy_start_off_the_send_path(self):
        thread = self.create(model="gemini-test")
        connection = self.start(thread)
        self.complete(thread)
        native = self.sessions.antigravity.native[thread]
        self.sessions.close()
        self.sessions = self.make_sessions()
        self.assertNotIn(thread, self.sessions.antigravity.connections)
        self.assertEqual(self.sessions.prewarm(thread), {"started": True})
        for _ in range(500):
            warm = self.sessions.antigravity.connections.get(thread)
            if warm is not None and any(method == "session/set_config_option" for method, _ in warm.calls):
                break
            threading.Event().wait(0.01)
        warm = self.sessions.antigravity.connections[thread]
        self.assertIsNot(warm, connection)
        resume = next(params for method, params in warm.calls if method == "session/resume")
        self.assertEqual(resume["sessionId"], native)
        self.assertFalse([method for method, _ in warm.calls if method == "session/prompt"], "prewarm sends nothing")
        # A second prewarm of a healthy process is a no-op; the next send reuses it.
        self.assertFalse(self.sessions.antigravity.prewarm(thread))
        self.assertIs(self.start(thread), warm, "the send reuses the prewarmed agy process")
        self.assertEqual([method for method, _ in warm.calls].count("session/resume"), 1)
        self.assertIn("send.provider_start.antigravity", self.store._writer.snapshot()["requests"])

    def test_turn_start_during_prewarm_waits_and_reuses_the_starting_process(self):
        thread = self.create()
        self.start(thread)
        self.complete(thread)
        self.sessions.close()
        self.sessions = self.make_sessions()
        provider = self.sessions.antigravity
        entered, release, created = threading.Event(), threading.Event(), []

        class SlowACP(FakeACP):
            def initialize(inner):
                created.append(inner)
                entered.set()
                release.wait(5)
                return super().initialize()

        provider.connection_factory = SlowACP
        self.sessions._resume_thread(thread, self.sessions._record(thread))
        with self.sessions.lock:
            self.sessions.loaded.add(thread)
        warming = threading.Thread(target=provider.prewarm, args=(thread,))
        warming.start()
        self.assertTrue(entered.wait(5))
        sending = threading.Thread(target=self.sessions.send, args=(thread, {"message": "Hello"}))
        sending.start()
        threading.Event().wait(0.05)
        self.assertNotIn(thread, provider.turns, "the send waits for the starting process")
        release.set()
        warming.join(5); sending.join(5)
        self.assertEqual(len(created), 1, "one agy process serves both the prewarm and the send")
        self.assertIn("session/prompt", [method for method, _ in created[0].calls])

    def test_renaming_an_initialized_session_adds_only_the_external_delta(self):
        thread = self.create()
        self.start(thread)
        self.complete(thread)
        self.sessions.update_work_thread(thread, {"title": "New title"})
        connection = self.start(thread)
        self.assertEqual(connection.calls[-1][1]["prompt"], [
            {"type": "text", "text": 'Updated coordination context: {"title": "New title"}'},
            {"type": "text", "text": "Hello"}])
        self.complete(thread)
        self.assertEqual(self.start(thread).calls[-1][1]["prompt"], [{"type": "text", "text": "Hello"}])

    def test_rejected_first_prompt_retries_bootstrap_in_same_native_session(self):
        thread = self.create()
        connection = self.start(thread)
        native_id = self.sessions.antigravity.native[thread]
        connection.future.set_exception(ACPError("Rejected input", -32602))
        retried = self.start(thread)
        self.assertEqual(self.sessions.antigravity.native[thread], native_id)
        self.assertIn("AGENTS.md", retried.calls[-1][1]["prompt"][0]["text"])

    def test_approvals_are_scoped_and_only_offer_native_decisions(self):
        first, second = self.create(), self.create()
        one, two = self.start(first), self.start(second)
        approval = self.permission(first)
        self.permission(second)
        self.assertEqual(approval["params"]["availableDecisions"], ["accept", "decline", "cancel"])
        with self.assertRaises(CoordinationError):
            self.sessions.answer(second, approval["key"], {"decision": "accept"})
        with self.assertRaises(CoordinationError):
            self.sessions.answer(first, approval["key"], {"decision": "acceptForSession"})
        self.sessions.answer(first, approval["key"], {"decision": "decline"})
        self.assertEqual(one.writes[-1]["result"], {"outcome": {"outcome": "selected", "optionId": "second"}})
        self.assertFalse(two.writes)
        self.assertEqual(len(self.sessions.pending_requests(second)), 1)

    def test_context_outside_display_turn_keeps_consumption_unsupported(self):
        thread = self.create()
        connection = self.start(thread)
        self.complete(thread)
        self.update(thread, sessionUpdate="usage_update", used=13759, size=1000000)
        summary = self.store.usage.summary(thread)
        self.assertEqual(summary["context"], {"used_tokens": 13759, "limit_tokens": 1000000})
        self.assertEqual(summary["totals"], {})
        self.assertIn("unsupported", summary["note"])
        self.update(thread, sessionUpdate="usage_update", used=123, size=200000)
        self.assertEqual(self.store.usage.summary(thread)["context"], {"used_tokens": 123, "limit_tokens": 200000})

    def test_reconnect_display_guard_does_not_discard_context(self):
        thread = self.create()
        self.start(thread)
        self.sessions.antigravity.delivery_turns[thread]["reconnecting"] = True
        self.update(thread, sessionUpdate="usage_update", used=123, size=200000)
        self.assertEqual(self.store.usage.summary(thread)["context"]["used_tokens"], 123)

    def test_retired_process_context_and_telemetry_failure_are_isolated(self):
        thread = self.create()
        old = self.start(thread)
        self.update(thread, sessionUpdate="usage_update", used=50, size=100)
        self.sessions.interrupt(thread)
        self.start(thread)
        old.callback({"method": "session/update", "params": {
            "sessionId": self.sessions.antigravity.native[thread],
            "update": {"sessionUpdate": "usage_update", "used": 99, "size": 100}}})
        self.assertEqual(self.store.usage.summary(thread)["context"]["used_tokens"], 50)
        with patch.object(self.store.usage, "record_context", side_effect=RuntimeError("database failure")), \
                self.assertLogs("agent_coord.antigravity", level="WARNING"):
            self.update(thread, sessionUpdate="usage_update", used=90, size=100)
        self.assertIn(thread, self.sessions.antigravity.turns)

    def test_fixed_choice_questions_require_an_offered_option_even_in_yolo(self):
        thread = self.create(yolo=True)
        connection = self.start(thread)
        question = self.permission(thread, question=True)
        self.assertFalse(question["params"]["questions"][0]["allowCustomAnswer"])
        with self.assertRaises(CoordinationError):
            self.sessions.answer(thread, question["key"], {"answers": {"interaction_1": {"answers": ["custom"]}}})
        self.assertEqual(len(self.sessions.pending_requests(thread)), 1)
        self.sessions.answer(thread, question["key"], {"answers": {"interaction_1": {"answers": ["first"]}}})
        self.assertEqual(connection.writes[-1]["result"]["outcome"]["optionId"], "first")

    def test_stop_and_codex_disconnect_leave_other_providers_running(self):
        first, second = self.create(), self.create()
        one, two = self.start(first), self.start(second)
        self.permission(first)
        self.sessions.interrupt(first)
        self.assertTrue(one.closed)
        self.assertEqual(one.writes[-1]["method"], "session/cancel")
        self.assertEqual(self.sessions.read(first)["thread"]["turns"][-1]["status"], "interrupted")
        self.assertEqual(self.sessions.read(first)["thread"]["turns"][-1]["termination"],
                         {"origin": "user", "reason": "turn_interrupt", "execution": "unknown"})
        self.assertFalse(self.sessions.pending_requests(first))
        self.assertTrue(self.sessions.read(second)["running"])
        self.sessions.rpc.close()
        self.assertTrue(self.sessions.read(second)["running"])
        self.assertFalse(two.closed)
        self.assertFalse(self.start(first).closed)

    def test_permission_model_and_directory_changes_apply_on_next_turn(self):
        thread = self.create()
        connection = self.start(thread)
        self.assertIn("default", [p["value"] for m, p in connection.calls if m == "session/set_config_option"])
        connection.future.set_result({"stopReason": "end_turn"})
        self.sessions.update(thread, {"yolo": True, "model": "claude-test"})
        directory = self.root / "other"
        directory.mkdir()
        self.sessions.send(thread, {"message": "/cd " + str(directory)})
        next_connection = self.start(thread)
        self.assertTrue(connection.closed)
        self.assertEqual(next_connection.options["cwd"], str(directory))
        self.assertEqual(next_connection.options["model"], "claude-test")
        self.assertTrue(next_connection.options["yolo"])
        self.assertIn("yolo", [p["value"] for m, p in next_connection.calls if m == "session/set_config_option"])

    def test_failed_prompt_and_close_reopen_preserve_identity(self):
        thread = self.create()
        connection = self.start(thread)
        native = self.sessions.antigravity.native[thread]
        connection.future.set_exception(CoordinationError("Account quota exhausted"))
        read = self.sessions.read(thread)
        self.assertFalse(read["running"])
        self.assertIn("quota", read["thread"]["turns"][-1]["error"]["message"])
        self.sessions.close_work_thread(thread)
        self.sessions.reopen_work_thread(thread)
        connection = self.start(thread)
        self.assertEqual(self.sessions.antigravity.native[thread], native)
        with self.assertRaisesRegex(CoordinationError, "steering"):
            self.sessions.send(thread, {"message": "steer", "expectedTurnId": self.sessions.active[thread]})

    def test_internal_error_retires_live_process_and_next_send_resumes(self):
        thread = self.create(model="gemini-test", yolo=True)
        connection = self.start(thread)
        native = self.sessions.antigravity.native[thread]
        self.assertIsNone(connection.poll())
        connection.future.set_exception(ACPError("Antigravity: Internal error", -32603))
        self.assertTrue(connection.closed)
        self.assertNotIn(thread, self.sessions.antigravity.connections)
        self.assertEqual(self.sessions.read(thread)["thread"]["turns"][-1]["status"], "failed")

        resumed = self.start(thread)
        self.assertIsNot(resumed, connection)
        self.assertIn(("session/resume", {"cwd": str(self.root), "mcpServers": [], "sessionId": native}), resumed.calls)
        self.assertNotIn("session/new", [m for m, _ in resumed.calls])
        selections = [p for m, p in resumed.calls if m == "session/set_config_option"]
        self.assertIn({"sessionId": native, "configId": "model", "value": "gemini-test"}, selections)
        self.assertIn({"sessionId": native, "configId": "mode", "value": "yolo"}, selections)
        self.complete(thread)
        self.assertIs(self.start(thread), resumed)  # Healthy processes remain reusable.

    def test_native_cancellation_retains_provider_origin_and_unknown_execution(self):
        for reason in ("cancelled", "canceled"):
            with self.subTest(reason=reason):
                thread = self.create()
                connection = self.start(thread)
                self.update(thread, sessionUpdate="tool_call", toolCallId="native-tool", status="in_progress")
                connection.future.set_result({"stopReason": reason})
                turn = self.sessions.read(thread)["thread"]["turns"][-1]
                self.assertEqual(turn["status"], "interrupted")
                self.assertEqual(turn["termination"], {"origin": "provider", "reason": reason, "execution": "unknown"})
                self.assertEqual(turn["items"][-1]["status"], "unknown")
                self.assertFalse(connection.closed)
                self.assertFalse(connection.writes)  # No speculative native cancellation or replay.

    def test_permission_cancel_retains_user_origin_on_native_cancellation(self):
        thread = self.create()
        connection = self.start(thread)
        request = self.permission(thread)
        self.sessions.answer(thread, request["key"], {"decision": "cancel"})
        connection.future.set_result({"stopReason": "cancelled"})
        turn = self.sessions.read(thread)["thread"]["turns"][-1]
        self.assertEqual(turn["termination"], {"origin": "user", "reason": "cancelled", "execution": "unknown"})

    def test_native_limits_and_refusals_are_failures_even_with_partial_output(self):
        for reason in ("max_tokens", "max_turn_requests", "refusal", "blocked"):
            with self.subTest(reason=reason):
                thread = self.create()
                connection = self.start(thread)
                self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Partial work"})
                connection.future.set_result({"stopReason": reason})
                turn = self.sessions.read(thread)["thread"]["turns"][-1]
                self.assertEqual(turn["status"], "failed")
                self.assertEqual(turn["termination"], {"origin": "provider", "reason": reason, "execution": "ended"})
                self.assertIn("before continuing", turn["error"]["message"])
                self.assertTrue(connection.closed)

    def test_empty_completion_is_a_failure_and_survives_restart(self):
        thread = self.create()
        connection = self.start(thread)
        self.update(thread, sessionUpdate="agent_thought_chunk", content={"type": "text", "text": "Thinking"})
        connection.future.set_result({"stopReason": "end_turn"})
        turn = self.sessions.read(thread)["thread"]["turns"][-1]
        self.assertEqual(turn["status"], "failed")
        self.assertIn("without a response", turn["error"]["message"])
        self.assertEqual(turn["termination"], {"origin": "provider", "reason": "end_turn", "execution": "unknown"})
        self.sessions.close()
        self.sessions = self.make_sessions()
        self.assertEqual(self.sessions.read(thread)["thread"]["turns"][-1], turn)

    def test_tool_only_completion_fails_preserves_outcomes_and_resumes_on_next_input(self):
        for output, execution in (("saved result", "ended"), (None, "unknown")):
            with self.subTest(execution=execution):
                thread = self.create()
                connection = self.start(thread)
                self.update(thread, sessionUpdate="tool_call", toolCallId="tool", status="completed", rawOutput=output)
                native = self.sessions.antigravity.native[thread]
                prompt_count = len([method for method, _ in connection.calls if method == "session/prompt"])
                connection.future.set_result({"stopReason": "end_turn"})
                turn = self.sessions.read(thread)["thread"]["turns"][-1]
                self.assertEqual(turn["status"], "failed")
                self.assertEqual(turn["termination"], {"origin": "provider", "reason": "end_turn", "execution": execution})
                self.assertIn("without a response", turn["error"]["message"])
                self.assertEqual(turn["items"][-1].get("result"), output)
                self.assertTrue(connection.closed)
                self.assertNotIn(thread, self.sessions.antigravity.connections)
                self.assertEqual(len([m for m, _ in connection.calls if m == "session/prompt"]), prompt_count)
                resumed = self.start(thread)
                self.assertIsNot(resumed, connection)
                self.assertEqual(self.sessions.antigravity.native[thread], native)
                self.assertIn(("session/resume", {"cwd": str(self.root), "mcpServers": [], "sessionId": native}), resumed.calls)
                self.complete(thread)

    def test_commentary_before_tools_is_not_a_final_response(self):
        thread = self.create()
        connection = self.start(thread)
        self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": "I will read the skill."})
        self.update(thread, sessionUpdate="tool_call", toolCallId="read", status="completed", rawOutput="skill contents")
        connection.future.set_result({"stopReason": "end_turn"})
        turn = self.sessions.read(thread)["thread"]["turns"][-1]
        self.assertEqual(turn["status"], "failed")
        self.assertTrue(connection.closed)
        self.assertEqual(turn["items"][-1]["result"], "skill contents")

    def test_lost_runtime_history_is_not_user_cancellation(self):
        thread = self.create()
        self.start(thread)
        self.update(thread, sessionUpdate="tool_call", toolCallId="tool", status="in_progress")
        self.sessions.read(thread)
        self.sessions.persistence.flush()
        self.sessions.antigravity.turns.pop(thread)
        turn = self.sessions.antigravity.request("thread/read", {"threadId": thread})["thread"]["turns"][-1]
        self.assertEqual(turn["status"], "interrupted")
        self.assertEqual(turn["termination"], {"origin": "runtime", "reason": "runtime_state_lost", "execution": "unknown"})
        self.assertEqual(turn["items"][-1]["status"], "unknown")

    def test_runtime_shutdown_is_not_user_cancellation(self):
        thread = self.create()
        self.start(thread)
        self.sessions.antigravity.close()
        self.sessions.persistence.flush()
        turn = self.sessions.antigravity._history(thread)["turns"][-1]
        self.assertEqual(turn["termination"], {"origin": "runtime", "reason": "runtime_closed", "execution": "unknown"})

    def test_runtime_failure_text_is_failed_even_with_end_turn(self):
        diagnostics = [
            "Usage Limit Reached\n\nYou have reached your current quota for this period. Your limit will reset in 1 hour, 10 minutes.",
            "Agent connection was lost and could not be re-established: Failed to rebuild agent: received 1000 (OK); then sent 1000 (OK)",
        ]
        for diagnostic in diagnostics:
            with self.subTest(diagnostic=diagnostic):
                thread = self.create()
                connection = self.start(thread)
                native = self.sessions.antigravity.native[thread]
                for chunk in [diagnostic[:12], diagnostic[12:]]:
                    self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": chunk})
                # A trailing thinking notification must not hide a fatal diagnostic.
                self.update(thread, sessionUpdate="agent_thought_chunk", content={"type": "text", "text": "Provider state"})
                connection.future.set_result({"stopReason": "end_turn"})
                turn = self.sessions.read(thread)["thread"]["turns"][-1]
                self.assertEqual(turn["status"], "failed")
                self.assertEqual(turn["error"]["message"], diagnostic)
                self.assertTrue(connection.closed)
                self.assertNotIn(thread, self.sessions.antigravity.connections)
                self.assertFalse(self.sessions.read(thread)["running"])
                resumed = self.start(thread)
                self.assertEqual(self.sessions.antigravity.native[thread], native)
                self.assertIn("session/resume", [m for m, _ in resumed.calls])

    def test_exhausted_ai_credits_fail_the_external_run(self):
        # Production 2026-12-25: agy 1.6.4 answered an upstream 429
        # (INSUFFICIENT_G1_CREDITS_BALANCE) with these two frames. The scheduled
        # run was recorded as completed, so its failure notice never fired.
        notice = "\n⚠ Your AI credits balance is too low to continue.\n"
        for name, tools in (("before-work", False), ("after-tools", True)):
            with self.subTest(name=name):
                row = self.sessions.external_work.submit("stoic", name, {"client": "antigravity"}, "Prepare the brief.")
                thread = row["thread_id"]
                connection = self.sessions.antigravity.connections[thread]
                if tools:
                    self.update(thread, sessionUpdate="agent_message_chunk", messageId="step-1",
                                content={"type": "text", "text": "Reading the schedule."})
                    self.update(thread, sessionUpdate="tool_call", toolCallId="tool", status="completed", rawOutput="saved")
                self.update(thread, sessionUpdate="agent_message_chunk", messageId="step-3",
                            content={"type": "text", "text": notice})
                connection.future.set_result({"stopReason": "end_turn"})
                self.assertTrue(self.sessions.persistence.flush(key=thread))
                turn = self.sessions.read(thread)["thread"]["turns"][-1]
                self.assertEqual((turn["status"], turn.get("error")), ("failed", {"message": notice.strip()}))
                outcome = self.sessions.external_work.get("stoic", name)
                self.assertEqual((outcome["state"], outcome["error"], outcome["result"]), ("failed", notice.strip(), None))

                self.assertEqual(outcome.get("pre_work_stop"), None if tools else "ProviderQuotaExceeded")

    def test_only_an_unambiguous_initial_provider_stop_is_retryable(self):
        notice = "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 21h51m43s."
        for name, message, expected in (
                ("quota", notice, "ProviderQuotaExceeded"),
                ("outage", "Service unavailable. Try again later.", "ProviderUnavailable"),
                ("auth", "Invalid API key", None),
                ("after-tool", notice, None)):
            with self.subTest(name=name):
                row = self.sessions.external_work.submit("stoic", name, {"client": "antigravity"}, "Prepare the brief.")
                thread = row["thread_id"]
                if name == "after-tool":
                    self.update(thread, sessionUpdate="tool_call", toolCallId="tool", status="completed", rawOutput="saved")
                self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": message})
                self.sessions.antigravity.connections[thread].future.set_result({"stopReason": "end_turn"})
                self.assertTrue(self.sessions.persistence.flush(key=thread))
                outcome = self.sessions.external_work.get("stoic", name)
                self.assertEqual((outcome["state"], outcome["error"]), ("failed", message))
                self.assertEqual(outcome.get("pre_work_stop"), expected)

    def test_reply_that_discusses_exhausted_ai_credits_completes(self):
        for name, text in (("quoted", 'The 08:00 run printed "⚠ Your AI credits balance is too low to continue." and stopped.'),
                           ("followed", "⚠ Your AI credits balance is too low to continue. That is the text the 08:00 run saved.")):
            with self.subTest(name=name):
                row = self.sessions.external_work.submit("stoic", name, {"client": "antigravity"}, "Explain the stop.")
                thread = row["thread_id"]
                self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": text})
                self.sessions.antigravity.connections[thread].future.set_result({"stopReason": "end_turn"})
                self.assertTrue(self.sessions.persistence.flush(key=thread))
                self.assertEqual(self.sessions.external_work.get("stoic", name)["state"], "succeeded")

    def test_upstream_execution_error_after_tools_fails_and_next_send_resumes_fresh_process(self):
        # Production 2026-12-02: an upstream 502 ended the inner agent after 28
        # tools. ACP 1.3.0 reported it as assistant text with end_turn; reusing
        # that process failed the next send with "Failed to rebuild agent".
        detail = ("iterateResponseStream: invalid stream chunk: HTTP/1.0 502 Bad Gateway\n"
                  "Server: BaseHTTP/0.6 Python/3.14.5\nDate: Wed, 02 Dec 2026 07:02:55 GMT\n"
                  "Content-Type: text/plain; charset=utf-8\nContent-Length: 20")
        diagnostic = "Agent execution error: " + detail + ": " + detail
        thread = self.create()
        connection = self.start(thread)
        native = self.sessions.antigravity.native[thread]
        self.update(thread, sessionUpdate="tool_call", toolCallId="tool", status="completed", rawOutput="saved result")
        for chunk in (diagnostic[:40], diagnostic[40:]):
            self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": chunk})
        prompts = len([method for method, _ in connection.calls if method == "session/prompt"])
        connection.future.set_result({"stopReason": "end_turn"})
        turn = self.sessions.read(thread)["thread"]["turns"][-1]
        self.assertEqual(turn["status"], "failed")
        self.assertEqual(turn["termination"], {"origin": "provider", "reason": "end_turn", "execution": "unknown"})
        message = turn["error"]["message"]
        self.assertTrue(message.startswith("Agent execution error: " + detail + "\n\n"), message)
        self.assertEqual(message.count("502 Bad Gateway"), 1)
        self.assertIn("Send a message to continue in the same conversation", message)
        self.assertEqual(turn["items"][1]["result"], "saved result")
        self.assertTrue(connection.closed)
        self.assertNotIn(thread, self.sessions.antigravity.connections)
        self.assertFalse(self.sessions.read(thread)["running"])
        # The failed prompt is never replayed: its tools already ran.
        self.assertEqual(len([m for m, _ in connection.calls if m == "session/prompt"]), prompts)
        resumed = self.start(thread)
        self.assertIsNot(resumed, connection)
        self.assertEqual(self.sessions.antigravity.native[thread], native)
        self.assertIn(("session/resume", {"cwd": str(self.root), "mcpServers": [], "sessionId": native}), resumed.calls)
        self.complete(thread)
        self.assertEqual(self.sessions.read(thread)["thread"]["turns"][-1]["status"], "completed")

    def test_execution_error_detail_is_kept_unless_exactly_repeated(self):
        from agent_coord.antigravity import _collapse_repeated_detail
        self.assertEqual(_collapse_repeated_detail("boom: boom"), "boom")
        self.assertEqual(_collapse_repeated_detail("a: b"), "a: b")
        self.assertEqual(_collapse_repeated_detail("dial tcp: i/o timeout"), "dial tcp: i/o timeout")
        self.assertEqual(_collapse_repeated_detail(" x "), "x")

    def test_discussing_runtime_errors_is_not_a_failed_turn(self):
        thread = self.create()
        connection = self.start(thread)
        self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text":
            'The message "Usage Limit Reached" means the provider quota is exhausted. Internal error can require a reconnect.'})
        connection.future.set_result({"stopReason": "end_turn"})
        self.assertEqual(self.sessions.read(thread)["thread"]["turns"][-1]["status"], "completed")
        self.assertFalse(connection.closed)

    def test_disconnect_retires_process_and_late_events_cannot_fail_retry(self):
        thread = self.create()
        old = self.start(thread)
        old.callback({"method": "disconnected", "params": {"error": "Lost transport"}})
        self.assertTrue(old.closed)
        resumed = self.start(thread)
        old.callback({"method": "disconnected", "params": {"error": "Late disconnect"}})
        old.callback({"method": "session/update", "params": {
            "sessionId": self.sessions.antigravity.native[thread], "update": {
                "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Stale output"}}}})
        self.assertTrue(self.sessions.read(thread)["running"])
        self.assertEqual(len(self.sessions.antigravity.turns[thread]["items"]), 1)
        resumed.future.set_result({"stopReason": "end_turn"})

    def test_prompt_failure_can_close_real_transport_from_reader_callback(self):
        script = self.root / "failing_acp.py"
        script.write_text('''import sys,json
for line in sys.stdin:
 m=json.loads(line)
 if m["method"]=="session/prompt":
  reply={"error":{"code":-32603,"message":"Internal error"}}
 else:
  result={"protocolVersion":2,"agentInfo":{"name":"antigravity-acp"},"agentCapabilities":{"loadSession":True}}
  if m["method"].startswith("session/"): result={"sessionId":"saved-native","configOptions":[]}
  reply={"result":result}
 print(json.dumps({"id":m["id"],**reply}),flush=True)
''')
        provider = self.sessions.antigravity
        provider.connection_factory = lambda store, callback, options: AntigravityConnection(
            store, callback, options, command=[sys.executable, "-u", str(script)])
        finished = threading.Event()
        original = provider.on_event

        def on_event(event):
            original(event)
            if event["method"] == "turn/completed":
                finished.set()

        provider.on_event = on_event
        thread = self.create()
        connection = provider.connections[thread]
        with self.assertNoLogs("agent_coord.acp", level="ERROR"):
            self.sessions.send(thread, {"message": "Hello"})
            self.assertTrue(finished.wait(5), "Transport cleanup blocked turn completion")
            connection.readers[0].join(5)
            self.assertFalse(connection.readers[0].is_alive())
        self.assertTrue(connection.closed)
        self.assertIsNotNone(connection.process.poll())
        self.assertFalse(self.sessions.read(thread)["running"])
        self.assertEqual(self.sessions.read(thread)["thread"]["turns"][-1]["status"], "failed")

    def test_unknown_client_rpc_is_rejected_and_replay_is_ignored(self):
        thread = self.create()
        connection = self.sessions.antigravity.connections[thread]
        self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": "old message"})
        self.assertFalse(self.sessions.read(thread)["thread"]["turns"])
        connection.callback({"id": 15, "method": "fs/write_text_file", "params": {
            "sessionId": self.sessions.antigravity.native[thread], "path": str(self.root / "unexpected"), "content": "no"}})
        self.assertEqual(connection.writes[-1]["error"]["code"], -32601)
        self.assertFalse((self.root / "unexpected").exists())


class AntigravityDeliveryTests(unittest.TestCase):
    make_sessions = AntigravityTests.make_sessions
    create = AntigravityTests.create
    start = AntigravityTests.start
    update = AntigravityTests.update
    complete = AntigravityTests.complete
    permission = AntigravityTests.permission

    def setUp(self):
        AntigravityTests.setUp(self)
        self.store.register(session_id="sender", client="codex", cwd=str(self.root))

    def send_correction(self, thread, body="Use the revised interface"):
        return self.store.send_message(sender_session_id="sender", recipient_session_id=thread, body=body)["id"]

    def deliver(self, thread):
        self.sessions.inbox_wake.process_once()

    def test_initial_prompt_delivers_without_manual_inbox(self):
        thread = self.create()
        ident = self.send_correction(thread)
        connection = self.start(thread)
        self.assertIn('Use the revised interface', connection.calls[-1][1]['prompt'][0]['text'])
        self.assertIsNone(self.store.inbox(thread, mark_delivered=False)[0]['delivered_at'])
        self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Received"})
        receipt = self.sessions.antigravity.delivery.read('sender', ident)
        self.assertEqual(receipt['delivery']['state'], 'delivered')
        self.assertIsNone(receipt['acknowledged_at'])
        self.deliver(thread)
        self.assertFalse(connection.writes)

    def test_individual_quota_notice_fails_wake_without_consuming_inbox(self):
        self.assert_notice_keeps_inbox("⚠ Individual quota reached. Please upgrade your subscription to increase your limits. "
                                       "Resets in 2 hours, 14 minutes.")

    def test_exhausted_ai_credits_fail_wake_without_consuming_inbox(self):
        self.assert_notice_keeps_inbox("⚠ Your AI credits balance is too low to continue.")

    def assert_notice_keeps_inbox(self, diagnostic):
        thread = self.create()
        cursor = self.store.threads.completion_cursor()
        message = self.send_correction(thread)
        self.deliver(thread)
        connection = self.sessions.antigravity.connections[thread]
        for chunk in (diagnostic[:4], diagnostic[4:21], diagnostic[21:]):
            self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": chunk})
        self.update(thread, sessionUpdate="agent_thought_chunk", content={"type": "text", "text": "Provider state"})
        connection.future.set_result({"stopReason": "end_turn"})
        self.assertTrue(self.sessions.persistence.flush(key=thread))
        turn = self.sessions.read(thread)["thread"]["turns"][-1]
        self.assertEqual((turn["status"], turn["error"]["message"]), ("failed", diagnostic))
        receipt = self.sessions.antigravity.delivery.read("sender", message)
        self.assertIsNone(receipt["delivered_at"])
        self.assertEqual(receipt["body"], "Use the revised interface")
        with self.store.reading(), self.store._connection() as db:
            outcomes = db.execute("SELECT status FROM turn_completions WHERE thread_id=? AND id>?",
                                  (thread, cursor)).fetchall()
            self.assertEqual([row[0] for row in outcomes], ["failed"])
            pause = db.execute("SELECT paused, pause_kind FROM browser_inbox_wake WHERE thread_id=?",
                               (thread,)).fetchone()
            self.assertEqual(tuple(pause), (1, "failure"))
            alert = db.execute("SELECT source, error_class FROM ui_error_alerts WHERE sample_thread_id=?",
                               (thread,)).fetchone()
            self.assertEqual(tuple(alert), ("provider_turn", "ProviderQuotaExceeded"))
        self.send_correction(thread, "Wait for quota recovery")
        self.deliver(thread)
        self.assertNotIn(thread, self.sessions.antigravity.connections)

    def test_peer_delivery_waits_for_running_tool_and_natural_completion(self):
        thread = self.create()
        connection = self.start(thread)
        native = self.sessions.antigravity.native[thread]
        first_turn = self.sessions.active[thread]
        self.update(thread, sessionUpdate='tool_call', toolCallId='tool', title='gradlew test', status='in_progress')
        ident = self.send_correction(thread)
        self.deliver(thread)
        self.assertFalse(connection.writes)
        self.assertFalse(connection.closed)
        self.assertEqual(self.sessions.active[thread], first_turn)
        self.assertEqual(self.sessions.antigravity.delivery.read('sender', ident)['delivery']['state'], 'queued')
        tool = self.sessions.read(thread)['thread']['turns'][-1]['items'][-1]
        self.assertEqual(tool['status'], 'inProgress')
        self.update(thread, sessionUpdate='tool_call_update', toolCallId='tool', status='completed')
        self.update(thread, sessionUpdate='agent_message_chunk', content={'type': 'text', 'text': 'Tests finished'})
        connection.future.set_result({'stopReason': 'end_turn'})
        self.assertFalse(self.sessions.read(thread)['running'])
        self.deliver(thread)
        self.assertTrue(self.sessions.read(thread)['running'])
        self.assertNotEqual(self.sessions.active[thread], first_turn)
        self.assertEqual(self.sessions.antigravity.native[thread], native)
        self.assertFalse(connection.closed)
        self.assertFalse(connection.writes)
        self.assertIn(f'"id": {ident}', connection.calls[-1][1]['prompt'][0]['text'])

    def test_completion_during_history_read_cannot_restore_running_tools(self):
        thread = self.create()
        connection = self.start(thread)
        self.update(thread, sessionUpdate='tool_call', toolCallId='tool', status='in_progress')
        reconcile = self.sessions.antigravity.reconcile_history

        def complete_after_snapshot(identity, history):
            # Reads now reconcile the browser's authoritative mirror instead
            # of loading the adapter's older SQLite snapshot. Inject completion
            # at that boundary so the stale returned turn still tests the race.
            stale = reconcile(identity, history)
            self.assertEqual(stale['turns'][-1]['status'], 'inProgress')
            self.update(thread, sessionUpdate='tool_call_update', toolCallId='tool', status='completed', rawOutput='contents')
            self.update(thread, sessionUpdate='agent_message_chunk', content={'type': 'text', 'text': 'Finished'})
            connection.future.set_result({'stopReason': 'end_turn'})
            return stale

        with patch.object(self.sessions.antigravity, 'reconcile_history', side_effect=complete_after_snapshot) as reading:
            detail = self.sessions.read(thread)
        reading.assert_called_once()
        self.assertFalse(detail['running'])
        turn = detail['thread']['turns'][-1]
        self.assertEqual(turn['status'], 'completed')
        tool = next(item for item in turn['items'] if item['id'] == 'tool')
        self.assertEqual(tool['status'], 'completed')
        self.assertEqual(tool['result'], 'contents')
        self.assertTrue(self.sessions.persistence.flush(key=thread))
        self.assertEqual(self.sessions.read(thread, snapshot=True)['thread']['turns'][-1]['status'], 'completed')

    def test_user_stop_during_delivery_never_resumes(self):
        thread = self.create()
        connection = self.start(thread)
        ident = self.send_correction(thread)
        self.deliver(thread)
        self.sessions.interrupt(thread)
        self.deliver(thread)
        self.sessions.inbox_wake.process_once()
        self.assertTrue(connection.closed)
        self.assertNotIn(thread, self.sessions.antigravity.connections)
        self.assertFalse(self.sessions.read(thread)['running'])
        receipt = self.sessions.antigravity.delivery.read('sender', ident)
        self.assertIsNone(receipt['delivered_at'])
        self.assertIn('stopped', receipt['delivery']['blocked_reason'].lower())
        self.assertIn('Use the revised interface', self.start(thread).calls[-1][1]['prompt'][0]['text'])

    def test_pending_peer_does_not_resolve_user_permission(self):
        thread = self.create()
        connection = self.start(thread)
        permission = self.permission(thread)
        self.send_correction(thread)
        self.deliver(thread)
        self.assertFalse(connection.writes)
        self.assertEqual(self.sessions.pending_requests(thread), [permission])
        self.assertTrue(self.sessions.read(thread)['running'])

    def test_long_tool_is_not_timed_out_for_coordination_and_failure_preserves_receipt(self):
        thread = self.create()
        initial = self.send_correction(thread, 'Initial assignment')
        connection = self.start(thread)
        self.update(thread, sessionUpdate='tool_call', toolCallId='tool', status='in_progress')
        later = self.send_correction(thread, 'Later correction')
        with patch('agent_coord.antigravity.time.monotonic', return_value=10**12):
            self.deliver(thread)
        self.assertFalse(connection.closed)
        self.assertFalse(connection.writes)
        self.assertTrue(self.sessions.read(thread)['running'])
        connection.future.set_exception(CoordinationError('Provider quota exhausted'))
        self.assertFalse(self.sessions.read(thread)['running'])
        self.assertTrue(self.sessions.persistence.flush(key=thread))
        self.assertEqual(self.sessions.antigravity.delivery.read('sender', initial)['delivery']['state'], 'delivered')
        receipt = self.sessions.antigravity.delivery.read('sender', later)
        self.assertEqual(receipt['delivery']['state'], 'queued')
        self.assertIsNone(receipt['delivery']['attempted_at'])
        self.assertIn('failed', receipt['delivery']['blocked_reason'].lower())

    def test_late_old_prompt_completion_cannot_finish_new_user_turn(self):
        thread = self.create()
        self.start(thread)
        old_turn = self.sessions.active[thread]
        self.send_correction(thread)
        self.sessions.interrupt(thread)
        current = self.start(thread)
        future = Future()
        future.set_result({'stopReason': 'end_turn'})
        self.sessions.antigravity._prompt_done(thread, old_turn, future)
        self.assertIs(self.sessions.antigravity.connections[thread], current)
        self.assertFalse(current.closed)
        self.assertTrue(self.sessions.read(thread)['running'])

    def test_close_with_pending_peer_does_not_wake(self):
        from agent_coord.thread_control import ThreadControl
        thread = self.create()
        connection = self.start(thread)
        self.send_correction(thread)
        ThreadControl(self.store).request_close(thread, after_turn=True)
        self.complete(thread)
        self.deliver(thread)
        self.assertFalse(self.sessions.read(thread)['running'])
        self.assertEqual(len([c for c in connection.calls if c[0] == 'session/prompt']), 1)

    def test_user_queue_takes_priority_over_inbox_interrupt(self):
        thread = self.create()
        connection = self.start(thread)
        self.send_correction(thread)
        with self.store._connection() as db:
            db.execute("INSERT INTO browser_message_queue (id, thread_id, message, state, owner, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                       ('queue-item', thread, 'user followup', 'queued', 'test', self.store.clock()))
        self.deliver(thread)
        self.assertFalse(connection.writes)

    def test_restart_preserves_delivery_without_ack_or_new_identity(self):
        thread = self.create()
        ident = self.send_correction(thread)
        connection = self.start(thread)
        native = self.sessions.antigravity.native[thread]
        self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Received"})
        self.sessions.close()
        self.sessions = self.make_sessions()
        self.sessions.inbox_wake.process_once()
        self.assertNotIn(thread, self.sessions.antigravity.connections)
        connection = self.start(thread)
        self.assertEqual(self.sessions.antigravity.native[thread], native)
        self.assertNotIn(f'"id": {ident}', connection.calls[-1][1]['prompt'][0]['text'])
        self.complete(thread)
        self.assertNotIn('Coordination messages from other agents', str(self.start(thread).calls[-1]))

    def test_idle_wake_includes_message_body(self):
        thread = self.create()
        self.send_correction(thread)
        self.sessions.inbox_wake.process_once()
        connection = self.sessions.antigravity.connections[thread]
        self.assertIn('Use the revised interface', connection.calls[-1][1]['prompt'][-1]['text'])

    def test_informational_peer_does_not_start_followup(self):
        thread = self.create()
        connection = self.start(thread)
        self.store.send_message(sender_session_id='sender', recipient_session_id=thread,
                                body='Progress noted', classification='informational')
        self.deliver(thread)
        self.assertFalse(connection.writes)
        self.complete(thread)
        self.deliver(thread)
        self.assertFalse(self.sessions.read(thread)['running'])

    def test_provider_activity_refreshes_liveness(self):
        thread = self.create()
        self.start(thread)
        self.assertTrue(self.sessions.persistence.flush(key=thread))
        with self.store._connection() as db:
            db.execute('UPDATE sessions SET last_seen_at = last_seen_at - 7200 WHERE session_id = ?', (thread,))
        self.assertEqual(self.store.get_session(thread)['presence'], 'stale')
        self.update(thread, sessionUpdate='tool_call', toolCallId='tool', status='in_progress')
        self.assertEqual(self.store.get_session(thread)['presence'], 'online')

    def test_database_lock_during_activity_preserves_response_and_retries(self):
        thread = self.create()
        connection = self.start(thread)
        original_touch = self.store.touch
        attempts = []

        def touch(session_id, *args, **kwargs):
            if not args and not kwargs:
                attempts.append(session_id)
                if len(attempts) == 1:
                    raise sqlite3.OperationalError('database is locked')
            return original_touch(session_id, *args, **kwargs)

        with patch.object(self.store, 'touch', side_effect=touch), \
                patch('agent_coord.antigravity.time.monotonic', return_value=100) as clock:
            with self.assertLogs('agent_coord.antigravity', level='WARNING'):
                self.update(thread, sessionUpdate='agent_message_chunk', content={'type': 'text', 'text': 'First '})
            self.update(thread, sessionUpdate='agent_message_chunk', content={'type': 'text', 'text': 'second '})
            self.assertEqual(len(attempts), 1, 'Do not retry a locked heartbeat for every stream chunk')
            clock.return_value = 116
            self.update(thread, sessionUpdate='agent_message_chunk', content={'type': 'text', 'text': 'third'})
            self.assertEqual(len(attempts), 2)
        connection.future.set_result({'stopReason': 'end_turn'})
        turn = self.sessions.read(thread)['thread']['turns'][-1]
        self.assertEqual(turn['status'], 'completed')
        self.assertEqual(turn['items'][-1]['text'], 'First second third')
        self.assertFalse(connection.closed)


class AntigravityTransportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = CoordinationStore(self.root / "state.sqlite3")

    def connection(self, source, **options):
        script = self.root / "fake_acp.py"
        script.write_text(source)
        connection = AntigravityConnection(self.store, lambda message: None, {"cwd": str(self.root), **options}, command=[sys.executable, "-u", str(script)])
        self.addCleanup(connection.close)
        return connection

    def test_close_allows_provider_to_reap_separate_command_session(self):
        source = '''import json, subprocess, sys
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"], start_new_session=True)
for line in sys.stdin:
    print(json.dumps({"id": json.loads(line)["id"], "result": {"pid": child.pid}}), flush=True)
child.terminate()
child.wait()
'''
        connection = self.connection(source)
        child = connection.request("inspect", {})["pid"]
        self.assertEqual(os.getsid(child), child)
        connection.close()
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)

    def test_a_command_that_outlives_its_turn_is_found_in_the_process_table(self):
        source = '''import json, subprocess, sys
child = None
for line in sys.stdin:
    message = json.loads(line)
    if message["method"] == "start":
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"], start_new_session=True)
    elif child is not None:
        child.terminate()
        child.wait()
    print(json.dumps({"id": message["id"], "result": {}}), flush=True)
'''
        connection = self.connection(source)
        connection.request("ready", {})
        self.assertFalse(_runs_commands(connection))
        connection.request("start", {})
        self.assertTrue(_runs_commands(connection))
        connection.request("stop", {})
        self.assertFalse(_runs_commands(connection))

    def test_delayed_session_close_after_handover_preserves_channel_and_scratch(self):
        from types import SimpleNamespace
        owner = Mock()
        owner.sessions = SimpleNamespace(transport_handover=False)
        self.store.provider_projection = owner
        scratch = self.root / "provider-scratch"
        scratch.mkdir()
        connection = AntigravityConnection.attach(self.store, lambda _: None, "thread", "channel", 123,
            provider="antigravity", scratch_dir=str(scratch), runtime={"agent_name": "Antigravity ACP Server"})
        connection.native_session_id = "native"
        receipt = Future()
        with patch.object(connection, "submit", return_value=receipt) as submit:
            connection.close()
            submit.assert_called_once_with("session/close", {"sessionId": "native"})
            owner.sessions.transport_handover = True
            self.store.provider_projection = None
            receipt.set_result({})
        self.assertTrue(connection.closed)
        owner.close_channel.assert_not_called()
        self.assertTrue(scratch.is_dir())

    def test_transport_requests_and_credential_environment_isolation(self):
        source = '''import os,sys,json
for line in sys.stdin:
 m=json.loads(line)
 result={"protocolVersion":2,"agentInfo":{"name":"antigravity-acp"},"agentCapabilities":{}} if m["method"]=="initialize" else {k:os.environ.get(k) for k in ["GEMINI_API_KEY","GOOGLE_API_KEY","AGENT_COORD_SESSION_ID","GEMINI_HOME","BROWSER"]}
 print(json.dumps({"id":m["id"],"result":result}),flush=True)
'''
        with patch.dict(os.environ, {"GEMINI_API_KEY": "do-not-inherit", "GOOGLE_API_KEY": "do-not-inherit", "AGENT_COORD_SESSION_ID": "parent"}):
            connection = self.connection(source, threadId="child")
        self.assertEqual(connection.initialize()["protocolVersion"], 2)
        result = connection.request("environment", {})
        self.assertIsNone(result["GEMINI_API_KEY"])
        self.assertIsNone(result["GOOGLE_API_KEY"])
        self.assertEqual(result["AGENT_COORD_SESSION_ID"], "child")
        self.assertTrue(result["GEMINI_HOME"].endswith("providers/antigravity/profile"))
        self.assertIn("RIBBON_FIELD_AUTH_URL", result["BROWSER"])
        temporary = Path(connection.temporary.name)
        connection.close()
        self.assertFalse(temporary.exists())

    def test_private_hook_setup_preserves_other_hooks_and_rejects_corrupt_config(self):
        from agent_coord.antigravity import ensure_coordination_hooks
        profile = self.root / "profile"
        path = profile / "config/hooks.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"user-hook": {"enabled": False}}))
        ensure_coordination_hooks(profile)
        config = json.loads(path.read_text())
        self.assertEqual(config["user-hook"], {"enabled": False})
        rule = config["ribbon-field-coordination"]["PreToolUse"][0]
        matcher = rule["matcher"].split("|")
        self.assertIn("schedule", matcher)
        self.assertIn("create_file", matcher)
        self.assertIn("multi_edit_file", matcher)
        self.assertIn("agent-coord-hook", rule["hooks"][0]["command"])
        first = path.read_bytes()
        ensure_coordination_hooks(profile)
        self.assertEqual(path.read_bytes(), first)
        path.write_text("not-json")
        with self.assertRaisesRegex(CoordinationError, "Cannot parse"):
            ensure_coordination_hooks(profile)
        self.assertEqual(path.read_text(), "not-json")

    def test_connections_preserve_private_settings_and_initialize_personal_auth(self):
        path = provider_directory(self.store) / "profile/antigravity-acp/settings.json"
        self.connection("").close()
        self.assertEqual(json.loads(path.read_bytes()), {"auth": {"type": "oauth-personal"}})
        for credits in (False, True):
            with self.subTest(credits=credits):
                settings = {"useG1Credits": credits, "model": "custom", "auth": {"extra": 1}}
                path.write_text(json.dumps(settings))
                self.connection("").close()
                settings["auth"]["type"] = "oauth-personal"
                self.assertEqual(json.loads(path.read_bytes()), settings)
                original = json.dumps(settings).encode()
                path.write_bytes(original)
                self.connection("").close()
                self.assertEqual(path.read_bytes(), original)

    def test_connection_rejects_invalid_settings_without_overwriting_them(self):
        path = provider_directory(self.store) / "profile/antigravity-acp/settings.json"
        path.parent.mkdir(parents=True)
        for original in (b"", b"bad json", b"[]", b'{"auth":null}'):
            with self.subTest(original=original):
                path.write_bytes(original)
                with self.assertRaisesRegex(CoordinationError, "Antigravity"):
                    self.connection("")
                self.assertEqual(path.read_bytes(), original)

    def test_provider_startup_refreshes_existing_profile_without_spawning_acp(self):
        path = provider_directory(self.store) / "profile/config/hooks.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"ribbon-field-coordination": {"PreToolUse": [{"matcher": "write_file"}]}}))
        provider = AntigravityRPC(self.store, lambda _: None)
        self.addCleanup(provider.close)
        self.assertFalse(provider.connections)
        rule = json.loads(path.read_text())["ribbon-field-coordination"]["PreToolUse"][0]
        self.assertIn("schedule", rule["matcher"].split("|"))

    def test_probe_login_request_fails_without_opening_browser(self):
        source = 'import sys,time\nsys.stdin.readline()\nprint(' + repr(AUTH_PREFIX + "https://accounts.google.com/o/oauth2/auth?state=abc") + ',flush=True)\ntime.sleep(5)\n'
        connection = self.connection(source)
        with self.assertRaisesRegex(CoordinationError, "antigravity login"):
            connection.request("authenticate", {}, timeout=2)

    def test_explicit_login_reports_only_valid_google_url_once(self):
        urls = []
        connection = self.connection("import sys\nfor line in sys.stdin: pass\n", authorize=urls.append)
        url = "https://accounts.google.com/o/oauth2/auth?state=abc"
        connection._authorization(AUTH_PREFIX + url)
        connection._authorization(AUTH_PREFIX + url)
        connection._authorization(AUTH_PREFIX + "https://accounts.google.com.evil.invalid/login")
        self.assertEqual(urls, [url])

    def test_disconnect_resolves_pending_request(self):
        connection = self.connection("import sys\nsys.stdin.readline()\n")
        with self.assertRaisesRegex(CoordinationError, "disconnected"):
            connection.request("initialize", {}, timeout=2)

    def test_callback_failure_reports_actual_error_to_pending_request(self):
        connection = self.connection('''import sys,json
for line in sys.stdin:
 print(json.dumps({'method':'session/update','params':{}}),flush=True)
''')

        def callback(message):
            if message['method'] == 'session/update':
                raise sqlite3.OperationalError('database is locked')

        connection.callback = callback
        with self.assertLogs('agent_coord.acp', level='ERROR'):
            with self.assertRaisesRegex(CoordinationError, 'OperationalError: database is locked'):
                connection.request('initialize', {}, timeout=2)

    def test_installer_checks_hash_and_extracts_only_expected_pair(self):
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as output:
            output.writestr("agy_acp_server.par", b"agent")
            output.writestr("localharness_external", b"helper")
        contents = archive.getvalue()
        release = ("macos", "darwin-arm64", hashlib.sha256(contents).hexdigest(), len(contents), 5, 6)
        with patch("agent_coord.antigravity_setup.platform.system", return_value="Darwin"), patch("agent_coord.antigravity_setup.platform.machine", return_value="arm64"), patch.dict("agent_coord.antigravity_setup.RELEASES", {("Darwin", "arm64"): release}), patch("urllib.request.urlopen", return_value=io.BytesIO(contents)):
            result = install_runtime(self.store)
        self.assertTrue(Path(result["path"]).is_file())
        with patch.dict(os.environ, {"AGENT_COORD_ANTIGRAVITY_BIN": result["path"]}):
            runtime = resolve_runtime(self.store)
        self.assertEqual(runtime.kind, "server")
        self.assertEqual(runtime.binary.read_bytes(), b"agent")
        self.assertEqual(runtime.harness.read_bytes(), b"helper")

    def test_invalid_download_never_publishes_runtime(self):
        release = ("macos", "darwin-arm64", "0" * 64, 3, 5, 6)
        with patch("agent_coord.antigravity_setup.platform.system", return_value="Darwin"), patch("agent_coord.antigravity_setup.platform.machine", return_value="arm64"), patch.dict("agent_coord.antigravity_setup.RELEASES", {("Darwin", "arm64"): release}), patch("urllib.request.urlopen", return_value=io.BytesIO(b"bad")):
            with self.assertRaisesRegex(CoordinationError, "SHA-256"):
                install_runtime(self.store)
        self.assertFalse((provider_directory(self.store) / "runtime" / VERSION).exists())


if __name__ == "__main__":
    unittest.main()
