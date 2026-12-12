import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

import contextlib
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

from agent_coord import native_subagents
from agent_coord.native_subagents import (
    NativeSubagent, RUNNING_SECONDS, antigravity_subagents, claude_subagents, codex_subagent,
    codex_subagents, read_transcript,
)
from agent_coord.store import CoordinationError

NOW = 1_800_000_000.0
PARENT = "11111111-1111-4111-8111-111111111111"
OTHER_PARENT = "22222222-2222-4222-8222-222222222222"
CHILD_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
CHILD_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
CHILD_C = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
CHILD_D = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
GUARDIAN = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"

THREAD_COLUMNS = (
    "id", "rollout_path", "created_at", "updated_at", "source", "cwd", "title", "archived", "archived_at",
    "first_user_message", "agent_nickname", "agent_role", "agent_path", "model", "reasoning_effort",
    "created_at_ms", "updated_at_ms", "thread_source")


def write_lines(path, records, *, modified=None, partial=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as stream:
        for record in records:
            stream.write(json.dumps(record).encode() + b"\n")
        if partial is not None:
            stream.write(partial)
    if modified is not None:
        os.utime(path, (modified, modified))
    return str(path)


def append_lines(path, records):
    with open(path, "ab") as stream:
        for record in records:
            stream.write(json.dumps(record).encode() + b"\n")


def spawn_source(parent, path="/root/report_reader", nickname="Poincare", role=None):
    return json.dumps({"subagent": {"thread_spawn": {
        "parent_thread_id": parent, "depth": 1, "agent_path": path, "agent_nickname": nickname, "agent_role": role}}})


def item_types(turn):
    return [item["type"] for item in turn["items"]]


def identifiers(conversation):
    return [(turn["id"], [item["id"] for item in turn["items"]]) for turn in conversation["turns"]]


class CodexStore:
    """A synthetic Codex home with a state database and rollout files."""

    def __init__(self, home, *, columns=THREAD_COLUMNS, edges=True):
        self.home = Path(home)
        self.columns = columns
        self.database = self.home / "state_5.sqlite"
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            connection.execute(f"CREATE TABLE threads ({', '.join(columns)})")
            if edges:
                connection.execute(
                    "CREATE TABLE thread_spawn_edges (parent_thread_id TEXT, child_thread_id TEXT PRIMARY KEY, status TEXT)")
            connection.commit()

    def rollout(self, identifier, *, folder="sessions/2026/12/12", records=(), modified=NOW, suffix=".jsonl"):
        path = self.home / folder / f"rollout-2026-12-12T05-48-35-{identifier}{suffix}"
        return write_lines(path, records, modified=modified)

    def thread(self, identifier, **values):
        values = {"id": identifier, **values}
        present = [column for column in self.columns if column in values]
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                f"INSERT INTO threads ({', '.join(present)}) VALUES ({', '.join('?' * len(present))})",
                [values[column] for column in present])
            connection.commit()

    def edge(self, parent, child):
        with contextlib.closing(sqlite3.connect(self.database)) as connection:
            connection.execute("INSERT INTO thread_spawn_edges VALUES (?, ?, 'open')", (parent, child))
            connection.commit()


def event(kind, **payload):
    return {"timestamp": "2026-12-12T11:48:36.000Z", "type": "event_msg", "payload": {"type": kind, **payload}}


def response(kind, timestamp="2026-12-12T11:48:37.000Z", **payload):
    return {"timestamp": timestamp, "type": "response_item", "payload": {"type": kind, **payload}}


def codex_user(text, kinds=None):
    payload = {"role": "user", "content": [{"type": "input_text", "text": text}]}
    if kinds is not None:
        payload["internal_chat_message_metadata_passthrough"] = {"content_item_kinds": kinds}
    return response("message", **payload)


def codex_assistant(text):
    return response("message", role="assistant", content=[{"type": "output_text", "text": text}])


class TemporaryDirectoryCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        native_subagents.reset_caches()
        self.addCleanup(native_subagents.reset_caches)


