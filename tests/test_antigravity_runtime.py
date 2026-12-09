"""agy acp runtime resolution, 1.5 compatibility and native mid-turn steering."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import patch

from test_antigravity import CONFIG, FakeACP
from test_codex_app_server import BrowserSessions, CoordinationError, CoordinationStore, FakeCodex
from agent_coord import antigravity_setup
from agent_coord.antigravity import AntigravityConnection, AntigravityRPC, authenticate
from agent_coord.antigravity_setup import (
    VERSION,
    AntigravityRuntime,
    current_model,
    model_catalog,
    provider_directory,
    resolve_runtime,
    supports_native_compaction,
    supports_steering,
)
from agent_coord.antigravity_skills import prepare_skills
from agent_coord.provider_transport import ProviderCommandRejected
from agent_coord.acp import ACPError

# agy acp 1.5.16 session shape (recorded 2026-12-02): base models with a
# separate thinking level, combined identifiers under models.availableModels,
# and no YOLO session mode.
CLI_SESSION = {
    "models": {"currentModelId": "gemini-4-neon-high", "availableModels": [
        {"modelId": "gemini-4-neon-high", "name": "Gemini 4 Neon (High)"},
        {"modelId": "gemini-4-neon-xhigh", "name": "Gemini 4 Neon (XHigh)"}]},
    "modes": {"currentModeId": "default", "availableModes": [
        {"id": "default", "name": "Default"}, {"id": "accept-edits", "name": "Accept edits"},
        {"id": "auto", "name": "Auto"}, {"id": "plan", "name": "Plan"}]},
    "configOptions": [
        {"id": "model", "category": "model", "type": "select", "currentValue": "gemini-4-neon",
         "options": [{"value": "gemini-4-neon", "name": "Gemini 4 Neon"}]},
        {"id": "thought_level", "category": "thought_level", "type": "select", "currentValue": "high",
         "options": [{"value": "high", "name": "High"}, {"value": "xhigh", "name": "Extra"}]},
        {"id": "mode", "category": "mode", "type": "select", "currentValue": "default",
         "options": [{"value": "default", "name": "Default"}, {"value": "accept-edits", "name": "Accept edits"},
                     {"value": "auto", "name": "Auto"}, {"value": "plan", "name": "Plan"}]}],
}


def executable(path: Path, source: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)
    path.chmod(0o755)
    return path


def fake_cli(path: Path, version="1.5.16") -> Path:
    """A fake agy CLI: --version, then an ACP server that echoes its launch."""
    return executable(path, f'''#!{sys.executable}
import json, os, sys
if sys.argv[1:] == ["--version"]:
    print("{version}"); raise SystemExit(0)
for line in sys.stdin:
    m = json.loads(line)
    if m["method"] == "initialize":
        result = {{"protocolVersion": 1, "agentInfo": {{"name": "Antigravity ACP Server", "version": "{version}"}},
                  "agentCapabilities": {{"loadSession": True}}}}
    else:
        result = {{"argv": sys.argv[1:], "env": {{k: os.environ.get(k) for k in
                  ["AGY_CLI_FORCE_FILE_TOKEN_STORAGE", "ANTIGRAVITY_HARNESS_PATH", "GEMINI_HOME"]}}}}
    print(json.dumps({{"id": m["id"], "result": result}}), flush=True)
''')


class RuntimeResolutionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        environment = patch.dict(os.environ, {"HOME": str(self.root / "home"), "PATH": str(self.root / "bin"),
                                              "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1"})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("AGENT_COORD_ANTIGRAVITY_BIN", None)
        antigravity_setup._version_cache.clear()

    def managed(self, version):
        directory = provider_directory(self.store) / "runtime" / version
        executable(directory / "agy_acp_server.par", "#!/bin/sh\n")
        executable(directory / "localharness_external", "#!/bin/sh\n")
        return directory

    def test_installed_cli_is_preferred_over_managed_server(self):
        self.managed(VERSION)
        cli = fake_cli(self.root / "bin/agy")
        runtime = resolve_runtime(self.store)
        self.assertEqual((runtime.kind, runtime.source, runtime.version, runtime.binary), ("cli", "installed", "1.5.16", cli))
        self.assertIsNone(runtime.harness)
        profile = self.root / "profile"
        self.assertEqual(runtime.command(profile), [str(cli), "acp", "--gemini-dir", str(profile), "--app-data-dir", "antigravity-acp"])
        self.assertEqual(runtime.command(profile, skip_permissions=True)[-1], "--dangerously-skip-permissions")

    def test_home_local_bin_cli_is_found_without_path(self):
        cli = fake_cli(self.root / "home/.local/bin/agy")
        self.assertEqual(resolve_runtime(self.store).binary, cli)

    def test_cli_without_acp_falls_back_to_managed_versions_pinned_first(self):
        fake_cli(self.root / "bin/agy", version="1.4.9")
        self.managed("1.3.0")
        runtime = resolve_runtime(self.store)
        self.assertEqual((runtime.kind, runtime.source, runtime.version), ("server", "managed", "1.3.0"))
        self.assertEqual(runtime.command(self.root), [str(runtime.binary)] + (["--uid="] if sys.platform.startswith("linux") else []))
        self.assertEqual(runtime.command(self.root, skip_permissions=True), runtime.command(self.root))
        self.managed(VERSION)
        self.assertEqual(resolve_runtime(self.store).version, VERSION)

    def test_outdated_cli_on_path_does_not_hide_supported_home_cli(self):
        fake_cli(self.root / "bin/agy", version="1.4.9")
        supported = fake_cli(self.root / "home/.local/bin/agy", version="1.5.16")
        self.managed(VERSION)
        runtime = resolve_runtime(self.store)
        self.assertEqual((runtime.kind, runtime.binary), ("cli", supported))

    def test_later_path_entry_with_supported_cli_is_found(self):
        fake_cli(self.root / "bin/agy", version="1.4.9")
        supported = fake_cli(self.root / "later/agy", version="1.5.16")
        with patch.dict(os.environ, {"PATH": os.pathsep.join([str(self.root / "bin"), str(self.root / "later")])}):
            self.assertEqual(resolve_runtime(self.store).binary, supported)

    def test_configured_cli_beside_a_harness_helper_stays_a_cli(self):
        directory = self.root / "mixed"
        configured = fake_cli(directory / "agy", version="1.5.16")
        executable(directory / "localharness_external", "#!/bin/sh\n")
        with patch.dict(os.environ, {"AGENT_COORD_ANTIGRAVITY_BIN": str(configured)}):
            self.assertEqual(resolve_runtime(self.store).kind, "cli")

    def test_server_only_skips_installed_cli(self):
        fake_cli(self.root / "bin/agy")
        self.managed(VERSION)
        self.assertEqual(resolve_runtime(self.store, server_only=True).kind, "server")

    def test_renamed_configured_server_is_recognized_by_its_helper(self):
        directory = self.root / "custom-server"
        server = executable(directory / "antigravity-server", "#!/bin/sh\nexit 9\n")
        executable(directory / "localharness_external", "#!/bin/sh\n")
        with patch.dict(os.environ, {"AGENT_COORD_ANTIGRAVITY_BIN": str(server)}):
            runtime = resolve_runtime(self.store)
        self.assertEqual((runtime.kind, runtime.source, runtime.binary), ("server", "configured", server))

    def test_configured_binary_wins_and_is_validated(self):
        fake_cli(self.root / "bin/agy")
        server = self.managed("1.3.0") / "agy_acp_server.par"
        with patch.dict(os.environ, {"AGENT_COORD_ANTIGRAVITY_BIN": str(server)}):
            runtime = resolve_runtime(self.store)
        self.assertEqual((runtime.kind, runtime.source), ("server", "configured"))
        configured = fake_cli(self.root / "custom/agy", version="1.5.20")
        with patch.dict(os.environ, {"AGENT_COORD_ANTIGRAVITY_BIN": str(configured)}):
            runtime = resolve_runtime(self.store)
        self.assertEqual((runtime.kind, runtime.version, runtime.binary), ("cli", "1.5.20", configured))
        old = fake_cli(self.root / "old/agy", version="1.3.0")
        with patch.dict(os.environ, {"AGENT_COORD_ANTIGRAVITY_BIN": str(old)}):
            with self.assertRaisesRegex(CoordinationError, "1.5.0 or later"):
                resolve_runtime(self.store)

    def test_missing_runtime_explains_both_installation_paths(self):
        with self.assertRaisesRegex(CoordinationError, "agy CLI .*agent-coord antigravity install"):
            resolve_runtime(self.store)

    def test_cli_connection_launches_agy_acp_with_private_profile(self):
        fake_cli(self.root / "bin/agy")
        connection = AntigravityConnection(self.store, lambda message: None,
                                           {"cwd": str(self.root), "permission_mode": "yolo"})
        self.addCleanup(connection.close)
        initialized = connection.initialize()
        self.assertEqual(initialized["agentInfo"]["name"], "Antigravity ACP Server")
        self.assertEqual(connection.agent_version, "1.5.16")
        self.assertTrue(connection.skips_permissions)
        self.assertTrue(connection.runtime_identity.startswith("cli:"))
        self.assertEqual(connection.runtime_state()["agent_version"], "1.5.16")
        launch = connection.request("launch", {})
        profile = str(provider_directory(self.store) / "profile")
        self.assertEqual(launch["argv"], ["acp", "--gemini-dir", profile, "--app-data-dir", "antigravity-acp",
                                          "--dangerously-skip-permissions"])
        # agy acp shares the agy CLI Keychain login rather than a profile token file.
        self.assertIsNone(launch["env"]["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"])
        self.assertIsNone(launch["env"]["ANTIGRAVITY_HARNESS_PATH"])
        self.assertEqual(launch["env"]["GEMINI_HOME"], profile)

    def test_unknown_agent_name_is_still_rejected(self):
        source = '''import json,sys
for line in sys.stdin:
 m=json.loads(line)
 print(json.dumps({"id":m["id"],"result":{"protocolVersion":1,"agentInfo":{"name":"other"},"agentCapabilities":{}}}),flush=True)
'''
        script = self.root / "other.py"
        script.write_text(source)
        connection = AntigravityConnection(self.store, lambda message: None, {"cwd": str(self.root)},
                                           command=[sys.executable, "-u", str(script)])
        self.addCleanup(connection.close)
        with self.assertRaisesRegex(CoordinationError, "Unsupported Antigravity ACP protocol"):
            connection.initialize()


class CatalogTests(unittest.TestCase):
    def test_cli_catalog_keeps_combined_identifiers(self):
        self.assertEqual([m["model"] for m in model_catalog(CLI_SESSION)], ["gemini-4-neon-high", "gemini-4-neon-xhigh"])
        self.assertTrue(model_catalog(CLI_SESSION)[0]["isDefault"])
        self.assertEqual(current_model(CLI_SESSION), "gemini-4-neon-high")

    def test_legacy_catalog_uses_configuration_values(self):
        self.assertEqual([m["model"] for m in model_catalog({"configOptions": CONFIG})], ["gemini-test", "claude-test"])
        self.assertEqual(current_model({"configOptions": CONFIG}), "gemini-test")

    def test_steering_version_gate(self):
        self.assertTrue(supports_steering("1.5.16"))
        self.assertTrue(supports_steering("1.5.0"))
        self.assertFalse(supports_steering("1.3.0"))
        self.assertFalse(supports_steering(None))
        self.assertTrue(supports_native_compaction("1.5.22"))
        self.assertTrue(supports_native_compaction("1.5.27"))
        self.assertTrue(supports_native_compaction("1.6.0"))
        self.assertFalse(supports_native_compaction("1.5.21"))
        self.assertFalse(supports_native_compaction("1.5.2"))
        self.assertFalse(supports_native_compaction(None))


class SteeringACP(FakeACP):
    """agy acp 1.5 fake: each prompt gets its own future; settings are recorded."""
    agent_name = "Antigravity ACP Server"
    agent_version = "1.5.16"
    runtime_identity = None
    skips_permissions = False
    session = {"configOptions": CONFIG}

    def __init__(self, store, callback, options):
        super().__init__(store, callback, options)
        self.futures = []
        self.fail_next_submit = None
        self.submit_error = None

    def request(self, method, params, **kwargs):
        self.calls.append((method, params))
        if method in {"session/new", "session/resume", "session/load"}:
            return {"sessionId": params.get("sessionId", "native-" + str(len(self.calls))), **self.session}
        return {}

    def submit(self, method, params):
        self.calls.append((method, params))
        if self.fail_next_submit is not None:
            before_failure, self.fail_next_submit = self.fail_next_submit, None
            before_failure()
            error, self.submit_error = self.submit_error, None
            raise error or ProviderCommandRejected("Antigravity disconnected. Send again to resume.")
        self.future = Future()
        self.futures.append(self.future)
        return self.future


def provider_sessions(test, factory):
    temporary = tempfile.TemporaryDirectory()
    test.addCleanup(temporary.cleanup)
    test.root = Path(temporary.name).resolve()
    skills = patch("agent_coord.antigravity.prepare_skills",
                   side_effect=lambda store, cwd: prepare_skills(store, cwd, home=test.root))
    skills.start()
    test.addCleanup(skills.stop)
    test.store = CoordinationStore(test.root / "state.sqlite3")
    test.sessions = BrowserSessions(test.store, str(test.root), rpc_factory=FakeCodex,
        antigravity_factory=lambda s, event: AntigravityRPC(s, event, connection_factory=factory))
    test.addCleanup(test.sessions.close)
    test.provider = test.sessions.antigravity


class SteeringTests(unittest.TestCase):
    def setUp(self):
        provider_sessions(self, SteeringACP)
        self.thread = self.sessions.create({"client": "antigravity"})["session"]["thread_id"]
        self.sessions.send(self.thread, {"message": "Original task"})
        self.connection = self.provider.connections[self.thread]
        self.turn_id = self.sessions.active[self.thread]

    def update(self, **update):
        self.connection.callback({"method": "session/update", "params": {
            "sessionId": self.provider.native[self.thread], "update": update}})

    def say(self, text):
        self.update(sessionUpdate="agent_message_chunk", content={"type": "text", "text": text})

    def steer(self, message="Also end with BRAVO"):
        return self.sessions.send(self.thread, {"message": message, "expectedTurnId": self.turn_id})

    def direct_steer(self, text, turn_id=None):
        return self.provider.request("turn/steer", {"threadId": self.thread, "expectedTurnId": turn_id or self.turn_id,
                                                    "input": [{"type": "text", "text": text}]})

    def turn(self):
        return self.sessions.read(self.thread)["thread"]["turns"][-1]

    def test_steer_sends_second_prompt_and_superseded_end_turn_keeps_turn_running(self):
        self.update(sessionUpdate="tool_call", toolCallId="tool-1", title="sleep 8", status="in_progress",
                    rawInput={"CommandLine": "sleep 8"})
        self.assertEqual(self.steer(), {"turnId": self.turn_id})
        prompts = [params for method, params in self.connection.calls if method == "session/prompt"]
        self.assertEqual(len(prompts), 2)
        self.assertEqual(prompts[-1]["prompt"], [{"type": "text", "text": "Also end with BRAVO"}])
        self.assertEqual(prompts[-1]["sessionId"], self.provider.native[self.thread])
        # agy acp resolves the original prompt immediately, without an answer.
        self.connection.futures[0].set_result({"stopReason": "end_turn"})
        self.assertEqual(self.sessions.active[self.thread], self.turn_id)
        self.assertTrue(self.sessions.read(self.thread)["running"])
        self.update(sessionUpdate="tool_call_update", toolCallId="tool-1", status="completed", rawOutput="first-done")
        self.say("ALPHA BRAVO")
        self.connection.futures[1].set_result({"stopReason": "end_turn"})
        read = self.sessions.read(self.thread)
        self.assertFalse(read["running"])
        self.assertEqual(len(read["thread"]["turns"]), 1)
        turn = read["thread"]["turns"][-1]
        self.assertEqual(turn["status"], "completed")
        users = [item["content"][0]["text"] for item in turn["items"] if item["type"] == "userMessage"]
        self.assertEqual(users, ["Original task", "Also end with BRAVO"])
        self.assertEqual(turn["items"][-1]["text"], "ALPHA BRAVO")
        self.assertFalse(self.provider.superseded_outcomes)

    def test_expected_turn_mismatch_is_rejected_without_writing(self):
        before = len(self.connection.calls)
        with self.assertRaisesRegex(CoordinationError, "changed or finished"):
            self.direct_steer("late", turn_id="older-turn")
        self.assertEqual(len(self.connection.calls), before)

    def test_natural_completion_before_steer_rejects_it_as_not_sent(self):
        self.say("Done")
        self.connection.futures[0].set_result({"stopReason": "end_turn"})
        self.assertFalse(self.sessions.read(self.thread)["running"])
        with self.assertRaisesRegex(CoordinationError, "changed or finished"):
            self.direct_steer("late")
        self.assertEqual(len([c for c in self.connection.calls if c[0] == "session/prompt"]), 1)

    def test_natural_completion_racing_an_accepted_steer_extends_the_same_turn(self):
        self.steer()
        # The original prompt may also have ended on its own; either way the
        # steered prompt owns the Ribbon Field turn.
        self.say("Original answer")
        self.connection.futures[0].set_result({"stopReason": "end_turn"})
        self.assertEqual(self.sessions.active[self.thread], self.turn_id)
        self.say("Steered answer")
        self.connection.futures[1].set_result({"stopReason": "end_turn"})
        self.assertTrue(self.turn()["items"][-1]["text"].endswith("Steered answer"))
        self.assertFalse(self.sessions.read(self.thread)["running"])

    def test_failed_steer_write_restores_original_prompt_and_its_outcome(self):
        def original_finishes():
            self.say("Done")
            self.connection.futures[0].set_result({"stopReason": "end_turn"})

        self.connection.fail_next_submit = original_finishes
        with self.assertRaises(CoordinationError):
            self.direct_steer("lost")
        self.assertFalse(self.sessions.read(self.thread)["running"])
        turn = self.turn()
        self.assertEqual(turn["status"], "completed")
        self.assertNotIn("lost", json.dumps(turn["items"]))

    def test_failed_steer_write_without_original_outcome_keeps_turn_running(self):
        self.connection.fail_next_submit = lambda: None
        with self.assertRaises(CoordinationError):
            self.direct_steer("lost")
        self.assertTrue(self.sessions.read(self.thread)["running"])
        self.say("Done")
        self.connection.futures[0].set_result({"stopReason": "end_turn"})
        self.assertEqual(self.turn()["status"], "completed")

    def test_uncertain_steer_delivery_fails_turn_and_keeps_message(self):
        self.connection.fail_next_submit = lambda: None
        self.connection.submit_error = CoordinationError("Transport acknowledgement lost.")
        with self.assertRaises(CoordinationError):
            self.direct_steer("maybe delivered")
        self.assertFalse(self.sessions.read(self.thread)["running"])
        turn = self.turn()
        self.assertEqual(turn["status"], "failed")
        self.assertIn("maybe delivered", json.dumps(turn["items"]))
        self.assertNotIn(self.thread, self.provider.connections)

    def test_steered_turn_without_a_new_answer_is_not_completed(self):
        self.say("Original answer")
        self.direct_steer("Change course")
        self.connection.futures[0].set_result({"stopReason": "end_turn"})
        self.connection.futures[1].set_result({"stopReason": "end_turn"})
        self.assertEqual(self.turn()["status"], "failed")

    def test_steer_persists_new_request_before_submission(self):
        persisted = []
        original = self.provider._persist_session_state

        def record(thread_id):
            persisted.append(self.provider.active_request_ids.get(thread_id))
            original(thread_id)

        submit = self.connection.submit
        previous = self.provider.active_request_ids[self.thread]

        def checked_submit(method, params):
            # The saved binding already names the steering prompt.
            self.assertNotEqual(persisted[-1], previous)
            self.assertEqual(persisted[-1], self.provider.active_request_ids[self.thread])
            return submit(method, params)

        with patch.object(self.provider, "_persist_session_state", record), \
                patch.object(self.connection, "submit", checked_submit):
            self.direct_steer("Persist first")
        self.assertTrue(persisted)

    def test_approval_arriving_while_steer_is_saved_prevents_the_write(self):
        original = self.provider._persist_session_state
        arrived = []

        def approval_during_save(thread_id):
            if not arrived:
                arrived.append(True)
                self.connection.callback({"id": "perm-race", "method": "session/request_permission", "params": {
                    "sessionId": self.provider.native[self.thread],
                    "toolCall": {"toolCallId": "tool-r", "title": "Run?", "rawInput": {"command": "pwd"}},
                    "options": [{"optionId": "yes", "kind": "allow_once", "name": "Yes"}]}})
            original(thread_id)

        previous = self.provider.active_request_ids[self.thread]
        prompts = len(self.connection.futures)
        with patch.object(self.provider, "_persist_session_state", approval_during_save):
            with self.assertRaisesRegex(ProviderCommandRejected, "approval"):
                self.direct_steer("too late")
        self.assertEqual(len(self.connection.futures), prompts)
        self.assertEqual(self.provider.active_request_ids[self.thread], previous)
        self.assertNotIn("too late", json.dumps(self.turn()["items"]))

    def test_failed_steer_save_restores_the_original_binding(self):
        previous = self.provider.active_request_ids[self.thread]
        calls = []
        original = self.provider._persist_session_state

        def failing_first_save(thread_id):
            calls.append(thread_id)
            if len(calls) == 1:
                raise sqlite3.OperationalError("database is locked")
            original(thread_id)

        with patch.object(self.provider, "_persist_session_state", failing_first_save):
            with self.assertRaises(sqlite3.OperationalError):
                self.direct_steer("unsaved")
        self.assertEqual(self.provider.active_request_ids[self.thread], previous)
        self.assertNotIn("unsaved", json.dumps(self.turn()["items"]))
        self.assertTrue(self.sessions.read(self.thread)["running"])

    def test_original_outcome_survives_a_failing_rollback_save(self):
        original = self.provider._persist_session_state

        def finish_then_fail(thread_id):
            if not getattr(finish_then_fail, "done", False):
                finish_then_fail.done = True
                self.say("Original answer")
                self.connection.futures[0].set_result({"stopReason": "end_turn"})
                raise sqlite3.OperationalError("database is locked")
            raise sqlite3.OperationalError("database is still locked")

        with patch.object(self.provider, "_persist_session_state", finish_then_fail):
            with self.assertRaises(sqlite3.OperationalError):
                self.direct_steer("unsaved")
        self.assertEqual(self.turn()["status"], "completed")
        self.assertFalse(self.sessions.read(self.thread)["running"])

    def test_pending_approval_and_legacy_runtime_reject_steering(self):
        self.connection.callback({"id": "perm-1", "method": "session/request_permission", "params": {
            "sessionId": self.provider.native[self.thread],
            "toolCall": {"toolCallId": "tool-2", "title": "Run command?", "rawInput": {"command": "pwd"}},
            "options": [{"optionId": "yes", "kind": "allow_once", "name": "Yes"}]}})
        with self.assertRaisesRegex(ProviderCommandRejected, "approval"):
            self.direct_steer("x")
        self.provider.requests.clear()
        self.connection.agent_version = "1.3.0"
        with self.assertRaisesRegex(ProviderCommandRejected, "does not support steering"):
            self.direct_steer("x")
        self.assertFalse(self.provider.steering_supported(self.thread))
        # The standalone 1.5.2 server reports a 1.5 version but fails a second prompt.
        self.connection.agent_name, self.connection.agent_version = "antigravity-acp", "1.5.2"
        with self.assertRaisesRegex(ProviderCommandRejected, "does not support steering"):
            self.direct_steer("x")
        self.assertEqual(len([c for c in self.connection.calls if c[0] == "session/prompt"]), 1)

    def test_work_thread_reports_steering_capability(self):
        self.assertTrue(self.sessions.work_thread(self.thread, history=False)["can_steer"])
        self.connection.agent_version = "1.3.0"
        self.assertFalse(self.sessions.work_thread(self.thread, history=False)["can_steer"])

    def test_cancel_after_steer_finishes_interrupted(self):
        self.steer()
        self.connection.futures[0].set_result({"stopReason": "end_turn"})
        self.connection.futures[1].set_result({"stopReason": "cancelled"})
        self.assertEqual(self.turn()["status"], "interrupted")


class CompatibilityACP(SteeringACP):
    runtime_identity = "cli:/usr/local/bin/agy:1.5.16"
    session = CLI_SESSION

    def __init__(self, store, callback, options):
        super().__init__(store, callback, options)
        self.skips_permissions = options.get("permission_mode") == "yolo"


class CompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.runtime = AntigravityRuntime("cli", Path("/usr/local/bin/agy"), None, "installed", "1.5.16")
        self.server = AntigravityRuntime("server", Path("/opt/agy/agy_acp_server.par"), None, "managed", "1.5.2")
        resolver = patch("agent_coord.antigravity.resolve_runtime",
                         side_effect=lambda store, server_only=False: self.server if server_only else self.runtime)
        resolver.start()
        self.addCleanup(resolver.stop)
        provider_sessions(self, CompatibilityACP)

    @staticmethod
    def settings(connection):
        return [(method, params) for method, params in connection.calls if method.startswith("session/set")]

    def test_saved_combined_model_uses_set_model_and_yolo_uses_process_flag(self):
        thread = self.sessions.create({"client": "antigravity", "model": "gemini-4-neon-xhigh",
                                       "permission_mode": "yolo"})["session"]["thread_id"]
        connection = self.provider.connections[thread]
        self.assertTrue(connection.skips_permissions)
        native = self.provider.native[thread]
        self.assertEqual(self.settings(connection), [("session/set_model", {"sessionId": native, "modelId": "gemini-4-neon-xhigh"})])
        self.assertEqual(self.provider.effective_permissions[thread], "yolo")

    def test_agy_acp_connections_never_start_a_browser_sign_in(self):
        thread = self.sessions.create({"client": "antigravity"})["session"]["thread_id"]
        self.provider.permission_modes(str(self.root))
        self.provider.catalog = None
        self.provider.request("model/list", {})
        connection = self.provider.connections[thread]
        self.assertNotIn("authenticate", [method for method, _ in connection.calls])
        explicit = CompatibilityACP(self.store, lambda message: None, {"cwd": str(self.root)})
        authenticate(explicit, explicit=True)
        self.assertEqual(explicit.calls, [("authenticate", {"methodId": "oauth-personal"})])

    def test_standalone_server_still_authenticates(self):
        server = SteeringACP(self.store, lambda message: None, {"cwd": str(self.root)})
        server.agent_name = "antigravity-acp"
        authenticate(server)
        self.assertEqual(server.calls, [("authenticate", {"methodId": "oauth-personal"})])

    def test_legacy_auto_edit_maps_to_accept_edits(self):
        # Only conversations saved under ACP 1.3.0 carry this mode identifier.
        thread = self.sessions.create({"client": "antigravity"})["session"]["thread_id"]
        options = {**self.provider.options[thread], "permission_mode": "auto_edit", "yolo": False}
        connection = self.provider._connection(thread, options)
        self.assertEqual(self.provider.effective_permissions[thread], "auto_edit")
        self.assertIn(("session/set_config_option", {"sessionId": self.provider.native[thread], "configId": "mode",
                                                     "value": "accept-edits"}), self.settings(connection))

    def test_cli_permission_catalog_offers_process_level_yolo(self):
        catalog = self.provider.permission_modes(str(self.root))
        self.assertEqual([mode["id"] for mode in catalog], ["default", "accept-edits", "auto", "plan", "yolo"])

    def test_mode_update_without_models_keeps_combined_catalog(self):
        thread = self.sessions.create({"client": "antigravity"})["session"]["thread_id"]
        self.sessions.send(thread, {"message": "Hello"})
        connection = self.provider.connections[thread]
        connection.callback({"method": "session/update", "params": {"sessionId": self.provider.native[thread], "update": {
            "sessionUpdate": "config_option_update", "configOptions": CLI_SESSION["configOptions"]}}})
        self.assertEqual([m["model"] for m in self.provider.catalog], ["gemini-4-neon-high", "gemini-4-neon-xhigh"])

    def test_idle_process_from_older_runtime_is_replaced_and_session_resumed(self):
        thread = self.sessions.create({"client": "antigravity"})["session"]["thread_id"]
        old = self.provider.connections[thread]
        old.runtime_identity = "unrecorded"  # A process attached from an earlier backend.
        native = self.provider.native[thread]
        self.sessions.send(thread, {"message": "Continue"})
        new = self.provider.connections[thread]
        self.assertIsNot(new, old)
        self.assertTrue(old.closed)
        self.assertIn(("session/resume", {"cwd": str(self.root), "mcpServers": [], "sessionId": native}), new.calls)

    def test_signed_out_cli_falls_back_to_signed_in_server_and_keeps_conversation(self):
        thread = self.sessions.create({"client": "antigravity"})["session"]["thread_id"]
        native = self.provider.native[thread]
        self.provider.connections.pop(thread).close()
        launched = []
        factory = self.provider.connection_factory

        def launch(store, callback, options):
            connection = factory(store, callback, options)
            runtime = options.get("runtime") or self.runtime
            connection.runtime_identity = runtime.identity
            if runtime.kind == "cli":
                def signed_out(method, params, **kwargs):
                    connection.calls.append((method, params))
                    raise ACPError("Authentication required", -32000)
                connection.request = signed_out
            launched.append(runtime.kind)
            return connection

        self.provider.connection_factory = launch
        with patch("agent_coord.antigravity.server_signed_in", return_value=True):
            self.sessions.send(thread, {"message": "Continue"})
            self.assertEqual(launched, ["cli", "server"])
            connection = self.provider.connections[thread]
            self.assertEqual(connection.runtime_identity, self.server.identity)
            self.assertEqual(self.provider.native[thread], native)
            # The working server process is current while the CLI is signed out.
            self.assertTrue(self.provider._runtime_current(connection))

    def test_signed_out_cli_model_lookup_uses_signed_in_server(self):
        factory = self.provider.connection_factory
        launched = []

        def launch(store, callback, options):
            connection = factory(store, callback, options)
            runtime = options.get("runtime") or self.runtime
            connection.runtime_identity = runtime.identity
            launched.append(runtime.kind)
            if runtime.kind == "cli":
                def signed_out(method, params, **kwargs):
                    raise ACPError("Authentication required", -32000)
                connection.request = signed_out
            return connection

        self.provider.connection_factory = launch
        self.provider.catalog = None
        with patch("agent_coord.antigravity.server_signed_in", return_value=True):
            models = self.provider.request("model/list", {})["data"]
        self.assertTrue(models)
        self.assertEqual(launched, ["cli", "server"])

    def test_signed_out_cli_without_server_login_reports_sign_in(self):
        thread = self.sessions.create({"client": "antigravity"})["session"]["thread_id"]
        self.provider.connections.pop(thread).close()
        factory = self.provider.connection_factory

        def launch(store, callback, options):
            connection = factory(store, callback, options)
            connection.runtime_identity = self.runtime.identity
            def signed_out(method, params, **kwargs):
                raise ACPError("Authentication required", -32000)
            connection.request = signed_out
            return connection

        self.provider.connection_factory = launch
        with patch("agent_coord.antigravity.server_signed_in", return_value=False):
            with self.assertRaisesRegex(CoordinationError, "Authentication required"):
                self.provider._connection(thread, self.provider.options[thread])
        self.assertIsNone(self.provider.cli_signed_out_at)

    def test_active_turn_keeps_older_runtime_process(self):
        thread = self.sessions.create({"client": "antigravity"})["session"]["thread_id"]
        self.sessions.send(thread, {"message": "Long task"})
        old = self.provider.connections[thread]
        old.runtime_identity = "unrecorded"
        self.assertIs(self.provider._connection(thread, self.provider.options[thread]), old)
        self.assertFalse(old.closed)

    def test_runtime_state_is_persisted_for_reattachment(self):
        thread = self.sessions.create({"client": "antigravity", "yolo": True})["session"]["thread_id"]
        connection = self.provider.connections[thread]
        connection.runtime_state = lambda: {"identity": self.runtime.identity, "agent_version": "1.5.16",
                                            "skips_permissions": True}
        self.provider._persist_session_state(thread)
        with self.store.reading(), self.store._connection() as db:
            options = json.loads(db.execute("SELECT options_json FROM antigravity_sessions WHERE thread_id=?",
                                            (thread,)).fetchone()[0])
        self.assertEqual(options["_runtime"]["identity"], self.runtime.identity)
        self.assertTrue(options["_runtime"]["skips_permissions"])


if __name__ == "__main__":
    unittest.main()
