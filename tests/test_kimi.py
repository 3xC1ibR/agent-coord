from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
from concurrent.futures import Future
from unittest.mock import patch

from test_codex_app_server import FakeCodex, BrowserSessions, CoordinationStore, CoordinationError
from agent_coord.acp import ACPError
from agent_coord.kimi import KimiConnection, KimiRPC
from agent_coord.kimi_setup import ensure_hooks, resolve_runtime, START, END

SCRIPTS = Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"


def settings(model="k3", effort="high", mode="default"):
    options = [{"id": "model", "category": "model", "type": "select", "currentValue": model,
                "options": [{"value": "k3", "name": "K3"}, {"value": "fast", "name": "Fast"}]},
               {"id": "mode", "category": "mode", "type": "select", "currentValue": mode,
                "options": [{"value": x} for x in ("default", "plan", "auto", "yolo")]}]
    if model == "k3":
        options.insert(1, {"id": "thinking", "category": "thought_level", "type": "select", "currentValue": effort,
                           "options": [{"value": x, "name": x.title()} for x in ("low", "high", "max")]})
    return {"configOptions": options}


class FakeKimi:
    def __init__(self, store, callback, options):
        self.callback, self.options = callback, options
        self.process = self
        self.closed = False
        self.calls, self.writes = [], []
        self.future = None
        self.model, self.effort, self.mode = "k3", "high", "default"
        self.native_id = str(uuid.uuid4())
        self.fail_model = None

    def poll(self):
        return 0 if self.closed else None

    def initialize(self):
        return {"agentCapabilities": {"loadSession": True, "promptCapabilities": {"image": True},
                "sessionCapabilities": {"resume": {}, "close": {}, "delete": {}}}}

    def request(self, method, params, **kwargs):
        self.calls.append((method, copy.deepcopy(params)))
        if method in {"session/new", "session/resume", "session/load"}:
            self.native_id = params.get("sessionId", self.native_id)
            if method == "session/load":
                self.callback({"method": "session/update", "params": {"sessionId": self.native_id,
                    "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "old history"}}}})
            return {"sessionId": self.native_id, **settings(self.model, self.effort, self.mode)}
        if method == "session/set_config_option":
            if params["configId"] == "model":
                if params["value"] == self.fail_model:
                    raise CoordinationError("Model configuration failed")
                self.model = params["value"]
            elif params["configId"] == "thinking":
                self.effort = params["value"]
            elif params["configId"] == "mode":
                self.mode = params["value"]
            return settings(self.model, self.effort, self.mode)
        return {}

    def submit(self, method, params):
        self.calls.append((method, copy.deepcopy(params)))
        self.future = Future()
        return self.future

    def write(self, message):
        self.writes.append(copy.deepcopy(message))

    def close(self):
        self.closed = True
        if self.future and not self.future.done():
            self.future.set_exception(CoordinationError("Disconnected"))


class KimiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        environment = patch.dict(os.environ, {"KIMI_CODE_HOME": str(self.root / "kimi")})
        environment.start()
        self.addCleanup(environment.stop)
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.connections = []
        self.sessions = self.make_sessions()

    def factory(self, store, callback, options):
        connection = FakeKimi(store, callback, options)
        self.connections.append(connection)
        return connection

    def make_sessions(self):
        sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex,
            kimi_factory=lambda store, event: KimiRPC(store, event, connection_factory=self.factory))
        self.addCleanup(sessions.close)
        return sessions

    def create(self, **settings):
        return self.sessions.create({"client": "kimi", **settings})["session"]["thread_id"]

    def start(self, thread):
        self.sessions.send(thread, {"message": "Hello"})
        return self.sessions.kimi.connections[thread]

    def update(self, thread, **update):
        connection = self.sessions.kimi.connections[thread]
        connection.callback({"method": "session/update", "params": {"sessionId": connection.native_id, "update": update}})

    def permission(self, thread, *, form=False, question=False):
        connection = self.sessions.kimi.connections[thread]
        params = {"sessionId": connection.native_id}
        if form:
            params.update(mode="form", requestedSchema={"type": "object", "required": ["q0", "q1"], "properties": {
                "q0": {"type": "string", "title": "Framework", "oneOf": [{"const": "Flask", "title": "Flask"}, {"const": "Django"}]},
                "q1": {"type": "array", "title": "Platforms", "minItems": 1,
                       "items": {"anyOf": [{"const": "macOS"}, {"const": "Linux"}]}}}})
        else:
            params.update(toolCall={"toolCallId": "tool-1", "title": "AskUserQuestion" if question else "Write",
                "rawInput": {"path": "file.txt"}, "content": [{"type": "content", "content": {"type": "text", "text": "Choose one"}}]},
                options=[{"optionId": "q0_opt_0" if question else "approve", "kind": "allow_once", "name": "First"},
                         {"optionId": "q0_skip" if question else "reject", "kind": "reject_once", "name": "Skip"}])
        connection.callback({"id": "same-id", "method": "elicitation/create" if form else "session/request_permission", "params": params})
        return self.sessions.pending_requests(thread)[0]

    def test_provider_registration_and_model_specific_efforts(self):
        models = self.sessions.models("kimi")
        self.assertEqual([m["model"] for m in models], ["k3", "fast"])
        self.assertEqual([e["reasoningEffort"] for e in models[0]["supportedReasoningEfforts"]], ["low", "high", "max"])
        self.assertEqual(models[1]["supportedReasoningEfforts"], [])
        probe = self.connections[0]
        self.assertNotIn("threadId", probe.options)
        self.assertTrue(probe.closed)
        self.assertIn("session/delete", [method for method, _ in probe.calls])
        thread = self.create(model="k3", effort="max")
        self.assertEqual(self.store.get_session(thread)["client"], "kimi")
        self.assertEqual(self.sessions.read(thread)["session"]["effort"], "max")
        self.assertFalse(self.sessions.rpc.calls)
        with self.assertRaises(CoordinationError):
            self.create(model="fast", effort="max")
        from agent_coord.cli import _parser
        from agent_coord.app_control import AppControl
        self.assertEqual(AppControl(self.store).request("models", thread, {"client": "kimi"})["status"], "queued")
        parser = _parser()
        self.assertEqual(parser.parse_args(["thread", "models", "--client", "kimi"]).client, "kimi")

    def test_streaming_images_context_and_restart_use_the_same_native_session(self):
        thread = self.create()
        self.sessions.send(thread, {"message": "Describe", "images": [{"name": "image.png", "url": "data:image/png;base64,iVBORw0KGgo="}]})
        connection = self.sessions.kimi.connections[thread]
        prompt = connection.calls[-1][1]["prompt"]
        self.assertIn(thread, prompt[0]["text"])
        self.assertIn("AGENTS.md", prompt[0]["text"])
        self.assertEqual(prompt[-1], {"type": "image", "mimeType": "image/png", "data": "iVBORw0KGgo="})
        self.update(thread, sessionUpdate="agent_thought_chunk", content={"type": "text", "text": "Thinking"})
        for text in ("Hello", " world"):
            self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": text})
        self.update(thread, sessionUpdate="tool_call", toolCallId="tool", title="Read", rawInput={"path": "x"}, status="in_progress")
        self.update(thread, sessionUpdate="tool_call_update", toolCallId="tool", content=[{"type": "content", "content": {"type": "text", "text": "file"}}], status="completed")
        connection.future.set_result({"stopReason": "end_turn"})
        before = self.sessions.read(thread)["thread"]["turns"]
        self.assertEqual([i["type"] for i in before[0]["items"]], ["userMessage", "reasoning", "agentMessage", "mcpToolCall"])
        self.assertEqual(before[0]["items"][2]["text"], "Hello world")
        self.sessions.close()
        self.sessions = self.make_sessions()
        self.assertEqual(self.sessions.read(thread)["thread"]["turns"], before)
        self.assertFalse(self.sessions.kimi.connections)
        resumed = self.start(thread)
        self.assertEqual(resumed.native_id, connection.native_id)
        self.assertEqual(resumed.calls[-1][1]["prompt"], [{"type": "text", "text": "Hello"}])
        self.assertIn("session/resume", [method for method, _ in resumed.calls])

    def test_load_fallback_ignores_replayed_history(self):
        thread = self.create()
        self.sessions.close()
        self.sessions = self.make_sessions()
        with patch.object(FakeKimi, "initialize", return_value={"agentCapabilities": {"loadSession": True}}):
            connection = self.start(thread)
        self.assertIn("session/load", [method for method, _ in connection.calls])
        self.assertIn("AGENTS.md", connection.calls[-1][1]["prompt"][0]["text"])
        self.assertEqual([item["type"] for item in self.sessions.read(thread)["thread"]["turns"][-1]["items"]], ["userMessage"])

    def test_approval_ids_are_scoped_and_only_native_choices_are_accepted(self):
        first, second = self.create(), self.create()
        one, two = self.start(first), self.start(second)
        request = self.permission(first)
        self.permission(second)
        with self.assertRaises(CoordinationError):
            self.sessions.answer(second, request["key"], {"decision": "accept"})
        with self.assertRaises(CoordinationError):
            self.sessions.answer(first, request["key"], {"decision": "acceptForSession"})
        self.sessions.answer(first, request["key"], {"decision": "decline"})
        self.assertEqual(one.writes[-1]["result"]["outcome"], {"outcome": "selected", "optionId": "reject"})
        self.assertFalse(two.writes)

    def test_local_catalog_preserves_effort_defaults_and_invalidates_outer_cache(self):
        config = self.root / "kimi/config.toml"
        config.parent.mkdir()
        standard = ('default_model="custom"\n[thinking]\neffort="max"\n[models.custom]\n'
                    'capabilities=["always_thinking"]\ndefault_effort="high"\nsupport_efforts=["low","high","max"]\n')
        config.write_text(standard + '[models.fast]\ncapabilities=["always_thinking"]\n')
        models = self.sessions.models("kimi")
        self.assertEqual([r["defaultReasoningEffort"] for r in models], ["high", "on"])
        self.assertEqual([r["selectedReasoningEffort"] for r in models], ["max", None])
        self.assertEqual(models[-1]["supportedReasoningEfforts"], [{"reasoningEffort": "on", "description": "on"}])
        config.write_text(standard)
        self.assertEqual([r["id"] for r in self.sessions.cached_models("kimi")], ["custom"])
        self.assertEqual(self.connections, [])

    def test_submission_saves_cursor_before_native_write_and_recovers_failed_admission(self):
        thread = self.create()
        persist = self.sessions.kimi._persist_session_state
        def reject(thread_id, **options):
            if options.get("before_submission"):
                raise OSError("database unavailable")
            return persist(thread_id, **options)
        with patch.object(self.sessions.kimi, "_persist_session_state", side_effect=reject):
            with self.assertRaisesRegex(CoordinationError, "admission could not be saved"):
                self.start(thread)
        self.assertNotIn(thread, self.sessions.kimi.turns)
        connection = self.sessions.kimi.connections[thread]
        self.assertFalse(any(method == "session/prompt" for method, _ in connection.calls))
        submit = connection.submit
        def inspect(method, params):
            with self.store.reading(), self.store._connection() as db:
                row = db.execute("SELECT request_id,options_json FROM kimi_sessions WHERE thread_id=?", (thread,)).fetchone()
            cursor = json.loads(row["options_json"])["_prompt_cursor"]
            self.assertTrue(row["request_id"])
            self.assertEqual(cursor["request_id"], row["request_id"])
            return submit(method, params)
        with patch.object(connection, "submit", new=inspect):
            self.start(thread)

    def test_post_turn_decision_retains_original_channel(self):
        thread = self.create()
        connection = self.start(thread)
        self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Done"})
        first = self.permission(thread)
        connection.future.set_result({"stopReason": "end_turn"})
        self.assertEqual(self.sessions.pending_requests(thread)[0]["key"], first["key"])
        self.sessions.answer(thread, first["key"], {"decision": "decline"})
        second = self.permission(thread)
        self.assertIsNone(second["params"]["turnId"])
        self.sessions.answer(thread, second["key"], {"decision": "accept"})
        self.assertEqual([m["result"]["outcome"]["optionId"] for m in connection.writes], ["reject", "approve"])

    def test_late_context_is_saved_without_creating_consumption(self):
        thread = self.create()
        connection = self.start(thread)
        self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Done"})
        connection.future.set_result({"stopReason": "end_turn"})
        self.assertNotIn(thread, self.sessions.kimi.turns)
        self.update(thread, sessionUpdate="usage_update", used=71414, size=1000000)
        summary = self.store.usage.summary(thread)
        self.assertEqual(summary["context"], {"used_tokens": 71414, "limit_tokens": 1000000})
        self.assertEqual(summary["totals"], {})
        self.update(thread, sessionUpdate="usage_update", used=1000, size=1000000)
        self.assertEqual(self.store.usage.summary(thread)["context"]["used_tokens"], 1000)
        self.update(thread, sessionUpdate="usage_update", used=True, size=1000000)
        self.assertEqual(self.store.usage.summary(thread)["context"]["used_tokens"], 1000)

    def test_retired_generation_cannot_replace_context(self):
        thread = self.create()
        old = self.start(thread)
        self.update(thread, sessionUpdate="usage_update", used=50, size=100)
        self.sessions.interrupt(thread)
        self.start(thread)
        old.callback({"method": "session/update", "params": {"sessionId": old.native_id,
            "update": {"sessionUpdate": "usage_update", "used": 99, "size": 100}}})
        self.assertEqual(self.store.usage.summary(thread)["context"]["used_tokens"], 50)

    def test_telemetry_failure_does_not_break_streaming_or_completion(self):
        thread = self.create()
        connection = self.start(thread)
        with patch.object(self.store.usage, "record_context", side_effect=RuntimeError("database failure")), \
                self.assertLogs("agent_coord.kimi", level="WARNING"):
            self.update(thread, sessionUpdate="usage_update", used=50, size=100)
        with patch("agent_coord.kimi.backfill_usage", side_effect=RuntimeError("database failure")), \
                self.assertLogs("agent_coord.kimi", level="WARNING"):
            self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Done"})
            connection.future.set_result({"stopReason": "end_turn"})
        self.assertEqual(self.sessions.read(thread)["thread"]["turns"][-1]["status"], "completed")
        self.assertFalse(connection.closed)

    def test_journals_are_not_scanned_on_streamed_content_or_detail_reads(self):
        thread = self.create()
        connection = self.start(thread)
        with patch("agent_coord.kimi.backfill_usage", return_value={}) as capture:
            for _ in range(10):
                self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": "x"})
                self.sessions.kimi.request("thread/read", {"threadId": thread})
            capture.assert_not_called()
            connection.future.set_result({"stopReason": "end_turn"})
            capture.assert_called_once_with(self.store, thread)

    def test_completed_journal_import_uses_real_usage_store(self):
        thread = self.create()
        connection = self.start(thread)
        home = self.root / "native-kimi"
        directory = home / "sessions/workspace" / connection.native_id
        wire = directory / "agents/main/wire.jsonl"
        wire.parent.mkdir(parents=True)
        (directory / "state.json").write_text(json.dumps({"id": connection.native_id, "cwd": str(self.root)}))
        wire.write_text(json.dumps({"type": "metadata", "protocol_version": "1.5"}) + "\n" + json.dumps({
            "type": "usage.record", "agentId": "main", "model": "native-k3", "usageScope": "session",
            "usage": {"inputOther": 10, "output": 2, "inputCacheRead": 20, "inputCacheCreation": 3}}) + "\n")
        with patch.dict(os.environ, {"KIMI_CODE_HOME": str(home)}):
            self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Done"})
            connection.future.set_result({"stopReason": "end_turn"})
            summary = self.store.usage.summary(thread)
            self.assertEqual(summary["totals"]["total_tokens"], 35)
            self.assertEqual(summary["models"][0]["model"], "native-k3")
            self.assertEqual(summary["status"], "partial")
            self.sessions.kimi._capture_usage(thread)
            self.assertEqual(self.store.usage.summary(thread)["totals"]["total_tokens"], 35)

    def test_native_forms_preserve_multiple_questions_and_multiselect_in_yolo(self):
        thread = self.create(yolo=True)
        connection = self.start(thread)
        request = self.permission(thread, form=True)
        self.assertEqual(len(request["params"]["questions"]), 2)
        self.assertTrue(request["params"]["questions"][1]["multiSelect"])
        answers = {"q0": {"answers": ["Flask"]}, "q1": {"answers": ["Linux", "macOS"]}}
        with self.assertRaises(CoordinationError):
            self.sessions.answer(thread, request["key"], {"answers": {**answers, "q0": {"answers": ["invented"]}}})
        self.assertFalse(connection.writes)
        self.sessions.answer(thread, request["key"], {"answers": answers})
        self.assertEqual(connection.writes[-1]["result"], {"action": "accept", "content": {"q0": "Flask", "q1": ["Linux", "macOS"]}})
        request = self.permission(thread, form=True)
        self.sessions.answer(thread, request["key"], {"decision": "cancel"})
        self.assertEqual(connection.writes[-1]["result"], {"action": "cancel"})

    def test_question_permission_fallback_round_trips_opaque_option_ids(self):
        thread = self.create()
        connection = self.start(thread)
        request = self.permission(thread, question=True)
        self.assertEqual(request["params"]["questions"][0]["question"], "Choose one")
        self.sessions.answer(thread, request["key"], {"answers": {"tool-1": {"answers": ["q0_skip"]}}})
        self.assertEqual(connection.writes[-1]["result"]["outcome"]["optionId"], "q0_skip")

    def test_stop_disconnect_and_stale_events_do_not_affect_other_turns(self):
        first, second = self.create(), self.create()
        one, two = self.start(first), self.start(second)
        self.permission(first)
        self.sessions.interrupt(first)
        self.assertTrue(one.closed)
        self.assertIn("session/cancel", [m.get("method") for m in one.writes])
        self.assertFalse(self.sessions.pending_requests(first))
        self.assertTrue(self.sessions.read(second)["running"])
        self.start(first)
        one.callback({"method": "disconnected", "params": {"error": "stale"}})
        self.assertTrue(self.sessions.read(first)["running"])
        self.sessions.rpc.close()
        self.assertTrue(self.sessions.read(second)["running"])
        two.callback({"method": "disconnected", "params": {"error": "Native process crashed"}})
        self.assertEqual(self.sessions.read(second)["thread"]["turns"][-1]["status"], "failed")
        self.assertTrue(self.sessions.read(first)["running"])

    def test_settings_close_and_reopen_preserve_identity_and_workspace(self):
        thread = self.create(model="k3", effort="low")
        one = self.start(thread)
        one.future.set_result({"stopReason": "end_turn"})
        self.sessions.update(thread, {"yolo": True, "effort": "max"})
        two = self.start(thread)
        self.assertIs(two, one)
        self.assertEqual(two.native_id, one.native_id)
        self.assertEqual((two.effort, two.mode), ("max", "yolo"))
        two.future.set_exception(CoordinationError("Account quota exhausted"))
        self.assertIn("quota", self.sessions.read(thread)["thread"]["turns"][-1]["error"]["message"])
        self.sessions.close_work_thread(thread)
        self.sessions.reopen_work_thread(thread)
        self.assertEqual(self.start(thread).native_id, one.native_id)
        self.sessions.interrupt(thread)
        (self.root / "other").mkdir()
        with self.assertRaisesRegex(CoordinationError, "original workspace"):
            self.sessions.send(thread, {"message": "/cd other"})
        self.assertEqual(self.sessions.read(thread)["session"]["cwd"], str(self.root))

    def test_replacing_removed_model_reloads_existing_native_conversation_without_prompt(self):
        thread = self.create(model="k3", effort="low")
        original_native_id = self.sessions.kimi.native[thread]
        config = self.root / "kimi/config.toml"
        config.parent.mkdir(exist_ok=True)
        config.write_text('default_model="fast"\n[models.fast]\n')
        record = self.sessions.update(thread, {"model": "fast"})
        reopened = self.sessions.kimi.connections[thread]
        self.assertEqual(record["model"], "fast")
        self.assertEqual(reopened.native_id, original_native_id)
        calls = [method for method, _ in reopened.calls]
        self.assertTrue({"session/load", "session/resume"} & set(calls))
        self.assertNotIn("session/new", calls)
        self.assertNotIn("session/prompt", calls)

    def test_failed_settings_never_replace_native_history(self):
        thread = self.create()
        original = self.sessions.kimi.native[thread]
        self.sessions.kimi._shutdown(thread)
        factory = self.sessions.kimi.connection_factory
        def failing(store, callback, options):
            connection = factory(store, callback, options)
            connection.fail_model = "k3"
            return connection
        self.sessions.kimi.connection_factory = failing
        with self.assertRaisesRegex(CoordinationError, "configuration failed"):
            self.start(thread)
        self.sessions.kimi.connection_factory = factory
        connection = self.start(thread)
        self.assertEqual(connection.native_id, original)
        self.assertNotIn("session/new", [method for method, _ in connection.calls])

    def test_unsupported_client_requests_and_steering_are_rejected(self):
        thread = self.create()
        connection = self.start(thread)
        connection.callback({"id": 3, "method": "fs/write_text_file", "params": {
            "sessionId": connection.native_id, "path": str(self.root / "unexpected"), "content": "no"}})
        self.assertEqual(connection.writes[-1]["error"]["code"], -32601)
        self.assertFalse((self.root / "unexpected").exists())
        with self.assertRaisesRegex(CoordinationError, "steering"):
            self.sessions.send(thread, {"message": "steer", "expectedTurnId": self.sessions.active[thread]})

    def test_read_racing_with_completion_keeps_final_status_and_text(self):
        thread = self.create()
        connection = self.start(thread)
        self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Finished"})
        snapshots = []
        handler = self.sessions.kimi.on_event
        def before_browser_persists(message):
            if message["method"] == "turn/completed":
                snapshots.append(self.sessions.kimi.request("thread/read", {"threadId": thread})["thread"])
            handler(message)
        self.sessions.kimi.on_event = before_browser_persists
        connection.future.set_result({"stopReason": "end_turn"})
        turn = snapshots[0]["turns"][-1]
        self.assertEqual(turn["status"], "completed")
        self.assertEqual(turn["items"][-1]["text"], "Finished")
        self.assertEqual(snapshots[0]["status"]["type"], "idle")

    def test_empty_native_completion_is_a_visible_failure_and_survives_restart(self):
        thread = self.create()
        connection = self.start(thread)
        connection.future.set_result({"stopReason": "end_turn"})
        turn = self.sessions.read(thread)["thread"]["turns"][-1]
        self.assertEqual(turn["status"], "failed")
        self.assertIn("without a response", turn["error"]["message"])
        self.assertNotIn("hook", turn["error"]["message"])
        self.assertFalse(self.sessions.read(thread)["running"])
        self.sessions.close()
        self.sessions = self.make_sessions()
        self.assertEqual(self.sessions.read(thread)["thread"]["turns"][-1], turn)

    def test_native_refusal_cancellation_and_limits_are_not_success(self):
        for reason, status in (("refusal", "failed"), ("blocked", "failed"),
                               ("max_tokens", "failed"), ("max_turn_requests", "failed"),
                               ("cancelled", "interrupted")):
            with self.subTest(reason=reason):
                thread = self.create()
                connection = self.start(thread)
                connection.future.set_result({"stopReason": reason})
                turn = self.sessions.read(thread)["thread"]["turns"][-1]
                self.assertEqual(turn["status"], status)
                if status == "failed":
                    self.assertIn("error", turn)

    def test_tool_only_completion_is_preserved(self):
        thread = self.create()
        connection = self.start(thread)
        self.update(thread, sessionUpdate="tool_call", toolCallId="tool", title="Read", status="completed")
        connection.future.set_result({"stopReason": "end_turn"})
        self.assertEqual(self.sessions.read(thread)["thread"]["turns"][-1]["status"], "completed")

    def test_stop_and_new_turn_during_journal_read_cannot_finish_replacement(self):
        thread = self.create()
        original = self.start(thread)
        journal = self.sessions.kimi.journals[thread]
        def replace_turn():
            self.sessions.interrupt(thread)
            self.start(thread)
            return {"message": "Old prompt failed"}
        with patch.object(journal, "failure", side_effect=replace_turn):
            original.future.set_result({"stopReason": "end_turn"})
        turns = self.sessions.read(thread)["thread"]["turns"]
        self.assertEqual([turn["status"] for turn in turns], ["interrupted", "inProgress"])
        self.assertTrue(self.sessions.read(thread)["running"])

    def test_native_quota_failure_overrides_end_turn_even_after_tool_output(self):
        from agent_coord.app_control import AppControl
        self.store.register(session_id="parent", client="codex", cwd=str(self.root))
        for with_output, delayed_flush in ((False, False), (True, False), (True, True)):
            with self.subTest(with_output=with_output, delayed_flush=delayed_flush):
                thread = self.create()
                native = self.sessions.kimi.native[thread]
                directory = self.root / "kimi/sessions/workspace" / native
                directory.mkdir(parents=True)
                (directory / "state.json").write_text(json.dumps({"id": native, "cwd": str(self.root)}))
                path = directory / "agents/main/wire.jsonl"
                path.parent.mkdir(parents=True)
                path.write_text(json.dumps({"type": "metadata", "protocol_version": "1.5"}) + "\n")
                # Register creator provenance to exercise the real failure report.
                control = AppControl(self.store)
                with self.store._connection() as db:
                    db.execute("""INSERT INTO app_control_requests (request_id, operation, sender_session_id,
                        cwd, thread_id, payload_json, status, created_at, updated_at)
                        VALUES (?, 'create', 'parent', ?, ?, '{}', 'completed', 0, 0)""", (thread, str(self.root), thread))
                connection = self.start(thread)
                if with_output:
                    self.update(thread, sessionUpdate="agent_message_chunk", content={"type": "text", "text": "Working"})
                    self.update(thread, sessionUpdate="tool_call", toolCallId="tool", status="completed")
                prompt_record = {"type": "turn.prompt", "agentId": "main", "turnId": 4, "promptId": "new"}
                ended_record = {"type": "turn.ended", "agentId": "main", "turnId": 4, "reason": "failed", "error": {
                    "code": "provider.api_error", "name": "APIProviderQuotaExhaustedError",
                    "message": "429 You've reached your 5-hour usage limit.", "retryable": False,
                    "details": {"statusCode": 429, "private": "not retained"}}}
                with path.open("a") as journal:
                    journal.write(json.dumps(prompt_record) + "\n")
                    if not delayed_flush:
                        journal.write(json.dumps(ended_record) + "\n")
                def flush_turn_ended(_seconds):
                    with path.open("a") as journal:
                        journal.write(json.dumps(ended_record) + "\n")
                with patch("agent_coord.kimi_status.time.sleep", side_effect=flush_turn_ended if delayed_flush else None):
                    connection.future.set_result({"stopReason": "end_turn"})
                turn = self.sessions.read(thread)["thread"]["turns"][-1]
                self.assertEqual(turn["status"], "failed")
                self.assertEqual(turn["error"]["statusCode"], 429)
                self.assertEqual(turn["error"]["code"], "provider.api_error")
                self.assertNotIn("private", str(turn["error"]))
                self.assertTrue(self.sessions.persistence.flush(key=thread))
                messages = self.store.inbox("parent", mark_delivered=False)
                self.assertIn("5-hour usage limit", messages[-1]["body"])
                self.assertNotIn("hook", messages[-1]["body"])


class KimiTransportAndHookTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.environment = patch.dict(os.environ, {"KIMI_CODE_HOME": str(self.root / "kimi-home"),
            "AGENT_COORD_DB": str(self.store.database_path), "AGENT_COORD_CLIENT": "kimi", "AGENT_COORD_SESSION_ID": "ribbon-thread"})
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def test_hooks_preserve_user_config_and_are_inert_outside_ribbon_processes(self):
        path = self.root / "kimi-home/config.toml"
        path.parent.mkdir()
        original = 'default_model = "my-model"\n\n[[hooks]]\nevent = "Stop"\ncommand = "echo mine"\n'
        path.write_text(original)
        ensure_hooks()
        configured = path.read_text()
        ensure_hooks()
        self.assertEqual(path.read_text(), configured)
        self.assertTrue(configured.startswith(original))
        self.assertEqual(configured.count(START), 1)
        command = json.loads(next(line[10:] for line in configured.splitlines() if line.startswith('command = "if ')))
        env = {**os.environ, "AGENT_COORD_CLIENT": "other"}
        result = subprocess.run(command, shell=True, input="invalid JSON", capture_output=True, text=True, env=env)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        path.write_text(configured.replace(END, ""))
        with self.assertRaises(CoordinationError):
            ensure_hooks()

    def test_missing_packaged_hook_fails_before_changing_user_config(self):
        path = self.root / "kimi-home/config.toml"
        path.parent.mkdir()
        path.write_text('default_model = "my-model"\n')
        with patch("agent_coord.kimi_setup.cli_path", return_value=self.root / "backend/agent-coord"):
            with self.assertRaisesRegex(CoordinationError, "Kimi hook is missing"):
                ensure_hooks()
        self.assertEqual(path.read_text(), 'default_model = "my-model"\n')

    def hook(self, event, **extra):
        result = subprocess.run([sys.executable, str(SCRIPTS / "agent-coord-hook")], text=True, capture_output=True,
            input=json.dumps({"hook_event_name": event, "session_id": "native-kimi-id", "cwd": str(self.root), **extra}), check=True)
        return json.loads(result.stdout)

    def test_native_hook_uses_ribbon_identity_delivers_context_and_guards_writes(self):
        self.store.register(session_id="ribbon-thread", client="kimi", cwd=str(self.root))
        with self.store._connection() as db:
            db.execute("CREATE TABLE kimi_sessions (thread_id TEXT PRIMARY KEY, native_id TEXT, cwd TEXT)")
            db.execute("INSERT INTO kimi_sessions VALUES (?, ?, ?)", ("ribbon-thread", "native-kimi-id", str(self.root)))
        result = self.hook("UserPromptSubmit", prompt="Make a change")
        self.assertEqual(result, {})
        self.assertEqual(self.store.get_session("ribbon-thread")["client"], "kimi")
        with self.assertRaises(CoordinationError):
            self.store.get_session("native-kimi-id")
        self.store.register(session_id="peer", client="codex", cwd=str(self.root))
        self.store.begin_work(session_id="peer", scopes=["other/**"])
        denied = self.hook("PreToolUse", tool_name="Write", tool_input={"path": "src/file.py"})
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.store.begin_work(session_id="ribbon-thread", scopes=["src/**"])
        self.assertNotIn("permissionDecision", self.hook("PreToolUse", tool_name="Write", tool_input={"path": "src/file.py"}).get("hookSpecificOutput", {}))
        denied = self.hook("PreToolUse", tool_name="Edit", tool_input={"path": "other/file.py"})
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.store.send_message(sender_session_id="peer", recipient_session_id="ribbon-thread", body="Review this change", classification="action_required", reply_required=False)
        for event in ("PreToolUse", "PostToolUse"):
            self.assertNotIn("message", self.hook(event, tool_name="Write", tool_input={"path": "src/file.py"}))
        self.assertIn("Review this change", self.hook("UserPromptSubmit", prompt="Continue")["message"])

    def test_transport_handshake_environment_auth_failure_and_cleanup(self):
        source = '''import json,sys,os
for line in sys.stdin:
 m=json.loads(line)
 if m['method']=='initialize': result={'protocolVersion':1,'agentInfo':{'name':'Kimi Code CLI','version':'2.1.1'},'agentCapabilities':{'loadSession':True}}
 elif m['method']=='environment': result={k:os.environ.get(k) for k in ['AGENT_COORD_SESSION_ID','AGENT_COORD_CLIENT','CODEX_THREAD_ID','AGENT_COORD_DB']}
 else:
  print(json.dumps({'jsonrpc':'2.0','id':m['id'],'error':{'code':-32000,'message':'Authentication required'}}),flush=True);continue
 print(json.dumps({'jsonrpc':'2.0','id':m['id'],'result':result}),flush=True)
'''
        script = self.root / "fake.py"
        script.write_text(source)
        connection = KimiConnection(self.store, lambda message: None, {"cwd": str(self.root), "threadId": "child"}, command=[sys.executable, "-u", str(script)])
        self.addCleanup(connection.close)
        self.assertEqual(connection.initialize()["protocolVersion"], 1)
        env = connection.request("environment", {})
        self.assertEqual(env["AGENT_COORD_SESSION_ID"], "child")
        self.assertIsNone(env["CODEX_THREAD_ID"])
        self.assertEqual(env["AGENT_COORD_CLIENT"], "kimi")
        with self.assertRaisesRegex(ACPError, "kimi login"):
            connection.request("session/new", {})
        self.assertFalse(connection.pending)
        connection.close()
        self.assertIsNotNone(connection.process.poll())

    def test_missing_runtime_reports_the_supported_package(self):
        with patch.dict(os.environ, {"AGENT_COORD_KIMI_BIN": str(self.root / "missing")}):
            with self.assertRaisesRegex(CoordinationError, "@moonshot-ai/kimi-code"):
                resolve_runtime()

    def test_native_install_is_discovered_without_shell_path(self):
        executable = self.root / ".kimi-code/bin/kimi"
        executable.parent.mkdir(parents=True)
        executable.write_text("#!/bin/sh\n")
        executable.chmod(0o755)
        with patch.dict(os.environ, {}, clear=True), \
                patch("agent_coord.kimi_setup.Path.home", return_value=self.root), \
                patch("agent_coord.kimi_setup.shutil.which", return_value=None):
            self.assertEqual(resolve_runtime(), str(executable))
            with patch.dict(os.environ, {"AGENT_COORD_KIMI_BIN": str(self.root / "missing")}):
                with self.assertRaises(CoordinationError):
                    resolve_runtime()


    def test_install_survives_retirement_and_migrates_only_generated_hooks(self):
        import shutil
        import shlex
        from agent_coord.context import install_cli
        from agent_coord.kimi_config import read_config
        from agent_coord.kimi_setup import CONDITION, EVENTS

        checkout = self.root / ".worktrees/build/plugins/agent-coord/scripts"
        checkout.mkdir(parents=True)
        resources = self.root / "Applications/Ribbon Field.app/Contents/Resources"
        installed = resources / "backend"
        installed.mkdir(parents=True)
        for script in ("agent-coord", "agent-coord-hook"):
            shutil.copy2(SCRIPTS / script, checkout / script)
            shutil.copy2(SCRIPTS / script, installed / script)
        shutil.copytree(SCRIPTS / "agent_coord", installed / "agent_coord",
                        ignore=shutil.ignore_patterns("__pycache__", "web"))
        (resources / "backend.json").write_text(json.dumps({"python": sys.executable}))
        config = self.root / "kimi-home/config.toml"
        config.parent.mkdir()
        user_rule = '[[hooks]]\nevent = "UserPromptSubmit"\ncommand = "echo agent-coord-hook"\n# user policy\n'
        old = CONDITION + shlex.join([sys.executable, str(checkout / "agent-coord-hook")]) + "; fi"
        config.write_text(user_rule + "".join(f'[[hooks]]\nevent = "{event}"\ncommand = {json.dumps(old)}\ntimeout = 10\n'
                                              for event in EVENTS))
        orphan = config.read_text()[len(user_rule):]
        config.write_text(config.read_text() + START + "\n" + orphan + END + "\n")
        config.chmod(0o640)
        with patch.dict(os.environ, {"HOME": str(self.root)}), patch("agent_coord.context.cli_path", return_value=checkout / "agent-coord"), patch("agent_coord.kimi_setup.cli_path", return_value=checkout / "agent-coord"):
            receipt = install_cli(str(self.root / "bin"))
            ensure_hooks()
            original = config.read_bytes()
            ensure_hooks()
        self.assertEqual(config.read_bytes(), original)
        self.assertEqual(config.read_text().count(START), 1)
        self.assertEqual(config.read_text().count(END), 1)
        self.assertEqual(config.stat().st_mode & 0o777, 0o640)
        self.assertTrue(config.read_text().startswith(user_rule))
        rules = read_config(config)[1]["hooks"]
        self.assertEqual([r["event"] for r in rules[1:]], list(EVENTS))
        self.assertNotIn(".worktrees", config.read_text())
        shutil.rmtree(self.root / ".worktrees")
        self.store.register(session_id="ribbon-thread", client="kimi", cwd=str(self.root))
        subprocess.run([receipt["path"], "status"], check=True, capture_output=True)
        outcome = subprocess.run(rules[1]["command"], shell=True, check=True, text=True, capture_output=True,
            input=json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "fixture", "cwd": str(self.root)}))
        self.assertIsInstance(json.loads(outcome.stdout), dict)


if __name__ == "__main__":
    unittest.main()