class CodexSubagentTests(TemporaryDirectoryCase):
    def setUp(self):
        super().setUp()
        self.store = CodexStore(self.directory)

    def child(self, identifier, parent, *, edge=True, source=True, records=(), modified=NOW, **values):
        path = self.store.rollout(identifier, records=records, modified=modified)
        values.setdefault("rollout_path", path)
        if source:
            values["source"] = spawn_source(parent) if source is True else source
        self.store.thread(identifier, **values)
        if edge:
            self.store.edge(parent, identifier)
        return path

    def test_lists_children_of_the_requested_parents_only(self):
        self.child(CHILD_A, PARENT, created_at=200, agent_nickname="Poincare", agent_path="/root/report_reader",
                   cwd="/work", model="gpt-6", first_user_message="Read the report.")
        self.child(CHILD_B, PARENT, created_at=100)
        self.child(CHILD_C, OTHER_PARENT, created_at=50)

        found = codex_subagents([PARENT], home=self.directory, now=NOW)

        self.assertEqual([subagent.native_id for subagent in found], [CHILD_B, CHILD_A])
        self.assertTrue(all(isinstance(subagent, NativeSubagent) for subagent in found))
        first = found[1]
        self.assertEqual(
            (first.provider, first.parent_native_id, first.name, first.role, first.task, first.cwd, first.model),
            ("codex", PARENT, "Poincare", "report_reader", "Read the report.", "/work", "gpt-6"))
        self.assertEqual(first.created_at, 200.0)
        self.assertFalse(first.exited)
        self.assertEqual({subagent.native_id for subagent in codex_subagents(None, home=self.directory, now=NOW)},
                         {CHILD_A, CHILD_B, CHILD_C})
        self.assertEqual(codex_subagents([], home=self.directory, now=NOW), [])
        self.assertEqual([subagent.native_id for subagent in codex_subagents(OTHER_PARENT, home=self.directory, now=NOW)],
                         [CHILD_C])

    def test_parent_is_taken_from_the_edge_table_and_from_source_alone(self):
        self.child(CHILD_A, PARENT, source=False)
        self.child(CHILD_B, PARENT, edge=False)
        # The edge table prevails when both name a parent.
        self.child(CHILD_C, PARENT, source=spawn_source(OTHER_PARENT))

        found = {subagent.native_id: subagent for subagent in codex_subagents([PARENT], home=self.directory, now=NOW)}

        self.assertEqual(set(found), {CHILD_A, CHILD_B, CHILD_C})
        self.assertEqual(found[CHILD_B].name, "Poincare")
        self.assertEqual(codex_subagents([OTHER_PARENT], home=self.directory, now=NOW), [])

    def test_guardian_rows_are_ignored(self):
        self.child(CHILD_A, PARENT)
        self.store.thread(GUARDIAN, source=json.dumps({"subagent": {"other": "guardian"}}), thread_source="subagent",
                          rollout_path=self.store.rollout(GUARDIAN))

        self.assertEqual([subagent.native_id for subagent in codex_subagents(None, home=self.directory, now=NOW)], [CHILD_A])
        self.assertIsNone(codex_subagent(GUARDIAN, home=self.directory, now=NOW))

    def test_database_without_optional_columns(self):
        home = self.directory / "older"
        home.mkdir()
        store = CodexStore(home, columns=("id", "rollout_path", "source", "created_at"))
        path = store.rollout(CHILD_A)
        store.thread(CHILD_A, rollout_path=path, source=spawn_source(PARENT, "/root/auditor", None), created_at=70)
        store.edge(PARENT, CHILD_A)

        (found,) = codex_subagents([PARENT], home=home, now=NOW)

        self.assertEqual((found.name, found.role, found.task, found.model, found.cwd), ("auditor", None, "", None, None))
        self.assertEqual((found.created_at, found.updated_at, found.transcript_path), (70.0, NOW, path))

    def test_database_without_the_edge_table(self):
        home = self.directory / "edgeless"
        home.mkdir()
        store = CodexStore(home, edges=False)
        store.thread(CHILD_A, rollout_path=store.rollout(CHILD_A), source=spawn_source(PARENT))

        self.assertEqual([subagent.native_id for subagent in codex_subagents([PARENT], home=home, now=NOW)], [CHILD_A])
        self.assertEqual(codex_subagent(CHILD_A, home=home, now=NOW).parent_native_id, PARENT)

    def test_stale_rollout_path_is_resolved_under_archived_sessions(self):
        stale = str(self.directory / "sessions/2026/12/12" / f"rollout-2026-12-12T05-48-35-{CHILD_A}.jsonl")
        archived = self.store.rollout(CHILD_A, folder="archived_sessions", records=[event("task_started")])
        self.store.thread(CHILD_A, rollout_path=stale, source=spawn_source(PARENT), archived=0)
        self.store.edge(PARENT, CHILD_A)
        # A transcript whose recorded name no longer exists is found by its identifier.
        nested = self.store.rollout(CHILD_B, folder="sessions/2026/11/01")
        self.store.thread(CHILD_B, rollout_path=str(self.directory / "elsewhere" / f"rollout-x-{CHILD_B}.jsonl"),
                          source=spawn_source(PARENT))
        self.store.edge(PARENT, CHILD_B)
        compressed = self.store.rollout(CHILD_C, folder="archived_sessions", suffix=".jsonl.zst")
        self.store.thread(CHILD_C, rollout_path=str(self.directory / "sessions" / f"rollout-y-{CHILD_C}.jsonl"),
                          source=spawn_source(PARENT))
        self.store.edge(PARENT, CHILD_C)
        self.store.thread(CHILD_D, rollout_path=str(self.directory / "sessions" / f"rollout-z-{CHILD_D}.jsonl"),
                          source=spawn_source(PARENT))
        self.store.edge(PARENT, CHILD_D)

        found = {subagent.native_id: subagent for subagent in codex_subagents([PARENT], home=self.directory, now=NOW)}

        self.assertEqual((found[CHILD_A].transcript_path, found[CHILD_A].exited, found[CHILD_A].running),
                         (archived, True, False))
        self.assertEqual((found[CHILD_B].transcript_path, found[CHILD_B].exited), (nested, False))
        self.assertEqual((found[CHILD_C].transcript_path, found[CHILD_C].exited, found[CHILD_C].running),
                         (compressed, True, False))
        self.assertEqual((found[CHILD_D].transcript_path, found[CHILD_D].exited, found[CHILD_D].updated_at),
                         (None, True, None))

    def test_archived_flag_marks_a_subagent_exited(self):
        self.child(CHILD_A, PARENT, archived=1, records=[event("task_started")])

        (found,) = codex_subagents([PARENT], home=self.directory, now=NOW)

        self.assertTrue(found.exited)
        self.assertFalse(found.running)

    def test_running_follows_the_last_turn_boundary_and_the_clock(self):
        started = [event("task_started", turn_id="t1"), codex_assistant("Working.")]
        self.child(CHILD_A, PARENT, records=started)
        self.child(CHILD_B, PARENT, records=[*started, event("task_complete", turn_id="t1")])
        self.child(CHILD_C, PARENT, records=[*started, event("turn_aborted", turn_id="t1"),
                                             event("task_started", turn_id="t2")])
        self.child(CHILD_D, PARENT, records=[{"type": "session_meta", "payload": {"id": CHILD_D}}])

        def running(now):
            return {subagent.native_id: subagent.running
                    for subagent in codex_subagents([PARENT], home=self.directory, now=now)}

        self.assertEqual(running(NOW + 5), {CHILD_A: True, CHILD_B: False, CHILD_C: True, CHILD_D: False})
        self.assertEqual(running(NOW + RUNNING_SECONDS + 1),
                         {CHILD_A: False, CHILD_B: False, CHILD_C: False, CHILD_D: False})

    def test_running_when_the_boundary_precedes_the_portion_read(self):
        filler = codex_assistant("x" * 4096)
        count = native_subagents.TAIL_BYTES // 4096 + 8
        self.child(CHILD_A, PARENT, records=[event("task_started"), *[filler] * count])
        self.child(CHILD_B, PARENT, records=[event("task_started"), *[filler] * count, event("task_complete")])

        found = {subagent.native_id: subagent.running
                 for subagent in codex_subagents([PARENT], home=self.directory, now=NOW)}

        self.assertEqual(found, {CHILD_A: True, CHILD_B: False})

    def test_task_falls_back_to_the_first_instruction_in_the_rollout(self):
        context = codex_user("<environment_context>\n<cwd>/work</cwd>", ["environments.environment_context"])
        self.child(CHILD_A, PARENT, first_user_message="", records=[
            response("message", role="developer", content=[{"type": "input_text", "text": "You are Codex."}]),
            context, codex_user("Summarize the report. " + "y" * 3000, ["user.text"])])
        self.child(CHILD_B, PARENT, first_user_message="  From the database.  ", records=[codex_user("From the rollout.")])
        self.child(CHILD_C, PARENT, records=[context, response("agent_message", author="/root", recipient="/root/x", content=[
            {"type": "input_text", "text": "Message Type: NEW_TASK\nTask name: /root/x\nSender: /root\nPayload:\n"},
            {"type": "encrypted_content", "encrypted_content": "gAAAAAB"}]), codex_user("A later message.")])

        found = {subagent.native_id: subagent.task for subagent in codex_subagents([PARENT], home=self.directory, now=NOW)}

        self.assertTrue(found[CHILD_A].startswith("Summarize the report. yyy"))
        self.assertEqual(len(found[CHILD_A]), 2000)
        self.assertEqual(found[CHILD_B], "From the database.")
        self.assertEqual(found[CHILD_C], "")

    def test_lookup_by_child_identifier(self):
        path = self.child(CHILD_A, PARENT, agent_nickname="Pascal", agent_role="reviewer", agent_path="/root/decision_reader",
                          created_at_ms=1_700_000_000_500, updated_at_ms=1_700_000_100_250, created_at=1, updated_at=2)

        found = codex_subagent(CHILD_A, home=self.directory, now=NOW)

        self.assertEqual((found.native_id, found.parent_native_id, found.name, found.role, found.transcript_path),
                         (CHILD_A, PARENT, "Pascal", "reviewer", path))
        self.assertEqual((found.created_at, found.updated_at), (1_700_000_000.5, 1_700_000_100.25))
        self.assertEqual(found, next(iter(codex_subagents([PARENT], home=self.directory, now=NOW))))
        self.assertIsNone(codex_subagent(PARENT, home=self.directory, now=NOW))
        self.assertIsNone(codex_subagent(CHILD_B, home=self.directory, now=NOW))
        self.assertIsNone(codex_subagent(None, home=self.directory, now=NOW))

    def test_missing_or_corrupt_database_yields_nothing(self):
        absent = self.directory / "absent"
        self.assertEqual(codex_subagents(None, home=absent, now=NOW), [])
        self.assertEqual(codex_subagents([PARENT], home=absent, now=NOW), [])
        self.assertIsNone(codex_subagent(CHILD_A, home=absent, now=NOW))
        corrupt = self.directory / "corrupt"
        corrupt.mkdir()
        (corrupt / "state_5.sqlite").write_bytes(b"not a database " * 400)
        self.assertEqual(codex_subagents(None, home=corrupt, now=NOW), [])
        self.assertIsNone(codex_subagent(CHILD_A, home=corrupt, now=NOW))

    def test_home_defaults_to_the_environment(self):
        self.child(CHILD_A, PARENT)
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(self.directory)}):
            self.assertEqual([subagent.native_id for subagent in codex_subagents([PARENT], now=NOW)], [CHILD_A])

    def test_database_is_opened_read_only_with_an_immutable_fallback(self):
        self.child(CHILD_A, PARENT)
        locations = []
        connect = sqlite3.connect

        def refusing_plain_read_only(location, *arguments, **options):
            locations.append((location, options.get("uri")))
            if "immutable=1" not in location:
                raise sqlite3.OperationalError("unable to open database file")
            return connect(location, *arguments, **options)

        with mock.patch.object(native_subagents.sqlite3, "connect", side_effect=refusing_plain_read_only):
            found = codex_subagents([PARENT], home=self.directory, now=NOW)

        self.assertEqual([subagent.native_id for subagent in found], [CHILD_A])
        self.assertEqual([location.rsplit("?", 1)[1] for location, _ in locations], ["mode=ro", "mode=ro&immutable=1"])
        self.assertTrue(all(location.startswith("file:") and uri is True for location, uri in locations))

        locations.clear()
        with mock.patch.object(native_subagents.sqlite3, "connect",
                               side_effect=lambda location, *a, **o: locations.append(location) or connect(location, *a, **o)):
            self.assertEqual(len(codex_subagents([PARENT], home=self.directory, now=NOW)), 1)
        self.assertEqual([location.rsplit("?", 1)[1] for location in locations], ["mode=ro"])

    def test_listing_does_not_modify_the_database(self):
        self.child(CHILD_A, PARENT)
        before = (self.store.database.read_bytes(), sorted(os.listdir(self.directory)))

        codex_subagents(None, home=self.directory, now=NOW)
        codex_subagent(CHILD_A, home=self.directory, now=NOW)

        self.assertEqual((self.store.database.read_bytes(), sorted(os.listdir(self.directory))), before)


