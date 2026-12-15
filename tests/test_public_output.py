"""Public prose HTTP boundary, using deterministic native-provider fixtures."""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_browser_providers import BrowserSessions, CoordinationStore, FakeCodex, claude_factory
from agent_coord.public_output import PublicOutput
from agent_coord.ui import make_ui_server


class PublicOutputTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex,
                                        claude_factory=claude_factory)
        self.server = make_ui_server(self.store, port=0, cwd=str(self.root), browser_sessions=self.sessions)
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self.close)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = self.create()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join(3)
        self.store.close_idle_connections()

    def create(self, client="codex"):
        return self.sessions.create({"client": client})["session"]["thread_id"]

    def route(self, thread=None):
        return f"/api/browser/sessions/{thread or self.thread}/public-output"

    def request(self, path, headers=None):
        try:
            response = urllib.request.urlopen(urllib.request.Request(self.url + path, headers=headers or {}), timeout=4)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            raw = response.read()
            return response.status, json.loads(raw), raw

    def stream(self, cursor, thread=None, headers=None):
        return urllib.request.urlopen(urllib.request.Request(
            self.url + self.route(thread) + f"/events?after={cursor}", headers=headers or {}), timeout=4)

    @staticmethod
    def next_record(response):
        while line := response.readline():
            if line.startswith(b"data: "):
                return json.loads(line[6:]), line
        raise AssertionError("SSE ended without a public record")

    def emit(self, method, turn_id, *, thread=None, **fields):
        params = {"threadId": thread or self.thread, "turnId": turn_id, **fields}
        self.sessions._event({"method": method, "params": params})

    def begin(self, thread=None):
        return self.sessions.send(thread or self.thread, {"message": "Proceed"})["turn"]["id"]

    def test_http_stream_is_incremental_unicode_and_response_bytes_exclude_private_content(self):
        baseline = self.request(self.route())[1]
        other = self.create()
        with self.stream(baseline["cursor"]) as response:
            turn, other_turn = self.begin(), self.begin(other)
            self.assertEqual(self.next_record(response)[0]["type"], "turn_started")
            self.emit("item/started", turn, item={"id": "answer", "type": "agentMessage", "phase": "commentary", "text": ""})
            self.assertEqual(self.next_record(response)[0]["type"], "message_started")
            self.emit("item/completed", turn, item={"id": "reason", "type": "reasoning", "summary": ["REASON_SENTINEL"]})
            self.emit("item/started", turn, item={"id": "tool", "type": "commandExecution", "aggregatedOutput": "TOOL_SENTINEL"})
            self.emit("item/commandExecution/outputDelta", turn, itemId="tool", delta="TOOL_DELTA_SENTINEL")
            self.emit("item/completed", other_turn, thread=other,
                      item={"id": "other", "type": "agentMessage", "text": "OTHER_THREAD_SENTINEL"})
            self.emit("item/agentMessage/delta", turn, itemId="unknown", delta="UNKNOWN_SENTINEL")
            raw = b""
            for text, start, end in (("A😀", 0, 2), ("e\u0301", 2, 4)):
                self.emit("item/agentMessage/delta", turn, itemId="answer", delta=text)
                record, wire = self.next_record(response)
                raw += wire
                self.assertEqual((record["type"], record["text"], record["start_offset"], record["end_offset"]),
                                 ("text_delta", text, start, end))
            # Both deltas reached the HTTP reader before completion was injected.
            item = {"id": "answer", "type": "agentMessage", "phase": "commentary", "text": "A😀e\u0301"}
            self.emit("item/completed", turn, item=item)
            record, wire = self.next_record(response)
            raw += wire
            self.assertEqual((record["type"], record["end_offset"]), ("message_completed", 4))
            completed_cursor = record["cursor"]
            self.emit("item/completed", turn, item=item)
            self.emit("turn/completed", turn, turn={"id": turn, "status": "completed", "items": [item],
                                                   "error": {"message": "ERROR_SENTINEL"}})
            record, wire = self.next_record(response)
            raw += wire
            self.assertEqual((record["type"], record["status"]), ("turn_completed", "completed"))
            replay = self.sessions.public_output.events_after(self.thread, completed_cursor, timeout=0)
            self.assertEqual([r["type"] for r in replay], ["turn_completed"])
            snapshot = self.request(self.route())[2]
            self.assertNotIn(b"SENTINEL", raw + snapshot)
            self.assertNotIn(b"aggregatedOutput", raw + snapshot)
            self.assertNotIn(b"items", snapshot)

    def test_review_gate_applies_to_events_and_active_snapshot_before_serialization(self):
        self.request(self.route())
        turn = self.begin()
        stage = {"run_id": "review-fixture", "stage": "draft"}
        original = self.sessions.reviews.stage_for
        def stage_for(actor, turn_id, **kwargs):
            return stage if actor == self.thread and turn_id == turn else original(actor, turn_id, **kwargs)
        with patch.object(self.sessions.reviews, "stage_for", side_effect=stage_for):
            self.emit("item/started", turn, item={"id": "draft", "type": "agentMessage", "text": "REVIEW_SENTINEL"})
            self.emit("item/agentMessage/delta", turn, itemId="draft", delta="REVIEW_DELTA_SENTINEL")
            self.emit("item/completed", turn, item={"id": "draft", "type": "agentMessage", "text": "REVIEW_SENTINEL"})
            # Rebuild a projection from resident history: the snapshot must gate
            # the still-active pending review as well as already-recorded stages.
            self.sessions.public_output = PublicOutput(self.sessions)
            snapshot = self.request(self.route())[2]
            self.assertNotIn(b"SENTINEL", snapshot)
            self.assertEqual(json.loads(snapshot)["turns"][0]["messages"], [])

    def test_claude_stream_and_confirmation_share_one_public_item(self):
        thread = self.create("claude")
        baseline = self.request(self.route(thread))[1]
        turn = self.begin(thread)
        connection = self.sessions.claude.connections[thread]
        def stream(event):
            connection.callback({"type": "stream_event", "event": event})
        stream({"type": "message_start", "message": {"id": "message-one"}})
        stream({"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": "THINKING_SENTINEL"}})
        stream({"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "THINKING_DELTA_SENTINEL"}})
        stream({"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}})
        stream({"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Hello 😀"}})
        stream({"type": "content_block_stop", "index": 1})
        connection.callback({"type": "assistant", "message": {"content": [{"type": "text", "text": "Hello 😀"}]}})
        records = self.sessions.public_output.events_after(thread, baseline["cursor"], timeout=0)
        self.assertEqual([r["type"] for r in records], ["turn_started", "message_started", "text_delta", "message_completed"])
        self.assertEqual(records[-1]["item_id"], "claude-message-one-1")
        self.assertEqual(records[-1]["end_offset"], 7)
        self.assertNotIn("SENTINEL", json.dumps(records) + self.request(self.route(thread))[2].decode())
        self.emit("turn/completed", turn, thread=thread, turn={"id": turn, "status": "interrupted"})
        self.assertEqual(self.sessions.public_output.events_after(thread, records[-1]["cursor"], timeout=0)[0]["status"], "interrupted")

    def test_public_stream_writes_complete_data_before_resume_cursor(self):
        baseline = self.request(self.route())[1]
        self.begin()
        with self.stream(baseline["cursor"]) as response:
            self.assertEqual(response.readline(), b"retry: 1500\n")
            self.assertEqual(response.readline(), b"\n")
            data = response.readline()
            self.assertTrue(data.startswith(b"data: "))
            record = json.loads(data[6:])
            self.assertEqual(response.readline(), f"id: {record['cursor']}\n".encode())
            self.assertEqual(response.readline(), b"\n")

    def test_reconnect_last_event_id_overrides_query_and_restart_resets(self):
        baseline = self.request(self.route())[1]
        turn = self.begin()
        started = self.sessions.public_output.events_after(self.thread, baseline["cursor"], timeout=0)[0]
        self.emit("item/started", turn, item={"id": "a", "type": "agentMessage", "text": ""})
        with self.stream(0, headers={"Last-Event-ID": str(started["cursor"])}) as response:
            self.assertEqual(self.next_record(response)[0]["type"], "message_started")
        old = self.request(self.route())[1]["cursor"]
        self.sessions.public_output = PublicOutput(self.sessions)
        with self.stream(old) as response:
            record, _ = self.next_record(response)
            self.assertEqual(record["type"], "reset")
        snapshot = self.request(self.route())[1]
        self.assertEqual(self.sessions.public_output.events_after(self.thread, snapshot["cursor"], timeout=0), [])

    def test_interruption_suppresses_late_output_and_new_turn_has_its_own_identity(self):
        self.request(self.route())
        turn = self.begin()
        self.emit("item/started", turn, item={"id": "answer", "type": "agentMessage", "text": ""})
        self.emit("item/agentMessage/delta", turn, itemId="answer", delta="Before stop")
        self.emit("turn/completed", turn, turn={"id": turn, "status": "interrupted"})
        cursor = self.request(self.route())[1]["cursor"]
        self.emit("item/agentMessage/delta", turn, itemId="answer", delta=" LATE_SENTINEL")
        self.emit("item/completed", turn, item={"id": "answer", "type": "agentMessage", "text": "Before stop"})
        self.assertEqual(self.sessions.public_output.events_after(self.thread, cursor, timeout=0), [])
        next_turn = self.begin()
        records = self.sessions.public_output.events_after(self.thread, cursor, timeout=0)
        self.assertEqual([(r["type"], r["turn_id"]) for r in records], [("turn_started", next_turn)])
        self.assertNotIn(b"SENTINEL", self.request(self.route())[2])

    def test_replay_snapshot_and_message_sizes_are_bounded(self):
        baseline = self.request(self.route())[1]
        turn = self.begin()
        with patch("agent_coord.public_output.MAX_EVENTS", 3):
            self.emit("item/started", turn, item={"id": "a", "type": "agentMessage", "text": ""})
            for _ in range(6):
                self.emit("item/agentMessage/delta", turn, itemId="a", delta="x")
            state = self.sessions.public_output.threads[self.thread]
            self.assertLessEqual(len(state.events), 3)
            self.assertEqual(self.sessions.public_output.events_after(self.thread, baseline["cursor"], timeout=0)[0]["type"], "reset")
        with patch("agent_coord.public_output.MAX_MESSAGE_CHARACTERS", 8):
            self.emit("item/completed", turn, item={"id": "a", "type": "agentMessage", "text": "0123456789"})
        result = self.request(self.route())[1]
        self.assertTrue(result["truncated"])
        self.assertEqual(result["turns"][-1]["messages"][0]["text"], "01234567")
        self.assertLess(result["cursor"], 1 << 53)

    def test_pairing_revoked_during_wait_releases_no_final_batch(self):
        baseline = self.request(self.route())[1]
        revoked = threading.Event()
        def authorized(handler):
            return handler._local_request() and not revoked.is_set()
        def changed(*args, **kwargs):
            revoked.set()
            return [{"type": "text_delta", "thread_id": self.thread, "cursor": baseline["cursor"] + 1,
                     "text": "REVOKED_SENTINEL"}]
        with patch.object(self.server.RequestHandlerClass, "_authorized", authorized), \
                patch.object(self.sessions.public_output, "events_after", side_effect=changed):
            with self.stream(baseline["cursor"]) as response:
                self.assertNotIn(b"SENTINEL", response.read())

    def test_synthetic_review_history_obeys_snapshot_turn_cap_and_truncation_flag(self):
        public = {"turns": [{"id": f"review-{index}", "status": "completed", "items": [
            {"id": "answer", "type": "agentMessage", "text": "Reviewed result"}]} for index in range(12)]}
        with patch.object(self.sessions.reviews, "public_history", return_value=public):
            snapshot = self.request(self.route())[1]
        self.assertEqual(len(snapshot["turns"]), 10)
        self.assertTrue(snapshot["truncated"])

    def test_newest_messages_survive_message_and_total_character_caps(self):
        self.request(self.route())
        turn = self.begin()
        with patch("agent_coord.public_output.MAX_MESSAGES", 3), \
                patch("agent_coord.public_output.MAX_SNAPSHOT_CHARACTERS", 8):
            for index in range(5):
                self.emit("item/started", turn, item={"id": f"m{index}", "type": "agentMessage", "text": "xx"})
            baseline = self.request(self.route())[1]
            self.emit("item/agentMessage/delta", turn, itemId="m4", delta="hello")
            snapshot = self.request(self.route())[1]
            self.assertEqual(snapshot["turns"][-1]["messages"][-1]["item_id"], "m4")
            self.assertEqual(snapshot["turns"][-1]["messages"][-1]["text"], "xxhello")
            self.assertLessEqual(sum(len(m["text"]) for t in snapshot["turns"] for m in t["messages"]), 8)
            self.assertTrue(snapshot["truncated"])
            records = self.sessions.public_output.events_after(self.thread, baseline["cursor"], timeout=0)
            self.assertTrue(any(r["type"] == "text_delta" and r["text"] == "hello" for r in records))

    def test_seed_retains_newest_busy_turn_after_message_cap(self):
        turns = [{"id": f"turn{index}", "status": "completed", "items": [
            {"id": f"m{index}-{item}", "type": "agentMessage", "text": "Public"}
            for item in range(7)]} for index in range(10)]
        with self.sessions.lock:
            self.sessions.histories[self.thread] = {"id": self.thread, "turns": turns}
        snapshot = self.request(self.route())[1]
        self.assertIn("m9-6", [m["item_id"] for t in snapshot["turns"] for m in t["messages"]])
        self.assertEqual(sum(len(t["messages"]) for t in snapshot["turns"]), 64)
        self.assertTrue(snapshot["truncated"])

    def test_turn_completion_does_not_replay_evicted_messages_but_keeps_new_final_tail(self):
        self.request(self.route())
        for with_tail in (False, True):
            with self.subTest(with_tail=with_tail):
                turn = self.begin()
                items = [{"id": f"m{index}", "type": "agentMessage", "text": f"Public {index}"}
                         for index in range(65)]
                for item in items:
                    self.emit("item/completed", turn, item=item)
                baseline = self.request(self.route())[1]
                if with_tail:
                    items.append({"id": "final", "type": "agentMessage", "phase": "final_answer", "text": "New final prose"})
                self.emit("turn/completed", turn, turn={"id": turn, "status": "completed", "items": items})
                records = self.sessions.public_output.events_after(self.thread, baseline["cursor"], timeout=0)
                self.assertEqual([r["type"] for r in records],
                                 (["message_started", "message_completed"] if with_tail else []) + ["turn_completed"])
                if with_tail:
                    self.assertEqual(records[1]["text"], "New final prose")
                self.assertNotIn("m0", [m["item_id"] for t in self.request(self.route())[1]["turns"]
                                        if t["turn_id"] == turn for m in t["messages"]])

    def test_buffered_production_publications_do_not_reappend_seeded_text(self):
        turn = self.begin()
        self.emit("item/started", turn, item={"id": "answer", "type": "agentMessage", "text": "Hello"})
        buffered = []
        class Projection:
            def buffer_publication(self, event):
                buffered.append(event)
                return True
        with patch.object(self.sessions, "projection", Projection(), create=True):
            self.emit("item/agentMessage/delta", turn, itemId="answer", delta=" world")
        snapshot = self.request(self.route())[1]
        self.assertEqual(snapshot["turns"][-1]["messages"][0]["text"], "Hello world")
        self.sessions.publish_batch(buffered)
        result = self.request(self.route())[1]
        self.assertEqual(result["turns"][-1]["messages"][0]["text"], "Hello world")
        self.assertEqual(self.sessions.public_output.events_after(self.thread, snapshot["cursor"], timeout=0), [])

    def test_buffered_start_and_delta_cannot_rewind_a_new_snapshot(self):
        turn = self.begin()
        buffered = []
        class Projection:
            def buffer_publication(self, event):
                buffered.append(event)
                return True
        with patch.object(self.sessions, "projection", Projection(), create=True):
            self.emit("item/started", turn, item={"id": "answer", "type": "agentMessage", "text": "Hello"})
            self.emit("item/agentMessage/delta", turn, itemId="answer", delta=" world")
        baseline = self.request(self.route())[1]
        self.sessions.publish_batch(buffered)
        self.assertEqual(self.request(self.route())[1]["turns"][-1]["messages"][0]["text"], "Hello world")
        self.assertEqual(self.sessions.public_output.events_after(self.thread, baseline["cursor"], timeout=0), [])

    def test_disk_window_merge_keeps_new_live_turn_newer_than_saved_history(self):
        saved = {"turns": [{"id": f"saved-{index}", "status": "completed", "items": [
            {"id": f"m{index}-{item}", "type": "agentMessage", "text": "Saved prose"}
            for item in range(7)]} for index in range(10)]}
        class Histories(dict):
            unloaded = True
            def get(mapping, key, default=None):
                return None if mapping.unloaded and key == self.thread else super().get(key, default)
        histories = Histories()
        live = []
        def read_window(*args, **kwargs):
            histories.unloaded = False
            live.append(self.begin())
            self.emit("item/started", live[0], item={"id": "live", "type": "agentMessage", "text": "Newest"})
            self.emit("item/agentMessage/delta", live[0], itemId="live", delta=" prose")
            return saved
        with patch.object(self.sessions, "histories", histories), \
                patch.object(self.sessions.store.transcripts, "read_window", side_effect=read_window) as read:
            snapshot = self.sessions.public_output.snapshot(self.thread)
        read.assert_called_once_with(self.thread, limit=10)
        self.assertEqual(snapshot["turns"][-1]["turn_id"], live[0])
        self.assertEqual(snapshot["turns"][-1]["messages"][0]["text"], "Newest prose")
        self.assertEqual(len(snapshot["turns"]), 10)
        self.assertLessEqual(sum(len(t["messages"]) for t in snapshot["turns"]), 64)
        self.assertTrue(snapshot["truncated"])

    def test_interrupted_completion_and_late_new_items_never_release_unstreamed_tails(self):
        self.request(self.route())
        turn = self.begin()
        self.emit("item/started", turn, item={"id": "a", "type": "agentMessage", "text": "Public prefix"})
        baseline = self.request(self.route())[1]
        self.emit("turn/completed", turn, turn={"id": turn, "status": "interrupted", "items": [
            {"id": "a", "type": "agentMessage", "text": "Public prefix TAIL_SENTINEL"}]})
        self.emit("item/completed", turn, item={"id": "late", "type": "agentMessage", "text": "LATE_SENTINEL"})
        records = self.sessions.public_output.events_after(self.thread, baseline["cursor"], timeout=0)
        self.assertEqual([r["type"] for r in records], ["turn_completed"])
        self.assertNotIn(b"SENTINEL", json.dumps(records).encode() + self.request(self.route())[2])

    def test_phase_retraction_and_inline_reset_release_no_later_records(self):
        self.request(self.route())
        turn = self.begin()
        self.emit("item/started", turn, item={"id": "a", "type": "agentMessage", "text": "Visible"})
        baseline = self.request(self.route())[1]
        self.emit("item/completed", turn, item={"id": "a", "type": "agentMessage", "phase": "analysis", "text": "HIDDEN_SENTINEL"})
        self.assertEqual(self.request(self.route())[1]["turns"][-1]["messages"], [])
        records = [{"type": "reset", "thread_id": self.thread, "cursor": baseline["cursor"] + 1},
                   {"type": "text_delta", "thread_id": self.thread, "cursor": baseline["cursor"] + 2,
                    "text": "AFTER_RESET_SENTINEL"}]
        with patch.object(self.sessions.public_output, "events_after", return_value=records):
            with self.stream(baseline["cursor"]) as response:
                wire = response.read()
        self.assertIn(b'"reset"', wire)
        self.assertNotIn(b"SENTINEL", wire)

    def test_turn_completion_retracts_a_resident_item_with_a_new_hidden_phase(self):
        self.request(self.route())
        turn = self.begin()
        self.emit("item/started", turn, item={"id": "a", "type": "agentMessage", "text": "Visible"})
        baseline = self.request(self.route())[1]
        self.emit("turn/completed", turn, turn={"id": turn, "status": "completed", "items": [
            {"id": "a", "type": "agentMessage", "phase": "analysis", "text": "HIDDEN_SENTINEL"}]})
        self.assertEqual(self.request(self.route())[1]["turns"][-1]["messages"], [])
        records = self.sessions.public_output.events_after(self.thread, baseline["cursor"], timeout=0)
        self.assertEqual(records[0]["type"], "reset")
        self.assertNotIn("SENTINEL", json.dumps(records))

    def test_snapshot_uses_recent_local_window_and_never_provider_or_full_read(self):
        with patch.object(self.sessions.store.transcripts, "read_window", return_value={"turns": [
            {"id": "saved", "status": "completed", "items": [
                {"id": "a", "type": "agentMessage", "text": "Public"},
                {"id": "private", "type": "reasoning", "text": "PRIVATE_SENTINEL"}]}], "earlierTurns": 200}) as read, \
                patch.object(self.sessions.rpc, "request", side_effect=AssertionError("Provider access")), \
                patch.object(self.sessions, "read", side_effect=AssertionError("Full snapshot access")):
            with self.sessions.lock:
                self.sessions.histories.pop(self.thread, None)
                snapshot = self.sessions.public_output.snapshot(self.thread)
            raw = json.dumps(snapshot).encode()
            read.assert_called_once_with(self.thread, limit=10)
            self.assertTrue(snapshot["truncated"])
            self.assertNotIn(b"SENTINEL", raw)

    def test_untracked_traffic_never_admits_condition_and_first_snapshot_seeds_latest_text(self):
        class ForbiddenCondition:
            def __enter__(self):
                raise AssertionError("Untracked traffic admitted the public condition")
            def notify_all(self):
                raise AssertionError("Untracked traffic notified the public condition")
        for tracked in (False, True):
            with self.subTest(tracked=tracked):
                if tracked:
                    self.sessions.public_output.snapshot(self.thread)
                other = self.create()
                with patch.object(self.sessions.public_output, "changed", ForbiddenCondition()):
                    turn = self.begin(other)
                    self.emit("item/started", turn, thread=other,
                              item={"id": "answer", "type": "agentMessage", "text": "Latest"})
                    self.emit("item/agentMessage/delta", turn, thread=other, itemId="answer", delta=" public prose")
                snapshot = self.sessions.public_output.snapshot(other)
                self.assertEqual(snapshot["turns"][-1]["messages"][0]["text"], "Latest public prose")
                self.assertEqual(self.sessions.public_output.events_after(other, snapshot["cursor"], timeout=0), [])

    def test_exact_thread_phase_and_error_boundaries(self):
        for route in ("/api/browser/sessions//public-output", "/api/browser/sessions/*/public-output",
                      "/api/browser/public-output", self.route() + "/events?after=-1",
                      self.route() + "/events?after=1&after=2", self.route() + "/events",
                      self.route() + "?thread=*"):
            with self.subTest(route=route):
                self.assertIn(self.request(route)[0], {400, 404})
        self.request(self.route())
        turn = self.begin()
        self.emit("item/completed", turn, item={"id": "hidden", "type": "agentMessage", "phase": "analysis", "text": "PHASE_SENTINEL"})
        self.emit("turn/completed", turn, turn={"id": turn, "status": "failed", "error": {"message": "FAILURE_SENTINEL"}})
        self.assertNotIn(b"SENTINEL", self.request(self.route())[2])
        from agent_coord.store import CoordinationError
        with patch.object(self.sessions, "_record", side_effect=CoordinationError("RAW_ERROR_SENTINEL")):
            self.assertNotIn(b"SENTINEL", self.request(self.route())[2])


if __name__ == "__main__":
    unittest.main()
