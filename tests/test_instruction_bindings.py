"""Immutable per-thread system instructions and primary-agent bindings."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_codex_app_server import FakeCodex, BrowserSessions, CoordinationStore, CoordinationError
from test_browser_providers import FakeConnection, claude_factory
from test_antigravity import FakeACP
from test_claude_code import CLI
import test_muse
from agent_coord import instruction_bindings
from agent_coord.antigravity import AntigravityRPC
from agent_coord.app_control import AppControl, AppControlWorker
from agent_coord.claude_code import ClaudeConnection
from agent_coord.muse_code import MuseRPC

INSTRUCTIONS = "You review changes for correctness. Marker R-7731."
HEADING = instruction_bindings.INSTRUCTION_HEADING


def agent_file(directory: Path, name: str, body: str = "Review only.", *, description="Reviews changes.") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / (name + ".md")
    path.write_text(f"---\nname: {name}\ndescription: {description}\n---\n{body}\n")
    return path


class Fixture(unittest.TestCase):
    def setUp(self):
        instruction_bindings.forget()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        (self.root / ".git").mkdir()
        self.claude_config = self.root / "claude-config"
        self.claude_config.mkdir()
        environment = patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.claude_config),
                                              "XDG_CONFIG_HOME": str(self.root / "xdg")})
        environment.start()
        self.addCleanup(environment.stop)
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.addCleanup(instruction_bindings.forget)

    def make_sessions(self, **factories):
        sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex, **factories)
        self.addCleanup(sessions.close)
        return sessions


class CodexBindingTests(Fixture):
    def setUp(self):
        super().setUp()
        self.sessions = self.make_sessions()

    def calls(self, method, sessions=None):
        return [params for name, params in (sessions or self.sessions).rpc.calls if name == method]

    def test_creation_composes_prefix_and_pins_private_binding(self):
        created = self.sessions.create({"name": "Review", "system_instructions": "  " + INSTRUCTIONS + "\n"})
        thread_id = created["session"]["thread_id"]
        start = self.calls("thread/start")[-1]
        prefix = self.store.threads.instructions(thread_id)
        self.assertEqual(start["developerInstructions"], prefix + "\n\n" + HEADING + "\n" + INSTRUCTIONS)
        # Codex receives no adapter-only fields; baseInstructions stays untouched.
        self.assertNotIn("instructionRevision", start)
        self.assertNotIn("baseInstructions", start)
        summary = created["session"]["instruction_binding"]
        self.assertEqual(summary["system_instructions_characters"], len(INSTRUCTIONS))
        self.assertEqual(summary["mechanism"], "developer_instructions")
        self.assertTrue(summary["has_system_instructions"])
        self.assertNotIn("system_instructions", summary)
        listed = next(item for item in self.sessions.list_sessions() if item["thread_id"] == thread_id)
        self.assertNotIn(INSTRUCTIONS, json.dumps(listed))
        self.assertEqual(listed["instruction_binding"]["revision"], summary["revision"])
        with self.store.reading(), self.store._connection() as db:
            row = db.execute("SELECT * FROM thread_instruction_bindings WHERE thread_id = ?", (thread_id,)).fetchone()
        self.assertEqual(row["instruction_text"], INSTRUCTIONS)
        self.assertEqual(row["content_digest"], instruction_bindings.content_digest(INSTRUCTIONS))

    def test_imported_text_is_verbatim_and_subject_to_the_same_validation(self):
        content = "  Review.\r\n\tKeep indentation.\n"
        created = self.sessions.create({"system_instructions": {"verbatim": content}})
        self.assertTrue(self.calls("thread/start")[-1]["developerInstructions"].endswith(HEADING + "\n" + content))
        self.assertEqual(created["session"]["instruction_binding"]["system_instructions_bytes"], len(content.encode()))
        for invalid in (None, 12, "a\0b", "é" * 16384 + "\n"):
            with self.subTest(value=type(invalid)), self.assertRaises(CoordinationError):
                self.sessions.create({"system_instructions": {"verbatim": invalid}})
        self.assertEqual(len(self.calls("thread/start")), 1)

    def test_cold_resume_after_compaction_reapplies_the_same_developer_instructions(self):
        thread_id = self.sessions.create({"name": "Review", "system_instructions": INSTRUCTIONS})["session"]["thread_id"]
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=thread_id))
        start = self.calls("thread/start")[-1]["developerInstructions"]
        self.sessions.rpc.fast_turn = True
        self.sessions.send(thread_id, {"message": "First."})
        self.sessions.send(thread_id, {"message": "/compact"})
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=thread_id))
        # Released and reopened: the pinned row is read again, as after a restart.
        self.sessions.loaded.discard(thread_id)
        instruction_bindings.forget()
        self.sessions.read(thread_id)
        resume = self.calls("thread/resume")[-1]
        # Omission would lose the instructions at the next compaction.
        self.assertEqual(resume["developerInstructions"], start)

    def test_fork_copies_binding_to_its_own_identity(self):
        parent = self.sessions.create({"name": "Review", "system_instructions": INSTRUCTIONS})["session"]["thread_id"]
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=parent))
        self.sessions.rpc.fast_turn = True
        self.sessions.send(parent, {"message": "First."})
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=parent))
        child = self.sessions.fork_work_thread(parent)["thread_id"]
        fork = self.calls("thread/fork")[-1]
        self.assertIn(INSTRUCTIONS, fork["developerInstructions"])
        self.assertNotEqual(child, parent)
        parent_binding = instruction_bindings.load(self.store, parent)
        instruction_bindings.forget()
        child_binding = instruction_bindings.load(self.store, child)
        self.assertEqual(child_binding.revision, parent_binding.revision)
        self.assertEqual(child_binding.thread_id, child)
        self.assertEqual(self.sessions._record(child)["instruction_binding"]["revision"], parent_binding.revision)

    def test_unbound_thread_keeps_legacy_options(self):
        thread_id = self.sessions.create({"name": "Plain"})["session"]["thread_id"]
        start = self.calls("thread/start")[-1]
        self.assertEqual(start["developerInstructions"], self.store.threads.instructions(thread_id))
        self.assertNotIn(HEADING, start["developerInstructions"])
        self.assertIsNone(self.sessions._record(thread_id)["instruction_binding"])
        blank = self.sessions.create({"name": "Blank", "system_instructions": "   "})["session"]
        self.assertIsNone(blank["instruction_binding"])

    def test_unsupported_and_invalid_selections_fail_before_the_provider_starts(self):
        before = len(self.calls("thread/start"))
        with self.assertRaisesRegex(CoordinationError, "Codex does not support a primary agent"):
            self.sessions.create({"name": "Agent", "primary_agent": "reviewer"})
        with self.assertRaisesRegex(CoordinationError, "Kimi Code does not support thread system instructions"):
            self.sessions.create({"name": "Kimi", "client": "kimi", "system_instructions": INSTRUCTIONS})
        with self.assertRaisesRegex(CoordinationError, "Keep them under"):
            self.sessions.create({"name": "Long", "system_instructions": "x" * (instruction_bindings.MAXIMUM_INSTRUCTION_BYTES + 1)})
        self.assertEqual(len(self.calls("thread/start")), before)

    def test_bound_instructions_cannot_be_edited(self):
        thread_id = self.sessions.create({"name": "Review", "system_instructions": INSTRUCTIONS})["session"]["thread_id"]
        with self.assertRaisesRegex(CoordinationError, "fixed when it is created"):
            self.sessions.update(thread_id, {"system_instructions": "Different."})
        self.assertEqual(instruction_bindings.load(self.store, thread_id).text, INSTRUCTIONS)


class ClaudeBindingTests(Fixture):
    def setUp(self):
        super().setUp()
        self.agent = agent_file(self.root / ".claude" / "agents", "reviewer")
        self.sessions = self.make_sessions(claude_factory=claude_factory)

    def test_prompt_file_and_primary_agent_apply_on_creation_and_every_reopen(self):
        thread_id = self.sessions.create({"client": "claude", "name": "Review", "system_instructions": INSTRUCTIONS,
                                          "primary_agent": "reviewer"})["session"]["thread_id"]
        first = self.sessions.claude.connections[thread_id].options
        self.assertEqual(first["primaryAgent"], "reviewer")
        self.assertIn(INSTRUCTIONS, first["developerInstructions"])
        revision = first["instructionRevision"]
        self.sessions.claude.release(thread_id)
        self.sessions.claude.prewarm(thread_id)
        reopened = self.sessions.claude.connections[thread_id].options
        self.assertEqual((reopened["primaryAgent"], reopened["instructionRevision"]), ("reviewer", revision))
        self.assertEqual(reopened["developerInstructions"], first["developerInstructions"])

    def test_changed_agent_definition_holds_the_next_open(self):
        thread_id = self.sessions.create({"client": "claude", "name": "Review", "primary_agent": "reviewer"})["session"]["thread_id"]
        self.sessions.claude.release(thread_id)
        self.agent.write_text("---\nname: reviewer\ndescription: Changed.\n---\nWrite code.\n")
        with self.assertRaisesRegex(CoordinationError, "changed after this thread was created"):
            self.sessions.send(thread_id, {"message": "Hello"})

    def test_move_that_loses_the_agent_is_blocked(self):
        thread_id = self.sessions.create({"client": "claude", "name": "Review", "primary_agent": "reviewer"})["session"]["thread_id"]
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / ".git").mkdir()
        with self.assertRaisesRegex(CoordinationError, "Start a new thread there"):
            self.sessions._change_directory(thread_id, str(elsewhere))

    def test_roles_report_agents_and_folder_rules_separately(self):
        (self.root / "CLAUDE.md").write_text("Rules")
        agent_file(self.claude_config / "agents", "planner")
        roles = self.sessions.instruction_roles("claude", str(self.root))
        self.assertTrue(roles["supports_primary_agent"])
        self.assertEqual([agent["name"] for agent in roles["primary_agents"]], ["planner", "reviewer"])
        self.assertEqual(roles["rule_files"], [{"path": "CLAUDE.md", "kind": "file"}])
        codex = self.sessions.instruction_roles("codex", str(self.root))
        self.assertFalse(codex["supports_primary_agent"])
        self.assertEqual(codex["primary_agents"], [])


class ClaudeProcessTests(Fixture):
    def connection(self, **options):
        fixture = self.root / "cli.py"
        fixture.write_text(options.pop("script", CLI))
        connection = ClaudeConnection(self.store, lambda message: None, {"threadId": "thread-1", "cwd": str(self.root), **options},
                                      command=[sys.executable, "-u", str(fixture)])
        self.addCleanup(connection.close)
        return connection

    def test_private_text_uses_a_prompt_file_and_agent_argument(self):
        composed = "Prefix\n\n" + HEADING + "\n" + INSTRUCTIONS
        args = self.connection(developerInstructions=composed, primaryAgent="reviewer").control("initialize")["args"]
        self.assertEqual(args[args.index("--agent") + 1], "reviewer")
        path = Path(args[args.index("--append-system-prompt-file") + 1])
        self.assertEqual(path.read_text(), composed)
        self.assertNotIn(INSTRUCTIONS, " ".join(args))

    def test_inline_fallback_is_refused_for_private_text(self):
        script = ("import sys\nif sys.argv[-1] == '--append-system-prompt-file':\n"
                  "    sys.exit(\"error: unknown option '--append-system-prompt-file'\")\n" + CLI)
        with self.assertRaisesRegex(CoordinationError, "private system prompt file"):
            self.connection(script=script, developerInstructions="Prefix\n\n" + HEADING + "\n" + INSTRUCTIONS)


class AppendACP(FakeACP):
    def initialize(self):
        result = super().initialize()
        result["agentCapabilities"]["_meta"] = {"antigravity": {"systemPrompt": {"append": True}}}
        return result


class AntigravityBindingTests(Fixture):
    def setUp(self):
        super().setUp()
        self.connections = []

        def factory(store, callback, options):
            connection = AppendACP(store, callback, options)
            self.connections.append(connection)
            return connection
        self.factory = factory
        self.sessions = self.make_sessions(antigravity_factory=lambda s, event: AntigravityRPC(s, event, connection_factory=factory))

    def test_append_is_sent_by_resume_never_by_session_new(self):
        thread_id = self.sessions.create({"client": "antigravity", "name": "Review",
                                          "system_instructions": INSTRUCTIONS})["session"]["thread_id"]
        calls = [call for call in self.connections[-1].calls if call[0].startswith("session/")]
        methods = [method for method, _ in calls]
        self.assertEqual(methods[:2], ["session/new", "session/resume"])
        self.assertNotIn("_meta", calls[0][1])
        append = calls[1][1]["_meta"]["antigravity"]["systemPrompt"]["append"]
        self.assertTrue(append.endswith(HEADING + "\n" + INSTRUCTIONS))
        self.assertEqual(calls[1][1]["sessionId"], calls[0][1].get("sessionId", calls[1][1]["sessionId"]))
        # A new process for the same thread re-sends the same text exactly once.
        self.sessions.antigravity.connections.pop(thread_id).close()
        self.sessions.antigravity._connection(thread_id, self.sessions.antigravity.options[thread_id])
        reopened = [call for call in self.connections[-1].calls if call[0].startswith("session/")]
        self.assertEqual([method for method, _ in reopened][:1], ["session/resume"])
        self.assertEqual(reopened[0][1]["_meta"]["antigravity"]["systemPrompt"]["append"], append)
        self.assertEqual(self.sessions.antigravity.bound_append(thread_id), append)

    def test_runtime_without_append_capability_is_refused(self):
        self.sessions.close()
        self.connections.clear()
        plain = self.make_sessions(antigravity_factory=lambda s, event: AntigravityRPC(s, event, connection_factory=FakeACP))
        with self.assertRaisesRegex(CoordinationError, "can't apply thread instructions"):
            plain.create({"client": "antigravity", "name": "Review", "system_instructions": INSTRUCTIONS})

    def test_primary_agent_is_discovered_from_workspace_and_passed_to_the_process(self):
        agent_file(self.root / ".agents" / "agents", "auditor")
        agent_file(self.root / ".agents" / "agents", "helper", description="")
        roles = self.sessions.instruction_roles("antigravity", str(self.root))
        self.assertEqual([agent["name"] for agent in roles["primary_agents"]], ["auditor"])
        thread_id = self.sessions.create({"client": "antigravity", "name": "Audit", "primary_agent": "auditor"})["session"]["thread_id"]
        self.assertEqual(self.connections[-1].options["primaryAgent"], "auditor")
        with self.assertRaisesRegex(CoordinationError, "No Google Antigravity agent named missing"):
            self.sessions.create({"client": "antigravity", "name": "Missing", "primary_agent": "missing"})
        self.assertIsNotNone(instruction_bindings.load(self.store, thread_id))


class MuseBindingTests(Fixture):
    event, complete = test_muse.MuseTests.event, test_muse.MuseTests.complete

    def setUp(self):
        super().setUp()
        self.connections = []
        self.sessions = self.make_sessions(muse_factory=lambda store, event: MuseRPC(store, event, connection_factory=self.factory))

    def factory(self, store, callback, options):
        connection = test_muse.FakeMuse(store, callback, options)
        self.connections.append(connection)
        return connection

    def opened(self, connection):
        return [params for method, params in connection.calls if method in {"session/start", "session/resume"}]

    def test_bound_thread_sends_developer_prompt_on_start_and_resume(self):
        settings = self.root / "xdg" / "muse"
        settings.mkdir(parents=True)
        (settings / "settings.json").write_text(json.dumps({"run": {"developer_prompt": "Settings text."}}))
        thread_id = self.sessions.create({"client": "muse", "name": "Review", "system_instructions": INSTRUCTIONS})["session"]["thread_id"]
        self.sessions.send(thread_id, {"message": "Hello"})
        start = self.opened(self.connections[-1])[0]
        prompt = start["config"]["developerPrompt"]
        self.assertTrue(prompt.startswith("Settings text.\n\n" + self.store.threads.instructions(thread_id)))
        self.assertTrue(prompt.endswith(HEADING + "\n" + INSTRUCTIONS))
        # The static prefix is not repeated in the first input.
        sent = json.dumps([params for method, params in self.connections[-1].calls if method == "turn/start"])
        self.assertNotIn("Use the current tool shell identity", sent)
        self.complete(thread_id)
        self.sessions._await_persistence(thread_id)
        self.sessions.muse._shutdown(thread_id)
        self.sessions.send(thread_id, {"message": "Again"})
        resume = self.opened(self.connections[-1])[0]
        self.assertIn("sessionId", resume)
        self.assertEqual(resume["config"]["developerPrompt"], prompt)

    def test_unbound_thread_omits_developer_prompt(self):
        thread_id = self.sessions.create({"client": "muse", "name": "Plain"})["session"]["thread_id"]
        self.sessions.send(thread_id, {"message": "Hello"})
        start = self.opened(self.connections[-1])[0]
        self.assertNotIn("config", start)


class AppControlBindingTests(Fixture):
    def setUp(self):
        super().setUp()
        self.sessions = self.make_sessions()
        self.store.register(session_id="creator", client="codex", cwd=str(self.root), name="Creator")
        self.control = AppControl(self.store)

    def test_bound_request_carries_digest_and_uses_a_versioned_queue_state(self):
        staged = instruction_bindings.stage(self.store, INSTRUCTIONS)
        payload = {"cwd": str(self.root), "client": "codex", "name": "Review", "prompt": "Start.",
                   "instruction_binding": staged}
        receipt = self.control.request("create", "creator", payload, request_id="bound-1")
        self.assertEqual(receipt["status"], "queued")
        with self.store.reading(), self.store._connection() as db:
            row = db.execute("SELECT status, payload_json FROM app_control_requests WHERE request_id = 'bound-1'").fetchone()
        self.assertEqual(row["status"], "queued_bound_create")
        self.assertNotIn(INSTRUCTIONS, row["payload_json"])
        # An exact retry returns the same receipt; a changed binding conflicts.
        self.assertEqual(self.control.request("create", "creator", payload, request_id="bound-1")["request_id"], "bound-1")
        other = {**payload, "instruction_binding": instruction_bindings.stage(self.store, "Other.")}
        with self.assertRaisesRegex(CoordinationError, "different app request"):
            self.control.request("create", "creator", other, request_id="bound-1")
        worker = AppControlWorker(self.sessions)
        self.addCleanup(worker.close)
        worker.process_once()
        status = self.control.status("bound-1")
        self.assertEqual(status["status"], "completed", status)
        thread_id = status["thread_id"]
        self.assertEqual(instruction_bindings.load(self.store, thread_id).text, INSTRUCTIONS)
        self.assertNotIn(INSTRUCTIONS, json.dumps(status["result"]))
        detail = self.control.settings(thread_id, include_instructions=True)
        self.assertEqual(detail["instruction_binding"]["system_instructions"], INSTRUCTIONS)

    def test_unbound_request_keeps_the_legacy_queue_state(self):
        payload = {"cwd": str(self.root), "client": "codex", "name": "Plain", "prompt": "Start."}
        self.control.request("create", "creator", payload, request_id="plain-1")
        with self.store.reading(), self.store._connection() as db:
            status = db.execute("SELECT status FROM app_control_requests WHERE request_id = 'plain-1'").fetchone()[0]
        self.assertEqual(status, "queued")

    def test_unsupported_binding_is_rejected_before_queueing(self):
        payload = {"cwd": str(self.root), "client": "kimi", "name": "Kimi", "prompt": "Start.",
                   "instruction_binding": instruction_bindings.stage(self.store, INSTRUCTIONS)}
        with self.assertRaisesRegex(CoordinationError, "Kimi Code does not support"):
            self.control.request("create", "creator", payload, request_id="kimi-1")


if __name__ == "__main__":
    unittest.main()


class CommandLineBindingTests(Fixture):
    def parse(self, *argv):
        from agent_coord.cli import _parser
        return _parser().parse_args(["thread", "create", "--name", "Review", *argv, "Start."])

    def test_file_instructions_are_staged_privately_and_flags_are_exclusive(self):
        from agent_coord.cli import creation_binding
        source = self.root / "instructions.md"
        source.write_text(INSTRUCTIONS + "\n")
        binding = creation_binding(self.store, self.parse("--system-instructions-file", str(source),
                                                          "--primary-agent", "reviewer"))
        self.assertEqual(binding["system_instructions_digest"], instruction_bindings.content_digest(INSTRUCTIONS))
        self.assertEqual(binding["primary_agent"], "reviewer")
        self.assertEqual(instruction_bindings.staged_text(self.store, binding["system_instructions_digest"]), INSTRUCTIONS)
        self.assertEqual(creation_binding(self.store, self.parse()), {})
        with self.assertRaises(SystemExit), patch("sys.stderr"):
            self.parse("--system-instructions", "a", "--system-instructions-file", str(source))
        with self.assertRaisesRegex(CoordinationError, "must contain text"):
            creation_binding(self.store, self.parse("--system-instructions", "   "))

    def test_roles_command_reports_provider_support(self):
        from agent_coord.cli import _parser, run
        arguments = _parser().parse_args(["--db", str(self.store.database_path), "thread", "roles",
                                          "--client", "muse", "--cwd", str(self.root)])
        result = run(arguments, store=self.store)
        self.assertTrue(result["supports_system_instructions"])
        self.assertFalse(result["supports_primary_agent"])