class ClaudeSubagentTests(TemporaryDirectoryCase):
    def setUp(self):
        super().setUp()
        self.folder = self.directory / "projects" / "-work-project" / PARENT / "subagents"

    def transcript(self, agent, *, stop_reason="end_turn", modified=NOW, metadata=None, folder=None):
        folder = folder or self.folder
        path = write_lines(folder / f"agent-{agent}.jsonl", [
            {"type": "fork-context-ref", "agentId": agent},
            {"type": "user", "timestamp": "2026-10-31T17:25:48.595Z", "cwd": "/work/project", "agentId": agent,
             "isSidechain": True, "message": {"role": "user", "content": f"Review strand {agent}."}},
            {"type": "attachment", "timestamp": "2026-10-31T17:25:48.638Z"},
            {"type": "assistant", "timestamp": "2026-10-31T17:25:50.000Z", "message": {
                "role": "assistant", "model": "claude-opus-5-5", "stop_reason": stop_reason,
                "content": [{"type": "text", "text": "Done."}]}},
        ], modified=modified)
        if metadata is not None:
            (folder / f"agent-{agent}.meta.json").write_text(json.dumps(metadata))
        return path

    def test_lists_subagents_with_and_without_metadata(self):
        described = self.transcript("a1", metadata={"agentType": "general-purpose", "description": "Evidence review"})
        typed = self.transcript("b2", metadata={"agentType": "Explore"})
        bare = self.transcript("c3")
        (self.folder / "model-calls").mkdir()
        (self.folder / "agent-d4.meta.json").write_text("{not json")

        found = {subagent.native_id: subagent
                 for subagent in claude_subagents(PARENT, config_directory=self.directory, now=NOW + 1000)}

        self.assertEqual(set(found), {"a1", "b2", "c3", "d4"})
        first = found["a1"]
        self.assertEqual((first.provider, first.parent_native_id, first.name, first.role), ("claude", PARENT, "Evidence review", "general-purpose"))
        self.assertEqual((first.task, first.cwd, first.model, first.transcript_path),
                         ("Review strand a1.", "/work/project", "claude-opus-5-5", described))
        self.assertAlmostEqual(first.created_at, 1793467548.595, places=3)
        self.assertEqual((first.updated_at, first.running, first.exited), (NOW, False, False))
        self.assertEqual((found["b2"].name, found["b2"].role, found["b2"].transcript_path), ("Explore", "Explore", typed))
        self.assertEqual((found["c3"].name, found["c3"].role, found["c3"].transcript_path), ("", None, bare))
        # Metadata whose transcript is gone describes a subagent that has exited.
        self.assertEqual((found["d4"].transcript_path, found["d4"].exited, found["d4"].task), (None, True, ""))

    def test_fork_preamble_is_removed_from_the_task(self):
        write_lines(self.folder / "agent-f1.jsonl", [{"type": "user", "timestamp": "2026-10-31T17:25:48Z", "message": {
            "role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1", "content": "ok"},
                {"type": "text", "text": "<fork-boilerplate>\nYou are a worker fork.\n</fork-boilerplate>\n\nYour directive: audit S11."}]}}])

        (found,) = claude_subagents(PARENT, config_directory=self.directory, now=NOW)

        self.assertEqual(found.task, "Your directive: audit S11.")

    def test_running_requires_recent_activity_and_an_unfinished_turn(self):
        self.transcript("a1", stop_reason="tool_use")
        self.transcript("b2", stop_reason="end_turn")
        write_lines(self.folder / "agent-c3.jsonl", [{"type": "user", "message": {"role": "user", "content": "Begin."}}],
                    modified=NOW)

        def running(now):
            return {subagent.native_id: subagent.running
                    for subagent in claude_subagents(PARENT, config_directory=self.directory, now=now)}

        self.assertEqual(running(NOW + 60), {"a1": True, "b2": False, "c3": True})
        self.assertEqual(running(NOW + 121), {"a1": False, "b2": False, "c3": False})

    def test_symbolic_links_are_ignored(self):
        real = self.directory / "elsewhere" / "subagents"
        self.transcript("a1", folder=real)
        project = self.directory / "projects" / "-linked-project"
        project.mkdir(parents=True)
        os.symlink(real.parent, project / PARENT)
        linked_project = self.directory / "projects" / "-linked"
        os.symlink(self.directory / "elsewhere-project", linked_project)
        self.assertEqual(claude_subagents(PARENT, config_directory=self.directory, now=NOW), [])

        self.transcript("b2")
        os.symlink(real / "agent-a1.jsonl", self.folder / "agent-z9.jsonl")

        self.assertEqual([subagent.native_id for subagent in claude_subagents(PARENT, config_directory=self.directory, now=NOW)],
                         ["b2"])

    def test_invalid_identifier_or_missing_store_yields_nothing(self):
        self.transcript("a1")
        for identifier in ("../" + PARENT, "*", "", None, 7, PARENT + "/subagents"):
            self.assertEqual(claude_subagents(identifier, config_directory=self.directory, now=NOW), [])
        self.assertEqual(claude_subagents(PARENT, config_directory=self.directory / "absent", now=NOW), [])
        self.assertEqual(claude_subagents(OTHER_PARENT, config_directory=self.directory, now=NOW), [])
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(self.directory)}):
            self.assertEqual(len(claude_subagents(PARENT.upper(), now=NOW)), 1)


