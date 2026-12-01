from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from test_browser_providers import CoordinationStore, CoordinationError
from agent_coord.claude_code import ClaudeConnection


CLI = '''import json, os, sys
for line in sys.stdin:
    message = json.loads(line)
    if message.get("type") == "control_request":
        if message["request"]["subtype"] == "disconnect":
            break
        response = {"args": sys.argv[1:], "parent": "CODEX_THREAD_ID" in os.environ,
                    "client": os.environ.get("AGENT_COORD_CLIENT"), "app_prompt": os.environ.get("AGENT_COORD_APP_PROMPT"),
                    "session": os.environ.get("AGENT_COORD_SESSION_ID"), "path": os.environ.get("PATH"),
                    "auth_env": {name: os.environ[name] for name in (
                        "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CONFIG_DIR") if name in os.environ}}
        print(json.dumps({"type": "control_response", "response": {
            "subtype": "success", "request_id": message["request_id"], "response": response}}), flush=True)
    elif message.get("type") == "user":
        print(json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": "Hello"}]}}), flush=True)
        print(json.dumps({"type": "result", "subtype": "success"}), flush=True)
'''


class ClaudeTransportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.fixture = self.root / "cli.py"
        self.fixture.write_text(CLI)
        # Isolate from the developer's ~/.claude.json Claude in Chrome setting.
        self.claude_config = self.root / "claude-config"
        self.claude_config.mkdir()
        environment = patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.claude_config)})
        environment.start()
        self.addCleanup(environment.stop)

    def connection(self, callback=lambda message: None, **options):
        connection = ClaudeConnection(self.store, callback,
            {"threadId": "test-session", "cwd": str(self.root), **options},
            command=[sys.executable, "-u", str(self.fixture)])
        self.addCleanup(connection.close)
        return connection

    def test_control_multiplexing_streaming_and_default_permissions(self):
        messages, complete = [], threading.Event()
        def receive(message):
            messages.append(message)
            if message["type"] == "result":
                complete.set()
        with patch.dict(os.environ, {"CODEX_THREAD_ID": "parent", "CLAUDECODE": "1"}):
            connection = self.connection(receive)
        result = connection.control("initialize")
        self.assertIn("stdio", result["args"])
        self.assertIn("--session-id", result["args"])
        self.assertEqual(result["args"][result["args"].index("--permission-mode") + 1], "default")
        self.assertNotIn("--allow-dangerously-skip-permissions", result["args"])
        self.assertFalse(result["parent"])
        self.assertEqual(result["client"], "claude")
        self.assertEqual(result["session"], "test-session")
        self.assertTrue(Path(result["path"].split(os.pathsep)[0], "agent-coord").is_file())
        connection.write({"type": "user", "message": {"role": "user", "content": "Hello"}})
        self.assertTrue(complete.wait(3))
        self.assertEqual([m["type"] for m in messages], ["assistant", "result"])

    def test_resume_yolo_and_settings_are_explicit(self):
        connection = self.connection(resume=True, yolo=True, model="sonnet", effort="high", developerInstructions="Checkpoints")
        args = connection.control("initialize")["args"]
        self.assertIn("--resume", args)
        self.assertNotIn("--session-id", args)
        self.assertIn("bypassPermissions", args)
        self.assertIn("--allow-dangerously-skip-permissions", args)
        self.assertEqual(args[args.index("--model") + 1], "sonnet")
        self.assertEqual(args[args.index("--effort") + 1], "high")

    def test_prompt_file_is_private_atomic_and_reused_on_resume(self):
        instructions = "Private instructions for this native session."
        def prompt_path(**options):
            result = self.connection(developerInstructions=instructions, **options).control("initialize")
            self.assertEqual(result["app_prompt"], "1")
            args = result["args"]
            self.assertNotIn(instructions, args)
            return Path(args[args.index("--append-system-prompt-file") + 1])
        path = prompt_path()
        self.assertEqual(path, self.root.resolve() / "prompts/test-session.txt")
        self.assertEqual(path.read_text(), instructions)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        previous = path.stat()
        self.assertEqual(prompt_path(resume=True), path)
        self.assertEqual((path.stat().st_ino, path.stat().st_mtime_ns), (previous.st_ino, previous.st_mtime_ns))
        instructions += " Revised."
        prompt_path(resume=True)
        self.assertNotEqual(path.stat().st_ino, previous.st_ino)
        self.assertEqual(path.read_text(), instructions)

    def test_older_cli_with_explicit_unknown_option_uses_inline_compatibility(self):
        self.fixture.write_text("import sys\nif sys.argv[-1] == '--append-system-prompt-file':\n"
                                "    sys.exit(\"error: unknown option '--append-system-prompt-file'\")\n" + CLI)
        args = self.connection(developerInstructions="Static instructions").control("initialize")["args"]
        self.assertEqual(args[args.index("--append-system-prompt") + 1], "Static instructions")
        self.assertNotIn("--append-system-prompt-file", args)

    def test_native_fork_uses_snapshot_and_child_identity(self):
        connection = self.connection(forkPath=str(self.root / "snapshot.jsonl"))
        result = connection.control("initialize")
        args = result["args"]
        self.assertEqual(args[args.index("--resume") + 1], str(self.root / "snapshot.jsonl"))
        self.assertIn("--fork-session", args)
        self.assertEqual(args[args.index("--session-id") + 1], "test-session")
        self.assertEqual(result["session"], "test-session")
        self.assertNotIn("--allow-dangerously-skip-permissions", args)

    def test_native_resume_id_does_not_replace_app_coordination_identity(self):
        result = self.connection(resume=True, nativeId="provider-native").control("initialize")
        args = result["args"]
        self.assertEqual(args[args.index("--resume") + 1], "provider-native")
        self.assertEqual(result["session"], "test-session")

    def test_shell_api_key_cannot_override_subscription_authentication(self):
        subscription_env = {"CLAUDE_CODE_OAUTH_TOKEN": "subscription-token",
                            "CLAUDE_CONFIG_DIR": str(self.root / "claude-config")}
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "shell-api-key", **subscription_env}):
            for options in ({}, {"resume": True}, {"probe": True}):
                with self.subTest(options=options):
                    connection = self.connection(**options)
                    self.assertEqual(connection.control("initialize")["auth_env"], subscription_env)
                    self.assertEqual(os.environ["ANTHROPIC_API_KEY"], "shell-api-key")

    def test_eof_releases_pending_control_request_and_notifies(self):
        event = threading.Event()
        connection = self.connection(lambda message: event.set() if message["type"] == "disconnected" else None)
        with self.assertRaisesRegex(CoordinationError, "disconnected"):
            connection.control("disconnect", timeout=3)
        self.assertTrue(event.wait(3))
        self.assertFalse(connection.pending)

    def test_callback_error_does_not_disconnect_a_live_provider(self):
        messages, complete = [], threading.Event()

        def receive(message):
            messages.append(message)
            if message["type"] == "assistant":
                raise sqlite3.OperationalError("database is locked")
            if message["type"] == "result":
                complete.set()

        connection = self.connection(receive)
        with self.assertLogs("agent_coord.claude_code", level="ERROR") as logs:
            connection.write({"type": "user", "message": {"role": "user", "content": "Hello"}})
            self.assertTrue(complete.wait(3))
        self.assertEqual([m["type"] for m in messages], ["assistant", "result"])
        self.assertTrue(connection.readers[0].is_alive())
        self.assertIsNone(connection.process.poll())
        self.assertIn("test-session", "\n".join(logs.output))
        self.assertIn("database is locked", "\n".join(logs.output))
        self.assertIn("database is locked", "\n".join(connection.errors))
        # A subsequent real EOF still fails pending controls and retains the cause.
        with self.assertRaisesRegex(CoordinationError, "database is locked"):
            connection.control("disconnect", timeout=3)

    def test_missing_cli_is_actionable(self):
        with self.assertRaisesRegex(CoordinationError, "Install Claude Code"):
            ClaudeConnection(self.store, lambda message: None,
                {"threadId": "test", "cwd": str(self.root)}, command=[str(self.root / "missing")])

    def test_model_probe_cannot_create_a_phantom_session_through_hooks(self):
        args = self.connection(probe=True).control("initialize")["args"]
        self.assertIn("--no-session-persistence", args)
        self.assertEqual(json.loads(args[args.index("--settings") + 1]), {"disableAllHooks": True})


    def write_claude_config(self, content):
        (self.claude_config / ".claude.json").write_text(content, encoding="utf-8")

    def test_chrome_flag_follows_user_default(self):
        self.write_claude_config(json.dumps({"claudeInChromeDefaultEnabled": True}))
        for options in ({}, {"resume": True}):
            with self.subTest(options=options):
                self.assertIn("--chrome", self.connection(**options).control("initialize")["args"])

    def test_chrome_flag_absent_when_disabled_missing_or_corrupt(self):
        for content in (json.dumps({"claudeInChromeDefaultEnabled": False}), json.dumps({}),
                        json.dumps({"claudeInChromeDefaultEnabled": "true"}), json.dumps([]), "{invalid", None):
            with self.subTest(content=content):
                if content is None:
                    (self.claude_config / ".claude.json").unlink(missing_ok=True)
                else:
                    self.write_claude_config(content)
                self.assertNotIn("--chrome", self.connection().control("initialize")["args"])

    def test_probe_never_enables_chrome(self):
        self.write_claude_config(json.dumps({"claudeInChromeDefaultEnabled": True}))
        args = self.connection(probe=True).control("initialize")["args"]
        self.assertNotIn("--chrome", args)
        self.assertEqual(json.loads(args[args.index("--settings") + 1]), {"disableAllHooks": True})


