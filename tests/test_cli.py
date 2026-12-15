from __future__ import annotations

import json
import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PLUGIN_SCRIPTS = Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"
sys.path.insert(0, str(PLUGIN_SCRIPTS))

from agent_coord.cli import _parser, validate_claimed_bead
from agent_coord.cli import run as cli_run
from agent_coord.store import CoordinationError


class CliTests(unittest.TestCase):
    def test_role_commands_create_hand_off_and_release_only_the_callers_role(self):
        from agent_coord.store import CoordinationStore
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            database = str(root / "coord.sqlite3")
            store = CoordinationStore(database)
            for session in ("lead", "next"):
                store.register(session_id=session, client="codex", cwd=str(root))
            def run(*arguments, caller):
                with patch("agent_coord.cli.caller_session", return_value=caller):
                    return cli_run(_parser().parse_args(["--db", database, "role", *arguments]))
            created = run("create", "--name", "Field lead", caller="lead")
            self.assertEqual((created["name"], created["holder_session_id"]), ("Field lead", "lead"))
            with self.assertRaisesRegex(CoordinationError, "holds no role"):
                run("transfer", "--to-session", "lead", "--reason", "Take it", caller="next")
            handed = run("transfer", "--to-session", "next", "--reason", "Context exhausted", caller="lead")
            self.assertEqual(handed["holder_session_id"], "next")
            released = run("release", "--reason", "Finished", caller="next")
            self.assertIsNone(released["holder_session_id"])
            self.assertEqual([r["name"] for r in run("list", caller="lead")["data"]], ["Field lead"])

    def test_supervision_handoff_and_adoption_commands_follow_authority(self):
        from agent_coord.app_control import AppControl
        from agent_coord.store import CoordinationStore
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            database = str(root / "coord.sqlite3")
            store = CoordinationStore(database)
            for session in ("lead", "successor", "other", "child"):
                store.register(session_id=session, client="codex", cwd=str(root))
            control = AppControl(store)
            request = control.request("create", "lead", {"cwd": str(root), "name": "Child", "prompt": "Work"})
            control.claim(request["request_id"], "test")
            control.identified(request["request_id"], "child")
            control.complete(request["request_id"], result={"thread_id": "child"})
            handoff = ["--db", database, "thread", "transfer-supervision", "--to-session", "successor",
                       "--thread", "child", "--request-id", "handoff-1", "--reason", "Replace the lead"]
            with patch("agent_coord.cli.caller_session", return_value="lead"):
                result = cli_run(_parser().parse_args(handoff))
            self.assertEqual((result["mode"], result["from_session_id"], result["to_session_id"]),
                             ("handoff", "lead", "successor"))
            self.assertEqual([agent["thread_id"] for agent in result["agents"]], ["child"])
            record = cli_run(_parser().parse_args(["--db", database, "thread", "supervision", "--thread", "child"]))
            self.assertEqual((record["created_by"], record["supervisor"]), ("lead", "successor"))
            adopt = ["--db", database, "thread", "adopt", "--from-session", "other", "--from-supervisor", "successor",
                     "--thread", "child", "--request-id", "adopt-1", "--reason", "Successor closed"]
            with self.assertRaisesRegex(CoordinationError, "has not ended or been closed"):
                cli_run(_parser().parse_args(adopt))
            with self.assertRaisesRegex(CoordinationError, "supervised by successor, not lead"):
                cli_run(_parser().parse_args(["--db", database, "thread", "transfer-supervision", "--from-session", "lead",
                    "--to-session", "other", "--thread", "child", "--request-id", "handoff-2", "--reason", "Stale"]))
            store.end_session("successor")
            self.assertEqual(cli_run(_parser().parse_args(adopt))["mode"], "adoption")

    @patch("agent_coord.cli.CoordinationStore")
    def test_thread_usage_explicit_recovery_does_not_resume_provider(self, store_class):
        store = store_class.return_value
        args = _parser().parse_args(["thread", "usage", "--session-id", "one"])
        self.assertEqual(cli_run(args), store.usage.summary.return_value)
        store.usage.summary.assert_called_once_with("one")
        store.usage.backfill.assert_not_called()
        args = _parser().parse_args(["thread", "usage", "--session-id", "one", "--backfill",
                                    "--transcript-path", "/tmp/one.jsonl"])
        self.assertEqual(cli_run(args), store.usage.backfill.return_value)
        store.usage.backfill.assert_called_once_with("one", transcript_path="/tmp/one.jsonl")

    @patch("agent_coord.cli.CoordinationStore")
    def test_thread_usage_rejects_transcript_without_explicit_recovery(self, store_class):
        args = _parser().parse_args(["thread", "usage", "--session-id", "one", "--transcript-path", "/tmp/one.jsonl"])
        with self.assertRaises(CoordinationError):
            cli_run(args)
        store_class.return_value.usage.backfill.assert_not_called()

    @patch("agent_coord.cli.validate_claimed_bead")
    @patch("agent_coord.cli.CoordinationStore")
    def test_begin_work_accepts_scope_without_bead(self, store_class, validate) -> None:
        store = MagicMock()
        store_class.return_value = store
        store.get_session.return_value = {"cwd": "/tmp/repo"}
        store.begin_work.return_value = {"write_scope": ["src/**"], "bead_id": None}
        arguments = _parser().parse_args(
            [
                "begin-work",
                "--session-id",
                "one",
                "--scope",
                "src/**",
            ]
        )

        result = cli_run(arguments)

        validate.assert_not_called()
        store.begin_work.assert_called_once_with(
            session_id="one",
            scopes=["src/**"],
            bead_id=None,
            activity="implementing",
            lease_mode="write",
        )
        self.assertIsNone(result["bead_id"])

    def test_send_reply_required_boolean_option_parses(self) -> None:
        parser = _parser()
        for flags in ([], ["--reply-required", "--no-reply-required"]):
            with self.subTest(flags=flags), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                parser.parse_args(["send", "--session", "two", *flags, "hello"])
            self.assertEqual(error.exception.code, 2)
        self.assertFalse(
            parser.parse_args(
                [
                    "send", "--from-session", "one", "--session", "two",
                    "--no-reply-required", "hello",
                ]
            ).reply_required
        )
        self.assertTrue(
            parser.parse_args(
                [
                    "send", "--from-session", "one", "--session", "two",
                    "--reply-required", "hello",
                ]
            ).reply_required
        )

    def test_handoff_parses_audited_whole_declaration_transfer(self) -> None:
        arguments = _parser().parse_args(
            [
                "handoff",
                "--from-session",
                "sender",
                "--to-session",
                "recipient",
                "--target-bead",
                "work-b",
                "--scope",
                "src/**",
                "--patch-label",
                "adapter-v2",
                "--validation-boundary",
                "focused tests passed",
                "--validation-responsibility",
                "recipient runs full suite",
                "--mode",
                "validation",
            ]
        )

        self.assertEqual(arguments.recipient_session_id, "recipient")
        self.assertEqual(arguments.target_bead_id, "work-b")
        self.assertEqual(arguments.mode, "validation")

    @patch("agent_coord.cli.validate_claimed_bead")
    @patch("agent_coord.cli.CoordinationStore")
    def test_handoff_revalidates_changed_target_bead_immediately(
        self, store_class, validate
    ) -> None:
        store = MagicMock()
        store_class.return_value = store
        store.get_session.return_value = {
            "bead_id": "work-a",
            "cwd": "/tmp/repo",
        }
        store.handoff_work.return_value = {"handoff_id": "handoff-a"}
        arguments = _parser().parse_args(
            [
                "handoff",
                "--from-session",
                "sender",
                "--session",
                "recipient",
                "--bead",
                "work-b",
                "--patch-label",
                "adapter-v2",
                "--validation-boundary",
                "focused tests passed",
                "--validation-responsibility",
                "recipient",
                "--mode",
                "write",
            ]
        )

        result = cli_run(arguments)

        validate.assert_called_once_with("work-b", "/tmp/repo")
        store.handoff_work.assert_called_once()
        self.assertEqual(result["handoff_id"], "handoff-a")

    def test_delegate_parses_client_model_and_effort(self) -> None:
        arguments = _parser().parse_args(
            [
                "delegate",
                "--from-session",
                "parent",
                "--bead",
                "work-a",
                "--scope",
                "src/**",
                "--client",
                "claude",
                "--model",
                "opus",
                "--effort",
                "high",
                "--lease-mode",
                "validation",
                "Implement the feature.",
            ]
        )

        self.assertEqual(arguments.client, "claude")
        self.assertEqual(arguments.model, "opus")
        self.assertEqual(arguments.reasoning_effort, "high")
        self.assertEqual(arguments.lease_mode, "validation")

    @patch("agent_coord.cli.delegate_work")
    @patch("agent_coord.cli.CoordinationStore")
    def test_delegate_accepts_a_prompt_and_scope_without_beads(self, store_class, delegate) -> None:
        arguments = _parser().parse_args([
            "delegate", "--from-session", "parent", "--scope", "src/**",
            "--dry-run", "Implement the feature.",
        ])

        cli_run(arguments)

        self.assertIsNone(delegate.call_args.kwargs["bead_id"])
        self.assertEqual(delegate.call_args.kwargs["scopes"], ["src/**"])
        self.assertTrue(delegate.call_args.kwargs["dry_run"])

    @patch("agent_coord.cli.validate_claimed_bead")
    @patch("agent_coord.cli.CoordinationStore")
    def test_handoff_accepts_a_scope_only_declaration(self, store_class, validate) -> None:
        store = store_class.return_value
        store.get_session.return_value = {
            "bead_id": None, "cwd": "/tmp/repo", "write_scope": ["src/**"],
        }
        arguments = _parser().parse_args([
            "handoff", "--from-session", "sender", "--to-session", "recipient",
            "--patch-label", "feature", "--validation-boundary", "unit tests passed",
            "--validation-responsibility", "run full suite", "--mode", "validation",
        ])

        cli_run(arguments)

        validate.assert_not_called()
        store.handoff_work.assert_called_once()
        self.assertIsNone(store.handoff_work.call_args.kwargs["target_bead_id"])

    def test_delegate_defaults_to_codex_and_keeps_reasoning_effort_alias(self) -> None:
        arguments = _parser().parse_args(
            [
                "delegate",
                "--from-session",
                "parent",
                "--bead",
                "work-a",
                "--scope",
                "src/**",
                "--reasoning-effort",
                "medium",
                "Implement the feature.",
            ]
        )

        self.assertEqual(arguments.client, "codex")
        self.assertEqual(arguments.reasoning_effort, "medium")
        self.assertIsNone(arguments.runtime)
        self.assertEqual(arguments.lease_mode, "write")

    def test_delegate_parses_managed_runtime_and_ui_options(self) -> None:
        delegate = _parser().parse_args(
            [
                "delegate",
                "--from-session",
                "parent",
                "--bead",
                "work-a",
                "--scope",
                "src/**",
                "--runtime",
                "managed-pty",
                "implement",
            ]
        )
        ui = _parser().parse_args(
            [
                "ui",
                "--parent-session",
                "parent",
                "--cwd",
                "/tmp/repo",
                "--port",
                "9000",
                "--no-browser",
            ]
        )

        self.assertEqual(delegate.runtime, "managed-pty")
        self.assertEqual(ui.parent_session, "parent")
        self.assertEqual(ui.ui_cwd, "/tmp/repo")
        self.assertEqual(ui.port, 9000)
        self.assertTrue(ui.no_browser)

    @patch("agent_coord.cli.serve_ui")
    @patch("agent_coord.cli.CoordinationStore")
    def test_ui_preserves_the_selected_directory(self, store_class, serve) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            directory = root / "nested"
            directory.mkdir()
            with patch("agent_coord.cli.find_repository_root", return_value=str(root)):
                cli_run(_parser().parse_args(["ui", "--cwd", str(directory), "--no-browser"]))
            self.assertEqual(serve.call_args.kwargs["cwd"], str(directory))

    @patch("agent_coord.cli.shutil.which", return_value="/usr/local/bin/bd")
    @patch("agent_coord.cli.subprocess.run")
    def test_claimed_in_progress_bead_is_accepted(self, run, _which) -> None:
        issue = {"id": "repo-abc", "status": "in_progress", "assignee": "r"}
        run.return_value = subprocess.CompletedProcess(
            ["bd"], 0, stdout=json.dumps([issue]), stderr=""
        )
        self.assertEqual(validate_claimed_bead("repo-abc", "/tmp"), issue)

    @patch("agent_coord.cli.shutil.which", return_value="/usr/local/bin/bd")
    @patch("agent_coord.cli.subprocess.run")
    def test_unclaimed_bead_is_rejected(self, run, _which) -> None:
        issue = {"id": "repo-abc", "status": "open", "assignee": None}
        run.return_value = subprocess.CompletedProcess(
            ["bd"], 0, stdout=json.dumps([issue]), stderr=""
        )
        with self.assertRaises(CoordinationError):
            validate_claimed_bead("repo-abc", "/tmp")

    def test_wrapper_runs_without_installing_package(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "state.sqlite3"
            wrapper = PLUGIN_SCRIPTS / "agent-coord"
            result = subprocess.run(
                [
                    str(wrapper),
                    "--db",
                    str(database),
                    "register",
                    "--session-id",
                    "integration",
                    "--client",
                    "codex",
                    "--cwd",
                    directory,
                ],
                check=False,
                capture_output=True,
                text=True,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["session_id"], "integration")

    @staticmethod
    def _run(database: Path, *args: str, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
        wrapper = PLUGIN_SCRIPTS / "agent-coord"
        return subprocess.run(
            [str(wrapper), "--db", str(database), *args],
            check=False,
            capture_output=True,
            text=True,
            input=input_text,
        )

    def test_thread_update_pins_and_unpins_a_thread(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "state.sqlite3"
            self._run(database, "register", "--session-id", "one", "--client", "codex", "--cwd", directory)
            pinned = self._run(database, "thread", "update", "--session-id", "one", "--pin")
            self.assertEqual(pinned.returncode, 0, pinned.stderr)
            self.assertTrue(json.loads(pinned.stdout)["pinned"])
            unpinned = self._run(database, "thread", "update", "--session-id", "one", "--unpin")
            self.assertEqual(unpinned.returncode, 0, unpinned.stderr)
            self.assertFalse(json.loads(unpinned.stdout)["pinned"])
            both = self._run(database, "thread", "update", "--session-id", "one", "--pin", "--unpin")
            self.assertNotEqual(both.returncode, 0)
            self.assertIn("not allowed with argument", both.stderr)
        self.assertNotIn("pinned", vars(_parser().parse_args(["thread", "update", "--title", "Kept"])))
        self.assertTrue(vars(_parser().parse_args(["thread", "update", "--pin"]))["pinned"])

    def test_thread_attach_help_describes_user_started_threads(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(SystemExit):
            _parser().parse_args(["thread", "attach", "--help"])
        text = " ".join(output.getvalue().split())
        self.assertIn("whether the user or the parent started them", text)
        self.assertIn("need not have started the threads", text)
        self.assertNotIn("Session that started the threads", text)

    def test_inbox_wait_delivers_existing_message_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "state.sqlite3"
            self._run(
                database,
                "register",
                "--session-id",
                "one",
                "--client",
                "codex",
                "--cwd",
                directory,
            )
            self._run(
                database,
                "register",
                "--session-id",
                "two",
                "--client",
                "claude",
                "--cwd",
                directory,
            )
            self._run(
                database, "send", "--from-session", "one", "--session", "two", "--reply-required", "hi"
            )
            result = self._run(
                database, "inbox", "--session-id", "two", "--wait", "--timeout", "5"
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        messages = json.loads(result.stdout)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["body"], "hi")

    def test_inbox_wait_times_out_with_distinct_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "state.sqlite3"
            self._run(
                database,
                "register",
                "--session-id",
                "two",
                "--client",
                "claude",
                "--cwd",
                directory,
            )
            result = self._run(
                database, "inbox", "--session-id", "two", "--wait", "--timeout", "0.2"
            )
        self.assertEqual(result.returncode, 5, result.stderr)
        payload = json.loads(result.stderr)
        self.assertEqual(payload["session_id"], "two")
        self.assertIn("timeout_seconds", payload)

    def test_inbox_timeout_without_wait_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "state.sqlite3"
            self._run(
                database,
                "register",
                "--session-id",
                "two",
                "--client",
                "claude",
                "--cwd",
                directory,
            )
            result = self._run(
                database, "inbox", "--session-id", "two", "--timeout", "5"
            )
        self.assertEqual(result.returncode, 2, result.stderr)

    def test_inbox_wait_all_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "state.sqlite3"
            self._run(
                database,
                "register",
                "--session-id",
                "two",
                "--client",
                "claude",
                "--cwd",
                directory,
            )
            result = self._run(
                database, "inbox", "--session-id", "two", "--wait", "--all"
            )
        self.assertEqual(result.returncode, 2, result.stderr)

    def test_explicit_unread_inbox_and_obsolete_ack(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "state.sqlite3"
            for session_id, client in (("one", "codex"), ("two", "claude")):
                self._run(
                    database,
                    "register",
                    "--session-id",
                    session_id,
                    "--client",
                    client,
                    "--cwd",
                    directory,
                )
            self._run(
                database,
                "send",
                "--from-session",
                "one",
                "--session",
                "two",
                "--classification",
                "informational",
                "--no-reply-required",
                "FYI",
            )
            self._run(
                database, "send", "--from-session", "one", "--session", "two", "--reply-required", "act"
            )
            self._run(database, "inbox", "--session-id", "two")

            unread = self._run(
                database, "inbox", "--session-id", "two", "--unread", "--peek"
            )
            acknowledged = self._run(
                database, "ack", "--session-id", "two", "--all-unread"
            )
            empty = self._run(
                database, "inbox", "--session-id", "two", "--unread", "--peek"
            )

        self.assertEqual(unread.returncode, 0, unread.stderr)
        self.assertEqual(json.loads(unread.stdout), [])
        self.assertEqual(json.loads(acknowledged.stdout)["status"], "obsolete")
        self.assertEqual(json.loads(empty.stdout), [])

    def test_inbox_returns_actionable_fields_and_full_returns_delivery_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "state.sqlite3"
            self._run(database, "register", "--session-id", "one", "--client", "codex", "--cwd", directory,
                      "--name", "Parser owner")
            self._run(database, "register", "--session-id", "two", "--client", "claude", "--cwd", directory)
            empty = self._run(database, "inbox", "--session-id", "two")
            empty_full = self._run(database, "inbox", "--session-id", "two", "--full")
            body = "Review the parser.\n\nKeep the trailing whitespace rules.  " + "x" * 20000
            request = json.loads(self._run(database, "send", "--from-session", "one", "--session", "two",
                                           "--reply-required", "--thread-id", "parser-review", "-",
                                           input_text=body).stdout)
            peeked = self._run(database, "inbox", "--session-id", "two", "--unread", "--peek")
            delivered = self._run(database, "inbox", "--session-id", "two")
            history = self._run(database, "inbox", "--session-id", "two", "--all", "--full")
            reply = json.loads(self._run(database, "reply", "--from-session", "two", "--message-id",
                                         str(request["id"]), "Parser reviewed.").stdout)
            answer = self._run(database, "inbox", "--session-id", "one", "--wait", "--timeout", "5")
            answer_full = self._run(database, "inbox", "--session-id", "one", "--all", "--peek", "--full")

        for result in (empty, empty_full, peeked, delivered, history, answer, answer_full):
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(empty.stdout), [])
        self.assertEqual(json.loads(empty_full.stdout), [])
        message = {
            "id": request["id"], "sender_session_id": "one", "sender_name": "Parser owner",
            "classification": "action_required", "thread_id": "parser-review", "reply_required": True,
            "body": body.strip(),
        }
        self.assertEqual(json.loads(peeked.stdout), [message])
        self.assertEqual(json.loads(delivered.stdout), [message])
        self.assertEqual(peeked.stdout.count("\n"), 1)
        self.assertGreater(history.stdout.count("\n"), 10)
        complete = json.loads(history.stdout)[0]
        self.assertEqual({key: complete[key] for key in message}, message)
        self.assertEqual((complete["recipient_session_id"], complete["sender_client"], complete["in_reply_to"],
                          complete["terminal"], complete["acknowledged_at"]),
                         ("two", "codex", None, False, None))
        self.assertIsNotNone(complete["created_at"])
        self.assertIsNotNone(complete["delivered_at"])
        answered = json.loads(answer.stdout)
        self.assertEqual(answered, [{
            "id": reply["id"], "sender_session_id": "two", "classification": "action_required",
            "thread_id": "parser-review", "reply_required": False, "body": "Parser reviewed.",
            "in_reply_to": request["id"],
        }])
        self.assertEqual(json.loads(answer_full.stdout)[0]["recipient_session_id"], "one")

    def test_inbox_message_omits_delivery_bookkeeping_and_redundant_sender_fields(self) -> None:
        from agent_coord.cli import inbox_message
        message = {
            "id": 7, "sender_session_id": "one", "sender_name": "one", "sender_client": "codex",
            "sender_bead_id": "bd-12", "recipient_session_id": "two", "body": "  Indented body\n",
            "classification": "closure", "thread_id": "parser-review", "reply_required": False,
            "in_reply_to": None, "terminal": True, "created_at": "2026-12-09T00:00:00+00:00",
            "delivered_at": None, "acknowledged_at": None,
        }
        self.assertEqual(inbox_message(message), {
            "id": 7, "sender_session_id": "one", "classification": "closure", "thread_id": "parser-review",
            "reply_required": False, "body": "  Indented body\n",
        })
        self.assertNotIn("sender_name", inbox_message({**message, "sender_name": ""}))
        self.assertEqual(inbox_message({**message, "sender_name": "Parser owner", "in_reply_to": 3})["in_reply_to"], 3)

    def test_full_send_receipt_exposes_reply_required_and_accepts_opt_out_flag(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "state.sqlite3"
            for session_id, client in (("one", "codex"), ("two", "claude")):
                self._run(
                    database,
                    "register",
                    "--session-id",
                    session_id,
                    "--client",
                    client,
                    "--cwd",
                    directory,
                )
            result = self._run(
                database,
                "send",
                "--from-session",
                "one",
                "--session",
                "two",
                "--no-reply-required",
                "handoff received",
            )

            full = self._run(
                database,
                "send",
                "--from-session",
                "one",
                "--session",
                "two",
                "--no-reply-required",
                "--full",
                "handoff received",
            )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("reply_required", json.loads(result.stdout))
        self.assertEqual(full.returncode, 0, full.stderr)
        self.assertFalse(json.loads(full.stdout)["reply_required"])

    def test_send_receipt_reports_outcome_identifier_and_retry_key(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "state.sqlite3"
            for session_id in ("one", "two"):
                self._run(database, "register", "--session-id", session_id, "--client", "codex", "--cwd", directory)
            send = ("send", "--from-session", "one", "--session", "two", "--reply-required")
            plain = self._run(database, *send, "Review the parser.")
            keyed = self._run(database, *send, "--request-id", "review-parser", "Review the parser again.")
            retried = self._run(database, *send, "--request-id", "review-parser", "Review the parser again.")
            full = self._run(database, *send, "--full", "--request-id", "review-lexer", "Review the lexer.")
            retried_full = self._run(database, *send, "--full", "--request-id", "review-lexer", "Review the lexer.")
            inbox = self._run(database, "inbox", "--session-id", "two", "--all", "--peek")

        for result in (plain, keyed, retried, full, retried_full, inbox):
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
        self.assertEqual(plain.stdout.count("\n"), 1)
        self.assertNotIn(" ", plain.stdout)
        self.assertGreater(full.stdout.count("\n"), 10)
        plain_receipt = json.loads(plain.stdout)
        keyed_receipt = json.loads(keyed.stdout)
        self.assertEqual(plain_receipt, {"status": "ok", "id": plain_receipt["id"]})
        self.assertIsInstance(plain_receipt["id"], int)
        self.assertEqual(keyed_receipt, {"status": "ok", "id": keyed_receipt["id"], "request_id": "review-parser"})
        self.assertEqual(json.loads(retried.stdout), {**keyed_receipt, "idempotent": True})
        complete = json.loads(full.stdout)
        self.assertEqual(
            (complete["recipient_session_id"], complete["sender_session_id"], complete["request_id"],
             complete["idempotent"], complete["reply_required"], complete["classification"]),
            ("two", "one", "review-lexer", False, True, "action_required"),
        )
        self.assertTrue(complete["thread_id"].startswith("message:"))
        self.assertEqual(json.loads(retried_full.stdout)["id"], complete["id"])
        self.assertTrue(json.loads(retried_full.stdout)["idempotent"])
        self.assertEqual([message["id"] for message in json.loads(inbox.stdout)],
                         [plain_receipt["id"], keyed_receipt["id"], complete["id"]])

    def test_repeated_closure_receipt_reports_the_existing_message(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "state.sqlite3"
            for session_id in ("one", "two"):
                self._run(database, "register", "--session-id", session_id, "--client", "codex", "--cwd", directory)
            close = ("send", "--from-session", "one", "--session", "two", "--classification", "closure",
                     "--no-reply-required", "--thread-id", "parser-review")
            first = self._run(database, *close, "Parser review is complete.")
            second = self._run(database, *close, "Parser review is complete.")

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        receipt = json.loads(first.stdout)
        self.assertEqual(receipt, {"status": "ok", "id": receipt["id"]})
        self.assertEqual(json.loads(second.stdout), {**receipt, "idempotent": True})

    def test_send_and_reply_read_multiline_stdin(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "state.sqlite3"
            for session, client in (("one", "codex"), ("two", "claude")):
                self._run(database, "register", "--session-id", session, "--client", client, "--cwd", directory)
            body = 'First line\n\nLiteral `code`, $(text), "quotes", and café.\n'
            sent = self._run(database, "send", "--from-session", "one", "--session", "two",
                             "--reply-required", "-", input_text=body)
            self.assertEqual(sent.returncode, 0, sent.stderr)
            original = json.loads(sent.stdout)
            inbox = self._run(database, "inbox", "--session-id", "two", "--all", "--peek")
            self.assertEqual(json.loads(inbox.stdout)[0]["body"], body.strip())
            reply_body = "Findings:\n- Works across providers.\n- Keeps newlines.\n"
            reply = self._run(database, "reply", "--from-session", "two", "--message-id",
                              str(original["id"]), "-", input_text=reply_body)
            self.assertEqual(reply.returncode, 0, reply.stderr)
            self.assertEqual(json.loads(reply.stdout)["in_reply_to"], original["id"])
            inbox = self._run(database, "inbox", "--session-id", "one", "--all", "--peek")
            self.assertEqual(json.loads(inbox.stdout)[0]["body"], reply_body.strip())

    def test_empty_stdin_creates_neither_message_nor_reply(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "state.sqlite3"
            for session in ("one", "two"):
                self._run(database, "register", "--session-id", session, "--client", "claude", "--cwd", directory)
            for body in ("", " \n\t"):
                sent = self._run(database, "send", "--from-session", "one", "--session", "two",
                                 "--no-reply-required", "-", input_text=body)
                self.assertEqual(sent.returncode, 2, sent.stderr)
                self.assertIn("Message body must not be empty", sent.stderr)
            inbox = self._run(database, "inbox", "--session-id", "two", "--all", "--peek")
            self.assertEqual(json.loads(inbox.stdout), [])
            sent = self._run(database, "send", "--from-session", "one", "--session", "two",
                             "--reply-required", "Please reply")
            for body in ("", " \n\t"):
                reply = self._run(database, "reply", "--from-session", "two", "--message-id",
                                  str(json.loads(sent.stdout)["id"]), "-", input_text=body)
                self.assertEqual(reply.returncode, 2, reply.stderr)
                self.assertIn("Message body must not be empty", reply.stderr)
            inbox = self._run(database, "inbox", "--session-id", "one", "--all", "--peek")
            self.assertEqual(json.loads(inbox.stdout), [])

    def test_ambiguous_send_creates_no_message(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "state.sqlite3"
            for session in ("one", "two"):
                self._run(database, "register", "--session-id", session, "--client", "codex", "--cwd", directory)
            for classification in ("action_required", "informational", "closure"):
                result = self._run(database, "send", "--from-session", "one", "--session", "two",
                                   "--classification", classification, "Received, thanks!")
                self.assertEqual(result.returncode, 2)
                self.assertIn("--reply-required", result.stderr)
                self.assertIn("--no-reply-required", result.stderr)
            inbox = self._run(database, "inbox", "--session-id", "two", "--all", "--peek")
            self.assertEqual(json.loads(inbox.stdout), [])

    def test_reply_derives_target_and_reports_original_message(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "state.sqlite3"
            for session in ("one", "two"):
                self._run(database, "register", "--session-id", session, "--client", "codex", "--cwd", directory)
            sent = self._run(database, "send", "--from-session", "one", "--session", "two",
                             "--reply-required", "--full", "Please confirm receipt")
            original = json.loads(sent.stdout)
            reply = self._run(database, "reply", "--from-session", "two", "--message-id",
                              str(original["id"]), "Received, thanks!")
            self.assertEqual(reply.returncode, 0, reply.stderr)
            receipt = json.loads(reply.stdout)
            self.assertEqual(receipt["command"], "reply")
            self.assertEqual(receipt["recipient_session_id"], "one")
            self.assertEqual(receipt["thread_id"], original["thread_id"])
            self.assertEqual(receipt["in_reply_to"], original["id"])
            self.assertFalse(receipt["reply_required"])
            self.assertEqual(receipt["classification"], "action_required")
            unread = self._run(database, "inbox", "--session-id", "two", "--unread")
            self.assertEqual(json.loads(unread.stdout), [])
            inbox = self._run(database, "inbox", "--session-id", "one", "--peek")
            self.assertEqual(json.loads(inbox.stdout)[0]["body"], "Received, thanks!")
            invalid = self._run(database, "reply", "--from-session", "one", "--message-id",
                                str(receipt["id"]), "Thanks again")
            self.assertEqual(invalid.returncode, 2, invalid.stderr)
            self.assertIn("does not request a reply", invalid.stderr)
            override = self._run(database, "reply", "--from-session", "two", "--message-id",
                                 str(original["id"]), "--reply-required", "Another request")
            self.assertEqual(override.returncode, 2)


if __name__ == "__main__":
    unittest.main()