class AntigravitySubagentTests(TemporaryDirectoryCase):
    def conversation(self, identifier, *, parent=None, steps=(), modified=NOW, full=True, task="Audit the storage layer.\nBe thorough.",
                     arguments=None, timestamp="2026-11-24T05:48:50.934265Z"):
        base = self.directory / identifier / ".system_generated"
        names = ("transcript.jsonl", "transcript_full.jsonl") if full else ("transcript.jsonl",)
        for name in names:
            write_lines(base / "logs" / name, steps, modified=modified)
        if parent is not None:
            messages = base / "messages"
            messages.mkdir(parents=True, exist_ok=True)
            arguments = {"Prompt": task, "Role": "Storage Auditor", "TypeName": "research"} if arguments is None else arguments
            (messages / "ac7d0cad-1045-4be4-94c6-7bad4762fe2e.json").write_text(json.dumps({
                "id": "ac7d0cad-1045-4be4-94c6-7bad4762fe2e", "recipient": identifier, "sender": parent,
                "timestamp": timestamp, "renderDetails": {"messageTitle": "Message from Parent Agent"}, "content": task,
                "sourceMetadata": {"tool": {"conversationId": parent, "stepIndex": 27, "toolCall": {
                    "id": "call_1", "name": "invoke_subagent", "argumentsJson": json.dumps(arguments)}}}}))
            (messages / "read.json").write_text("{}")
            (messages / "undelivered").mkdir(exist_ok=True)
            (messages / "follow-up.json").write_text(json.dumps({
                "recipient": identifier, "sender": parent, "content": "Also check the indexes.",
                "sourceMetadata": {"tool": {"conversationId": parent, "toolCall": {"name": "send_message"}}}}))
        return base

    def step(self, status="DONE", kind="PLANNER_RESPONSE", **fields):
        return {"step_index": 1, "source": "MODEL", "type": kind, "status": status,
                "created_at": "2026-11-24T05:48:55Z", **fields}

    def test_matches_subagents_to_the_requested_parents(self):
        base = self.conversation(CHILD_A, parent=PARENT, steps=[self.step(model="gemini-4", content="Finished.")])
        self.conversation(CHILD_B, parent=OTHER_PARENT, steps=[self.step()])
        self.conversation(CHILD_C, steps=[self.step()])
        self.conversation(CHILD_D, parent=PARENT, steps=[self.step()], full=False, arguments={"Prompt": "x", "TypeName": "research"},
                          task="z" * 200, timestamp="2026-11-24T05:00:00Z")
        (self.directory / "not-a-conversation" / ".system_generated" / "messages").mkdir(parents=True)

        found = antigravity_subagents([PARENT], root=self.directory, now=NOW + 1000)

        self.assertEqual([subagent.native_id for subagent in found], [CHILD_D, CHILD_A])
        subagent = found[1]
        self.assertEqual((subagent.provider, subagent.parent_native_id, subagent.name, subagent.role),
                         ("antigravity", PARENT, "Audit the storage layer.", "Storage Auditor"))
        self.assertEqual((subagent.task, subagent.cwd, subagent.model), ("Audit the storage layer.\nBe thorough.", None, "gemini-4"))
        self.assertEqual(subagent.transcript_path, str(base / "logs" / "transcript_full.jsonl"))
        self.assertAlmostEqual(subagent.created_at, 1795499330.934265, places=3)
        self.assertEqual((subagent.updated_at, subagent.running, subagent.exited), (NOW, False, False))
        self.assertEqual((found[0].role, len(found[0].name), found[0].name[-1]), ("research", 80, "…"))
        self.assertTrue(found[0].transcript_path.endswith("logs/transcript.jsonl"))
        self.assertEqual({subagent.native_id for subagent in antigravity_subagents({PARENT, OTHER_PARENT}, root=self.directory, now=NOW)},
                         {CHILD_A, CHILD_B, CHILD_D})

    def test_empty_parents_or_missing_store_yield_nothing(self):
        self.conversation(CHILD_A, parent=PARENT)
        for parents in (None, [], (), [""], ["not-a-uuid"], 5):
            self.assertEqual(antigravity_subagents(parents, root=self.directory, now=NOW), [])
        self.assertEqual(antigravity_subagents([PARENT], root=self.directory / "absent", now=NOW), [])

    def test_unchanged_message_files_are_read_once(self):
        self.conversation(CHILD_A, parent=PARENT, steps=[self.step()])
        self.conversation(CHILD_B, parent=OTHER_PARENT, steps=[self.step()])

        with mock.patch.object(native_subagents, "_read_message_file", wraps=native_subagents._read_message_file) as read:
            first = antigravity_subagents([PARENT], root=self.directory, now=NOW)
            self.assertEqual(read.call_count, 6)
            second = antigravity_subagents([PARENT], root=self.directory, now=NOW)
            other = antigravity_subagents([OTHER_PARENT], root=self.directory, now=NOW)
            self.assertEqual(read.call_count, 6)

            # A changed file is read again; the others remain cached.
            changed = self.directory / CHILD_B / ".system_generated" / "messages" / "follow-up.json"
            changed.write_text(json.dumps({"recipient": CHILD_B, "sender": OTHER_PARENT, "content": "A revised message."}))
            antigravity_subagents([PARENT], root=self.directory, now=NOW)
            self.assertEqual(read.call_count, 7)
            self.assertEqual(read.call_args.args[0], str(changed))

        self.assertEqual(first, second)
        self.assertEqual([subagent.native_id for subagent in first], [CHILD_A])
        self.assertEqual([subagent.native_id for subagent in other], [CHILD_B])

    def test_cache_is_bounded(self):
        cache = native_subagents._BoundedCache(3)
        for key in range(5):
            cache.put(key, key)
        self.assertEqual(len(cache), 3)
        self.assertIsNone(cache.get(0))
        self.assertEqual(cache.get(2), 2)
        cache.put(5, 5)
        self.assertEqual((cache.get(2), cache.get(3)), (2, None))
        self.assertLessEqual(native_subagents._MESSAGE_CACHE.capacity, 4096)

    def test_running_requires_recent_activity_and_an_unfinished_step(self):
        self.conversation(CHILD_A, parent=PARENT, steps=[self.step(), self.step("RUNNING", "GENERIC")])
        self.conversation(CHILD_B, parent=PARENT, steps=[self.step("RUNNING", "GENERIC"), self.step()])

        def running(now):
            return {subagent.native_id: subagent.running
                    for subagent in antigravity_subagents([PARENT], root=self.directory, now=now)}

        self.assertEqual(running(NOW + 30), {CHILD_A: True, CHILD_B: False})
        self.assertEqual(running(NOW + 121), {CHILD_A: False, CHILD_B: False})

    def test_missing_transcript_marks_a_subagent_exited(self):
        base = self.conversation(CHILD_A, parent=PARENT)
        for name in ("transcript.jsonl", "transcript_full.jsonl"):
            (base / "logs" / name).unlink()

        (found,) = antigravity_subagents([PARENT], root=self.directory, now=NOW)

        self.assertEqual((found.transcript_path, found.exited, found.running, found.updated_at), (None, True, False, None))