class ClaudeDiscoveryTests(unittest.TestCase):
    def setUp(self):
        from agent_coord.claude_code import ClaudeRPC
        from unittest.mock import Mock
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.probe = Mock()
        self.initialized = {"models": [{"value": "default", "resolvedModel": "concrete", "supportedEffortLevels": ["high"]}],
                            "commands": [{"name": "plugin:skill", "description": "Workspace skill"}]}
        self.probe.control.side_effect = lambda method: self.initialized if method == "initialize" else {
            "effective": {"model": "alias", "effortLevel": "medium"}, "applied": {"model": "concrete", "effort": "high"}}
        self.factory = Mock(return_value=self.probe)
        self.rpc = ClaudeRPC(self.store, lambda message: None, connection_factory=self.factory)
        self.addCleanup(self.rpc.close)

    def test_effective_settings_use_native_applied_values_without_persistence_or_prompt(self):
        result = self.rpc.request("config/read", {"cwd": str(self.root), "model": "alias"})
        self.assertEqual(result, {"config": {"model": "concrete", "model_reasoning_effort": "high"}})
        options = self.factory.call_args.args[2]
        self.assertEqual((options["cwd"], options["model"], options["probe"]), (str(self.root), "alias", True))
        self.probe.write.assert_not_called()
        self.probe.close.assert_called_once()
        self.assertEqual(self.rpc.catalog[0]["resolvedModel"], "concrete")
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM claude_sessions").fetchone()[0], 0)

    def test_skill_inventory_comes_from_initialize_and_always_closes_probe(self):
        result = self.rpc.request("skills/list", {"cwd": str(self.root)})
        self.assertEqual(result["data"], [{"name": "plugin:skill", "description": "Workspace skill", "scope": "claude"}])
        self.probe.control.assert_called_once_with("initialize")
        self.probe.write.assert_not_called()
        self.probe.close.assert_called_once()

    def test_failed_native_settings_close_probe_without_guessing(self):
        self.probe.control.side_effect = [self.initialized, {"effective": {"model": "alias"}}]
        with self.assertRaisesRegex(CoordinationError, "effective model"):
            self.rpc.request("config/read", {"cwd": str(self.root)})
        self.probe.close.assert_called_once()
