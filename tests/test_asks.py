"""Asks: kinds, resolution delivery, CLI/MCP surfaces, attention, measurement, and the UI endpoint."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_SCRIPTS = ROOT / "plugins/agent-coord/scripts"
sys.path.insert(0, str(PLUGIN_SCRIPTS))

from agent_coord.checkpoint_mcp import ask_human, dispatch
from agent_coord.cli import _parser
from agent_coord.cli import run as cli_run
from agent_coord.store import CoordinationError, CoordinationStore


class AskStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.now = 1700000000.0
        self.store = CoordinationStore(self.root / "state.sqlite3", clock=lambda: self.now)
        for name in ("asker", "peer"):
            self.store.register(session_id=name, client="claude", cwd=str(self.root), name=name.title())

    def test_create_validates_mode_context_and_options(self):
        with self.assertRaisesRegex(CoordinationError, "blocking"):
            self.store.asks.create("asker", "Which?", blocking=None)
        with self.assertRaisesRegex(CoordinationError, "default"):
            self.store.asks.create("asker", "Which?", blocking=False)
        with self.assertRaisesRegex(CoordinationError, "at least two"):
            self.store.asks.create("asker", "Which?", blocking=True, options=["Only"])
        with self.assertRaisesRegex(CoordinationError, "Duplicate"):
            self.store.asks.create("asker", "Which?", blocking=True, options=["A", "A"])
        with self.assertRaisesRegex(CoordinationError, "empty"):
            self.store.asks.create("asker", "   ", blocking=True)
        with self.assertRaises(CoordinationError):
            self.store.asks.create("unknown", "Which?", blocking=True)
        ask = self.store.asks.create("asker", " Which format? ", blocking=False, options=["CSV", "JSON"],
                                     context="Default: CSV.")
        self.assertEqual(ask["question"], "Which format?")
        self.assertEqual(ask["status"], "open")
        self.assertFalse(ask["blocking"])
        self.assertEqual(ask["options"], ["CSV", "JSON"])
        self.assertEqual(self.store.inbox("asker", mark_delivered=False), [])

    def test_answer_delivers_self_addressed_message_and_closes_the_ask(self):
        ask = self.store.asks.create("asker", "Which format?", blocking=True, options=["CSV", "JSON"])
        with self.assertRaisesRegex(CoordinationError, "not one of"):
            self.store.asks.answer(ask["id"], option="XML")
        with self.assertRaisesRegex(CoordinationError, "exactly one"):
            self.store.asks.answer(ask["id"], option="CSV", answer="CSV")
        answered = self.store.asks.answer(ask["id"], option="JSON")
        self.assertEqual((answered["status"], answered["resolution"], answered["kind"]), ("resolved", "answered", "decision"))
        self.assertEqual(answered["answer"], "JSON")
        self.assertEqual(answered["answered_at"], answered["resolved_at"])
        messages = self.store.inbox("asker", mark_delivered=False)
        self.assertEqual(len(messages), 1)
        message = messages[0]
        self.assertEqual(message["id"], answered["answer_message_id"])
        self.assertEqual(message["thread_id"], f"ask:{ask['id']}")
        self.assertEqual(message["classification"], "action_required")
        self.assertFalse(message["reply_required"])
        self.assertIn("Answer: JSON", message["body"])
        self.assertIn("Which format?", message["body"])
        with self.assertRaisesRegex(CoordinationError, "already resolved"):
            self.store.asks.answer(ask["id"], answer="again")
        free = self.store.asks.create("asker", "Name?", blocking=False, context="Default: untitled.")
        self.assertEqual(self.store.asks.answer(free["id"], answer="  Ribbon  ")["answer"], "Ribbon")
        self.assertEqual(self.store.asks.list(status="open"), [])
        for status in ("resolved", "answered"):
            self.assertEqual([a["id"] for a in self.store.asks.list(status=status, session_id="asker")], [ask["id"], free["id"]])

    def test_reopen_dismissed_decision_preserves_ask_and_message_history(self):
        asks = self.store.asks
        ask = asks.create("asker", "Which format?", blocking=True, options=["CSV", "JSON"])
        ask_id = ask["id"]
        asks.reply(ask_id, "I am checking.")
        asks.snooze(ask_id, self.now + 3600)
        dismissed = asks.resolve(ask_id, "dismissed", note="Use the default for now.")
        self.now += 1
        reopened = asks.reopen(ask_id)
        self.assertEqual(reopened, asks.get(ask_id))
        self.assertEqual(reopened["status"], "open")
        self.assertEqual(reopened["options"], ask["options"])
        self.assertEqual(reopened["created_at"], ask["created_at"])
        self.assertNotEqual(reopened["updated_at"], dismissed["updated_at"])
        self.assertEqual(reopened["reply_text"], "I am checking.")
        for field in ("resolution", "answer", "note", "values", "answer_message_id",
                      "resolved_at", "answered_at", "snoozed_until"):
            self.assertIsNone(reopened[field], field)
        messages = self.store.inbox("asker", mark_delivered=False)
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0]["id"], dismissed["answer_message_id"])
        self.assertIn("Use the default for now.", messages[0]["body"])
        self.assertEqual(messages[1]["thread_id"], f"ask:{ask_id}")
        self.assertEqual(messages[1]["classification"], "informational")
        self.assertFalse(messages[1]["reply_required"])
        self.assertIn("reopened your decision ask", messages[1]["body"])
        self.assertEqual(asks.answer(ask_id, option="CSV")["answer"], "CSV")

    def test_reopen_rejects_other_outcomes_without_changing_them(self):
        asks = self.store.asks
        for outcome in ("open", "answered", "granted", "declined", "withdrawn"):
            with self.subTest(outcome=outcome):
                fields = dict(kind="request", unblocks="Public data access.") if outcome in {"granted", "declined"} else {}
                ask = asks.create("asker", f"Test {outcome}?", blocking=True, **fields)
                ask_id = ask["id"]
                if outcome == "answered":
                    ask = asks.answer(ask_id, answer="Yes")
                elif outcome == "withdrawn":
                    ask = asks.withdraw(ask_id, "asker")
                elif outcome != "open":
                    ask = asks.resolve(ask_id, outcome)
                with self.assertRaisesRegex(CoordinationError, f"Only dismissed.*is {outcome}"):
                    asks.reopen(ask_id)
                self.assertEqual(asks.get(ask_id), ask)

    def test_concurrent_reopen_commits_one_notice(self):
        asks = self.store.asks
        ask = asks.create("asker", "Which format?", blocking=True)
        ask_id = ask["id"]
        asks.resolve(ask_id, "dismissed")
        from concurrent.futures import ThreadPoolExecutor
        barrier = threading.Barrier(2)

        def reopen():
            barrier.wait(timeout=5)
            try:
                return asks.reopen(ask_id)["status"]
            except CoordinationError as error:
                return str(error)

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: reopen(), range(2)))
        self.assertCountEqual(results, ["open", f"Only dismissed asks can be reopened. Ask {ask_id} is open."])
        self.assertEqual(len(self.store.inbox("asker", mark_delivered=False)), 2)

    def test_cli_reopens_a_dismissed_ask_without_a_caller(self):
        ask_id = self.store.asks.create("asker", "Which format?", blocking=True)["id"]
        self.store.asks.resolve(ask_id, "dismissed")
        with patch.dict(os.environ, {}, clear=True):
            result = cli_run(_parser().parse_args(["--db", str(self.store.database_path), "ask", "--reopen", str(ask_id)]))
        self.assertEqual(result["status"], "open")

    def test_withdraw_and_supersede_are_owner_only(self):
        ask = self.store.asks.create("asker", "Which?", blocking=True)
        with self.assertRaisesRegex(CoordinationError, "not yours"):
            self.store.asks.withdraw(ask["id"], "peer")
        with self.assertRaisesRegex(CoordinationError, "not yours"):
            self.store.asks.create("peer", "Replacement?", blocking=True, supersedes=ask["id"])
        replacement = self.store.asks.create("asker", "Replacement?", blocking=True, supersedes=ask["id"])
        self.assertEqual(replacement["supersedes"], ask["id"])
        self.assertEqual(self.store.asks.get(ask["id"])["status"], "withdrawn")
        with self.assertRaisesRegex(CoordinationError, "already withdrawn"):
            self.store.asks.answer(ask["id"], answer="late")
        self.assertEqual(self.store.asks.withdraw(replacement["id"], "asker")["status"], "withdrawn")
        self.assertEqual(self.store.asks.withdraw(replacement["id"], "asker")["status"], "withdrawn")
        self.assertEqual(self.store.inbox("asker", mark_delivered=False), [])

    def test_wait_returns_the_answer_and_acknowledges_its_message(self):
        ask = self.store.asks.create("asker", "Which?", blocking=True)
        ticks = []
        def sleep(seconds):
            ticks.append(seconds)
            self.now += seconds
            if len(ticks) == 2:
                self.store.asks.answer(ask["id"], answer="Go")
        result = self.store.asks.wait(ask["id"], "asker", timeout_seconds=30, sleep=sleep)
        self.assertEqual((result["status"], result["answer"], result["timed_out"]), ("resolved", "Go", False))
        self.assertEqual(self.store.inbox("asker", unread_only=True, mark_delivered=False), [])
        slow = self.store.asks.create("asker", "Later?", blocking=True)
        def expire(seconds):
            self.now += seconds
        timed = self.store.asks.wait(slow["id"], "asker", timeout_seconds=5, sleep=expire)
        self.assertTrue(timed["timed_out"])
        self.assertEqual(timed["status"], "open")
        with self.assertRaisesRegex(CoordinationError, "not yours"):
            self.store.asks.wait(slow["id"], "peer", timeout_seconds=1, sleep=expire)

    def test_overview_orders_blocking_first_with_thread_fields(self):
        self.store.asks.create("peer", "Non-blocking first created?", blocking=False, context="Default: yes.")
        self.now += 60
        blocking = self.store.asks.create("asker", "Blocking later?", blocking=True)
        self.now += 90
        overview = self.store.asks.overview()
        self.assertEqual([item["id"] for item in overview], [blocking["id"], blocking["id"] - 1])
        self.assertEqual(overview[0]["thread_title"], "Asker")
        self.assertEqual(overview[0]["age_seconds"], 90)
        self.assertEqual(overview[1]["age_seconds"], 150)
        self.assertEqual(overview[0]["cwd"], str(self.root))

    def test_cli_creates_lists_withdraws_and_rejects_ambiguous_usage(self):
        db = str(self.store.database_path)
        def run(*argv):
            return cli_run(_parser().parse_args(["--db", db, *argv]))
        with patch.dict(os.environ, {"AGENT_COORD_SESSION_ID": "asker"}, clear=False):
            with self.assertRaisesRegex(CoordinationError, "--blocking or --non-blocking"):
                run("ask", "Which?")
            with self.assertRaisesRegex(CoordinationError, "--wait applies"):
                run("ask", "--non-blocking", "--context", "Default: A.", "--wait", "1", "Which?")
            with self.assertRaisesRegex(CoordinationError, "exactly one"):
                run("ask", "--list", "Which?")
            for timeout in ("-1", "nan", "inf"):
                with self.assertRaisesRegex(CoordinationError, "finite, non-negative"):
                    run("ask", "--blocking", "--wait", timeout, "Which?")
            self.assertEqual(run("ask", "--list"), [])
            created = run("ask", "--non-blocking", "--context", "Default: A.", "--option", "A", "--option", "B", "Which?")
            self.assertEqual((created["status"], created["options"], created["blocking"]), ("open", ["A", "B"], False))
            self.assertEqual([a["id"] for a in run("ask", "--list")], [created["id"]])
            self.assertEqual(run("ask", "--withdraw", str(created["id"]))["status"], "withdrawn")
            self.assertEqual(run("ask", "--list"), [])
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(CoordinationError, "No caller session"):
                run("ask", "--blocking", "Which?")

    def test_mcp_tool_creates_waits_and_is_discoverable(self):
        with patch.dict(os.environ, {"AGENT_COORD_SESSION_ID": "asker"}, clear=False):
            receipt = ask_human({"question": "Which?", "blocking": False, "context": "Default: A.", "options": ["A", "B"]},
                                store=self.store)
            self.assertEqual(receipt, {"status": "ok", "ask_id": receipt["ask_id"], "state": "open"})
            with self.assertRaisesRegex(CoordinationError, "default"):
                ask_human({"question": "Which?", "blocking": False}, store=self.store)
            with self.assertRaisesRegex(CoordinationError, "blocking asks only"):
                ask_human({"question": "Which?", "blocking": False, "context": "x", "wait_seconds": 5}, store=self.store)
            with self.assertRaisesRegex(CoordinationError, "input fields"):
                ask_human({"question": "Which?", "blocking": True, "extra": 1}, store=self.store)
            with self.assertRaisesRegex(CoordinationError, "unblocks"):
                ask_human({"question": "Provide a key", "blocking": True, "kind": "request"}, store=self.store)
            request = ask_human({"question": "Provide a SerpAPI key", "blocking": False, "kind": "request",
                                 "context": "Default: the public endpoint.", "unblocks": "Removes the rate limit.",
                                 "effort_minutes": 5, "link": "https://serpapi.com/manage-api-key",
                                 "due_at": "2023-12-01T09:00:00Z", "project": "Crawler", "request_id": "serpapi-key"},
                                store=self.store)
            saved = self.store.asks.get(request["ask_id"])
            self.assertEqual((saved["kind"], saved["unblocks"], saved["effort_minutes"], saved["link"], saved["project"],
                              saved["request_id"], saved["due_at"]),
                             ("request", "Removes the rate limit.", 5, "https://serpapi.com/manage-api-key", "Crawler",
                              "serpapi-key", "2023-12-01T09:00:00+00:00"))
            replayed = ask_human({"question": "Provide a SerpAPI key again", "blocking": False, "kind": "request",
                                  "context": "Default: the public endpoint.", "unblocks": "Removes the rate limit.",
                                  "request_id": "serpapi-key"}, store=self.store)
            self.assertEqual(replayed, {"status": "ok", "ask_id": request["ask_id"], "state": "open", "existing": True})
            blocking = ask_human({"question": "Go?", "blocking": True}, store=self.store)
            self.store.asks.answer(blocking["ask_id"], answer="Yes")
            approval = ask_human({"question": "May I email support?", "blocking": True, "kind": "approval",
                                  "request_id": "email-support"}, store=self.store)
            self.store.asks.resolve(approval["ask_id"], "approved", note="Keep it short.")
            self.assertEqual(ask_human({"question": "May I email support?", "blocking": True, "kind": "approval",
                                        "request_id": "email-support", "wait_seconds": 1}, store=self.store),
                             {"status": "ok", "ask_id": approval["ask_id"], "state": "resolved", "existing": True,
                              "resolution": "approved", "note": "Keep it short."})
            original_wait = self.store.asks.wait
            def expire(seconds):
                self.now += seconds
            def wait(*args, **kwargs):
                return original_wait(*args, **kwargs, sleep=expire)
            with patch.object(self.store.asks, "wait", side_effect=wait):
                waited = ask_human({"question": "Already?", "blocking": True, "wait_seconds": 1}, store=self.store)
            self.assertEqual(waited["state"], "open")
            self.assertIn("End your turn", waited["note"])
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(CoordinationError, "No caller session"):
                ask_human({"question": "Which?", "blocking": True}, store=self.store)
        catalog = dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        self.assertEqual([tool["name"] for tool in catalog], ["update_checkpoint", "move_thread", "ask_human", "schedule_prompt",
                                                             "query_activity", "read_activity_history",
                                                             "interrupt_thread", "resume_thread"])
        self.assertEqual(catalog[2]["inputSchema"]["required"], ["question", "blocking"])

    def test_mcp_stdio_call_uses_inherited_identity(self):
        config = json.loads((ROOT / "plugins/agent-coord/.mcp.json").read_text())["mcpServers"]["agent-coord"]
        command = [config["command"], *[arg.replace("${CLAUDE_PLUGIN_ROOT}", str(ROOT / "plugins/agent-coord")) for arg in config["args"]]]
        messages = [{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "ask_human", "arguments": {
            "question": "Ship it?", "blocking": False, "context": "Default: yes."}}}]
        environment = {**os.environ, "AGENT_COORD_DB": str(self.store.database_path), "AGENT_COORD_SESSION_ID": "asker"}
        result = subprocess.run(command, input="\n".join(map(json.dumps, messages)) + "\n", cwd=self.root,
                                env=environment, text=True, capture_output=True, timeout=20, check=True)
        receipt = json.loads(json.loads(result.stdout.splitlines()[0])["result"]["content"][0]["text"])
        self.assertEqual(receipt["state"], "open")
        self.assertEqual(self.store.asks.get(receipt["ask_id"])["session_id"], "asker")


class AskAttentionTests(unittest.TestCase):
    def setUp(self):
        from test_codex_app_server import BrowserSessions, FakeCodex
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.now = 1700000000.0
        self.store = CoordinationStore(self.root / "state.sqlite3", clock=lambda: self.now)
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex)
        self.addCleanup(self.sessions.close)
        self.thread = self.sessions.create({"name": "Checkout", "cwd": str(self.root)})["session"]["thread_id"]
        self.store.touch(self.thread, turn_active=False)

    def thread_view(self, *, inventory):
        if inventory:
            return next(t for t in self.sessions.list_work_threads() if t["thread_id"] == self.thread)
        return self.sessions.work_thread(self.thread, history=False)

    def test_open_blocking_ask_marks_thread_as_needing_the_user_until_answered(self):
        self.assertFalse(self.thread_view(inventory=False)["needs_attention"])
        quiet = self.store.asks.create(self.thread, "Non-blocking?", blocking=False, context="Default: proceed.")
        self.assertFalse(self.thread_view(inventory=True)["needs_attention"])
        ask = self.store.asks.create(self.thread, "Which account?", blocking=True)
        for inventory in (False, True):
            view = self.thread_view(inventory=inventory)
            self.assertTrue(view["needs_attention"], inventory)
            self.assertEqual(view["attention_reason"], "blocked")
            self.assertEqual(view["attention_key"], f"ask:{ask['id']}")
            self.assertEqual(view["attention_action"], "Decision needed: Which account?")
            self.assertEqual(view["open_ask"]["id"], ask["id"])
            self.assertEqual(view["response_state"], "input")
        notifications = self.sessions.approval_notifications()
        self.assertEqual([n["request_key"] for n in notifications], [f"ask:{ask['id']}"])
        self.assertEqual((notifications[0]["status"], notifications[0]["thread_id"]), ("question", self.thread))
        self.assertTrue(self.sessions.claim_approval_notification(f"ask:{ask['id']}"))
        self.assertFalse(self.sessions.claim_approval_notification(f"ask:{ask['id']}"))
        self.assertEqual(self.sessions.approval_notifications(), [])
        self.assertEqual(len(self.sessions.approval_notifications(include_claimed=True)), 1)
        self.store.asks.answer(ask["id"], answer="Staging")
        view = self.thread_view(inventory=True)
        self.assertNotEqual(view["attention_key"], f"ask:{ask['id']}")
        self.assertIsNone(view["open_ask"])
        self.assertEqual(self.sessions.approval_notifications(include_claimed=True), [])
        self.store.asks.withdraw(quiet["id"], self.thread)
        self.assertFalse(self.sessions.claim_approval_notification("ask:999"))

    def test_closed_or_snoozed_threads_do_not_alert_for_open_asks(self):
        ask = self.store.asks.create(self.thread, "Which?", blocking=True)
        self.sessions.update_work_thread(self.thread, {"attention": "archived"})
        view = self.thread_view(inventory=False)
        self.assertFalse(view["needs_attention"])
        self.assertEqual(self.sessions.approval_notifications(), [])
        self.assertFalse(self.sessions.claim_approval_notification(f"ask:{ask['id']}"))
        self.assertEqual([item["id"] for item in self.store.asks.overview()], [ask["id"]])

    def test_http_endpoint_lists_and_answers_asks(self):
        from agent_coord.ui import make_ui_server
        server = make_ui_server(self.store, host="127.0.0.1", port=0, cwd=str(self.root), browser_sessions=self.sessions)
        for component in (server.app_control, self.sessions.inbox_wake, self.sessions.sidecars):
            component.close()
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base = "http://127.0.0.1:" + str(server.server_address[1])
        def get(path):
            with urllib.request.urlopen(base + path) as response:
                return json.load(response)
        config = get("/api/browser/config")
        self.assertTrue(config["askReopen"])
        token = config["token"]
        def post(path, body, auth=token):
            request = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                                             headers={"Content-Type": "application/json", "X-Agent-Coord-Token": auth})
            with urllib.request.urlopen(request) as response:
                return json.load(response)
        try:
            self.store.register(session_id="terminal", client="codex", cwd="/elsewhere", name="Terminal worker")
            later = self.store.asks.create("terminal", "Non-blocking?", blocking=False, context="Default: A.", options=["A", "B"])
            self.now += 5
            blocking = self.store.asks.create(self.thread, "Blocking?", blocking=True)
            listed = get("/api/browser/asks")["data"]
            self.assertEqual([item["id"] for item in listed], [blocking["id"], later["id"]])
            self.assertEqual(listed[1]["thread_title"], "Terminal worker")
            answered = post("/api/browser/asks/" + str(later["id"]), {"option": "B"})
            self.assertEqual((answered["status"], answered["resolution"], answered["answer"]), ("resolved", "answered", "B"))
            self.assertEqual(self.store.inbox("terminal", mark_delivered=False)[0]["thread_id"], f"ask:{later['id']}")
            free = post("/api/browser/asks/" + str(blocking["id"]), {"answer": "Use staging"})
            self.assertEqual(free["answer"], "Use staging")
            self.assertEqual(get("/api/browser/asks")["data"], [])
            request = self.store.asks.create(self.thread, "Provide access", kind="request", blocking=True,
                                             unblocks="Import public data.")
            request_key = f"ask:{request['id']}"
            self.assertTrue(self.sessions.claim_approval_notification(request_key))
            route = f"/api/browser/asks/{request['id']}"
            post(route, {"resolution": "dismissed"})
            self.assertIsNone(self.thread_view(inventory=False)["open_ask"])
            for path, body in ((route + "/reopen", {"answer": "unexpected"}),
                               (f"/api/browser/asks/{later['id']}/reopen", {})):
                with self.assertRaises(urllib.error.HTTPError) as rejected:
                    post(path, body)
                self.assertEqual(rejected.exception.code, 400)
                rejected.exception.close()
            reopened = post(route + "/reopen", {})
            self.assertEqual((reopened["id"], reopened["status"]), (request["id"], "open"))
            self.assertIsNone(reopened["resolution"])
            self.assertFalse(reopened["notification_claimed"])
            self.assertEqual(get(route)["status"], "open")
            self.assertEqual(self.thread_view(inventory=False)["open_ask"]["id"], request["id"])
            self.assertTrue(self.sessions.claim_approval_notification(request_key))
            self.assertEqual(self.store.inbox(self.thread, mark_delivered=False)[-1]["classification"], "informational")
            with self.assertRaises(urllib.error.HTTPError) as duplicate:
                post(route + "/reopen", {})
            self.assertEqual(duplicate.exception.code, 400)
            duplicate.exception.close()
            for body, path in (({"answer": "x", "option": "A"}, str(blocking["id"])), ({"answer": "x"}, "nope"),
                               ({"answer": "x"}, str(blocking["id"]))):
                with self.assertRaises(urllib.error.HTTPError) as rejected:
                    post("/api/browser/asks/" + path, body)
                self.assertEqual(rejected.exception.code, 400)
                rejected.exception.close()
            with self.assertRaises(urllib.error.HTTPError) as forbidden:
                post("/api/browser/asks/" + str(blocking["id"]), {"answer": "x"}, auth="wrong")
            self.assertEqual(forbidden.exception.code, 403)
            forbidden.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=5)

    def test_asks_assets_are_served(self):
        from agent_coord.ui import make_ui_server
        server = make_ui_server(self.store, host="127.0.0.1", port=0, cwd=str(self.root), browser_sessions=self.sessions)
        for component in (server.app_control, self.sessions.inbox_wake, self.sessions.sidecars):
            component.close()
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        base = "http://127.0.0.1:" + str(server.server_address[1])
        try:
            # The whole view, and the strip in a conversation, ship in the two URLs an older backend already serves.
            for path, needle in (("/asks.js", b"class AsksUI"), ("/asks.js", b"class AsksView"), ("/asks.js", b"viewName"),
                                 ("/asks.js", b"class ThreadAsksView"), ("/asks.css", b".thread-asks"),
                                 ("/asks.css", b".asks-toggle-count"),
                                 ("/asks.css", b".asks-count"), ("/asks.css", b".asks-view"),
                                 ("/", b'id="open-asks-view"'), ("/", b'id="asks-dialog"'), ("/", b'id="asks-list"'),
                                 ("/", b'<section id="thread-asks" class="asks-view thread-asks" hidden>'),
                                 ("/", b'<section id="thread-asks-history" class="thread-context thread-asks-history"'),
                                 ("/asks.js", b"Discuss in thread"), ("/asks.css", b".ask-reply"),
                                 ("/", b'<span id="asks-count" class="asks-count" hidden>')):
                with urllib.request.urlopen(base + path) as response:
                    self.assertIn(needle, response.read(), path)
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=5)


class AskAttentionRegressionTests(unittest.TestCase):
    """Pins thread attention for a fixed fixture of blocking and non-blocking asks.

    Stage 1 of the asks redesign must not change how an open blocking ask marks
    its thread. The expected values below were recorded on main at 8abb218,
    before the redesign, and must stay literal.
    """

    ATTENTION_FIELDS = ("needs_attention", "attention_reason", "attention_key", "attention_action",
                        "attention_since", "response_state", "open_ask", "can_handle_response", "status")
    EXPECTED_THREADS = {
        "Blocked": {
            "needs_attention": True, "attention_reason": "blocked", "attention_key": "ask:2",
            "attention_action": "Decision needed: Which account?", "attention_since": 1700000010.0,
            "response_state": "input",
            "open_ask": {"id": 2, "question": "Which account?", "created_at": 1700000010.0, "blocking": True},
            "can_handle_response": False, "status": "idle"},
        "Advisory": {
            "needs_attention": False, "attention_reason": None, "attention_key": None, "attention_action": "",
            "attention_since": None, "response_state": None, "open_ask": None,
            "can_handle_response": False, "status": "idle"},
        "Archived": {
            "needs_attention": False, "attention_reason": None, "attention_key": None, "attention_action": "",
            "attention_since": None, "response_state": None,
            "open_ask": {"id": 5, "question": "Unseen?", "created_at": 1700000020.0, "blocking": True},
            "can_handle_response": False, "status": "idle"},
    }
    EXPECTED_NOTIFICATIONS = [
        {"request_key": "ask:2", "thread_id": "thread-1", "status": "question", "client": "codex",
         "title": "Blocked", "project_name": None, "repository_name": None},
        {"request_key": "ask:3", "thread_id": "thread-1", "status": "question", "client": "codex",
         "title": "Blocked", "project_name": None, "repository_name": None},
    ]
    EXPECTED_OPEN_BLOCKING = {
        "thread-1": {"id": 2, "question": "Which account?", "created_at": 1700000010.0, "blocking": True},
        "thread-3": {"id": 5, "question": "Unseen?", "created_at": 1700000020.0, "blocking": True},
    }

    def setUp(self):
        from test_codex_app_server import BrowserSessions, FakeCodex
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.now = 1700000000.0
        self.store = CoordinationStore(self.root / "state.sqlite3", clock=lambda: self.now)
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex)
        self.addCleanup(self.sessions.close)
        self.threads = {}
        for name in ("Blocked", "Advisory", "Archived"):
            self.threads[name] = self.sessions.create({"name": name, "cwd": str(self.root)})["session"]["thread_id"]
            self.store.touch(self.threads[name], turn_active=False)
        create = self.store.asks.create
        create(self.threads["Blocked"], "Advisory question?", blocking=False, context="Default: proceed.")
        self.now += 10
        create(self.threads["Blocked"], "Which account?", blocking=True)
        self.now += 10
        create(self.threads["Blocked"], "Second blocking question?", blocking=True, context="Later.")
        create(self.threads["Advisory"], "Which tone?", blocking=False, context="Default: formal.")
        create(self.threads["Archived"], "Unseen?", blocking=True)
        self.sessions.update_work_thread(self.threads["Archived"], {"attention": "archived"})
        self.now += 30

    def attention(self, thread):
        return {field: thread.get(field) for field in self.ATTENTION_FIELDS}

    def test_thread_attention_output_is_unchanged_for_the_fixed_fixture(self):
        from agent_coord.asks import AskStore
        self.assertEqual(self.threads, {"Blocked": "thread-1", "Advisory": "thread-2", "Archived": "thread-3"})
        for name, thread_id in self.threads.items():
            self.assertEqual(self.attention(self.sessions.work_thread(thread_id, history=False)),
                             self.EXPECTED_THREADS[name], name)
        inventory = {thread["thread_id"]: thread for thread in self.sessions.list_work_threads()}
        self.assertEqual(sorted(inventory), ["thread-1", "thread-2"])
        for name in ("Blocked", "Advisory"):
            self.assertEqual(self.attention(inventory[self.threads[name]]), self.EXPECTED_THREADS[name], name)
        self.assertEqual(self.sessions.approval_notifications(), self.EXPECTED_NOTIFICATIONS)
        with self.store.reading(), self.store._connection() as db:
            self.assertEqual(AskStore.open_blocking(db), self.EXPECTED_OPEN_BLOCKING)
            self.assertEqual(AskStore.open_blocking(db, ["thread-2", "thread-3"]),
                             {"thread-3": self.EXPECTED_OPEN_BLOCKING["thread-3"]})


class AskWebTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node is required for browser tests")
    def test_asks_entry_and_view_behaviour(self):
        result = subprocess.run(["node", "--test", "tests/test_web_asks.js", "tests/test_web_asks_view.js",
                                 "tests/test_web_asks_thread.js"], cwd=ROOT,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
