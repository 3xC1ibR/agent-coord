from __future__ import annotations

import copy
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from agent_coord.history_persistence import CHUNK_BYTES, MARKER, read_history
from agent_coord.history_window import PREVIEW_CHARACTERS
from agent_coord.store import CoordinationStore
from agent_coord.thread_search import search_threads
from agent_coord import transcript_store
from agent_coord.transcript_store import (
    TranscriptStore,
    migrate_database,
    needs_migration,
    safe_thread_id,
    thread_directory,
)
import migrate_transcript_storage


def _make_turn(seq: int, *, status: str = "completed", tool_chars: int = 2048) -> dict:
    return {
        "id": f"turn-{seq}",
        "status": status,
        "startedAt": 1000.0 + seq * 10,
        "completedAt": None if status == "inProgress" else 1005.0 + seq * 10,
        "items": [
            {
                "id": f"user-{seq}",
                "type": "userMessage",
                "content": [{"type": "text", "text": f"Prompt {seq}: " + "p" * 700}],
            },
            {
                "id": f"cmd-{seq}",
                "type": "commandExecution",
                "command": "pytest -q",
                "status": "completed",
                "aggregatedOutput": f"out-{seq}-" + ("x" * tool_chars),
                "commandActions": [{"type": "exec", "command": "pytest"}] * (14 if tool_chars > 512 else 2),
            },
            {
                "id": f"ans-{seq}",
                "type": "agentMessage",
                "text": f"Answer {seq}: " + "a" * 700,
            },
        ],
    }


