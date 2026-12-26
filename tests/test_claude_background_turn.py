"""Native Claude continuation turns: background task wakes while idle."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_browser_providers import BrowserSessions, CoordinationError, CoordinationStore, FakeCodex, claude_factory


def stream(event):
    return {"type": "stream_event", "session_id": "native", "event": event}


def notification(task_id="task-7", summary="Background search finished"):
    return {"type": "system", "subtype": "task_notification", "task_id": task_id,
            "status": "completed", "summary": summary, "session_id": "native"}


class ClaudeBackgroundTurnTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex, claude_factory=claude_factory)
        self.addCleanup(self.sessions.close)
        self.thread = self.sessions.create({"client": "claude"})["session"]["thread_id"]
        self.sessions.send(self.thread, {"message": "Start a background search"})
        self.connection = self.sessions.claude.connections[self.thread]
        prompt = self.connection.writes[-1]["uuid"]
        self.emit({"type": "assistant", "message": {"id": "msg-first", "content": [
            {"type": "text", "text": "Started the search in the background."}]}})
        self.emit({"type": "result", "subtype": "success", "user_message_uuids": [prompt]})
        self.assertNotIn(self.thread, self.sessions.claude.turns)
        self.assertTrue(self.sessions.persistence.flush())

    def emit(self, message):
        self.connection.callback(message)

    def wait_until_saved(self):
        """Wait for every write, also one that a running write submits; flush covers only earlier ones."""
        persistence = self.sessions.persistence
        with persistence.condition:
            self.assertTrue(persistence.condition.wait_for(lambda: not persistence.queues, timeout=5))

    def wake(self):
        """The native frame sequence Claude Code emits when a background task ends."""
        self.emit(notification())
        self.emit({"type": "system", "subtype": "status", "status": "requesting"})
        self.emit(stream({"type": "message_start", "message": {"id": "msg-wake-1"}}))
        self.emit(stream({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}))
        self.emit(stream({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Checking results."}}))
        self.emit(stream({"type": "content_block_stop", "index": 0}))
        self.emit(stream({"type": "content_block_start", "index": 1, "content_block": {
            "type": "tool_use", "id": "toolu_wake", "name": "Bash", "input": {}}}))
        self.emit(stream({"type": "content_block_delta", "index": 1, "delta": {
            "type": "input_json_delta", "partial_json": "{\"command\": \"ls\"}"}}))
        self.emit(stream({"type": "content_block_stop", "index": 1}))
        self.emit({"type": "assistant", "message": {"id": "msg-wake-1", "content": [
            {"type": "text", "text": "Checking results."},
            {"type": "tool_use", "id": "toolu_wake", "name": "Bash", "input": {"command": "ls"}}]}})
        self.emit({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_wake", "content": "report.md"}]}})
        self.emit(stream({"type": "message_start", "message": {"id": "msg-wake-2"}}))
        self.emit({"type": "assistant", "message": {"id": "msg-wake-2", "content": [
            {"type": "text", "text": "The background search wrote report.md."}]}})

    def test_idle_wake_opens_streams_and_commits_a_turn(self):
        self.wake()
        turn = self.sessions.claude.turns[self.thread]
        self.assertEqual(turn["trigger"]["kind"], "taskNotification")
        self.assertEqual(turn["trigger"]["taskId"], "task-7")
        self.assertEqual(self.sessions.active[self.thread], turn["id"])
        self.emit({"type": "result", "subtype": "success", "origin": {"kind": "task-notification"}})
        self.assertNotIn(self.thread, self.sessions.claude.turns)
        self.assertTrue(self.sessions.persistence.flush())
        read = self.sessions.read(self.thread)
        self.assertFalse(read["running"])
        turns = read["thread"]["turns"]
        self.assertEqual(len(turns), 2)
        wake = turns[-1]
        self.assertEqual(wake["status"], "completed")
        self.assertIsNotNone(wake.get("startedAt"))
        self.assertIsNotNone(wake.get("completedAt"))
        tool = next(i for i in wake["items"] if i["type"] == "mcpToolCall")
        self.assertEqual(tool["arguments"], {"command": "ls"})
        self.assertEqual(tool["status"], "completed")
        texts = [i["text"] for i in wake["items"] if i["type"] == "agentMessage"]
        self.assertEqual(texts[-1], "The background search wrote report.md.")
        thread = self.store.threads.get(self.thread)
        self.assertEqual(thread["completion_summary"], "The background search wrote report.md.")
        live = self.store.transcripts.directory_for(self.thread) / "live.jsonl"
        self.assertFalse(live.exists() and live.stat().st_size)

    def test_prompt_during_native_turn_joins_it(self):
        self.emit(notification())
        self.emit(stream({"type": "message_start", "message": {"id": "msg-wake-1"}}))
        native = self.sessions.claude.turns[self.thread]["id"]
        self.sessions.send(self.thread, {"message": "Also summarize it", "expectedTurnId": native})
        turn = self.sessions.claude.turns[self.thread]
        self.assertEqual(turn["id"], native)
        users = [i for i in turn["items"] if i["type"] == "userMessage"]
        self.assertEqual(len(users), 1)
        # The background result does not consume the joined prompt.
        self.emit({"type": "result", "subtype": "success", "user_message_uuids": ["background-prompt"]})
        self.assertIn(self.thread, self.sessions.claude.turns)
        self.emit({"type": "result", "subtype": "success", "user_message_uuids": [users[0]["id"]]})
        self.assertNotIn(self.thread, self.sessions.claude.turns)

    def start_during_wake(self, write_error=None):
        """turn/start whose connection startup delivers a native wake first."""
        rpc = self.sessions.claude
        opened = rpc._connection

        def connection_with_wake(thread_id, options):
            connection = opened(thread_id, options)
            self.emit(notification())
            self.emit(stream({"type": "message_start", "message": {"id": "msg-wake-1"}}))
            return connection

        params = {"threadId": self.thread, "cwd": str(self.root), "input": [{"type": "text", "text": "Joined prompt"}]}
        with patch.object(rpc, "_connection", connection_with_wake):
            if write_error is None:
                return rpc.request("turn/start", params)
            with patch.object(self.connection, "write", side_effect=write_error):
                with self.assertRaises(CoordinationError):
                    rpc.request("turn/start", params)

    def test_prompt_started_during_connection_wake_joins_native_turn(self):
        result = self.start_during_wake()
        turn = self.sessions.claude.turns[self.thread]
        self.assertEqual(result["turn"]["id"], turn["id"])
        self.assertEqual(turn["trigger"]["kind"], "taskNotification")
        self.assertEqual([i["content"][0]["text"] for i in turn["items"] if i["type"] == "userMessage"], ["Joined prompt"])

    def test_rejected_joined_prompt_leaves_no_ghost_message(self):
        self.start_during_wake(CoordinationError("Disconnected"))
        turn = self.sessions.claude.turns[self.thread]
        self.assertFalse([i for i in turn["items"] if i["type"] == "userMessage"])
        published = [event for event in self.sessions.events if event.get("method") == "item/completed"
                     and event.get("params", {}).get("item", {}).get("type") == "userMessage"
                     and "Joined prompt" in json.dumps(event)]
        self.assertEqual(published, [])

    def test_status_subagent_and_result_frames_do_not_open_turns(self):
        self.emit(notification())
        self.emit({"type": "system", "subtype": "status", "status": "requesting"})
        self.emit({"type": "system", "subtype": "background_tasks_changed"})
        self.emit(stream({"type": "message_start", "message": {"id": "child"}}) | {"parent_tool_use_id": "toolu_parent"})
        self.emit({"type": "assistant", "parent_tool_use_id": "toolu_parent", "message": {"id": "child", "content": []}})
        self.emit({"type": "result", "subtype": "success"})
        self.assertNotIn(self.thread, self.sessions.claude.turns)
        self.assertNotIn(self.thread, self.sessions.active)

    def test_stale_journal_opened_through_saved_window_is_committed_once(self):
        stale = self.sessions.create({"client": "claude"})["session"]["thread_id"]
        self.assertTrue(self.sessions.persistence.flush())
        transcripts = self.store.transcripts
        for payload in (
            {"type": "stream_event", "event": {"type": "message_start", "message": {"id": "msg_window"}}},
            {"type": "assistant", "message": {"id": "msg_window", "stop_reason": "end_turn", "content": [
                {"type": "text", "text": "Recovered through the open path."}]}},
        ):
            transcripts.append_live(stale, {"stream": "stdout", "data": json.dumps(payload)})
        self.sessions.histories.pop(stale, None)
        self.sessions._read_snapshot(stale)
        self.wait_until_saved()  # The background load submits the save.
        transcripts.drain_live(stale)  # Retired by the journal writer.
        live = transcripts.directory_for(stale) / "live.jsonl"
        self.assertFalse(live.exists())
        self.assertEqual(transcripts.turn_status(stale, "recovered-msg_window"), "completed")
        # The committed marker does not schedule further writes once the journal is empty.
        self.sessions.histories.pop(stale, None)
        with patch.object(self.sessions, "_save_history") as save:
            self.sessions._load_history_unlocked(stale)
        save.assert_not_called()

    def test_closed_connection_does_not_open_turns(self):
        self.sessions.claude.connections.pop(self.thread)
        self.emit(stream({"type": "message_start", "message": {"id": "late"}}))
        self.assertNotIn(self.thread, self.sessions.claude.turns)

    def test_stale_finished_journal_is_committed_on_load(self):
        stale = self.sessions.create({"client": "claude"})["session"]["thread_id"]
        self.assertTrue(self.sessions.persistence.flush())
        transcripts = self.store.transcripts
        for payload in (
            {"type": "stream_event", "event": {"type": "message_start", "message": {"id": "msg_stale"}}},
            {"type": "assistant", "message": {"id": "msg_stale", "stop_reason": "end_turn", "content": [
                {"type": "text", "text": "Earlier background work finished."}]}},
            {"type": "stream_event", "event": {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}},
        ):
            transcripts.append_live(stale, {"stream": "stdout", "data": json.dumps(payload)})
        self.sessions.histories.pop(stale, None)
        turns = self.sessions.read(stale)["thread"]["turns"]
        self.assertEqual(turns[-1]["id"], "recovered-msg_stale")
        self.assertEqual(turns[-1]["status"], "completed")
        self.assertTrue(self.sessions.persistence.flush())
        transcripts.drain_live(stale)  # Retired by the journal writer.
        live = transcripts.directory_for(stale) / "live.jsonl"
        self.assertFalse(live.exists())
        self.assertEqual(transcripts.turn_status(stale, "recovered-msg_stale"), "completed")


if __name__ == "__main__":
    unittest.main()
