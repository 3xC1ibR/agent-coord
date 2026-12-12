from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_codex_app_server
from agent_coord import native_subagent_index
from agent_coord.agent_tree import agent_tree
from agent_coord.native_subagent_index import NativeSubagentIndex, spawns_subagent, thread_identity
from agent_coord.store import CoordinationError


def subagent(native_id, parent, *, provider="codex", running=False, exited=False, task="Survey the parsers.\nReport findings.",
             name="Faraday", role="explorer", created_at=1000.0, updated_at=1100.0, transcript_path="/provider/transcript.jsonl"):
    return SimpleNamespace(provider=provider, native_id=native_id, parent_native_id=parent, name=name, role=role, task=task,
                           cwd=None, model=None, transcript_path=transcript_path, created_at=created_at,
                           updated_at=updated_at, running=running, exited=exited)


class ProviderFiles:
    """The provider stores, as the readers module presents them."""

    def __init__(self):
        self.codex: list = []
        self.claude: dict[str, list] = {}
        self.antigravity: list = []
        self.transcripts: dict[str, dict | Exception] = {}

    def codex_subagents(self, parent_native_ids=None, *, now=None):
        return [item for item in self.codex if parent_native_ids is None or item.parent_native_id in parent_native_ids]

    def codex_subagent(self, native_id, *, now=None):
        return next((item for item in self.codex if item.native_id == native_id), None)

    def claude_subagents(self, parent_native_id, *, now=None):
        return list(self.claude.get(parent_native_id, []))

    def antigravity_subagents(self, parent_native_ids, *, now=None):
        return [item for item in self.antigravity if item.parent_native_id in parent_native_ids]

    def read_transcript(self, provider, transcript_path, *, thread_id):
        result = self.transcripts[transcript_path]
        if isinstance(result, Exception):
            raise result
        return {"id": thread_id, "turns": result}