def _store_legacy_chunked_manifest(db: sqlite3.Connection, thread_id: str, history: dict) -> None:
    def put_doc(doc) -> list[str]:
        raw = json.dumps(doc, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
        refs = []
        for offset in range(0, max(1, len(raw)), CHUNK_BYTES):
            piece = raw[offset : offset + CHUNK_BYTES]
            digest = hashlib.sha256(piece).hexdigest()
            db.execute("INSERT OR IGNORE INTO browser_history_chunks VALUES (?, ?)", (digest, piece))
            refs.append(digest)
        return refs

    turn_refs = []
    for turn in history.get("turns", []):
        item_refs = [put_doc(item) for item in turn.get("items", [])]
        t_meta = {k: v for k, v in turn.items() if k != "items"}
        turn_refs.append(put_doc({"metadata": t_meta, "items": item_refs}))
    root_meta = {k: v for k, v in history.items() if k != "turns"}
    root_ref = put_doc({"metadata": root_meta, "turns": turn_refs})
    manifest = json.dumps({MARKER: 1, "layout": "turns", "root": root_ref})
    db.execute("INSERT OR REPLACE INTO browser_history VALUES (?, ?)", (thread_id, manifest))


class TranscriptStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.addCleanup(self.store.close_idle_connections)
        self.addCleanup(self.store.search_store.close)
        self.addCleanup(self.store.transcripts.close)
        self.transcripts: TranscriptStore = self.store.transcripts

    def test_concurrent_preparation_keeps_each_record_at_its_reserved_offset(self):
        thread_id = "concurrent-preparation"
        other = TranscriptStore(self.store)
        self.addCleanup(other.close)
        directory = self.transcripts.directory_for(thread_id)
        directory.mkdir(parents=True)
        full_path = directory / "turns.full.jsonl"
        full_path.touch()
        full_inode = full_path.stat().st_ino
        competing_seeks = threading.Barrier(2)
        seek = os.lseek

        def overlap_end_positions(fd, offset, whence):
            position = seek(fd, offset, whence)
            if whence == os.SEEK_END and os.fstat(fd).st_ino == full_inode:
                try:
                    competing_seeks.wait(timeout=1)
                except threading.BrokenBarrierError:
                    pass  # A serialized writer cannot reach the other writer's seek.
            return position

        histories = [
            {"id": thread_id, "turns": [_make_turn(0, tool_chars=3000)]},
            {"id": thread_id, "turns": [_make_turn(1, tool_chars=100)]},
        ]
        with patch("agent_coord.transcript_store.os.lseek", side_effect=overlap_end_positions):
            with ThreadPoolExecutor(max_workers=2) as executor:
                pending = [
                    executor.submit(writer.prepare_turns_write, thread_id, history)
                    for writer, history in zip((self.transcripts, other), histories)
                ]
                plans = [future.result(timeout=5) for future in pending]

        for plan, history in zip(plans, histories):
            _, _, _, _, _, _, compact_offset, compact_length, full_offset, full_length, generation = plan["upserts"][0]
            self.assertEqual(generation, 0)
            with full_path.open("rb") as source:
                source.seek(full_offset)
                self.assertEqual(json.loads(source.read(full_length)), history["turns"][0])
            with (directory / "turns.compact.jsonl").open("rb") as source:
                source.seek(compact_offset)
                self.assertEqual(json.loads(source.read(compact_length))["id"], history["turns"][0]["id"])

    def test_500_running_revisions_fit_one_slot_and_finalize_without_stale_offsets(self):
        from agent_coord.conversation_images import image_digest, resolve_image
        from agent_coord.output_retention import RETENTION_FIELD
        tid = "bounded-snapshots"
        url = "data:image/png;base64,YWJj"
        turn = _make_turn(1, status="inProgress")
        turn["items"][0]["content"].append({"type": "image", "url": url})
        turn["items"][1][RETENTION_FIELD] = {"characters": 8000, "checkpointBytes": 78,
                                             "checkpointSha256": "a" * 64}
        history = {"id": tid, "turns": [turn]}
        directory = self.transcripts.directory_for(tid)
        for seq in range(500):
            turn["providerCorrection"] = f"{seq:03}"
            turn["items"][-1]["text"] += "π"
            self.transcripts.save_turns(tid, history)
            files = list(directory.glob("in_progress.*"))
            self.assertEqual(len(files), 1)
            self.assertFalse(list(directory.glob("turns.*.jsonl")))
            self.assertLess(files[0].stat().st_size, 2 * len(json.dumps(turn)))
        turn["providerCorrection"] = "ABC"  # Same length, no visible stamp fields changed.
        self.transcripts.save_turns(tid, history)
        self.assertEqual(self.transcripts.read_turn_full(tid, turn["id"]), turn)
        self.assertEqual(resolve_image(tid, turn["id"], image_digest(url), self.transcripts.read_turn_full),
                         ("image/png", b"abc"))
        turn["status"] = "completed"
        self.transcripts.save_turns(tid, history)
        self.assertFalse(list(directory.glob("in_progress.*")))
        self.assertEqual(self.transcripts.read_full_history(tid), history)
        self.assertEqual(len((directory / "turns.full.jsonl").read_bytes().splitlines()), 1)

    def test_compaction_preserves_window_bytes_full_coordinates_images_and_outputs(self):
        from agent_coord.conversation_images import image_digest, resolve_image
        from agent_coord.output_retention import RETENTION_FIELD
        from agent_coord.transcript_generations import record_path
        tid = "generation-parity"
        turn = _make_turn(2)
        turn["items"][1]["aggregatedOutput"] = "retained output 雪" * 12000
        url = "data:image/png;base64,YWJj"
        turn["items"][0]["content"].append({"type": "image", "url": url})
        for seq in range(12):
            turn["items"][-1]["text"] = str(seq) * 8192
            self.transcripts.save_turns(tid, {"id": tid, "turns": [turn]})
        def views():
            full = self.transcripts.read_turn_full(tid, turn["id"])
            item = full["items"][1]
            output = self.transcripts.stored_output_path(tid, turn["id"], item["id"],
                                                        item[RETENTION_FIELD]["storedSha256"])
            with output.open("rb") as stream:
                stream.seek(77)
                piece = stream.read(351)
            return [self.transcripts.read_full_history(tid), full, self.transcripts.read_window(tid),
                    resolve_image(tid, turn["id"], image_digest(url), self.transcripts.read_turn_full), piece]
        before = views()
        self.assertGreater(self.transcripts.compact_thread(tid, min_dead_bytes=1), 0)
        self.assertEqual(views(), before)
        with self.store.reading(), self.store._connection() as db:
            generation = db.execute("SELECT file_generation FROM thread_turns WHERE thread_id=?", (tid,)).fetchone()[0]
        self.assertGreater(generation, 0)
        ref = before[2]["turns"][0]["items"][1]["blobRef"]
        with record_path(self.transcripts.directory_for(tid), "full", generation).open("rb") as source:
            source.seek(ref["offset"])
            self.assertEqual(json.loads(source.read(ref["length"])), before[1])

    def test_compacted_full_file_releases_interior_blocks_and_a_second_pass_is_idle(self):
        tid = "sparse-full-records"
        directory = self.transcripts.directory_for(tid)
        history = {"id": tid, "turns": []}
        for seq in range(20):
            if seq:
                with (directory / "turns.full.jsonl").open("ab") as stream:
                    stream.write(b" " * (256 * 1024))
            history["turns"].append(_make_turn(seq, tool_chars=64))
            self.transcripts.save_turns(tid, history)
        before = self.transcripts.read_full_history(tid)
        self.assertGreater(self.transcripts.compact_thread(tid, min_dead_bytes=1), 4 << 20)
        full, = directory.glob("turns.full.*.jsonl")
        self.assertLess(full.stat().st_blocks * 512, 256 * 1024)
        self.assertEqual(before, self.transcripts.read_full_history(tid))
        self.assertEqual(self.transcripts.compact_thread(tid, min_dead_bytes=1, dead_fraction=0.01), 0)
        self.assertTrue(full.is_file())

    def test_uncommitted_generation_and_finalization_survive_each_publication_boundary(self):
        from agent_coord import transcript_generations as generations
        tid = "fault-boundaries"
        turn = _make_turn(1, status="inProgress")
        old = {"id": tid, "turns": [turn]}
        self.transcripts.save_turns(tid, old)
        new = copy.deepcopy(old)
        new["turns"][0]["items"][-1]["text"] = "corrected"
        directory = self.transcripts.directory_for(tid)
        for failure in ("os.link", "sync_directory"):
            with patch("agent_coord.transcript_generations." + failure, side_effect=OSError("fault")):
                with self.assertRaisesRegex(OSError, "fault"):
                    self.transcripts.save_turns(tid, new)
            self.assertEqual(self.transcripts.read_full_history(tid), old)
            self.transcripts.compact_thread(tid)
            self.assertEqual(len(list(directory.glob("in_progress.*"))), 1)
        new["turns"][0]["status"] = "completed"
        with self.assertRaisesRegex(RuntimeError, "rollback"):
            self.transcripts.save_turns(tid, new, on_commit_db=lambda *_: self.fail_transaction())
        self.assertEqual(self.transcripts.read_full_history(tid), old)
        plan = self.transcripts.prepare_turns_write(tid, new)
        self.transcripts.compact_thread(tid)
        with self.store._connection() as db:
            self.transcripts.commit_turns_index(db, plan)
        plan["lease"].close()  # Simulated process exit before postcommit cleanup.
        restart = TranscriptStore(self.store)
        self.addCleanup(restart.close)
        self.assertEqual(restart.read_full_history(tid), new)
        restart.compact_thread(tid)
        self.assertFalse(list(directory.glob("in_progress.*")))
        self.assertEqual(restart.read_full_history(tid), new)

    def plant_unreferenced_generations(self, tid):
        """Superseded or orphaned files of the kinds the collector owns."""
        from agent_coord import transcript_generations as generations
        directory = self.transcripts.directory_for(tid)
        planted = [
            generations.record_path(directory, "full", 4242),
            generations.record_path(directory, "compact", 4242),
            generations.record_path(directory, "full", -4343),
            directory / "in_progress.4444.json.tmp",
            generations.metadata_path(directory, -4545),
            directory / "meta.4646.json.tmp",
        ]
        for path in planted:
            path.write_bytes(b"superseded")
        return planted

    def assert_history_and_offsets_intact(self, tid, history, retained):
        self.assertEqual(self.transcripts.read_full_history(tid), history)
        for turn in history["turns"]:
            self.assertEqual(self.transcripts.read_turn_full(tid, turn["id"]), turn)
        for path, content in retained.items():
            self.assertEqual(path.read_bytes(), content, path.name)

    def test_collection_keeps_referenced_generations_and_removes_only_superseded_files(self):
        tid = "generation-retention"
        history = {"id": tid, "turns": [_make_turn(1), _make_turn(2, status="inProgress")]}
        self.transcripts.save_turns(tid, history)
        history["turns"].append(_make_turn(3))
        self.transcripts.save_turns(tid, history)
        # Running threads are not copied, but their superseded files are still collected.
        self.store.register(session_id=tid, client="codex", cwd=str(self.root))
        self.store.touch(tid, turn_active=True)
        directory = self.transcripts.directory_for(tid)
        retained = {path: path.read_bytes() for path in directory.iterdir() if path.is_file()}
        self.assertTrue(any(path.name.startswith("in_progress.") for path in retained))
        output = directory / "outputs" / "unrelated.txt"
        output.parent.mkdir(exist_ok=True)
        output.write_bytes(b"output")
        retained[output] = b"output"
        planted = self.plant_unreferenced_generations(tid)
        self.assertGreater(self.transcripts.compact_thread(tid), 0)
        self.assertEqual([path.name for path in planted if path.exists()], [])
        self.assert_history_and_offsets_intact(tid, history, retained)
        self.assertEqual(self.transcripts.compact_thread(tid), 0)

    def test_collection_during_a_backend_update_is_deferred_not_forgotten(self):
        tid = "generation-update-deferral"
        history = {"id": tid, "turns": [_make_turn(1)]}
        self.transcripts.save_turns(tid, history)
        directory = self.transcripts.directory_for(tid)
        retained = {path: path.read_bytes() for path in directory.iterdir() if path.is_file()}
        planted = self.plant_unreferenced_generations(tid)
        update = {"backup": "rollback.sqlite3", "phase": "activating"}
        with patch("agent_coord.runtime_update.read", return_value=update):
            self.assertEqual(self.transcripts.compact_thread(tid), 0)
        self.assertTrue(all(path.exists() for path in planted))
        self.assertIn(tid, self.transcripts._collection_deferred)
        # The next save after the update retries the whole directory.
        history["turns"].append(_make_turn(2))
        self.transcripts.save_turns(tid, history)
        self.assertEqual([path.name for path in planted if path.exists()], [])
        self.assertNotIn(tid, self.transcripts._collection_deferred)
        retained = {path: content for path, content in retained.items() if path.name.startswith("turns.")}
        for path in retained:
            retained[path] = path.read_bytes()
        self.assert_history_and_offsets_intact(tid, history, retained)

    @staticmethod
    def fail_transaction():
        raise RuntimeError("rollback")

    def test_compactor_compare_and_swap_preserves_concurrent_writer_and_reader(self):
        from agent_coord import transcript_generations as generations
        tid = "concurrent-compaction"
        old = {"id": tid, "turns": [_make_turn(1)]}
        for i in range(8):
            old["turns"][0]["items"][-1]["text"] = str(i) * 8192
            self.transcripts.save_turns(tid, old)
        new = copy.deepcopy(old)
        new["turns"][0]["items"][-1]["text"] = "updated while copying"
        copied, resume = threading.Event(), threading.Event()
        original = generations.sync_directory
        def synced(directory):
            original(directory)
            if threading.current_thread().name.startswith("compact-worker"):
                copied.set()
                self.assertTrue(resume.wait(5))
        with patch.object(generations, "sync_directory", side_effect=synced):
            with ThreadPoolExecutor(1, thread_name_prefix="compact-worker") as pool:
                future = pool.submit(self.transcripts.compact_thread, tid, min_dead_bytes=1)
                try:
                    self.assertTrue(copied.wait(5))
                    self.assertEqual(self.transcripts.read_full_history(tid), old)
                    self.transcripts.save_turns(tid, new)
                finally:
                    resume.set()
                future.result(timeout=5)
        self.assertEqual(self.transcripts.read_full_history(tid), new)
        for boundary in ("sync_directory", "_collect_generations"):
            target = generations if boundary == "sync_directory" else self.transcripts
            with patch.object(target, boundary, side_effect=OSError("interrupted")):
                with self.assertRaisesRegex(OSError, "interrupted"):
                    self.transcripts.compact_thread(tid, min_dead_bytes=1)
            self.assertEqual(self.transcripts.read_full_history(tid), new)
        self.transcripts.compact_thread(tid)
        self.assertEqual(self.transcripts.read_full_history(tid), new)

    def test_only_changed_running_turn_is_written_with_finalized_successors(self):
        tid = "interleaved-turns"
        history = {"id": tid, "turns": [_make_turn(0, status="inProgress"), _make_turn(1)]}
        self.transcripts.save_turns(tid, history)
        permanent = self.transcripts.directory_for(tid) / "turns.full.jsonl"
        before = permanent.read_bytes()
        history["turns"][0]["items"][0]["content"][0]["text"] += "!"
        self.assertEqual(self.transcripts.save_turns(tid, history)["written_turns"], 1)
        self.assertEqual(permanent.read_bytes(), before)

    def test_corrected_final_image_and_cross_store_prefix_are_exact(self):
        tid = "revised-image"
        a, b = self.transcripts, TranscriptStore(self.store)
        self.addCleanup(b.close)
        turn = _make_turn(0)
        part = {"type": "image", "url": "data:image/png;base64,YQ=="}
        turn["items"][0]["content"].append(part)
        history = {"id": tid, "turns": [turn]}
        a.save_turns(tid, history)
        changed = copy.deepcopy(history)
        changed["turns"][0]["items"][0]["content"][-1]["url"] = "data:image/png;base64,Yg=="
        a.save_turns(tid, changed)
        self.assertEqual(a.read_turn_full(tid, turn["id"]), changed["turns"][0])
        pending = a.prepare_turns_write(tid, changed)
        b.save_turns(tid, history)
        with self.assertRaisesRegex(sqlite3.OperationalError, "changed"):
            with self.store._connection() as db:
                a.commit_turns_index(db, pending)
        pending["lease"].close()
        changed["turns"].append(_make_turn(1))
        a.save_turns(tid, changed)
        self.assertEqual(a.read_full_history(tid), changed)

    def test_legacy_delta_checkpoint_replays_only_frames_after_the_saved_read(self):
        tid = "legacy-prefix"
        history = {"id": tid, "turns": [{"id": "t", "status": "inProgress", "items": [
            {"id": "a", "type": "agentMessage", "text": "A"}]}]}
        self.transcripts.save_turns(tid, history)
        def append(text):
            self.transcripts.append_live(tid, {"method": "item/agentMessage/delta", "params": {
                "threadId": tid, "turnId": "t", "itemId": "a", "delta": text}})
        append("B")
        seen = self.transcripts.read_full_history(tid)
        self.assertEqual(seen["turns"][0]["items"][0]["text"], "AB")
        append("C")
        self.transcripts.save_turns(tid, seen)
        fresh = TranscriptStore(self.store)
        self.addCleanup(fresh.close)
        self.assertEqual(fresh.read_full_history(tid)["turns"][0]["items"][0]["text"], "ABC")
        self.assertEqual(fresh.read_turn_current(tid, "t")["items"][0]["text"], "ABC")

    def test_sharded_directory_layout_and_collision_safe_thread_ids(self):
        standard = "9f8e7d6c-1234-4abc-8def-001122334455"
        directory = thread_directory(self.store.database_path, standard)
        self.assertEqual(directory, self.root / "transcripts" / "9f" / standard)

        unusual_a = "agent/alpha:1"
        unusual_b = "agent_alpha_1"
        self.assertNotEqual(safe_thread_id(unusual_a), safe_thread_id(unusual_b))
        self.assertNotIn("/", safe_thread_id("../escape/attempt"))

    def test_compact_abridgement_blob_refs_and_lossless_full_turn_pread(self):
        turns = [_make_turn(0, tool_chars=3000), _make_turn(1, tool_chars=120)]
        self.transcripts.save_turns("t-1", {"id": "t-1", "turns": turns})

        tdir = self.transcripts.directory_for("t-1")
        self.assertTrue((tdir / "turns.compact.jsonl").exists())
        self.assertTrue((tdir / "turns.full.jsonl").exists())

        window = self.transcripts.read_window("t-1", limit=40)
        self.assertEqual(len(window["turns"]), 2)
        t0_user, t0_cmd, t0_ans = window["turns"][0]["items"]
        self.assertEqual(t0_user, turns[0]["items"][0])
        self.assertEqual(t0_ans, turns[0]["items"][2])
        self.assertTrue(t0_cmd["abridged"])
        self.assertEqual(len(t0_cmd["aggregatedOutput"]), PREVIEW_CHARACTERS)
        self.assertEqual(t0_cmd["blobRef"]["turnId"], "turn-0")
        self.assertGreater(t0_cmd["blobRef"]["length"], len(t0_cmd["aggregatedOutput"]))

        # Short tool output stays unabridged without blobRef.
        self.assertNotIn("abridged", window["turns"][1]["items"][1])

        # Lossless full turn pread recovers exact 3,000-char tool output.
        full_t0 = self.transcripts.read_turn_full("t-1", "turn-0")
        self.assertEqual(full_t0, turns[0])

    def test_cold_update_reuses_the_read_and_detects_mutation_and_revision_change(self):
        turns = [_make_turn(seq, tool_chars=8192) for seq in range(3)]
        self.transcripts.save_turns("cold", {"id": "cold", "turns": turns})
        writer = TranscriptStore(self.store)
        self.addCleanup(writer.close)
        history = writer.read_full_history("cold", for_update=True)
        history["turns"][1]["items"][1]["aggregatedOutput"] += " revised"
        with patch("agent_coord.transcript_store._encode_line", wraps=transcript_store._encode_line) as encode:
            result = writer.save_turns("cold", history)
        self.assertEqual(result["written_turns"], 1)
        self.assertFalse(any(call.args[0].get("id") in {"turn-0", "turn-2"} for call in encode.call_args_list))
        self.assertEqual(self.transcripts.read_full_history("cold"), history)
        # An intervening writer invalidates the index from the cold read.
        self.transcripts.save_turns("cold", {"id": "cold", "turns": turns})
        self.assertEqual(writer.save_turns("cold", history)["written_turns"], 1)
        self.assertEqual(self.transcripts.read_full_history("cold"), history)

    def test_o1_incremental_save_never_reserializes_unchanged_prior_turns(self):
        turns = [_make_turn(seq, tool_chars=1024) for seq in range(15)]
        first = self.transcripts.save_turns("inc", {"id": "inc", "turns": turns})
        self.assertEqual(first["written_turns"], 15)

        tdir = self.transcripts.directory_for("inc")
        size_before = (tdir / "turns.full.jsonl").stat().st_size

        turns.append(_make_turn(15, tool_chars=1024))
        dumps_calls = []
        real_dumps = json.dumps

        def counting_dumps(obj, *args, **kwargs):
            if isinstance(obj, dict) and str(obj.get("id", "")).startswith("turn-"):
                dumps_calls.append(obj["id"])
            return real_dumps(obj, *args, **kwargs)

        with patch("agent_coord.transcript_store.json.dumps", side_effect=counting_dumps):
            second = self.transcripts.save_turns("inc", {"id": "inc", "turns": turns})

        self.assertEqual(second["written_turns"], 1)
        # Only turn-15 (full + compact) is serialized when appending turn 15!
        self.assertTrue(all(tid == "turn-15" for tid in dumps_calls), dumps_calls)
        self.assertGreater((tdir / "turns.full.jsonl").stat().st_size, size_before)
        self.assertEqual(self.transcripts.read_full_history("inc")["turns"], turns)

    def test_lock_free_window_upward_pagination_and_pread_coalescing_under_sqlite_lock(self):
        turns = [_make_turn(seq, tool_chars=600) for seq in range(95)]
        self.transcripts.save_turns("paged", {"id": "paged", "turns": turns})

        blocker = sqlite3.connect(self.store.database_path, isolation_level=None)
        self.addCleanup(blocker.close)
        blocker.execute("BEGIN IMMEDIATE")
        try:
            pread_calls = []
            real_pread = os.pread

            def count_pread(fd, length, offset):
                pread_calls.append((length, offset))
                return real_pread(fd, length, offset)

            with patch("agent_coord.transcript_store.os.pread", side_effect=count_pread):
                p1 = self.transcripts.read_window("paged", limit=40)
            self.assertEqual(len(pread_calls), 1, "Window read must execute one coalesced os.pread()")
            self.assertEqual([t["id"] for t in p1["turns"]], [f"turn-{i}" for i in range(55, 95)])
            self.assertEqual(p1["earlierTurns"], 55)
            self.assertEqual(p1["beforeSeq"], 55)

            p2 = self.transcripts.read_window("paged", before_seq=p1["beforeSeq"], limit=40)
            self.assertEqual([t["id"] for t in p2["turns"]], [f"turn-{i}" for i in range(15, 55)])
            self.assertEqual(p2["earlierTurns"], 15)
            self.assertEqual(p2["beforeSeq"], 15)

            p3 = self.transcripts.read_window("paged", before_seq=p2["beforeSeq"], limit=40)
            self.assertEqual([t["id"] for t in p3["turns"]], [f"turn-{i}" for i in range(0, 15)])
            self.assertEqual(p3["earlierTurns"], 0)
            self.assertNotIn("beforeSeq", p3)
        finally:
            blocker.execute("ROLLBACK")

    def test_session_metadata_cannot_create_a_turn_but_user_activity_can(self):
        tid = "configuring-thread"
        for kind in ("config_option_update", "usage_update"):
            self.transcripts.append_live(tid, {"method": "session/update", "params": {"update": {"sessionUpdate": kind}}})
        self.assertEqual(self.transcripts.read_full_history(tid)["turns"], [])
        self.assertEqual(self.transcripts.read_window(tid)["turns"], [])
        base = {"id": "known-turn", "status": "inProgress", "items": []}
        self.assertEqual(self.transcripts.reconstruct_live_turn(tid, base), base)

        self.transcripts.append_live(tid, {"method": "session/update", "params": {"update": {
            "sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": "Hello"}}}})
        self.assertEqual(self.transcripts.read_full_history(tid)["turns"][0]["id"], "recovered-live-turn")

    def claude_frame(self, tid, payload, observed_at=None):
        entry = {"stream": "stdout", "data": json.dumps(payload)}
        self.transcripts.append_live(tid, entry)
        if observed_at is not None:
            # Rewrite the stamp so the expected times are deterministic.
            path = self.transcripts.directory_for(tid) / "live.jsonl"
            lines = path.read_text().splitlines()
            last = json.loads(lines[-1])
            last["observed_at"] = observed_at
            lines[-1] = json.dumps(last)
            path.write_text("\n".join(lines) + "\n")

    def journal_background_wake(self, tid, *, finish=True, times=True):
        stamp = (lambda value: value) if times else (lambda value: None)
        stream = lambda event, at, **extra: self.claude_frame(tid, {"type": "stream_event", "event": event, **extra}, stamp(at))
        stream({"type": "message_start", "message": {"id": "msg_a"}}, 100.0)
        stream({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}, 100.5)
        stream({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Checking."}}, 101.0)
        stream({"type": "content_block_stop", "index": 0}, 101.0)
        stream({"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {}}}, 102.0)
        stream({"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": "{\"comm"}}, 102.1)
        stream({"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": "and\": \"ls\"}"}}, 102.2)
        stream({"type": "content_block_stop", "index": 1}, 102.3)
        # Subagent frames reuse indices; they must not overwrite the root blocks.
        stream({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": "CHILD"}}, 102.4,
               parent_tool_use_id="toolu_1")
        stream({"type": "message_delta", "delta": {"stop_reason": "tool_use"}}, 102.5)
        self.claude_frame(tid, {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_1", "content": "report.md"}]}}, stamp(103.0))
        # The second API message restarts block indices at zero.
        stream({"type": "message_start", "message": {"id": "msg_b"}}, 104.0)
        stream({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}, 104.1)
        stream({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Done: report.md."}}, 105.0)
        stream({"type": "content_block_stop", "index": 0}, 105.0)
        if finish:
            stream({"type": "message_delta", "delta": {"stop_reason": "end_turn"}}, 106.0)

    def test_claude_live_journal_replays_messages_tools_and_times(self):
        tid = "claude-wake"
        self.journal_background_wake(tid)
        turn = self.transcripts.read_full_history(tid)["turns"][-1]
        self.assertEqual(turn["id"], "recovered-msg_a")
        self.assertTrue(turn["recoveredFromLiveJournal"])
        self.assertEqual([i["type"] for i in turn["items"]], ["agentMessage", "mcpToolCall", "agentMessage"])
        first, tool, final = turn["items"]
        self.assertNotEqual(first["id"], final["id"])
        self.assertEqual(first["text"], "Checking.")
        self.assertEqual(final["text"], "Done: report.md.")
        self.assertEqual(tool["arguments"], {"command": "ls"})
        self.assertEqual(tool["status"], "completed")
        self.assertIn("report.md", json.dumps(tool["result"]))
        self.assertEqual(turn["startedAt"], 100.0)
        self.assertEqual(turn["status"], "completed")
        self.assertEqual(turn["completedAt"], 106.0)
        self.assertEqual(first["timelineAt"], 100.5)
        self.assertEqual(final["timelineAt"], 104.1)

    def test_restored_claude_turn_does_not_duplicate_live_adapter_items(self):
        tid = "claude-restore"
        self.journal_background_wake(tid)
        base = {"id": "live-turn", "status": "inProgress", "items": [
            {"id": "claude-msg_a-0", "type": "agentMessage", "text": "Checking."},
            {"id": "toolu_1", "type": "mcpToolCall", "tool": "Bash", "arguments": {"command": "ls"}, "status": "completed"},
        ]}
        turn = self.transcripts.reconstruct_live_turn(tid, base_turn=base)
        self.assertEqual(turn["id"], "live-turn")
        self.assertEqual([i["id"] for i in turn["items"]], ["claude-msg_a-0", "toolu_1", "claude-msg_b-0"])
        self.assertEqual(turn["items"][0]["text"], "Checking.")
        self.assertEqual(turn["items"][1]["arguments"], {"command": "ls"})
        self.assertEqual(turn["items"][1]["status"], "completed")

    def test_restored_claude_reply_confirmed_by_its_assistant_frame_is_not_copied(self):
        tid = "claude-restore-confirm"
        self.journal_background_wake(tid)
        self.claude_frame(tid, {"type": "assistant", "message": {"id": "msg_b", "content": [
            {"type": "text", "text": "Done: report.md."}]}}, 106.5)
        base = {"id": "live-turn", "status": "inProgress", "items": [
            {"id": "claude-msg_b-0", "type": "agentMessage", "text": "Done: report.md."}]}
        turn = self.transcripts.reconstruct_live_turn(tid, base_turn=base)
        finals = [i for i in turn["items"] if i.get("text") == "Done: report.md."]
        self.assertEqual([i["id"] for i in finals], ["claude-msg_b-0"])

    def test_journal_truncated_mid_block_continues_the_checkpointed_block(self):
        tid = "claude-mid-block"
        self.claude_frame(tid, {"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
                                "delta": {"type": "text_delta", "text": "pha"}}})
        base = {"id": "live-turn", "status": "inProgress",
                "items": [{"id": "claude-msg_a-0", "type": "agentMessage", "text": "Al"}]}
        seed = {"message_id": "msg_a", "blocks": {0: {"id": "claude-msg_a-0"}}, "confirmed": set()}
        state = {}
        turn = self.transcripts.reconstruct_live_turn(tid, base_turn=base, stream_state=state, stream_seed=seed)
        self.assertEqual(turn["items"][0]["text"], "Alpha")
        self.assertIs(state["blocks"][0], turn["items"][0])

    def test_malformed_claude_frames_do_not_stop_replay(self):
        tid = "claude-malformed"
        for payload in (
            {"type": "stream_event", "event": {"type": "message_start", "message": {"id": "msg_m"}}},
            {"type": "stream_event", "event": {"type": "content_block_start", "index": [0], "content_block": {"type": "text"}}},
            {"type": "stream_event", "event": {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": 5}}},
            {"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": None}}},
            {"type": "stream_event", "event": {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "toolu_m", "name": 3}}},
            {"type": "stream_event", "event": {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": None}}},
            {"type": "assistant", "message": {"id": "msg_m", "content": 7}},
            {"type": "assistant", "message": {"id": "msg_m", "content": [{"type": []}, {"type": "text", "text": []}]}},
            {"type": "stream_event", "event": {"type": "content_block_start", "index": 2, "content_block": {"type": {}}}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": ["x"]}]}},
            {"type": "stream_event", "event": {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Still readable."}}},
        ):
            self.claude_frame(tid, payload)
        turn = self.transcripts.read_full_history(tid)["turns"][-1]
        self.assertEqual(turn["items"][0]["text"], "Still readable.")
        self.assertEqual(turn["items"][1]["tool"], "tool")

    def test_unfinished_claude_live_journal_stays_in_progress(self):
        tid = "claude-running"
        self.journal_background_wake(tid, finish=False)
        turn = self.transcripts.read_full_history(tid)["turns"][-1]
        self.assertNotEqual(turn.get("status"), "completed")
        self.assertIsNone(turn.get("completedAt"))

    def test_legacy_claude_journal_takes_times_from_the_native_transcript(self):
        tid = "claude-legacy"
        self.journal_background_wake(tid, times=False)
        path = self.transcripts.directory_for(tid) / "live.jsonl"
        lines = [json.loads(line) for line in path.read_text().splitlines()]
        path.write_text("".join(json.dumps({k: v for k, v in line.items() if k != "observed_at"}) + "\n" for line in lines))
        calls = []
        self.transcripts.live_message_times = lambda thread_id: calls.append(thread_id) or {"msg_a": 200.0, "msg_b": 210.0}
        turn = self.transcripts.read_full_history(tid)["turns"][-1]
        self.assertEqual(calls, [tid])
        self.assertEqual(turn["startedAt"], 200.0)
        self.assertEqual(turn["items"][0]["timelineAt"], 200.0)
        self.assertEqual(turn["items"][-1]["timelineAt"], 210.0)
        self.assertEqual(turn["status"], "completed")
        self.assertIsNotNone(turn["completedAt"])

    def test_recovered_claude_turn_commits_once_and_truncates_the_journal(self):
        tid = "claude-commit"
        self.journal_background_wake(tid)
        history = self.transcripts.read_full_history(tid)
        self.transcripts.save_turns(tid, history)
        self.assertFalse((self.transcripts.directory_for(tid) / "live.jsonl").exists())
        turns = self.transcripts.read_full_history(tid)["turns"]
        self.assertEqual([t["id"] for t in turns], ["recovered-msg_a"])

    def test_live_jsonl_append_recovery_and_zero_byte_truncation_on_commit(self):
        tid = "live-thread"
        self.transcripts.append_live(
            tid,
            {
                "sequence": 1,
                "stream": "stdout",
                "data": json.dumps({"method": "turn/started", "params": {"threadId": tid, "turn": {"id": "live-1", "status": "inProgress", "items": []}}}),
            },
        )
        self.transcripts.append_live(
            tid,
            {
                "sequence": 2,
                "stream": "stdout",
                "data": json.dumps({"method": "item/started", "params": {"threadId": tid, "turnId": "live-1", "item": {"id": "msg-1", "type": "agentMessage", "text": "Hello"}}}),
            },
        )
        self.transcripts.append_live(
            tid,
            {
                "sequence": 3,
                "stream": "stdout",
                "data": json.dumps({"method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": "live-1", "itemId": "msg-1", "delta": " Stage 3"}}),
            },
        )
        live_path = self.transcripts.directory_for(tid) / "live.jsonl"
        self.assertGreater(live_path.stat().st_size, 0)

        recovered = self.transcripts.read_full_history(tid)
        self.assertEqual(recovered["turns"][0]["id"], "live-1")
        self.assertEqual(recovered["turns"][0]["items"][0]["text"], "Hello Stage 3")

        # Saving the history read with an earlier version's journal retires the journal.
        finalized = copy.deepcopy(recovered)
        finalized["turns"][0]["status"] = "completed"
        self.transcripts.save_turns(tid, finalized)
        self.assertFalse(live_path.exists())

    def test_migration_compacts_legacy_database_verifies_parity_and_is_idempotent(self):
        db_path = self.root / "legacy.sqlite3"
        legacy_store = CoordinationStore(db_path)
        for idx in range(6):
            tid = f"conv-{idx}"
            legacy_store.register(session_id=tid, client="codex", cwd=str(self.root), name=f"Legacy {idx}")
            legacy_store.threads.capture_request(tid, f"Migrate legacy conversation {idx}")
        legacy_store.close_idle_connections()
        legacy_store.search_store.close()
        legacy_store.transcripts.close()

        expected_histories = {}
        with sqlite3.connect(db_path) as db:
            db.executescript(
                """
                CREATE TABLE browser_history (thread_id TEXT PRIMARY KEY, history_json TEXT NOT NULL);
                CREATE TABLE browser_history_chunks (digest TEXT PRIMARY KEY, payload BLOB NOT NULL);
                CREATE TABLE coordinator_projection_payloads (digest TEXT PRIMARY KEY, compressed BLOB NOT NULL);
                CREATE TABLE conversation_search_messages (thread_id TEXT, item_id TEXT, text TEXT);
                CREATE TABLE conversation_substring_postings (term TEXT, source INTEGER);
                CREATE TRIGGER conversation_search_dirty_insert AFTER INSERT ON browser_history BEGIN SELECT 1; END;
                """
            )
            # Insert 4 MB of legacy chunk/search/projection bloat so VACUUM INTO reclaims physical disk space.
            db.execute("INSERT INTO coordinator_projection_payloads VALUES ('deadbeef', ?)", (os.urandom(2 * 1024 * 1024),))
            db.execute("INSERT INTO conversation_search_messages VALUES ('conv-0', 'm', ?)", ("bloat " * 300000,))

            for idx in range(5):
                tid = f"conv-{idx}"
                hist = {"id": tid, "turns": [_make_turn(0, tool_chars=4000), _make_turn(1, tool_chars=800)]}
                expected_histories[tid] = hist
                if idx % 2 == 0:
                    _store_legacy_chunked_manifest(db, tid, hist)
                else:
                    db.execute("INSERT INTO browser_history VALUES (?, ?)", (tid, json.dumps(hist)))
        with sqlite3.connect(db_path) as db:
            db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        # Also create one flat pre-Stage-3 <db>.transcripts directory entry.
        flat_dir = Path(f"{db_path}.transcripts") / "conv-5"
        flat_dir.mkdir(parents=True)
        flat_hist = {"id": "conv-5", "turns": [_make_turn(0, tool_chars=1200)]}
        expected_histories["conv-5"] = flat_hist
        (flat_dir / "turns.jsonl").write_text(json.dumps(flat_hist["turns"][0]) + "\n", encoding="utf-8")

        size_before = db_path.stat().st_size
        self.assertGreater(size_before, 3 * 1024 * 1024)
        self.assertTrue(needs_migration(db_path))

        rc = migrate_transcript_storage.main(["--database", str(db_path)])
        self.assertEqual(rc, 0)
        self.assertFalse(needs_migration(db_path))

        size_after = db_path.stat().st_size
        self.assertLess(size_after, size_before // 4)

        with sqlite3.connect(db_path) as db:
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            triggers = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        self.assertNotIn("browser_history", tables)
        self.assertNotIn("browser_history_chunks", tables)
        self.assertNotIn("coordinator_projection_payloads", tables)
        self.assertFalse(any(t.startswith(("conversation_search_", "conversation_substring_")) for t in tables))
        self.assertNotIn("conversation_search_dirty_insert", triggers)
        self.assertIn("thread_turns", tables)

        migrated_store = CoordinationStore(db_path)
        try:
            for tid, expected in expected_histories.items():
                actual = read_history(migrated_store, tid)
                self.assertEqual(len(actual["turns"]), len(expected["turns"]))
                self.assertEqual(actual["turns"], expected["turns"])
            found = search_threads(migrated_store, "Prompt 0", source="messages")
            self.assertEqual(len(found["items"]), 6)
        finally:
            migrated_store.transcripts.close()
            migrated_store.search_store.close()
            migrated_store.close_idle_connections()

        # Second invocation is a clean idempotent no-op.
        second = migrate_database(db_path)
        self.assertEqual(second["threads_migrated"], 0)

    def test_duplicate_turn_ids_preserve_every_turn_across_save_and_migration(self):
        db_path = self.root / "duplicate-turn-ids.sqlite3"
        turns = []
        for idx in range(12):
            turn = _make_turn(idx, tool_chars=600)
            turn["id"] = f"colliding-{idx % 4}"
            turns.append(turn)
        history = {"id": "dup-thread", "turns": turns}

        with sqlite3.connect(db_path) as db:
            db.executescript("""
                CREATE TABLE browser_history (thread_id TEXT PRIMARY KEY, history_json TEXT NOT NULL);
            """)
            db.execute("INSERT INTO browser_history VALUES (?, ?)", ("dup-thread", json.dumps(history)))

        report = migrate_database(db_path)
        self.assertEqual(report["threads_migrated"], 1)
        self.assertEqual(report["turns_migrated"], 12)

        store = CoordinationStore(db_path)
        try:
            full = read_history(store, "dup-thread")
            self.assertEqual(len(full["turns"]), 12)
            self.assertEqual(full["turns"], turns)
            window = store.transcripts.read_window("dup-thread", limit=5)
            self.assertEqual(len(window["turns"]), 5)
            self.assertEqual(window["earlierTurns"], 7)
        finally:
            store.transcripts.close()
            store.search_store.close()
            store.close_idle_connections()


if __name__ == "__main__":
    unittest.main()
