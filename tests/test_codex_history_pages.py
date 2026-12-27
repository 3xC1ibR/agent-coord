"""Codex conversations longer than one provider reply can carry."""
from __future__ import annotations

import copy
import json
import unittest
from unittest.mock import patch

import test_codex_app_server as base
from agent_coord.codex_app_server import HISTORY_PAGE_TURNS, BrowserSessions
from agent_coord.store import CoordinationError, CoordinationStore

REPLY_LIMIT = 20_000


class LimitedCodex(base.FakeCodex):
    """The transport discards a reply above its limit, so the request times out."""

    def request(self, method, params=None):
        result = super().request(method, params)
        if len(json.dumps(result)) > REPLY_LIMIT:
            raise CoordinationError(f"Codex did not respond to {method}; refresh before retrying.")
        return result


def turn(number, status="completed"):
    return {"id": f"old-{number}", "status": status, "items": [
        {"id": f"user-{number}", "type": "userMessage", "content": [{"type": "text", "text": f"Request {number}"}]},
        {"id": f"answer-{number}", "type": "agentMessage", "text": f"Answer {number} " + "x" * 1000}]}


class CodexHistoryPageTests(base.BrowserSessionTests):
    def setUp(self):
        super().setUp()
        self.sessions.close()
        self.store = CoordinationStore(self.root / "pages.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=LimitedCodex)
        self.addCleanup(self.sessions.close)

    def long_conversation(self, count=230):
        thread_id = self.create()
        self.native(thread_id)["turns"] = [turn(number) for number in range(count)]
        self.sessions.rpc.calls.clear()
        return thread_id

    def native(self, thread_id):
        return self.sessions.rpc.threads[thread_id]

    def full_pages(self):
        return [params for method, params in self.sessions.rpc.calls
                if method == "thread/turns/list" and params["itemsView"] == "full"]

    def read_turns(self, thread_id):
        self.sessions.rpc.calls.clear()
        return self.sessions.read(thread_id)["thread"]["turns"]

    def test_long_conversation_opens_complete_and_in_order(self):
        thread_id = self.long_conversation()
        turns = self.read_turns(thread_id)
        self.assertEqual([entry["id"] for entry in turns], [f"old-{number}" for number in range(230)])
        self.assertEqual(turns[0]["items"], turn(0)["items"])
        self.assertEqual(turns[-1]["items"], turn(229)["items"])

    def test_later_read_requests_only_the_newest_page(self):
        thread_id = self.long_conversation()
        first = self.read_turns(thread_id)
        self.assertEqual(self.read_turns(thread_id), first)
        self.assertEqual(len(self.full_pages()), 1)
        self.assertEqual(self.full_pages()[0]["limit"], HISTORY_PAGE_TURNS)

    def test_first_message_reaches_a_new_conversation_codex_has_not_saved(self):
        thread_id = self.create()
        request = self.sessions.rpc.request

        def unsaved(method, params=None):
            if method == "thread/turns/list" or method == "thread/read" and params.get("includeTurns"):
                feature = "thread/turns/list" if method == "thread/turns/list" else "includeTurns"
                raise CoordinationError(f"thread {thread_id} is not materialized yet; {feature} is unavailable "
                                        "before first user message")
            return request(method, params)

        with patch.object(self.sessions.rpc, "request", unsaved):
            self.assertEqual(self.sessions.read(thread_id)["thread"]["turns"], [])
            self.sessions.loaded.discard(thread_id)
            self.sessions.histories.pop(thread_id, None)
            sent = self.sessions.send(thread_id, {"message": "Begin"})["turn"]
            self.assertEqual(sent["status"], "inProgress")
            # A read during that first turn keeps it.
            self.assertEqual([entry["id"] for entry in self.sessions.read(thread_id)["thread"]["turns"]], [sent["id"]])

    def test_message_reaches_an_unloaded_long_conversation(self):
        thread_id = self.long_conversation()
        self.sessions.loaded.discard(thread_id)
        self.assertEqual(self.sessions.send(thread_id, {"message": "Continue"})["turn"]["status"], "inProgress")

    def test_changed_missing_and_reverted_turns_come_from_codex(self):
        thread_id = self.long_conversation(40)
        self.read_turns(thread_id)
        native = self.native(thread_id)["turns"]
        with self.sessions.lock:
            saved = self.sessions.histories[thread_id]["turns"]
            saved[20] = {**saved[20], "status": "inProgress", "items": []}
            del saved[25]
        self.assertEqual(self.read_turns(thread_id), native)
        native[22]["status"] = "failed"
        self.assertEqual(self.read_turns(thread_id)[22]["status"], "failed")
        del native[30:]
        self.assertEqual([entry["id"] for entry in self.read_turns(thread_id)], [f"old-{n}" for n in range(30)])

    def test_turn_that_starts_between_requests_is_newest(self):
        thread_id = self.long_conversation(12)
        original = self.sessions.rpc.request

        def request(method, params=None):
            result = original(method, params)
            if method == "thread/turns/list" and params["itemsView"] == "notLoaded":
                self.native(thread_id)["turns"].append(turn(12))
            return result

        with patch.object(self.sessions.rpc, "request", side_effect=request):
            turns = self.sessions._query_history(self.sessions.rpc, thread_id)["turns"]
        self.assertEqual([entry["id"] for entry in turns], [f"old-{number}" for number in range(13)])

    def test_codex_without_turn_pages_uses_the_complete_read(self):
        for error in ("Invalid request: unknown variant `thread/turns/list`, expected one of",
                      "thread/turns/list requires experimentalApi capability"):
            with self.subTest(error=error):
                thread_id = self.long_conversation(3)
                original = self.sessions.rpc.request

                def request(method, params=None):
                    if method == "thread/turns/list":
                        raise CoordinationError(error)
                    return original(method, params)

                with patch.object(self.sessions.rpc, "request", side_effect=request):
                    self.assertEqual(len(self.sessions.read(thread_id)["thread"]["turns"]), 3)

    def test_unanswered_page_is_an_error_and_keeps_the_saved_turns(self):
        thread_id = self.long_conversation(12)
        saved = self.read_turns(thread_id)
        original = self.sessions.rpc.request

        def request(method, params=None):
            if method == "thread/turns/list":
                raise CoordinationError("Codex did not respond to thread/turns/list; refresh before retrying.")
            return original(method, params)

        with patch.object(self.sessions.rpc, "request", side_effect=request):
            with self.assertRaisesRegex(CoordinationError, "did not respond"):
                self.sessions.read(thread_id)
        self.assertEqual(self.sessions.histories[thread_id]["turns"], saved)

    def test_long_conversation_can_be_forked(self):
        thread_id = self.long_conversation()
        self.read_turns(thread_id)
        with self.store._connection() as db:
            db.execute("UPDATE sessions SET turn_active = 0 WHERE session_id = ?", (thread_id,))
        child = self.sessions.fork_work_thread(thread_id)
        child_id = child.get("thread_id") or child["session"]["thread_id"]
        self.assertEqual(len(self.sessions.histories[child_id]["turns"]), 230)

    def test_stall_probe_reads_only_the_newest_turns(self):
        thread_id = self.long_conversation()
        thread = self.sessions.watchdog._current_turns(thread_id)
        self.assertEqual([entry["id"] for entry in thread["turns"]], ["old-228", "old-229"])


# Only the cases above: the inherited ones run in their own module.
for name in dir(base.BrowserSessionTests):
    if name.startswith("test_") and name not in vars(CodexHistoryPageTests):
        setattr(CodexHistoryPageTests, name, None)
del name

if __name__ == "__main__":
    unittest.main()
