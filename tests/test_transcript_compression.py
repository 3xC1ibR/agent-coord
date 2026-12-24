from __future__ import annotations

import json
import os
from pathlib import Path
import random
import struct
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

from agent_coord import provider_retention, transcript_compression as compression
from agent_coord import transcript_generations as generations
from agent_coord.store import CoordinationStore
from agent_coord.transcript_store import IDLE_COMPRESSION_SECONDS, read_generation_rows

DAY = 86400


def _turn(seq: int, *, status: str = "completed") -> dict:
    return {
        "id": f"turn-{seq}",
        "status": status,
        "startedAt": 1000.0 + seq * 10,
        "completedAt": None if status == "inProgress" else 1005.0 + seq * 10,
        "items": [
            {"id": f"user-{seq}", "type": "userMessage",
             "content": [{"type": "text", "text": f"Prompt {seq}: " + "p" * 3000}]},
            {"id": f"ans-{seq}", "type": "agentMessage", "text": f"Answer {seq}: " + "résumé 雪 " * 600},
        ],
    }


def _age(directory: Path, days: float = 8) -> None:
    stamp = time.time() - days * DAY
    for path in directory.iterdir():
        if path.is_file():
            os.utime(path, (stamp, stamp))


class ContainerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)

    def sample(self, size: int, *, holes=()) -> tuple[Path, bytes]:
        rng = random.Random(size)
        words = [bytes(rng.choices(b"abcdefghij", k=rng.randint(3, 9))) for _ in range(200)]
        data = bytearray()
        while len(data) < size:
            data += rng.choice(words) + b" "
        data = bytearray(data[:size])
        for start, stop in holes:
            data[start:stop] = bytes(stop - start)
        path = self.directory / "turns.full.jsonl"
        with open(path, "wb") as stream:
            position = 0
            for start, stop in holes:  # Leave real holes in the file.
                stream.write(data[position:start])
                stream.seek(stop)
                position = stop
            stream.write(data[position:])
            stream.truncate(size)
        return path, bytes(data)

    def test_every_range_reads_the_same_bytes_as_the_plain_file(self):
        size = 5 * compression.CHUNK_SIZE + 1234
        holes = [(compression.CHUNK_SIZE, 3 * compression.CHUNK_SIZE), (size - 700, size)]
        path, data = self.sample(size, holes=holes)
        modified = os.stat(path).st_mtime_ns
        result = compression.compress_file(path)
        self.assertEqual(result["logical_bytes"], size)
        self.assertLess(result["allocated_after"], result["allocated_before"])
        self.assertLess(os.stat(path).st_size, size)  # The size on disk is the container's.
        self.assertEqual(os.stat(path).st_mtime_ns, modified)
        self.assertTrue(compression.is_compressed(path))
        with compression.open_reader(path) as source:
            self.assertEqual(source.size, size)
            self.assertEqual(source.pread(size + 50, 0), data)
            self.assertEqual(source.pread(10, size - 5), data[-5:])
            self.assertEqual(source.pread(10, size + 5), b"")
            rng = random.Random(7)
            for _ in range(400):
                offset, length = rng.randrange(size), rng.randrange(1, 3 * compression.CHUNK_SIZE)
                self.assertEqual(source.pread(length, offset), data[offset:offset + length])
        self.assertEqual(compression.read_bytes(path), data)
        with compression.open_stream(path) as stream:
            stream.seek(compression.CHUNK_SIZE - 10)
            self.assertEqual(stream.read(500), data[compression.CHUNK_SIZE - 10:compression.CHUNK_SIZE + 490])
            stream.seek(-30, os.SEEK_END)
            self.assertEqual(stream.read(), data[-30:])

    def test_restoring_returns_identical_bytes_modification_time_and_a_writable_file(self):
        path, data = self.sample(3 * compression.CHUNK_SIZE + 99, holes=[(compression.CHUNK_SIZE, 2 * compression.CHUNK_SIZE)])
        os.utime(path, (1_700_000_000, 1_700_000_000))
        compression.compress_file(path)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o400)
        with self.assertRaises(PermissionError):
            open(path, "ab")
        self.assertTrue(compression.ensure_plain(path))
        self.assertFalse(compression.ensure_plain(path))
        self.assertEqual(path.read_bytes(), data)
        self.assertEqual(os.stat(path).st_mtime, 1_700_000_000)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        with open(path, "ab") as stream:
            stream.write(b"tail")
        self.assertEqual(path.read_bytes(), data + b"tail")
        self.assertEqual(list(self.directory.glob("*" + compression.SUFFIX)), [])

    def test_a_file_that_would_not_shrink_or_is_in_use_is_left_alone(self):
        path = self.directory / "turns.full.jsonl"
        noise = random.Random(3).randbytes(64 * 1024)
        path.write_bytes(noise)
        with self.assertRaisesRegex(compression.Skipped, "free a block"):
            compression.compress_file(path)
        self.assertEqual(path.read_bytes(), noise)
        path, data = self.sample(400_000)
        with open(path, "ab") as writer:
            import fcntl
            fcntl.flock(writer.fileno(), fcntl.LOCK_EX)
            with self.assertRaisesRegex(compression.Skipped, "being written"):
                compression.compress_file(path)
        compression.compress_file(path)
        with self.assertRaisesRegex(compression.Skipped, "already compressed"):
            compression.compress_file(path)
        self.assertEqual(list(self.directory.glob("*" + compression.SUFFIX)), [])

    def test_damage_is_reported_not_returned_as_data(self):
        path, data = self.sample(2 * compression.CHUNK_SIZE)
        compression.compress_file(path)
        os.chmod(path, 0o600)
        raw = bytearray(path.read_bytes())
        for name, damaged in {
            "truncated": bytes(raw[:-9]),
            "chunk": bytes(raw[:40]) + bytes(b ^ 0xFF for b in raw[40:60]) + bytes(raw[60:]),
            "index": bytes(raw[:-60]) + bytes(b ^ 1 for b in raw[-60:-45]) + bytes(raw[-45:]),
        }.items():
            with self.subTest(name):
                path.write_bytes(damaged)
                with self.assertRaises(compression.CorruptCompressedFile):
                    with compression.open_reader(path) as source:
                        self.assertNotEqual(source.pread(2 * compression.CHUNK_SIZE, 0), data)

    def test_the_format_matches_the_documented_layout(self):
        path, data = self.sample(compression.CHUNK_SIZE + 10)
        compression.compress_file(path)
        raw = path.read_bytes()
        magic, version, chunk = struct.unpack_from("<8sII", raw, 0)
        index_offset, size, count, crc, end = struct.unpack_from("<QQII8s", raw, len(raw) - 32)
        self.assertEqual((magic, version, chunk, size, count, end),
                         (b"RFZCHNK1", 1, compression.CHUNK_SIZE, len(data), 2, b"RFZCEND1"))
        index = raw[index_offset:len(raw) - 32]
        self.assertEqual(zlib.crc32(index), crc)
        offset, length = struct.unpack_from("<QI", index, 0)
        self.assertEqual(zlib.decompress(raw[offset:offset + length]), data[:compression.CHUNK_SIZE])


class StoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.addCleanup(self.store.close_idle_connections)
        self.addCleanup(self.store.search_store.close)
        self.addCleanup(self.store.transcripts.close)
        self.transcripts = self.store.transcripts

    def save(self, tid: str, count: int) -> dict:
        history = {"id": tid, "turns": [_turn(seq) for seq in range(count)]}
        self.transcripts.save_turns(tid, history)
        return history

    def views(self, tid: str):
        return (self.transcripts.read_full_history(tid), self.transcripts.read_window(tid),
                [self.transcripts.read_turn_full(tid, f"turn-{seq}") for seq in range(4)])

    def record_files(self, tid: str) -> list[Path]:
        return sorted(self.transcripts.directory_for(tid).glob("turns.*jsonl"))

    def rows(self, tid: str):
        with self.store.reading(), self.store._connection() as db:
            return db.execute("SELECT * FROM thread_turns WHERE thread_id=? ORDER BY turn_seq", (tid,)).fetchall()

    def test_an_idle_conversation_reads_the_same_after_compression(self):
        tid = "idle-conversation"
        self.save(tid, 40)
        before = self.views(tid)
        directory = self.transcripts.directory_for(tid)
        blocks = sum(path.stat().st_blocks for path in self.record_files(tid))
        _age(directory)
        report = self.transcripts.compress_idle_generations()
        self.assertEqual(report["files"], 2)
        self.assertGreater(report["reclaimed_bytes"], 0)
        self.assertEqual(report["failures"], [])
        files = self.record_files(tid)
        self.assertTrue(all(compression.is_compressed(path) for path in files))
        self.assertLess(sum(path.stat().st_blocks for path in files), blocks)
        self.assertEqual(self.views(tid), before)
        fresh = CoordinationStore(self.root / "state.sqlite3")
        self.addCleanup(fresh.close_idle_connections)
        self.addCleanup(fresh.search_store.close)
        self.addCleanup(fresh.transcripts.close)
        self.assertEqual(fresh.transcripts.read_full_history(tid), before[0])
        with fresh.reading(), fresh._connection() as db:
            rows = db.execute("SELECT * FROM thread_turns WHERE thread_id=? ORDER BY turn_seq", (tid,)).fetchall()
        for kind in ("compact", "full"):
            raw = list(read_generation_rows(directory, rows, kind))
            self.assertEqual([json.loads(line)["id"] for line in raw], [f"turn-{seq}" for seq in range(40)])
        # A second run finds nothing left to do.
        self.assertEqual(self.transcripts.compress_idle_generations()["files"], 0)

    def test_resuming_an_old_conversation_restores_the_files_and_keeps_every_record(self):
        tid = "resumed-conversation"
        history = self.save(tid, 30)
        _age(self.transcripts.directory_for(tid))
        self.transcripts.compress_idle_generations()
        self.assertTrue(all(compression.is_compressed(path) for path in self.record_files(tid)))
        old_rows = [tuple(row) for row in self.rows(tid)]
        # A restarted backend reopens the conversation and continues it.
        resumed = CoordinationStore(self.root / "state.sqlite3")
        self.addCleanup(resumed.close_idle_connections)
        self.addCleanup(resumed.search_store.close)
        self.addCleanup(resumed.transcripts.close)
        self.assertEqual(len(resumed.transcripts.read_full_history(tid)["turns"]), 30)
        history["turns"].append(_turn(30))
        resumed.transcripts.save_turns(tid, history)
        self.assertFalse(any(compression.is_compressed(path) for path in self.record_files(tid)))
        rows = [tuple(row) for row in self.rows(tid)]
        self.assertEqual(rows[:30], old_rows)  # Earlier records keep their coordinates.
        full = resumed.transcripts.read_full_history(tid)
        self.assertEqual([turn["id"] for turn in full["turns"]], [f"turn-{seq}" for seq in range(31)])
        self.assertEqual(full["turns"][30]["items"][1]["text"], history["turns"][30]["items"][1]["text"])
        # It idles again and is compressed again; nothing is lost across the cycle.
        before = resumed.transcripts.read_full_history(tid)
        _age(resumed.transcripts.directory_for(tid))
        self.assertEqual(resumed.transcripts.compress_idle_generations()["files"], 2)
        self.assertEqual(resumed.transcripts.read_full_history(tid), before)

    def test_recent_files_and_busy_directories_are_left_for_later(self):
        recent, busy = "recent-conversation", "busy-conversation"
        self.save(recent, 30)
        self.save(busy, 30)
        _age(self.transcripts.directory_for(busy))
        os.utime(self.transcripts.directory_for(recent) / "turns.compact.jsonl", (time.time() - 8 * DAY,) * 2)
        with generations.reading_directory(self.transcripts.directory_for(busy)):
            report = self.transcripts.compress_idle_generations()
        self.assertEqual(report["deferred_directories"], 1)
        self.assertEqual(report["files"], 1)  # Only the one old file of the recent conversation.
        self.assertFalse(compression.is_compressed(self.transcripts.directory_for(busy) / "turns.full.jsonl"))
        self.assertFalse(compression.is_compressed(self.transcripts.directory_for(recent) / "turns.full.jsonl"))
        self.assertEqual(self.transcripts.compress_idle_generations()["files"], 2)  # The busy one, afterwards.
        self.assertEqual(IDLE_COMPRESSION_SECONDS, 7 * DAY)

    def test_compression_waits_while_a_runtime_update_can_still_roll_back(self):
        tid = "rollback-window"
        self.save(tid, 30)
        _age(self.transcripts.directory_for(tid))
        with patch("agent_coord.runtime_update.read", return_value={"backup": "x.sqlite3", "phase": "activating"}):
            report = self.transcripts.compress_idle_generations()
        self.assertEqual(report["files"], 0)
        self.assertFalse(report["complete"])
        self.assertFalse(any(compression.is_compressed(path) for path in self.record_files(tid)))

    def test_compaction_leaves_a_compressed_generation_alone(self):
        tid = "compacted-then-idle"
        history = self.save(tid, 12)
        for seq in range(12):
            history["turns"][seq]["items"][1]["text"] += "!" * 9000
        self.transcripts.save_turns(tid, history)
        self.transcripts.compact_thread(tid, min_dead_bytes=1, dead_fraction=0.01)
        before = self.transcripts.read_full_history(tid)
        _age(self.transcripts.directory_for(tid))
        self.transcripts.compress_idle_generations()
        compressed = [path for path in self.record_files(tid) if compression.is_compressed(path)]
        self.assertTrue(compressed)
        self.assertEqual(self.transcripts.compact_thread(tid, min_dead_bytes=1, dead_fraction=0.0), 0)
        self.assertEqual([path for path in self.record_files(tid) if compression.is_compressed(path)], compressed)
        self.assertEqual(self.transcripts.read_full_history(tid), before)

    def test_a_crashed_run_leaves_no_file_a_reader_could_mistake_for_a_record(self):
        tid = "crash-debris"
        self.save(tid, 30)
        directory = self.transcripts.directory_for(tid)
        _age(directory)
        debris = directory / ("turns.full.jsonl.deadbeef" + compression.SUFFIX)
        debris.write_bytes(b"partial")
        os.utime(debris, (time.time() - 2 * 3600,) * 2)
        self.transcripts.compress_idle_generations()
        self.assertFalse(debris.exists())
        self.assertEqual(sorted(path.name for path in directory.glob("turns.*")), ["turns.compact.jsonl", "turns.full.jsonl"])

    def test_retention_compresses_reports_and_journals_the_outcome(self):
        tid = "retention-run"
        self.save(tid, 40)
        _age(self.transcripts.directory_for(tid))
        planned = provider_retention.inspect(self.store)["transcripts"]
        self.assertEqual(planned["candidate_files"], 2)
        runtime = self.root / "runtime"
        runtime.mkdir()
        report = provider_retention.enforce(self.store, runtime, targets={"transcripts"})
        self.assertEqual(report["transcripts"]["status"], "completed")
        self.assertEqual(report["reclaimed_bytes"], report["transcripts"]["reclaimed_bytes"])
        self.assertGreater(report["reclaimed_bytes"], 0)
        from agent_coord import artifact_retention
        entry = artifact_retention.read_journal(runtime)[-1]
        self.assertEqual((entry["operation"], entry["outcome"]), ("transcripts", "completed"))
        self.assertEqual(entry["context"]["files"], 2)
        self.assertGreater(entry["context"]["ratio"], 1)
        self.assertEqual(provider_retention.inspect(self.store)["transcripts"]["candidate_files"], 0)
        # The scheduled run stops at its deadline and reports it.
        later = "retention-deadline"
        self.save(later, 30)
        _age(self.transcripts.directory_for(later))
        stopped = provider_retention.enforce(self.store, runtime, targets={"transcripts"}, deadline=time.monotonic() - 1)
        self.assertFalse(stopped["transcripts"]["summary"]["complete"])
        self.assertEqual(stopped["transcripts"]["summary"]["files"], 0)


if __name__ == "__main__":
    unittest.main()
