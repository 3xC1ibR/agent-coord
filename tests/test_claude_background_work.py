"""Background tasks inside a Claude Code process: kept while live, reported once when lost."""
from __future__ import annotations

import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from test_browser_providers import BrowserSessions, CoordinationStore, FakeCodex, claude_factory
from test_coordinator_projection import ProjectionCodex, TransportClient
from agent_coord import claude_background
from agent_coord.claude_code import ClaudeConnection
from agent_coord.coordinator_projection import CoordinatorProjection, pack, unpack
from agent_coord.desktop_runtime import busy_reasons

COMMAND = {"task_id": "b9fjb5l6z", "run_id": "r1", "task_type": "local_bash", "start_time": 1,
           "description": "Wait for the GPU rooms, embed them and copy results home"}
SUBAGENTS = [{"task_id": identity, "run_id": "r" + identity, "task_type": "local_agent", "subagent_type": "general-purpose",
              "description": "Lesson page candidate: " + name, "start_time": 1}
             for identity, name in (("a1fdd420ed4480cb3", "ia-layout"), ("a5f2662bb05a2533d", "controls-ergonomics"),
                                    ("af07f4607248e6cc4", "reference-rethink"))]


def live(*tasks):
    return {"type": "system", "subtype": "background_tasks_changed", "tasks": list(tasks)}


def settled(task, status):
    """The frames Claude Code emits when a background task leaves the live set."""
    return [{"type": "system", "subtype": "task_notification", "task_id": task["task_id"], "status": status, "summary": "x"},
            {"type": "system", "subtype": "task_updated", "task_id": task["task_id"],
             "patch": {"status": "killed" if status == "stopped" else status}}]


class ClaudeBackgroundWorkTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.sessions = self.make_sessions()

    def make_sessions(self):
        sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex, claude_factory=claude_factory)
        self.addCleanup(sessions.close)
        return sessions

    def start(self, *tasks):
        """A conversation that starts background tasks and ends its turn to wait for them."""
        thread = self.sessions.create({"client": "claude"})["session"]["thread_id"]
        self.sessions.send(thread, {"message": "Do the work in the background"})
        self.emit(thread, live(*tasks))
        self.finish(thread)
        return thread

    def emit(self, thread, *messages):
        for message in messages:
            self.sessions.claude.connections[thread].callback(message)
        self.assertTrue(self.sessions.claude.persistence.flush())

    def finish(self, thread):
        prompt = self.sessions.claude.connections[thread].writes[-1]["uuid"]
        self.emit(thread, {"type": "result", "subtype": "success", "user_message_uuids": [prompt]})
        self.assertTrue(self.sessions.persistence.flush())

    def exit_process(self, thread, *messages):
        """The process ends without Ribbon Field closing it."""
        self.emit(thread, *messages)
        connection = self.sessions.claude.connections[thread]
        with patch.object(connection, "poll", return_value=1, create=True):
            connection.callback({"type": "disconnected", "error": ""})
        connection.poll = lambda: 1
        self.assertTrue(self.sessions.claude.persistence.flush())

    def report(self, sessions=None):
        (sessions or self.sessions).claude.report_lost_background_work()
        with self.store.reading(), self.store._connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT * FROM messages WHERE thread_id LIKE 'event:background-work:%' ORDER BY id")]

    def lost(self, messages):
        self.assertEqual(len(messages), 1, messages)
        event = json.loads(messages[0]["body"])
        self.assertEqual(event["event"], "background_work_lost")
        return [task["task_id"] for task in event["tasks"]]

    def release_all(self):
        with self.sessions.lock:
            for thread in self.sessions.last_used:
                self.sessions.last_used[thread] = 0.0
        with patch("agent_coord.codex_app_server.releasable",
                   lambda residents, now: [r.thread_id for r in residents if not r.busy]):
            return self.sessions.release_idle_conversations(now=10_000.0)

    def test_idle_release_keeps_the_process_of_a_background_command_until_it_ends(self):
        # Thread 79279d3d, December 24: the sweep closed the process 61 seconds after its turn.
        thread = self.start(COMMAND)
        connection = self.sessions.claude.connections[thread]
        self.assertEqual(self.release_all(), [])
        self.assertFalse(self.sessions.claude.release(thread))
        self.assertFalse(connection.closed)
        self.assertEqual(self.report(), [], "live work is not lost")
        self.emit(thread, *settled(COMMAND, "completed"), live())
        self.assertEqual(self.release_all(), [thread])
        self.assertTrue(connection.closed)
        self.assertEqual(self.report(), [], "finished work is not lost")

    def test_idle_release_keeps_the_process_of_background_subagents(self):
        # Thread a370f26b, December 24: the sweep closed the process 18 minutes after its turn.
        thread = self.start(*SUBAGENTS)
        self.assertEqual(self.release_all(), [])
        self.emit(thread, *settled(SUBAGENTS[0], "completed"), live(*SUBAGENTS[1:]))
        self.assertEqual(self.release_all(), [], "two subagents still run")
        self.assertIn("Claude background tasks", busy_reasons(self.sessions))

    def test_lost_subagents_wake_the_conversation_once_and_are_named(self):
        thread = self.start(*SUBAGENTS)
        self.exit_process(thread)
        messages = self.report()
        self.assertEqual(self.lost(messages), [task["task_id"] for task in SUBAGENTS])
        self.assertEqual((messages[0]["recipient_session_id"], messages[0]["classification"], messages[0]["reply_required"]),
                         (thread, "action_required", 0))
        for task in SUBAGENTS:
            self.assertIn(task["description"], messages[0]["body"])
        before = len(self.sessions.read(thread)["thread"]["turns"])
        for _ in range(3):
            self.report()
            self.sessions.inbox_wake.process_once()
        turns = self.sessions.read(thread)["thread"]["turns"]
        self.assertEqual(len(turns), before + 1)
        self.assertIn("background_work_lost", turns[-1]["items"][0]["content"][0]["text"])
        self.finish(thread)
        self.report()
        self.sessions.inbox_wake.process_once()
        self.assertEqual(len(self.sessions.read(thread)["thread"]["turns"]), before + 1)
        self.assertEqual(len(self.report()), 1)

    def test_tasks_a_signalled_process_reports_as_stopped_are_lost(self):
        # Claude Code stops its commands and reports them before it exits on SIGTERM.
        thread = self.start(COMMAND, SUBAGENTS[0])
        self.exit_process(thread, *settled(COMMAND, "stopped"), live(SUBAGENTS[0]))
        self.assertEqual(sorted(self.lost(self.report())), sorted([COMMAND["task_id"], SUBAGENTS[0]["task_id"]]))

    def test_a_task_stopped_earlier_or_kept_by_claude_code_itself_is_not_lost(self):
        thread = self.start(COMMAND, SUBAGENTS[0], {**SUBAGENTS[1], "ambient": True})
        self.emit(thread, *settled(COMMAND, "stopped"), live(SUBAGENTS[0]))
        later = time.time() + claude_background.EXIT_STOP_SECONDS + 1
        with patch("agent_coord.claude_code.time.time", return_value=later):
            self.exit_process(thread)
        self.assertEqual(self.lost(self.report()), [SUBAGENTS[0]["task_id"]])

    def test_a_settings_change_that_replaces_the_process_reports_its_tasks(self):
        thread = self.start(COMMAND)
        self.sessions.update(thread, {"model": "sonnet"})
        self.sessions.send(thread, {"message": "Continue with the other model"})
        self.emit(thread, live(SUBAGENTS[0]))
        self.assertEqual(self.lost(self.report()), [COMMAND["task_id"]], "the new process keeps its own task")

    def test_a_restart_reports_saved_tasks_once(self):
        self.start(COMMAND)
        self.sessions.close()
        restarted = self.make_sessions()
        self.assertEqual(self.lost(self.report(restarted)), [COMMAND["task_id"]])
        self.assertEqual(len(self.report(restarted)), 1)

    def test_a_save_that_lands_after_the_report_does_not_repeat_it(self):
        thread = self.start(COMMAND)
        channel = self.sessions.claude.background[thread]["channel"]
        self.exit_process(thread)
        self.assertEqual(len(self.report()), 1)
        claude_background.save(self.store, thread, channel, {"b": COMMAND})
        self.assertEqual(len(self.report()), 1)

    def test_a_coordinator_that_has_not_attached_does_not_report_transported_processes(self):
        thread = self.start(COMMAND)
        channel = self.sessions.claude.background[thread]["channel"]
        with self.store._connection() as db:
            db.execute("CREATE TABLE coordinator_channels (channel TEXT, closed INTEGER)")
            db.execute("INSERT INTO coordinator_channels VALUES (?, 0)", (channel,))
        self.assertEqual(claude_background.report_lost(self.store, {}), [])
        with self.store._connection() as db:
            db.execute("UPDATE coordinator_channels SET closed = 1")
        self.assertEqual(len(claude_background.report_lost(self.store, {})), 1)

    def test_work_the_user_ended_is_not_continued(self):
        closed, stopped = self.start(COMMAND), self.start(SUBAGENTS[0])
        self.sessions.claude.request("thread/archive", {"threadId": closed})
        self.assertTrue(self.sessions.claude.persistence.flush())
        self.assertEqual(self.report(), [])
        self.sessions.send(stopped, {"message": "More work"})
        self.sessions.interrupt(stopped)
        self.assertTrue(self.sessions.persistence.flush())
        self.assertEqual(self.lost(self.report()), [SUBAGENTS[0]["task_id"]])
        self.sessions.inbox_wake.process_once()
        self.assertNotIn(stopped, self.sessions.active, "Stop keeps the message for the user's next instruction")
        claude_background.save(self.store, stopped, "other", {"b": COMMAND})
        claude_background.forget(self.store)
        self.assertEqual(len(self.report()), 1)


