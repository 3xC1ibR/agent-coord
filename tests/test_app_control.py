from __future__ import annotations

import copy
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from test_codex_app_server import BrowserSessions, CoordinationStore, FakeCodex, PLUGIN_SCRIPTS
from test_browser_providers import claude_factory
from agent_coord.app_control import AppControl, AppControlWorker, EXPIRED_CATALOG_REQUESTS_SQL
from agent_coord.event_subscriptions import EventSubscriptions
from agent_coord.hook import handle
from agent_coord.message_timeline import message_timeline, message_cursor, message_changes
from agent_coord.store import CoordinationError
from agent_coord.thread_control import ThreadControl
from agent_coord.ui import make_ui_server


class AppControlTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        # An installed Kimi would otherwise supply its own models and conversations.
        environment = patch.dict("os.environ", {"KIMI_CODE_HOME": str(self.root / "kimi")})
        environment.start()
        self.addCleanup(environment.stop)
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.store.register(session_id="dispatcher", client="codex", cwd=str(self.root))
        self.sessions, self.worker = self.runtime()
        self.control = self.worker.control

    def runtime(self, cwd=None):
        sessions = BrowserSessions(self.store, str(cwd or self.root), rpc_factory=FakeCodex, claude_factory=claude_factory)
        self.addCleanup(sessions.close)
        worker = AppControlWorker(sessions)
        self.addCleanup(worker.close)
        return sessions, worker

    def request(self, client="codex", **values):
        body = dict(cwd=str(self.root), client=client, name="Deployment specialist", prompt="Explain the release process.", yolo=True)
        body.update(values)
        return self.control.request("create", "dispatcher", body)

    def create(self, client="codex", **values):
        request = self.request(client, **values)
        self.worker.process_once()
        result = self.control.status(request["request_id"])
        self.assertEqual(result["status"], "completed", result)
        return result["thread_id"]

    def test_catalog_cleanup_reads_only_catalog_requests_and_existing_databases_gain_its_index(self):
        with self.store._connection() as db:
            db.execute("DROP INDEX app_control_catalog_requests")
            db.executemany("""INSERT INTO app_control_requests
                (request_id, operation, sender_session_id, cwd, payload_json, status, created_at, updated_at)
                VALUES (?, ?, 'dispatcher', '/', '{}', 'completed', 1, 1)""",
                [("old-create", "create"), ("old-models", "models"), ("kept-models", "models")])
        AppControl(self.store)
        with self.store._connection() as db:
            plan = " / ".join(row[3] for row in db.execute(
                "EXPLAIN QUERY PLAN " + EXPIRED_CATALOG_REQUESTS_SQL, (2, "kept-models")))
            self.assertIn("app_control_catalog_requests", plan)
            db.execute(EXPIRED_CATALOG_REQUESTS_SQL, (2, "kept-models"))
            remaining = {row[0] for row in db.execute("SELECT request_id FROM app_control_requests")}
        self.assertEqual(remaining, {"old-create", "kept-models"})

    def cli(self, *arguments, session_id="dispatcher", expected=0, stdin=None):
        return self.coord_cli("thread", *arguments, session_id=session_id, expected=expected, stdin=stdin)

    def coord_cli(self, *arguments, session_id="dispatcher", expected=0, stdin=None):
        env = dict(os.environ, AGENT_COORD_SESSION_ID=session_id)
        result = subprocess.run([str(PLUGIN_SCRIPTS / "agent-coord"), "--db", str(self.store.database_path),
                                 *arguments], cwd=self.root, env=env,
                                input=stdin, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, expected, result.stderr)
        return json.loads(result.stdout if expected == 0 else result.stderr)

    def finish(self, thread_id, text="Direct answer"):
        if self.control.settings(thread_id)["client"] == "claude":
            connection = self.sessions.claude.connections[thread_id]
            connection.callback({"type": "system", "subtype": "init"})
            connection.callback({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})
            connection.callback({"type": "result", "subtype": "success"})
        else:
            turn = self.sessions.rpc.threads[thread_id]["turns"][-1]
            turn["items"].append({"type": "agentMessage", "id": "answer-" + turn["id"], "text": text})
            turn["status"] = "completed"
            self.sessions._event({"method": "turn/completed", "params": {"threadId": thread_id, "turn": copy.deepcopy(turn)}})
        # Completion callbacks publish durable bookkeeping asynchronously.
        # Workflow assertions below observe the committed completion boundary.
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=thread_id))

    def deliver(self, thread_id):
        # The agent acts in a turn whose start is already saved.
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=thread_id))
        with patch.dict(os.environ, {"AGENT_COORD_CLIENT": self.control.settings(thread_id)["client"]}):
            prompt = self.sessions.read(thread_id)['thread']['turns'][-1]['items'][0]['content'][0]['text']
            result = handle({"hook_event_name": "UserPromptSubmit", "session_id": thread_id, "cwd": str(self.root),
                             "prompt": prompt}, self.store)
            # The model sees the native prompt plus hook context. Idle peer
            # delivery now travels in the prompt itself, without a duplicate hook.
            context = result.get("hookSpecificOutput", {}).get("additionalContext", "")
            return "\n".join(part for part in (prompt, context) if part)

    def test_both_providers_answer_directly_then_accept_revision_and_later_dispatch(self):
        for client in ("codex", "claude"):
            with self.subTest(client=client):
                thread = self.create(client)
                self.sessions.inbox_wake.process_once()
                context = self.deliver(thread)
                self.assertIn("Explain the release process.", str(context))
                self.assertIn('"reply_required": false' , str(context))
                self.finish(thread)
                detail = self.sessions.read(thread)
                self.assertTrue(detail["work_thread"]["browser_session"])
                self.assertEqual(detail["work_thread"]["original_request"], "Explain the release process.")
                self.assertTrue(any(i.get("text") == "Direct answer" for t in detail["thread"]["turns"] for i in t["items"]))
                self.assertFalse(self.store.inbox("dispatcher", mark_delivered=False))
                self.store.begin_work(session_id=thread, scopes=["src/**"])
                self.sessions.send(thread, {"message": "Revise the implementation."})
                self.finish(thread, "Revision finished")
                self.store.end_work(thread)
                self.store.send_message(sender_session_id="dispatcher", recipient_session_id=thread,
                                        body="Revisit that release process.", reply_required=False)
                self.sessions.inbox_wake.process_once()
                self.assertTrue(self.sessions.read(thread)["running"])
                self.assertIn("Revisit", str(self.deliver(thread)))
                self.finish(thread)
                self.assertEqual(self.store.get_session(thread)["write_scope"], [])
                self.assertEqual(len(self.sessions.read(thread)["thread"]["turns"]), 3)
                self.assertEqual(self.store.list_delegations(), [])

    def test_top_level_prompt_matches_composer_at_each_provider_boundary(self):
        from test_antigravity import AntigravityRPC, FakeACP, prepare_skills
        from test_kimi import KimiRPC, FakeKimi
        from test_muse import MuseRPC, FakeMuse
        from agent_coord.organization import app_agent_creators
        from agent_coord.supervision import effective_supervisor

        sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex, claude_factory=claude_factory,
            antigravity_factory=lambda s, e: AntigravityRPC(s, e, connection_factory=FakeACP),
            kimi_factory=lambda s, e: KimiRPC(s, e, connection_factory=FakeKimi),
            muse_factory=lambda s, e: MuseRPC(s, e, connection_factory=FakeMuse))
        self.addCleanup(sessions.close)
        worker = AppControlWorker(sessions)
        self.addCleanup(worker.close)

        def provider_text(client, thread):
            if client == "codex":
                return [params["input"] for method, params in sessions.rpc.calls
                        if method == "turn/start" and params["threadId"] == thread][-1][-1]["text"]
            connection = getattr(sessions, client).connections[thread]
            if client == "claude":
                return connection.writes[-1]["message"]["content"][-1]["text"]
            method, field = ("turn/start", "input") if client == "muse" else ("session/prompt", "prompt")
            return [params[field] for name, params in connection.calls if name == method][-1][-1]["text"]

        with patch("agent_coord.antigravity.prepare_skills", side_effect=lambda store, cwd:
                   prepare_skills(store, cwd, home=self.root)):
            for client in ("codex", "claude", "antigravity", "kimi", "muse"):
                with self.subTest(client=client):
                    prompt = "$example /review 🧪\n\n  Preserve this indentation."
                    reference = sessions.create({"client": client})["session"]["thread_id"]
                    sessions.send(reference, {"message": prompt})
                    args = ("create", "--user-prompt", "--client", client, "--name", "Review",
                            "--wait", "0", "--request-id", "initial-" + client, "-")
                    request = self.cli(*args, stdin=prompt)
                    worker.process_once()
                    receipt = self.control.status(request["request_id"])
                    self.assertEqual(receipt["status"], "completed", receipt)
                    target = receipt["thread_id"]
                    self.assertEqual(provider_text(client, reference), prompt)
                    self.assertEqual(provider_text(client, target), provider_text(client, reference))
                    self.assertEqual(self.cli(*args, stdin=prompt), receipt)
                    worker.process_once()
                    self.assertEqual(self.store.inbox(target), [])
                    with self.store.reading(), self.store._connection() as db:
                        self.assertNotIn(target, app_agent_creators(db))
                        self.assertIsNone(effective_supervisor(db, target))
                        row = db.execute("SELECT sender_session_id FROM app_control_requests WHERE request_id=?",
                                         (receipt["request_id"],)).fetchone()
                        self.assertEqual(row[0], "dispatcher")
                    self.assertTrue(receipt["result"]["turn_id"])

    def test_user_prompt_formatting_commands_and_excluded_options(self):
        args = ("create", "--user-prompt", "--name", "Review", "--wait", "0")
        for flags in (("--mode", "orchestration"), ("--subscribe",), ("--reply-required",), ("--interactive",)):
            with self.subTest(flags=flags):
                self.assertIn("--user-prompt excludes", str(self.cli(*args, *flags, "Review", expected=2)))
        for prompt in ("$example\r\n  α 🧪\t\n\n", "/yolo", "/review Δ"):
            with self.subTest(prompt=prompt):
                request = self.cli(*args, "--no-subscribe", "-", stdin=prompt)
                self.worker.process_once()
                receipt = self.control.status(request["request_id"])
                self.assertEqual(receipt["status"], "completed", receipt)
                self.assertFalse(receipt["result"]["yolo"])
                turns = self.sessions.rpc.threads[receipt["thread_id"]]["turns"]
                self.assertEqual(len(turns), 1)
                self.assertEqual(turns[0]["items"][0]["content"], [{"type": "text", "text": prompt}])

    def test_unconfirmed_top_level_turn_is_never_replayed(self):
        args = ("create", "--user-prompt", "--name", "Review", "--request-id", "uncertain", "--wait", "0", "Review")
        request = self.cli(*args)
        original = self.sessions.send
        def lose_confirmation(*arguments, **options):
            original(*arguments, **options)
            raise CoordinationError("Lost provider confirmation")
        with patch.object(self.sessions, "send", side_effect=lose_confirmation):
            self.worker.process_once()
        receipt = self.control.status(request["request_id"])
        self.assertEqual(receipt["status"], "uncertain")
        self.assertEqual(self.cli(*args), receipt)
        self.worker.process_once()
        self.assertEqual(len(self.sessions.rpc.threads[receipt["thread_id"]]["turns"]), 1)

    def test_initial_reply_returns_to_creator_and_later_requests_keep_their_own_contract(self):
        for client in ("codex", "claude"):
            with self.subTest(client=client):
                creator = self.sessions.create(dict(cwd=str(self.root), client=client, name="Orchestrator"))["session"]["thread_id"]
                request = self.cli("create", "--from-session", creator, "--client", client,
                                   "--name", "Specialist", "--reply-required", "--wait", "0", "Investigate the release.", session_id=creator)
                self.worker.process_once()
                receipt = self.control.status(request["request_id"])
                self.assertEqual(receipt["status"], "completed", receipt)
                self.assertTrue(receipt["result"]["reply_required"])
                thread, initial_id = receipt["thread_id"], receipt["result"]["message_id"]
                initial = self.store.inbox(thread, mark_delivered=False)[0]
                self.assertEqual(initial["id"], initial_id)
                self.assertTrue(initial["reply_required"])
                self.assertNotIn("Answer the user directly", initial["body"])
                self.assertNotIn("does not require a reply", initial["body"])
                self.sessions.inbox_wake.process_once()
                context = str(self.deliver(thread))
                self.assertIn('"reply_required": true' , context)
                self.assertIn("Reply only when reply_required=true", context)
                self.finish(thread, "Findings available")
                self.assertFalse(self.store.inbox(creator, mark_delivered=False))

                reply = self.coord_cli("reply", "--message-id", str(initial_id),
                                       "Result: reviewed release artifacts; simulated validation passed.", session_id=thread)
                self.assertEqual(reply["in_reply_to"], initial_id)
                self.assertEqual(reply["thread_id"], initial["thread_id"])
                self.assertFalse(reply["reply_required"])
                self.sessions.inbox_wake.process_once()
                self.assertTrue(self.sessions.read(creator)["running"])
                self.assertIn("reviewed release artifacts", str(self.deliver(creator)))
                self.finish(creator, "Integrated result")

                # A direct revision can run while new coordination waits for idle.
                self.sessions.send(thread, {"message": "Revise the findings for me."})
                later = self.store.send_message(sender_session_id=creator, recipient_session_id=thread,
                                                body="Check the new evidence and return a revision.", reply_required=True)
                self.sessions.inbox_wake.process_once()
                self.assertEqual(len(self.sessions.read(thread)["thread"]["turns"]), 2)
                self.finish(thread, "Direct revision finished")
                self.sessions.inbox_wake.process_once()
                self.assertIn("new evidence", str(self.deliver(thread)))
                self.finish(thread, "Evidence reviewed")
                revision = self.coord_cli("reply", "--message-id", str(later["id"]), "Revised result", session_id=thread)
                self.assertEqual(revision["in_reply_to"], later["id"])
                self.assertFalse(revision["reply_required"])
                self.sessions.inbox_wake.process_once()
                self.assertIn("Revised result", str(self.deliver(creator)))
                self.finish(creator)

                self.store.send_message(sender_session_id=creator, recipient_session_id=thread,
                                        body="Answer this later question directly for the user.", reply_required=False)
                self.sessions.inbox_wake.process_once()
                context = str(self.deliver(thread))
                self.assertIn('"reply_required": false' , context)
                self.assertNotIn("Return the requested result to the creating agent", context)
                self.finish(thread, "Later direct answer")
                self.assertFalse(self.store.inbox(creator, mark_delivered=False))
                self.assertEqual(len(self.sessions.read(thread)["thread"]["turns"]), 4)

    def test_creator_projection_is_independent_of_provider_reply_contract_and_reuse(self):
        direct = self.sessions.create(dict(cwd=str(self.root), name="User thread"))["session"]["thread_id"]
        self.assertIsNone(self.sessions.work_thread(direct)["created_by_thread_id"])
        self.assertIsNone(self.sessions.work_thread(direct)["creation_mode"])
        for client in ("codex", "claude"):
            for reply_required in (False, True):
                with self.subTest(client=client, reply_required=reply_required):
                    child = self.create(client, reply_required=reply_required)
                    self.store.send_message(sender_session_id=direct, recipient_session_id=child,
                                            body="Reuse your research", reply_required=True)
                    detail = self.sessions.work_thread(child)
                    self.assertEqual(detail["created_by_thread_id"], "dispatcher")
                    self.assertEqual(detail["created_by"]["thread_id"], "dispatcher")
                    self.assertTrue(detail["created_by"]["available"])
                    self.assertIsNone(detail["creation_mode"])
        with patch.object(self.sessions, "family_snapshot", wraps=self.sessions.family_snapshot) as projection:
            listed = self.sessions.list_work_threads()
        self.assertEqual(projection.call_count, 1, "one list reads the shared family snapshot once")
        self.assertEqual(sum(t["created_by_thread_id"] == "dispatcher" for t in listed), 4)
        self.store.threads.update("dispatcher", attention="archived")
        self.assertEqual(sum(t["created_by_thread_id"] == "dispatcher"
                             for t in self.sessions.list_work_threads()), 4)

    def test_identified_creation_keeps_origin_when_delivery_is_uncertain(self):
        request = self.request(mode="orchestration")
        self.assertTrue(self.control.claim(request["request_id"], "test-runtime"))
        child = self.sessions.create(dict(cwd=str(self.root), name="Identified agent"))["session"]["thread_id"]
        self.control.identified(request["request_id"], child)
        self.control.complete(request["request_id"], error="Delivery interrupted", uncertain=True)
        self.assertEqual(self.sessions.work_thread(child)["created_by_thread_id"], "dispatcher")
        self.assertEqual(self.sessions.work_thread(child)["creation_mode"], "orchestration")

    def test_orchestration_mode_survives_cli_retry_restart_and_reuse_without_changing_reply_contract(self):
        for client in ("codex", "claude"):
            for reply_required in (False, True):
                with self.subTest(client=client, reply_required=reply_required):
                    args = ("create", "--client", client, "--name", "Research", "--mode", "orchestration",
                            "--reply-required" if reply_required else "--no-reply-required",
                            "--request-id", f"mode-{client}-{reply_required}", "--wait", "0", "Research this task.")
                    queued = self.cli(*args)
                    with patch.object(self.sessions, "create", wraps=self.sessions.create) as create:
                        self.worker.process_once()
                    self.assertNotIn("mode", create.call_args.args[0])
                    receipt = self.cli(*args)
                    self.assertEqual(receipt["status"], "completed")
                    self.assertEqual(receipt["result"]["mode"], "orchestration")
                    self.assertEqual(receipt["result"]["reply_required"], reply_required)
                    child = receipt["thread_id"]
                    self.assertEqual(self.sessions.work_thread(child)["creation_mode"], "orchestration")
                    self.store.send_message(sender_session_id="dispatcher", recipient_session_id=child,
                                            body="Answer this later request directly", reply_required=False)
                    reopened, _ = self.runtime()
                    projected = {t["thread_id"]: t for t in reopened.list_work_threads()}[child]
                    self.assertEqual(projected["creation_mode"], "orchestration")
                    self.assertEqual(projected["created_by_thread_id"], "dispatcher")
                    control = AppControl(CoordinationStore(self.store.database_path))
                    with self.store._connection() as db:
                        payload = json.loads(db.execute("SELECT payload_json FROM app_control_requests WHERE request_id = ?",
                                                        (queued["request_id"],)).fetchone()[0])
                    payload.pop("mode")
                    with self.assertRaisesRegex(CoordinationError, "different app request"):
                        control.request("create", "dispatcher", payload, request_id=queued["request_id"])
                    self.assertEqual(len(self.store.inbox(child, mark_delivered=False)), 2)

    def test_creation_mode_validation_and_omission_preserve_legacy_retries(self):
        for value in ("", "dispatch", "grouped", 0, False, [], {}):
            with self.subTest(value=value), self.assertRaisesRegex(CoordinationError, "Creation mode"):
                self.request(mode=value)
        self.assertEqual(self.control.pending(), [])
        self.assertFalse(self.sessions.rpc.calls)
        payload = dict(cwd=str(self.root), name="Agent", prompt="Question", client="codex")
        original = self.control.request("create", "dispatcher", payload, request_id="legacy-mode")
        self.assertEqual(self.control.request("create", "dispatcher", {**payload, "mode": None},
                                             request_id="legacy-mode"), original)
        self.worker.process_once()
        receipt = self.control.status(original["request_id"])
        self.assertIsNone(receipt["result"]["mode"])
        self.assertIsNone(self.sessions.work_thread(receipt["thread_id"])["creation_mode"])

    def test_empty_pending_scan_needs_no_independent_write_transaction(self):
        with self.store._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            self.assertEqual(self.control.pending(), [])

    def test_creator_outside_workspace_remains_labelled_but_unavailable(self):
        other = self.root / "other"
        other.mkdir()
        child = self.create(cwd=str(other))
        restricted, _ = self.runtime(cwd=other)
        detail = restricted.work_thread(child)
        self.assertEqual(detail["created_by_thread_id"], "dispatcher")
        self.assertFalse(detail["created_by"]["available"])

    def test_cli_creation_is_queued_then_confirmed_with_identity_settings_and_link(self):
        receipt = self.cli("create", "--name", "Research specialist", "--yolo", "--model", "available-model",
                           "--effort", "high", "--request-id", "research-1", "--wait", "0", "-", stdin="Question\nwith literal $HOME and `text`.")
        self.assertEqual(receipt["status"], "queued")
        self.assertIsNone(receipt["thread_id"])
        native_request = self.sessions.rpc.request

        def register_before_creation(method, params=None):
            result = native_request(method, params)
            if method == "thread/start":
                self.store.register(session_id=result["thread"]["id"], client="codex", cwd=str(self.root))
            return result

        with patch.object(self.sessions.rpc, "request", register_before_creation):
            self.worker.process_once()
        receipt = self.cli("request-status", "--request-id", "research-1")
        self.assertEqual(receipt["status"], "completed")
        record = receipt["result"]
        self.assertFalse(record["reply_required"])
        self.assertEqual((record["model"], record["effort"], record["yolo"]), ("available-model", "high", True))
        self.assertEqual(record["session_id"], receipt["thread_id"])
        self.assertTrue(record["url"].startswith("agentcoord://thread/" + record["thread_id"]))
        thread = self.store.threads.get(record["thread_id"])
        self.assertIn("literal $HOME", thread["original_request"])
        self.assertEqual(thread["title"], "Research specialist")
        self.assertEqual(self.cli("settings", "--session-id", record["thread_id"])["model"], "available-model")

    def test_cli_explicit_no_reply_matches_default_request_on_retry(self):
        args = ("create", "--name", "Direct specialist", "--request-id", "direct", "--wait", "0")
        self.cli(*args, "Question")
        self.cli(*args, "--no-reply-required", "Question")
        self.worker.process_once()
        receipt = self.control.status("direct")
        self.assertFalse(receipt["result"]["reply_required"])
        initial = self.store.inbox(receipt["thread_id"], mark_delivered=False)
        self.assertEqual(len(initial), 1)
        self.assertFalse(initial[0]["reply_required"])
        self.assertIn("Answer the user directly", initial[0]["body"])

    def test_default_subscription_returns_result_without_worker_reply_for_both_providers(self):
        for client in ("codex", "claude"):
            with self.subTest(client=client):
                creator = self.sessions.create(dict(client=client, name="Creator"))["session"]["thread_id"]
                queued = self.cli("create", "--from-session", creator, "--client", client,
                                  "--name", "Worker", "--mode", "orchestration", "--wait", "0", "Do the work.", session_id=creator)
                self.worker.process_once()
                receipt = self.control.status(queued["request_id"])["result"]
                child = receipt["session_id"]
                self.assertTrue(receipt["subscribe"])
                self.assertFalse(receipt["reply_required"])
                self.assertTrue(receipt["subscription_id"])
                self.sessions.inbox_wake._dispatch(child)
                self.deliver(child)
                checkpoint = self.store.threads.checkpoint(child, {
                    "phase": "finished", "summary": "Implemented and checked.", "next_step": None,
                    "context_lifecycle": {
                        "assignment_message_id": receipt["message_id"], "recommendation": "reuse",
                        "reason": "The debugging constraints remain useful.", "reuse_for": ["Fixes"],
                        "fresh_for": ["Independent review"]}})
                self.finish(child)
                # Late bookkeeping in the same turn must not replace the frozen report.
                self.store.threads.checkpoint(child, {"summary": "Late bookkeeping.", "context_lifecycle": None})
                # A later user turn must not replace the saved completion result.
                self.sessions.send(child, {"message": "A separate follow-up."})
                self.store.threads.checkpoint(child, {"phase": "discussion", "summary": "Another task."})
                self.sessions.event_subscriptions.process_once()
                messages = self.store.inbox(creator, mark_delivered=False)
                self.assertEqual(len(messages), 1)
                self.assertFalse(messages[0]["reply_required"])
                outcome = json.loads(messages[0]["body"])["outcomes"][0]
                self.assertEqual(outcome["assignment_message_id"], receipt["message_id"])
                self.assertEqual(outcome["checkpoint"]["id"], checkpoint["checkpoint"]["id"])
                self.assertEqual(outcome["context_lifecycle"]["recommendation"], "reuse")
                self.assertEqual(outcome["checkpoint"]["summary"], "Implemented and checked.")
                self.finish(child, "Follow-up done")
                self.sessions.event_subscriptions.process_once()
                self.assertEqual(len(self.store.inbox(creator, mark_delivered=False)), 1)
                self.sessions.inbox_wake._dispatch(creator)
                self.assertTrue(self.sessions.read(creator)["running"])
                self.finish(creator)

    def test_subscription_opt_out_preserves_result_and_does_not_wake_creator(self):
        request = self.cli("create", "--name", "Independent", "--no-subscribe", "--wait", "0", "Do the work.")
        self.worker.process_once()
        receipt = self.control.status(request["request_id"])["result"]
        self.assertFalse(receipt["subscribe"])
        self.assertIsNone(receipt["subscription_id"])
        child = receipt["session_id"]
        self.sessions.inbox_wake._dispatch(child)
        self.deliver(child)
        self.store.threads.checkpoint(child, {"phase": "finished", "summary": "Saved result."})
        self.finish(child)
        self.sessions.event_subscriptions.process_once()
        self.assertEqual(self.store.inbox("dispatcher", mark_delivered=False), [])
        self.assertEqual(self.store.threads.get(child)["checkpoint"]["summary"], "Saved result.")
        self.assertEqual(self.sessions.event_subscriptions.list("dispatcher"), [])

    def test_subscription_choice_is_validated_and_stable_across_retries(self):
        for value in (None, 0, 1, "false", [], {}):
            with self.subTest(value=value), self.assertRaisesRegex(CoordinationError, "subscribe must be a boolean"):
                self.request(subscribe=value)
        args = ("create", "--name", "Worker", "--request-id", "subscription-retry", "--wait", "0")
        self.cli(*args, "Work")
        self.cli(*args, "--subscribe", "Work")
        self.cli(*args, "--no-subscribe", "Work", expected=2)
        self.worker.process_once()
        result = self.control.status("subscription-retry")["result"]
        self.assertTrue(result["subscribe"])
        self.cli(*args, "--subscribe", "Work")
        self.assertEqual(len(self.sessions.event_subscriptions.list("dispatcher")), 1)

    def test_terminal_creation_and_cli_watch_wait_for_finished_checkpoint(self):
        args = ("create", "--name", "Worker", "--subscribe-terminal", "--wait", "0",
                "--request-id", "terminal-creation", "Complete the assignment.")
        queued = self.cli(*args)
        self.cli(*args)
        self.worker.process_once()
        receipt = self.control.status(queued["request_id"])["result"]
        self.assertTrue(receipt["subscribe_terminal"])
        child = receipt["session_id"]
        self.sessions.inbox_wake._dispatch(child)
        self.assertIn("Save a finished checkpoint", self.deliver(child))
        self.finish(child)
        events = self.sessions.event_subscriptions
        watched = self.coord_cli("subscribe", "--terminal-session", child)
        self.assertEqual(events.process_once(), [])
        self.store.end_session(child)  # An idle provider handle may be released between turns.
        self.assertEqual(events.process_once(), [])
        self.store.threads.checkpoint(child, {"phase": "finished", "summary": "Requested result."})
        events.process_once()
        for subscription_id in (receipt["subscription_id"], watched["id"]):
            with self.subTest(subscription_id=subscription_id):
                outcome = events.get("dispatcher", subscription_id)["items"][0]["outcome"]
                self.assertEqual(outcome["state"], "finished")

    def test_quiet_creation_marks_thread_quiet_before_initial_request_exists(self):
        for client in ("codex", "claude"):
            with self.subTest(client=client):
                insert = self.store._insert_message
                observed = []

                def observe_quiet(db, **values):
                    if values.get("thread_id", "").startswith("app-agent-request:"):
                        row = db.execute("SELECT quiet FROM work_threads WHERE thread_id = ?",
                                         (values["recipient_session_id"],)).fetchone()
                        observed.append(bool(row["quiet"]))
                    return insert(db, **values)

                queued = self.cli("create", "--client", client, "--name", "Quiet worker", "--quiet",
                                  "--wait", "0", "Do the work.")
                with patch.object(self.store, "_insert_message", observe_quiet):
                    self.worker.process_once()
                child = self.control.status(queued["request_id"])["thread_id"]
                self.assertEqual(observed, [True])
                self.assertTrue(self.store.threads.get(child)["quiet"])
        loud = self.create(name="Ordinary worker")
        self.assertFalse(self.store.threads.get(loud)["quiet"])

    def test_quiet_choice_is_validated_and_stable_across_retries(self):
        for value in (None, 0, 1, "true", [], {}):
            with self.subTest(value=value), self.assertRaisesRegex(CoordinationError, "quiet must be a boolean"):
                self.request(quiet=value)
        args = ("create", "--name", "Worker", "--request-id", "quiet-retry", "--wait", "0")
        self.cli(*args, "--quiet", "Work")
        self.cli(*args, "Work", expected=2)
        self.cli(*args, "--quiet", "Work")
        # An explicit false matches the legacy payload without a quiet field.
        legacy = dict(cwd=str(self.root), client="codex", name="Deployment specialist",
                      prompt="Explain the release process.", yolo=True)
        self.control.request("create", "dispatcher", legacy, request_id="legacy-retry")
        self.control.request("create", "dispatcher", {**legacy, "quiet": False}, request_id="legacy-retry")
        self.worker.process_once()
        self.worker.process_once()
        self.assertTrue(self.store.threads.get(self.control.status("quiet-retry")["thread_id"])["quiet"])
        self.assertFalse(self.store.threads.get(self.control.status("legacy-retry")["thread_id"])["quiet"])

    def test_initial_message_and_subscription_roll_back_together(self):
        request = self.request()
        register = self.worker.subscriptions.create_for_message
        def fail_after_registration(db, message):
            register(db, message)
            raise RuntimeError("Subscription storage failed")
        with patch.object(self.worker.subscriptions, "create_for_message", side_effect=fail_after_registration):
            self.worker.process_once()
        receipt = self.control.status(request["request_id"])
        self.assertEqual(receipt["status"], "uncertain")
        self.assertEqual(self.store.inbox(receipt["thread_id"], mark_delivered=False), [])
        self.assertEqual(self.sessions.event_subscriptions.list("dispatcher"), [])
        self.assertIn("Subscription storage failed", self.store.inbox("dispatcher", mark_delivered=False)[0]["body"])

    def test_subscription_registered_before_a_fast_worker_can_finish(self):
        request = self.request()
        complete = self.control.complete
        def finish_before_receipt(request_id, **kwargs):
            child = kwargs["result"]["session_id"]
            self.sessions.inbox_wake._dispatch(child)
            self.deliver(child)
            self.finish(child)
            self.sessions.event_subscriptions.process_once()
            complete(request_id, **kwargs)
        with patch.object(self.control, "complete", side_effect=finish_before_receipt):
            self.worker.process_once()
        receipt = self.control.status(request["request_id"])
        restarted = EventSubscriptions(CoordinationStore(self.store.database_path))
        restarted.process_once()
        result = restarted.get("dispatcher", receipt["result"]["subscription_id"])
        self.assertEqual(result["state"], "fired")
        self.assertEqual(len(self.store.inbox("dispatcher", mark_delivered=False)), 1)
        outcome = result["items"][0]["outcome"]
        self.assertIsNone(outcome["checkpoint"])
        self.assertIsNone(outcome["context_lifecycle"])

    def test_interrupted_initial_turn_notifies_once_and_later_turns_do_not(self):
        child = self.create()
        self.sessions.inbox_wake._dispatch(child)
        # Wake evidence binds the turn even when prompt-hook delivery never ran.
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=child))
        turn = self.sessions.rpc.threads[child]["turns"][-1]
        self.store.threads.finish_turn(child, turn_id=turn["id"], status="interrupted")
        self.sessions.event_subscriptions.process_once()
        self.sessions.event_subscriptions.process_once()
        messages = self.store.inbox("dispatcher", mark_delivered=False)
        self.assertEqual(len(messages), 1)
        self.assertEqual(json.loads(messages[0]["body"])["outcomes"][0]["state"], "interrupted")

    def test_initial_reply_choice_is_validated_before_queueing(self):
        for value in (None, 0, 1, "false", "true", [], {}):
            with self.subTest(value=value), self.assertRaisesRegex(CoordinationError, "reply_required must be a boolean"):
                self.request(reply_required=value)
        self.assertEqual(self.control.pending(), [])
        self.assertFalse(self.sessions.rpc.calls)

    def test_reply_contract_survives_restart_and_cannot_change_under_same_key(self):
        payload = dict(cwd=str(self.root), name="Agent", prompt="Question", client="codex", reply_required=True)
        self.control.request("create", "dispatcher", payload, request_id="reply-contract")
        control = AppControl(CoordinationStore(self.store.database_path))
        control.request("create", "dispatcher", payload, request_id="reply-contract")
        self.worker.process_once()
        completed = control.request("create", "dispatcher", payload, request_id="reply-contract")
        self.assertTrue(completed["result"]["reply_required"])
        for changed in ({**payload, "reply_required": False}, {k: v for k, v in payload.items() if k != "reply_required"}):
            with self.assertRaisesRegex(CoordinationError, "different app request"):
                control.request("create", "dispatcher", changed, request_id="reply-contract")
        self.worker.process_once()
        messages = self.store.inbox(completed["thread_id"], mark_delivered=False)
        self.assertEqual(len(messages), 1)
        self.assertTrue(messages[0]["reply_required"])
        self.assertEqual(sum(m == "thread/start" for m, _ in self.sessions.rpc.calls), 1)

    def test_duplicate_request_survives_restart_without_duplicate_agent_or_message(self):
        payload = dict(cwd=str(self.root), name="Agent", prompt="Question", client="codex")
        first = self.control.request("create", "dispatcher", payload, request_id="stable")
        self.worker.process_once()
        control = AppControl(CoordinationStore(self.store.database_path))
        repeated = control.request("create", "dispatcher", payload, request_id="stable")
        self.assertEqual(control.request("create", "dispatcher", {**payload, "reply_required": False},
                                        request_id="stable"), repeated)
        self.worker.process_once()
        self.assertEqual(first["request_id"], repeated["request_id"])
        self.assertEqual(repeated["status"], "completed")
        self.assertEqual(sum(m == "thread/start" for m, _ in self.sessions.rpc.calls), 1)
        self.assertEqual(len(self.store.inbox(repeated["thread_id"], mark_delivered=False)), 1)
        with self.assertRaisesRegex(CoordinationError, "different app request"):
            control.request("create", "dispatcher", {**payload, "prompt": "Different"}, request_id="stable")

    def test_creation_card_uses_exact_confirmed_message_and_survives_retry(self):
        for client in ("codex", "claude"):
            with self.subTest(client=client):
                payload = dict(cwd=str(self.root), client=client, name="Specialist", prompt="Do the task.")
                request = self.control.request("create", "dispatcher", payload)
                self.worker.process_once()
                receipt = self.control.status(request["request_id"])
                thread = receipt["thread_id"]
                message_id = receipt["result"]["message_id"]
                initial = next(m for m in message_timeline(self.store, "dispatcher") if m["id"] == message_id)
                self.assertEqual(initial["creation_request_id"], request["request_id"])
                self.assertIsNone(message_timeline(self.store, thread)[0]["creation_request_id"])
                later = self.store.send_message(sender_session_id="dispatcher", recipient_session_id=thread,
                                                body="A later request", reply_required=False)
                cursor = message_cursor(self.store)
                self.control.request("create", "dispatcher", payload, request_id=request["request_id"])
                self.worker.process_once()
                self.control.complete(request["request_id"], result=receipt["result"])
                reopened = CoordinationStore(self.store.database_path)
                timeline = message_timeline(reopened, "dispatcher")
                self.assertEqual(sum(m["id"] == message_id for m in timeline), 1)
                self.assertIsNone(next(m for m in timeline if m["id"] == later["id"])["creation_request_id"])
                self.assertEqual(message_cursor(self.store), cursor)

    def test_creation_confirmation_refreshes_existing_card_once(self):
        request = self.request()
        self.control.claim(request["request_id"], self.worker.owner)
        self.store.register(session_id="created", client="codex", cwd=str(self.root))
        self.control.identified(request["request_id"], "created")
        message = self.store.send_message(sender_session_id="dispatcher", recipient_session_id="created",
                                          body="Initial request", reply_required=False)
        cursor = message_cursor(self.store)
        self.assertIsNone(message_timeline(self.store, "dispatcher")[0]["creation_request_id"])
        self.control.complete(request["request_id"], result={"message_id": message["id"]})
        latest, changes = message_changes(self.store, cursor)
        self.assertGreater(latest, cursor)
        self.assertEqual({e["params"]["threadId"] for e in changes}, {"dispatcher", "created"})
        self.assertEqual(message_timeline(self.store, "dispatcher")[0]["creation_request_id"], request["request_id"])
        self.control.complete(request["request_id"], result={"message_id": message["id"]})
        self.assertEqual(message_cursor(self.store), latest)

    def test_model_discovery_uses_requested_provider_without_starting_a_conversation(self):
        for client in ("codex", "claude"):
            receipt = self.cli("models", "--client", client, "--wait", "0")
            self.worker.process_once()
            result = self.control.status(receipt["request_id"])
            self.assertEqual(result["status"], "completed")
            self.assertTrue(result["result"]["models"][0]["supportedReasoningEfforts"])
        self.assertEqual(self.sessions.list_sessions(), [])

    def test_provider_limits_refresh_uses_runtime_cache_and_excludes_account_identity(self):
        from agent_coord.provider_limits import ProviderLimits
        from unittest.mock import Mock
        collector = Mock(return_value={"windows": [{"id": "weekly", "label": "Weekly", "used_percent": 100,
                                                    "resets_at": 2000}], "account": "private@example.com"})
        self.worker.provider_limits = ProviderLimits(self.sessions, clock=lambda: 1000, collectors={"claude": collector})
        receipt = self.cli("provider-limits", "--client", "claude", "--wait", "0")
        self.worker.process_once()
        result = self.control.status(receipt["request_id"])["result"]["provider"]
        self.assertEqual(result["state"], "ready")
        self.assertEqual(result["windows"][0]["used_percent"], 100)
        self.assertEqual(result["windows"][0]["resets_at"], 2000)
        self.assertNotIn("account", result)
        self.assertFalse(result["stale"])
        receipt = self.cli("provider-limits", "--client", "claude", "--wait", "0")
        self.worker.process_once()
        self.assertEqual(self.control.status(receipt["request_id"])["status"], "completed")
        collector.assert_called_once()
        receipt = self.cli("provider-limits", "--client", "kimi", "--wait", "0")
        self.worker.process_once()
        self.assertEqual(self.control.status(receipt["request_id"])["result"]["provider"]["state"], "unsupported")
        self.assertEqual(self.sessions.list_sessions(), [])

    def test_managed_job_reads_provider_limits_without_a_caller(self):
        from agent_coord.jobs import ManagedJobs
        from agent_coord.provider_limits import ProviderLimits

        self.worker.provider_limits = ProviderLimits(self.sessions, clock=lambda: 1000, collectors={
            "claude": lambda: {"windows": [{"id": "weekly", "label": "Weekly", "used_percent": 25,
                                            "resets_at": 2000}]},
        })

        jobs = ManagedJobs(self.store)
        job_id = self.coord_cli("job", "start", "--timeout", "10", "--",
                                str(PLUGIN_SCRIPTS / "agent-coord"), "--db", str(self.store.database_path),
                                "thread", "provider-limits", "--client", "claude")["job_id"]
        self.addCleanup(jobs.cancel, "dispatcher", job_id)
        deadline = time.monotonic() + 10
        while not (job := jobs.get("dispatcher", job_id))["terminal"] and time.monotonic() < deadline:
            self.worker.process_once()
            time.sleep(.02)
        output = jobs.logs("dispatcher", job_id)["text"]
        self.assertEqual(job["exit_code"], 0, output)
        receipt = json.loads(output)
        self.assertEqual(receipt["status"], "completed")
        provider = receipt["result"]["provider"]
        self.assertEqual(provider["state"], "ready")
        self.assertEqual(provider["windows"][0]["used_percent"], 25)

    def test_provider_limits_reports_stale_previous_reading_after_refresh_failure(self):
        from agent_coord.provider_limits import ProviderLimits, QuotaError
        from unittest.mock import Mock
        now = [1000]
        collector = Mock(side_effect=[{"windows": [{"id": "weekly", "label": "Weekly", "used_percent": 30,
                                                    "resets_at": 1100}]}, QuotaError("Try again shortly.")])
        self.worker.provider_limits = ProviderLimits(self.sessions, clock=lambda: now[0], collectors={"claude": collector})
        first = self.cli("provider-limits", "--client", "claude", "--wait", "0")
        self.worker.process_once()
        self.assertEqual(self.control.status(first["request_id"])["result"]["provider"]["state"], "ready")
        now[0] = 1120
        second = self.cli("provider-limits", "--client", "claude", "--wait", "0")
        self.worker.process_once()
        row = self.control.status(second["request_id"])["result"]["provider"]
        self.assertEqual(row["state"], "error")
        self.assertTrue(row["stale"])
        self.assertEqual(row["observed_at"], 1000)
        self.assertEqual(row["windows"][0]["resets_at"], 1100)

    def test_settings_wait_for_idle_and_user_queue_then_apply_together(self):
        thread = self.create()
        self.sessions.inbox_wake.process_once()
        self.deliver(thread)
        request = self.cli("settings", "--session-id", thread, "--model", "other-model", "--effort", "low", "--default-permissions", "--wait", "0")
        self.worker.process_once()
        self.assertEqual(self.control.status(request["request_id"])["status"], "queued")
        self.sessions.queue.enqueue(thread, {"message": "User revision first"})
        self.sessions.queue.pause(thread, "Review")
        self.finish(thread)
        self.worker.process_once()
        self.assertEqual(self.control.status(request["request_id"])["status"], "queued")
        queued = self.sessions.queue.list(thread)[0]
        self.sessions.queue.change(thread, {"action": "cancel", "id": queued["id"]})
        self.worker.process_once()
        result = self.control.status(request["request_id"])
        self.assertEqual(result["status"], "completed")
        self.assertEqual((result["result"]["model"], result["result"]["effort"], result["result"]["yolo"]), ("other-model", "low", False))

    def test_invalid_settings_do_not_partially_change_permissions(self):
        thread = self.create()
        request = self.control.request("settings", "dispatcher", {"model": "missing", "yolo": False}, thread_id=thread)
        self.worker.process_once()
        self.assertEqual(self.control.status(request["request_id"])["status"], "failed")
        self.assertTrue(self.control.settings(thread)["yolo"])

    def test_user_settings_change_supersedes_pending_agent_settings(self):
        thread = self.create()
        request = self.control.request("settings", "dispatcher", {"effort": "high"}, thread_id=thread)
        self.sessions.update(thread, {"model": "other-model"})
        self.worker.process_once()
        status = self.control.status(request["request_id"])
        self.assertEqual(status["status"], "failed")
        self.assertIn("settings changed", status["error"])
        self.assertEqual(self.control.settings(thread)["model"], "other-model")

    def test_closed_and_pending_close_threads_reject_settings(self):
        for closed in (False, True):
            thread = self.create()
            request = self.control.request("settings", "dispatcher", {"yolo": False}, thread_id=thread)
            if closed:
                self.sessions.close_work_thread(thread)
            else:
                ThreadControl(self.store).request_close(thread)
            self.worker.process_once()
            self.assertEqual(self.control.status(request["request_id"])["status"], "failed")
            self.assertTrue(self.control.settings(thread)["yolo"])

    def test_restart_preserves_context_settings_and_routes_to_same_agent(self):
        for client in ("codex", "claude"):
            thread = self.create(client)
            self.sessions.inbox_wake.process_once()
            self.deliver(thread)
            self.finish(thread, "Remember this release context")
            old = self.sessions
            native = copy.deepcopy(old.rpc.threads)
            native_settings = copy.deepcopy(old.rpc.settings)
            old.close()
            self.sessions, self.worker = self.runtime()
            self.control = self.worker.control
            self.sessions.rpc.threads, self.sessions.rpc.settings = native, native_settings
            self.store.send_message(sender_session_id="dispatcher", recipient_session_id=thread,
                                    body="Use the earlier release context", reply_required=False)
            self.sessions.inbox_wake.process_once()
            self.assertIn("earlier release", str(self.deliver(thread)))
            detail = self.sessions.read(thread)
            self.assertTrue(detail["session"]["yolo"])
            self.assertEqual(len(detail["thread"]["turns"]), 2)
            self.assertTrue(any(i.get("text") == "Remember this release context" for t in detail["thread"]["turns"] for i in t["items"]))
            if client == "claude":
                self.assertTrue(self.sessions.claude.connections[thread].options["resume"])
            self.finish(thread)

    def test_invalid_creation_fails_before_provider_and_no_permissions_are_inherited(self):
        request = self.request(model="missing")
        self.worker.process_once()
        self.assertEqual(self.control.status(request["request_id"])["status"], "failed")
        self.assertFalse(any(m == "thread/start" for m, _ in self.sessions.rpc.calls))
        thread = self.create(yolo=False)
        self.assertFalse(self.control.settings(thread)["yolo"])

    def test_provider_creation_timeout_is_uncertain_and_never_replayed(self):
        request = self.request()
        original = self.sessions.rpc.request
        def lost_response(method, params=None):
            result = original(method, params)
            if method == "thread/start":
                raise CoordinationError("Response lost")
            return result
        with patch.object(self.sessions.rpc, "request", side_effect=lost_response):
            self.worker.process_once()
        status = self.control.status(request["request_id"])
        self.assertEqual(status["status"], "uncertain")
        self.worker.process_once()
        self.assertEqual(sum(m == "thread/start" for m, _ in self.sessions.rpc.calls), 1)

    def test_identity_is_saved_before_local_creation_failure(self):
        request = self.request()
        with patch.object(self.sessions, "_capture_settings", side_effect=CoordinationError("Local write failed")):
            self.worker.process_once()
        status = self.control.status(request["request_id"])
        self.assertEqual(status["status"], "uncertain")
        self.assertEqual(status["thread_id"], "thread-1")
        self.worker.process_once()
        self.assertEqual(sum(m == "thread/start" for m, _ in self.sessions.rpc.calls), 1)

    def test_abandoned_claim_is_uncertain_and_live_heartbeat_prevents_false_failure(self):
        request = self.request()
        self.control.claim(request["request_id"], self.worker.owner)
        with self.store._connection() as db:
            db.execute("UPDATE app_control_requests SET updated_at = 0")
        self.worker._heartbeat()
        self.assertEqual(self.control.status(request["request_id"])["status"], "running")
        self.worker.close()
        self.assertEqual(self.control.status(request["request_id"])["status"], "uncertain")
        self.worker.process_once()
        self.assertFalse(self.sessions.rpc.calls)

    def test_request_polls_share_the_running_heartbeat_worker(self):
        with patch.object(self.worker, "heartbeat", threading.current_thread()), patch.object(self.worker, "_heartbeat") as write:
            self.worker.process_once()
            write.assert_not_called()
        with patch.object(self.worker, "_heartbeat") as write:
            self.worker.process_once()
            write.assert_called_once()

    def test_atomic_claim_and_workspace_and_runtime_ownership(self):
        request = self.request()
        other, worker = self.runtime(self.root / "other")
        worker.process_once()
        self.assertFalse(other.rpc.calls)
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(lambda owner: self.control.claim(request["request_id"], owner), ("one", "two")))
        self.assertEqual(sorted(claims), [False, True])
        thread = self.create()
        request = self.control.request("settings", "dispatcher", {"yolo": False}, thread_id=thread)
        other, worker = self.runtime()
        worker.process_once()
        self.assertEqual(self.control.status(request["request_id"])["status"], "queued")
        self.assertFalse(other.rpc.calls)
        self.worker.process_once()
        self.assertEqual(self.control.status(request["request_id"])["status"], "completed")

    def test_cancel_only_before_execution_and_invalid_wait_does_not_queue(self):
        request = self.request()
        self.assertEqual(self.cli("cancel-request", "--request-id", request["request_id"])["status"], "cancelled")
        self.worker.process_once()
        self.assertFalse(self.sessions.rpc.calls)
        other = self.request()
        self.control.claim(other["request_id"], "owner")
        with self.assertRaisesRegex(CoordinationError, "already executing"):
            self.control.cancel(other["request_id"])
        before = len(self.control.pending())
        self.cli("create", "--name", "Invalid", "--wait", "nan", "question", expected=2)
        self.assertEqual(len(self.control.pending()), before)

    def failed_agent(self, client="codex"):
        thread = self.create(client)
        self.sessions.inbox_wake.process_once()
        self.deliver(thread)
        if client == "claude":
            self.sessions.claude.connections[thread].callback({"type": "result", "subtype": "error_during_execution",
                "is_error": True, "errors": ["Provider quota exhausted"]})
        else:
            turn = self.sessions.rpc.threads[thread]["turns"][-1]
            turn.update(status="failed", error={"message": "Provider quota exhausted"})
            self.sessions._event({"method": "turn/completed", "params": {"threadId": thread, "turn": copy.deepcopy(turn)}})
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=thread))
        detail = self.sessions.read(thread)
        self.assertFalse(detail["running"])
        self.assertEqual(detail["thread"]["turns"][-1]["status"], "failed")
        return thread, detail["thread"]["turns"][-1]["id"]

    def continuation(self, thread):
        return self.store.send_message(sender_session_id="dispatcher", recipient_session_id=thread,
            body="Inspect existing results and current state before continuing. Do not repeat completed side effects.",
            reply_required=False)

    def recover_request(self, thread, turn, **kwargs):
        return self.control.request("resume", "dispatcher", {"expected_turn_id": turn}, thread_id=thread, **kwargs)

    def test_turnless_claude_wake_can_be_seen_and_resumed_by_message_id(self):
        thread = self.create("claude")
        with self.store.reading(), self.store._connection() as db:
            message_id = db.execute("SELECT MIN(id) FROM messages WHERE recipient_session_id=?", (thread,)).fetchone()[0]
        self.sessions.inbox_wake.pause(thread, "The provider could not start.", kind="pre_submit", message_id=message_id)
        shown = self.cli("show", "--session-id", thread)
        self.assertEqual(shown["wake_message_id"], message_id)
        self.assertTrue(shown["wake_paused"])
        self.assertEqual(shown["wake_pause_reason"], "The provider could not start.")
        self.assertEqual(self.sessions.work_thread(thread)["wake_message_id"], message_id)
        self.store.register(session_id="other", client="codex", cwd=str(self.root))
        with self.assertRaisesRegex(CoordinationError, "current supervisor"):
            self.control.request("resume", "other", {"expected_message_id": message_id}, thread_id=thread)
        request = self.cli("resume", "--session-id", thread, "--expected-message-id", str(message_id), "--wait", "0")
        with self.store.reading(), self.store._connection() as db:
            self.assertEqual(db.execute("SELECT status FROM app_control_requests WHERE request_id=?",
                                        (request["request_id"],)).fetchone()[0], "queued_wake_resume")
        self.worker.process_once()
        receipt = self.control.status(request["request_id"])
        self.assertEqual(receipt["status"], "completed", receipt)
        self.assertEqual(receipt["result"]["state"], "ready")
        self.assertFalse(self.cli("show", "--session-id", thread)["wake_paused"])

    def test_creator_can_explicitly_recover_fresh_inbox_work_once_without_replaying_failure(self):
        for client in ("codex", "claude"):
            with self.subTest(client=client):
                thread, turn = self.failed_agent(client)
                continuation = self.continuation(thread)
                self.sessions.inbox_wake.process_once()
                self.assertFalse(self.sessions.read(thread)["running"])
                request = self.cli("resume", "--session-id", thread, "--expected-turn-id", turn,
                                   "--request-id", "recover-" + client, "--wait", "0")
                self.worker.process_once()
                receipt = self.control.status(request["request_id"])
                self.assertEqual(receipt["status"], "completed", receipt)
                self.assertEqual(receipt["result"]["resumed_after_turn_id"], turn)
                self.assertEqual(receipt["result"]["state"], "ready")
                self.sessions.inbox_wake.process_once()
                detail = self.sessions.read(thread)
                self.assertTrue(detail["running"])
                self.assertEqual(len(detail["thread"]["turns"]), 2)
                self.assertEqual(detail["thread"]["turns"][0]["status"], "failed")
                self.assertNotEqual(detail["thread"]["turns"][-1]["id"], turn)
                self.assertEqual(detail["work_thread"]["original_request"], "Explain the release process.")
                self.assertIn("Inspect existing results", str(self.deliver(thread)))
                with self.store._connection() as db:
                    self.assertEqual(db.execute("SELECT outcome FROM message_wake_attempts WHERE message_id = ?",
                                               (continuation["id"],)).fetchone()[0], "sent")
                self.assertEqual(self.recover_request(thread, turn, request_id="recover-" + client)["status"], "completed")
                self.worker.process_once()
                self.assertEqual(len(self.sessions.read(thread)["thread"]["turns"]), 2)

    def test_recovery_rejects_other_senders_and_stale_failed_turn(self):
        thread, turn = self.failed_agent()
        self.continuation(thread)
        self.store.register(session_id="other", client="codex", cwd=str(self.root))
        with self.assertRaisesRegex(CoordinationError, "current supervisor"):
            self.control.request("resume", "other", {"expected_turn_id": turn}, thread_id=thread)
        request = self.recover_request(thread, "old-failed-turn")
        self.worker.process_once()
        receipt = self.control.status(request["request_id"])
        self.assertEqual(receipt["status"], "failed", receipt)
        self.assertIn("expected turn 'old-failed-turn'", receipt["error"])
        self.assertFalse(self.sessions.read(thread)["running"])

    def test_adopting_supervisor_recovers_and_retired_creator_cannot(self):
        thread, turn = self.failed_agent()
        self.store.register(session_id="successor", client="codex", cwd=str(self.root))
        from agent_coord import supervision
        supervision.transfer(self.store, requester="dispatcher", from_session="dispatcher", to_session="successor",
                             thread_ids=[thread], request_id="adopt", reason="Replace the lead",
                             workspace=str(self.root))
        self.store.send_message(sender_session_id="successor", recipient_session_id=thread,
            body="Inspect existing results and current state before continuing. Do not repeat completed side effects.",
            reply_required=False)
        with self.assertRaisesRegex(CoordinationError, "current supervisor"):
            self.recover_request(thread, turn)
        self.sessions.inbox_wake.process_once()
        self.assertFalse(self.sessions.read(thread)["running"])
        request = self.control.request("resume", "successor", {"expected_turn_id": turn}, thread_id=thread)
        self.worker.process_once()
        receipt = self.control.status(request["request_id"])
        self.assertEqual(receipt["status"], "completed", receipt)
        self.assertEqual(receipt["result"]["resumed_by"], "successor")
        self.sessions.inbox_wake.process_once()
        detail = self.sessions.read(thread)
        self.assertTrue(detail["running"])
        self.assertEqual(len(detail["thread"]["turns"]), 2)
        self.assertIn("Inspect existing results", str(self.deliver(thread)))

    def test_recovery_waits_safely_for_updated_runtime_and_can_be_cancelled(self):
        thread, turn = self.failed_agent()
        self.continuation(thread)
        request = self.recover_request(thread, turn, request_id="upgrade-safe-recovery")
        self.assertEqual(request["status"], "queued")
        with self.store._connection() as db:
            # This is the exact scan used by a pre-recovery app worker. It must
            # never see resume as a creation request during a plugin-only upgrade.
            self.assertFalse(db.execute("SELECT 1 FROM app_control_requests WHERE status = 'queued'").fetchone())
        self.assertEqual(self.control.pending()[0]["operation"], "resume")
        self.assertEqual(self.control.cancel(request["request_id"])["status"], "cancelled")
        self.worker.process_once()
        self.assertFalse(self.sessions.read(thread)["running"])

    def test_provider_interruption_requires_native_confirmation_and_audits_recovery(self):
        thread = self.create()
        self.sessions.inbox_wake.process_once()
        self.deliver(thread)
        turn = self.sessions.rpc.threads[thread]["turns"][-1]
        turn.update(status="interrupted", termination={"origin": "provider", "reason": "cancelled", "execution": "unknown"})
        self.sessions._event({"method": "turn/completed", "params": {"threadId": thread, "turn": copy.deepcopy(turn)}})
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=thread))
        self.continuation(thread)
        request = self.recover_request(thread, turn["id"])
        self.worker.process_once()
        self.assertIn("--confirm-stopped", self.control.status(request["request_id"])["error"])
        reason = "Native cancellation confirmed; checked job receipts and retained completed outputs."
        request = self.cli("resume", "--session-id", thread, "--expected-turn-id", turn["id"],
                           "--confirm-stopped", "--reason", reason, "--wait", "0")
        self.worker.process_once()
        self.assertEqual(self.control.status(request["request_id"])["status"], "completed")
        with self.store._connection() as db:
            audit = db.execute("SELECT requester, reason, pause_kind FROM browser_wake_recoveries WHERE thread_id=?", (thread,)).fetchone()
            self.assertEqual(tuple(audit), ("dispatcher", reason, "failure"))
        self.sessions.inbox_wake.process_once()
        self.assertEqual(len(self.sessions.read(thread)["thread"]["turns"]), 2)
        self.assertIn("Inspect existing results", str(self.deliver(thread)))

    def test_creator_confirmation_cannot_override_actual_user_stop(self):
        thread = self.create()
        self.sessions.inbox_wake.process_once()
        self.deliver(thread)
        self.sessions.interrupt(thread)
        self.assertTrue(self.sessions.persistence.flush(timeout=3, key=thread))
        turn = self.sessions.read(thread)["thread"]["turns"][-1]
        self.continuation(thread)
        request = self.control.request("resume", "dispatcher", {"expected_turn_id": turn["id"],
            "execution_confirmed": True, "reason": "Provider stopped"}, thread_id=thread)
        self.worker.process_once()
        self.assertIn("direct user input", self.control.status(request["request_id"])["error"])
        self.assertFalse(self.sessions.read(thread)["running"])

    def test_recovery_audit_failure_rolls_back_unpause(self):
        thread, turn = self.failed_agent()
        self.continuation(thread)
        with self.store._connection() as db:
            db.execute("""CREATE TRIGGER reject_audit BEFORE INSERT ON browser_wake_recoveries
                BEGIN SELECT RAISE(ABORT, 'Audit unavailable'); END""")
        request = self.recover_request(thread, turn)
        self.worker.process_once()
        self.assertIn("Audit unavailable", self.control.status(request["request_id"])["error"])
        with self.store._connection() as db:
            wake = db.execute("SELECT paused, recovery_turn_id FROM browser_inbox_wake WHERE thread_id=?", (thread,)).fetchone()
            self.assertEqual(tuple(wake), (1, None))

    def test_recovery_native_evidence_validation(self):
        thread, turn = self.failed_agent()
        for extra in ({"reason": ""}, {"reason": "x" * 1001}, {"execution_confirmed": "yes"}, {"execution_confirmed": True}):
            with self.subTest(extra=extra), self.assertRaises(CoordinationError):
                self.control.request("resume", "dispatcher", {"expected_turn_id": turn, **extra}, thread_id=thread)

    def test_recovery_cannot_override_stop_or_uncertain_pause_even_with_latest_failure(self):
        for kind in ("stop", "unknown"):
            with self.subTest(kind=kind):
                thread, turn = self.failed_agent()
                self.continuation(thread)
                self.sessions.inbox_wake.pause(thread, "Stopped or uncertain submission", kind=kind)
                if kind == "stop":
                    # A delayed failure callback must not overwrite user intent.
                    self.sessions.inbox_wake.pause(thread, "Later failure", kind="failure")
                request = self.recover_request(thread, turn)
                self.worker.process_once()
                receipt = self.control.status(request["request_id"])
                self.assertEqual(receipt["status"], "failed", receipt)
                self.assertIn("direct user input", receipt["error"])
                self.sessions.inbox_wake.process_once()
                self.assertFalse(self.sessions.read(thread)["running"])

    def test_recovery_preserves_user_queue_and_close_guards(self):
        for guard in ("queue", "close", "archived"):
            with self.subTest(guard=guard):
                thread, turn = self.failed_agent()
                self.continuation(thread)
                if guard == "queue":
                    with patch.object(self.sessions.queue, "wake"):
                        self.sessions.queue.enqueue(thread, {"message": "User revision first"})
                        self.sessions.queue.pause(thread, "User review pending")
                elif guard == "close":
                    ThreadControl(self.store).request_close(thread)
                else:
                    self.sessions.close_work_thread(thread)
                request = self.recover_request(thread, turn)
                self.worker.process_once()
                receipt = self.control.status(request["request_id"])
                self.assertEqual(receipt["status"], "failed", receipt)
                self.sessions.inbox_wake.process_once()
                self.assertFalse(self.sessions.read(thread)["running"])

    def test_recovery_requires_fresh_actionable_work_and_does_not_reset_uncertain_attempt(self):
        thread, turn = self.failed_agent()
        request = self.recover_request(thread, turn)
        self.worker.process_once()
        self.assertEqual(self.control.status(request["request_id"])["status"], "failed")
        message = self.continuation(thread)
        with self.store._connection() as db:
            db.execute("""INSERT INTO message_wake_attempts (message_id, session_id, attempted_at, outcome, detail)
                VALUES (?, ?, ?, 'failed', 'Acceptance uncertain')""", (message["id"], thread, self.store.clock()))
        request = self.recover_request(thread, turn)
        self.worker.process_once()
        receipt = self.control.status(request["request_id"])
        self.assertEqual(receipt["status"], "failed", receipt)
        self.assertIn("uncertain submissions are never replayed", receipt["error"])
        with self.store._connection() as db:
            self.assertEqual(db.execute("SELECT outcome FROM message_wake_attempts WHERE message_id = ?",
                                       (message["id"],)).fetchone()[0], "failed")

    def test_stop_after_recovery_before_dispatch_still_wins(self):
        thread, turn = self.failed_agent()
        self.continuation(thread)
        request = self.recover_request(thread, turn)
        self.worker.process_once()
        self.assertEqual(self.control.status(request["request_id"])["status"], "completed")
        self.sessions.inbox_wake.pause(thread, "User stopped before dispatch", kind="stop")
        self.sessions.inbox_wake.process_once()
        self.assertFalse(self.sessions.read(thread)["running"])

    def test_server_services_cli_without_browser_navigation(self):
        server = make_ui_server(self.store, port=0, cwd=str(self.root), browser_sessions=self.sessions)
        self.addCleanup(server.server_close)
        result = self.cli("create", "--name", "App agent", "--client", "claude", "--wait", "5", "Explain this project.")
        self.assertEqual(result["status"], "completed", result)
        self.assertTrue(self.sessions.work_thread(result["thread_id"])["browser_session"])


if __name__ == "__main__":
    unittest.main()