class NativeSubagentIndexTests(unittest.TestCase):
    setUp_sessions = test_codex_app_server.BrowserSessionTests.setUp
    create = test_codex_app_server.BrowserSessionTests.create

    def setUp(self):
        self.setUp_sessions()
        self.files = ProviderFiles()
        patcher = patch.object(native_subagent_index, "readers", self.files)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.index = self.sessions.native_subagents

    def settle(self, thread_id):
        """Wait for a provider event to be applied and for the reading it requested."""
        self.assertTrue(self.sessions.persistence.flush(timeout=5, key=thread_id))
        self.sessions.external_history_reader.submit(lambda: None).result(timeout=5)

    def attention(self, thread_id):
        return self.store.threads.get(thread_id)["attention"]

    def test_subagents_stand_beneath_the_thread_that_spawned_them(self):
        parent = self.create()
        self.files.codex = [subagent("working-child", parent, running=True), subagent("finished-child", parent)]
        result = self.index.synchronize([parent])
        self.assertEqual(result, {"recorded": 2, "changed": 2})
        working, finished = self.sessions.work_thread("working-child"), self.sessions.work_thread("finished-child")
        for thread in (working, finished):
            self.assertEqual(thread["supervisor_thread_id"], parent)
            self.assertFalse(thread["browser_session"])
            self.assertEqual(thread["native_subagent"]["parent_thread_id"], parent)
            self.assertEqual(thread["native_subagent"]["role"], "explorer")
            self.assertEqual(thread["title"], "Faraday")
            # Codex records the parent's first message for a subagent, never the subagent's task.
            self.assertEqual(thread["original_request"], "")
            self.assertTrue(thread["can_read_history"])
            self.assertFalse(thread["can_resume"])
            self.assertFalse(thread["can_fork"])
        # A working subagent is open and shown as working; a finished one is closed.
        self.assertEqual((working["attention"], working["status"], working["response_state"]), ("now", "running", "working"))
        self.assertEqual(working["native_subagent"]["state"], "working")
        self.assertEqual(finished["attention"], "archived")
        self.assertNotEqual(finished["status"], "running")
        # A second reading of unchanged provider files changes nothing.
        self.assertEqual(self.index.synchronize([parent]), {"recorded": 2, "changed": 0})
        # Further activity is recorded without announcing a change of the inventory.
        self.files.codex[0] = subagent("working-child", parent, running=True, updated_at=1200.0)
        self.assertEqual(self.index.synchronize([parent]), {"recorded": 2, "changed": 0})
        self.assertEqual(self.index.record("working-child")["updated_at"], 1200.0)
        self.files.codex.append(subagent("unnamed-child", parent, name=""))
        self.index.synchronize([parent])
        self.assertEqual(self.sessions.work_thread("unnamed-child")["title"], "explorer")

    def test_closed_subagents_are_reached_through_the_family_and_never_the_overview(self):
        parent = self.create()
        self.files.codex = [subagent("working-child", parent, running=True), subagent("finished-child", parent),
                            subagent("nested-child", "finished-child")]
        self.index.synchronize([parent])
        listed = {thread["thread_id"]: thread for thread in self.sessions.list_work_threads()}
        self.assertEqual(set(listed), {parent, "working-child"})
        self.assertEqual(listed["working-child"]["supervisor_thread_id"], parent)
        self.assertEqual(self.sessions.list_work_threads(archived=True), [])
        family = agent_tree(self.sessions, parent)
        cards = {card["thread_id"]: card for card in family["data"]}
        self.assertEqual(set(cards), {parent, "working-child", "finished-child", "nested-child"})
        self.assertEqual(cards["working-child"]["agent_parent_id"], parent)
        self.assertEqual(cards["nested-child"]["agent_parent_id"], "finished-child")
        self.assertEqual(cards["finished-child"]["native_subagent"]["state"], "finished")
        # The open family counts its closed subagents, as it counts closed app agents.
        partial = agent_tree(self.sessions, parent, include_closed=False)
        self.assertEqual({card["thread_id"] for card in partial["data"]}, {parent, "working-child"})
        self.assertEqual((partial["partial_closed"], partial["closed_browser_count"]), (True, 2))

    def test_a_codex_subagent_that_registers_itself_is_placed_beneath_its_parent(self):
        parent = self.create()
        self.files.codex = [subagent("registered-child", parent, running=True)]
        # The subagent inherits the coordination environment and registers under its own thread.
        self.store.register(session_id="registered-child", client="codex", cwd=str(self.root))
        thread = self.sessions.work_thread("registered-child")
        self.assertEqual(thread["supervisor_thread_id"], parent)
        self.assertEqual(thread["native_subagent"]["state"], "working")
        self.assertEqual(self.index.record("registered-child")["parent_thread_id"], parent)
        # An ordinary Codex session, and one whose parent is unknown here, stay where they are.
        self.files.codex.append(subagent("foreign-child", "unknown-parent"))
        for identity in ("ordinary", "foreign-child"):
            self.store.register(session_id=identity, client="codex", cwd=str(self.root))
            self.assertIsNone(self.sessions.work_thread(identity)["native_subagent"])

    def test_a_registered_subagent_found_later_leaves_the_top_level(self):
        parent = self.create()
        # Registered before the provider recorded the spawn: an empty top-level thread.
        self.store.register(session_id="stranded-child", client="codex", cwd=str(self.root))
        self.assertIn("stranded-child", {thread["thread_id"] for thread in self.sessions.list_work_threads()})
        self.files.codex = [subagent("stranded-child", parent, updated_at=1.0)]
        self.index.synchronize()
        self.assertEqual(self.attention("stranded-child"), "archived")
        self.assertEqual(self.sessions.work_thread("stranded-child")["supervisor_thread_id"], parent)
        self.assertNotIn("stranded-child", {thread["thread_id"] for thread in self.sessions.list_work_threads()})
        self.assertNotIn("stranded-child", {thread["thread_id"] for thread in self.sessions.list_work_threads(archived=True)})

    def test_lifecycle_follows_the_subagent_and_its_parent(self):
        parent = self.create()
        self.files.codex = [subagent("child", parent, running=True)]
        # The subagent registers itself and declares work, as a Codex subagent can.
        self.store.register(session_id="child", client="codex", cwd=str(self.root))
        self.store.begin_work(session_id="child", scopes=["src"], activity="implementing")
        self.assertEqual(self.attention("child"), "now")
        self.assertEqual(self.sessions.work_thread("child")["supervisor_thread_id"], parent)
        # The subagent finishes: closed, and still known to its provider.
        self.files.codex = [subagent("child", parent)]
        self.index.synchronize([parent])
        self.assertEqual(self.attention("child"), "archived")
        self.assertIsNone(self.store.get_session("child")["ended_at"])
        # The parent sends it more work: open again.
        self.files.codex = [subagent("child", parent, running=True)]
        self.index.synchronize([parent])
        self.assertEqual(self.attention("child"), "now")
        # The provider closes it: its session ends and its declaration is released.
        self.files.codex = [subagent("child", parent, exited=True)]
        self.index.synchronize([parent])
        self.assertEqual(self.attention("child"), "archived")
        session = self.store.get_session("child")
        self.assertIsNotNone(session["ended_at"])
        self.assertEqual(session["write_scope"], [])

    def test_a_recorded_subagent_is_never_a_session_that_others_declare_work_against(self):
        parent = self.create()
        self.files.codex = [subagent("child", parent, running=True, updated_at=self.store.clock())]
        self.index.synchronize([parent])
        self.assertEqual(self.sessions.work_thread("child")["status"], "running")
        self.assertIsNotNone(self.store.get_session("child")["ended_at"])
        with self.store._connection() as db:
            live = {row["session_id"] for row in self.store._live_rows(db, str(self.root))}
        self.assertNotIn("child", live)
        # Registration by the subagent itself makes it a live session, still beneath its parent.
        self.store.register(session_id="child", client="codex", cwd=str(self.root))
        self.assertIsNone(self.store.get_session("child")["ended_at"])
        self.assertEqual(self.sessions.work_thread("child")["supervisor_thread_id"], parent)

    def test_closing_a_parent_closes_its_working_subagents_without_stopping_a_process(self):
        parent = self.create()
        self.files.codex = [subagent("child", parent, running=True), subagent("grandchild", "child", running=True)]
        self.index.synchronize([parent])
        self.assertEqual(self.attention("grandchild"), "now")
        calls = len(self.sessions.rpc.calls)
        self.sessions.close_work_thread(parent)
        self.assertEqual([self.attention(identity) for identity in ("child", "grandchild")], ["archived", "archived"])
        # Closing a subagent alone never addresses its provider.
        other = self.create()
        self.files.codex = [subagent("lone-child", other, running=True)]
        self.index.synchronize([other])
        calls = len(self.sessions.rpc.calls)
        closed = self.sessions.close_work_thread("lone-child")
        self.assertEqual(closed["attention"], "archived")
        self.assertEqual(len(self.sessions.rpc.calls), calls)

    def test_a_user_reopened_subagent_stays_open_until_it_changes_again(self):
        parent = self.create()
        self.files.codex = [subagent("child", parent)]
        self.index.synchronize([parent])
        self.store.threads.update("child", attention="now")
        self.index.synchronize([parent])
        self.assertEqual(self.attention("child"), "now")

    def test_opening_a_subagent_shows_the_provider_transcript(self):
        parent = self.create()
        self.files.codex = [subagent("child", parent)]
        self.index.synchronize([parent])
        turns = [{"id": "turn-1", "status": "completed", "items": [
            {"type": "userMessage", "id": "item-1", "content": [{"type": "text", "text": "Survey the parsers."}]},
            {"type": "agentMessage", "id": "item-2", "text": "Three parsers accept malformed input."}]}]
        self.files.transcripts["/provider/transcript.jsonl"] = turns
        calls = len(self.sessions.rpc.calls)
        opened = self.sessions.open_conversation("child")
        self.assertEqual(opened["work_thread"]["native_subagent"]["state"], "finished")
        self.assertFalse(opened["thread"]["historyUnavailable"])
        self.assertEqual([item["type"] for item in opened["thread"]["turns"][0]["items"]], ["userMessage", "agentMessage"])
        self.assertEqual(opened["thread"]["turns"][0]["items"][1]["text"], "Three parsers accept malformed input.")
        self.assertFalse(opened["running"])
        # The transcript comes from the provider's file, never from a provider request.
        self.assertEqual(len(self.sessions.rpc.calls), calls)
        self.files.transcripts["/provider/transcript.jsonl"] = CoordinationError("This subagent transcript is no longer available.")
        unavailable = self.sessions.open_conversation("child")
        self.assertEqual(unavailable["thread"]["historyError"], "This subagent transcript is no longer available.")
        self.assertEqual(unavailable["thread"]["turns"], [])

    def test_a_moved_codex_transcript_is_found_again(self):
        parent = self.create()
        self.files.codex = [subagent("child", parent, transcript_path="/provider/sessions/missing.jsonl")]
        self.index.synchronize([parent])
        # Codex moved the transcript when it archived the session.
        self.files.codex = [subagent("child", parent, transcript_path="/provider/archived_sessions/child.jsonl")]
        self.files.transcripts["/provider/archived_sessions/child.jsonl"] = []
        self.assertEqual(self.index.read_history("child"), {"id": "child", "turns": []})
        self.assertEqual(self.index.record("child")["transcript_path"], "/provider/archived_sessions/child.jsonl")

    def test_claude_and_antigravity_subagents_receive_their_own_thread_identities(self):
        claude = "claude-parent"
        self.store.register(session_id=claude, client="claude", cwd=str(self.root))
        antigravity = "antigravity-parent"
        self.store.register(session_id=antigravity, client="antigravity", cwd=str(self.root))
        self.files.claude[claude] = [subagent("a1b2", claude, provider="claude", running=True)]
        self.files.antigravity = [subagent("0f0f", antigravity, provider="antigravity")]
        self.index.synchronize([claude, antigravity])
        first, second = thread_identity("claude", claude, "a1b2"), thread_identity("antigravity", antigravity, "0f0f")
        self.assertEqual((first, second), ("claude-subagent-claude-parent-a1b2", "antigravity-subagent-0f0f"))
        self.assertEqual(self.sessions.work_thread(first)["supervisor_thread_id"], claude)
        self.assertEqual(self.sessions.work_thread(first)["client"], "claude")
        # The task the parent gave is the subagent's request.
        self.assertEqual(self.sessions.work_thread(first)["original_request"], "Survey the parsers.\nReport findings.")
        self.files.claude[claude].append(subagent("c3d4", claude, provider="claude", name="", task="\n  Compare the two schedulers.  \nThen report."))
        self.index.synchronize([claude])
        self.assertEqual(self.sessions.work_thread(thread_identity("claude", claude, "c3d4"))["title"], "Compare the two schedulers.")
        self.assertEqual(self.sessions.work_thread(second)["supervisor_thread_id"], antigravity)
        self.assertEqual(self.attention(second), "archived")

    def test_an_unreadable_provider_store_leaves_the_index_unchanged(self):
        parent = self.create()
        self.files.codex = [subagent("child", parent, running=True)]
        self.index.synchronize([parent])
        with patch.object(self.files, "codex_subagents", side_effect=OSError("unreadable")), self.assertLogs(level="WARNING"):
            self.assertEqual(self.index.synchronize([parent]), {"recorded": 0, "changed": 0})
        self.assertEqual(self.attention("child"), "now")

    def test_provider_events_record_the_family_and_announce_the_change(self):
        parent = self.create()
        with patch.object(self.sessions, "_publish", wraps=self.sessions._publish) as publish:
            self.sessions._event({"method": "turn/started", "params": {"threadId": parent,
                                  "turn": {"id": "turn", "status": "inProgress", "items": []}}})
            # The parent calls its provider's spawning tool.
            self.files.codex = [subagent("child", parent, running=True)]
            self.sessions._event({"method": "item/started", "params": {"threadId": parent, "turnId": "turn",
                                  "item": {"type": "collabAgentToolCall", "id": "call"}}})
            self.settle(parent)
            self.assertEqual(self.attention("child"), "now")
            announced = [call.args for call in publish.call_args_list if call.args[0] == "browser/changed"]
            self.assertIn(("browser/changed", {"threadId": parent}), announced)
            # The turn ends within the interval that repeated requests share: its end is read at once.
            self.files.codex = [subagent("child", parent)]
            self.sessions._event({"method": "turn/completed", "params": {"threadId": parent,
                                  "turn": {"id": "turn", "status": "completed", "items": []}}})
            self.settle(parent)
            self.assertEqual(self.attention("child"), "archived")

    def test_spawning_tool_calls_are_recognized(self):
        self.assertTrue(spawns_subagent({"type": "collabAgentToolCall"}))
        self.assertTrue(spawns_subagent({"type": "toolCall", "tool": "Task"}))
        self.assertTrue(spawns_subagent({"type": "toolCall", "name": "invoke_subagent"}))
        self.assertFalse(spawns_subagent({"type": "toolCall", "tool": "Read"}))
        self.assertFalse(spawns_subagent("spawn_agent"))


if __name__ == "__main__":
    unittest.main()