class ClaudeBackgroundHandoverTests(unittest.TestCase):
    """A coordinator replacement keeps the processes, their tasks and the record of both."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = CoordinationStore(Path(temporary.name) / "state.sqlite3")
        self.sessions = BrowserSessions(self.store, temporary.name, rpc_factory=ProjectionCodex, claude_factory=claude_factory)
        self.addCleanup(self.sessions.close)
        self.thread = self.sessions.create({"client": "claude"})["session"]["thread_id"]
        self.assertTrue(self.sessions.persistence.flush())
        self.projection = CoordinatorProjection(self.sessions, TransportClient())
        self.sessions.projection = self.store.provider_projection = self.projection
        self.channel = "claude:" + self.thread + ":1"
        claude = self.sessions.claude
        claude.background.clear()
        claude.connections[self.thread] = ClaudeConnection.attach(
            self.store, lambda message: claude._message(self.thread, message), self.thread, self.channel, 99)
        self.sequence = 0

    def project(self, stream, message=None):
        self.sequence += 1
        self.projection.project({"sequence": self.sequence, "channel": self.channel, "stream": stream,
                                 "data": json.dumps(message) if message else ""})

    def saved(self):
        with self.store.reading(), self.store._connection() as db:
            return [json.loads(row[0]) for row in db.execute("SELECT tasks_json FROM claude_background_work")]

    def test_a_process_attached_without_a_record_is_kept_until_it_reports_its_tasks(self):
        # The first update to this version attaches processes whose tasks nobody recorded.
        self.assertFalse(self.sessions.claude.release(self.thread))
        self.project("stdout", settled(COMMAND, "completed")[0])
        self.assertFalse(self.sessions.claude.release(self.thread), "one ended task does not describe the others")
        self.project("stdout", live())
        self.assertFalse(self.sessions.claude.background_active(self.thread))

    def test_tasks_survive_a_handover_and_an_exit_is_reported_after_it(self):
        self.project("stdout", live(*SUBAGENTS))
        self.assertEqual([task["task_id"] for task in self.saved()[0]], [task["task_id"] for task in SUBAGENTS])
        state = unpack(json.loads(json.dumps(pack(self.projection.state(durable=True)))))
        self.sessions.claude.background = {}
        self.projection.restore(copy.deepcopy(state))
        self.assertTrue(self.sessions.claude.background_active(self.thread))
        self.assertEqual(self.sessions.claude.report_lost_background_work(), [])
        self.project("eof")
        self.assertFalse(self.sessions.claude.background_active(self.thread))
        self.assertEqual(len(self.sessions.claude.report_lost_background_work()), 1)
        self.assertEqual(self.sessions.claude.report_lost_background_work(), [])

    def test_a_projection_saved_by_the_previous_version_restores(self):
        state = self.projection.state(durable=True)
        del state["claude"]["background"]
        self.projection.restore(state)
        self.assertTrue(self.sessions.claude.background_active(self.thread))

    def test_a_failed_event_restores_the_record_with_its_row(self):
        self.project("stdout", live(COMMAND))
        with patch.object(self.projection, "_save", side_effect=RuntimeError("disk")), self.assertRaises(RuntimeError):
            self.project("stdout", live())
        self.assertTrue(self.sessions.claude.background_active(self.thread))
        self.assertEqual(len(self.saved()), 1)


if __name__ == "__main__":
    unittest.main()