class CodexTranscriptTests(TemporaryDirectoryCase):
    def records(self):
        return [
            {"timestamp": "2026-12-12T11:48:35.183Z", "type": "session_meta", "payload": {
                "id": CHILD_A, "source": {"subagent": {"thread_spawn": {"parent_thread_id": PARENT, "agent_path": "/root/report_reader"}}}}},
            event("task_started", turn_id="t1", started_at=1797076116),
            response("message", role="developer", content=[{"type": "input_text", "text": "You are Codex."}]),
            response("message", role="user", content=[
                {"type": "input_text", "text": "# AGENTS.md instructions\n\n<INSTRUCTIONS>rules</INSTRUCTIONS>"},
                {"type": "input_text", "text": "<environment_context>\n  <cwd>/work</cwd>"}],
                internal_chat_message_metadata_passthrough={"content_item_kinds": [
                    "agents_md.instructions", "environments.environment_context"]}),
            codex_user("Inspect the repository.", ["user.text"]),
            response("reasoning", summary=[], encrypted_content="gAAAA"),
            response("reasoning", summary=[{"type": "summary_text", "text": "Listing files first."}]),
            codex_assistant("I will list the files."),
            response("function_call", name="exec_command", call_id="call_1",
                     arguments=json.dumps({"cmd": "ls -la", "workdir": "/work"})),
            response("custom_tool_call", name="exec", call_id="call_2", status="completed", input="text(await tools.read())"),
            response("custom_tool_call_output", call_id="call_2", output=[
                {"type": "input_text", "text": "Script completed"}, {"type": "input_image", "image_url": "data:image/png;base64,AAAA"}]),
            response("function_call_output", call_id="call_1",
                     output=json.dumps({"output": "total 0\n", "metadata": {"exit_code": 0, "duration_seconds": 0.1}})),
            response("function_call", name="send_message", namespace="collaboration", call_id="call_3",
                     arguments=json.dumps({"target": "/root", "message": "gAAAA"})),
            response("function_call_output", call_id="call_3", output=""),
            codex_assistant("The repository holds two files."),
            event("task_complete", turn_id="t1", completed_at=1797076145),
            event("task_started", turn_id="t2", started_at=1797076200),
            response("agent_message", author="/root", recipient="/root/report_reader", content=[
                {"type": "input_text", "text": "Message Type: NEW_TASK\nTask name: /root/report_reader\nSender: /root\nPayload:\n"},
                {"type": "encrypted_content", "encrypted_content": "gAAAAAB"}]),
            response("agent_message", author="/root/report_reader", recipient="/root", content=[
                {"type": "input_text", "text": "Message Type: MESSAGE\nTask name: /root\nSender: /root/report_reader\nPayload:\nsent"}]),
            response("local_shell_call", call_id="call_4", status="completed",
                     action={"type": "exec", "command": ["bash", "-lc", "false"], "working_directory": "/work"}),
            response("function_call_output", call_id="call_4", output="Process exited with code 2\nOutput:\nfailure"),
            response("function_call", name="shell", call_id="call_5", arguments=json.dumps({"command": ["git", "status", "--short"]})),
            event("turn_aborted", turn_id="t2", reason="interrupted", completed_at=1797076230),
            event("task_started", turn_id="t3", started_at=1797076300),
            response("agent_message", author="/root/helper", recipient="/root/report_reader", content=[
                {"type": "input_text", "text": "Message Type: FINAL_ANSWER\nTask name: /root/report_reader\nSender: /root/helper\nPayload:\nAll clear."}]),
            response("web_search_call", id="ws_1", status="completed", action={"type": "search", "query": "sqlite immutable"}),
            response("function_call", name="wait", call_id="call_6", arguments="{}"),
        ]

    def test_turn_boundaries_and_item_pairing(self):
        path = write_lines(self.directory / "rollout.jsonl", self.records())

        conversation = read_transcript("codex", path, thread_id="thread-1")

        self.assertEqual(conversation["id"], "thread-1")
        first, second, third = conversation["turns"]
        self.assertEqual([(turn["id"], turn["status"]) for turn in conversation["turns"]],
                         [("turn-0", "completed"), ("turn-1", "interrupted"), ("turn-2", "inProgress")])
        self.assertEqual((first["startedAt"], first["completedAt"]), (1797076116.0, 1797076145.0))
        self.assertEqual((second["startedAt"], second["completedAt"]), (1797076200.0, 1797076230.0))
        self.assertNotIn("completedAt", third)
        self.assertEqual(item_types(first), ["userMessage", "reasoning", "agentMessage", "commandExecution",
                                             "mcpToolCall", "mcpToolCall", "agentMessage"])
        self.assertEqual([item["id"] for item in first["items"]], [f"turn-0-item-{index}" for index in range(7)])
        user, reasoning, message, command, script, send, final = first["items"]
        self.assertEqual(user["content"], [{"type": "text", "text": "Inspect the repository."}])
        self.assertEqual(reasoning["summary"], ["Listing files first."])
        self.assertEqual(message["text"], "I will list the files.")
        self.assertEqual({key: command[key] for key in ("command", "aggregatedOutput", "status", "exitCode", "cwd")},
                         {"command": "ls -la", "aggregatedOutput": "total 0\n", "status": "completed", "exitCode": 0, "cwd": "/work"})
        self.assertEqual({key: script[key] for key in ("tool", "arguments", "result", "status")},
                         {"tool": "exec", "arguments": {"input": "text(await tools.read())"},
                          "result": "Script completed\n[Image]", "status": "completed"})
        self.assertEqual((send["tool"], send["arguments"], send["result"], send["status"]),
                         ("send_message", {"target": "/root", "message": "gAAAA"}, "", "completed"))
        self.assertEqual(final["text"], "The repository holds two files.")
        self.assertEqual(user["timelineAt"], 1797076117.0)

        self.assertEqual(item_types(second), ["userMessage", "commandExecution", "commandExecution"])
        task, failed, unresolved = second["items"]
        self.assertEqual(task["content"][0]["text"],
                         "Task /root/report_reader from /root:\n\n[Codex stores the text of this message encrypted; it cannot be displayed.]")
        self.assertEqual((failed["command"], failed["status"], failed["exitCode"], failed["cwd"]), ("false", "failed", 2, "/work"))
        self.assertEqual((unresolved["command"], unresolved["status"], unresolved["exitCode"]), ("git status --short", "unknown", None))
        self.assertTrue(unresolved["statusReason"])

        self.assertEqual(item_types(third), ["userMessage", "mcpToolCall", "mcpToolCall"])
        self.assertEqual(third["items"][0]["content"][0]["text"], "Final answer from /root/helper:\n\nAll clear.")
        self.assertEqual((third["items"][1]["tool"], third["items"][1]["arguments"], third["items"][1]["status"]),
                         ("web_search", {"type": "search", "query": "sqlite immutable"}, "completed"))
        self.assertEqual((third["items"][2]["tool"], third["items"][2]["status"]), ("wait", "inProgress"))

    def test_identifiers_are_stable_when_the_transcript_grows(self):
        records = self.records()
        path = write_lines(self.directory / "rollout.jsonl", records[:12],
                           partial=json.dumps(records[12]).encode()[:40])

        before = read_transcript("codex", path, thread_id="thread-1")
        self.assertEqual([turn["status"] for turn in before["turns"]], ["inProgress"])
        self.assertEqual(item_types(before["turns"][0]), ["userMessage", "reasoning", "agentMessage", "commandExecution", "mcpToolCall"])
        self.assertEqual(read_transcript("codex", path, thread_id="thread-1"), before)

        write_lines(path, records)
        after = read_transcript("codex", path, thread_id="thread-1")

        self.assertEqual(identifiers(after)[0][1][:5], identifiers(before)[0][1])
        self.assertEqual(identifiers(after)[0][0], identifiers(before)[0][0])
        every = [identifier for _, items in identifiers(after) for identifier in items]
        self.assertEqual(len(every), len(set(every)))
        self.assertEqual(len({turn for turn, _ in identifiers(after)}), 3)

    def test_corrupt_and_foreign_lines_are_skipped(self):
        path = self.directory / "rollout.jsonl"
        with path.open("wb") as stream:
            stream.write(b"7\n\xff\xfe not text\n[1, 2]\n{\"type\": \"response_item\", \"payload\": 5}\n\n")
            stream.write(json.dumps(codex_user("Proceed.")).encode() + b"\n")
            stream.write(json.dumps(codex_assistant("Proceeding.")).encode())

        (turn,) = read_transcript("codex", str(path), thread_id="t")["turns"]

        # A complete final record without a line terminator is retained.
        self.assertEqual(item_types(turn), ["userMessage", "agentMessage"])
        self.assertEqual(turn["status"], "completed")

    def test_text_fields_are_bounded(self):
        limit = native_subagents.TEXT_CHARACTERS
        path = write_lines(self.directory / "rollout.jsonl", [
            codex_user("u" * (limit + 10)), codex_assistant("a" * (limit + 20)),
            response("function_call", name="exec_command", call_id="c1", arguments=json.dumps({"cmd": "c" * (limit + 5)})),
            response("function_call_output", call_id="c1", output="o" * (limit + 30)),
            response("custom_tool_call", name="exec", call_id="c2", input="i" * (limit + 40)),
            response("custom_tool_call_output", call_id="c2", output="r" * (limit + 50))])

        (turn,) = read_transcript("codex", path, thread_id="t")["turns"]
        user, message, command, tool = turn["items"]

        for text, character, excess in ((user["content"][0]["text"], "u", 10), (message["text"], "a", 20),
                                        (command["command"], "c", 5), (command["aggregatedOutput"], "o", 30),
                                        (tool["arguments"]["input"], "i", 40), (tool["result"], "r", 50)):
            body, note = text.rsplit("\n", 1)
            self.assertEqual(body, character * limit)
            self.assertEqual(note, f"[Text shortened: {excess} characters omitted]")
        self.assertEqual(native_subagents._bounded("short"), "short")

    def test_instructions_begin_turns_when_the_rollout_has_no_boundaries(self):
        path = write_lines(self.directory / "rollout.jsonl", [
            codex_user("First."), codex_assistant("One."), codex_user("Second."), codex_user("Amended."),
            codex_assistant("Two."), {"timestamp": "2026-12-12T11:50:00Z", "type": "compacted", "payload": {"message": ""}}])

        first, second = read_transcript("codex", path, thread_id="t")["turns"]

        self.assertEqual((item_types(first), first["status"]), (["userMessage", "agentMessage"], "completed"))
        self.assertEqual((item_types(second), second["status"]),
                         (["userMessage", "userMessage", "agentMessage", "contextCompaction"], "completed"))

    def test_missing_unreadable_or_unsupported_transcripts_raise(self):
        path = write_lines(self.directory / "rollout.jsonl", [codex_user("Proceed.")])
        link = self.directory / "link.jsonl"
        os.symlink(path, link)
        for provider, target in (("codex", self.directory / "absent.jsonl"), ("codex", None), ("codex", ""),
                                 ("codex", self.directory), ("codex", link), ("kimi", path), (None, path)):
            with self.subTest(provider=provider, target=target), self.assertRaises(CoordinationError) as raised:
                read_transcript(provider, target, thread_id="t")
            self.assertTrue(str(raised.exception).endswith("."))
        self.assertEqual(len(read_transcript("codex", Path(path), thread_id="t")["turns"]), 1)

    def test_compressed_transcript_without_a_decompressor_raises(self):
        path = write_lines(self.directory / "rollout.jsonl.zst", [])
        with mock.patch.object(native_subagents, "_decompression_executable", return_value=None), \
                self.assertRaises(CoordinationError) as raised:
            read_transcript("codex", path, thread_id="t")
        self.assertEqual(str(raised.exception), "This archived transcript is compressed and cannot be read on this Mac.")

    @unittest.skipUnless(native_subagents._decompression_executable(), "zstd is not installed")
    def test_compressed_transcript_is_decompressed(self):
        plain = write_lines(self.directory / "rollout.jsonl", self.records())
        subprocess.run([native_subagents._decompression_executable(), "-q", "--rm", plain], check=True)

        conversation = read_transcript("codex", plain + ".zst", thread_id="t")

        self.assertEqual([turn["status"] for turn in conversation["turns"]], ["completed", "interrupted", "inProgress"])
        corrupt = self.directory / "corrupt.jsonl.zst"
        corrupt.write_bytes(b"not a zstandard frame")
        with self.assertRaises(CoordinationError):
            read_transcript("codex", str(corrupt), thread_id="t")


class ClaudeTranscriptTests(TemporaryDirectoryCase):
    def user(self, content, second=48, **fields):
        return {"type": "user", "timestamp": f"2026-10-31T17:25:{second:02d}Z", "isSidechain": True,
                "message": {"role": "user", "content": content}, **fields}

    def assistant(self, blocks, stop_reason="tool_use", second=50, **fields):
        return {"type": "assistant", "timestamp": f"2026-10-31T17:25:{second:02d}Z", "isSidechain": True, **fields,
                "message": {"role": "assistant", "model": "claude-opus-5-5", "stop_reason": stop_reason, "content": blocks}}

    def records(self):
        return [
            {"type": "fork-context-ref", "agentId": "a1"},
            self.user("Review the storage layer."),
            {"type": "attachment", "attachment": {"type": "deferred_tools_delta"}},
            {"type": "api-request-blob", "message": {"role": "user", "content": "Not a transcript record."}},
            self.assistant([{"type": "thinking", "thinking": "", "signature": "sig"}]),
            self.assistant([{"type": "thinking", "thinking": "Start with the schema."}]),
            self.assistant([{"type": "text", "text": "Reading the schema."}]),
            self.assistant([{"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "sqlite3 db .schema"}}]),
            self.assistant([{"type": "tool_use", "id": "toolu_2", "name": "Read", "input": {"file_path": "/work/store.py"}}]),
            self.user([{"type": "tool_result", "tool_use_id": "toolu_1", "is_error": True,
                        "content": "Exit code 127\nsqlite3: command not found"}]),
            self.user([{"type": "tool_result", "tool_use_id": "toolu_2",
                        "content": [{"type": "text", "text": "class Store:"}, {"type": "image", "source": {}}]}]),
            self.user("[Image: original 2880x1800]", isMeta=True),
            self.assistant([{"type": "text", "text": "The schema is sound."}], stop_reason="end_turn", second=55),
            self.user("The coordinator sent a message while you were working:\nAlso review the indexes.", second=56, isMeta=True),
            self.assistant([{"type": "tool_use", "id": "toolu_3", "name": "Bash", "input": {"command": "ls"}}], second=57),
            self.user([{"type": "tool_result", "tool_use_id": "toolu_3", "content": "indexes.sql"}], second=58),
            {"type": "system", "subtype": "compact_boundary", "timestamp": "2026-10-31T17:25:59Z"},
            self.user("This session is being continued from a previous conversation.", second=59, isCompactSummary=True),
        ]

    def test_turn_boundaries_and_item_pairing(self):
        path = write_lines(self.directory / "agent-a1.jsonl", self.records())

        first, second = read_transcript("claude", path, thread_id="a1")["turns"]

        self.assertEqual([(first["id"], first["status"]), (second["id"], second["status"])],
                         [("turn-0", "completed"), ("turn-1", "inProgress")])
        self.assertEqual((first["startedAt"], first["completedAt"]), (1793467548.0, 1793467555.0))
        self.assertEqual(item_types(first), ["userMessage", "reasoning", "agentMessage", "commandExecution", "mcpToolCall", "agentMessage"])
        user, reasoning, message, command, tool, final = first["items"]
        self.assertEqual(user["content"], [{"type": "text", "text": "Review the storage layer."}])
        self.assertEqual(reasoning["summary"], ["Start with the schema."])
        self.assertEqual(message["text"], "Reading the schema.")
        self.assertEqual({key: command[key] for key in ("command", "aggregatedOutput", "status", "exitCode")},
                         {"command": "sqlite3 db .schema", "aggregatedOutput": "Exit code 127\nsqlite3: command not found",
                          "status": "failed", "exitCode": 127})
        self.assertEqual({key: tool[key] for key in ("tool", "arguments", "result", "status")},
                         {"tool": "Read", "arguments": {"file_path": "/work/store.py"}, "result": "class Store:\n[Image]",
                          "status": "completed"})
        self.assertEqual(final["text"], "The schema is sound.")
        self.assertEqual(item_types(second), ["userMessage", "commandExecution", "contextCompaction"])
        self.assertTrue(second["items"][0]["content"][0]["text"].endswith("Also review the indexes."))
        self.assertEqual((second["items"][1]["aggregatedOutput"], second["items"][1]["status"], second["items"][1]["exitCode"]),
                         ("indexes.sql", "completed", None))

    def test_identifiers_are_stable_when_the_transcript_grows(self):
        records = self.records()
        path = write_lines(self.directory / "agent-a1.jsonl", records[:9], partial=b'{"type": "user", "message": {"role"')

        before = read_transcript("claude", path, thread_id="a1")
        self.assertEqual([turn["status"] for turn in before["turns"]], ["inProgress"])
        self.assertEqual([item["status"] for item in before["turns"][0]["items"][3:]], ["inProgress", "inProgress"])

        write_lines(path, records)
        after = read_transcript("claude", path, thread_id="a1")

        self.assertEqual(identifiers(after)[0][1][:5], identifiers(before)[0][1])
        every = [identifier for _, items in identifiers(after) for identifier in items]
        self.assertEqual(len(every), len(set(every)))

    def test_interruption_and_provider_error_end_the_turn(self):
        path = write_lines(self.directory / "agent-a1.jsonl", [
            self.user("Begin."),
            self.assistant([{"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "sleep 60"}}]),
            self.user([{"type": "text", "text": "[Request interrupted by user for tool use]"}], second=52),
            self.user("Begin again.", second=53),
            self.assistant([{"type": "text", "text": "API Error: 529"}], stop_reason="stop_sequence", second=54,
                           isApiErrorMessage=True)])

        first, second = read_transcript("claude", path, thread_id="a1")["turns"]

        self.assertEqual((first["status"], item_types(first)), ("interrupted", ["userMessage", "commandExecution"]))
        self.assertEqual(first["items"][1]["status"], "unknown")
        self.assertEqual((second["status"], item_types(second)), ("failed", ["userMessage", "agentMessage"]))

    def test_text_fields_are_bounded(self):
        limit = native_subagents.TEXT_CHARACTERS
        path = write_lines(self.directory / "agent-a1.jsonl", [
            self.user("Begin."),
            self.assistant([{"type": "tool_use", "id": "toolu_1", "name": "Read", "input": {"file_path": "/work/large"}}]),
            self.user([{"type": "tool_result", "tool_use_id": "toolu_1", "content": "r" * (limit + 7)}])])

        (turn,) = read_transcript("claude", path, thread_id="a1")["turns"]

        self.assertEqual(turn["items"][1]["result"], "r" * limit + "\n[Text shortened: 7 characters omitted]")

    def test_missing_transcript_raises(self):
        with self.assertRaises(CoordinationError):
            read_transcript("claude", str(self.directory / "agent-gone.jsonl"), thread_id="a1")


class AntigravityTranscriptTests(TemporaryDirectoryCase):
    PREAMBLE = ("The following is a <SYSTEM_MESSAGE> not actually sent by the user. It is provided by the system as "
                "important information to pay attention to.\n\n<SYSTEM_MESSAGE>\n")

    def step(self, index, kind, source="MODEL", status="DONE", **fields):
        return {"step_index": index, "source": source, "type": kind, "status": status,
                "created_at": f"2026-11-24T05:49:{index:02d}Z", **fields}

    def message(self, index, sender, text):
        return self.step(index, "SYSTEM_MESSAGE", "SYSTEM", content=(
            f"{self.PREAMBLE}[Message] timestamp=2026-11-24T05:48:50Z sender={sender} "
            f"priority=MESSAGE_PRIORITY_HIGH content={text}\n</SYSTEM_MESSAGE>"))

    def records(self):
        timing = "Created At: 2026-11-23T23:49:00-06:00\nCompleted At: 2026-11-23T23:49:03-06:00\n"
        return [
            self.message(0, PARENT, "Audit the storage layer."),
            self.step(1, "PLANNER_RESPONSE", model="gemini-4", thinking="Listing first.\n\n", tool_calls=[
                {"name": "run_command", "args": {"CommandLine": "ls -la", "Cwd": "/work", "toolSummary": "List"}},
                {"name": "read_file", "args": {"Path": "/work/store.py"}},
                {"name": "read_file", "args": {"Path": "/work/absent.py"}}]),
            self.step(2, "GENERIC", content=timing + "Command exited with code 0.\n\nCommand output:\nstore.py"),
            self.step(3, "GENERIC", content=timing + "class Store:"),
            self.step(4, "GENERIC", status="ERROR", error="file does not exist",
                      content=timing + "Encountered error in step execution: file does not exist"),
            self.step(5, "SYSTEM_MESSAGE", "SYSTEM", content=self.PREAMBLE + "Reminder: work efficiently.\n</SYSTEM_MESSAGE>"),
            self.message(6, f"{CHILD_B}/task-55", 'Task id "x" finished with result:\nDuration: 19s'),
            self.step(7, "CHECKPOINT", "SYSTEM", content="# Resuming from a compaction"),
            self.step(8, "PLANNER_RESPONSE", content="The storage layer is sound."),
            self.message(9, PARENT, "Also check the indexes."),
            self.step(10, "PLANNER_RESPONSE", tool_calls=[{"name": "run_command", "args": {"CommandLine": "false"}}]),
            self.step(11, "GENERIC", content="Command exited with code 3.\n\nCommand output:\n"),
            self.message(12, CHILD_C, "The indexes are complete."),
            self.step(13, "LIST_DIRECTORY", content=timing + '{"name":"indexes.sql"}'),
            self.step(14, "PLANNER_RESPONSE", tool_calls=[{"name": "search_web", "args": {"query": "sqlite"}}]),
            self.step(15, "GENERIC", status="RUNNING", content="Searching"),
        ]

    def test_turn_boundaries_and_item_pairing(self):
        path = write_lines(self.directory / "transcript_full.jsonl", self.records())

        first, second, third = read_transcript("antigravity", path, thread_id=CHILD_A)["turns"]

        self.assertEqual([turn["status"] for turn in (first, second, third)], ["completed", "completed", "inProgress"])
        self.assertEqual([turn["id"] for turn in (first, second, third)], ["turn-0", "turn-1", "turn-2"])
        self.assertEqual((first["startedAt"], first["completedAt"]), (1795499340.0, 1795499348.0))
        self.assertEqual(item_types(first), ["userMessage", "reasoning", "commandExecution", "mcpToolCall", "mcpToolCall",
                                             "contextCompaction", "agentMessage"])
        user, reasoning, command, read, absent, _, message = first["items"]
        self.assertEqual(user["content"], [{"type": "text", "text": "Audit the storage layer."}])
        self.assertEqual(reasoning["summary"], ["Listing first."])
        self.assertEqual({key: command[key] for key in ("command", "aggregatedOutput", "status", "exitCode", "cwd")},
                         {"command": "ls -la", "aggregatedOutput": "Command exited with code 0.\n\nCommand output:\nstore.py",
                          "status": "completed", "exitCode": 0, "cwd": "/work"})
        self.assertEqual({key: read[key] for key in ("tool", "arguments", "result", "status")},
                         {"tool": "read_file", "arguments": {"Path": "/work/store.py"}, "result": "class Store:", "status": "completed"})
        self.assertEqual((absent["status"], absent["result"]), ("failed", "Encountered error in step execution: file does not exist"))
        self.assertEqual(message["text"], "The storage layer is sound.")
        self.assertEqual(item_types(second), ["userMessage", "commandExecution"])
        self.assertEqual(second["items"][0]["content"][0]["text"], "Also check the indexes.")
        self.assertEqual((second["items"][1]["status"], second["items"][1]["exitCode"]), ("failed", 3))
        self.assertEqual(item_types(third), ["userMessage", "mcpToolCall", "mcpToolCall"])
        self.assertEqual(third["items"][0]["content"][0]["text"],
                         f"Message from conversation {CHILD_C}:\n\nThe indexes are complete.")
        self.assertEqual((third["items"][1]["tool"], third["items"][1]["result"], third["items"][1]["status"]),
                         ("list_directory", '{"name":"indexes.sql"}', "completed"))
        self.assertEqual((third["items"][2]["tool"], third["items"][2]["result"], third["items"][2]["status"]),
                         ("search_web", "Searching", "inProgress"))

    def test_user_request_begins_a_turn_and_a_final_error_fails_it(self):
        path = write_lines(self.directory / "transcript.jsonl", [
            self.step(0, "USER_INPUT", "USER_EXPLICIT", content=(
                "<USER_REQUEST>\nCatalogue the features.\n</USER_REQUEST>\n<ADDITIONAL_METADATA>\nx\n</ADDITIONAL_METADATA>")),
            self.step(1, "CONVERSATION_HISTORY", "SYSTEM"),
            self.message(2, PARENT, "A report from a subagent."),
            self.step(3, "PLANNER_RESPONSE", tool_calls=[{"name": "read_file", "args": {"Path": "/x"}}]),
            self.step(4, "GENERIC", status="ERROR", content="Encountered error in step execution: no summary returned")])

        first, second = read_transcript("antigravity", path, thread_id=CHILD_A)["turns"]

        self.assertEqual((first["items"][0]["content"][0]["text"], first["status"]), ("Catalogue the features.", "completed"))
        self.assertTrue(second["items"][0]["content"][0]["text"].startswith(f"Message from conversation {PARENT}:"))
        self.assertEqual((second["status"], second["items"][1]["status"]), ("failed", "failed"))

    def test_identifiers_are_stable_when_the_transcript_grows(self):
        records = self.records()
        path = write_lines(self.directory / "transcript_full.jsonl", records[:3], partial=b'{"step_index": 3, "sour')

        before = read_transcript("antigravity", path, thread_id=CHILD_A)
        self.assertEqual([item["status"] for item in before["turns"][0]["items"][2:]], ["completed", "unknown", "unknown"])
        self.assertEqual(before["turns"][0]["status"], "completed")

        append_lines(path, [])
        write_lines(path, records)
        after = read_transcript("antigravity", path, thread_id=CHILD_A)

        self.assertEqual(identifiers(after)[0][1][:5], identifiers(before)[0][1])
        every = [identifier for _, items in identifiers(after) for identifier in items]
        self.assertEqual(len(every), len(set(every)))

    def test_text_fields_are_bounded_and_missing_transcript_raises(self):
        limit = native_subagents.TEXT_CHARACTERS
        path = write_lines(self.directory / "transcript_full.jsonl", [
            self.message(0, PARENT, "Begin."),
            self.step(1, "PLANNER_RESPONSE", tool_calls=[{"name": "read_file", "args": {"Path": "/large"}}]),
            self.step(2, "GENERIC", content="r" * (limit + 9))])

        (turn,) = read_transcript("antigravity", path, thread_id=CHILD_A)["turns"]

        self.assertEqual(turn["items"][1]["result"], "r" * limit + "\n[Text shortened: 9 characters omitted]")
        with self.assertRaises(CoordinationError):
            read_transcript("antigravity", str(self.directory / "absent.jsonl"), thread_id=CHILD_A)


if __name__ == "__main__":
    unittest.main()
